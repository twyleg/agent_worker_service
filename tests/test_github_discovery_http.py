"""Exercise discovery through the real PyGithub Requester and a local HTTP server."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, cast
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest
from github import Auth, Github

from agent_worker_service import github_client as client
from agent_worker_service import workflow, executor, discovery

Response = tuple[int, dict[str, str], Any]
Responder = Callable[[str, dict[str, list[str]], dict[str, str]], Response]


@contextlib.contextmanager
def server(respond: Responder, request_delay: float = 0) -> Iterator[tuple[client.GitHub, list[dict[str, Any]]]]:
    requests: list[dict[str, Any]] = []
    remaining = 5000

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            nonlocal remaining
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            headers = {key.lower(): value for key, value in self.headers.items()}
            status, response_headers, body = respond(parsed.path, query, headers)
            requests.append({"path": parsed.path, "query": query, "headers": headers, "status": status})
            if status != 304:
                remaining -= 1
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-RateLimit-Limit", "5000")
            self.send_header("X-RateLimit-Remaining", str(remaining))
            self.send_header("X-RateLimit-Reset", str(int(time.time()) + 3600))
            for key, value in response_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if status != 304:
                self.wfile.write(json.dumps(body).encode())

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    github = client.GitHub("synthetic-token")
    github.client.close()
    github.client = Github(
        auth=Auth.Token("synthetic-token"),
        base_url=f"http://127.0.0.1:{cast(ThreadingHTTPServer, http).server_port}",
        retry=0,
        per_page=100,
        seconds_between_requests=request_delay,
    )
    try:
        yield github, requests
    finally:
        github.client.close()
        http.shutdown()
        http.server_close()
        thread.join()


def test_reconciliation_counts_exclude_access_discovery(tmp_path: Path) -> None:
    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path in ("/issues", "/user/repos")
        etag = '"inventory"'
        if headers.get("if-none-match") == etag:
            return 304, {"ETag": etag}, None
        return 200, {"ETag": etag}, []

    with server(respond) as (github, requests):
        queue = workflow.Queue(tmp_path / "queue.sqlite3")
        worker = workflow.Worker(
            {"developer": "developer", "manager": "manager", "repositories": []},
            github, queue,
        )
        try:
            worker.reconciliation.start([])
            github.get_assigned_issues()
            before = worker.reconciliation.snapshot()

            def discover_inventory() -> None:
                github.get_accessible_repositories()
                github.get_accessible_repositories()

            access = threading.Thread(target=discover_inventory)
            access.start()
            access.join(timeout=5)
            assert not access.is_alive()
            assert worker.reconciliation.snapshot()["github_discovery_requests"] == 1
            assert worker.reconciliation.snapshot()["last_progress_at"] == before["last_progress_at"]
            github.get_assigned_issues()
            worker.reconciliation.finish("completed")
            summary = worker.reconciliation.snapshot()
            assert summary["github_discovery_requests"] == 2
            assert summary["conditional_responses"] == 1
            assert [request["status"] for request in requests] == [200, 200, 304, 304]
        finally:
            queue.db.close()


def test_conditional_paginated_discovery_refreshes_each_page_and_preserves_cache_on_error() -> None:
    versions: dict[int, tuple[str, list[dict[str, int]]]] = {1: ('"one"', [{"id": 1}]), 2: ('"two"', [{"id": 2}])}
    fail_page = 0

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/issues"
        assert query["filter"] == ["assigned"] and query["state"] == ["open"] and query["per_page"] == ["100"]
        page = int(query["page"][0])
        if page == fail_page:
            return 500, {}, {"message": "page failed"}
        etag, items = versions[page]
        if headers.get("if-none-match") == etag:
            # GitHub can omit Link on a 304. The client must retain its next page.
            return 304, {"ETag": etag}, None
        response_headers = {"ETag": etag}
        if page == 1:
            response_headers["Link"] = '</issues?filter=assigned&state=open&per_page=100&page=2>; rel="next"'
        return 200, response_headers, items

    with server(respond) as (github, requests):
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 2}]
        assert all("if-none-match" not in request["headers"] for request in requests)
        versions[2] = ('"two-new"', [{"id": 3}])
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 3}]
        assert [request["status"] for request in requests[-2:]] == [304, 200]
        assert requests[-1]["headers"]["if-none-match"] == '"two"'
        assert github.rate_limits is not None
        baseline = github.rate_limits.copy()
        assert github.get_assigned_issues() == [{"id": 1}, {"id": 3}]
        assert [request["status"] for request in requests[-2:]] == [304, 304]
        assert requests[-1]["headers"]["if-none-match"] == '"two-new"'
        assert github.rate_limits == baseline
        assert github.not_modified == 3
        versions[1] = ('"one-new"', [{"id": 4}])
        fail_page = 2
        with pytest.raises(RuntimeError, match="HTTP 500"):
            github.get_assigned_issues()
        fail_page = 0
        assert github.get_assigned_issues() == [{"id": 4}, {"id": 3}]
        # Page 1's new ETag was not committed by the incomplete collection.
        assert requests[-2]["headers"]["if-none-match"] == '"one"'
        github.discovery_cache.clear()
        assert github.get_assigned_issues() == [{"id": 4}, {"id": 3}]
        assert all("if-none-match" not in request["headers"] for request in requests[-2:])


def test_full_cached_terminal_page_can_acquire_another_page() -> None:
    additional = False

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        page = int(query["page"][0])
        if page == 1:
            if headers.get("if-none-match") == '"full"':
                return 304, {"ETag": '"full"'}, None
            return 200, {"ETag": '"full"'}, [{"id": number} for number in range(100)]
        return 200, {}, [{"id": 100}] if additional else []

    with server(respond) as (github, requests):
        assert len(github.get_assigned_issues()) == 100
        additional = True
        assert len(github.get_assigned_issues()) == 101
        assert [request["status"] for request in requests] == [200, 304, 200]


def test_notifications_last_modified_only_for_matching_since_and_dynamic_poll_interval() -> None:
    stamp = "Thu, 24 Dec 2026 21:00:00 GMT"
    interval = 60

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/notifications" and query["all"] == ["true"]
        response_headers = {"Last-Modified": stamp, "X-Poll-Interval": str(interval)}
        if headers.get("if-modified-since") == stamp:
            return 304, response_headers, None
        return 200, response_headers, [{"id": "1", "updated_at": query["since"][0]}]

    with server(respond) as (github, requests):
        since = "2026-12-24T21:00:00Z"
        first = github.get_updated_notifications(since)
        assert github.notification_interval == 60
        interval = 90
        assert github.get_updated_notifications(since) == first
        assert requests[-1]["headers"]["if-modified-since"] == stamp
        assert github.notification_interval == 90
        since = "2026-12-24T21:00:10Z"
        assert github.get_updated_notifications(since) != first
        assert "if-modified-since" not in requests[-1]["headers"]
        assert [request["status"] for request in requests] == [200, 304, 200]


def test_notification_pagination_is_read_only() -> None:
    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        assert path == "/notifications" and query["all"] == ["true"]
        page = int(query["page"][0])
        response_headers = {"X-Poll-Interval": "60"}
        if page == 1:
            response_headers["Link"] = '</notifications?all=true&per_page=100&page=2>; rel="next"'
        return 200, response_headers, [{"id": str(page)}]

    with server(respond) as (github, requests):
        since = "2026-12-24T21:00:00Z"
        assert github.get_updated_notifications(since) == [{"id": "1"}, {"id": "2"}]
        assert [request["query"]["since"] for request in requests] == [[since], [since]]
        assert github.notification_interval == 60


@pytest.mark.parametrize("status", [403, 429])
def test_raw_discovery_rate_limits_share_existing_cooldown(status: int) -> None:
    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        return status, {"Retry-After": "120", "X-Poll-Interval": "90"}, {"message": "secondary rate limit"}

    with server(respond) as (github, requests):
        with pytest.raises(client.RateLimitError):
            github.get_updated_notifications("2026-12-24T21:00:00Z")
        assert github.notification_interval == 90
        assert github.retry_at >= time.time() + 119
        with pytest.raises(client.RateLimitError):
            github.get_assigned_issues()
        assert len(requests) == 1


@pytest.mark.parametrize("handled", [0, 15])
def test_benchmark_idle_poll_with_eleven_repositories_and_eighteen_issues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, handled: int
) -> None:
    """Measure client/worker behavior locally without spending real GitHub quota."""
    repositories = [f"owner/project{number}" for number in range(11)]
    assigned: list[dict[str, Any]] = [
        {
            "id": number,
            "number": number,
            "title": "Task",
            "body": "Implement",
            "state": "open",
            "assignees": [{"login": "developer"}],
            "labels": [],
            "updated_at": "2026-12-24T21:00:00Z",
            "comments": 0,
            "repository": {"full_name": repositories[number % 11]},
        }
        for number in range(1, 19)
    ]
    by_number = {issue["number"]: issue for issue in assigned}
    published: dict[int, list[dict[str, Any]]] = {}
    for issue in assigned[:handled]:
        # Generate the fixture using the original fingerprint representation,
        # independently of the recovery implementation.
        context = {
            "repository": issue["repository"]["full_name"],
            "manager": "manager",
            "issue": {key: issue.get(key) for key in ("number", "title", "body", "html_url")},
            "comments": [],
            "reviews": [],
        }
        digest = hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()
        number = issue["number"]
        state = "review" if number == 1 else "waiting" if number % 2 == 0 else "done"
        marker = {"version": 2, "job_id": 337, "agent_id": "stable", "state": state, "fingerprint": digest}
        published[number] = [
            {
                "id": 1000 + number,
                "user": {"login": "developer"},
                "created_at": "2026-12-24T21:00:00Z",
                "body": "Completed turn\n\n<!-- agent-worker:" + json.dumps(marker) + " -->",
            }
        ]
        issue["comments"] = 1
    pull = {
        "id": 1001,
        "number": 101,
        "state": "open",
        "merged_at": None,
        "user": {"login": "developer"},
        "assignees": [{"login": "developer"}],
        "labels": [],
        "head": {"ref": "agent-worker/issue-1", "repo": {"full_name": repositories[1]}},
    }
    assigned.append(dict(pull, id=2001, pull_request={}, repository={"full_name": repositories[1]}, updated_at="2026-12-24T21:00:00Z", comments=0))
    base_url = ""
    conditional = True

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        if path == "/user":
            return 200, {}, {"login": "developer", "id": 42}
        if path == "/issues":
            if conditional and headers.get("if-none-match") == '"baseline"':
                return 304, {"ETag": '"baseline"'}, None
            return 200, {"ETag": '"baseline"'}, assigned
        if path == "/notifications":
            return 200, {"X-Poll-Interval": "10"}, []
        repo_match = re.fullmatch(r"/repos/(owner/project\d+)(.*)", path)
        assert repo_match
        repo, suffix = repo_match.groups()
        repo_url = f"{base_url}/repos/{repo}"
        if not suffix:
            return 200, {}, {"id": repositories.index(repo), "url": repo_url, "full_name": repo, "default_branch": "main", "permissions": {"push": True, "admin": False}}
        if suffix == "/branches":
            return 200, {}, [{"name": "main", "protected": True}]
        if suffix == "/pulls":
            matches = repo == repositories[1] and query.get("head") in (None, ["owner:agent-worker/issue-1"])
            return 200, {}, [dict(pull, url=f"{repo_url}/pulls/101")] if matches else []
        if suffix == "/pulls/101":
            return 200, {}, dict(pull, url=f"{repo_url}/pulls/101")
        if suffix == "/issues/101":
            return 200, {}, dict(assigned[-1], url=f"{repo_url}/issues/101")
        if re.fullmatch(r"/issues/\d+/comments", suffix):
            return 200, {}, published.get(int(suffix.split("/")[2]), [])
        if suffix.endswith(("/comments", "/timeline", "/reviews")):
            return 200, {}, []
        if re.fullmatch(r"/issues/\d+", suffix):
            issue = by_number[int(suffix.split("/")[-1])]
            return 200, {}, dict(issue, url=f"{repo_url}{suffix}")
        raise AssertionError(path)

    queue = workflow.Queue(tmp_path / "queue.sqlite3")
    with server(respond, request_delay=float(os.environ.get("AGENT_WORKER_BENCHMARK_REQUEST_DELAY", "0"))) as (github, requests):
        base_url = github.client.requester.base_url
        worker = workflow.Worker({"developer": "developer", "manager": "manager", "repositories": repositories}, github, queue)
        assert worker.config["interval"] == 10
        try:
            with caplog.at_level("INFO", logger=workflow.LOGGER.name):
                start = time.monotonic()
                worker.poll()
                assert github.rate_limits is not None
                initial = (time.monotonic() - start, len(requests), 5000 - github.rate_limits["remaining"])
                assert len(queue.responsibilities()) == 18
                assert len(queue.observations()) == 19
                assert queue.associated_issue(repositories[1], 101) == 1
                assert len(queue.summary()) == 18
                assert sum(job["state"] == "queued" for job in queue.summary()) == 18 - handled
                assert sum(job["state"] in ("waiting", "review", "done") for job in queue.summary()) == handled
                print(f"Fresh VM: {18 - handled} runnable, {handled} recovered")
                assert worker.last_reconciliation is None  # Prioritize the newly runnable work.
                start = time.monotonic()
                worker.poll()
                assert github.rate_limits is not None
                reconciliation = (time.monotonic() - start, len(requests) - initial[1], 5000 - github.rate_limits["remaining"] - initial[2])
                assert worker.last_reconciliation is not None
                summary = worker.reconciliation.snapshot()
                assert summary["github_discovery_requests"] == reconciliation[1]
                assert summary["conditional_responses"] == sum(
                    request["status"] == 304 for request in requests[initial[1]:]
                )
                assert summary["repositories"]["total"] == len(repositories)
                worker.notification_polled_at = time.time()
                for conditional in (False, True):
                    start_count = len(requests)
                    worker.next_responsibility = 0
                    worker.notification_polled_at = time.time()
                    worker.poll()
                    assert len(requests) - start_count == 1
                    assert requests[-1]["path"] == "/issues"
                    assert requests[-1]["status"] == (304 if conditional else 200)
                    assert len(queue.summary()) == 18
                    print(f"Warm idle (HTTP {requests[-1]['status']}): {len(requests) - start_count} request, zero context collections")
                initial_count = len(requests)
                quota_before = github.rate_limits["remaining"]
                worker.next_responsibility = 0
                worker.notification_polled_at = 0
                start = time.monotonic()
                worker.poll()
                idle = (time.monotonic() - start, len(requests) - initial_count, quota_before - github.rate_limits["remaining"])
            assert idle[1:] == (2, 1)
            assert [request["path"] for request in requests[-2:]] == ["/issues", "/notifications"]
            assert [request["status"] for request in requests[-2:]] == [304, 200]
            initial_count = len(requests)
            worker.poll(manual=True, full=True)
            manual = worker.reconciliation.snapshot()
            assert manual["github_discovery_requests"] == len(requests) - initial_count
            assert manual["conditional_responses"] == sum(
                request["status"] == 304 for request in requests[initial_count:]
            ) >= 1
            assert "collections=0 newly_queued=0" in caplog.text
            print(f"\nLocal benchmark (duration seconds, HTTP requests, simulated quota): initial={initial}, reconciliation={reconciliation}, idle={idle}")
            for record in caplog.records:
                if any(
                    record.message.startswith(prefix)
                    for prefix in ("Responsibility discovery", "Notification discovery", "targeted context", "Full reconciliation")
                ):
                    print(record.message)
        finally:
            queue.db.close()


def test_worker_mixed_pages_partial_failure_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = "owner/project"
    issue = {
        "id": 11,
        "number": 1,
        "state": "open",
        "title": "Task",
        "body": "Implement",
        "html_url": "https://github.com/owner/project/issues/1",
        "assignees": [{"login": "developer"}],
        "labels": [],
        "repository": {"full_name": repo},
        "updated_at": "2026-12-24T21:00:00Z",
        "comments": 0,
    }
    pull = {
        "id": 22,
        "number": 2,
        "state": "open",
        "merged_at": None,
        "html_url": "https://github.com/owner/project/pull/2",
        "user": {"login": "developer"},
        "assignees": [{"login": "developer"}],
        "labels": [],
        "head": {"ref": "agent-worker/issue-1", "repo": {"full_name": repo}},
    }
    pull_row = dict(pull, id=99, pull_request={}, repository={"full_name": repo}, updated_at=issue["updated_at"], comments=0)
    pages = {1: ('"issue"', [issue]), 2: ('"pr"', [pull_row])}
    reviews: list[dict[str, Any]] = []
    fail_page = False
    base_url = ""

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        if path == "/issues":
            page = int(query["page"][0])
            if page == 2 and fail_page:
                return 500, {}, {"message": "page failed"}
            etag, rows = pages[page]
            if headers.get("if-none-match") == etag:
                return 304, {"ETag": etag}, None
            response_headers = {"ETag": etag}
            if page == 1:
                response_headers["Link"] = '</issues?filter=assigned&state=open&per_page=100&page=2>; rel="next"'
            return 200, response_headers, rows
        if path == "/user":
            return 200, {}, {"login": "developer", "id": 42}
        if path == f"/repos/{repo}":
            return 200, {}, {"id": 1, "url": base_url + path, "full_name": repo, "permissions": {"push": True, "admin": False}, "default_branch": "main"}
        if path == f"/repos/{repo}/branches":
            return 200, {}, [{"name": "main", "protected": True}]
        if path == f"/repos/{repo}/issues/1":
            return 200, {}, dict(issue, url=base_url + path)
        if path == f"/repos/{repo}/issues/2":
            return 200, {}, dict(pull_row, url=base_url + path)
        if path == f"/repos/{repo}/pulls":
            return 200, {}, [dict(pull, url=base_url + path + "/2")]
        if path == f"/repos/{repo}/pulls/2":
            return 200, {}, dict(pull, url=base_url + path)
        if path.endswith("/reviews"):
            return 200, {}, reviews
        if path == f"/repos/{repo}/issues/2/comments" and pull_row["comments"]:
            return 200, {}, [{"id": 200, "body": "Updated discussion", "user": {"login": "developer"}}]
        if path.endswith(("/comments", "/timeline")):
            return 200, {}, []
        raise AssertionError(path)

    collect = Mock(wraps=workflow.collect_context)
    monkeypatch.setattr(discovery, "collect_context", collect)
    config = {"developer": "developer", "manager": "manager", "repositories": [repo]}
    db = tmp_path / "queue.sqlite3"
    queue = workflow.Queue(db)
    with server(respond) as (github, requests):
        base_url = github.client.requester.base_url
        worker = workflow.Worker(config, github, queue)
        worker.notification_polled_at = time.time()
        worker.next_reconciliation = time.monotonic() + 600
        worker.poll()
        collect.assert_called_once()
        job = queue.next()
        assert job is not None
        queue.update(job, "review")
        assert queue.associated_issue(repo, 2) == 1
        assert queue.db.execute("SELECT pull_id FROM associations WHERE repo=? AND issue=1", (repo,)).fetchone()[0] == "22"
        baseline = queue.observations()
        collect.reset_mock()
        # The first page would remove the issue, but the second page fails.
        pages[1] = ('"missing"', [])
        fail_page = True
        worker.next_responsibility = 0
        worker.poll()
        assert queue.responsibilities() == {(repo, 1)}
        assert queue.observations() == baseline
        assert queue.summary()[0]["state"] == "review"
        collect.assert_not_called()
        pages[1] = ('"issue"', [issue])
        fail_page = False
        pull_row["updated_at"] = "2026-12-24T21:01:00Z"
        pages[2] = ('"pr-new"', [pull_row])
        reviews.append({"id": 100, "state": "CHANGES_REQUESTED", "body": "Fix this", "user": {"login": "manager"}})
        start = len(requests)
        worker.next_responsibility = 0
        worker.poll()
        assert [request["status"] for request in requests[start : start + 2]] == [304, 200]
        collect.assert_called_once()
        job = queue.next()
        assert job is not None and "Fix this" in job["context"]
        queue.update(job, "review")
        # Commit new feed observations and durable targets, then restart before collection.
        pull_row["comments"] = 1
        pages[2] = ('"pr-newer"', [pull_row])
        reviews[0]["body"] = "Fix this differently"
        worker.discover_responsibilities()
        assert queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 1
        queue.db.close()
        github.discovery_cache.clear()
        restarted_queue = workflow.Queue(db)
        try:
            restarted = workflow.Worker(config, github, restarted_queue)
            restarted.notification_polled_at = time.time()
            restarted.next_reconciliation = time.monotonic() + 600
            collect.reset_mock()
            restarted.poll()
            collect.assert_called_once()
            job = restarted_queue.next()
            assert job is not None and "Fix this differently" in job["context"]
            assert restarted_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
        finally:
            restarted_queue.db.close()


@pytest.mark.parametrize("failure", ["page_error", "missing_next_link"])
def test_failed_issue_comment_page_cannot_recover_older_publication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    repo = "owner/project"
    issue = {
        "id": 11,
        "number": 1,
        "state": "open",
        "title": "Task",
        "body": "Implement",
        "assignees": [{"login": "developer"}],
        "labels": [],
        "repository": {"full_name": repo},
        "updated_at": "2026-12-24T21:00:00Z",
        "comments": 2,
    }
    digest = workflow.fingerprint(
        {
            "repository": repo,
            "manager": "manager",
            "issue": {key: issue.get(key) for key in ("number", "title", "body", "html_url")},
            "comments": [],
            "reviews": [],
        }
    )
    first = {"id": 10, "created_at": "2026-12-24T21:00:00Z", "body": f"Response\n\n<!-- agent-worker:999:{digest} -->", "user": {"login": "developer"}}
    second = dict(first, id=11, body=f"Newer response\n\n<!-- agent-worker:1:{'a' * 64} -->")
    base_url = ""
    fail_page = True

    def respond(path: str, query: dict[str, list[str]], headers: dict[str, str]) -> Response:
        if path == "/user":
            return 200, {}, {"login": "developer", "id": 42}
        if path == "/issues":
            return 200, {}, [issue]
        if path == "/notifications":
            return 200, {}, []
        if path == f"/repos/{repo}":
            return 200, {}, {"id": 1, "url": base_url + path, "full_name": repo, "default_branch": "main", "permissions": {"push": True, "admin": False}}
        if path == f"/repos/{repo}/branches":
            return 200, {}, [{"name": "main", "protected": True}]
        if path == f"/repos/{repo}/issues/1":
            return 200, {}, dict(issue, url=base_url + path)
        if path == f"/repos/{repo}/issues/1/comments":
            if query.get("page") == ["2"]:
                return (500, {}, {"message": "page failed"}) if fail_page else (200, {}, [second])
            if fail_page and failure == "missing_next_link":
                return 200, {}, [first]
            return 200, {"Link": f'<{base_url}{path}?page=2>; rel="next"'}, [first]
        if path.endswith(("/timeline", "/pulls")):
            return 200, {}, []
        raise AssertionError(path)

    config = {"developer": "developer", "manager": "manager", "repositories": [repo]}
    db = tmp_path / "queue.sqlite3"
    with server(respond) as (github, requests):
        base_url = github.client.requester.base_url
        queue = workflow.Queue(db)
        try:
            workflow.Worker(config, github, queue).poll()
            assert queue.summary() == []
            assert queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 1
            if failure == "page_error":
                assert any(request["status"] == 500 and request["query"].get("page") == ["2"] for request in requests)
        finally:
            queue.db.close()
        fail_page = False
        queue = workflow.Queue(db)
        try:
            workflow.Worker(config, github, queue).poll()
            assert queue.next() is not None and queue.summary()[0]["state"] == "queued"
            assert queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
        finally:
            queue.db.close()


def test_authenticated_repository_discovery_pagination_and_failure():
    fail = False

    def respond(path, query, headers):
        assert path == "/user/repos"
        assert query["affiliation"] == ["owner,collaborator,organization_member"]
        assert query["visibility"] == ["all"]
        if query["page"] == ["1"]:
            return 200, {"Link": '</user/repos?page=2>; rel="next"'}, [{"id": 1, "private": False}]
        if fail:
            return 500, {}, {"message": "failed"}
        return 200, {}, [{"id": 2, "private": True}]

    with server(respond) as (github, requests):
        assert github.get_accessible_repositories() == [{"id": 1, "private": False}, {"id": 2, "private": True}]
        fail = True
        with pytest.raises(RuntimeError, match="HTTP 500"):
            github.get_accessible_repositories()
        assert len(requests) == 4

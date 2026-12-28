"""Explicit repository reconciliation and durable scheduler state."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from test_github_polling import manager_comment, workflow_pull
from test_github_recovery import publication
from test_github_reviews import ReviewGitHub
from test_github_workflow import (
    environment,  # noqa: F401
    git,
)
from test_live import BASIC, ORIGIN, receive
from test_parallel_jobs import SECOND, RepositoryAccount
from test_service import AUTH, REPO, FakeGitHub, connect, service_paths, wait_for  # noqa: F401

from agent_worker_service import github_review
from agent_worker_service.config import Paths
from agent_worker_service.github_client import GitHubHTTPError, RateLimitError
from agent_worker_service.queue import RECOVERY_BLOCKER
from agent_worker_service.store import RECONCILIATION_LOG_LIMIT, Conflict, Store

ACTION = "/api/v1/repository-identities/1/reconciliation"
RESET = f"{ACTION}?reset=true"


def repository(client: Any) -> dict[str, Any]:
    return next((row for row in client.get("/api/v1/repositories", headers=AUTH).json() if row["github_id"] == 1), {})


def queued_jobs(client: Any) -> list[dict[str, Any]]:
    return client.get("/api/v1/jobs?state=queued", headers=AUTH).json()["items"]


def repo_jobs(client: Any) -> list[dict[str, Any]]:
    return client.get("/api/v1/jobs", headers=AUTH).json()["items"]


def test_reset_rebuilds_only_repository_discovery_state(
    service_paths: Paths, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    account = RepositoryAccount()
    account.names[SECOND] = 2
    github = account.repositories[REPO]
    other = account.repositories[SECOND]
    other.issue["assignees"] = []
    api = other.api

    def unavailable_pull(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("/pulls/7"):
            raise RuntimeError("Other repository context is unavailable")
        return api(path, *args, **kwargs)

    monkeypatch.setattr(other, "api", unavailable_pull)
    store = Store(service_paths.database)
    store.patch({"interval": 3600, "automatic_gc_enabled": False})
    store.pause(True)
    with connect(service_paths, account) as client:
        job = wait_for(lambda: queued_jobs(client))[0]
        transitions = store.job(job["id"])["transitions"]
        original = repository(client)
        directory = service_paths.state / "runs" / str(job["id"])
        directory.mkdir(parents=True)
        result = {"status": "ready", "title": "Saved result", "message": "Resume publication"}
        (directory / "result.json").write_text(json.dumps(result))
        (directory / "codex.log").write_text("Execution log")
        checkout = service_paths.checkouts / "@1" / "issue-1"
        git("init", "--initial-branch=agent-worker/issue-1", str(checkout))
        (checkout / "uncommitted").write_text("Keep local changes")
        execution = {"publication_state": "publication pending", "attempts": [{"state": "completed", "usage": {"total_tokens": 12}}],
                     "session": {"thread_id": "original-session"}}
        with store.connection() as db:
            db.execute("UPDATE repositories SET unrestricted=1 WHERE github_id=1")
            db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(execution), job["id"]))
            db.execute("UPDATE associations SET pull=99 WHERE repo=? AND issue=1", (REPO,))
            db.execute("INSERT INTO investigations VALUES (?, 99, 'issue'), (?, 98, 'closure'), (?, 7, 'pull')", (REPO, REPO, SECOND))
            db.execute("INSERT INTO observations VALUES (?, 'pull', 7, '2026-12-24T21:00:00Z', 4)", (SECOND,))
            cursor = db.execute("SELECT value FROM polling_state WHERE key='notification_cursor'").fetchone()[0]
            db.execute("INSERT INTO notifications VALUES ('existing', '2026-12-24T21:00:00Z', NULL, '[]')")
        github.pull = dict(workflow_pull(), html_url=f"https://github.com/{REPO}/pull/2")
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "completed")
        rebuilt = repository(client)
        assert not rebuilt["investigations"]
        assert "Cleared 2 investigations" in rebuilt["reconciliation_log"]
        for field in ("github_id", "state", "original_name", "original_url_name", "checkout_namespace", "blacklisted"):
            assert rebuilt[field] == original[field]
        assert rebuilt["unrestricted"] == 1
        assert queued_jobs(client)[0]["id"] == job["id"]
        assert store.job(job["id"])["transitions"] == transitions
        with store.connection() as db:
            assert json.loads(db.execute("SELECT execution FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]) == execution
            assert [tuple(row) for row in db.execute("SELECT repo, issue, pull FROM associations")] == [(REPO, 1, 2)]
            assert [tuple(row) for row in db.execute("SELECT * FROM investigations")] == [(SECOND, 7, "pull")]
            assert db.execute("SELECT comments FROM observations WHERE repo=?", (SECOND,)).fetchone()[0] == 4
            assert db.execute("SELECT value FROM polling_state WHERE key='notification_cursor'").fetchone()[0] == cursor
            assert db.execute("SELECT thread FROM notifications").fetchone()[0] == "existing"
        assert (directory / "result.json").read_text() == json.dumps(result)
        assert (directory / "codex.log").read_text() == "Execution log"
        assert (checkout / "uncommitted").read_text() == "Keep local changes"
        assert git("branch", "--show-current", cwd=checkout) == "agent-worker/issue-1"
        with account.lock:
            github.issue["assignees"] = []
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "completed")
        assert store.job(job["id"])["state"] == "cancelled"
        assert (directory / "result.json").is_file()
        assert not github.posts


def test_reset_failure_blocks_claims_and_retry_recovers_published_turn(
    service_paths: Paths, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    github = FakeGitHub()
    store = Store(service_paths.database)
    store.pause(True)
    with connect(service_paths, github) as client:
        job = wait_for(lambda: queued_jobs(client))[0]
        items = github.items

        def unreadable_history(path: str) -> list[dict[str, Any]]:
            if path.endswith("/issues/1/comments"):
                raise GitHubHTTPError(403, "HTTP 403 ghp_private_history")
            return items(path)

        monkeypatch.setattr(github, "items", unreadable_history)
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "failed")
        row = repository(client)
        assert row["investigations"] == [{"kind": "issue", "number": 1, "blocking": True, "error": "HTTP 403 [redacted]"}]
        assert "HTTP 403 [redacted]" in row["reconciliation_error"]
        assert "ghp_private_history" not in row["reconciliation_log"]
        assert queued_jobs(client)[0]["scheduling_reason"] == RECOVERY_BLOCKER
        assert client.post(ACTION, headers=AUTH).status_code == 409
        monkeypatch.setattr(github, "items", items)
        github.comments[1] = [publication(job, "waiting")]
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "completed")
        assert store.job(job["id"])["state"] == "waiting"
        assert client.get("/api/v1/status", headers=AUTH).json()["errors"].get(REPO) is None
        assert not repository(client)["investigations"]
        assert not github.posts


def test_restart_resumes_reset_after_transaction(service_paths: Paths) -> None:  # noqa: F811
    github = FakeGitHub()
    store = Store(service_paths.database)
    store.pause(True)
    with connect(service_paths, github) as client:
        original = wait_for(lambda: queued_jobs(client))[0]
        generation = store.repositories()[0]["generation"]

    store.request_reconciliation(1, reset=True)
    assert store.claim_reconciliation()["recovery_status"] == "resetting"
    store.reset_discovery(1, generation)
    assert store.repositories()[0]["recovery_status"] == "reconciling"
    with store.connection() as db:
        assert not db.execute("SELECT * FROM responsibilities").fetchall()
    github.comments[1] = [publication(original, "done")]
    with connect(service_paths, github) as client:
        wait_for(lambda: repository(client).get("recovery_status") == "completed")
        assert "Interrupted by service restart" in repository(client)["reconciliation_log"]
        assert store.job(original["id"])["state"] == "done"
        assert not queued_jobs(client)


def test_reset_recovers_reviews_after_repository_transfer_and_accepts_new_requests(service_paths: Paths) -> None:  # noqa: F811
    account = RepositoryAccount()
    transferred = "new-owner/renamed"
    github = ReviewGitHub("a" * 40, "b" * 40)
    github.issue["assignees"] = []
    account.repositories[REPO] = account.repositories[transferred] = github
    expected = {"repository": REPO, "issue": {"number": 2}, "request_id": "10", "head_sha": "a" * 40}
    github.published.append({"id": 120, "state": "COMMENTED", "user": {"login": "developer"},
                             "body": "Existing review\n\n" + github_review.marker(expected)})
    github.published.append({"id": 121})
    store = Store(service_paths.database)
    store.pause(True)

    with connect(service_paths, account) as client:
        wait_for(lambda: repository(client).get("state") == "ready")
        with account.lock:
            account.names = {transferred: 1}
        client.post("/api/v1/repositories/refresh", headers=AUTH)
        wait_for(lambda: repository(client)["name"] == transferred)
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "failed")
        assert "Incomplete GitHub review history" in repository(client)["reconciliation_error"]
        assert repo_jobs(client) == []
        with account.lock:
            github.published.pop()
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "completed")
        jobs = repo_jobs(client)
        assert [(job["repo"], job["kind"], job["state"]) for job in jobs] == [(transferred, "review", "reviewed")]

        with account.lock:
            github.events.append(dict(github.events[0], id=11))
        assert client.post(RESET, headers=AUTH).status_code == 202
        wait_for(lambda: repository(client)["recovery_status"] == "completed")
        followup = queued_jobs(client)[0]
        assert store.job(followup["id"])["context"]["request_id"] == "11"
        assert followup["repo"] == transferred
        assert not github.posts


def test_reset_queues_behind_reconciliation_and_preserves_notifications(
    service_paths: Paths, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    github = FakeGitHub()
    store = Store(service_paths.database)
    store.patch({"interval": 1})
    store.pause(True)
    started = [threading.Event(), threading.Event()]
    gates = [threading.Event(), threading.Event()]
    scans = []
    items = github.items

    def scan(path: str) -> list[dict[str, Any]]:
        if path == f"repos/{REPO}/pulls?state=open" and len(scans) < 2:
            index = len(scans)
            scans.append(path)
            started[index].set()
            assert gates[index].wait(5)
        return items(path)

    monkeypatch.setattr(github, "items", scan)
    with connect(service_paths, github) as client:
        try:
            job = wait_for(lambda: queued_jobs(client))[0]
            github.comments[1] = [publication(job, "done")]
            assert client.post(ACTION, headers=AUTH).status_code == 202
            assert started[0].wait(5)
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as socket:
                receive(socket, "sync")
                csrf = client.get("/api/v1/session", headers=BASIC).json()["csrf"]
                assert client.post(RESET, headers=BASIC).status_code == 403
                assert client.post(RESET.replace("/1/", "/99/"), headers=AUTH).status_code == 404
                for _ in range(2):
                    assert client.post(RESET, headers=BASIC | {"X-CSRF-Token": csrf}).status_code == 202
                receive(socket, "repositories.changed", ready=lambda: repository(client)["recovery_status"] == "requested")
                gates[0].set()
                assert started[1].wait(5)
                receive(socket, "repositories.changed", ready=lambda: repository(client)["recovery_status"] == "reconciling")
                github.comments[1].append(manager_comment("New feedback during recovery", 500))
                github.notifications.append({
                    "id": "during-recovery", "updated_at": "2026-12-27T18:00:00Z", "reason": "comment",
                    "subject": {"type": "Issue", "url": f"https://api.github.com/repos/{REPO}/issues/1",
                                "latest_comment_url": f"https://api.github.com/repos/{REPO}/issues/comments/500"},
                    "repository": {"full_name": REPO},
                })
                gates[1].set()
                receive(socket, "repositories.changed", ready=lambda: repository(client)["recovery_status"] == "completed")
            assert repository(client)["reconciliation_log"].count("Reset requested") == 1
            assert store.job(job["id"])["state"] == "done"
            followup = wait_for(lambda: queued_jobs(client))[0]
            assert followup["id"] != job["id"]
            assert not github.posts
        finally:
            for gate in gates:
                gate.set()


def test_reconcile_only_selected_repository(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    github, worker, queue = environment
    worker.poll()
    original = queue.next()
    queue.update(original, "done")
    worker.config["repositories"].append("other/project")
    with queue.db:
        queue.db.execute("INSERT INTO responsibilities VALUES ('other/project', 9)")
        queue.investigate("other/project", 9, "issue")
    api = Mock(wraps=github.api)
    items = Mock(wraps=github.items)
    monkeypatch.setattr(github, "api", api)
    monkeypatch.setattr(github, "items", items)
    github.comments[1] = [{"id": 100, "body": "Missed feedback", "user": {"login": "manager"}}]
    before = list(github.discovery_calls)
    log: list[str] = []
    worker.reconcile(REPO, log=log.append)
    assert any("Issue #1 resolved: 1 newly queued jobs" in line for line in log)
    assert any("All pending investigations resolved" in line for line in log)
    assert not any("#9" in line for line in log)
    assert github.discovery_calls == before
    assert all(call.args[0].startswith(f"repos/{REPO}") for call in api.call_args_list + items.call_args_list)
    assert queue.next()["id"] != original["id"]
    assert queue.db.execute("SELECT repo FROM investigations").fetchone()[0] == "other/project"
    worker.reconcile(REPO)
    assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_runtime_migration_and_reconciliation_restart(tmp_path: Path) -> None:
    path = tmp_path / "queue.sqlite3"
    store = Store(path)
    with store.connection() as db:
        db.execute("UPDATE service_settings SET runtime=?, paused=1", (json.dumps({
            "interval": 23, "reconciliation_interval": 600, "notification_overlap": 42, "model": "chosen",
        }),))
        db.execute("INSERT INTO repositories(name, generation, state, error, approved_at, github_id) "
                   "VALUES (?, 'gen', 'ready', '', 1, 1)", (REPO,))
        db.execute("ALTER TABLE repositories DROP COLUMN reconciliation_log")
        db.execute("ALTER TABLE repositories DROP COLUMN recovery_status")
    store = Store(path)
    assert store.repositories()[0]["reconciliation_log"] == ""
    assert store.repositories()[0]["recovery_status"] is None
    assert store.settings().interval == 23
    assert store.settings().notification_overlap == 42
    assert store.settings().model == "chosen"
    assert store.paused()
    with store.connection() as db:
        assert "reconciliation_interval" not in json.loads(db.execute("SELECT runtime FROM service_settings").fetchone()[0])
    store.request_reconciliation(1)
    store.request_reconciliation(1)
    assert store.claim_reconciliation()["github_id"] == 1
    store.log_reconciliation(1, "Investigating issue #1")
    store.request_reconciliation(1)
    assert store.repositories()[0]["reconciliation_log"].count("Reconciliation requested") == 1
    assert store.claim_reconciliation() is None
    store = Store(path)
    store.recover_reconciliations()
    assert store.claim_reconciliation()["github_id"] == 1
    store.finish_reconciliation(1)
    successful = Store(path).repositories()[0]["last_reconciliation"]
    assert successful is not None
    log = Store(path).repositories()[0]["reconciliation_log"]
    assert "Investigating issue #1" in log
    assert "Interrupted by service restart" in log
    assert "Reconciliation completed successfully" in log
    store.request_reconciliation(1)
    store.claim_reconciliation()
    store.finish_reconciliation(1, "failed")
    log = Store(path).repositories()[0]["reconciliation_log"]
    assert "Investigating issue #1" not in log
    assert "Failed: failed" in log
    assert Store(path).repositories()[0]["last_reconciliation"] == successful
    store.request_reconciliation(1)
    store.set_monitoring(1, False)
    assert store.repositories()[0]["reconciliation_status"] == "failed"
    with pytest.raises(Conflict):
        store.request_reconciliation(1)
    store.set_monitoring(1, True)
    store.request_reconciliation(1)
    with store.connection() as db:
        db.execute("UPDATE repositories SET state='inaccessible' WHERE github_id=1")
    assert store.claim_reconciliation() is None
    with pytest.raises(Conflict):
        store.request_reconciliation(1)
    assert store.repositories()[0]["reconciliation_status"] == "queued"
    with store.connection() as db:
        db.execute("UPDATE repositories SET state='ready' WHERE github_id=1")
    assert store.claim_reconciliation()["github_id"] == 1
    store.log_reconciliation(1, "x" * RECONCILIATION_LOG_LIMIT)
    store.finish_reconciliation(1)
    log = store.repositories()[0]["reconciliation_log"]
    assert len(log) == RECONCILIATION_LOG_LIMIT
    assert log.endswith("Reconciliation completed successfully\n")


@pytest.mark.parametrize("reset", [False, True])
def test_manual_reconciliation_rate_limit_failure_success_and_polling(service_paths: Paths, monkeypatch: pytest.MonkeyPatch, reset: bool) -> None:  # noqa: F811
    github = FakeGitHub()
    github.issue["assignees"] = []
    items = github.items
    scans = []
    failure = ["rate"]
    action = RESET if reset else ACTION

    def scan(path: str) -> list[dict[str, Any]]:
        if path == f"repos/{REPO}/pulls?state=open":
            scans.append(path)
            if failure[0] == "rate":
                github.retry_at = time.time() + 1.5
                failure[0] = ""
                raise RateLimitError("API cooldown")
            if failure[0] == "failed":
                raise RuntimeError("HTTP 403 ghp_secret_example")
            if failure[0] == "temporary":
                failure[0] = ""
                raise RuntimeError("GitHub API connection failed; check connectivity and retry")
        return items(path)
    monkeypatch.setattr(github, "items", scan)
    with connect(service_paths, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1})

        def repository() -> dict[str, Any]:
            rows = client.get("/api/v1/repositories", headers=AUTH).json()
            return rows[0] if rows else {}
        wait_for(lambda: repository().get("state") == "ready")
        wait_for(lambda: len(github.discovery_calls) >= 4)
        assert not scans
        assert client.post(action, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_error") == "API cooldown")
        assert repository()["reconciliation_status"] == "queued"
        assert repository()["recovery_status"] == ("requested" if reset else None)
        assert repository()["last_reconciliation"] is None
        assert "Retry pending: API cooldown" in repository()["reconciliation_log"]
        assert len(scans) == 1
        assert client.post(action, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_status") == "succeeded")
        timestamp = repository()["last_reconciliation"]
        assert "Retry pending: API cooldown" in repository()["reconciliation_log"]
        assert "Reconciliation completed successfully" in repository()["reconciliation_log"]
        assert len(scans) == 2
        failure[0] = "failed"
        assert client.post(action, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_status") == "failed")
        assert repository()["last_reconciliation"] == timestamp
        assert "HTTP 403" in repository()["reconciliation_error"]
        assert "Failed: HTTP 403 [redacted]" in repository()["reconciliation_log"]
        assert "ghp_secret_example" not in repository()["reconciliation_log"]
        assert "API cooldown" not in repository()["reconciliation_log"]
        assert repository()["reconciliation_result"] == "failed"
        assert "HTTP 403" in repository()["reconciliation_result_error"]
        failure[0] = "temporary"
        assert client.post(action, headers=AUTH).status_code == 202
        wait_for(lambda: "connection failed" in repository().get("reconciliation_error", ""))
        wait_for(lambda: repository().get("reconciliation_status") == "succeeded")
        assert repository()["last_reconciliation"] > timestamp
        assert {kind for kind, _ in github.discovery_calls} == {"issues", "notifications"}
        assert client.patch("/api/v1/config", headers=AUTH, json={"reconciliation_interval": 1}).status_code == 422
        assert "reconciliation_interval" not in client.get("/api/v1/config", headers=AUTH).json()["desired"]

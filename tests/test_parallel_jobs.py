"""Scheduling and drain behavior with a shared fake App Server and local Git."""

# ruff: noqa: F811 (shared imported pytest fixtures)
from __future__ import annotations

import contextlib
import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_worker_service import workflow
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.queue import RECOVERY_BLOCKER, Queue
from agent_worker_service.runtime import Runtime
from agent_worker_service.scheduler import ExecutionSlot, JobScheduler
from agent_worker_service.store import Store
from test_github_reviews import ReviewGitHub
from test_github_workflow import FakeGitHub, git
from test_service import AUTH, connect, fake_codex, service_paths, wait_for  # noqa: F401

FIRST = "owner/project"
SECOND = "owner/networking"
THIRD = "owner/automation"


class RepositoryAccount:
    """Expose the single-repository fixture under several independent identities."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.repositories = {name: FakeGitHub() for name in (FIRST, SECOND, THIRD)}
        self.names = {FIRST: 1}
        self.retry_at = 0.0
        self.limit_publication = False
        self.rate_limited = threading.Event()
        self.polls = []
        self.notification_interval = 0
        self.notifications: list[dict] = []

    @staticmethod
    def rename(data: Any, name: str) -> Any:
        return json.loads(json.dumps(data).replace(FIRST, name))

    def get_accessible_repositories(self) -> list[dict]:
        with self.lock:
            return [
                dict(self.rename(self.repositories[name].get_accessible_repositories()[0], name), id=identifier)
                for name, identifier in self.names.items()
            ]

    def get_assigned_issues(self) -> list[dict]:
        with self.lock:
            self.polls.append("issues")
            return [
                self.rename(issue, name)
                for name in self.names
                for issue in self.repositories[name].get_assigned_issues()
            ]

    def get_updated_notifications(self, _: str) -> list[dict]:
        with self.lock:
            self.polls.append("notifications")
            return self.notifications.copy()

    def api(self, path: str, method: str = "GET", body: Any = None) -> Any:
        with self.lock:
            if time.time() < self.retry_at:
                raise RateLimitError("Test API cooldown")
            if path == "user":
                return self.repositories[FIRST].api(path)
            _, owner, project, *rest = path.split("/")
            name = f"{owner}/{project}"
            if name not in self.names:
                raise RuntimeError("Repository access revoked")
            if self.limit_publication and method == "POST" and path == f"repos/{FIRST}/pulls":
                self.limit_publication = False
                self.retry_at = time.time() + 2
                self.rate_limited.set()
                raise RateLimitError("Test API cooldown")
            canonical = "/".join([f"repos/{FIRST}", *rest])
            result = self.rename(self.repositories[name].api(canonical, method, body), name)
            if not rest:
                result["id"] = self.names[name]
            return result

    def items(self, path: str) -> list[dict]:
        with self.lock:
            if time.time() < self.retry_at:
                raise RateLimitError("Test API cooldown")
            if path == "user/repository_invitations":
                return []
            _, owner, project, *rest = path.split("/")
            name = f"{owner}/{project}"
            return self.rename(self.repositories[name].items("/".join([f"repos/{FIRST}", *rest])), name)


@pytest.fixture
def local_repositories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    initial = tmp_path / "initial"
    git("init", "--initial-branch=main", str(initial))
    git("config", "user.name", "Manager", cwd=initial)
    git("config", "user.email", "manager@example.com", cwd=initial)
    git("commit", "--allow-empty", "-m", "Initial", cwd=initial)
    remotes = {}
    for name in (FIRST, SECOND, THIRD):
        remote = tmp_path / f"{name.split('/')[-1]}.git"
        git("clone", "--bare", str(initial), str(remote))
        remotes[name] = remote

    command = workflow.command

    def use_local_remote(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "clone"):
            name = args[-2].removeprefix("https://github.com/").removesuffix(".git")
            return command("git", "clone", "--", str(remotes[name]), args[-1], **kwargs)
        result = command(*args, **kwargs)
        if args[:4] == ("git", "remote", "get-url", "origin") or args[:5] == ("git", "remote", "get-url", "--push", "origin"):
            return next(f"https://github.com/{name}.git" for name, remote in remotes.items() if str(remote) == result)
        return result

    monkeypatch.setattr(workflow, "command", use_local_remote)
    return remotes


def status(client) -> dict:
    response = client.get("/api/v1/status", headers=AUTH)
    assert response.status_code == 200
    return response.json()


def active(client) -> list[dict]:
    return status(client)["execution"]["active_jobs"]


def jobs(client) -> list[dict]:
    return client.get("/api/v1/jobs", headers=AUTH).json()["items"]


def turns(trace: Path) -> list[dict]:
    return [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []


def release(gate: Path, repository_id: int) -> None:
    gate.with_name(f"{gate.name}-@{repository_id}").touch()


def release_resource(gate: Path, checkout: str) -> None:
    gate.with_name(f"{gate.name}-@1-{checkout}").touch()


class SharedRepository(ReviewGitHub):
    def __init__(self, base: str, *issues: int) -> None:
        super().__init__(base, base)
        self.issues = {
            number: dict(self.issue, number=number, html_url=f"https://github.com/{FIRST}/issues/{number}",
                         assignees=[{"login": "developer"}])
            for number in issues
        }
        self.request.update(assignees=[{"login": "developer"}], pull_request={}, comments=0,
                            updated_at=self.issue["updated_at"], repository=self.issue["repository"])
        self.comments.update({number: [] for number in issues})
        self.workflow_pulls: dict[int, dict[str, Any]] = {}
        self.unavailable: set[int] = set()

    def get_assigned_issues(self) -> list[dict]:
        assigned = [issue for issue in self.issues.values() if issue["assignees"]]
        return copy.deepcopy([self.request, *assigned])

    def api(self, path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        if path == f"repos/{FIRST}/pulls" and method == "POST":
            number = 100 + int(body["head"].rsplit("-", 1)[1])
            assert number not in self.workflow_pulls
            pull = dict(body, number=number, html_url=f"https://github.com/{FIRST}/pull/{number}",
                        state="open", merged_at=None, user={"login": "developer"}, assignees=[],
                        head={"ref": body["head"], "repo": {"full_name": FIRST}})
            self.workflow_pulls[number] = pull
            self.comments[number] = []
            return copy.deepcopy(pull)
        if "/issues/" in path and path.rsplit("/", 1)[-1].isdigit():
            number = int(path.rsplit("/", 1)[1])
            if number in self.issues and method == "GET":
                if number in self.unavailable:
                    raise RuntimeError("Issue context is temporarily unavailable")
                return copy.deepcopy(self.issues[number])
        if "/pulls/" in path and path.rsplit("/", 1)[-1].isdigit():
            number = int(path.rsplit("/", 1)[1])
            if number in self.workflow_pulls and method == "GET":
                return copy.deepcopy(self.workflow_pulls[number])
        if path.endswith("/assignees"):
            number = int(path.split("/")[-2])
            self.workflow_pulls[number]["assignees"] = [{"login": login} for login in body["assignees"]]
            return {}
        return super().api(path, method, body, pages)

    def items(self, path: str) -> list[dict]:
        if "/issues?" in path:
            return [issue for issue in self.get_assigned_issues() if issue["state"] == "open"]
        if "/pulls?" in path:
            pulls = [self.request, *self.workflow_pulls.values()]
            head = parse_qs(urlsplit(path).query).get("head")
            return copy.deepcopy([pull for pull in pulls if not head or head == ["owner:" + pull["head"].get("ref", "")]])
        if path.endswith("/timeline") and not path.endswith("/issues/2/timeline"):
            return []
        if any(path.endswith(f"/pulls/{number}/comments") for number in self.workflow_pulls):
            return []
        return super().items(path)


def shared_repository(account: RepositoryAccount, remotes: dict[str, Path], *issues: int) -> SharedRepository:
    remote = remotes[FIRST]
    base = git("rev-parse", "main", cwd=remote)
    git("update-ref", "refs/pull/2/head", base, cwd=remote)
    github = SharedRepository(base, *issues)
    account.repositories[FIRST] = github
    return github


def test_runtime_increases_decreases_and_drains_while_discovery_continues(
    service_paths, fake_codex, local_repositories
) -> None:
    account = RepositoryAccount()
    trace, gate = fake_codex
    with connect(service_paths, account) as client:
        try:
            assert status(client)["execution"]["max_concurrent_jobs"] == 1
            for bad in (0, -1, True, 2.5, "2", None):
                assert client.patch("/api/v1/config", headers=AUTH, json={"max_concurrent_jobs": bad}).status_code == 422
            wait_for(lambda: len(turns(trace)) == 1)
            assert client.patch("/api/v1/config", headers=AUTH, json={"interval": 1}).status_code == 200
            oldest = active(client)[0]["job_id"]
            with account.lock:
                account.repositories[FIRST].comments[1].append(
                    {"id": 100, "body": "Additional instructions", "user": {"login": "manager"}}
                )
                account.notifications.append({
                    "id": "test-notification",
                    "updated_at": "2026-12-27T18:00:00Z",
                    "reason": "comment",
                    "subject": {"type": "Issue", "url": f"https://api.github.com/repos/{FIRST}/issues/1",
                                "latest_comment_url": f"https://api.github.com/repos/{FIRST}/issues/comments/100"},
                    "repository": {"full_name": FIRST},
                })
            wait_for(lambda: any(job["id"] != oldest and job["state"] == "queued" for job in jobs(client)))
            queued = next(job for job in jobs(client) if job["state"] == "queued")
            assert queued["scheduling_reason"] == "Another job owns this resource"
            assert active(client)[0]["state"] == "superseded"
            assert client.post("/api/v1/repository-identities/1/reconciliation", headers=AUTH).status_code == 202
            wait_for(lambda: (status(client)["reconciliation"]["latest"] or {}).get("name") == FIRST)
            assert active(client)[0]["job_id"] == oldest

            with account.lock:
                account.names.update({SECOND: 2, THIRD: 3})
                account.repositories[SECOND].issue["labels"] = [
                    {"name": "model:next-model"}, {"name": "reasoning:medium"},
                ]
                account.repositories[THIRD].issue["labels"] = [
                    {"name": "model:next-model"}, {"name": "reasoning:high"},
                ]
            client.post("/api/v1/repositories/refresh", headers=AUTH)
            wait_for(lambda: len(jobs(client)) == 4)
            assert len(turns(trace)) == 1
            queued = next(job for job in jobs(client) if job["repo"] == SECOND)
            assert queued["scheduling_reason"] == "All execution slots are occupied"
            assert client.patch("/api/v1/config", headers=AUTH, json={"max_concurrent_jobs": 2}).status_code == 200
            wait_for(lambda: len(turns(trace)) == 2)
            occupying = active(client)
            assert {slot["repository"] for slot in occupying} == {FIRST, THIRD}
            # Repository names sort in discovery order, so automation is next.
            assert len({turn["pid"] for turn in turns(trace)}) == 1
            assert len({turn["params"]["cwd"] for turn in turns(trace)}) == 2
            assert len({turn["params"]["threadId"] for turn in turns(trace)}) == 2
            assert {turn["params"]["effort"] for turn in turns(trace)} == {"medium", "high"}
            assert client.post("/api/v1/repository-identities/2/reconciliation", headers=AUTH).status_code == 202
            wait_for(lambda: (status(client)["reconciliation"]["latest"] or {}).get("name") == SECOND)
            assert status(client)["reconciliation"]["pending"] == []

            assert client.patch("/api/v1/config", headers=AUTH, json={"max_concurrent_jobs": 1}).status_code == 200
            assert status(client)["execution"]["available_slots"] == 0
            assert status(client)["execution"]["active_count"] == 2
            paused = client.patch("/api/v1/worker", headers=AUTH, json={"paused": True}).json()
            assert paused["pause_pending"]
            assert paused["execution"]["active_count"] == 2
            release(gate, 1)
            wait_for(lambda: len(active(client)) == 1)
            partial = status(client)
            assert partial["active_job"] == partial["execution"]["active_jobs"][0]["job_id"]
            assert partial["pause_pending"] and not partial["paused"]
            assert len(turns(trace)) == 2
            assert account.repositories[FIRST].pull is None
            release(gate, 3)
            wait_for(lambda: status(client)["paused"])
            drained = status(client)
            assert drained["active_job"] is None and drained["paused"]
            assert account.repositories[THIRD].pull is not None
            assert len(turns(trace)) == 2
            assert git("show", "refs/heads/agent-worker/issue-1:feature.txt", cwd=local_repositories[THIRD]) == "feature"
            for job_id in (oldest, occupying[1]["job_id"]):
                details = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
                attempt = details["execution"]["attempts"][0]
                assert "account_changes" not in attempt
                assert attempt["usage"]["total_tokens"] == 120
            gate.touch()
            assert client.patch("/api/v1/worker", headers=AUTH, json={"paused": False}).status_code == 200
            wait_for(lambda: len(turns(trace)) == 4 and not active(client))
            second = next(turn["params"] for turn in turns(trace) if Path(turn["params"]["cwd"]).parent.name == "@2")
            assert second["model"] == "next-model"
            assert second["effort"] == "medium"
            assert sum(call == "notifications" for call in account.polls) >= 1
        finally:
            gate.touch()


def test_concurrency_setting_survives_an_older_runtime_settings_write(tmp_path: Path) -> None:
    database = tmp_path / "queue.sqlite3"
    store = Store(database)
    assert store.settings().max_concurrent_jobs == 1
    store.patch({"max_concurrent_jobs": 4, "interval": 10})
    with store.connection() as db:
        legacy_settings = json.loads(db.execute("SELECT runtime FROM service_settings").fetchone()[0])
        assert "max_concurrent_jobs" not in legacy_settings
        legacy_settings["interval"] = 25
        db.execute("UPDATE service_settings SET runtime=?", (json.dumps(legacy_settings),))
    settings = Store(database).settings()
    assert settings.max_concurrent_jobs == 4
    assert settings.interval == 25


def test_shutdown_waits_for_every_slot_and_its_publication(
    service_paths, fake_codex, local_repositories
) -> None:
    account = RepositoryAccount()
    account.names[SECOND] = 2
    store = Store(service_paths.database)
    store.patch({"max_concurrent_jobs": 2})
    trace, gate = fake_codex
    runtime = Runtime(service_paths, github=account)
    runtime.start()
    with ThreadPoolExecutor(max_workers=1) as pool:
        stopped = pool.submit(lambda: wait_for(lambda: len(turns(trace)) == 2))
        try:
            stopped.result(timeout=10)
            stopped = pool.submit(runtime.close)
            assert runtime.stopping.wait(3)
            release(gate, 1)
            wait_for(lambda: runtime.scheduler.repositories() == {2})
            assert not stopped.done()
            assert runtime.lease is not None
            assert account.repositories[FIRST].pull is not None
            release(gate, 2)
            stopped.result(timeout=8)
            assert runtime.lease is None
            assert account.repositories[SECOND].pull is not None
        finally:
            gate.touch()
            if not runtime.stopping.is_set():
                runtime.close()


def test_independent_repositories_can_publish_at_the_same_time(
    service_paths, fake_codex, local_repositories, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = RepositoryAccount()
    account.names[SECOND] = 2
    Store(service_paths.database).patch({"max_concurrent_jobs": 2})
    trace, gate = fake_codex
    publishing = threading.Barrier(3)
    command = workflow.command

    def synchronize_push(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "push"):
            publishing.wait(timeout=5)
        return command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", synchronize_push)
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 2)
            gate.touch()
            publishing.wait(timeout=5)
            wait_for(lambda: len(jobs(client)) == 2 and all(job["state"] == "review" for job in jobs(client)))
            assert account.repositories[FIRST].pull is not None
            assert account.repositories[SECOND].pull is not None
        finally:
            gate.touch()
            publishing.abort()


def test_same_repository_runs_two_issues_and_review_during_reconciliation(
    service_paths, fake_codex, local_repositories, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = RepositoryAccount()
    github = shared_repository(account, local_repositories, 3, 4, 5)
    github.unavailable.add(3)
    Store(service_paths.database).patch({"max_concurrent_jobs": 3})
    trace, gate = fake_codex
    publishing = threading.Barrier(3)
    command = workflow.command

    def synchronize_push(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "push"):
            publishing.wait(timeout=5)
        return command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", synchronize_push)
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 3)
            slots = active(client)
            assert {(slot["kind"], slot["issue"]) for slot in slots} == {("issue", 4), ("issue", 5), ("review", 2)}
            assert {slot["repository_id"] for slot in slots} == {1}
            assert status(client)["execution"]["available_slots"] == 0
            assert status(client)["errors"][FIRST] == "Issue context is temporarily unavailable"
            turn_by_checkout = {Path(turn["params"]["cwd"]).name: turn for turn in turns(trace)}
            assert set(turn_by_checkout) == {"issue-4", "issue-5", "review-pr-2"}
            assert len({turn["pid"] for turn in turn_by_checkout.values()}) == 1
            assert len({turn["params"]["threadId"] for turn in turn_by_checkout.values()}) == 3
            assert turn_by_checkout["review-pr-2"]["params"]["sandboxPolicy"]["type"] == "readOnly"

            paths = [Path(turn["params"]["cwd"]) for turn in turn_by_checkout.values()]
            change = paths[0] / "local-work"
            change.write_text("work in progress")
            with account.lock:
                github.unavailable.clear()
            assert client.post("/api/v1/repository-identities/1/reconciliation", headers=AUTH).status_code == 202
            wait_for(lambda: (status(client)["reconciliation"]["latest"] or {}).get("reconciliation_result") == "succeeded")
            assert {slot["job_id"] for slot in active(client)} == {slot["job_id"] for slot in slots}
            assert all((path / ".git").is_dir() for path in paths)
            assert change.read_text() == "work in progress"
            change.unlink()
            assert next(job for job in jobs(client) if job["issue"] == 3)["state"] == "queued"

            client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
            gate.touch()
            publishing.wait(timeout=5)
            wait_for(lambda: not active(client))
            assert set(github.workflow_pulls) == {104, 105}
            assert len(github.published) == 1
            assert github.published[0]["commit_id"] == github.request["head"]["sha"]
            for slot in slots:
                job_id = slot["job_id"]
                label = "review-pr" if slot["kind"] == "review" else "issue"
                thread_id = turn_by_checkout[f"{label}-{slot['issue']}"]["params"]["threadId"]
                directory = service_paths.state / "runs" / str(job_id)
                events = [json.loads(line) for line in (directory / "codex.log").read_text().splitlines()]
                assert {event["params"]["threadId"] for event in events if "threadId" in event.get("params", {})} == {thread_id}
                file = "review-result.json" if slot["kind"] == "review" else "result.json"
                assert (directory / file).is_file()
                details = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
                assert details["execution"]["attempts"][0]["usage"]["total_tokens"] == 120
        finally:
            gate.touch()
            publishing.abort()


@pytest.mark.parametrize("concurrency", [1, 2])
def test_reset_drains_selected_repository_and_other_repositories_can_claim(
    concurrency: int, service_paths, fake_codex, local_repositories,
) -> None:
    account = RepositoryAccount()
    github = shared_repository(account, local_repositories, 3, 4, 5)
    github.request["draft"] = True
    store = Store(service_paths.database)
    store.patch({"max_concurrent_jobs": concurrency, "interval": 1})
    trace, gate = fake_codex
    reset = "/api/v1/repository-identities/1/reconciliation?reset=true"

    def recovery(client) -> str | None:
        rows = client.get("/api/v1/repositories", headers=AUTH).json()
        return next(row["recovery_status"] for row in rows if row["github_id"] == 1)

    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == concurrency)
            slots = active(client)
            assert {slot["repository_id"] for slot in slots} == {1}
            for _ in range(2):
                assert client.post(reset, headers=AUTH).status_code == 202
            wait_for(lambda: recovery(client) == "waiting")
            for job in jobs(client):
                if job["state"] == "queued":
                    assert job["scheduling_reason"] == RECOVERY_BLOCKER
            with account.lock:
                account.names[SECOND] = 2
            client.post("/api/v1/repositories/refresh", headers=AUTH)
            client.patch("/api/v1/config", headers=AUTH, json={"max_concurrent_jobs": concurrency + 1})
            wait_for(lambda: len(turns(trace)) == concurrency + 1)
            assert {slot["repository_id"] for slot in active(client)} == {1, 2}
            release(gate, 2)
            wait_for(lambda: account.repositories[SECOND].pull is not None)
            if concurrency == 2:
                release_resource(gate, f"issue-{slots[0]['issue']}")
                wait_for(lambda: len(active(client)) == 1)
                assert recovery(client) == "waiting"
                assert len(turns(trace)) == 3
            client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
            release(gate, 1)
            wait_for(lambda: recovery(client) == "completed")
            assert not active(client)
            assert len(turns(trace)) == concurrency + 1
            assert set(github.workflow_pulls) == {100 + slot["issue"] for slot in slots}
            assert sum(job["state"] == "queued" and job["repo"] == FIRST for job in jobs(client)) == 3 - concurrency
        finally:
            gate.touch()


def test_review_rechecks_its_base_after_related_issue_push(
    service_paths, fake_codex, local_repositories, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = RepositoryAccount()
    github = shared_repository(account, local_repositories, 3)
    branch = "agent-worker/issue-3"
    github.request["base"]["ref"] = branch
    Store(service_paths.database).patch({"max_concurrent_jobs": 2})
    trace, gate = fake_codex
    at_push = threading.Event()
    allow_push = threading.Event()
    review_waiting = threading.Event()
    command = workflow.command
    context_guard = Runtime.context_guard

    def hold_push(*args: str, **kwargs: Any) -> str:
        if args[:2] != ("git", "push"):
            return command(*args, **kwargs)
        at_push.set()
        assert allow_push.wait(5)
        response = command(*args, **kwargs)
        new_base = git("rev-parse", branch, cwd=local_repositories[FIRST])
        with account.lock:
            github.request["base"]["sha"] = new_base
        return response

    @contextlib.contextmanager
    def observe_guard(runtime: Runtime, *resources: workflow.ResourceLocation):
        if resources == ((FIRST, "issue", 3),) and threading.current_thread().name == review_thread:
            review_waiting.set()
        with context_guard(runtime, *resources):
            yield

    review_thread = ""
    monkeypatch.setattr(workflow, "command", hold_push)
    monkeypatch.setattr(Runtime, "context_guard", observe_guard)
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 2)
            review_job = next(slot["job_id"] for slot in active(client) if slot["kind"] == "review")
            review_thread = f"codex-job-{review_job}"
            client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
            release_resource(gate, "issue-3")
            assert at_push.wait(5)
            release_resource(gate, "review-pr-2")
            assert review_waiting.wait(5)
            assert not github.published
            allow_push.set()
            wait_for(lambda: not active(client))
            assert not github.published
            assert {job["id"]: job["state"] for job in jobs(client)}[review_job] == "superseded"
            assert any(job["kind"] == "review" and job["state"] == "queued" for job in jobs(client))
            assert set(github.workflow_pulls) == {103}
        finally:
            allow_push.set()
            gate.touch()


def test_repository_removal_revokes_every_active_resource(
    service_paths, fake_codex, local_repositories,
) -> None:
    account = RepositoryAccount()
    github = shared_repository(account, local_repositories, 3)
    Store(service_paths.database).patch({"max_concurrent_jobs": 2})
    trace, gate = fake_codex
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 2)
            checkouts = [Path(turn["params"]["cwd"]) for turn in turns(trace)]
            assert client.patch("/api/v1/repository-identities/1/monitoring", headers=AUTH,
                                json={"enabled": False}).status_code == 200
            assert len(active(client)) == 2
            assert all((path / ".git").is_dir() for path in checkouts)
            gate.touch()
            wait_for(lambda: not active(client))
            assert {job["state"] for job in jobs(client)} == {"cancelled"}
            assert not github.workflow_pulls and not github.published
            assert not git("branch", "--list", "agent-worker/*", cwd=local_repositories[FIRST])
            assert (next(path for path in checkouts if path.name == "issue-3") / "feature.txt").is_file()
        finally:
            gate.touch()


def test_github_cooldown_retries_only_publication_and_keeps_slot(
    service_paths, fake_codex, local_repositories
) -> None:
    account = RepositoryAccount()
    account.limit_publication = True
    trace, gate = fake_codex
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 1)
            gate.touch()
            assert account.rate_limited.wait(5)
            wait_for(lambda: any(slot["phase"] == "publication cooldown" for slot in active(client)))
            assert len(turns(trace)) == 1
            paused = client.patch("/api/v1/worker", headers=AUTH, json={"paused": True}).json()
            assert paused["pause_pending"]
            wait_for(lambda: status(client)["paused"])
            assert account.repositories[FIRST].pull is not None
            assert len(turns(trace)) == 1
            assert jobs(client)[0]["state"] == "review"
        finally:
            gate.touch()


@pytest.mark.parametrize("change", ["blacklist", "revoke", "rename"])
def test_repository_admission_changes_block_publication(
    change, service_paths, fake_codex, local_repositories
) -> None:
    account = RepositoryAccount()
    trace, gate = fake_codex
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: len(turns(trace)) == 1)
            assert client.patch("/api/v1/worker", headers=AUTH, json={"paused": True}).status_code == 200
            if change == "blacklist":
                path = "/api/v1/repository-identities/1/monitoring"
                assert client.patch(path, headers=AUTH, json={"enabled": False}).status_code == 200
            else:
                with account.lock:
                    account.names.clear()
                    if change == "rename":
                        account.names["owner/renamed"] = 1
                        account.repositories["owner/renamed"] = account.repositories[FIRST]
                client.post("/api/v1/repositories/refresh", headers=AUTH)
                wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "inaccessible")
            assert active(client)[0]["repository_id"] == 1
            assert active(client)[0]["repository"] == FIRST
            gate.touch()
            wait_for(lambda: not active(client))
            assert account.repositories[FIRST].pull is None
            assert not git("branch", "--list", "agent-worker/issue-1", cwd=local_repositories[FIRST])
            if change == "rename":
                wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["name"] == "owner/renamed")
        finally:
            gate.touch()


def seed_jobs(store: Store, queue: Queue) -> dict[str, str]:
    generations = {FIRST: "a", SECOND: "b"}
    with store.connection() as db:
        db.executemany("INSERT INTO repositories (name, generation, state, error, approved_at, github_id) "
                       "VALUES (?, ?, 'ready', '', 0, ?)",
                       ((name, value, index) for index, (name, value) in enumerate(generations.items(), 1)))
    for repo, number, kind in [(FIRST, 1, "issue"), (FIRST, 2, "review"), (SECOND, 3, "issue")]:
        queue.enqueue({
            "repository": repo, "issue": {"number": number}, "kind": kind,
            "request_id": "review", "head_sha": "a", "base_sha": "b",
        })
    return generations


def test_resource_reservation_outlives_database_cancellation(tmp_path: Path) -> None:
    store = Store(tmp_path / "queue.sqlite3")
    queue = Queue(store.path, initialize=False)
    generations = seed_jobs(store, queue)
    with queue.db:
        queue.investigate(FIRST, 18, "closure")
    entered = {identifier: threading.Event() for identifier in (1, 2, 3, 4)}
    finish = {identifier: threading.Event() for identifier in (1, 2, 3, 4)}

    def execute(slot: ExecutionSlot) -> None:
        identifier = slot.job["id"]
        entered[identifier].set()
        assert finish[identifier].wait(5)
        execution = Queue(store.path, initialize=False, execution_only=True)
        try:
            execution.update(slot.job, "failed" if identifier in (1, 2) else "done")
        finally:
            execution.db.close()

    scheduler = JobScheduler(execute, lambda: None, lambda: None)
    config = {"max_concurrent_jobs": 2, "model": None, "reasoning_effort": None}
    try:
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert entered[1].wait(3) and entered[2].wait(3)
        assert [slot["job_id"] for slot in scheduler.snapshot()] == [1, 2]
        assert not scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert queue.db.execute("SELECT kind FROM investigations").fetchone()[0] == "closure"
        queue.cancel(FIRST, 1, "issue")
        queue.enqueue({"repository": FIRST, "issue": {"number": 1, "title": "Reassigned"}})
        finish[2].set()
        wait_for(lambda: not scheduler.owns(2))
        assert queue.state(2) == "failed"
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert entered[3].wait(3)
        finish[3].set()
        wait_for(lambda: not scheduler.owns(3))
        assert not scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert queue.state(4) == "queued"
        finish[1].set()
        wait_for(lambda: not scheduler.owns(1))
        assert queue.state(1) == "cancelled"
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert entered[4].wait(3)
    finally:
        for event in finish.values():
            event.set()
        scheduler.drain()
        queue.db.close()


def test_concurrent_queue_connections_claim_once_and_recover_all(tmp_path: Path) -> None:
    store = Store(tmp_path / "queue.sqlite3")
    queue = Queue(store.path, initialize=False)
    generations = seed_jobs(store, queue)
    with queue.db:
        # Exercise the database reservation independently of enqueue deduplication
        # and the in-memory scheduler lock.
        queue.db.execute("INSERT INTO jobs(repo, issue, fingerprint, context, state, kind) "
                         "SELECT repo, issue, fingerprint, context, 'queued', kind FROM jobs WHERE id=1")
    barrier = threading.Barrier(4)

    def claim() -> int | None:
        connection = Queue(store.path, initialize=False)
        try:
            barrier.wait(timeout=3)
            row = connection.claim(generations, set(), set(), execution_available=True)
            return row["id"] if row else None
        finally:
            connection.db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [pool.submit(claim) for _ in range(4)]
    assert {result.result() for result in results} == {1, 2, 3, None}
    for job_id in (1, 2, 3):
        queue.save_execution(job_id, {"attempts": [{"state": "running"}]})
    completed = tmp_path / "runs" / "1"
    completed.mkdir(parents=True)
    (completed / "result.json").write_text("{}")
    assert queue.recover_running() == 3
    assert queue.execution(1)["attempts"][0]["state"] == "completed"
    assert queue.execution(3)["attempts"][0]["state"] == "interrupted"
    assert queue.state(1) == queue.state(2) == queue.state(3) == "queued"
    assert queue.claim(generations, set(), set(), execution_available=True)["id"] == 1
    queue.cancel(FIRST, 1, "issue")
    assert queue.claim(generations, set(), set(), execution_available=True)["id"] == 2
    queue.db.close()


def test_investigations_hold_only_the_affected_resources(tmp_path: Path) -> None:
    store = Store(tmp_path / "queue.sqlite3")
    queue = Queue(store.path, initialize=False)
    try:
        generations = seed_jobs(store, queue)
        queue.enqueue({"repository": FIRST, "issue": {"number": 2}})
        queue.remember_association(FIRST, {"number": 1}, {"number": 2}, "fingerprint")
        with queue.db:
            queue.investigate(FIRST, 2, "pull")
            queue.investigate(SECOND, 3, "issue")
        reasons = queue.scheduling_reasons([1, 2, 3, 4], generations, set(), set(),
                                           slots_full=False, execution_blocker=None)
        for job_id in (1, 2, 3):
            assert reasons[job_id] == "Waiting for issue or pull request investigations"
        assert reasons[4] == "Waiting for the scheduler"
        assert queue.claim(generations, set(), set(), execution_available=True)["id"] == 4
        queue.resolve_investigation(FIRST, 2, "pull")
        assert queue.claim(generations, set(), set(), execution_available=True)["id"] == 1
        assert queue.claim(generations, set(), set(), execution_available=True)["id"] == 2
        assert queue.claim(generations, set(), set(), execution_available=True) is None
    finally:
        queue.db.close()

"""Scheduling and drain behavior with a shared fake App Server and local Git."""

# ruff: noqa: F811 (shared imported pytest fixtures)
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from agent_worker_service import workflow
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.managed_update import claim_lock, gate_path, write_json
from agent_worker_service.queue import Queue
from agent_worker_service.runtime import Runtime
from agent_worker_service.scheduler import ExecutionSlot, JobScheduler
from agent_worker_service.store import Store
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
            assert queued["scheduling_reason"] == "Another job owns this repository"
            assert active(client)[0]["state"] == "superseded"
            assert client.post("/api/v1/repository-identities/1/reconciliation", headers=AUTH).status_code == 202
            assert status(client)["reconciliation"]["pending"] == [FIRST]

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
            assert status(client)["reconciliation"]["pending"] == [FIRST]

            assert client.patch("/api/v1/config", headers=AUTH, json={"max_concurrent_jobs": 1}).status_code == 200
            assert status(client)["execution"]["available_slots"] == 0
            assert status(client)["execution"]["active_count"] == 2
            paused = client.patch("/api/v1/worker", headers=AUTH, json={"paused": True}).json()
            assert paused["pause_pending"]
            assert paused["execution"]["active_count"] == 2
            with claim_lock(service_paths.root):
                write_json(gate_path(service_paths.root), {"id": "test", "block_mutations": False})
            release(gate, 1)
            wait_for(lambda: len(active(client)) == 1)
            partial = status(client)
            assert partial["active_job"] == partial["execution"]["active_jobs"][0]["job_id"]
            assert not partial["update_quiescent"]
            assert len(turns(trace)) == 2
            assert account.repositories[FIRST].pull is None
            release(gate, 3)
            wait_for(lambda: status(client)["update_quiescent"])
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
            with claim_lock(service_paths.root):
                gate_path(service_paths.root).unlink()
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
            with claim_lock(service_paths.root):
                write_json(gate_path(service_paths.root), {"id": "test", "block_mutations": False})
            assert not status(client)["update_quiescent"]
            wait_for(lambda: status(client)["update_quiescent"])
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


def test_atomic_claim_and_repository_lock_outlive_database_cancellation(tmp_path) -> None:
    store = Store(tmp_path / "queue.sqlite3")
    queue = Queue(store.path, initialize=False)
    generations = seed_jobs(store, queue)
    with queue.db:
        queue.investigate(FIRST, 18, "closure")
    entered = {identifier: threading.Event() for identifier in (1, 2, 3)}
    finish = {identifier: threading.Event() for identifier in (1, 2, 3)}

    def execute(slot: ExecutionSlot) -> None:
        identifier = slot.job["id"]
        entered[identifier].set()
        assert finish[identifier].wait(5)
        execution = Queue(store.path, initialize=False, execution_only=True)
        try:
            execution.update(slot.job, "failed" if identifier == 1 else "done")
        finally:
            execution.db.close()

    scheduler = JobScheduler(execute, lambda: None, lambda: None)
    config = {"max_concurrent_jobs": 2, "model": None, "reasoning_effort": None}
    try:
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert entered[1].wait(3) and entered[3].wait(3)
        assert [slot["job_id"] for slot in scheduler.snapshot()] == [1, 3]
        assert queue.db.execute("SELECT kind FROM investigations").fetchone()[0] == "closure"
        queue.cancel(FIRST, 1, "issue")
        finish[3].set()
        wait_for(lambda: not scheduler.owns(3))
        assert not scheduler.claim(queue, config, generations, set(), execution_available=True)
        finish[1].set()
        wait_for(lambda: not scheduler.owns(1))
        assert scheduler.claim(queue, config, generations, set(), execution_available=True)
        assert entered[2].wait(3)
        assert queue.state(1) == "cancelled"
    finally:
        for event in finish.values():
            event.set()
        scheduler.drain()
        queue.db.close()


def test_concurrent_queue_connections_claim_once_and_recover_all(tmp_path) -> None:
    store = Store(tmp_path / "queue.sqlite3")
    queue = Queue(store.path, initialize=False)
    generations = seed_jobs(store, queue)
    barrier = threading.Barrier(3)

    def claim() -> int | None:
        connection = Queue(store.path, initialize=False)
        try:
            barrier.wait(timeout=3)
            row = connection.claim(generations, set(), set(), execution_available=True)
            return row["id"] if row else None
        finally:
            connection.db.close()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [pool.submit(claim) for _ in range(3)]
    assert {result.result() for result in results} == {None, 1, 3}
    for job_id in (1, 3):
        queue.save_execution(job_id, {"attempts": [{"state": "running"}]})
    completed = tmp_path / "runs" / "1"
    completed.mkdir(parents=True)
    (completed / "result.json").write_text("{}")
    assert queue.recover_running() == 2
    assert queue.execution(1)["attempts"][0]["state"] == "completed"
    assert queue.execution(3)["attempts"][0]["state"] == "interrupted"
    assert queue.state(1) == queue.state(3) == "queued"
    queue.db.close()

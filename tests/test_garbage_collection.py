"""Checkout cleanup and disk scheduling with real Git trees and fake GitHub."""

# ruff: noqa: F811 (shared imported pytest fixtures)
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_github_workflow import FakeGitHub, git, local_remote  # noqa: F401
from test_service import (  # noqa: F401
    AUTH,
    MANAGEMENT,
    REGISTER,
    fake_codex,
    service_paths,
    state,
    wait_for,
)

from agent_worker_service import storage, workflow
from agent_worker_service.checkout_files import CheckoutRoot, measure
from agent_worker_service.config import GIB, Paths
from agent_worker_service.garbage_collection import GarbageCollector, Request
from agent_worker_service.inventory import Inventory
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor
from agent_worker_service.runtime import Runtime
from agent_worker_service.scheduler import JobScheduler
from agent_worker_service.store import Store
from agent_worker_service.web import create_app

REPO = "owner/project"
BRANCH = "agent-worker/issue-1"
API = "/api/v1"


class StorageGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.branches: dict[str, str] = {}
        self.tags: dict[str, str] = {}
        self.unavailable = False
        self.verifying: threading.Event | None = None
        self.release: threading.Event | None = None
        self.remote: Path | None = None

    def items(self, path: str) -> list[dict[str, Any]]:
        if path.endswith("/git/matching-refs/tags"):
            return [{"ref": name, "object": {"sha": sha}} for name, sha in self.tags.items()]
        if path == f"repos/{REPO}/branches":
            if self.unavailable:
                raise RuntimeError("GitHub offline")
            if self.verifying is not None and threading.current_thread().name not in {
                "github-worker",
                "github-access",
            }:
                self.verifying.set()
                if self.release is not None:
                    assert self.release.wait(15)
            if self.remote is not None:
                rows = git(
                    "--git-dir",
                    str(self.remote),
                    "for-each-ref",
                    "--format=%(refname:short) %(objectname)",
                    "refs/heads",
                ).splitlines()
                self.branches = dict(row.split() for row in rows)
            return [
                {"name": name, "commit": {"sha": sha}, "protected": self.protected}
                for name, sha in self.branches.items()
            ]
        return super().items(path)

    def api(self, path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        if "/compare/" in path:
            return {"status": "diverged", "merge_base_commit": {}}
        value = super().api(path, method, body, pages)
        if path == f"repos/{REPO}/pulls/2" and method == "GET" and self.remote is not None:
            value = json.loads(json.dumps(value))
            value["head"].update(
                repo={"id": 1, "full_name": REPO},
                sha=git("--git-dir", str(self.remote), "rev-parse", BRANCH),
            )
            value["base"] = {
                "repo": {"id": 1, "full_name": REPO},
                "sha": git("--git-dir", str(self.remote), "rev-parse", "main"),
                "ref": "main",
            }
        return value


class Workspace:
    def __init__(self, path: Path) -> None:
        self.paths = Paths(path)
        self.paths.prepare()
        self.store = Store(self.paths.database)
        Inventory(self.store, {}, Redactor())
        self.github = StorageGitHub()
        self.changes: list[str] = []
        self.scheduler = JobScheduler(lambda slot: None, lambda: None, lambda: None)
        self.disk = storage.DiskMonitor(self.paths, lambda changed: None)
        self.stopping = threading.Event()
        self.recovered = threading.Event()
        self.recovered.set()
        self.collector = GarbageCollector(
            self.paths,
            self.store,
            self.github,
            self.scheduler,
            self.disk,
            Redactor(),
            self.changes.append,
            lambda checkout: nullcontext(True),
            self.stopping,
            self.recovered,
        )
        with self.store.connection() as db:
            db.execute(
                """
                INSERT INTO repositories(name, generation, state, error, approved_at, github_id, checkout_namespace)
                VALUES (?, 'approved', 'ready', '', 1, 1, '@1')
                """,
                (REPO,),
            )
            db.execute("INSERT INTO repository_aliases VALUES (1, ?)", (REPO,))

    def checkout(self, kind: str = "issue", *, legacy: bool = False, number: int = 1) -> Path:
        prefix = "issue" if kind == "issue" else "review-pr"
        path = self.paths.checkouts / (REPO if legacy else "@1") / f"{prefix}-{number}"
        path.parent.mkdir(parents=True, exist_ok=True)
        git("init", "--initial-branch=main", str(path))
        git("config", "user.name", "Developer", cwd=path)
        git("config", "user.email", "developer@example.test", cwd=path)
        git("remote", "add", "origin", f"https://github.com/{REPO}.git", cwd=path)
        (path / ".gitignore").write_text("venv/\n.venv/\n.tox/\nnode_modules/\n.pytest_cache/\nprivate/\n")
        (path / "README.md").write_text("Project\n")
        (path / "tox.ini").write_text("[tox]\n")
        package = path / "frontend"
        package.mkdir()
        (package / "package.json").write_text("{}")
        (package / "package-lock.json").write_text("{}")
        git("add", ".", cwd=path)
        git("commit", "-m", "Initial", cwd=path)
        self.github.branches["main"] = git("rev-parse", "HEAD", cwd=path)
        if kind == "issue":
            git("checkout", "-b", f"agent-worker/issue-{number}", cwd=path)
        else:
            git("checkout", "--detach", cwd=path)
        return path

    def job(
        self,
        status: str,
        *,
        kind: str = "issue",
        number: int = 1,
        execution: dict | None = None,
        pull: int | None = None,
    ) -> int:
        context = {
            "issue": {"number": number},
            "pull_request": {"number": pull} if pull else None,
        }
        with self.store.connection() as db:
            cursor = db.execute(
                "INSERT INTO jobs(repo, issue, fingerprint, context, state, kind, execution) VALUES (?,?,?,?,?,?,?)",
                (
                    REPO,
                    number,
                    "fingerprint",
                    json.dumps(context),
                    status,
                    kind,
                    json.dumps(execution) if execution else None,
                ),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def perform(self, trigger: str, *, bypass: bool = True) -> dict:
        self.collector.perform(Request(trigger, bypass), self.store.settings())
        key = "preview" if trigger == "preview" else "last_result"
        return self.collector.view()[key]


@pytest.fixture
def workspace(tmp_path: Path) -> Workspace:
    return Workspace(tmp_path / "service")


def python_environment(path: Path) -> Path:
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "python").symlink_to("/usr/bin/python3")
    (path / "pyvenv.cfg").write_text("home = /usr/bin\n")
    return path


def test_artifacts_require_markers_and_preserve_local_work(workspace: Workspace, tmp_path: Path) -> None:
    path = workspace.checkout()
    workspace.job("done")
    venv = python_environment(path / "venv")
    target = tmp_path / "outside"
    target.mkdir()
    (target / "valuable").write_text("keep")
    (path / ".venv").symlink_to(target, target_is_directory=True)
    tox = path / ".tox"
    python_environment(tox / "py314")
    (tox / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (tox / ".pkg-cpython311").mkdir()
    (tox / ".pkg-cpython311" / "file.lock").touch()
    (tox / "py314" / ".tox-info.json").write_text('{"ToxEnv":{"name":"py314","type":"VirtualEnvRunner"}}')
    node = path / "frontend" / "node_modules"
    (node / "react").mkdir(parents=True)
    (node / "react" / "package.json").write_text('{"name":"react","version":"1.0.0"}')
    lock = path / "frontend" / "package-lock.json"
    lock.write_text('{"lockfileVersion":3,"packages":{"node_modules/react":{"version":"1.0.0"}}}')
    git("add", str(lock), cwd=path)
    private = path / "private"
    private.mkdir()
    (private / "secrets").write_text("local")
    tracked = python_environment(path / "examples" / "venv")
    (tracked / "tracked").touch()
    git("add", "-f", str(tracked / "tracked"), cwd=path)
    git("commit", "-m", "Tracked environment content", cwd=path)
    (path / "README.md").write_text("Unpublished local source\n")

    assert workspace.perform("preview", bypass=False)["eligible_artifacts"] == 0
    preview = workspace.perform("preview")
    assert preview["eligible_artifacts"] == 3
    assert preview["eligible_checkouts"] == 0
    assert preview["protected_checkouts"] == 1
    assert preview["reclaimable_artifact_bytes"] > 0
    result = workspace.perform("manual")
    assert result["removed_artifacts"] == 3
    assert all(not directory.exists() for directory in (tox, node, venv))
    assert (target / "valuable").read_text() == "keep"
    assert (path / ".venv").is_symlink()
    assert (private / "secrets").read_text() == "local"
    assert (tracked / "tracked").exists()
    assert (path / "README.md").read_text() == "Unpublished local source\n"


@pytest.mark.parametrize("legacy", [False, True])
def test_published_checkout_cleanup_preserves_history_and_counts_artifacts_once(
    workspace: Workspace, legacy: bool
) -> None:
    path = workspace.checkout(legacy=legacy)
    artifact = python_environment(path / ".venv")
    job = workspace.job("done", execution={"publication_state": "done"})
    runs = workspace.paths.state / "runs" / str(job)
    runs.mkdir(parents=True)
    (runs / "result.json").write_text('{"status":"ready"}')
    assert workspace.perform("preview", bypass=False)["eligible_checkouts"] == 0
    preview = workspace.perform("preview")
    assert preview["eligible_checkouts"] == 1
    assert preview["eligible_artifacts"] == 0
    assert preview["reclaimable_artifact_bytes"] == 0
    assert preview["reclaimable_checkout_bytes"] > 0
    workspace.store.patch({"checkout_retention_hours": 0, "artifact_retention_hours": 0})
    result = workspace.perform("automatic", bypass=False)
    assert result["removed_checkouts"] == 1
    assert result["removed_artifacts"] == 0
    assert result["checkout_bytes"] == 0
    assert not path.exists()
    assert not artifact.exists()
    assert (runs / "result.json").is_file()
    assert workspace.store.job(job)["state"] == "done"
    assert workspace.perform("manual")["removed_checkouts"] == 0


@pytest.mark.parametrize("kind", ["issue", "review"])
def test_merged_implementation_and_completed_review(workspace: Workspace, kind: str) -> None:
    number = 1 if kind == "issue" else 2
    path = workspace.checkout(kind, number=number)
    latest = "review" if kind == "issue" else "reviewed"
    workspace.job(
        latest,
        kind=kind,
        number=number,
        pull=2 if kind == "issue" else None,
        execution={"publication_state": latest},
    )
    base = workspace.github.branches["main"]
    git("commit", "--allow-empty", "-m", "Published head", cwd=path)
    head = git("rev-parse", "HEAD", cwd=path)
    workspace.github.pull = {
        "number": 2,
        "state": "closed",
        "merged_at": "2026-01-01",
        "base": {"sha": base, "repo": {"id": 1}},
        "head": {"sha": head, "ref": BRANCH, "repo": {"id": 1}},
    }
    assert workspace.perform("manual")["removed_checkouts"] == 1
    assert not path.exists()


@pytest.mark.parametrize(
    "condition, reason",
    [
        ("queued", "is queued"),
        ("running", "is running"),
        ("failed", "is failed"),
        ("waiting", "is waiting"),
        ("interrupted", "interrupted execution"),
        ("saved", "unpublished saved result"),
        ("pending", "pending execution or publication"),
        ("commit", "unpublished local commits"),
        ("dangling", "unpublished local commits"),
        ("dirty", "uncommitted changes"),
        ("ignored", "ignored files"),
        ("offline", "GitHub offline"),
        ("tag", "unpublished local commits or tags"),
        ("unsafe-config", "unrecognized local configuration"),
    ],
)
def test_protects_checkouts_when_safety_cannot_be_proven(
    workspace: Workspace, condition: str, reason: str
) -> None:
    path = workspace.checkout()
    execution = {
        "interrupted": {"attempts": [{"state": "interrupted"}]},
        "pending": {"publication_state": "publication pending"},
    }.get(condition)
    job = workspace.job(
        (condition if condition in {"queued", "running", "failed", "waiting"} else "done"),
        execution=execution,
    )
    if condition == "saved":
        run = workspace.paths.state / "runs" / str(job)
        run.mkdir(parents=True)
        (run / "result.json").touch()
    if condition in {"commit", "dangling"}:
        git("commit", "--allow-empty", "-m", "Unpublished work", cwd=path)
        if condition == "dangling":
            git("reset", "--hard", "HEAD~1", cwd=path)
            git("reflog", "expire", "--expire=now", "--all", cwd=path)
    if condition == "dirty":
        (path / "README.md").write_text("Keep local changes")
    if condition == "ignored":
        (path / "private").mkdir()
        (path / "private" / "only-copy").touch()
    if condition == "tag":
        git("tag", "local", cwd=path)
    if condition == "unsafe-config":
        git("config", "core.fsmonitor", str(path / "unexpected-program"), cwd=path)
    workspace.github.unavailable = condition == "offline"
    result = workspace.perform("manual")
    assert result["removed_checkouts"] == 0
    assert result["protected_checkouts"] == 1
    assert any(reason in detail for detail in result["reasons"])
    assert path.is_dir()


def test_reservations_recheck_preview_and_allow_unrelated_claims(
    workspace: Workspace,
) -> None:
    path = workspace.checkout()
    artifact = python_environment(path / "venv")
    job = workspace.job("done")
    assert workspace.perform("preview")["eligible_checkouts"] == 1
    key = (1, "issue", 1)
    workspace.github.verifying = threading.Event()
    workspace.github.release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as threads:
        operation = threads.submit(workspace.perform, "manual")
        try:
            assert workspace.github.verifying.wait(5)
            assert workspace.scheduler.cleaning_resources() == {key}
            workspace.job("queued", number=2)
            with workspace.store.connection() as db:
                db.execute("UPDATE jobs SET state='queued' WHERE id=?", (job,))
            queue = Queue(workspace.paths.database, initialize=False)
            try:
                assert workspace.scheduler.claim(
                    queue,
                    {"max_concurrent_jobs": 2, "model": None, "reasoning_effort": None},
                    {REPO: "approved"},
                    set(),
                    execution_available=True,
                )
                assert queue.state(job) == "queued"
            finally:
                queue.db.close()
        finally:
            workspace.github.release.set()
        result = operation.result(timeout=10)
    assert result["removed_checkouts"] == 0
    assert artifact.is_dir()
    assert not workspace.scheduler.cleaning_resources()
    assert any("eligibility changed" in diagnostic for diagnostic in result["diagnostics"])


def test_active_slots_keep_artifacts_even_if_database_state_is_terminal(
    workspace: Workspace,
) -> None:
    path = workspace.checkout()
    artifact = python_environment(path / "venv")
    job = workspace.job("queued")
    started = threading.Event()
    finish = threading.Event()

    def hold(slot) -> None:
        started.set()
        assert finish.wait(10)

    workspace.scheduler.execute = hold
    queue = Queue(workspace.paths.database, initialize=False)
    try:
        assert workspace.scheduler.claim(
            queue,
            {"max_concurrent_jobs": 2, "model": None, "reasoning_effort": None},
            {REPO: "approved"},
            set(),
            execution_available=True,
        )
        assert started.wait(5)
        with workspace.store.connection() as db:
            db.execute("UPDATE jobs SET state='done' WHERE id=?", (job,))
        result = workspace.perform("manual")
        assert "Checkout is in use by an active job" in result["reasons"]
        assert artifact.is_dir()
    finally:
        finish.set()
        workspace.scheduler.drain()
        queue.db.close()


def test_restart_reports_unverified_staged_work_preserves_history_and_allows_recreation(
    workspace: Workspace,
) -> None:
    path = workspace.checkout()
    workspace.job("done")
    parts = ("@1", "issue-1")
    with (
        closing(CheckoutRoot(workspace.paths.checkouts)) as root,
        root.open(parts) as fd,
    ):
        snapshot = measure(fd, root.mount, checkout=True)
        pending = root.stage(parts, snapshot)
    assert not path.exists()
    result = workspace.perform("automatic")
    assert result["errors"] == 1
    assert (workspace.paths.checkouts / pending / "pending" / "README.md").is_file()
    assert workspace.checkout().is_dir()
    assert workspace.collector.read_last_result()["errors"] == 1


def test_warning_recovery_filesystems_and_pressure_cooldown(
    workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = {"checkouts": 3, "state": 9}

    def capacity(path: Path) -> storage.Filesystem:
        free = available[path.name] * GIB
        return storage.Filesystem(1 if path.name == "checkouts" else 2, 20 * GIB, 20 * GIB - free, free)

    monkeypatch.setattr(storage, "filesystem", capacity)
    settings = workspace.store.settings()
    assert workspace.disk.sample(settings).level == "warning"
    assert workspace.disk.status.execution_blocker is None
    available.update(checkouts=9, state=1)
    assert workspace.disk.sample(settings).level == "critical"
    assert workspace.disk.status.view()["state_separate"]
    assert workspace.disk.status.recovery_available
    now = time.time()
    collector = workspace.collector
    assert collector.next_request(settings, now) == Request("disk pressure")
    collector.last_result = {"finished_at": now, "trigger": "disk pressure"}
    collector.last_scan = now
    assert collector.next_request(settings, now + 30) is None
    assert collector.next_request(settings, now + settings.gc_interval) == Request("disk pressure")
    disabled = workspace.store.patch({"automatic_gc_enabled": False})
    assert collector.next_request(disabled, now + settings.gc_interval) == Request("inventory")
    assert workspace.disk.status.level == "critical"
    available.update(state=9)
    assert workspace.disk.sample(settings).level == "normal"


def test_storage_api_settings_preview_confirmation_and_live_events(
    service_paths: Paths,
) -> None:
    github = StorageGitHub()
    runtime = Runtime(service_paths, github=github)
    with TestClient(create_app(service_paths, runtime=runtime)) as client:
        assert client.get(API + "/storage", headers=REGISTER).status_code == 401
        assert client.post(API + "/storage/preview", auth=("admin", MANAGEMENT), json={}).status_code == 403
        assert client.patch(API + "/config", headers=AUTH, json={"gc_interval": 0}).status_code == 422
        assert (
            client.patch(API + "/config", headers=AUTH, json={"low_disk_warning_gib": 1}).status_code == 422
        )
        updated = client.patch(
            API + "/config",
            headers=AUTH,
            json={
                "automatic_gc_enabled": False,
                "artifact_retention_hours": 7,
                "minimum_free_space_gib": 0.25,
            },
        )
        assert updated.status_code == 200
        assert Store(service_paths.database).settings().artifact_retention_hours == 7

        def storage_view() -> dict:
            return client.get(API + "/storage", headers=AUTH).json()

        wait_for(lambda: storage_view()["inventory"] and not storage_view()["operation"])
        with client.websocket_connect(API + "/ws", headers=AUTH | {"Origin": "http://testserver"}) as socket:
            assert socket.receive_json()["types"] == ["sync"]
            assert (
                client.post(
                    API + "/storage/preview",
                    headers=AUTH,
                    json={"bypass_retention": True},
                ).status_code
                == 202
            )
            assert any("storage.changed" in socket.receive_json()["types"] for _ in range(5))
            preview = wait_for(lambda: storage_view()["preview"])
            assert preview["bypass_retention"] is True
            assert (
                client.post(
                    API + "/storage/cleanup",
                    headers=AUTH,
                    json={"preview_id": preview["id"], "confirmed": False},
                ).status_code
                == 422
            )
            numeric_confirmation = {"preview_id": preview["id"], "confirmed": 1}
            assert (
                client.post(API + "/storage/cleanup", headers=AUTH, json=numeric_confirmation).status_code
                == 422
            )
            confirm = {"preview_id": preview["id"], "confirmed": True}
            assert client.post(API + "/storage/cleanup", headers=AUTH, json=confirm).status_code == 202
            assert client.post(API + "/storage/cleanup", headers=AUTH, json=confirm).status_code == 409

            def manual_result() -> dict | None:
                result = storage_view()["last_result"]
                return result if result and result["trigger"] == "manual" else None

            result = wait_for(manual_result)
            assert result["available_bytes"] > 0


def test_scheduler_blocks_new_codex_turns_then_resumes(
    service_paths: Paths,
    fake_codex,
    local_remote: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = StorageGitHub()
    github.remote = local_remote
    free = 1

    def capacity(path: Path) -> storage.Filesystem:
        return storage.Filesystem(path.stat().st_dev, 20 * GIB, (20 - free) * GIB, free * GIB)

    monkeypatch.setattr(storage, "filesystem", capacity)
    runtime = Runtime(service_paths, github=github)
    with TestClient(create_app(service_paths, runtime=runtime)) as client:
        wait_for(lambda: client.get(API + "/repositories", headers=AUTH).json())
        wait_for(lambda: state(client, "queued"))
        wait_for(
            lambda: "Insufficient disk space"
            in ((state(client, "queued") or {}).get("scheduling_reason") or "")
        )
        assert not trace.exists()
        wait_for(lambda: runtime.garbage and runtime.garbage.view()["last_result"])
        assert runtime.garbage.view()["last_result"]["trigger"] == "disk pressure"
        assert state(client, "queued")
        free = 6
        runtime.disk.sample(runtime.store.settings())
        wait_for(lambda: state(client, "review"))
        assert len(trace.read_text().splitlines()) == 1


def test_cleanup_recreates_checkout_for_new_feedback_without_repeating_publication(
    service_paths: Paths,
    local_remote: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = StorageGitHub()
    github.remote = local_remote
    original = workflow.command

    def checkout_command(*args: str, **kwargs: Any) -> str:
        result = original(*args, **kwargs)
        if args[:2] == ("git", "clone"):
            git(
                "remote",
                "set-url",
                "origin",
                f"https://github.com/{REPO}.git",
                cwd=Path(args[-1]),
            )
        return result

    # Keep a canonical clone URL in the fixture, using a local-only rewrite
    # for the workflow's fetches. Garbage collection uses only GitHub reads.
    def local_transport(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "fetch"):
            return original(
                "git",
                "-c",
                f"url.{local_remote}.insteadOf=https://github.com/{REPO}.git",
                *args[1:],
                **kwargs,
            )
        return checkout_command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", local_transport)
    monkeypatch.setattr(
        storage,
        "filesystem",
        lambda path: storage.Filesystem(path.stat().st_dev, 20 * GIB, 10 * GIB, 10 * GIB),
    )

    class CommentOnly:
        def issue(self, workdir: Path, context: dict, directory: Path, config: dict) -> dict:
            executions.append(workdir)
            return {"status": "ready", "title": "Result", "message": "Published result"}

    executions: list[Path] = []

    def preview_and_confirm(client: TestClient) -> None:
        def view() -> dict:
            return client.get(API + "/storage", headers=AUTH).json()

        wait_for(lambda: view()["inventory"] and not view()["operation"])
        assert (
            client.post(API + "/storage/preview", headers=AUTH, json={"bypass_retention": True}).status_code
            == 202
        )
        preview = wait_for(lambda: view()["preview"])
        assert preview["eligible_checkouts"] == 1
        github.verifying = threading.Event()
        github.release = threading.Event()
        try:
            assert (
                client.post(
                    API + "/storage/cleanup",
                    headers=AUTH,
                    json={
                        "confirmed": True,
                        "preview_id": preview["id"],
                    },
                ).status_code
                == 202
            )
            assert github.verifying.wait(8)
            assert (
                client.post(API + "/repository-identities/1/reconciliation", headers=AUTH).status_code == 202
            )
            wait_for(
                lambda: (
                    client.get(API + "/status", headers=AUTH).json()["reconciliation"]["latest"] or {}
                ).get("reconciliation_result")
                == "succeeded"
            )
            runtime = client.app.state.runtime
            started = time.time()
            assert client.post(API + "/repositories/refresh", headers=AUTH).status_code == 202
            wait_for(lambda: runtime.inventory.last_discovery() > started)

            def effective_agent() -> str | None:
                config = client.get(API + "/config", headers=AUTH).json()
                return (config["effective"] or {}).get("agent_id")

            assert (
                client.patch(API + "/config", headers=AUTH, json={"agent_id": "storage-test"}).status_code
                == 200
            )
            wait_for(lambda: effective_agent() == "storage-test")
            assert client.patch(API + "/config", headers=AUTH, json={"agent_id": None}).status_code == 200
            wait_for(lambda: effective_agent() is None)
        finally:
            github.release.set()
        changed = wait_for(
            lambda: (view()["last_result"] or {}).get("trigger") == "manual" and view()["last_result"]
        )
        # Reconciliation added the remote publication marker to local job
        # history, so the first cleanup defers rather than using its old view.
        assert changed["removed_checkouts"] == 0
        assert any("eligibility changed" in diagnostic for diagnostic in changed["diagnostics"])
        github.verifying = None
        assert (
            client.post(API + "/storage/preview", headers=AUTH, json={"bypass_retention": True}).status_code
            == 202
        )
        preview = wait_for(lambda: view()["preview"])
        assert (
            client.post(
                API + "/storage/cleanup",
                headers=AUTH,
                json={
                    "confirmed": True,
                    "preview_id": preview["id"],
                },
            ).status_code
            == 202
        )
        second = wait_for(
            lambda: (view()["last_result"] or {}).get("finished_at", 0) > changed["finished_at"]
            and view()["last_result"]
        )
        assert second["removed_checkouts"] == 1

    with TestClient(
        create_app(
            service_paths,
            runtime=Runtime(service_paths, github=github, executor=CommentOnly()),
        )
    ) as client:
        wait_for(lambda: state(client, "done"))
        checkout = executions[0]
        preview_and_confirm(client)
        assert not checkout.exists()
        assert len(executions) == 1
        assert sum("Published result" in comment["body"] for comment in github.comments[1]) == 1

    restarted = time.time()
    with TestClient(
        create_app(
            service_paths,
            runtime=Runtime(service_paths, github=github, executor=CommentOnly()),
        )
    ) as client:
        assert client.post(API + "/polls", headers=AUTH).status_code == 202
        wait_for(lambda: (client.get(API + "/status", headers=AUTH).json().get("last_poll") or 0) > restarted)
        assert len(executions) == 1
        assert not checkout.exists()
        github.comments[1].append(
            {
                "id": 700,
                "body": "Please follow up",
                "user": {"login": "manager"},
                "created_at": "2026-12-27T23:11:00Z",
            }
        )
        github.issue.update(comments=len(github.comments[1]), updated_at="2026-12-27T23:11:00Z")
        assert client.post(API + "/polls", headers=AUTH).status_code == 202
        wait_for(lambda: len(executions) == 2 and state(client, "done"))
        assert checkout.is_dir()
        assert sum("Published result" in comment["body"] for comment in github.comments[1]) == 2


def test_saved_result_can_publish_without_codex_at_critical_space(
    service_paths: Paths,
    fake_codex,
    local_remote: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, _ = fake_codex
    github = StorageGitHub()
    github.remote = local_remote

    def low_space(path: Path) -> storage.Filesystem:
        return storage.Filesystem(path.stat().st_dev, 20 * GIB, 19 * GIB, GIB)

    monkeypatch.setattr(storage, "filesystem", low_space)
    runtime = Runtime(service_paths, github=github)
    with TestClient(create_app(service_paths, runtime=runtime)) as client:
        job = wait_for(lambda: state(client, "queued"))
        path = service_paths.checkouts / "@1" / "issue-1"
        git("clone", str(local_remote), str(path))
        git("checkout", "-b", BRANCH, cwd=path)
        run = service_paths.state / "runs" / str(job["id"])
        run.mkdir(parents=True)
        (run / "result.json").write_text(
            json.dumps({"status": "ready", "title": "Saved", "message": "Recovered"})
        )
        runtime.scheduler_wake.set()
        wait_for(lambda: state(client, "done"))
        assert not trace.exists()
        assert runtime.disk.status.level == "critical"
        assert any("Recovered" in comment["body"] for comment in github.comments[1])


def test_artifact_becoming_tracked_during_scan_is_preserved(
    workspace: Workspace,
) -> None:
    path = workspace.checkout()
    artifact = python_environment(path / "venv")
    workspace.job("done")
    git("commit", "--allow-empty", "-m", "Unpublished work", cwd=path)
    workspace.github.verifying = threading.Event()
    workspace.github.release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as threads:
        operation = threads.submit(workspace.perform, "manual")
        try:
            assert workspace.github.verifying.wait(5)
            git("add", "-f", str(artifact / "pyvenv.cfg"), cwd=path)
        finally:
            workspace.github.release.set()
        result = operation.result(timeout=10)
    assert result["removed_artifacts"] == 0
    assert (artifact / "pyvenv.cfg").is_file()
    assert any("tracked files" in diagnostic for diagnostic in result["diagnostics"])


def test_cleanup_error_leaves_safe_staging_and_other_directories_are_removed(
    workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = workspace.checkout(number=1)
    workspace.github.branches[BRANCH] = git("rev-parse", "HEAD", cwd=first)
    second = workspace.checkout(number=2)
    workspace.job("done", number=1)
    workspace.job("done", number=2)
    original = CheckoutRoot.finish

    def fail_first(root: CheckoutRoot, name: str, parts: tuple[str, ...], tree, **options) -> None:
        if parts[-1] == "issue-1":
            raise PermissionError("test cleanup permission failure")
        original(root, name, parts, tree, **options)

    monkeypatch.setattr(CheckoutRoot, "finish", fail_first)
    result = workspace.perform("automatic")
    assert result["removed_checkouts"] == 1
    assert result["errors"] == 1
    assert not first.exists()
    assert not second.exists()
    assert list(workspace.paths.checkouts.glob(".aws-gc-*/pending/README.md"))
    assert not workspace.scheduler.cleaning_resources()


def test_approved_staging_can_be_reclaimed_after_restart(workspace: Workspace) -> None:
    path = workspace.checkout()
    parts = ("@1", "issue-1")
    with closing(CheckoutRoot(workspace.paths.checkouts)) as root, root.open(parts) as fd:
        snapshot = measure(fd, root.mount, checkout=True)
        name = root.stage(parts, snapshot)
    stage = workspace.paths.checkouts / name
    (stage / "pending").rename(stage / "ready")
    result = workspace.perform("automatic")
    assert result["errors"] == 0
    assert result["estimated_reclaimed_bytes"] >= snapshot.bytes
    assert not stage.exists()
    assert not path.exists()


def test_unmonitored_checkout_can_be_removed_but_namespace_links_are_preserved(
    workspace: Workspace,
    tmp_path: Path,
) -> None:
    checkout = workspace.checkout()
    workspace.job("cancelled")
    with workspace.store.connection() as db:
        db.execute("UPDATE repositories SET blacklisted=1 WHERE github_id=1")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "work.txt").write_text("only copy")
    link = checkout.with_name("issue-2")
    link.symlink_to(outside, target_is_directory=True)
    workspace.job("done", number=2)
    result = workspace.perform("automatic")
    assert result["removed_checkouts"] == 1
    assert result["protected_checkouts"] == 1
    assert not checkout.exists()
    assert link.is_symlink()
    assert (outside / "work.txt").read_text() == "only copy"


def test_empty_directories_do_not_protect_complete_checkout(workspace: Workspace) -> None:
    path = workspace.checkout()
    workspace.job("done")
    (path / "private" / "empty").mkdir(parents=True)
    (path / "empty" / ".git").mkdir(parents=True)
    assert workspace.perform("manual")["removed_checkouts"] == 1
    assert not path.exists()


def create_virtualenv(path: Path) -> None:
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(path)], check=True, timeout=60)


def test_cleanup_real_virtualenv_with_tool_lock(workspace: Workspace) -> None:
    path = workspace.checkout()
    workspace.job("done")
    environment = path / ".venv"
    create_virtualenv(environment)
    (environment / ".lock").touch()
    (path / "README.md").write_text("In-progress implementation")
    result = workspace.perform("manual")
    assert result["removed_artifacts"] == 1
    assert not environment.exists()
    assert (path / "README.md").read_text() == "In-progress implementation"


def test_cleanup_real_tox_with_build_and_bootstrap_locks(workspace: Workspace) -> None:
    tox = shutil.which("tox")
    if tox is None:
        pytest.skip("tox executable is required for the tool integration test")
    path = workspace.checkout()
    workspace.job("done")
    (path / "tox.ini").write_text("[testenv]\npackage = skip\ncommands = python -V\n")
    subprocess.run(
        [tox, "run", "-e", "py", "--no-provision", "-c", str(path / "tox.ini")],
        cwd=path,
        check=True,
        timeout=60,
    )
    environment = path / ".tox"
    assert (environment / "py" / ".tox-info.json").is_file()
    (environment / "py.lock").touch()
    bootstrap = environment / ".virtualenv-bootstrap"
    bootstrap.mkdir()
    create_virtualenv(bootstrap / "0123456789abcdef")
    (bootstrap / "0123456789abcdef.lock").touch()
    package_staging = environment / ".tmp" / "package" / "1"
    package_staging.mkdir(parents=True)
    (package_staging / "file.lock").touch()
    result = workspace.perform("manual")
    assert result["removed_artifacts"] == 1
    assert not environment.exists()
    assert (path / "tox.ini").is_file()


def test_cleanup_real_npm_install_with_inert_git_fixture(workspace: Workspace) -> None:
    npm = shutil.which("npm")
    if npm is None:
        pytest.skip("npm executable is required for the tool integration test")
    path = workspace.checkout()
    workspace.job("done")
    frontend = path / "frontend"
    dependency = frontend / "dependency"
    dependency.mkdir()
    (dependency / "package.json").write_text('{"name":"fixture-package","version":"1.0.0"}')
    npm_options = [
        "--offline",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
        "--cache",
        str(workspace.paths.root / "npm"),
    ]
    subprocess.run([npm, "pack", *npm_options, "./dependency"], cwd=frontend, check=True, timeout=60)
    (frontend / "package.json").write_text(
        '{"name":"example","version":"1.0.0","dependencies":{"fixture-package":"file:fixture-package-1.0.0.tgz"}}'
    )
    subprocess.run([npm, "install", *npm_options], cwd=frontend, check=True, timeout=60)
    git("add", "frontend", cwd=path)
    git("commit", "-m", "Track dependency lockfile", cwd=path)
    workspace.github.branches[BRANCH] = git("rev-parse", "HEAD", cwd=path)
    modules = frontend / "node_modules"
    installed = modules / "fixture-package"
    assert (installed / "package.json").is_file()
    # npm's generated lock is optional. Verify against the tracked lock and
    # installed package manifests, including packages containing test data.
    (modules / ".package-lock.json").unlink(missing_ok=True)
    (modules / ".vite-temp").mkdir()
    fixture = installed / ".git"
    fixture.mkdir()
    (fixture / "fixture.txt").write_text("Sample data for dependency tests")
    assert workspace.perform("preview")["eligible_checkouts"] == 1
    (path / "README.md").write_text("Preserve checkout for another turn")
    manual_package = modules / "manual-package"
    manual_package.mkdir()
    local_work = manual_package / "only-copy.txt"
    local_work.write_text("Preserve manually added files")
    assert workspace.perform("manual")["removed_artifacts"] == 0
    assert local_work.read_text() == "Preserve manually added files"
    local_work.unlink()
    manual_package.rmdir()
    result = workspace.perform("manual")
    assert result["removed_artifacts"] == 1
    assert not modules.exists()
    assert (frontend / "package-lock.json").is_file()


@pytest.mark.parametrize("layout", ["checkout", "bare", "gitfile"])
def test_real_nested_git_state_protects_artifact(workspace: Workspace, layout: str) -> None:
    path = workspace.checkout()
    workspace.job("done")
    environment = python_environment(path / ".venv")
    project = environment / "lib" / "dependency"
    project.mkdir(parents=True)
    if layout == "gitfile":
        (project / ".git").write_text("gitdir: /some/other/worktree\n")
    elif layout == "bare":
        git("init", "--bare", str(project))
    else:
        git("init", str(project))
        (project / "only-copy").write_text("Unpublished local development")
        git("add", "only-copy", cwd=project)
        git(
            "-c",
            "user.name=Developer",
            "-c",
            "user.email=developer@example.com",
            "commit",
            "-m",
            "Local change",
            cwd=project,
        )
    result = workspace.perform("manual")
    assert result["removed_artifacts"] == 0
    assert result["removed_checkouts"] == 0
    assert "Checkout contains a nested Git repository" in result["reasons"]
    assert project.exists()

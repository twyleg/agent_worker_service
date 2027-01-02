"""End-to-end service tests with fake GitHub, real local Git and a fake Codex CLI."""
from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from agent_worker_service import __version__, cli, resource_usage, web, workflow
from agent_worker_service.config import Identity, Paths
from agent_worker_service.git_operations import atomic_json
from agent_worker_service.github_client import GitHubHTTPError
from agent_worker_service.runtime import Runtime
from agent_worker_service.store import Store
from agent_worker_service.version_info import RUNNING_SOFTWARE, STARTUP_LOG_PREFIX
from test_github_workflow import FakeGitHub, git, local_remote  # noqa: F401
from test_github_reviews import review_environment  # noqa: F401

REPO = "owner/project"
MANAGEMENT = "test-management-secret"
REGISTRATION = "test-registration-secret"
MACHINE = "test-machine-secret"
MANAGER = "test-manager-secret"
AUTH = {"Authorization": f"Bearer {MANAGEMENT}"}
REGISTER = {"Authorization": f"Bearer {REGISTRATION}"}
REGISTRATION_BODY = {"repository": REPO, "manager": "manager", "developer": "developer"}

FAKE_CODEX = r"""#!/usr/bin/env python3
import json, os, sys, time, threading, uuid
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0")
    sys.exit(0)
assert sys.argv[1:] == ["app-server"]
trace = Path(os.environ["CODEX_TRACE"])
gate = Path(os.environ["CODEX_GATE"])
history_path = trace.with_suffix(".history")
threads = json.loads(history_path.read_text()) if history_path.exists() else {}
lock = threading.RLock()
rpc_path = trace.with_suffix(".rpc")
cancelled = set()

def send(message):
    with lock:
        print(json.dumps(message), flush=True)

def reply(request, result):
    send({"id": request["id"], "result": result})

def event(method, params):
    send({"method": method, "params": params})

def save():
    with lock:
        history_path.write_text(json.dumps(threads))

def run_turn(params, thread_id, turn_id):
    thread = threads[thread_id]
    turn = thread["thread"]["turns"][-1]
    prompt = params["input"][0]["text"]
    mode = next((name for name in ("failed", "interrupted", "malformed", "missing", "waiting", "disconnect")
                 if f'"test_mode": "{name}"' in prompt), None)
    scope = {"threadId": thread_id, "turnId": turn_id}
    with trace.open("a") as out:
        out.write(json.dumps({"params": params, "prompt": prompt, "pid": os.getpid()}) + "\n")
    event("turn/started", {"threadId": thread_id, "turn": turn})
    event("turn/plan/updated", dict(scope, plan=[{"step": "Inspect checkout", "status": "completed"}, {"step": "Implement", "status": "inProgress"}]))
    event("item/started", dict(scope, item={"id": "progress", "type": "agentMessage", "phase": "commentary", "text": ""}))
    event("item/agentMessage/delta", dict(scope, itemId="progress", delta="Checking the checkout "))
    event("item/completed", dict(scope, item={"id": "progress", "type": "agentMessage", "phase": "commentary", "text": "Checking the checkout."}))
    item = {"id": "command", "type": "commandExecution", "command": "test"}
    event("item/started", dict(scope, item=item))
    event("item/commandExecution/outputDelta", dict(scope, itemId="command", delta="Codex <script>untrusted</script> test-machine-"))
    event("item/commandExecution/outputDelta", dict(scope, itemId="command", delta="secret test-management-secret\n"))
    if mode == "disconnect":
        os._exit(9)
    checkout = Path(params["cwd"])
    repo_gate = gate.with_name(gate.name + "-" + checkout.parent.name)
    resource_gate = gate.with_name(repo_gate.name + "-" + checkout.name)
    while not gate.exists() and not repo_gate.exists() and not resource_gate.exists():
        if turn_id in cancelled:
            turn["status"] = "interrupted"
            save()
            event("turn/completed", {"threadId": thread_id, "turn": turn})
            return
        time.sleep(0.03)
    if mode in ("failed", "interrupted"):
        turn.update(status=mode, error={"message": "mock execution failure"})
        save()
        event("turn/completed", {"threadId": thread_id, "turn": turn})
        return
    event("item/completed", dict(scope, item={**item, "status": "completed", "exitCode": 0, "durationMs": 25}))
    if params["sandboxPolicy"]["type"] != "readOnly":
        feature = Path(params["cwd"]) / "feature.txt"
        feature.write_text((feature.read_text() if feature.exists() else "") + "feature\n")
        event("item/completed", dict(scope, item={"id": "patch", "type": "fileChange", "status": "completed", "changes": [{"path": str(feature), "kind": {"type": "add"}, "diff": "@@ -0,0 +1 @@\n+feature\n"}]}))
        event("turn/diff/updated", dict(scope, diff="diff --git a/feature.txt b/feature.txt\n@@ -0,0 +1 @@\n+feature\n"))
        result = {"title": "Implement feature", "message": "Implemented and tested.", "status": "ready"}
    else:
        result = {"summary": "Reviewed", "findings": []}
    last = {"inputTokens": 100, "cachedInputTokens": 80, "outputTokens": 20, "reasoningOutputTokens": 0, "totalTokens": 120}
    total = {k: v * len(thread["thread"]["turns"]) for k, v in last.items()}
    event("thread/tokenUsage/updated", dict(scope, tokenUsage={"total": total, "last": last}))
    event("turn/plan/updated", dict(scope, plan=[{"step": "Inspect checkout", "status": "completed"}, {"step": "Implement", "status": "completed"}]))
    event("item/agentMessage/delta", dict(scope, itemId="message", delta="Final test-registration-secret"))
    if mode == "waiting":
        result = {"title": "Question", "message": "Please clarify", "status": "waiting"}
    text = "not-json" if mode == "malformed" else json.dumps(result)
    item = {"id": "answer", "type": "agentMessage", "phase": "final_answer", "text": text}
    if mode != "missing":
        event("item/completed", dict(scope, item=item))
    turn.update(status="completed", items=[] if mode == "missing" else [item])
    save()
    event("turn/completed", {"threadId": thread_id, "turn": turn})

for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    params = request.get("params", {})
    with rpc_path.open("a") as out:
        out.write(json.dumps({"pid": os.getpid(), "method": method, "params": params}) + "\n")
    if method == "initialize":
        reply(request, {"userAgent": "agent-worker-service/0.180.0"})
    elif method == "initialized":
        pass
    elif method == "config/read":
        reply(request, {"config": {"model": "default-model", "model_reasoning_effort": "medium"}})
    elif method == "model/list":
        reply(request, {"data": [{"model": "default-model", "isDefault": True, "defaultReasoningEffort": "medium"},
                                 {"model": "next-model", "defaultReasoningEffort": "high"}]})
    elif method == "account/read":
        reply(request, {"account": {"type": "chatgpt", "planType": "plus", "email": "private@example.test"}, "requiresOpenaiAuth": True})
    elif method == "account/rateLimits/read":
        reply(request, {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 2000000000}}})
    elif method in ("thread/start", "thread/resume"):
        thread_id = params.get("threadId") or str(uuid.uuid4())
        thread = threads.setdefault(thread_id, {"thread": {"id": thread_id, "turns": [], "cwd": params["cwd"], "status": {"type": "idle"}}})
        thread.setdefault("model", params.get("model") or "default-model")
        thread.setdefault("reasoningEffort", params["config"].get("model_reasoning_effort", "medium"))
        thread.update(cwd=params["cwd"], approvalPolicy=params["approvalPolicy"], sandbox={"type": {
                          "read-only": "readOnly", "workspace-write": "workspaceWrite", "danger-full-access": "dangerFullAccess"}[params["sandbox"]], "networkAccess": False, "excludeSlashTmp": True, "excludeTmpdirEnvVar": True})
        save()
        reply(request, thread)
    elif method == "thread/read":
        if params["threadId"] in threads:
            reply(request, {"thread": threads[params["threadId"]]["thread"]})
        else:
            send({"id": request["id"], "error": {"code": -32600, "message": "Thread unavailable"}})
    elif method == "thread/turns/list":
        reply(request, {"data": threads[params["threadId"]]["thread"]["turns"][-1:]})
    elif method == "turn/start":
        thread_id = params["threadId"]
        turn_id = str(uuid.uuid4())
        turn = {"id": turn_id, "status": "inProgress", "items": [], "clientTurnId": params.get("clientUserMessageId")}
        threads[thread_id]["thread"]["turns"].append(turn)
        save()
        if '"test_mode": "lost_response"' in params["input"][0]["text"]:
            # The server accepted and completed the turn but its response was lost.
            turn["status"] = "completed"
            save()
            os._exit(9)
        reply(request, {"turn": turn})
        threading.Thread(target=run_turn, args=(params, thread_id, turn_id), daemon=True).start()
    elif method == "turn/interrupt":
        cancelled.add(params["turnId"])
        reply(request, {})
    else:
        reply(request, {})
"""

def setup_paths(root: Path, *, unrestricted=True) -> Paths:
    paths = Paths(root)
    paths.prepare()
    atomic_json(paths.identity, Identity(developer="developer", manager="manager", allow_unrestricted=unrestricted).model_dump())
    for path, token in ((paths.machine_token, MACHINE), (paths.management_token, MANAGEMENT), (paths.registration_token, REGISTRATION)):
        path.write_text(token + "\n")
        path.chmod(0o600)
    return paths


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.025)
    raise AssertionError("Timed out waiting for service condition")


def state(client: TestClient, name: str):
    data = client.get("/api/v1/jobs", headers=AUTH).json()
    return data["items"][0] if data["items"] and data["items"][0]["state"] == name else None


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "codex"
    executable.write_text(FAKE_CODEX)
    executable.chmod(0o700)
    import os
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    trace, gate = tmp_path / "trace.jsonl", tmp_path / "gate"
    monkeypatch.setenv("CODEX_TRACE", str(trace))
    monkeypatch.setenv("CODEX_GATE", str(gate))
    try:
        yield trace, gate
    finally:
        gate.touch()


@pytest.fixture
def service_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    # Discovery may start before a browser test sends its first request.
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    return setup_paths(tmp_path / "service")


def connect(paths, github):
    return TestClient(web.create_app(paths, runtime=Runtime(paths, github=github)))


def admit(client):
    response = client.post("/api/v1/repositories", headers=REGISTER, json=REGISTRATION_BODY)
    assert response.status_code == 202, response.text


def test_registration_run_restart_recover_followup_and_browser(service_paths, fake_codex, local_remote, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "read_models", Mock(return_value=["next-model"]))
    trace, gate = fake_codex
    github = FakeGitHub()
    github.issue["title"] = "<script>unsafe</script>"
    with connect(service_paths, github) as client:
        try:
            assert client.get("/api/v1/health").status_code == 200
            assert client.patch("/api/v1/config", headers=AUTH, json={"interval": 1}).status_code == 200
            admit(client)
            wait_for(lambda: trace.exists())
            job = wait_for(lambda: state(client, "running"))
            started = time.monotonic()
            dashboard = client.get("/", auth=("admin", MANAGEMENT))
            detail = client.get(f"/jobs/{job['id']}", auth=("admin", MANAGEMENT))
            assert dashboard.status_code == detail.status_code == 200
            status = client.get("/api/v1/status", headers=AUTH).json()
            assert status["active_job"] == job["id"] and status["phase"] == "job execution"
            assert status["app_server"]["state"] == "connected"
            def active_turn():
                turns = client.get("/api/v1/status", headers=AUTH).json()["app_server"]["active_turns"]
                return next((turn for turn in turns if turn["turn_id"]), None)
            active = wait_for(active_turn)
            assert active["job_id"] == job["id"] and active["thread_id"]
            assert client.get("/api/v1/account", headers=AUTH).json()["account"] == {"type": "chatgpt", "planType": "plus"}
            assert client.get("/api/v1/account", headers=REGISTER).status_code == 401
            assert "unsafe</script>" not in detail.text
            assert job["title"] == "<script>unsafe</script>"
            configuration = job["execution"]["configuration"]
            for field in ("model", "reasoning_effort"):
                assert configuration[field]["source"] == "Default"
                assert configuration[field]["value"] is None
            wait_for(lambda: "[redacted]" in client.get(f"/api/v1/jobs/{job['id']}/logs", headers=AUTH).json()["log"])
            assert time.monotonic() - started < 2
            assert MACHINE not in detail.text and MANAGEMENT not in detail.text
            raw_log = (service_paths.state / "runs" / str(job["id"]) / "codex.log").read_text()
            assert MACHINE not in raw_log and MANAGEMENT not in raw_log
            assert "test-machine-" not in raw_log
            assert "[redacted]" in raw_log
            for url in ("/jobs", "/repositories", "/settings", "/static/theme.js"):
                assert client.get(url, auth=("admin", MANAGEMENT)).status_code == 200
            # The worker applies defaults while the active attempt retains its selection.
            updated = client.patch("/api/v1/config", headers=AUTH, json={"model": "next-model", "reasoning_effort": "high"})
            assert updated.status_code == 200
            wait_for(lambda: not client.get("/api/v1/config", headers=AUTH).json()["pending"])
            status = client.get("/api/v1/status", headers=AUTH).json()
            assert status["execution"]["active_jobs"][0]["model"] == "default-model"
            paused = client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
            assert paused.json()["pause_pending"] is True
            responsibility_count = sum(kind == "issues" for kind, _ in github.discovery_calls)
            for _ in range(3):
                assert client.post("/api/v1/polls", headers=AUTH).status_code == 202
            wait_for(lambda: sum(kind == "issues" for kind, _ in github.discovery_calls) > responsibility_count)
        finally:
            gate.touch()
        done = wait_for(lambda: state(client, "review"))
        wait_for(lambda: client.get("/api/v1/status", headers=AUTH).json()["paused"])
        details = client.get(f"/api/v1/jobs/{done['id']}", headers=AUTH).json()
        assert details["pull_url"].endswith("/pull/2")
        attempt = details["execution"]["attempts"][0]
        assert attempt["model"] == "Codex default"
        assert attempt["effective_model"] == "default-model"
        assert attempt["thread_id"] == active["thread_id"] and attempt["turn_id"] == active["turn_id"]
        assert attempt["usage"]["total_tokens"] == 120
        assert attempt["account_changes"]["codex"]["300"] == 0
        assert [event["state"] for event in details["transitions"]] == ["queued", "running", "review"]
        assert git("show", "refs/heads/agent-worker/issue-1:feature.txt", cwd=local_remote) == "feature"
        assert len(trace.read_text().splitlines()) == 1
        assert github.pull is not None
        assert len(github.comments[1]) == 1
        assert MACHINE not in (service_paths.state / "runs" / str(done["id"]) / "codex.log").read_text()

    # Restart with the same DB, then recover the publication from GitHub with a fresh DB.
    with connect(service_paths, github) as client:
        wait_for(lambda: client.get("/api/v1/status", headers=AUTH).json().get("last_poll"))
        assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
        assert state(client, "review")
        assert len(trace.read_text().splitlines()) == 1
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] == "next-model"

    fresh = setup_paths(tmp_path / "fresh")
    with connect(fresh, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1, "model": "next-model", "reasoning_effort": "high"})
        admit(client)
        wait_for(lambda: state(client, "review"))
        assert len(trace.read_text().splitlines()) == 1
        # A browser pause/resume uses the same service operations.
        browser = ("admin", MANAGEMENT)
        csrf = client.get("/api/v1/session", auth=browser).json()["csrf"]
        headers = {"X-CSRF-Token": csrf}
        assert client.patch("/api/v1/worker", auth=browser, headers=headers, json={"paused": True}).status_code == 200
        assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
        github.comments[1].append({"id": 100, "body": "Please extend the feature", "user": {"login": "manager"}})
        github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
        client.post("/api/v1/polls", headers=AUTH)
        wait_for(lambda: state(client, "queued"))
        assert len(trace.read_text().splitlines()) == 1
        client.patch("/api/v1/worker", auth=browser, headers=headers, json={"paused": False})
        wait_for(lambda: state(client, "review"))
        client.post("/api/v1/polls", auth=browser, headers=headers)
        time.sleep(1.2)
        assert len(trace.read_text().splitlines()) == 2
        second = json.loads(trace.read_text().splitlines()[1])
        assert second["params"]["model"] == "next-model"
        assert second["params"]["effort"] == "high"
        assert "Please extend the feature" in second["prompt"]
        assert len(github.comments[1]) == 3
        assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1


def test_removal_during_codex_prevents_all_publication(service_paths, fake_codex, local_remote):
    trace, gate = fake_codex
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        try:
            admit(client)
            wait_for(lambda: trace.exists())
            wait_for(lambda: state(client, "running"))
            start = time.monotonic()
            assert client.delete("/api/v1/repositories/owner/project", headers=AUTH).status_code == 204
            assert time.monotonic() - start < 2
            assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]
        finally:
            gate.touch()
        wait_for(lambda: not client.get("/api/v1/status", headers=AUTH).json().get("active_job"))
        assert state(client, "cancelled")
        assert len(github.posts) == 1 and github.posts[0][0].endswith("/issues/1/comments")
        assert git("branch", "--list", cwd=local_remote) == "* main"


def pending_retry(client: TestClient) -> dict[str, Any] | None:
    job = state(client, "queued")
    if job and (job["execution"] or {}).get("publication_retry"):
        return job
    return None


def test_restart_preserves_deadline_and_budget_then_manual_retry(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    command = workflow.command
    pushes: list[float] = []

    def offline(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "push"):
            pushes.append(time.time())
            raise RuntimeError(f"git failed: Network is unreachable {MACHINE}")
        return command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", offline)
    with connect(service_paths, github) as client:
        for bad in ({"publication_max_attempts": 0}, {"publication_retry_delay_seconds": -1}):
            assert client.patch("/api/v1/config", headers=AUTH, json=bad).status_code == 422
        settings = {"publication_max_attempts": 2, "publication_retry_delay_seconds": 2}
        assert client.patch("/api/v1/config", headers=AUTH, json=settings).status_code == 200
        admit(client)
        job = wait_for(lambda: pending_retry(client))
        retry = job["execution"]["publication_retry"]
        assert retry["failed_attempts"] == 1
        assert retry["next_retry_at"] > time.time()
        assert retry["last_error"] == "git failed: Network is unreachable [redacted]"
        assert (service_paths.state / "runs" / str(job["id"]) / "result.json").is_file()
        assert not github.pull
    assert len(pushes) == 1
    store = Store(service_paths.database)
    assert store.settings().publication_max_attempts == 2
    store.patch({"publication_max_attempts": 5})
    with connect(service_paths, github) as client:
        failed = wait_for(lambda: state(client, "failed"))
        assert failed["id"] == job["id"]
        assert len(pushes) == 2 and pushes[1] >= retry["next_retry_at"]
        assert failed["error"] == retry["last_error"]
        assert failed["execution"]["publication_retry"] == dict(retry, failed_attempts=2, next_retry_at=None)
        detail = store.job(job["id"])
        assert detail["retryable"] and MACHINE not in json.dumps(detail)
        monkeypatch.setattr(workflow, "command", command)
        assert client.post(f"/api/v1/jobs/{job['id']}/retries", headers=AUTH).status_code == 202
        recovered = wait_for(lambda: state(client, "review"))
        assert "publication_retry" not in recovered["execution"]
        assert len(trace.read_text().splitlines()) == 1


def test_accepted_push_and_permanent_pr_error(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    command = workflow.command
    api = github.api
    pushes = 0
    creates = 0

    def lose_push_response(*args: str, **kwargs: Any) -> str:
        nonlocal pushes
        result = command(*args, **kwargs)
        if args[:2] == ("git", "push"):
            pushes += 1
            raise subprocess.TimeoutExpired(args, 120)
        return result

    def deny_create(path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        nonlocal creates
        if path.endswith("/pulls") and method == "POST":
            creates += 1
            raise GitHubHTTPError(403, "Insufficient permission")
        return api(path, method, body, pages)

    monkeypatch.setattr(workflow, "command", lose_push_response)
    monkeypatch.setattr(github, "api", deny_create)
    Store(service_paths.database).patch({"publication_retry_delay_seconds": 1})
    with connect(service_paths, github) as client:
        admit(client)
        failed = wait_for(lambda: state(client, "failed"))
        assert failed["error"] == "Insufficient permission"
        assert failed["execution"]["publication_retry"]["failed_attempts"] == 2
        assert pushes == creates == 1
        assert git("rev-list", "--count", "main..agent-worker/issue-1", cwd=local_remote) == "1"
        assert len(trace.read_text().splitlines()) == 1


def test_context_read_failures_after_execution_use_publication_budget(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    items = github.items
    saved = service_paths.state / "runs" / "1" / "result.json"

    def unavailable_history(path: str) -> list[dict[str, Any]]:
        if path.endswith("/issues/1/comments") and saved.exists():
            raise GitHubHTTPError(503, "Issue history unavailable")
        return items(path)

    monkeypatch.setattr(github, "items", unavailable_history)
    Store(service_paths.database).patch({"publication_max_attempts": 2, "publication_retry_delay_seconds": 1})
    with connect(service_paths, github) as client:
        admit(client)
        failed = wait_for(lambda: state(client, "failed"))
        assert failed["execution"]["publication_retry"]["failed_attempts"] == 2
        assert failed["error"] == "Issue history unavailable"
        assert git("branch", "--list", cwd=local_remote) == "* main"
        assert len(trace.read_text().splitlines()) == 1
        assert saved.exists() and not github.pull


def test_dns_failure_retries_push_without_rerunning_codex(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    command = workflow.command
    pushes: list[str] = []

    def offline_once(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "push"):
            pushes.append(git("rev-parse", "HEAD", cwd=kwargs["cwd"]))
            if len(pushes) == 1:
                raise RuntimeError(f"git failed: Could not resolve host: github.com {MACHINE}")
        return command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", offline_once)
    Store(service_paths.database).patch({"publication_retry_delay_seconds": 1})
    with connect(service_paths, github) as client:
        admit(client)
        job = wait_for(lambda: state(client, "review") or state(client, "failed"))
        assert job["state"] == "review"
        assert len(pushes) == 2 and pushes[0] == pushes[1]
        assert len(trace.read_text().splitlines()) == 1
        assert len(job["execution"]["attempts"]) == 1
        assert len(github.comments[1]) == 1
        assert MACHINE not in json.dumps(job)


@pytest.mark.parametrize("limit", [1, 5])
def test_lost_pr_response_retry_reuses_completed_result(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch, limit: int,
) -> None:
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    api = github.api

    def lost(path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        result = api(path, method, body, pages)
        if path.endswith("/pulls") and method == "POST":
            raise RuntimeError("Connection lost after PR creation")
        return result

    monkeypatch.setattr(github, "api", lost)
    with connect(service_paths, github) as client:
        settings = {"publication_max_attempts": limit, "publication_retry_delay_seconds": 1}
        assert client.patch("/api/v1/config", headers=AUTH, json=settings).status_code == 200
        admit(client)
        if limit == 1:
            failed = wait_for(lambda: state(client, "failed"))
            client.app.state.runtime.codex.close()
            assert client.get("/api/v1/status", headers=AUTH).json()["app_server"]["state"] == "unavailable"
            assert client.post(f"/api/v1/jobs/{failed['id']}/retries", headers=AUTH).status_code == 202
        wait_for(lambda: state(client, "review"))
        assert len(trace.read_text().splitlines()) == 1
        assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1
        assert len(github.comments[1]) == 1
        assert github.comments[2] == []
        assert github.pull["assignees"] == [{"login": "developer"}]


def test_startup_migrates_existing_database_and_recovers_execution(service_paths, capsys):
    store = Store(service_paths.database)
    with store.connection() as db:
        db.execute("UPDATE service_settings SET runtime=?, paused=1", ('{"interval":23,"reconciliation_interval":600}',))
        db.execute(
            "INSERT INTO jobs(id,repo,issue,state,execution) VALUES(1,'owner/project',7,'running',?)",
            ('{"attempts":[{"state":"running","thread_id":"saved-thread"}]}',),
        )
    github = FakeGitHub()
    github.get_accessible_repositories = lambda: []
    with connect(service_paths, github) as client:
        wait_for(lambda: store.job_execution(1)[0] == "queued")
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["interval"] == 23
        attempt = store.job_execution(1)[2]["attempts"][0]
        assert attempt["state"] == "interrupted" and attempt["thread_id"] == "saved-thread"
    startup = capsys.readouterr().err.splitlines()[0]
    assert startup.startswith(STARTUP_LOG_PREFIX)
    assert json.loads(startup.removeprefix(STARTUP_LOG_PREFIX)) == RUNNING_SOFTWARE


def test_startup_stops_on_failed_database_migration(service_paths, monkeypatch):
    store = Store(service_paths.database)
    invalid = '{"interval":0,"reconciliation_interval":600}'
    with store.connection() as db:
        db.execute("UPDATE service_settings SET runtime=?", (invalid,))
        db.execute("INSERT INTO jobs(id,repo,issue,state) VALUES(1,'owner/project',7,'queued')")
    codex = Mock()
    monkeypatch.setattr("agent_worker_service.runtime.CodexAppServerClient", codex)
    with pytest.raises(RuntimeError, match="Could not initialize or migrate the database"):
        with connect(service_paths, FakeGitHub()):
            pytest.fail("The service accepted requests after a failed migration")
    codex.assert_not_called()
    with store.connection() as db:
        assert db.execute("SELECT runtime FROM service_settings").fetchone()[0] == invalid
        assert db.execute("SELECT state FROM jobs WHERE id=1").fetchone()[0] == "queued"


def test_authentication_validation_csrf_and_assets(service_paths, monkeypatch):
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        assert client.get("/api/v1/version").json() == {
            "api_version": "v1", "version": __version__,
            "commit": RUNNING_SOFTWARE["commit"], "build_time": RUNNING_SOFTWARE["build_time"],
        }
        assert client.get("/api/v1/status", headers=AUTH).json()["software"] == RUNNING_SOFTWARE
        assert client.get("/api/v1/software", headers=AUTH).status_code == 404
        assert client.get("/api/v1/software/refs", headers=AUTH).status_code == 404
        assert client.post("/api/v1/software/install", headers=AUTH, json={}).status_code == 404
        assert client.post("/api/v1/software/rollback", headers=AUTH, json={}).status_code == 404
        assert client.get("/api/v1/status").status_code == 401
        assert client.get("/api/v1/status", headers=REGISTER).status_code == 401
        assert client.post("/api/v1/repositories", headers=AUTH, json=REGISTRATION_BODY).status_code == 403
        assert client.post("/api/v1/repositories", auth=("admin", MANAGEMENT), json=REGISTRATION_BODY).status_code == 403
        assert client.post("/api/v1/repositories", headers=REGISTER, json=dict(REGISTRATION_BODY, manager="other")).status_code == 409
        assert client.post("/api/v1/repositories", headers=REGISTER, json=dict(REGISTRATION_BODY, repository="../bad")).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"interval": 0}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"developer": "other"}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"agent_id": ""}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"model": " "}).status_code == 422
        assert client.post("/api/v1/polls", auth=("admin", MANAGEMENT), headers={"X-CSRF-Token": "wrong"}).status_code == 403
        assert client.post("/api/v1/polls", auth=("admin", MANAGEMENT)).status_code == 403
        assert client.get("/api/v1/jobs/99", headers=AUTH).status_code == 404
        assert client.get("/api/v1/jobs?limit=999", headers=AUTH).status_code == 422
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["interval"] == 10
        monkeypatch.setattr(web, "read_usage", Mock(side_effect=RuntimeError(MACHINE)))
        assert client.get("/api/v1/usage", headers=AUTH).json() == {"available": False, "error": "[redacted]"}
        dashboard = client.get("/", auth=("admin", MANAGEMENT)).text
        assert "stylesheet" in dashboard
        assert MANAGEMENT not in dashboard
        assert client.get("/static/theme.js").status_code == 200
        assert "/api/v1/repositories" in client.get("/openapi.json").json()["paths"]
        for url in ("/api/v1/config", "/api/v1/status", "/api/v1/repositories", "/api/v1/jobs"):
            response = client.get(url, headers=AUTH)
            assert all(secret not in response.text for secret in (MANAGEMENT, REGISTRATION, MACHINE))


def test_recent_error_timestamps(service_paths: Paths) -> None:
    github = FakeGitHub()
    github.issue["assignees"] = []
    with connect(service_paths, github) as client:
        runtime = client.app.state.runtime
        store = runtime.store
        with store.connection() as db:
            db.execute(
                "INSERT INTO jobs(id, repo, issue, fingerprint, context, state, error) "
                "VALUES (99, 'example/project', 1, 'test', '{}', 'failed', 'Codex failed')"
            )
            db.execute(
                "INSERT INTO repositories(name, generation, state, error, approved_at) "
                "VALUES ('example/project', 'test', 'inaccessible', 'Access denied', 1)"
            )
        runtime.record_access_error("test scope", RuntimeError(MACHINE))
        status = client.get("/api/v1/status", headers=AUTH).json()
        first = status["recent_errors"][0]
        assert first["id"] == 99
        assert first["error"] == "Codex failed"
        assert 0 < first["recorded_at"] <= time.time()
        assert status["errors"]["test scope"] == "[redacted]"
        assert 0 < status["error_timestamps"]["test scope"] <= time.time()

        def repository_error_time() -> float | None:
            repos = client.get("/api/v1/repositories", headers=AUTH).json()
            return next(repo["error_recorded_at"] for repo in repos if repo["name"] == "example/project")

        repository_timestamp = repository_error_time()
        assert repository_timestamp is not None
        assert 0 < repository_timestamp <= time.time()
        with store.connection() as db:
            db.execute("UPDATE repositories SET error='Access denied' WHERE name='example/project'")
            db.execute("UPDATE jobs SET state='queued', error='' WHERE id=99")
            db.execute("UPDATE jobs SET state='failed', error='Codex failed' WHERE id=99")
        runtime.record_access_error("test scope", RuntimeError(MACHINE))
        refreshed = client.get("/api/v1/status", headers=AUTH).json()
        assert refreshed["recent_errors"][0]["event_id"] > first["event_id"]
        assert refreshed["error_timestamps"]["test scope"] == status["error_timestamps"]["test scope"]
        assert repository_error_time() == repository_timestamp

        with store.connection() as db:
            db.execute("UPDATE repositories SET error='' WHERE name='example/project'")
        assert repository_error_time() is None


def test_browser_monitoring_controls(service_paths: Paths) -> None:
    github = FakeGitHub()
    github.issue["assignees"] = []
    browser_auth = ("admin", MANAGEMENT)
    action = "/api/v1/repository-identities/1/monitoring"
    with connect(service_paths, github) as client:
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json())
        page = client.get("/repositories", auth=browser_auth)
        assert page.status_code == 200
        csrf = client.get("/api/v1/session", auth=browser_auth).json()["csrf"]
        headers = {"X-CSRF-Token": csrf}
        body = {"enabled": False}
        assert client.patch(action, json=body).status_code == 401
        assert client.patch(action, headers=REGISTER, json=body).status_code == 401
        assert client.patch(action, auth=browser_auth, json=body).status_code == 403
        assert client.patch(action, auth=browser_auth, headers=headers, json=body).status_code == 200
        repo = client.get("/api/v1/repositories", headers=AUTH).json()[0]
        assert repo["blacklisted"] and not repo["unrestricted"]
        execution = "/api/v1/repository-identities/1/unrestricted"
        assert client.patch(execution, auth=browser_auth, headers=headers, json={"enabled": True}).status_code == 200
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["unrestricted"]
        assert client.patch(action, auth=browser_auth, headers=headers, json={"enabled": True}).status_code == 200
        assert not client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]


def test_direct_api_registration_still_requires_machine_checks(service_paths: Paths) -> None:
    github = FakeGitHub()
    github.protected = False
    route = "/api/v1/repositories/direct"
    body = {"repository": REPO}
    browser_auth = ("admin", MANAGEMENT)
    with connect(service_paths, github) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=REGISTER, json=body).status_code == 401
        assert client.post(route, auth=browser_auth, json=body).status_code == 403
        assert client.post(route, headers=AUTH, json={"repository": "../bad"}).status_code == 422
        assert client.post(route, headers=AUTH, json=REGISTRATION_BODY).status_code == 422
        response = client.post(route, headers=AUTH, json=body)
        assert response.status_code == 202
        assert response.json()["name"] == REPO
        assert response.json()["state"] in ("pending", "blocked", "inaccessible")
        assert "generation" not in response.json()
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "blocked")
        registered = client.get("/api/v1/repositories", headers=AUTH).json()
        assert "unprotected" in registered[0]["error"]
        csrf = client.get("/api/v1/session", auth=browser_auth).json()["csrf"]
        assert client.post(route, auth=browser_auth, headers={"X-CSRF-Token": csrf}, json=body).status_code == 202
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "blocked"
        assert client.get("/api/v1/jobs", headers=AUTH).json()["total"] == 0
        assert not github.posts


def test_duplicate_worker_prevention(service_paths):
    with connect(service_paths, FakeGitHub()):
        with pytest.raises(RuntimeError, match="already owns"):
            with connect(service_paths, FakeGitHub()):
                pass


def test_manager_verification_never_sends_manager_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    github.login = "manager"
    github_client = Mock(return_value=github)
    monkeypatch.setattr(cli, "GitHub", github_client)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: REGISTRATION)
    post = Mock(return_value=Mock(status_code=202))
    monkeypatch.setattr(cli.requests, "post", post)
    home = tmp_path / "trusted-client"
    args = ["--home", str(home), "verify", REPO, "--manager", "manager", "--developer", "developer",
            "--token-stdin", "--service-url", "http://127.0.0.1:8765"]
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 0
    github_client.assert_called_once_with(MANAGER)
    assert MANAGER not in repr(post.call_args)
    assert post.call_args.kwargs["headers"] == REGISTER
    assert post.call_args.kwargs["json"] == REGISTRATION_BODY
    github.login = "developer"
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 1
    github.login = "manager"
    github.protection["required_pull_request_reviews"]["require_code_owner_reviews"] = False
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 1
    post.assert_called_once()
    assert not home.exists()


def test_registration_does_not_authorize_invitation_acceptance(service_paths, monkeypatch):
    github = FakeGitHub()
    github.issue["assignees"] = []
    items = github.items
    github.get_accessible_repositories = lambda: []

    def fake_items(path):
        if path == "user/repository_invitations":
            return [{"id": 13, "repository": {"full_name": "other/repo"}},
                    {"id": 14, "repository": {"full_name": REPO}}]
        return items(path)

    monkeypatch.setattr(github, "items", fake_items)
    with connect(service_paths, github) as client:
        admit(client)
        wait_for(lambda: len(client.get("/api/v1/invitations", headers=AUTH).json()["invitations"]) == 2)
        assert not github.posts
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] != "ready"


class RecordingExecutor:
    def __init__(self):
        self.issues = []

    def issue(self, workdir, context, directory, config):
        self.issues.append(context)
        return {"status": "waiting", "title": "Clarification", "message": "Please clarify"}

    def review(self, workdir, context, directory, config):
        raise AssertionError("Unexpected review")


def test_coalesced_poll_rate_limit_and_persisted_pause(service_paths, local_remote):
    github = FakeGitHub()
    github.retry_at = time.time() + 0.8
    executor = RecordingExecutor()
    with TestClient(web.create_app(service_paths, runtime=Runtime(service_paths, github=github, executor=executor))) as client:
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
        admit(client)
        for _ in range(3):
            assert client.post("/api/v1/polls", headers=AUTH).status_code == 202
        assert client.get("/api/v1/status", headers=AUTH).json()["poll_requested"]
        assert github.discovery_calls == []
        wait_for(lambda: state(client, "queued"))
        assert not executor.issues
        wait_for(lambda: not client.get("/api/v1/status", headers=AUTH).json()["poll_requested"])
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": False})
        wait_for(lambda: state(client, "waiting"))
        assert len(executor.issues) == 1
        assert len(github.comments[1]) == 1


def test_blocked_admission_requires_confirmed_nonadmin_access(service_paths, monkeypatch):
    github = FakeGitHub()
    api = github.api

    def missing_admin(path, method="GET", body=None, pages=False):
        if path == f"repos/{REPO}":
            return {"default_branch": "main", "permissions": {"push": True}}
        return api(path, method, body, pages)

    monkeypatch.setattr(github, "api", missing_admin)
    with connect(service_paths, github) as client:
        admit(client)
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "insufficient")
        assert client.get("/api/v1/jobs", headers=AUTH).json()["total"] == 0
        assert not github.posts


def test_init_uses_private_separate_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    github_client = Mock(return_value=github)
    monkeypatch.setattr(cli, "GitHub", github_client)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MACHINE + "\n"))
    root = tmp_path / "new"
    args = ["--home", str(root), "init", "--developer", "developer", "--manager", "manager", "--token-stdin"]
    assert cli.main(args) == 0
    github_client.assert_called_once_with(MACHINE)
    paths = Paths(root)
    assert paths.machine_token.read_text().strip() == MACHINE
    assert paths.management_token.read_text() != paths.registration_token.read_text()
    assert not Identity.model_validate_json(paths.identity.read_text()).allow_unrestricted
    for path in (paths.machine_token, paths.management_token, paths.registration_token, paths.identity):
        assert path.stat().st_mode & 0o777 == 0o600
    before = paths.management_token.read_text()
    assert cli.main(args) == 1
    assert paths.management_token.read_text() == before


def test_cli_init_interactive_prompts_and_default_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    usernames = Mock(side_effect=["developer", "manager"])
    token_prompt = Mock(return_value=MACHINE)
    monkeypatch.setattr("builtins.input", usernames)
    monkeypatch.setattr(cli.getpass, "getpass", token_prompt)
    github_client = Mock(return_value=FakeGitHub())
    monkeypatch.setattr(cli, "GitHub", github_client)

    assert cli.main(["init", "--allow-unrestricted"]) == 0

    assert usernames.call_count == 2
    token_prompt.assert_called_once_with("GitHub personal access token: ")
    github_client.assert_called_once_with(MACHINE)
    paths = Paths(tmp_path / "agent-worker-service")
    assert paths.machine_token.read_text().strip() == MACHINE
    assert Identity.model_validate_json(paths.identity.read_text()).allow_unrestricted


@pytest.mark.parametrize("options, host, port", [([], "127.0.0.1", 8765), (["--host", "localhost", "--port", "9000"], "localhost", 9000)])
def test_cli_serve_starts_one_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], host: str, port: int) -> None:
    paths = setup_paths(tmp_path / "service")
    application = Mock()
    create_app = Mock(return_value=application)
    run = Mock()
    monkeypatch.setattr(cli, "create_app", create_app)
    monkeypatch.setattr(cli.uvicorn, "run", run)

    assert cli.main(["--home", str(paths.root), "serve", *options]) == 0

    create_app.assert_called_once()
    assert create_app.call_args.args[0].root == paths.root
    run.assert_called_once_with(application, host=host, port=port, workers=1, timeout_graceful_shutdown=7300, access_log=False)


@pytest.mark.parametrize("args", [[], ["unknown"], ["--unknown"], ["init", "--unknown"], ["serve", "--port", "bad"],
                                  ["verify", REPO], ["verify", REPO, "--manager", "manager", "--developer", "developer", "--unknown"]])
def test_cli_invalid_arguments_do_not_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    github = Mock()
    create_app = Mock()
    monkeypatch.setattr(cli, "GitHub", github)
    monkeypatch.setattr(cli, "create_app", create_app)
    home = tmp_path / "uninitialized"

    with pytest.raises(SystemExit) as error:
        cli.main(["--home", str(home), *args])

    assert error.value.code == 2
    github.assert_not_called()
    create_app.assert_not_called()
    assert not home.exists()


@pytest.mark.parametrize("args", [["--help"], ["--version"], ["init", "--help"], ["serve", "--help"], ["verify", "--help"]])
def test_cli_help_and_version_before_init(tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]) -> None:
    home = tmp_path / "uninitialized"
    with pytest.raises(SystemExit) as error:
        cli.main(["--home", str(home), *args])
    assert error.value.code == 0
    output = capsys.readouterr().out
    if args == ["--version"]:
        assert output.strip() == __version__
    else:
        assert "usage: agent-worker-service" in output
    assert not home.exists()


def test_cli_redacts_credentials_in_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    github = Mock(side_effect=RuntimeError(f"failed with {MANAGER} and ghp_example_secret"))
    monkeypatch.setattr(cli, "GitHub", github)
    monkeypatch.setattr(cli.getpass, "getpass", Mock(return_value=MANAGER))

    assert cli.main(["--home", str(tmp_path / "trusted-client"), "verify", REPO, "--manager", "manager", "--developer", "developer"]) == 1

    github.assert_called_once_with(MANAGER)
    captured = capsys.readouterr()
    assert captured.err == "ERROR: failed with [redacted] and [redacted]\n"
    assert MANAGER not in captured.out


def test_lost_review_response_recovers_consumed_request(service_paths, fake_codex, review_environment, monkeypatch):
    trace, gate = fake_codex
    gate.touch()
    github, old_worker, old_queue, human = review_environment
    from test_github_polling import notification
    github.notifications = [notification(2, "2026-12-24T21:05:00Z", "PullRequest")]
    api = github.api

    def lost(path, method="GET", body=None, pages=False):
        result = api(path, method, body, pages)
        if path.endswith("/reviews") and method == "POST":
            github.request["requested_reviewers"] = []
            raise RuntimeError("Connection lost after review")
        return result

    monkeypatch.setattr(github, "api", lost)
    with connect(service_paths, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1})
        admit(client)
        wait_for(lambda: state(client, "reviewed"))
        assert len(github.published) == 1
        assert github.published[0]["commit_id"] == github.request["head"]["sha"]
        attempts = trace.read_text().splitlines()
        assert len(attempts) == 1
        assert json.loads(attempts[0])["params"]["sandboxPolicy"]["type"] == "readOnly"

def test_browser_routes_and_packaged_assets(service_paths: Paths) -> None:
    with connect(service_paths, FakeGitHub()) as client:
        for path in ("/", "/jobs?state=running", "/jobs/123", "/repositories", "/settings", "/unknown"):
            assert client.get(path).status_code == 401
            response = client.get(path, headers=AUTH)
            assert response.status_code == 200
            assert '<div id="root">' in response.text
            assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', response.text)
            assert len(assets) >= 3
            for asset in assets:
                result = client.get(asset)
                assert result.status_code == 200 and result.content
                if asset.endswith(".css"):
                    for font in re.findall(r'(/static/assets/[^?")]+.woff2?)', result.text):
                        assert client.get(font).status_code == 200
        for path in ("/api/v1/unknown", "/api/v1/ws", "/static/missing.js", "/docs/missing"):
            assert client.get(path, headers=AUTH).status_code == 404
        assert client.get("/api/v1/missing").status_code == 404
        assert client.get("/api/v1/polls").status_code == 405
        assert client.get("/static/index.html").status_code == 404
        assert "Swagger UI" in client.get("/docs").text


def test_dashboard_usage_and_settings_model_update(service_paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    usage = Mock(return_value={"rateLimits": {
        "primary": {"usedPercent": 61.5, "windowDurationMins": 10080, "resetsAt": 1800600000},
        "secondary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1800000000},
    }})
    models = Mock(return_value=["model-a", "model-b"])
    monkeypatch.setattr(web, "read_usage", usage)
    monkeypatch.setattr(web, "read_models", models)
    with connect(service_paths, FakeGitHub()) as client:
        dashboard = client.get("/", headers=AUTH)
        assert dashboard.status_code == 200
        usage.assert_not_called()
        models.assert_not_called()
        for endpoint in ("/api/v1/usage", "/api/v1/models"):
            assert client.get(endpoint).status_code == 401
            assert client.get(endpoint, headers=REGISTER).status_code == 401
        assert client.get("/api/v1/usage", headers=AUTH).json()["usage"] == usage.return_value
        models.assert_not_called()
        assert client.get("/api/v1/models", headers=AUTH).json()["models"] == ["model-a", "model-b"]
        browser = ("admin", MANAGEMENT)
        csrf = client.get("/api/v1/session", auth=browser).json()["csrf"]
        headers = {"X-CSRF-Token": csrf}
        before = client.get("/api/v1/config", headers=AUTH).json()["desired"]
        assert client.patch("/api/v1/config", auth=browser, json={"model": "model-b"}).status_code == 403
        result = client.patch("/api/v1/config", auth=browser, headers=headers, json={"model": "model-b"})
        assert result.json()["desired"] == before | {"model": "model-b"}
        models.return_value = ["model-a"]
        assert client.get("/api/v1/models", headers=AUTH).json()["models"] == ["model-a"]
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] == "model-b"
        result = client.patch("/api/v1/config", auth=browser, headers=headers, json={"model": None})
        assert result.json()["desired"]["model"] is None
        usage.side_effect = RuntimeError(MACHINE)
        models.side_effect = RuntimeError(MACHINE)
        for path in ("/api/v1/usage", "/api/v1/models"):
            result = client.get(path, headers=AUTH)
            assert result.status_code == 200
            assert "[redacted]" in result.text
            assert MACHINE not in result.text


def test_resource_usage_requires_management_and_handles_missing_metrics(
    service_paths: Paths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stat = tmp_path / "stat"
    stat.write_text("cpu 100 0 30 180 20 0 0 0 50 0\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:  1000 kB\nMemAvailable:  600 kB\nSwapTotal:  0 kB\nSwapFree:  0 kB\n")
    proc_files = {"/proc/stat": stat, "/proc/meminfo": meminfo}
    monkeypatch.setattr(resource_usage, "Path", proc_files.__getitem__)
    advance_cpu = Mock(side_effect=lambda _: stat.write_text("cpu 120 0 40 245 25 0 0 0 60 0\n"))
    monkeypatch.setattr(resource_usage, "sleep", advance_cpu)
    filesystem = Mock(return_value=shutil.disk_usage(service_paths.root))
    monkeypatch.setattr(resource_usage, "disk_usage", filesystem)
    with connect(service_paths, FakeGitHub()) as client:
        endpoint = "/api/v1/resource-usage"
        assert client.get(endpoint).status_code == 401
        assert client.get(endpoint, headers=REGISTER).status_code == 401
        advance_cpu.assert_not_called()
        filesystem.assert_not_called()

        result = client.get(endpoint, auth=("admin", MANAGEMENT))
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert result.json() == {
            "cpu_percent": 30.0,
            "memory": {"used_bytes": 400 * 1024, "total_bytes": 1000 * 1024},
            "swap": {"used_bytes": 0, "total_bytes": 0},
            "disk": {"used_bytes": filesystem.return_value.used, "total_bytes": filesystem.return_value.total},
        }
        filesystem.assert_called_once_with(service_paths.root)

        stat.unlink()
        meminfo.write_text("MemTotal:  1000 kB\nMemAvailable:  invalid\nSwapTotal:  800 kB\nSwapFree:  200 kB\n")
        filesystem.side_effect = PermissionError(MACHINE)
        result = client.get(endpoint, headers=AUTH)
        assert result.status_code == 200
        assert result.json() == {
            "cpu_percent": None,
            "memory": None,
            "swap": {"used_bytes": 600 * 1024, "total_bytes": 800 * 1024},
            "disk": None,
        }


def test_issue_label_configuration_dashboard_and_recovery(service_paths, fake_codex, local_remote, tmp_path, monkeypatch):
    from agent_worker_service import job_configuration

    trace, gate = fake_codex
    gate.touch()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    config_file = codex_home / "config.toml"
    config_file.write_text('model = "default-model"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": "new-model", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}
    ])
    github = FakeGitHub()
    github.issue["labels"] = [{"name": "model:new-model"}, {"name": "reasoning:unsupported"}]
    with connect(service_paths, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1})
        admit(client)
        failed = wait_for(lambda: state(client, "failed"))
        detail = client.get(f"/api/v1/jobs/{failed['id']}", headers=AUTH).json()
        assert detail["retryable"] is False
        assert detail["execution"]["configuration"]["reasoning_effort"]["requested"] == ["unsupported"]
        assert detail["execution"]["configuration"]["model"]["source"] == "GitHub label"
        assert detail["execution"]["configuration"]["model"]["value"] == "new-model"
        assert not trace.exists()
        github.issue["labels"] = [{"name": "model:new-model"}, {"name": "reasoning:high"}]
        github.comments[1].append({"id": 200, "body": "Try again", "user": {"login": "manager"}})
        github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
        client.post("/api/v1/polls", headers=AUTH)
        done = wait_for(lambda: state(client, "review"))
        params = json.loads(trace.read_text().splitlines()[0])["params"]
        assert params["model"] == "new-model"
        assert params["effort"] == "high"
        configuration = done["execution"]["configuration"]
        assert configuration["model"]["value"] == "new-model"
        assert configuration["reasoning_effort"]["value"] == "high"
        assert configuration["reasoning_effort"]["source"] == "GitHub label"
        old = client.get(f"/api/v1/jobs/{failed['id']}", headers=AUTH).json()
        assert old["execution"]["configuration"] == detail["execution"]["configuration"]
        assert config_file.read_text() == 'model = "default-model"\n'

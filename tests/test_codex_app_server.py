"""Transport and execution integration tests with an isolated fake app server."""

# ruff: noqa: F811  (shared imported pytest fixtures)

from __future__ import annotations

import json
import os
import queue
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_github_workflow import git, local_remote  # noqa: F401
from test_service import fake_codex, service_paths, wait_for  # noqa: F401

from agent_worker_service.activity import read_activity, read_job_changes
from agent_worker_service.codex_app_server import (
    CodexAppServerClient,
    ConnectionLost,
    ExecutionLimitActive,
    Incompatible,
)
from agent_worker_service.codex_conversation import ConversationExecution
from agent_worker_service.codex_usage import read_account, read_models, read_usage
from agent_worker_service.executor import RESULT_SCHEMA, run_codex, validate_result
from agent_worker_service.github_review import run_review
from agent_worker_service.redaction import Redactor

RPC_SERVER = r"""#!/usr/bin/env python3
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli " + os.environ.get("MOCK_VERSION", "0.180.0"))
    sys.exit(0)
assert sys.argv[1:] == ["app-server"]
delayed = None
def send(message):
    print(json.dumps(message), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        send({"id": message["id"], "result": {"userAgent": "test/" + os.environ.get("MOCK_VERSION", "0.180.0")}})
    elif method == "initialized":
        pass
    elif method == "delay":
        delayed = message
        send({"method": "test/delta", "params": {"threadId": "a", "turnId": "one", "value": 1}})
    elif method == "release":
        send({"method": "unknown", "params": {"threadId": "b", "turnId": "two"}})
        send({"method": "test/delta", "params": {"threadId": "a", "turnId": "one", "value": 2}})
        send({"id": message["id"], "result": {"method": method}})
        send({"id": delayed["id"], "result": {"method": "delay"}})
    elif method == "never":
        pass
    elif method == "malformed":
        print("not json", flush=True)
    elif method == "exit":
        sys.exit(15)
    elif method == "approval":
        delayed = message
        send({"id": "approval-1", "method": "item/commandExecution/requestApproval", "params": {}})
    elif message.get("id") == "approval-1":
        send({"id": delayed["id"], "result": message["result"]})
    elif method == "thread/start":
        send({"id": message["id"], "error": {"code": -32600, "message": "unknown method thread/start"}})
    elif method == "rate":
        send({"method": "account/rateLimits/updated", "params": {"rateLimits": {}}})
        send({"id": message["id"], "result": {}})
    elif method == "environment":
        send({"id": message["id"], "result": {"token_present": "GH_TOKEN" in os.environ}})
    else:
        send({"id": message["id"], "result": {"pid": os.getpid()}})
"""


@pytest.fixture
def rpc_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "codex"
    executable.write_text(RPC_SERVER)
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])


def test_multiple_pending_requests_and_interleaved_notifications(rpc_server):
    with (
        CodexAppServerClient(timeout=2) as client,
        client.events("a") as a,
        client.events("b") as b,
    ):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(client.request, "delay")
            assert a.get(timeout=2)["params"]["value"] == 1
            second = executor.submit(client.request, "release")
            assert second.result(timeout=2) == {"method": "release"}
            assert first.result(timeout=2) == {"method": "delay"}
            assert b.get(timeout=2)["method"] == "unknown"
            assert a.get(timeout=2)["params"]["value"] == 2
            with pytest.raises(queue.Empty):
                b.get(timeout=0.1)
        assert client.request("approval") == {"decision": "decline"}
        assert client.status()["version"] == "0.180.0"
        assert client.ready.is_set()
        process = client.process
    assert process.poll() is not None
    assert not client.ready.is_set()


def test_timeout_does_not_confuse_following_response(rpc_server):
    with CodexAppServerClient(timeout=1) as client:
        with pytest.raises(ConnectionLost, match="Timed out"):
            client.request("never", timeout=0.05)
        assert client.request("ping")["pid"] == client.process.pid


@pytest.mark.parametrize("method", ["malformed", "exit"])
def test_restart_after_protocol_or_process_failure(rpc_server, method):
    client = CodexAppServerClient(timeout=1)
    client.start()
    try:
        assert client.ready.wait(3)
        first = client.request("ping")["pid"]
        with pytest.raises(ConnectionLost):
            client.request(method)
        wait_for(lambda: client.ready.is_set() and client.process.pid != first)
        assert client.request("ping")["pid"] != first
    finally:
        client.close()


def test_incompatible_version_stays_unavailable(rpc_server, monkeypatch):
    monkeypatch.setenv("MOCK_VERSION", "0.179.0")
    client = CodexAppServerClient(timeout=1)
    client.start()
    try:
        wait_for(lambda: client.status()["state"] == "incompatible")
        assert client.status()["version"] == "0.179.0"
        assert "0.180.0" in client.status()["last_error"]
        assert not client.ready.is_set()
        assert client.supervisor is not None
        client.supervisor.join(timeout=3)
        assert not client.supervisor.is_alive()
    finally:
        client.close()


def repository(path: Path) -> Path:
    path.mkdir()
    git("init", cwd=path)
    git("config", "user.email", "test@example.test", cwd=path)
    git("config", "user.name", "test", cwd=path)
    git("commit", "--allow-empty", "-m", "initial", cwd=path)
    return path


def task(**extras: object) -> dict:
    return {
        "repository": "owner/project",
        "repository_id": 12,
        "issue": {"number": 1},
        "resource_id": 21,
        "comments": [{"id": 1, "body": "Original discussion"}],
        **extras,
    }


def record(directory: Path, file: str = "codex-session.json") -> dict:
    return json.loads((directory / file).read_text())


def test_initial_followup_defaults_review_and_account_share_process(
    fake_codex, tmp_path
):
    trace, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    runs = tmp_path / "state" / "runs"
    first, second, third = runs / "1", runs / "2", runs / "3"
    with CodexAppServerClient() as client:
        assert (
            run_codex(
                cwd,
                task(),
                first,
                "manager",
                model="next-model",
                reasoning_effort="high",
                client=client,
            )["status"]
            == "ready"
        )
        assert read_account(client=client)["account"] == {
            "type": "chatgpt",
            "planType": "plus",
        }
        assert read_usage(client=client)["rateLimits"]["limitId"] == "codex"
        assert "default-model" in read_models(client=client)
        followup = task(
            comments=[
                {"id": 1, "body": "Original discussion"},
                {"id": 2, "body": "New feedback"},
            ]
        )
        run_codex(cwd, followup, second, "manager", client=client)
        run_review(cwd, dict(task(), request_id="request"), third, client=client)
        pid = client.process.pid
    entries = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(entries) == 3 and {entry["pid"] for entry in entries} == {pid}
    assert record(first)["thread_id"] == record(second)["thread_id"]
    assert record(first)["turn_id"] != record(second)["turn_id"]
    assert record(third)["thread_id"] != record(first)["thread_id"]
    assert entries[1]["params"]["model"] == "default-model"
    assert entries[1]["params"]["effort"] == "medium"
    assert "Original discussion" not in entries[1]["prompt"]
    assert "New feedback" in entries[1]["prompt"]
    assert entries[2]["params"]["sandboxPolicy"] == {
        "type": "readOnly",
        "networkAccess": False,
    }
    for directory in (first, second, third):
        assert record(directory, "telemetry.json")["usage"]["total_tokens"] == 120
    methods = [
        json.loads(line)["method"]
        for line in trace.with_suffix(".rpc").read_text().splitlines()
    ]
    assert methods.count("initialize") == 1
    assert methods.count("thread/start") == 2
    assert methods.count("thread/resume") == 1


def test_reconnect_resumes_and_permission_change_starts_new_thread(
    fake_codex, tmp_path
):
    trace, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    runs = tmp_path / "state" / "runs"
    with CodexAppServerClient() as client:
        run_codex(cwd, task(), runs / "1", "manager", client=client)
    with CodexAppServerClient() as client:
        run_codex(cwd, task(), runs / "2", "manager", client=client)
        run_codex(
            cwd, task(), runs / "3", "manager", sandbox="workspace-write", client=client
        )
    assert record(runs / "1")["thread_id"] == record(runs / "2")["thread_id"]
    assert record(runs / "2")["thread_id"] != record(runs / "3")["thread_id"]
    assert "permission" in record(runs / "3")["conversation_recovery"]
    policy = json.loads(trace.read_text().splitlines()[-1])["params"]["sandboxPolicy"]
    assert policy["writableRoots"] == [str(cwd)]
    assert policy["networkAccess"] is False


@pytest.mark.parametrize("mode", ["failed", "interrupted", "malformed", "missing"])
def test_unsuccessful_turn_cannot_save_result(fake_codex, tmp_path, mode):
    _, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    directory = tmp_path / "state" / "runs" / "1"
    with CodexAppServerClient() as client, pytest.raises((RuntimeError, ValueError)):
        run_codex(cwd, task(test_mode=mode), directory, "manager", client=client)
    assert not (directory / "result.json").exists()
    assert record(directory)["state"] == "failed"
    activity = read_activity(directory, running=False)
    assert activity["attempt"]["status"] == (
        "interrupted" if mode == "interrupted" else "failed"
    )
    assert any(
        row["type"] == "command" and "Codex" in row["details"].get("output", "")
        for row in activity["entries"]
    )


def test_waiting_result_and_timeout_interrupt(fake_codex, tmp_path):
    _, gate = fake_codex
    cwd = repository(tmp_path / "repo")
    runs = tmp_path / "state" / "runs"
    with CodexAppServerClient() as client:
        execution = ConversationExecution(
            client,
            cwd,
            runs / "1",
            task(),
            "workspace-write",
            "next-model",
            "high",
            RESULT_SCHEMA,
            Redactor(),
        )
        with pytest.raises(subprocess.TimeoutExpired):
            execution.execute("Test timeout", validate_result, timeout=0.15)
        assert not (runs / "1" / "result.json").exists()
        assert record(runs / "1")["state"] == "failed"
        assert (
            read_activity(runs / "1", running=False)["attempt"]["status"]
            == "interrupted"
        )
        assert client.ready.is_set()
        gate.touch()
        assert (
            run_codex(
                cwd, task(test_mode="waiting"), runs / "2", "manager", client=client
            )["status"]
            == "waiting"
        )


@pytest.mark.parametrize("mode", ["lost_response", "disconnect"])
def test_unknown_execution_outcome_is_not_replayed(fake_codex, tmp_path, mode):
    trace, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    directory = tmp_path / "state" / "runs" / "1"
    with CodexAppServerClient(timeout=2) as client, pytest.raises(ConnectionLost):
        run_codex(cwd, task(test_mode=mode), directory, "manager", client=client)
    assert not (directory / "result.json").exists()
    assert read_activity(directory, running=False)["attempt"]["status"] == "interrupted"
    with (
        CodexAppServerClient(timeout=2) as client,
        pytest.raises(RuntimeError, match="uncertain outcome"),
    ):
        run_codex(cwd, task(test_mode=mode), directory, "manager", client=client)
    methods = [
        json.loads(line)["method"]
        for line in trace.with_suffix(".rpc").read_text().splitlines()
    ]
    assert methods.count("turn/start") == 1
    assert "thread/read" in methods
    assert not (directory / "result.json").exists()


def test_two_fake_turns_can_overlap_and_cancel_independently(fake_codex, tmp_path):
    trace, gate = fake_codex
    first_checkout = repository(tmp_path / "first")
    second_checkout = repository(tmp_path / "second")
    runs = tmp_path / "state" / "runs"
    with (
        CodexAppServerClient(timeout=2) as client,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = ConversationExecution(
            client,
            first_checkout,
            runs / "1",
            task(),
            "workspace-write",
            "next-model",
            "high",
            RESULT_SCHEMA,
            Redactor(),
        )
        second = ConversationExecution(
            client,
            second_checkout,
            runs / "2",
            task(resource_id=22),
            "danger-full-access",
            "default-model",
            "medium",
            RESULT_SCHEMA,
            Redactor(),
        )
        cancelled = pool.submit(
            first.execute, "First concurrent turn", validate_result, timeout=1
        )
        completed = pool.submit(
            second.execute, "Second concurrent turn", validate_result, timeout=5
        )
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) == 2)
        assert {turn["job_id"] for turn in client.status()["active_turns"]} == {1, 2}
        with pytest.raises(subprocess.TimeoutExpired):
            cancelled.result(timeout=3)
        gate.touch()
        assert completed.result(timeout=3)["status"] == "ready"
        assert client.ready.is_set()
    assert not (first_checkout / "feature.txt").exists()
    assert (second_checkout / "feature.txt").read_text() == "feature\n"
    assert record(runs / "1")["thread_id"] != record(runs / "2")["thread_id"]
    assert record(runs / "2", "telemetry.json")["usage"]["total_tokens"] == 120
    for job_id in (1, 2):
        assert "account_changes" not in record(runs / str(job_id), "telemetry.json")
    assert "Second concurrent turn" not in (runs / "1" / "codex.log").read_text()
    assert record(runs / "2")["turn_id"] not in (runs / "1" / "codex.log").read_text()
    first_activity = read_activity(runs / "1", running=False)
    second_activity = read_activity(runs / "2", running=False)
    assert first_activity["attempt"]["status"] == "interrupted"
    assert second_activity["attempt"]["status"] == "completed"
    for job_id, activity in ((1, first_activity), (2, second_activity)):
        session = record(runs / str(job_id))
        assert activity["attempt"]["thread_id"] == session["thread_id"]
        assert activity["attempt"]["turn_id"] == session["turn_id"]
        assert {row["job_id"] for row in activity["entries"]} == {job_id}
    assert read_job_changes(runs / "1")["files"] == []
    assert read_job_changes(runs / "2")["files"][0]["path"] == "feature.txt"


def test_shared_server_exit_interrupts_each_turn_without_retrying(fake_codex, tmp_path):
    trace, _ = fake_codex
    runs = tmp_path / "state" / "runs"
    checkouts = [repository(tmp_path / name) for name in ("first", "second")]
    with CodexAppServerClient(timeout=2) as client, ThreadPoolExecutor(max_workers=2) as pool:
        executions = [
            ConversationExecution(
                client, checkout, runs / str(index), task(resource_id=index),
                "workspace-write", "default-model", "medium", RESULT_SCHEMA, Redactor(),
            )
            for index, checkout in enumerate(checkouts, 1)
        ]
        results = [pool.submit(execution.execute, "Blocked turn", validate_result) for execution in executions]
        wait_for(lambda: trace.exists() and len(trace.read_text().splitlines()) == 2)
        assert len(client.status()["active_turns"]) == 2
        client.process.kill()
        for result in results:
            with pytest.raises(ConnectionLost):
                result.result(timeout=5)
        for path in (runs / "1", runs / "2"):
            assert record(path)["state"] == "running"  # Durable turn intent remains uncertain.
            assert not (path / "result.json").exists()
            assert read_activity(path, running=False)["attempt"]["status"] == "interrupted"
        assert len(trace.read_text().splitlines()) == 2


def test_shared_usage_cooldown_does_not_replace_the_model():
    client = CodexAppServerClient()
    client.note_execution_limit({"codexErrorInfo": "modelNotFound"})
    client.check_execution_capacity()
    client.note_execution_limit({"codexErrorInfo": "usageLimitExceeded"})
    with pytest.raises(ExecutionLimitActive, match="cooldown"):
        client.check_execution_capacity()
    assert client.status()["execution_retry_at"] > 0


def test_unavailable_conversation_starts_recorded_fresh_thread(fake_codex, tmp_path):
    trace, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    runs = tmp_path / "state" / "runs"
    with CodexAppServerClient() as client:
        run_codex(cwd, task(), runs / "1", "manager", client=client)
    trace.with_suffix(".history").unlink()
    with CodexAppServerClient() as client:
        run_codex(cwd, task(), runs / "2", "manager", client=client)
    assert (
        record(runs / "2")["conversation_recovery"]
        == "stored thread unavailable or incompatible"
    )
    assert record(runs / "2")["thread_id"] != record(runs / "1")["thread_id"]


def test_incompatible_runtime_retains_queued_jobs(
    rpc_server, service_paths, monkeypatch
):
    from test_service import AUTH, FakeGitHub, admit, connect, state

    monkeypatch.setenv("MOCK_VERSION", "0.179.0")
    with connect(service_paths, FakeGitHub()) as client:
        admit(client)
        wait_for(lambda: state(client, "queued"))

        def incompatible_status():
            status = client.get("/api/v1/status", headers=AUTH).json()
            return status if status["app_server"]["state"] == "incompatible" else None

        status = wait_for(incompatible_status)
        assert status["active_job"] is None
        assert "0.180.0" in status["app_server"]["last_error"]


def test_saved_result_can_be_reused_without_connection(fake_codex, tmp_path):
    trace, gate = fake_codex
    gate.touch()
    cwd = repository(tmp_path / "repo")
    directory = tmp_path / "state" / "runs" / "1"
    with CodexAppServerClient() as client:
        result = run_codex(cwd, task(), directory, "manager", client=client)
    assert run_codex(cwd, task(), directory, "manager", client=client) == result
    assert len(trace.read_text().splitlines()) == 1


def test_shutdown_drains_turn_and_publication_before_stopping_server(
    fake_codex, service_paths, local_remote
):
    from test_service import FakeGitHub

    from agent_worker_service.runtime import Runtime
    from agent_worker_service.store import Store

    trace, gate = fake_codex
    github = FakeGitHub()
    runtime = Runtime(service_paths, github=github)
    runtime.start()
    try:
        # Use the same supported registration operation as the HTTP API.
        runtime.register("owner/project")
        wait_for(trace.exists)
        process = runtime.codex.process
        with ThreadPoolExecutor(max_workers=1) as pool:
            close = pool.submit(runtime.close)
            try:
                assert not close.done()
                assert process.poll() is None
            finally:
                gate.touch()
            close.result(timeout=10)
        assert github.pull is not None
        assert Store(service_paths.database).counts().get("review") == 1
        assert process.poll() is not None
    finally:
        gate.touch()
        runtime.close()


def test_discussion_delta_tracks_edits_deletions_and_id_namespaces():
    from agent_worker_service.codex_conversation import context_delta

    original = {
        "reviews": [
            {"id": 7, "state": "COMMENTED", "body": "Original review"},
            {"id": 7, "path": "file.py", "body": "Original inline"},
            {"id": 8, "body": "Removed"},
        ]
    }
    _, manifest = context_delta(original, {})
    updated = {
        "reviews": [
            {"id": 7, "state": "COMMENTED", "body": "Edited review"},
            {"id": 7, "path": "file.py", "body": "Original inline"},
        ]
    }
    latest, _ = context_delta(updated, manifest)
    assert latest["reviews"] == [updated["reviews"][0]]
    assert latest["reviews_current_ids"] == ["review:7", "inline:7"]


def test_required_method_incompatibility_disables_connection(rpc_server):
    client = CodexAppServerClient(timeout=1)
    client.start()
    try:
        assert client.ready.wait(3)
        with pytest.raises(Incompatible, match="thread/start"):
            client.request("thread/start")
        wait_for(lambda: client.status()["state"] == "incompatible")
        assert not client.ready.is_set()
        client.supervisor.join(timeout=3)
        assert not client.supervisor.is_alive()
    finally:
        client.close()


def test_rate_limit_notifications_and_machine_token_environment(
    rpc_server, monkeypatch
):
    topics = []
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with CodexAppServerClient(
        notify=lambda topic, job_id=None: topics.append(topic)
    ) as client:
        assert client.request("environment") == {"token_present": False}
        client.request("rate")
    assert "usage.refresh" in topics


def test_worker_recovers_after_active_server_termination(
    fake_codex, service_paths, local_remote
):
    from test_service import AUTH, FakeGitHub, admit, connect, state

    trace, gate = fake_codex
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        try:
            admit(client)
            wait_for(trace.exists)
            running = wait_for(lambda: state(client, "running"))
            app_server = client.app.state.runtime.codex
            process = app_server.process
            process.kill()
            failed = wait_for(lambda: state(client, "failed"))
            assert failed["id"] == running["id"]
            assert github.pull is None
            assert git("branch", "--list", cwd=local_remote) == "* main"
            assert (
                service_paths.state / "runs" / str(failed["id"]) / "codex.log"
            ).exists()
            wait_for(
                lambda: app_server.ready.is_set() and app_server.process is not process
            )
            assert len(trace.read_text().splitlines()) == 1
            github.comments[1].append(
                {
                    "id": 222,
                    "body": "Please continue from the retained checkout",
                    "user": {"login": "manager"},
                }
            )
            github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
            gate.touch()
            client.post("/api/v1/polls", headers=AUTH)
            assert wait_for(lambda: state(client, "review"))["id"] != failed["id"]
            assert len(trace.read_text().splitlines()) == 2
            assert github.pull is not None
        finally:
            gate.touch()

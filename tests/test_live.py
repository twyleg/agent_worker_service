"""Reactive management and log notifications with the real service runtime."""
from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
import uvicorn
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from test_service import (
    AUTH,
    MACHINE,
    MANAGEMENT,
    REGISTER,
    REPO,
    FakeGitHub,
    admit,
    connect,
    state,
    wait_for,
)
from test_service import fake_codex as fake_codex  # noqa: PLC0414
from test_service import local_remote as local_remote  # noqa: PLC0414
from test_service import service_paths as service_paths  # noqa: PLC0414

from agent_worker_service import web
from agent_worker_service.config import Paths
from agent_worker_service.live import MAX_JOB_IDS, ChangeHub
from agent_worker_service.log_stream import read_log
from agent_worker_service.redaction import Redactor
from agent_worker_service.runtime import Runtime
from agent_worker_service.store import Store

ORIGIN = {"Origin": "http://testserver"}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{MANAGEMENT}".encode()).decode()}


def receive(socket, topic: str, *, job_id: int | None = None,
            ready: Callable[[], bool] | None = None) -> dict:
    # The test client's portal receives messages asynchronously. Bound failures
    # so a missing invalidation fails the test instead of hanging the suite.
    if not hasattr(socket, "pending_events"):
        socket.pending_events = {}

    async def next_event(timeout: float) -> dict:
        with anyio.fail_after(timeout):
            while topic not in socket.pending_events:
                message = await socket._send_rx.receive()
                if message["type"] != "websocket.send":
                    raise AssertionError(message)
                event = json.loads(message["text"])
                for name in event["types"]:
                    socket.pending_events[name] = event
            return socket.pending_events.pop(topic)

    deadline = time.monotonic() + 5
    while True:
        event = socket.portal.call(next_event, deadline - time.monotonic())
        if ready is None or ready():
            break
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {topic} and its expected state")
    if job_id is not None:
        key = {"job.log.changed": "log_job_ids", "job.activity.changed": "activity_job_ids",
               "job.changes.changed": "changes_job_ids"}.get(topic, "job_ids")
        assert event.get(key) is None or job_id in event[key]
    return event


@pytest.mark.parametrize("headers", [ORIGIN, ORIGIN | REGISTER, AUTH,
                                    AUTH | {"Origin": "https://testserver"},
                                    AUTH | {"Origin": "http://testserver.evil.example"},
                                    AUTH | {"Origin": "http://testserver:8080"},
                                    AUTH | {"Origin": "null"}])
def test_websocket_rejects_untrusted_access(service_paths, headers):
    with connect(service_paths, FakeGitHub()) as client:
        with pytest.raises(WebSocketDisconnect) as error:
            with client.websocket_connect("/api/v1/ws", headers=headers):
                pytest.fail("Unauthenticated or cross-origin socket was accepted")
        assert error.value.code == 1008


@pytest.mark.parametrize(
    "peer,extra_headers,accepted",
    [
        ("192.168.1.10", AUTH | {"Origin": "https://worker.example"}, True),
        ("2001:db8:1::10", AUTH | {"Origin": "https://worker.example"}, True),
        ("192.168.1.11", AUTH | {"Origin": "https://worker.example"}, False),
        ("192.168.1.10", {"Origin": "https://worker.example"}, False),
        ("192.168.1.10", AUTH, False),
        ("192.168.1.10", AUTH | {"Origin": "https://other.example"}, False),
    ],
)
def test_websocket_origin_through_uvicorn_proxy_headers(
    service_paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    peer: str,
    extra_headers: dict[str, str],
    accepted: bool,
) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "192.168.1.10,2001:db8:1::/48")
    app = web.create_app(
        service_paths, runtime=Runtime(service_paths, github=FakeGitHub())
    )
    config = uvicorn.Config(app, log_config=None)
    config.load()
    headers = {
        "Host": "worker.example",
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "192.168.1.10",
        **extra_headers,
    }
    with TestClient(config.loaded_app, client=(peer, 12345)) as client:
        if accepted:
            with client.websocket_connect("/api/v1/ws", headers=headers) as socket:
                receive(socket, "sync")
        else:
            with (
                pytest.raises(WebSocketDisconnect) as error,
                client.websocket_connect("/api/v1/ws", headers=headers),
            ):
                pytest.fail("WebSocket handshake was accepted")
            assert error.value.code == 1008


def test_loopback_websocket_through_default_uvicorn_configuration(
    service_paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    app = web.create_app(
        service_paths, runtime=Runtime(service_paths, github=FakeGitHub())
    )
    config = uvicorn.Config(app, log_config=None)
    config.load()
    # A local SSH tunnel presents the same loopback peer to the backend.
    client = TestClient(config.loaded_app, client=("127.0.0.1", 12345))
    with client, client.websocket_connect("/api/v1/ws", headers=ORIGIN | BASIC) as socket:
        receive(socket, "sync")


def test_multiple_clients_receive_committed_changes_and_reconnect(service_paths: Paths) -> None:
    github = FakeGitHub()
    # Admit work only once both clients have observed the paused worker.
    github.issue["assignees"] = []
    with connect(service_paths, github) as client:
        hub = client.app.state.change_hub
        with client.websocket_connect("/api/v1/ws", headers=ORIGIN | BASIC) as first:
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as second:
                receive(first, "sync")
                receive(second, "sync")
                client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
                for socket in (first, second):
                    receive(socket, "worker.changed")
                    assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
                github.issue["assignees"] = [{"login": "developer"}]
                client.patch("/api/v1/config", headers=AUTH, json={"model": "new-model"})
                for socket in (first, second):
                    receive(socket, "configuration.changed")
                    assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] == "new-model"
                client.post("/api/v1/repositories/refresh", headers=AUTH)
                receive(first, "repositories.changed")
                receive(second, "repositories.changed")
                # Inventory refresh also invalidates history and can do so before
                # the responsibility poll has discovered and queued the issue.
                for socket in (first, second):
                    receive(socket, "jobs.changed", ready=lambda: state(client, "queued") is not None)
                assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "ready"
                history = client.get("/api/v1/jobs?state=queued", headers=AUTH).json()
                assert history["total"] == 1 and history["items"][0]["state"] == "queued"
            wait_for(lambda: len(hub.clients) == 1)
            client.delete(f"/api/v1/repositories/{REPO}", headers=AUTH)
            receive(first, "repositories.changed")
            assert state(client, "queued")
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as reconnected:
                receive(reconnected, "sync")
                assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]
        wait_for(lambda: not hub.clients)
        old_csrf = client.get("/api/v1/session", headers=AUTH).json()["csrf"]
    with connect(service_paths, github) as client:
        with client.websocket_connect("/api/v1/ws", headers=ORIGIN | BASIC) as socket:
            receive(socket, "sync")
            assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
            csrf = client.get("/api/v1/session", headers=BASIC).json()["csrf"]
            assert csrf != old_csrf
            assert client.patch("/api/v1/worker", headers=BASIC | {"X-CSRF-Token": csrf},
                                json={"paused": False}).status_code == 200
            receive(socket, "worker.changed")
            assert not client.get("/api/v1/status", headers=AUTH).json()["paused"]


def test_live_codex_log_is_redacted_and_completion_updates_job(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path,
) -> None:
    trace, gate = fake_codex
    github = FakeGitHub()
    github.issue["assignees"] = []
    with connect(service_paths, github) as client:
        try:
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as socket:
                receive(socket, "sync")
                client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
                github.issue["assignees"] = [{"login": "developer"}]
                admit(client)
                client.post("/api/v1/polls", headers=AUTH)
                receive(socket, "jobs.changed")
                job = wait_for(lambda: state(client, "queued"))
                job_id = job["id"]
                client.patch("/api/v1/worker", headers=AUTH, json={"paused": False})
                receive(socket, "jobs.changed", job_id=job_id)
                receive(socket, "job.log.changed", job_id=job_id)
                assert state(client, "running")
                path = f"/api/v1/jobs/{job_id}/logs/stream"
                def redacted_log():
                    log = client.get(path, headers=AUTH).json()
                    return log if "[redacted]" in log["log"] else None
                log = wait_for(redacted_log)
                assert MACHINE not in log["log"] and MANAGEMENT not in log["log"]
                assert client.get(path, headers=AUTH, params={"cursor": log["cursor"]}).json()["log"] == ""
                assert client.get(path).status_code == 401
                assert client.get(path, headers=REGISTER).status_code == 401
                assert client.get("/api/v1/jobs/999/logs/stream", headers=AUTH).status_code == 404
                assert client.get("/", headers=AUTH).status_code == 200
                activity_path = f"/api/v1/jobs/{job_id}/activity"
                changes_path = f"/api/v1/jobs/{job_id}/changes"
                receive(socket, "job.activity.changed", job_id=job_id)
                def live_activity():
                    result = client.get(activity_path, headers=AUTH).json()
                    if any(row["details"].get("output") for row in result["entries"]):
                        return result
                    return None
                activity = wait_for(live_activity)
                assert activity["current"]["summary"] == "Running test"
                assert activity["attempt"]["plan"][-1]["status"] == "in_progress"
                assert MACHINE not in json.dumps(activity) and MANAGEMENT not in json.dumps(activity)
                for endpoint in (activity_path, changes_path):
                    assert client.get(endpoint).status_code == 401
                    assert client.get(endpoint, headers=REGISTER).status_code == 401
                assert client.get("/api/v1/jobs/999/activity", headers=AUTH).status_code == 404
                gate.touch()
                receive(socket, "jobs.changed", job_id=job_id)
                finished = wait_for(lambda: state(client, "review"))
                assert finished["pull_url"]
                delta = client.get(path, headers=AUTH, params={"cursor": log["cursor"]}).json()
                assert "Final [redacted]" in delta["log"]
                assert '"method": "turn/completed"' in delta["log"]
                assert '"status": "completed"' in delta["log"]
                updated = client.get(activity_path, params={"cursor": activity["cursor"]}, headers=AUTH).json()
                assert not updated["reset"] and updated["attempt"]["status"] == "completed"
                assert updated["attempt"]["plan"][-1]["status"] == "completed"
                assert any(row["type"] == "command" and row["status"] == "completed" for row in updated["entries"])
                changes = client.get(changes_path, headers=AUTH).json()
                assert changes["final"] and changes["files"][0]["path"] == "feature.txt"
                assert "+feature" in changes["files"][0]["diff"]
        finally:
            gate.touch()
    with connect(service_paths, github) as client:
        archived = client.get(activity_path, headers=AUTH).json()
        assert archived["attempt"]["status"] == "completed"
        assert client.get(changes_path, headers=AUTH).json() == changes


def test_log_cursor_append_redaction_replacement_and_truncation(tmp_path: Path):
    path = tmp_path / "codex.log"
    redactor = Redactor(MACHINE)
    assert read_log(path, redactor, b"cursor-key")["log"] == ""
    path.write_text(f"first {MACHINE}\n")
    initial = read_log(path, redactor, b"cursor-key")
    assert initial["reset"] and initial["log"] == "first [redacted]\n"
    with path.open("a") as stream:
        stream.write("é second\nfinal")
    delta = read_log(path, redactor, b"cursor-key", initial["cursor"])
    assert not delta["reset"] and delta["log"] == "é second\nfinal"
    assert read_log(path, redactor, b"cursor-key", delta["cursor"])["log"] == ""
    path.write_text("replacement content longer than the original\n" * 2)
    reset = read_log(path, redactor, b"cursor-key", delta["cursor"])
    assert reset["reset"] and reset["log"].startswith("replacement")
    replacement = path.with_suffix(".new")
    replacement.write_text("new file\n")
    replacement.replace(path)
    assert read_log(path, redactor, b"cursor-key", reset["cursor"])["reset"]
    assert read_log(path, redactor, b"cursor-key", "invalid")["reset"]
    path.unlink()
    assert read_log(path, redactor, b"cursor-key", reset["cursor"])["reset"]


def test_slow_socket_is_bounded_and_shutdown_closes_clients():
    class Socket:
        def __init__(self, *, slow: bool = False):
            self.ready = asyncio.Event()
            self.unblock = asyncio.Event()
            self.messages = asyncio.Queue()
            self.closed = False
            if not slow:
                self.unblock.set()

        async def accept(self):
            self.ready.set()

        async def receive(self):
            await asyncio.Event().wait()

        async def send_json(self, event):
            await self.unblock.wait()
            self.messages.put_nowait(event)

        async def close(self, *, code=1000):
            self.closed = True

    async def scenario():
        hub = ChangeHub()
        hub.start()
        slow = Socket(slow=True)
        fast = Socket()
        clients = [asyncio.create_task(hub.serve(socket, lambda: None)) for socket in (slow, fast)]
        await asyncio.wait_for(slow.ready.wait(), timeout=1)
        assert await asyncio.wait_for(fast.messages.get(), timeout=1) == {"types": ["sync"]}

        def emit_many():
            for i in range(MAX_JOB_IDS * 50):
                hub.notify("jobs.changed", i)

        # A blocked send must not backpressure worker threads or other clients.
        await asyncio.wait_for(asyncio.to_thread(emit_many), timeout=1)
        assert await asyncio.wait_for(fast.messages.get(), timeout=1) == {"types": ["jobs.changed"]}
        slow.unblock.set()
        assert await asyncio.wait_for(slow.messages.get(), timeout=1) == {"types": ["sync"]}
        assert await asyncio.wait_for(slow.messages.get(), timeout=1) == {"types": ["jobs.changed"]}
        hub.close()
        await asyncio.wait_for(asyncio.gather(*clients), timeout=2)
        assert slow.closed and fast.closed
        assert not hub.clients
    asyncio.run(scenario())


def test_failed_database_mutation_does_not_notify(service_paths):
    changes = []
    store = Store(service_paths.database, lambda topic, job_id=None: changes.append(topic))
    with pytest.raises(ValueError):
        store.patch({"interval": 0})
    with pytest.raises(ValueError):
        store.remove(REPO)
    assert not changes


def test_secure_origin_and_read_only_socket(service_paths):
    with connect(service_paths, FakeGitHub()) as client:
        direct = client.get("/", headers=AUTH)
        secure = client.get("https://testserver/", headers=AUTH)
        assert "connect-src 'self' ws://testserver" in direct.headers["Content-Security-Policy"]
        assert "connect-src 'self' wss://testserver" in secure.headers["Content-Security-Policy"]
        with client.websocket_connect("wss://testserver/api/v1/ws", headers=AUTH | {"Origin": "https://testserver"}) as socket:
            receive(socket, "sync")
            socket.send_text('{"paused":true}')
            with pytest.raises(WebSocketDisconnect) as error:
                while True:
                    socket.receive_json()
            assert error.value.code == 1008
        assert not client.get("/api/v1/status", headers=AUTH).json()["paused"]


def test_incremental_log_backlog_is_delivered_once_in_bounded_chunks(tmp_path: Path):
    path = tmp_path / "codex.log"
    path.touch()
    redactor = Redactor(MACHINE)
    key = b"cursor-key"
    cursor = read_log(path, redactor, key)["cursor"]
    raw = f"é output {MACHINE}\n" * 10000
    path.write_text(raw)
    text = []
    while True:
        result = read_log(path, redactor, key, cursor)
        assert not result["reset"]
        assert len(result["log"]) <= 65536
        cursor = result["cursor"]
        text.append(result["log"])
        if not result["more"]:
            break
    assert len(text) > 1
    assert "".join(text) == redactor.text(raw)
    assert read_log(path, redactor, key, cursor)["log"] == ""
    invalid = cursor.rsplit(":", 1)[0] + ":é"
    assert read_log(path, redactor, key, invalid)["reset"]


def test_long_log_line_is_delivered_whole_for_redaction(tmp_path: Path):
    path = tmp_path / "codex.log"
    path.touch()
    key = b"cursor-key"
    redactor = Redactor(MACHINE)
    cursor = read_log(path, redactor, key)["cursor"]
    line = "x" * 70000 + f" {MACHINE}\n"
    path.write_text(line)
    result = read_log(path, redactor, key, cursor)
    assert result["log"] == redactor.text(line)
    assert not result["more"]


def test_reconciliation_runs_during_codex_and_updates_live(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:

    trace, gate = fake_codex
    github = FakeGitHub()
    scan_started = threading.Event()
    scan_gate = threading.Event()
    original = github.items

    def items(path: str) -> list[dict[str, Any]]:
        if path == f"repos/{REPO}/pulls?state=open":
            scan_started.set()
            assert scan_gate.wait(5)
        return original(path)

    monkeypatch.setattr(github, "items", items)
    with connect(service_paths, github) as client:
        try:
            admit(client)
            wait_for(lambda: trace.exists())
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as socket:
                receive(socket, "sync")
                csrf = client.get("/api/v1/session", headers=BASIC).json()["csrf"]
                action = "/api/v1/repository-identities/1/reconciliation"
                assert client.post(action, headers=BASIC | {"X-CSRF-Token": "invalid"}).status_code == 403
                for _ in range(2):
                    assert client.post(action, headers=BASIC | {"X-CSRF-Token": csrf}).status_code == 202
                receive(socket, "repositories.changed")
                assert scan_started.wait(5)
                receive(socket, "worker.changed")
                status = client.get("/api/v1/status", headers=AUTH).json()
                assert status["active_job"] and status["reconciliation"]["pending"] == []
                assert status["reconciliation"]["current"] == REPO
                assert status["reconciliation_operation"] == "Scan open pull requests"
                assert status["reconciliation"]["elapsed"] >= 0
                row = client.get("/api/v1/repositories", headers=AUTH).json()[0]
                assert row["reconciliation_status"] == "running"
                assert row["reconciliation_log"].count("Reconciliation requested; waiting for worker") == 1
                assert "Repository verified" in row["reconciliation_log"]
                assert client.post(action, headers=BASIC | {"X-CSRF-Token": csrf}).status_code == 202
                scan_gate.set()

                def result() -> dict[str, Any] | None:
                    row = client.get("/api/v1/repositories", headers=AUTH).json()[0]
                    return row if row["reconciliation_status"] == "succeeded" else None
                assert wait_for(result)["last_reconciliation"]
                receive(socket, "repositories.changed")
                row = client.get("/api/v1/repositories", headers=AUTH).json()[0]
                assert "Reconciliation completed successfully" in row["reconciliation_log"]
                assert "All pending investigations resolved" in row["reconciliation_log"]
                status = client.get("/api/v1/status", headers=AUTH).json()
                assert status["reconciliation"]["latest"]["reconciliation_result"] == "succeeded"
                assert status["active_job"]
                assert len(trace.read_text().splitlines()) == 1
        finally:
            gate.touch()
            scan_gate.set()

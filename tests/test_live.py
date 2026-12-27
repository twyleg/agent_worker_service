"""Reactive management and log notifications with the real service runtime."""
from __future__ import annotations

import asyncio
import base64
import json
import threading
from pathlib import Path
from typing import Any

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from agent_worker_service.config import Paths
from agent_worker_service.live import ChangeHub, MAX_JOB_IDS
from agent_worker_service.log_stream import read_log
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Store
from test_service import (
    AUTH, MACHINE, MANAGEMENT, REGISTER, REPO, FakeGitHub, admit, connect,
    fake_codex, local_remote, service_paths, state, wait_for,
)

ORIGIN = {"Origin": "http://testserver"}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{MANAGEMENT}".encode()).decode()}


def receive(socket, topic: str, *, job_id: int | None = None) -> dict:
    # The test client's portal receives messages asynchronously. Bound failures
    # so a missing invalidation fails the test instead of hanging the suite.
    if not hasattr(socket, "pending_events"):
        socket.pending_events = {}

    async def next_event():
        with anyio.fail_after(5):
            while topic not in socket.pending_events:
                message = await socket._send_rx.receive()
                if message["type"] != "websocket.send":
                    raise AssertionError(message)
                event = json.loads(message["text"])
                for name in event["types"]:
                    socket.pending_events[name] = event
            return socket.pending_events.pop(topic)

    event = socket.portal.call(next_event)
    if job_id is not None:
        key = "log_job_ids" if topic == "job.log.changed" else "job_ids"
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


def test_multiple_clients_receive_committed_changes_and_reconnect(service_paths):
    github = FakeGitHub()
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
                client.patch("/api/v1/config", headers=AUTH, json={"model": "new-model"})
                for socket in (first, second):
                    receive(socket, "configuration.changed")
                    assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] == "new-model"
                client.post("/api/v1/repositories/refresh", headers=AUTH)
                receive(first, "repositories.changed")
                receive(second, "repositories.changed")
                receive(first, "jobs.changed")
                receive(second, "jobs.changed")
                assert state(client, "queued")
                assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "ready"
                fragment = client.get("/jobs?state=queued", headers=AUTH | {"X-Live-Fragment": "history-table"})
                assert 'data-live="history-table"' in fragment.text and "1 jobs" in fragment.text
                assert "<html" not in fragment.text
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
            assert client.post("/actions/pause", headers=BASIC | {"X-Live-Action": "1"},
                               data={"token": csrf, "paused": "false"}).status_code == 204
            receive(socket, "worker.changed")
            assert not client.get("/api/v1/status", headers=AUTH).json()["paused"]


def test_live_codex_log_is_redacted_and_completion_updates_job(service_paths, fake_codex, local_remote):
    trace, gate = fake_codex
    with connect(service_paths, FakeGitHub()) as client:
        try:
            with client.websocket_connect("/api/v1/ws", headers=ORIGIN | AUTH) as socket:
                receive(socket, "sync")
                client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
                admit(client)
                receive(socket, "jobs.changed")
                job = wait_for(lambda: state(client, "queued"))
                job_id = job["id"]
                client.patch("/api/v1/worker", headers=AUTH, json={"paused": False})
                receive(socket, "jobs.changed", job_id=job_id)
                receive(socket, "job.log.changed", job_id=job_id)
                assert state(client, "running")
                path = f"/api/v1/jobs/{job_id}/logs/stream"
                log = client.get(path, headers=AUTH).json()
                assert "[redacted]" in log["log"]
                assert MACHINE not in log["log"] and MANAGEMENT not in log["log"]
                assert client.get(path, headers=AUTH, params={"cursor": log["cursor"]}).json()["log"] == ""
                assert client.get(path).status_code == 401
                assert client.get(path, headers=REGISTER).status_code == 401
                assert client.get("/api/v1/jobs/999/logs/stream", headers=AUTH).status_code == 404
                assert client.get("/", headers=AUTH).status_code == 200
                gate.touch()
                receive(socket, "jobs.changed", job_id=job_id)
                finished = wait_for(lambda: state(client, "review"))
                assert finished["pull_url"]
                delta = client.get(path, headers=AUTH, params={"cursor": log["cursor"]}).json()
                assert delta["log"].endswith("Final [redacted]")
                assert '"type": "turn.completed"' in delta["log"]
        finally:
            gate.touch()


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


def test_reconciliation_queues_during_codex_and_updates_live(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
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
                action = "/actions/reconcile/1"
                assert client.post(action, headers=BASIC, data={"token": "invalid"}).status_code == 403
                for _ in range(2):
                    assert client.post(action, headers=BASIC | {"X-Live-Action": "1"}, data={"token": csrf}).status_code == 204
                receive(socket, "repositories.changed")
                status = client.get("/api/v1/status", headers=AUTH).json()
                assert status["active_job"] and status["reconciliation"]["pending"] == [REPO]
                fragment = client.get("/repositories", headers=AUTH | {"X-Live-Fragment": "repository-table"}).text
                assert 'data-repository-expand="id-1"' in fragment
                assert 'aria-controls="repository-details-id-1"' in fragment
                assert 'data-repository-details="id-1"' in fragment
                assert "Queued" in fragment and "Waiting for worker" in fragment
                assert 'title="Disable monitoring"' in fragment
                assert 'title="Allow unrestricted execution"' in fragment
                assert 'data-column="unrestricted"' in fragment.split('data-repository-details="id-1"')[0]
                assert "Reconciliation requested; waiting for worker" in fragment
                assert "data-repository-reconcile disabled" in fragment
                assert not scan_started.is_set()
                assert len(trace.read_text().splitlines()) == 1
                gate.touch()
                assert scan_started.wait(5)
                receive(socket, "worker.changed")
                status = client.get("/api/v1/status", headers=AUTH).json()
                assert status["reconciliation"]["current"] == REPO
                assert status["reconciliation_operation"] == "Scan open pull requests"
                assert status["reconciliation"]["elapsed"] >= 0
                fragment = client.get("/repositories", headers=AUTH | {"X-Live-Fragment": "repository-table"}).text
                assert "worker.changed" in fragment
                assert "Scan open pull requests" in fragment
                assert 'data-reconciliation-log="id-1"' in fragment
                assert "Repository verified" in fragment
                assert "data-repository-reconcile disabled" in fragment
                assert '<progress aria-label="Reconciliation in progress' in fragment
                assert client.post(action, headers=BASIC | {"X-Live-Action": "1"}, data={"token": csrf}).status_code == 204
                scan_gate.set()

                def result() -> dict[str, Any] | None:
                    row = client.get("/api/v1/repositories", headers=AUTH).json()[0]
                    return row if row["reconciliation_status"] == "succeeded" else None
                assert wait_for(result)["last_reconciliation"]
                receive(socket, "repositories.changed")
                fragment = client.get("/repositories", headers=AUTH | {"X-Live-Fragment": "repository-table"}).text
                assert "Completed (succeeded)" in fragment and "Reconcile" in fragment
                assert "Reconciliation completed successfully" in fragment
                assert "All pending investigations resolved" in fragment
                assert "Latest reconciliation result" in fragment and "Last successful reconciliation" in fragment
                assert "data-repository-reconcile disabled" not in fragment
                assert "<progress" not in fragment
                activity = client.get("/", headers=AUTH | {"X-Live-Fragment": "activity"}).text
                assert "Latest reconciliation result" in activity and "succeeded" in activity
        finally:
            gate.touch()
            scan_gate.set()

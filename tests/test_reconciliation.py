"""Reconciliation diagnostics across the worker, persistence and live API."""

# Imported pytest fixtures are injected as test function arguments.
# ruff: noqa: F811

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from test_github_workflow import CONFIG, environment  # noqa: F401
from test_live import BASIC, ORIGIN, receive
from test_service import (
    AUTH,
    REGISTER,
    REPO,
    FakeGitHub,
    admit,
    connect,
    fake_codex,  # noqa: F401
    local_remote,  # noqa: F401
    service_paths,  # noqa: F401
    state,
    wait_for,
)

from agent_worker_service import reconciliation, workflow
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.redaction import Redactor


def test_progress_snapshot_counts_and_persistence(
    environment: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    github, worker, queue = environment
    failed = "owner/failed"
    skipped = "owner/skipped"
    worker.config["repositories"] = [REPO, failed, skipped]
    worker.redactor = Redactor("secret-message")
    worker.reconciliation.redactor = worker.redactor
    monkeypatch.setattr(worker, "verify_repository", Mock())
    worker.discover_responsibilities()
    events = []
    queue.notify = lambda topic, *_: events.append(topic)
    original = github.items
    calls: list[str] = []
    github.request_progress = threading.local()

    def items(path: str) -> list[dict[str, Any]]:
        calls.append(path)
        github.request_progress.requests = github.api_requests + 1
        if path == f"repos/{REPO}/pulls?state=open":
            snapshot = worker.reconciliation.snapshot()
            assert snapshot["state"] == "running"
            assert snapshot["current_repository"] == REPO
            assert snapshot["repositories"]["total"] == 3
            assert snapshot["repositories"]["processed"] == 0
            assert snapshot["newly_queued_jobs"] == 1
            assert snapshot["details"][REPO]["status"] == "running"
            assert "reconciliation.changed" in events
            # A change in the registry cannot add a new target mid-run.
            worker.config["repositories"].append("owner/new")
            worker.config["repositories"].remove(skipped)
            github.request_progress.conditional = github.conditional_responses + 1
        if path == f"repos/{failed}/pulls?state=open":
            assert worker.reconciliation.snapshot()["repositories"]["processed"] == 1
            raise RuntimeError("unavailable secret-message")
        return original(path)

    monkeypatch.setattr(github, "items", items)
    worker.last_reconciliation = 123.0
    with queue.db:
        queue.set_setting("last_reconciliation", 123.0)
    assert worker.reconcile({}, set(), set()) == 1
    result = worker.reconciliation.snapshot()
    assert result["state"] == "completed_with_errors"
    assert result["repositories"] == {
        "total": 3,
        "processed": 3,
        "successful": 1,
        "skipped": 1,
        "failed": 1,
    }
    assert result["newly_queued_jobs"] == 1
    assert result["github_discovery_requests"] == len(calls)
    assert result["conditional_responses"] == 1
    assert result["details"][failed]["error"] == "unavailable [redacted]"
    assert result["details"][skipped]["reason"]
    assert worker.last_reconciliation == 123.0
    assert queue.setting("last_reconciliation") == 123.0
    restored = workflow.Worker(dict(CONFIG), github, queue).reconciliation.snapshot()
    assert restored == result


@pytest.mark.parametrize(
    "error,expected",
    [
        (RateLimitError("cooldown"), "rate_limited"),
        (AssertionError("unexpected failure"), "failed"),
    ],
)
def test_aborted_reconciliation(
    environment: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, expected: str
) -> None:
    github, worker, queue = environment
    monkeypatch.setattr(worker, "verify_repository", Mock())
    monkeypatch.setattr(github, "items", Mock(side_effect=error))
    worker.last_reconciliation = 42.0
    with queue.db:
        queue.set_setting("last_reconciliation", 42.0)
    with pytest.raises(type(error)):
        worker.reconcile({}, set(), set())
    result = worker.reconciliation.snapshot()
    assert result["state"] == expected
    assert result["details"][REPO]["status"] == "failed"
    assert result["error"] == str(error)
    assert result["finished_at"] >= result["started_at"]
    assert worker.last_reconciliation == queue.setting("last_reconciliation") == 42.0


@pytest.mark.parametrize(
    "error,expected",
    [
        (RateLimitError("cooldown"), "rate_limited"),
        (RuntimeError("discovery unavailable"), "failed"),
    ],
)
def test_manual_preflight_failure(
    environment: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, expected: str
) -> None:
    github, worker, queue = environment
    monkeypatch.setattr(github, "get_assigned_issues", Mock(side_effect=error))
    if isinstance(error, RateLimitError):
        with pytest.raises(RateLimitError):
            worker.poll(full=True)
    else:
        worker.poll(full=True)
    result = worker.reconciliation.snapshot()
    assert result["state"] == expected
    assert result["repositories"]["processed"] == 0
    assert result["error"] == str(error)
    assert queue.setting("last_reconciliation") is None


def test_empty_reconciliation_and_interrupted_restart(environment: Any) -> None:
    github, worker, queue = environment
    worker.config["repositories"] = []
    assert worker.reconcile({}, set(), set()) == 0
    complete = worker.reconciliation.snapshot()
    assert complete["state"] == "completed"
    assert complete["repositories"]["total"] == 0
    assert worker.last_reconciliation is not None
    assert not github.discovery_calls
    worker.reconciliation.start([REPO])
    worker.reconciliation.operation(REPO, "Listing open pull requests")
    restored = workflow.Worker(dict(CONFIG), github, queue)
    result = restored.reconciliation.snapshot()
    assert result["state"] == "interrupted"
    assert result["repositories"]["total"] == 1
    assert result["details"][REPO]["status"] == "pending"
    assert restored.last_reconciliation == worker.last_reconciliation
    assert queue.setting("reconciliation")["state"] == "interrupted"


def test_live_manual_reconciliation_and_reconnect(
    service_paths: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    github.issue["assignees"] = []
    with connect(service_paths, github) as client:
        assert client.post("/api/v1/reconciliations").status_code == 401
        assert (
            client.post("/api/v1/reconciliations", headers=REGISTER).status_code == 401
        )
        assert client.get("/api/v1/status", headers=REGISTER).status_code == 401
        admit(client)

        def status() -> dict[str, Any]:
            return client.get("/api/v1/status", headers=AUTH).json()

        wait_for(lambda: status()["reconciliation"]["state"] == "completed")
        previous = status()["reconciliation"]["run_id"]
        entered = threading.Event()
        release = threading.Event()
        original = github.items
        calls: list[str] = []

        def items(path: str) -> list[dict[str, Any]]:
            calls.append(path)
            if path == f"repos/{REPO}/pulls?state=open":
                entered.set()
                assert release.wait(5)
            return original(path)

        monkeypatch.setattr(github, "items", items)
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
        csrf = client.get("/api/v1/session", headers=BASIC).json()["csrf"]
        assert (
            client.post(
                "/actions/reconcile", headers=BASIC, data={"token": "invalid"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/actions/reconcile",
                headers=BASIC | {"X-Live-Action": "1"},
                data={"token": csrf},
            ).status_code
            == 204
        )
        assert client.post("/api/v1/reconciliations", headers=AUTH).status_code == 202
        assert status()["reconciliation"]["requested"]
        assert not entered.is_set()
        runtime = client.app.state.runtime
        github.retry_at = time.time() + 60
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": False})
        assert status()["reconciliation"]["requested"]
        assert not entered.is_set()
        try:
            with client.websocket_connect(
                "/api/v1/ws", headers=ORIGIN | BASIC
            ) as socket:
                receive(socket, "sync")
                github.retry_at = 0
                runtime.wake.set()
                assert entered.wait(5)
                receive(socket, "reconciliation.changed")
                observed_calls = list(calls)
                run = status()["reconciliation"]
                assert run["run_id"] != previous
                assert run["state"] == "running"
                assert not run["requested"]
                assert run["current_repository"] == REPO
                assert run["current_operation"] == "Listing open pull requests"
                assert run["repositories"]["total"] == 1
                assert run["repositories"]["processed"] == 0
                assert (
                    client.post("/api/v1/reconciliations", headers=AUTH).status_code
                    == 202
                )
            with client.websocket_connect(
                "/api/v1/ws", headers=ORIGIN | BASIC
            ) as reconnected:
                receive(reconnected, "sync")
                assert status()["reconciliation"]["run_id"] == run["run_id"]
                fragment = client.get(
                    "/", headers=BASIC | {"X-Live-Fragment": "reconciliation"}
                )
                assert fragment.status_code == 200
                assert "<progress" in fragment.text and 'value="0"' in fragment.text
                assert f"https://github.com/{REPO}" in fragment.text
                assert (
                    "data-stalled=" in fragment.text
                    and "data-elapsed=" in fragment.text
                )
                assert (
                    "Repository details" in fragment.text
                    and "Reconcile now" in fragment.text
                )
                assert "disabled" in fragment.text
                with monkeypatch.context() as clock:
                    clock.setattr(
                        reconciliation,
                        "time",
                        SimpleNamespace(time=lambda: run["last_progress_at"] + 50),
                    )
                    stalled = client.get(
                        "/", headers=BASIC | {"X-Live-Fragment": "reconciliation"}
                    )
                    assert stalled.status_code == 200
                    assert f'data-stalled="{run["last_progress_at"]}">' in stalled.text
                    assert "50s" in stalled.text
                assert calls == observed_calls
                assert calls.count(f"repos/{REPO}/pulls?state=open") == 1
                release.set()
                receive(reconnected, "reconciliation.changed")
                wait_for(lambda: status()["reconciliation"]["state"] == "completed")
                final = status()
                assert final["reconciliation"]["run_id"] == run["run_id"]
                assert not final["reconciliation"]["requested"]
                wait_for(lambda: status()["last_reconciliation"] >= run["started_at"])
                assert "phase" in final and "next_poll" in final and "queue" in final
                success = status()["last_reconciliation"]

            def fail_scan(path: str) -> list[dict[str, Any]]:
                if path == f"repos/{REPO}/pulls?state=open":
                    raise RuntimeError("test repository error")
                return original(path)

            monkeypatch.setattr(github, "items", fail_scan)
            assert (
                client.post("/api/v1/reconciliations", headers=AUTH).status_code == 202
            )
            wait_for(
                lambda: status()["reconciliation"]["state"] == "completed_with_errors"
            )
            assert status()["last_reconciliation"] == success
            fragment = client.get(
                "/", headers=BASIC | {"X-Live-Fragment": "reconciliation"}
            )
            assert (
                'value="100"' in fragment.text
                and "test repository error" in fragment.text
            )
            assert 'class="error">1' in fragment.text
        finally:
            release.set()


def test_manual_request_during_job(
    service_paths: Any, fake_codex: Any, local_remote: Path
) -> None:
    trace, gate = fake_codex
    with connect(service_paths, FakeGitHub()) as client:
        try:
            admit(client)
            wait_for(lambda: trace.exists())
            wait_for(lambda: state(client, "running"))
            assert (
                client.post("/api/v1/reconciliations", headers=AUTH).status_code == 202
            )
            current = client.get("/api/v1/status", headers=AUTH).json()
            assert current["active_job"] and current["reconciliation"]["requested"]
            assert current["reconciliation"]["state"] != "running"
            gate.touch()
            wait_for(
                lambda: client.get("/api/v1/status", headers=AUTH).json()[
                    "reconciliation"
                ]["state"]
                == "completed"
            )
        finally:
            gate.touch()

"""Explicit repository reconciliation and durable scheduler state."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from test_github_workflow import environment  # noqa: F401
from test_service import AUTH, REPO, FakeGitHub, connect, service_paths, wait_for  # noqa: F401

from agent_worker_service.config import Paths
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.store import RECONCILIATION_LOG_LIMIT, Conflict, Store

ACTION = "/api/v1/repository-identities/1/reconciliation"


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
    store = Store(path)
    assert store.repositories()[0]["reconciliation_log"] == ""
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


def test_manual_reconciliation_rate_limit_failure_success_and_polling(service_paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    github = FakeGitHub()
    github.issue["assignees"] = []
    items = github.items
    scans = []
    failure = ["rate"]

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
        assert client.post(ACTION, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_error") == "API cooldown")
        assert repository()["reconciliation_status"] == "queued"
        assert repository()["last_reconciliation"] is None
        assert "Retry pending: API cooldown" in repository()["reconciliation_log"]
        assert len(scans) == 1
        assert client.post(ACTION, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_status") == "succeeded")
        timestamp = repository()["last_reconciliation"]
        assert "Retry pending: API cooldown" in repository()["reconciliation_log"]
        assert "Reconciliation completed successfully" in repository()["reconciliation_log"]
        assert len(scans) == 2
        failure[0] = "failed"
        assert client.post(ACTION, headers=AUTH).status_code == 202
        wait_for(lambda: repository().get("reconciliation_status") == "failed")
        assert repository()["last_reconciliation"] == timestamp
        assert "HTTP 403" in repository()["reconciliation_error"]
        assert "Failed: HTTP 403 [redacted]" in repository()["reconciliation_log"]
        assert "ghp_secret_example" not in repository()["reconciliation_log"]
        assert "API cooldown" not in repository()["reconciliation_log"]
        fragment = client.get("/repositories", headers=AUTH | {"X-Live-Fragment": "repository-table"}).text
        assert "Reconciliation error" in fragment and "HTTP 403" in fragment
        assert "Failed" in fragment and "Latest reconciliation result" in fragment
        assert "data-repository-reconcile disabled" not in fragment
        assert "<progress" not in fragment
        failure[0] = "temporary"
        assert client.post(ACTION, headers=AUTH).status_code == 202
        wait_for(lambda: "connection failed" in repository().get("reconciliation_error", ""))
        wait_for(lambda: repository().get("reconciliation_status") == "succeeded")
        assert repository()["last_reconciliation"] > timestamp
        assert {kind for kind, _ in github.discovery_calls} == {"issues", "notifications"}
        assert client.patch("/api/v1/config", headers=AUTH, json={"reconciliation_interval": 1}).status_code == 422
        assert "Reconciliation interval" not in client.get("/settings", headers=AUTH).text

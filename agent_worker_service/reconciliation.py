"""Transient reconciliation diagnostics and the latest durable run."""

from __future__ import annotations

import copy
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from agent_worker_service.github_client import RateLimitError
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor


class Reconciliation:
    def __init__(self, queue: Queue, github: Any, redactor: Redactor) -> None:
        self.queue = queue
        self.github = github
        self.redactor = redactor
        self.lock = threading.Lock()
        self.run = queue.setting("reconciliation", {"state": "idle", "details": {}})
        self.baseline = (0, 0)
        if self.run["state"] == "running":
            self.run.update(
                state="interrupted",
                recovered_at=time.time(),
                current_repository=None,
                current_operation=None,
            )
            self.persist()

    def persist(self, successful_at: float | None = None) -> None:
        with self.queue.db:
            self.queue.set_setting("reconciliation", self.run)
            if successful_at is not None:
                self.queue.set_setting("last_reconciliation", successful_at)

    def counters(self) -> tuple[int, int]:
        return (
            getattr(
                self.github,
                "api_requests",
                getattr(self.github, "discovery_requests", 0),
            ),
            getattr(
                self.github,
                "conditional_responses",
                getattr(self.github, "not_modified", 0),
            ),
        )

    @contextmanager
    def attempt(
        self,
        repositories: list[str],
        *,
        started_at: float | None = None,
        baseline: tuple[int, int] | None = None,
    ) -> Iterator[None]:
        self.start(repositories, started_at=started_at, baseline=baseline)
        try:
            yield
        except BaseException as error:
            if self.running():
                if isinstance(error, RateLimitError):
                    state = "rate_limited"
                elif isinstance(error, Exception):
                    state = "failed"
                else:
                    state = "interrupted"
                self.finish(state, str(error))
            raise

    def repositories(self) -> list[str]:
        with self.lock:
            return list(self.run["details"])

    def start(
        self,
        repositories: list[str],
        *,
        started_at: float | None = None,
        baseline: tuple[int, int] | None = None,
    ) -> None:
        now = time.time()
        with self.lock:
            self.baseline = baseline if baseline is not None else self.counters()
            self.run = {
                "state": "running",
                "run_id": uuid.uuid4().hex,
                "started_at": started_at if started_at is not None else now,
                "last_progress_at": now,
                "current_repository": None,
                "current_operation": "Preparing investigations",
                "operation_started_at": now,
                "details": {
                    repo: {"status": "pending", "duration": 0.0, "newly_queued_jobs": 0}
                    for repo in repositories
                },
                "github_discovery_requests": 0,
                "conditional_responses": 0,
            }
            self.update_counters()
        self.persist()
        if hasattr(self.github, "request_observer"):
            self.github.request_observer = self.progress
        self.queue.notify("reconciliation.changed")

    def progress(self) -> None:
        with self.lock:
            self.run["last_progress_at"] = time.time()
            self.update_counters()
        self.queue.notify("reconciliation.changed")

    def includes(self, repo: str) -> bool:
        with self.lock:
            return repo in self.run["details"]

    def running(self) -> bool:
        with self.lock:
            return self.run["state"] == "running"

    def update_counters(self) -> None:
        requests, conditional = self.counters()
        self.run.update(
            github_discovery_requests=requests - self.baseline[0],
            conditional_responses=conditional - self.baseline[1],
        )

    def stop_operation(self, now: float) -> None:
        repo = self.run.get("current_repository")
        if repo is not None:
            detail = self.run["details"][repo]
            detail["duration"] += max(0, now - self.run["operation_started_at"])
            # Targeted investigations can precede the remaining repository scan.
            # Only the repository currently being processed is running.
            detail["status"] = "pending"

    def operation(self, repo: str | None, operation: str) -> None:
        now = time.time()
        with self.lock:
            if self.run["state"] != "running" or (
                repo is not None and repo not in self.run["details"]
            ):
                return
            self.stop_operation(now)
            self.run.update(
                current_repository=repo,
                current_operation=operation,
                operation_started_at=now,
                last_progress_at=now,
            )
            if repo is not None:
                self.run["details"][repo]["status"] = "running"
            self.update_counters()
        self.queue.notify("reconciliation.changed")

    def queued(self, repo: str) -> None:
        with self.lock:
            if self.run["state"] != "running" or repo not in self.run["details"]:
                return
            self.run["details"][repo]["newly_queued_jobs"] += 1
            self.run["last_progress_at"] = time.time()
        self.queue.notify("reconciliation.changed")

    def error(self, repo: str, error: str, *, unresolved: bool = False) -> None:
        with self.lock:
            if self.run["state"] != "running" or repo not in self.run["details"]:
                return
            detail = self.run["details"][repo]
            detail["error"] = self.redactor.text(error)
            if unresolved:
                detail["unresolved_error"] = detail["error"]
        self.queue.notify("reconciliation.changed")

    def complete_repository(self, repo: str, status: str, reason: str = "") -> None:
        now = time.time()
        with self.lock:
            self.stop_operation(now)
            detail = self.run["details"][repo]
            if status == "completed":
                if detail.get("unresolved_error"):
                    status = "failed"
                    detail["error"] = detail["unresolved_error"]
                else:
                    detail.pop("error", None)
            detail.pop("unresolved_error", None)
            detail["status"] = status
            if reason:
                detail["reason"] = self.redactor.text(reason)
            self.run.update(
                current_repository=None,
                current_operation="Preparing next repository",
                operation_started_at=now,
                last_progress_at=now,
            )
            self.update_counters()
        self.queue.notify("reconciliation.changed")

    def finish(
        self, state: str, error: str = "", successful_at: float | None = None
    ) -> None:
        now = time.time()
        with self.lock:
            self.stop_operation(now)
            self.update_counters()
            if state in ("failed", "rate_limited", "interrupted"):
                current = self.run.get("current_repository")
                for repo, detail in self.run["details"].items():
                    if detail["status"] == "running":
                        detail["status"] = "pending"
                    if repo == current:
                        detail.update(status="failed", error=self.redactor.text(error))
            self.run.update(
                state=state,
                finished_at=now,
                last_progress_at=now,
                current_repository=None,
                current_operation=None,
            )
            if error:
                self.run["error"] = self.redactor.text(error)
        if hasattr(self.github, "request_observer"):
            self.github.request_observer = None
        self.persist(successful_at)
        self.queue.notify("reconciliation.changed")

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            run = copy.deepcopy(self.run)
            if run["state"] == "running":
                requests, conditional = self.counters()
                run.update(
                    github_discovery_requests=requests - self.baseline[0],
                    conditional_responses=conditional - self.baseline[1],
                )
        now = run.get(
            "finished_at",
            run.get("last_progress_at") if run.get("recovered_at") else time.time(),
        )
        details = run["details"]
        current = run.get("current_repository")
        if current:
            details[current]["duration"] += max(0, now - run["operation_started_at"])
        counts = {
            status: sum(detail["status"] == status for detail in details.values())
            for status in ("completed", "skipped", "failed")
        }
        run["repositories"] = {
            "total": len(details),
            "processed": sum(counts.values()),
            "successful": counts["completed"],
            "skipped": counts["skipped"],
            "failed": counts["failed"],
        }
        run.setdefault("github_discovery_requests", 0)
        run.setdefault("conditional_responses", 0)
        run["newly_queued_jobs"] = sum(
            detail["newly_queued_jobs"] for detail in details.values()
        )
        run["elapsed"] = (
            None
            if run.get("recovered_at")
            else max(0, now - run.get("started_at", now))
        )
        run["operation_elapsed"] = (
            max(0, now - run.get("operation_started_at", now))
            if run["state"] == "running"
            else 0
        )
        run["seconds_since_progress"] = max(0, now - run.get("last_progress_at", now))
        return run

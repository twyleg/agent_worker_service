"""Claim queued work and retain resource ownership until execution exits."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from agent_worker_service.queue import Queue, ResourceKey, resource_key


@dataclass
class ExecutionSlot:
    job: sqlite3.Row
    config: dict[str, Any]
    started_at: float = field(default_factory=time.time)
    progress: dict[str, Any] = field(default_factory=lambda: {"phase": "preparing"})
    title: str = field(init=False)

    def __post_init__(self) -> None:
        context = json.loads(self.job["context"])
        self.title = context["issue"].get("title", "")

    def view(self) -> dict[str, Any]:
        return {
            "job_id": self.job["id"],
            "repository": self.job["repo"],
            "repository_id": self.job["github_id"],
            "issue": self.job["issue"],
            "kind": self.job["kind"],
            "title": self.title,
            "started_at": self.started_at,
            "model": self.config["model"],
            "reasoning_effort": self.config["reasoning_effort"],
            **self.progress,
        }


class JobScheduler:
    def __init__(self, execute: Callable[[ExecutionSlot], None], changed: Callable[[], None],
                 finished: Callable[[], None]) -> None:
        self.execute = execute
        self.changed = changed
        self.finished = finished
        self.condition = threading.Condition()
        self.active: dict[ResourceKey, ExecutionSlot] = {}
        self.cleaning: set[ResourceKey] = set()

    @contextmanager
    def reserve_checkout(self, key: ResourceKey) -> Iterator[bool]:
        with self.condition:
            reserved = key not in self.active and key not in self.cleaning
            if reserved:
                self.cleaning.add(key)
        try:
            yield reserved
        finally:
            if reserved:
                with self.condition:
                    self.cleaning.remove(key)
                self.changed()

    def cleaning_resources(self) -> set[ResourceKey]:
        with self.condition:
            return set(self.cleaning)

    def repositories(self) -> set[int]:
        return {key[0] for key in self.resources()}

    def resources(self) -> set[ResourceKey]:
        with self.condition:
            return set(self.active)

    def snapshot(self) -> list[dict[str, Any]]:
        with self.condition:
            return [slot.view() for slot in self.active.values()]

    def owns(self, job_id: int) -> bool:
        with self.condition:
            return any(slot.job["id"] == job_id for slot in self.active.values())

    def claim(self, queue: Queue, config: dict[str, Any], generations: dict[str, str], blocked: set[str],
              *, execution_available: bool, recovery_available: bool = True,
              recovery_requires_checkout: Callable[[sqlite3.Row], bool] | None = None) -> bool:
        with self.condition:
            if len(self.active) >= config["max_concurrent_jobs"]:
                return False
            # Discovery can change the row's state before its thread exits.
            # Serialize claims with registration and release of these slots.
            job = queue.claim(
                generations, blocked, set(self.active), execution_available=execution_available,
                cleaning=self.cleaning, recovery_available=recovery_available,
                recovery_requires_checkout=recovery_requires_checkout,
            )
            if job is None:
                return False
            slot = ExecutionSlot(job, config)
            self.active[resource_key(job)] = slot
        thread = threading.Thread(target=self.run, name=f"codex-job-{job['id']}", args=(slot,))
        try:
            thread.start()
        except RuntimeError:
            # Failure to start a thread means there is no underlying work to drain.
            try:
                queue.update(job, "queued")
            finally:
                self.release(slot)
            raise
        self.changed()
        return True

    def update(self, slot: ExecutionSlot, **fields: Any) -> None:
        with self.condition:
            slot.progress.update(fields)
        self.changed()

    def release(self, slot: ExecutionSlot) -> None:
        with self.condition:
            del self.active[resource_key(slot.job)]
            self.condition.notify_all()
        self.finished()

    def run(self, slot: ExecutionSlot) -> None:
        try:
            self.execute(slot)
        finally:
            self.release(slot)

    def drain(self) -> None:
        with self.condition:
            self.condition.wait_for(lambda: not self.active)

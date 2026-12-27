"""Bounded, thread-safe invalidation delivery to WebSocket connections."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import anyio
from fastapi import WebSocket, WebSocketDisconnect

TOPICS = frozenset({"worker.changed", "jobs.changed", "repositories.changed",
                    "configuration.changed", "job.log.changed", "job.activity.changed", "job.changes.changed",
                    "heartbeat.changed", "software.changed", "usage.refresh"})
MAX_JOB_IDS = 64


@dataclass(frozen=True)
class Change:
    topic: str
    job_id: int | None = None


class Batch:
    """Coalesce equal changes, falling back to a topic-wide invalidation."""

    def __init__(self) -> None:
        self.changes: dict[str, set[int] | None] = {}

    def add(self, change: Change) -> None:
        topic = change.topic
        if change.job_id is None:
            self.changes[topic] = None
            return
        ids = self.changes.setdefault(topic, set())
        if ids is not None:
            ids.add(change.job_id)
            if len(ids) > MAX_JOB_IDS:
                self.changes[topic] = None

    def merge(self, other: Batch) -> None:
        for topic, ids in other.changes.items():
            if ids is None:
                self.add(Change(topic))
            else:
                for job_id in ids:
                    self.add(Change(topic, job_id))

    def drain(self) -> dict:
        event = {"types": sorted(self.changes)}
        for topic, key in (("jobs.changed", "job_ids"), ("job.log.changed", "log_job_ids"),
                           ("job.activity.changed", "activity_job_ids"), ("job.changes.changed", "changes_job_ids")):
            ids = self.changes.get(topic)
            if ids is not None:
                event[key] = sorted(ids)
        self.changes.clear()
        return event


class ChangeHub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pending = Batch()
        self.scheduled = False
        self.clients: dict[asyncio.Event, Batch] = {}
        self.timer: asyncio.TimerHandle | None = None

    def start(self) -> None:
        with self.lock:
            self.loop = asyncio.get_running_loop()

    def notify(self, topic: str, job_id: int | None = None) -> None:
        if topic not in TOPICS:
            raise ValueError(f"Unknown change topic: {topic}")
        with self.lock:
            if self.loop is None:
                return
            self.pending.add(Change(topic, job_id))
            if not self.scheduled:
                self.scheduled = True
                self.loop.call_soon_threadsafe(self.schedule_flush)

    def schedule_flush(self) -> None:
        # Batch rapid output without scheduling one loop callback per log write.
        if self.loop is not None:
            self.timer = self.loop.call_later(0.15, self.flush)

    def flush(self) -> None:
        with self.lock:
            batch = self.pending
            self.pending = Batch()
            self.scheduled = False
        for wake, mailbox in self.clients.items():
            mailbox.merge(batch)
            wake.set()

    def close(self) -> None:
        with self.lock:
            self.loop = None
            self.pending = Batch()
            self.scheduled = False
        if self.timer is not None:
            self.timer.cancel()
        for wake in self.clients:
            wake.set()

    @contextmanager
    def subscribe(self) -> Iterator[tuple[asyncio.Event, Batch]]:
        wake = asyncio.Event()
        mailbox = Batch()
        mailbox.add(Change("sync"))
        self.clients[wake] = mailbox
        wake.set()
        try:
            yield wake, mailbox
        finally:
            del self.clients[wake]

    async def serve(self, socket: WebSocket, heartbeat: Callable[[], float | None]) -> None:
        async def close_socket(code: int = 1000) -> None:
            with anyio.move_on_after(1):
                try:
                    await socket.close(code=code)
                except (RuntimeError, OSError, WebSocketDisconnect):
                    pass

        with self.subscribe() as (wake, mailbox):
            await socket.accept()
            async with anyio.create_task_group() as tasks:
                async def receive() -> None:
                    try:
                        # Read disconnects even when there are no changes. The
                        # application has no client-to-server message protocol.
                        if (await socket.receive())["type"] != "websocket.disconnect":
                            await close_socket(1008)
                    finally:
                        tasks.cancel_scope.cancel()

                async def send() -> None:
                    try:
                        while self.loop is not None:
                            await wake.wait()
                            if self.loop is None:
                                break
                            wake.clear()
                            event = mailbox.drain()
                            if "heartbeat.changed" in event["types"]:
                                event["heartbeat"] = heartbeat()
                            with anyio.fail_after(5):
                                await socket.send_json(event)
                        await close_socket()
                    except TimeoutError:
                        await close_socket(1013)
                    except (OSError, WebSocketDisconnect):
                        pass
                    finally:
                        tasks.cancel_scope.cancel()

                tasks.start_soon(receive)
                tasks.start_soon(send)

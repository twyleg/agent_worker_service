"""Adapt App Server items and deltas to the existing redacted job log."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_worker_service.log_stream import LOG_WRITE_LOCK, MAX_LINE
from agent_worker_service.redaction import Redactor

DELTA_METHODS = frozenset(
    {
        "item/agentMessage/delta",
        "item/commandExecution/outputDelta",
        "item/fileChange/outputDelta",
    }
)
MAX_PARTIAL_STREAMS = 128
MAX_PARTIAL_LINE = 65536


@dataclass
class PendingDelta:
    method: str
    params: dict
    text: str = ""
    dropping: bool = False

    def append(self, delta: str) -> Iterator[str]:
        # A credential may span JSON-RPC delta boundaries. Redact only after
        # assembling a complete line, or when the item finishes.
        parts = delta.split("\n")
        for index, part in enumerate(parts):
            complete = index < len(parts) - 1
            if self.dropping:
                if complete:
                    self.dropping = False
                continue
            self.text += part
            if len(self.text) > MAX_PARTIAL_LINE:
                self.text = ""
                self.dropping = not complete
                yield "[Oversized log line omitted]"
            elif complete:
                yield self.text + "\n"
                self.text = ""

    def event(self, text: str) -> dict:
        return {"method": self.method, "params": {**self.params, "delta": text}}


class CodexEventLog:
    def __init__(
        self, path: Path, redactor: Redactor, changed: Callable[[], None] | None = None
    ) -> None:
        self.path = path
        self.redactor = redactor
        self.changed = changed
        self.pending: dict[tuple[str, str], PendingDelta] = {}

    def __call__(self, message: Any) -> None:
        line = self.redactor.text(
            json.dumps(self.redactor.value(message), ensure_ascii=False)
        )
        if len(line.encode()) > MAX_LINE:
            line = "[Oversized Codex event omitted]"
        with LOG_WRITE_LOCK, self.path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
        if self.changed:
            self.changed()

    def event(self, message: dict) -> None:
        method, params = message["method"], message["params"]
        item = params.get("item")
        if not isinstance(item, dict):
            item = {}
        if item.get("type") in ("userMessage", "reasoning") or method.startswith(
            "item/reasoning/"
        ):
            return
        if (
            method in DELTA_METHODS
            and isinstance(params.get("delta"), str)
            and isinstance(params.get("itemId"), str)
        ):
            key = (method, params["itemId"])
            if key not in self.pending:
                if len(self.pending) >= MAX_PARTIAL_STREAMS:
                    # Complete items still carry their final output. Bound
                    # memory even if a server starts many unfinished streams.
                    return
                self.pending[key] = PendingDelta(
                    method,
                    {
                        k: params[k]
                        for k in ("threadId", "turnId", "itemId")
                        if k in params
                    },
                )
            buffer = self.pending[key]
            for line in buffer.append(params["delta"]):
                self(buffer.event(line))
            return
        if method == "item/completed" and isinstance(item.get("id"), str):
            self.flush(item["id"])
        self(message)

    def flush(self, item_id: str | None = None) -> None:
        for key in list(self.pending):
            if item_id is not None and key[1] != item_id:
                continue
            buffer = self.pending.pop(key)
            if buffer.text and not buffer.dropping:
                self(buffer.event(buffer.text))

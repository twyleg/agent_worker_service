"""Persist normalized, job-scoped Codex activity and serve bounded snapshots."""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from agent_worker_service.activity_changes import (
    ChangeCapture,
    diff_details,
    read_changes,
    read_changes_summary,
)
from agent_worker_service.redaction import Redactor

FLUSH_INTERVAL = 0.25
MAX_TEXT = 16384
MAX_SUMMARY = 240
MAX_PLAN_STEPS = 100
MAX_ITEM_FILES = 10
MAX_ITEM_DIFF = 4096
MAX_PAGE_BYTES = 512 * 1024
TRUNCATED = "\n[Output truncated]"
SENSITIVE_KEY = re.compile(
    r"token|password|secret|credential|authorization|cookie|api.?key|private.?key|access.?key|headers|^env",
    re.IGNORECASE,
)
ITEM_TYPES = {
    "agentMessage": "message",
    "commandExecution": "command",
    "fileChange": "file",
    "mcpToolCall": "tool",
    "dynamicToolCall": "tool",
    "webSearch": "tool",
    "imageView": "tool",
    "imageGeneration": "tool",
    "collabAgentToolCall": "tool",
    "sleep": "tool",
    "contextCompaction": "lifecycle",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts (
    number INTEGER PRIMARY KEY, thread_id TEXT, turn_id TEXT,
    started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL,
    plan TEXT, plan_explanation TEXT, last_activity_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, attempt INTEGER NOT NULL,
    item_key TEXT NOT NULL, revision INTEGER NOT NULL, type TEXT NOT NULL,
    summary TEXT NOT NULL, status TEXT NOT NULL,
    started_at REAL, completed_at REAL, details TEXT NOT NULL,
    UNIQUE(attempt, item_key)
);
CREATE INDEX IF NOT EXISTS activity_sequence ON entries(attempt, sequence);
CREATE INDEX IF NOT EXISTS activity_revision ON entries(attempt, revision);
CREATE INDEX IF NOT EXISTS activity_status ON entries(attempt, status, sequence);
"""


def bounded(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) > limit:
        return text[:limit] + TRUNCATED
    return text


def string(value: Any) -> str:
    return value if isinstance(value, str) else ""


def redacted_text(value: str, redactor: Redactor) -> str:
    # JSON can contain escaped lone surrogates. Keep SQLite and REST output valid UTF-8.
    return redactor.text(value).encode("utf-8", errors="replace").decode("utf-8")


def number(value: Any) -> int | None:
    return value if type(value) is int and -(2**63) <= value < 2**64 else None


def timestamp(value: Any, *, milliseconds: bool = False) -> float | None:
    integer = number(value)
    scale = 1000 if milliseconds else 1
    if integer is None or not 0 <= integer <= 253402300799 * scale:
        return None
    return integer / scale


def safe_value(
    value: Any, redactor: Redactor, depth: int = 0, budget: list[int] | None = None
) -> Any:
    """Keep tool details bounded and mask conventional sensitive fields."""
    if budget is None:
        budget = [MAX_TEXT]
    budget[0] -= 16
    if depth >= 5 or budget[0] <= 0:
        return "[Nested data omitted]"
    if isinstance(value, dict):
        if value.get("type") in (
            "image",
            "audio",
            "inputImage",
            "inputAudio",
        ) or string(value.get("mimeType")).startswith(("image/", "audio/", "video/")):
            return "[Binary content omitted]"
        mapping: dict[str, Any] = {}
        for key, item in itertools.islice(value.items(), 30):
            name = bounded(redacted_text(str(key), redactor), MAX_SUMMARY)
            budget[0] -= len(name)
            mapping[name] = (
                "[redacted]"
                if SENSITIVE_KEY.search(str(key))
                else safe_value(item, redactor, depth + 1, budget)
            )
            if budget[0] <= 0:
                break
        if len(value) > 30 or budget[0] <= 0:
            mapping["…"] = "[Additional fields omitted]"
        return mapping
    if isinstance(value, list):
        items: list[Any] = []
        for item in value[:30]:
            items.append(safe_value(item, redactor, depth + 1, budget))
            if budget[0] <= 0:
                break
        if len(value) > 30 or budget[0] <= 0:
            items.append("[Additional items omitted]")
        return items
    if isinstance(value, str):
        text = bounded(redacted_text(value, redactor), min(4096, max(0, budget[0])))
        budget[0] -= len(text)
        return text
    if (
        value is None
        or type(value) in (bool, int)
        or (type(value) is float and math.isfinite(value))
    ):
        return value
    return "[Unsupported value omitted]"


def activity_path(directory: Path) -> Path:
    return directory / "activity.sqlite3"


def connect_read(directory: Path) -> sqlite3.Connection:
    db = sqlite3.connect(
        activity_path(directory).as_uri() + "?mode=ro", uri=True, timeout=2
    )
    db.row_factory = sqlite3.Row
    return db


def entry_view(row: sqlite3.Row, attempt: dict) -> dict:
    entry = dict(row)
    entry["details"] = json.loads(entry["details"])
    entry["thread_id"] = attempt["thread_id"]
    entry["turn_id"] = attempt["turn_id"]
    entry["id"] = entry.pop("item_key")
    if entry["status"] == "running" and attempt["status"] != "running":
        entry["status"] = "interrupted"
    return entry


def attempt_view(row: sqlite3.Row, status: str) -> dict:
    attempt = dict(row)
    attempt["plan"] = (
        json.loads(attempt["plan"]) if attempt["plan"] is not None else None
    )
    if attempt["status"] == "running" and status != "running":
        attempt["recording_incomplete"] = True
        attempt["status"] = status
    return attempt


def empty_activity() -> dict:
    return {
        "recorded": False,
        "attempts": [],
        "attempt": None,
        "entries": [],
        "cursor": "",
        "reset": True,
        "more": False,
        "has_earlier": False,
        "current": None,
        "changes": None,
    }


def read_activity(
    directory: Path,
    *,
    running: bool,
    attempt_states: dict[int, str] | None = None,
    attempt_number: int | None = None,
    cursor: str = "",
    before: int | None = None,
    limit: int = 50,
) -> dict:
    if not activity_path(directory).is_file():
        return empty_activity()
    with closing(connect_read(directory)) as db:
        db.execute("BEGIN")
        attempts = [
            dict(row)
            for row in db.execute(
                "SELECT number, thread_id, turn_id, started_at, finished_at, status FROM attempts ORDER BY number DESC"
            )
        ]
        if not attempts:
            return empty_activity()
        latest = attempts[0]["number"]
        for item in attempts:
            if item["status"] != "running":
                continue
            # The worker may finish even if optional activity recording lost a
            # write. Prefer its durable outcome to an inferred interruption.
            outcome = (attempt_states or {}).get(item["number"])
            if outcome in ("completed", "failed", "interrupted"):
                item["status"] = outcome
            elif not running or item["number"] != latest:
                item["status"] = "interrupted"
            if item["status"] != "running":
                item["recording_incomplete"] = True
        selected = latest if attempt_number is None else attempt_number
        row = db.execute(
            "SELECT * FROM attempts WHERE number=?", (selected,)
        ).fetchone()
        if row is None:
            return {**empty_activity(), "attempts": attempts}
        status = next(item["status"] for item in attempts if item["number"] == selected)
        attempt = attempt_view(row, status)
        revision = db.execute(
            "SELECT coalesce(max(revision), 0) FROM entries WHERE attempt=?",
            (selected,),
        ).fetchone()[0]
        since = None
        if cursor:
            try:
                cursor_attempt, cursor_revision = (
                    int(value) for value in cursor.split(":")
                )
                if cursor_attempt == selected and 0 <= cursor_revision <= revision:
                    since = cursor_revision
            except ValueError:
                pass
        if limit == 0:
            rows = []
        elif before is not None:
            rows = db.execute(
                "SELECT * FROM entries WHERE attempt=? AND sequence<? ORDER BY sequence DESC LIMIT ?",
                (selected, before, limit + 1),
            ).fetchall()
        elif since is not None:
            rows = db.execute(
                "SELECT * FROM entries WHERE attempt=? AND revision>? ORDER BY revision LIMIT ?",
                (selected, since, limit + 1),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM entries WHERE attempt=? ORDER BY sequence DESC LIMIT ?",
                (selected, limit + 1),
            ).fetchall()
        page: list[sqlite3.Row] = []
        size = 0
        for row in rows[:limit]:
            size += len(row["details"].encode()) + len(row["summary"].encode()) + 512
            if page and size > MAX_PAGE_BYTES:
                break
            page.append(row)
        more = before is None and since is not None and len(rows) > len(page)
        rows = page
        next_revision = rows[-1]["revision"] if more else revision
        entries = [
            entry_view(row, attempt)
            for row in sorted(rows, key=lambda row: row["sequence"])
        ]
        has_earlier = bool(
            entries
            and db.execute(
                "SELECT 1 FROM entries WHERE attempt=? AND sequence<? LIMIT 1",
                (selected, entries[0]["sequence"]),
            ).fetchone()
        )
        current = current_activity(db, attempt)
    job_id = int(directory.name) if directory.name.isdecimal() else None
    for entry in entries:
        entry["job_id"] = job_id
    return {
        "recorded": True,
        "job_id": job_id,
        "attempts": attempts,
        "attempt": attempt,
        "entries": entries,
        "cursor": f"{selected}:{next_revision}",
        "reset": since is None and before is None,
        "more": more,
        "has_earlier": has_earlier,
        "current": current,
        "changes": read_changes_summary(directory, selected),
    }


def current_activity(db: sqlite3.Connection, attempt: dict) -> dict:
    state = attempt["status"]
    if state != "running":
        return {
            "summary": {
                "completed": "Execution completed",
                "failed": "Execution failed",
                "interrupted": "Execution interrupted",
            }.get(state, state),
            "started_at": None,
            "updated_at": attempt["last_activity_at"],
        }
    active = db.execute(
        "SELECT type, summary, started_at, details FROM entries WHERE attempt=? AND status='running' "
        "AND type IN ('command','file','tool','message') ORDER BY sequence DESC LIMIT 1",
        (attempt["number"],),
    ).fetchone()
    if active is not None:
        category = active["type"]
        details = json.loads(active["details"])
        if category == "message":
            summary = (
                "Preparing final response"
                if active["summary"] == "Final response"
                else "Receiving agent message"
            )
        elif category == "file":
            files = details.get("files", [])
            if len(files) == 1:
                file = files[0]
                verb = {
                    "created": "Creating",
                    "deleted": "Deleting",
                    "renamed": "Renaming",
                }.get(file["kind"], "Updating")
                summary = verb + " " + file["path"]
            else:
                summary = "Applying file changes"
        elif category == "command":
            summary = details.get("operation") or "Running " + active["summary"]
        else:
            summary = "Executing " + active["summary"]
        started = active["started_at"]
    else:
        summary = (
            "Waiting for Codex output"
            if attempt["turn_id"]
            else "Starting Codex execution"
        )
        started = None
    return {
        "summary": summary,
        "started_at": started,
        "updated_at": attempt["last_activity_at"],
    }


def read_job_changes(directory: Path, attempt_number: int | None = None) -> dict:
    if not activity_path(directory).is_file():
        return {"recorded": False, "files": []}
    with closing(connect_read(directory)) as db:
        if attempt_number is None:
            row = db.execute("SELECT max(number) FROM attempts").fetchone()
            attempt_number = row[0]
        if attempt_number is None:
            return {"recorded": False, "files": []}
        snapshot = read_changes(directory, attempt_number)
        if snapshot is None or (
            not snapshot.get("files") and snapshot.get("snapshot_error")
        ):
            # Codex patch items remain useful if Git could not provide a checkout
            # snapshot. They are operation-level patches, not an aggregate diff.
            files: dict[str, dict] = {}
            recorded_at = None
            for row in db.execute(
                "SELECT details, completed_at FROM entries WHERE attempt=? AND type='file' AND status='completed' ORDER BY sequence DESC LIMIT 100",
                (attempt_number,),
            ):
                if recorded_at is None:
                    recorded_at = row["completed_at"]
                for file in json.loads(row["details"]).get("files", []):
                    if len(files) < 100:
                        files.setdefault(file["path"], file)
                if len(files) >= 100:
                    break
            if files:
                return {
                    "recorded": True,
                    "attempt": attempt_number,
                    "count": None,
                    "files": list(files.values()),
                    "captured_count": len(files),
                    "truncated": True,
                    "final": False,
                    "recorded_at": recorded_at,
                    "source": "codex",
                    "snapshot_error": "Checkout snapshot unavailable. Codex-reported file operations may omit changes or be superseded by later edits.",
                }
    return (
        {"recorded": True, **snapshot}
        if snapshot is not None
        else {"recorded": False, "files": []}
    )


class ActivityRecorder:
    """One writer per execution attempt, with durable upserts and indexed cursors."""

    def __init__(
        self,
        directory: Path,
        cwd: Path,
        redactor: Redactor,
        changed: Callable[[], None],
        attempt: int | None = None,
        changes_changed: Callable[[], None] | None = None,
    ) -> None:
        self.directory = directory
        self.cwd = cwd
        self.redactor = redactor
        self.changed = changed
        path = activity_path(directory)
        path.touch(mode=0o600, exist_ok=True)
        path.chmod(0o600)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            last = self.db.execute(
                "SELECT coalesce(max(number), 0) FROM attempts"
            ).fetchone()[0]
            self.attempt = last + 1 if attempt is None else attempt
            if self.attempt <= last:
                raise sqlite3.IntegrityError(
                    "Activity attempt already recorded or out of order"
                )
            now = time.time()
            self.db.execute(
                "UPDATE attempts SET status='interrupted' WHERE status='running'"
            )
            self.db.execute(
                "INSERT INTO attempts(number, started_at, status, last_activity_at) VALUES (?, ?, 'running', ?)",
                (self.attempt, now, now),
            )
            self.db.commit()
        except (sqlite3.Error, OSError):
            self.db.close()
            raise
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.revision = 0
        self.last_flush = time.monotonic()
        self.capture = ChangeCapture(
            cwd, directory, self.attempt, redactor, changes_changed or changed
        )
        try:
            self.entry(
                "lifecycle:start",
                "lifecycle",
                "Execution started",
                "completed",
                {},
                now,
                now,
            )
            self.flush(force=True)
        except (sqlite3.Error, OSError):
            self.db.close()
            raise

    def start_capture(self) -> None:
        self.capture.start()

    def bind(self, thread_id: str, turn_id: str | None = None) -> None:
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.db.execute(
            "UPDATE attempts SET thread_id=?, turn_id=? WHERE number=?",
            (
                self.text(thread_id, 512),
                self.text(turn_id, 512) if turn_id else None,
                self.attempt,
            ),
        )
        self.flush(force=True)

    def flush(self, *, force: bool = False) -> None:
        if self.db.in_transaction and (
            force or time.monotonic() - self.last_flush >= FLUSH_INTERVAL
        ):
            self.db.commit()
            self.last_flush = time.monotonic()
            self.changed()

    def get(self, key: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM entries WHERE attempt=? AND item_key=?", (self.attempt, key)
        ).fetchone()

    def entry(
        self,
        key: str,
        category: str,
        summary: str,
        status: str,
        details: dict,
        started: float | None = None,
        completed: float | None = None,
    ) -> None:
        self.revision += 1
        summary = bounded(redacted_text(summary, self.redactor), MAX_SUMMARY)
        # The values assembled by event handlers are already bounded and redacted.
        payload = json.dumps(details, ensure_ascii=False)
        self.db.execute(
            """INSERT INTO entries(attempt, item_key, revision, type, summary, status,
                         started_at, completed_at, details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                         ON CONFLICT(attempt, item_key) DO UPDATE SET revision=excluded.revision,
                         summary=excluded.summary, status=excluded.status,
                         started_at=coalesce(entries.started_at,excluded.started_at),
                         completed_at=excluded.completed_at, details=excluded.details""",
            (
                self.attempt,
                key,
                self.revision,
                category,
                summary,
                status,
                started,
                completed,
                payload,
            ),
        )
        self.db.execute(
            "UPDATE attempts SET last_activity_at=? WHERE number=?",
            (time.time(), self.attempt),
        )
        self.flush()

    def text(self, value: Any, limit: int = MAX_TEXT) -> str:
        return bounded(redacted_text(string(value), self.redactor), limit)

    def item_key(self, item_id: str) -> str:
        sanitized = redacted_text(item_id, self.redactor)
        if sanitized != item_id or len(item_id) > 512:
            return (
                "item:" + hashlib.sha256(item_id.encode(errors="replace")).hexdigest()
            )
        return "item:" + item_id

    def event(self, event: dict) -> None:
        method, params = event.get("method"), event.get("params", {})
        if (
            self.turn_id is None
            or not isinstance(params, dict)
            or params.get("threadId") != self.thread_id
            or params.get("turnId") != self.turn_id
        ):
            return
        if method in ("item/started", "item/completed"):
            self.item(params, complete=method == "item/completed")
        elif method in (
            "item/agentMessage/delta",
            "item/agentMessage/preview",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
        ):
            self.delta(method, params)
        elif method == "turn/plan/updated":
            self.plan(params)
        elif method == "turn/diff/updated":
            self.capture.request()
        elif method in ("turn/started", "turn/completed"):
            self.turn_event(method, params)
        elif method == "item/fileChange/patchUpdated":
            item_id = params.get("itemId")
            if isinstance(item_id, str):
                self.item(
                    {
                        "item": {
                            "id": item_id,
                            "type": "fileChange",
                            "changes": params.get("changes"),
                        }
                    },
                    complete=False,
                )
        elif method == "item/mcpToolCall/progress":
            self.tool_progress(params)
        elif method == "error":
            error = params.get("error")
            message = (
                self.text(error.get("message"))
                if isinstance(error, dict)
                else self.text(error)
            )
            category = "warning" if params.get("willRetry") else "error"
            self.entry(
                f"error:{self.revision + 1}",
                category,
                message or "Codex execution error",
                "completed",
                {"message": message},
                time.time(),
                time.time(),
            )
        # Even an ignored event can arrive while a preceding batch is pending.
        self.flush()

    def turn_event(self, method: str, params: dict) -> None:
        turn = params.get("turn")
        if not isinstance(turn, dict):
            return
        if method == "turn/started":
            started = timestamp(turn.get("startedAt")) or time.time()
            if self.get("turn:start") is None:
                self.entry(
                    "turn:start",
                    "lifecycle",
                    "Codex turn started",
                    "completed",
                    {},
                    started,
                    started,
                )
            return
        # Some server versions include a final agent message only in the terminal turn.
        if turn.get("status") == "completed" and isinstance(turn.get("items"), list):
            for item in turn["items"]:
                if isinstance(item, dict) and item.get("type") == "agentMessage":
                    self.item({"item": item}, complete=True)

    def tool_progress(self, params: dict) -> None:
        item_id = params.get("itemId")
        if not isinstance(item_id, str) or not isinstance(params.get("message"), str):
            return
        key = self.item_key(item_id)
        previous = self.get(key)
        if (
            previous is None
            or previous["type"] != "tool"
            or previous["status"] != "running"
        ):
            return
        details = json.loads(previous["details"])
        details["progress"] = self.text(params["message"], 2048)
        self.entry(
            key, "tool", previous["summary"], "running", details, previous["started_at"]
        )

    def item(self, params: dict, *, complete: bool) -> None:
        item = params.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return
        category = ITEM_TYPES.get(string(item.get("type")))
        if category is None:
            return
        key = self.item_key(item["id"])
        previous = self.get(key)
        if previous is not None and previous["status"] != "running":
            return  # Repeated start/completion cannot reopen a finished item.
        now = time.time()
        started = timestamp(params.get("startedAtMs"), milliseconds=True)
        if started is None and not complete:
            started = now
        completed = (
            (timestamp(params.get("completedAtMs"), milliseconds=True) or now)
            if complete
            else None
        )
        details = json.loads(previous["details"]) if previous is not None else {}
        if complete:
            details.pop("preview", None)
        summary = self.item_details(category, item, details, complete)
        status = "completed" if complete else "running"
        if complete and (
            item.get("status") in ("failed", "declined")
            or item.get("success") is False
            or (category == "command" and number(item.get("exitCode")) not in (0, None))
        ):
            status = "failed"
        self.entry(key, category, summary, status, details, started, completed)
        if complete and category in ("command", "file", "tool"):
            self.capture.request()

    def item_details(
        self, category: str, item: dict, details: dict, complete: bool
    ) -> str:
        duration = number(item.get("durationMs"))
        if duration is not None and duration >= 0:
            details["duration_seconds"] = duration / 1000
        if category == "message":
            if isinstance(item.get("text"), str) and (
                complete or not details.get("text")
            ):
                details["text"] = self.text(item["text"])
            if item.get("phase") == "final_answer":
                details["phase"] = "final_answer"
            return (
                "Final response"
                if details.get("phase") == "final_answer"
                else "Agent message"
            )
        if category == "command":
            for source, target in (
                ("command", "command"),
                ("cwd", "cwd"),
                ("aggregatedOutput", "output"),
            ):
                if isinstance(item.get(source), str) and (
                    complete or target != "output" or not details.get("output")
                ):
                    details[target] = self.text(item[source])
            if number(item.get("exitCode")) is not None:
                details["exit_code"] = item["exitCode"]
            actions = item.get("commandActions")
            if (
                isinstance(actions, list)
                and len(actions) == 1
                and isinstance(actions[0], dict)
            ):
                action = actions[0]
                if action.get("type") == "read" and action.get("name"):
                    details["operation"] = "Reading " + self.text(
                        action["name"], MAX_SUMMARY
                    )
                elif action.get("type") == "search" and action.get("query"):
                    details["operation"] = "Searching for " + self.text(
                        action["query"], MAX_SUMMARY
                    )
                elif action.get("type") == "listFiles":
                    details["operation"] = "Listing files" + (
                        " in " + self.text(action["path"], MAX_SUMMARY)
                        if action.get("path")
                        else ""
                    )
            return details.get("command") or "Command"
        if category == "file":
            files = self.file_details(item.get("changes"))
            if files:
                details["files"] = files
                details["files_truncated"] = len(item["changes"]) > MAX_ITEM_FILES
            if len(details.get("files", [])) == 1:
                file = details["files"][0]
                return file["kind"].capitalize() + " " + file["path"]
            return f"File changes ({len(details.get('files', []))})"
        if category == "lifecycle":
            return "Conversation context compacted"
        name = self.text(item.get("tool"), MAX_SUMMARY) or item["type"]
        server = self.text(item.get("server") or item.get("namespace"), MAX_SUMMARY)
        details["tool"] = name
        if server:
            details["server"] = server
        if "arguments" in item:
            details["arguments"] = bounded(
                json.dumps(
                    safe_value(item["arguments"], self.redactor), ensure_ascii=False
                )
            )
        if "query" in item:
            details["query"] = self.text(item["query"])
        result = item.get("result")
        content = (
            result.get("content")
            if isinstance(result, dict)
            else item.get("contentItems")
        )
        if isinstance(content, list):
            # Textual tool results are sufficient for diagnostics. Never embed binary/image data.
            texts = [
                self.text(part.get("text"))
                for part in content[:20]
                if isinstance(part, dict) and part.get("type") in ("text", "inputText")
            ]
            if texts:
                details["output"] = bounded("\n".join(texts))
        if (
            isinstance(result, dict)
            and "structuredContent" in result
            and not details.get("output")
        ):
            details["output"] = bounded(
                json.dumps(
                    safe_value(result["structuredContent"], self.redactor),
                    ensure_ascii=False,
                )
            )
        error = item.get("error")
        if isinstance(error, dict):
            details["error"] = self.text(error.get("message"))
        return (server + " · " if server else "") + name

    def file_details(self, changes: Any) -> list[dict]:
        if not isinstance(changes, list):
            return []
        files = []
        for change in changes[:MAX_ITEM_FILES]:
            if not isinstance(change, dict) or not isinstance(change.get("path"), str):
                continue
            # Paths are display data only; never open files identified by Codex.
            path = self.display_path(change["path"])
            if path is None:
                continue
            kind = change.get("kind")
            kind = kind if isinstance(kind, dict) else {}
            operation = {
                "add": "created",
                "delete": "deleted",
                "update": "modified",
            }.get(string(kind.get("type")), "modified")
            old_path = None
            move_path = self.display_path(kind.get("move_path"))
            if move_path:
                operation = "renamed"
                old_path, path = path, move_path
            raw_diff = string(change.get("diff"))
            details = diff_details(
                raw_diff.encode(errors="replace"), False, self.redactor
            )
            details.pop("fingerprint")
            if len(details["diff"]) > MAX_ITEM_DIFF:
                details["diff"] = details["diff"][:MAX_ITEM_DIFF]
                details["truncated"] = True
            if not any(line.startswith("@@ ") for line in raw_diff.splitlines()):
                details.update(additions=None, deletions=None)
            files.append(
                {"path": path, "old_path": old_path, "kind": operation, **details}
            )
        return files

    def display_path(self, value: Any) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        path = Path(value)
        if path.is_absolute():
            try:
                path = path.relative_to(self.cwd)
            except ValueError:
                return None
        return None if ".." in path.parts else self.text(str(path), 512)

    def delta(self, method: str, params: dict) -> None:
        item_id, delta = params.get("itemId"), params.get("delta")
        if not isinstance(item_id, str) or not isinstance(delta, str):
            return
        key = self.item_key(item_id)
        previous = self.get(key)
        category, field, summary = {
            "item/agentMessage/delta": ("message", "text", "Agent message"),
            "item/agentMessage/preview": ("message", "preview", "Agent message"),
            "item/commandExecution/outputDelta": ("command", "output", "Command"),
            "item/fileChange/outputDelta": ("file", "output", "File changes"),
        }[method]
        if previous is not None:
            if previous["status"] != "running" or previous["type"] != category:
                return
            details = json.loads(previous["details"])
            summary = previous["summary"]
            started = previous["started_at"]
        else:
            details = {}
            started = time.time()
        if field == "preview":
            preview = bounded(
                redacted_text(delta, self.redactor),
                max(0, MAX_TEXT - len(details.get("text", ""))),
            )
            if preview == details.get("preview") or details.get("text", "").endswith(
                TRUNCATED
            ):
                return
            details["preview"] = preview
            self.entry(key, category, summary, "running", details, started)
            return
        if category == "message":
            details.pop("preview", None)
        existing = details.get(field, "")
        if existing.endswith(TRUNCATED):
            return
        # CodexEventLog assembles complete lines across delta boundaries first.
        details[field] = bounded(existing + redacted_text(delta, self.redactor))
        self.entry(key, category, summary, "running", details, started)

    def plan(self, params: dict) -> None:
        if not isinstance(params.get("plan"), list):
            return
        steps = []
        for step in params["plan"][:MAX_PLAN_STEPS]:
            if not isinstance(step, dict) or not isinstance(step.get("step"), str):
                continue
            status = {
                "pending": "pending",
                "inProgress": "in_progress",
                "completed": "completed",
            }.get(string(step.get("status")))
            if status:
                steps.append({"step": self.text(step["step"], 512), "status": status})
        explanation = self.text(params.get("explanation"), 2048)
        if len(params["plan"]) > MAX_PLAN_STEPS:
            explanation += " [Additional plan steps omitted]"
        payload = json.dumps(steps)
        previous = self.db.execute(
            "SELECT plan, plan_explanation FROM attempts WHERE number=?",
            (self.attempt,),
        ).fetchone()
        if previous["plan"] == payload and previous["plan_explanation"] == explanation:
            return
        self.db.execute(
            "UPDATE attempts SET plan=?, plan_explanation=? WHERE number=?",
            (payload, explanation, self.attempt),
        )
        self.entry(
            f"plan:{self.revision + 1}",
            "plan",
            "Implementation plan updated",
            "completed",
            {"plan": steps, "explanation": explanation},
            time.time(),
            time.time(),
        )

    def finish(self, status: str, error: str = "") -> None:
        try:
            now = time.time()
            # Preserve incomplete streams without presenting them as running after termination.
            self.db.execute(
                "UPDATE entries SET status='interrupted', revision=?+sequence, completed_at=? WHERE attempt=? AND status='running'",
                (self.revision, now, self.attempt),
            )
            self.revision = self.db.execute(
                "SELECT coalesce(max(revision), 0) FROM entries WHERE attempt=?",
                (self.attempt,),
            ).fetchone()[0]
            self.db.execute(
                "UPDATE attempts SET status=?, finished_at=? WHERE number=?",
                (status, now, self.attempt),
            )
            self.entry(
                "lifecycle:end",
                "lifecycle" if status == "completed" else "error",
                "Execution " + status,
                status,
                {"error": self.text(error)} if error else {},
                now,
                now,
            )
            self.flush(force=True)
        finally:
            self.db.close()
            self.capture.finish()

    def close(self) -> None:
        try:
            self.db.close()
        finally:
            self.capture.stop()

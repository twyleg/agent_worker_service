"""Structured activity is durable, bounded, and independent of publication."""

from __future__ import annotations

import json
from pathlib import Path

from test_codex_app_server import repository
from test_github_workflow import git

from agent_worker_service.activity import (
    MAX_TEXT,
    ActivityRecorder,
    read_activity,
    read_job_changes,
)
from agent_worker_service.activity_changes import (
    MAX_DIFF,
    ChangeCapture,
    checkout_changes,
)
from agent_worker_service.codex_event_log import CodexEventLog
from agent_worker_service.redaction import Redactor


def event(
    method: str, *, thread: str = "thread", turn: str = "turn", **params: object
) -> dict:
    return {"method": method, "params": {"threadId": thread, "turnId": turn, **params}}


def item(kind: str, item_id: str, **fields: object) -> dict:
    return {"type": kind, "id": item_id, **fields}


def entry(snapshot: dict, item_id: str) -> dict:
    return next(row for row in snapshot["entries"] if row["id"] == "item:" + item_id)


def recorder(
    directory: Path,
    cwd: Path,
    redactor: Redactor | None = None,
    attempt: int | None = None,
) -> ActivityRecorder:
    directory.mkdir(parents=True, exist_ok=True)
    record = ActivityRecorder(
        directory, cwd, redactor or Redactor(), lambda: None, attempt
    )
    record.bind("thread", "turn")
    return record


def test_streamed_items_plan_and_redaction(tmp_path: Path):
    directory = tmp_path / "14"
    redactor = Redactor("configured secret", "machine-token")
    record = recorder(directory, tmp_path, redactor)
    log = CodexEventLog(directory / "codex.log", redactor, event_recorded=record.event)
    log.event(
        event(
            "item/started",
            item=item("agentMessage", "message", text="", phase="commentary"),
        )
    )
    log.event(
        event(
            "item/agentMessage/delta", itemId="message", delta="Checking configured se"
        )
    )
    record.flush(force=True)
    initial = read_activity(directory, running=True)
    message = entry(initial, "message")
    assert message["details"]["preview"] == "Checking "
    assert (
        message["job_id"] == 14
        and message["thread_id"] == "thread"
        and message["turn_id"] == "turn"
    )
    assert initial["current"]["summary"] == "Receiving agent message"
    log.event(
        event("item/agentMessage/delta", itemId="message", delta="cret\nnext line ")
    )
    log.event(
        event(
            "item/completed",
            item=item(
                "agentMessage",
                "message",
                text="Checking configured secret\nnext line done",
            ),
        )
    )
    # The completed item is authoritative, and retransmission must not reopen it.
    log.event(event("item/started", item=item("agentMessage", "message", text="")))
    log.event(
        event("item/completed", item=item("agentMessage", "message", text="duplicate"))
    )
    log.event(
        event(
            "item/started",
            item=item("commandExecution", "cmd", command="pytest", cwd=str(tmp_path)),
            startedAtMs=1800000000000,
        )
    )
    log.event(
        event("item/commandExecution/outputDelta", itemId="cmd", delta="first machine-")
    )
    log.event(
        event(
            "item/commandExecution/outputDelta", itemId="cmd", delta="token\nsecond\n"
        )
    )
    record.flush(force=True)
    update = read_activity(directory, running=True, cursor=initial["cursor"])
    assert not update["reset"] and not update["more"]
    assert entry(update, "message")["sequence"] == message["sequence"]
    assert (
        entry(update, "message")["details"]["text"]
        == "Checking [redacted]\nnext line done"
    )
    assert entry(update, "cmd")["details"]["output"] == "first [redacted]\nsecond\n"
    assert update["current"]["summary"] == "Running pytest"
    log.event(
        event(
            "item/completed",
            item=item(
                "commandExecution",
                "cmd",
                command="pytest",
                durationMs=2400,
                exitCode=1,
                status="failed",
                aggregatedOutput="first machine-token\nsecond\n",
            ),
            completedAtMs=1800000002400,
        )
    )
    log.event(
        event(
            "turn/plan/updated",
            plan=[
                {"step": "Inspect", "status": "completed"},
                {"step": "Test", "status": "inProgress"},
            ],
        )
    )
    log.event(
        event(
            "turn/plan/updated",
            plan=[
                {"step": "Inspect", "status": "completed"},
                {"step": "Document", "status": "pending"},
                {"step": "Test", "status": "completed"},
            ],
        )
    )
    log.event(
        event(
            "item/started",
            item=item(
                "mcpToolCall",
                "tool",
                server="example",
                tool="lookup",
                arguments={"api_key": "unknown-value", "query": "machine-token"},
            ),
        )
    )
    log.event(
        event(
            "item/completed",
            item=item(
                "mcpToolCall",
                "tool",
                server="example",
                tool="lookup",
                status="completed",
                result={
                    "content": [
                        {"type": "text", "text": "result"},
                        {"type": "image", "data": "private-image"},
                    ]
                },
            ),
        )
    )
    log.event(
        event(
            "item/completed",
            item=item(
                "fileChange",
                "file",
                status="completed",
                changes=[
                    {
                        "path": str(tmp_path / "a.py"),
                        "kind": {"type": "update", "move_path": str(tmp_path / "b.py")},
                        "diff": "@@ -1 +1 @@\n-old\n+new",
                    },
                    {
                        "path": "/outside/ignored",
                        "kind": {"type": "add"},
                        "diff": "outside-data",
                    },
                ],
            ),
        )
    )
    log.event(
        event(
            "item/completed",
            item=item(
                "reasoning",
                "private",
                summary=["private reasoning"],
                content=["private reasoning"],
            ),
        )
    )
    log.event(
        event("item/reasoning/textDelta", itemId="private", delta="private reasoning")
    )
    log.event(event("unknown/notification", arbitrary="ignored"))
    record.finish("completed")
    snapshot = read_activity(directory, running=False)
    assert snapshot["attempt"]["status"] == "completed"
    assert snapshot["attempt"]["plan"] == [
        {"step": "Inspect", "status": "completed"},
        {"step": "Document", "status": "pending"},
        {"step": "Test", "status": "completed"},
    ]
    command = entry(snapshot, "cmd")
    assert command["status"] == "failed" and command["details"]["exit_code"] == 1
    assert (
        command["started_at"] == 1800000000 and command["completed_at"] == 1800000002.4
    )
    assert command["details"]["duration_seconds"] == 2.4
    file = entry(snapshot, "file")["details"]["files"][0]
    assert (
        file["kind"] == "renamed"
        and file["path"] == "b.py"
        and file["old_path"] == "a.py"
    )
    assert file["additions"] == file["deletions"] == 1
    assert entry(snapshot, "tool")["details"]["output"] == "result"
    fallback = read_job_changes(directory)
    assert (
        fallback["recorded"]
        and fallback["source"] == "codex"
        and fallback["count"] is None
    )
    assert fallback["files"] == [file]
    serialized = json.dumps(snapshot)
    for private in (
        "configured secret",
        "machine-token",
        "configured se",
        "unknown-value",
        "private-image",
        "private reasoning",
        "outside-data",
        "duplicate",
    ):
        assert private not in serialized
    assert "private reasoning" not in (directory / "codex.log").read_text()
    assert snapshot["current"]["summary"] == "Execution completed"


def test_interleaving_and_interrupted_attempt_recovery(tmp_path: Path):
    one = recorder(tmp_path / "1", tmp_path, attempt=3)
    two = recorder(tmp_path / "2", tmp_path)
    two.bind("other-thread", "other-turn")
    wrong = event(
        "item/started",
        thread="other-thread",
        turn="other-turn",
        item=item("commandExecution", "same-id", command="other"),
    )
    one.event(wrong)
    two.event(wrong)
    own = event("item/started", item=item("commandExecution", "same-id", command="own"))
    one.event(own)
    two.event(own)
    one.event(
        event(
            "item/started",
            turn="old-turn",
            item=item("commandExecution", "wrong", command="wrong"),
        )
    )
    one.event(
        event("item/commandExecution/outputDelta", itemId="same-id", delta="partial\n")
    )
    one.flush(force=True)
    two.finish("completed")
    one.close()  # Simulate the absence of a terminal notification on a service crash.
    crashed = read_activity(tmp_path / "1", running=False)
    assert crashed["attempt"]["number"] == 3
    assert crashed["attempt"]["status"] == "interrupted"
    assert crashed["attempt"]["recording_incomplete"]
    recovered_outcome = read_activity(
        tmp_path / "1", running=False, attempt_states={3: "completed"}
    )
    assert recovered_outcome["attempt"]["status"] == "completed"
    assert recovered_outcome["attempt"]["recording_incomplete"]
    assert entry(crashed, "same-id")["status"] == "interrupted"
    assert entry(crashed, "same-id")["details"]["output"] == "partial\n"
    assert (
        entry(read_activity(tmp_path / "2", running=False), "same-id")["summary"]
        == "other"
    )
    retry = recorder(tmp_path / "1", tmp_path, attempt=4)
    retry.bind("new-thread", "new-turn")
    retry.finish("failed", "connection lost")
    latest = read_activity(tmp_path / "1", running=False, cursor=crashed["cursor"])
    assert latest["reset"] and latest["attempt"]["number"] == 4
    assert [attempt["number"] for attempt in latest["attempts"]] == [4, 3]
    assert latest["current"]["summary"] == "Execution failed"
    assert (
        entry(
            read_activity(tmp_path / "1", running=False, attempt_number=3), "same-id"
        )["summary"]
        == "own"
    )
    assert read_activity(tmp_path / "historical", running=False)["recorded"] is False
    assert read_job_changes(tmp_path / "historical")["recorded"] is False


def test_bounded_cursor_pages_and_terminal_item_revisions(tmp_path: Path):
    record = recorder(tmp_path / "3", tmp_path)
    for index in range(73):
        record.event(
            event(
                "item/started",
                item=item("commandExecution", str(index), command=f"command {index}"),
            )
        )
    record.event(
        event(
            "item/commandExecution/outputDelta", itemId="72", delta="x" * (MAX_TEXT * 2)
        )
    )
    record.flush(force=True)
    initial = read_activity(tmp_path / "3", running=True, limit=10)
    assert initial["has_earlier"] and len(initial["entries"]) == 10
    assert entry(initial, "72")["details"]["output"].endswith("[Output truncated]")
    sequences = [row["sequence"] for row in initial["entries"]]
    page = initial
    while page["has_earlier"]:
        page = read_activity(
            tmp_path / "3",
            running=True,
            before=page["entries"][0]["sequence"],
            limit=10,
        )
        sequences = [row["sequence"] for row in page["entries"]] + sequences
    assert sequences == list(range(1, 75))
    record.finish("interrupted")
    cursor = initial["cursor"]
    updates = []
    while True:
        changed = read_activity(tmp_path / "3", running=False, cursor=cursor, limit=7)
        updates.extend(changed["entries"])
        cursor = changed["cursor"]
        if not changed["more"]:
            break
    assert len(updates) == 74 and len({row["sequence"] for row in updates}) == 74
    assert all(row["status"] == "interrupted" for row in updates)
    assert read_activity(tmp_path / "3", running=False, cursor=cursor)["entries"] == []


def test_changes_capture_frozen_for_attempt_with_renames_and_untracked_files(
    tmp_path: Path,
):
    cwd = repository(tmp_path / "repo")
    (cwd / "original.txt").write_text("old\n")
    (cwd / "delete.txt").write_text("removed\n")
    (cwd / "rename.txt").write_text("unique rename content\n")
    git("add", ".", cwd=cwd)
    git("commit", "-m", "files", cwd=cwd)
    directory = tmp_path / "9"
    directory.mkdir()
    capture = ChangeCapture(cwd, directory, 1, Redactor("machine-token"), lambda: None)
    capture.start()
    (cwd / "original.txt").write_text("new machine-token\n")
    (cwd / "delete.txt").unlink()
    git("mv", "rename.txt", "renamed file.txt", cwd=cwd)
    (cwd / "added.txt").write_text("added\n")
    (cwd / "large.txt").write_text("many chars\n" * 10000)
    # A symlink pointing outside the checkout is presented without reading its target.
    outside = tmp_path / "outside"
    outside.write_text("outside-secret")
    (cwd / "symlink").symlink_to(outside)
    capture.finish()
    from agent_worker_service.activity_changes import read_changes

    snapshot = read_changes(directory, 1)
    assert snapshot and snapshot["final"] and snapshot["count"] == 6
    files = {file["path"]: file for file in snapshot["files"]}
    assert files["renamed file.txt"]["kind"] == "renamed"
    assert files["renamed file.txt"]["old_path"] == "rename.txt"
    assert files["original.txt"]["additions"] == files["original.txt"]["deletions"] == 1
    assert "new [redacted]" in files["original.txt"]["diff"]
    assert files["delete.txt"]["kind"] == "deleted"
    assert (
        files["added.txt"]["kind"] == "created"
        and "+added" in files["added.txt"]["diff"]
    )
    assert (
        files["large.txt"]["truncated"] and len(files["large.txt"]["diff"]) <= MAX_DIFF
    )
    assert "outside-secret" not in json.dumps(snapshot)
    assert all("fingerprint" not in file for file in files.values())
    capture2 = ChangeCapture(cwd, directory, 2, Redactor("machine-token"), lambda: None)
    capture2.start()
    (cwd / "original.txt").write_text("later change\n")
    capture2.finish()
    later = read_changes(directory, 2)
    assert later and any(file["preexisting"] for file in later["files"])
    assert read_changes(directory, 1) == snapshot
    assert "later change" not in json.dumps(snapshot)
    # Snapshot operations never stage new files or change the real index.
    assert (
        git("diff", "--cached", "--name-status", cwd=cwd)
        == "R100\trename.txt\trenamed file.txt"
    )
    assert (
        checkout_changes(cwd, git("rev-parse", "HEAD", cwd=cwd), Redactor())["count"]
        == 6
    )

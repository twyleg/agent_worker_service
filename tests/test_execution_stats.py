from pathlib import Path

from agent_worker_service.execution_stats import (
    TurnUsage,
    account_changes,
    account_snapshot,
)


def tokens(input_tokens, output_tokens):
    return {"inputTokens": input_tokens, "outputTokens": output_tokens,
            "cachedInputTokens": 0, "reasoningOutputTokens": 0,
            "totalTokens": input_tokens + output_tokens}


def test_usage_is_per_turn_and_does_not_double_count_updates():
    first = TurnUsage({}, True)
    first.update({"total": tokens(10, 5), "last": tokens(10, 5)})
    first.update({"total": tokens(20, 7), "last": tokens(10, 2)})
    first.update({"total": tokens(20, 7), "last": tokens(10, 2)})
    assert first.usage["total_tokens"] == 27
    next_turn = TurnUsage(first.total, False)
    next_turn.update({"total": tokens(25, 10), "last": tokens(5, 3)})
    next_turn.update({"total": tokens(30, 12), "last": tokens(5, 2)})
    assert next_turn.usage["total_tokens"] == 15
    assert next_turn.complete


def test_usage_after_reconnect_can_reset_and_unknown_baseline_is_partial():
    previous = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    reset = TurnUsage(previous, False)
    reset.update({"total": tokens(30, 10), "last": tokens(30, 10)})
    assert reset.usage["total_tokens"] == 40
    assert reset.complete
    unknown = TurnUsage(previous, False)
    unknown.update({"total": tokens(40, 20), "last": tokens(5, 2)})
    assert unknown.usage["total_tokens"] == 7
    assert not unknown.complete


def test_account_changes_require_same_quota_window():
    before = {"codex": {"primary": {"windowDurationMins": 300, "resetsAt": 1000, "usedPercent": 10},
                        "secondary": {"windowDurationMins": 10080, "resetsAt": 2000, "usedPercent": 20}}}
    after = {"codex": {"primary": {"windowDurationMins": 300, "resetsAt": 1000, "usedPercent": 13},
                       "secondary": {"windowDurationMins": 10080, "resetsAt": 3000, "usedPercent": 2}}}
    assert account_changes(before, after) == {"codex": {"300": 3, "10080": None}}
    assert account_changes(before, None) == {"codex": {"300": None, "10080": None}}


def test_failed_account_snapshot_is_unknown(monkeypatch):
    def fail(timeout):
        raise RuntimeError("unavailable")
    monkeypatch.setattr("agent_worker_service.execution_stats.read_usage", fail)
    assert account_snapshot() is None


def test_aggregate_distinguishes_partial_and_unknown_measurements():
    from agent_worker_service.execution_stats import aggregate
    totals = aggregate([
        {"duration_seconds": 4, "usage": {"input_tokens": 10, "total_tokens": 12}, "usage_state": "complete"},
        {"state": "interrupted"},
    ])
    assert totals["duration_seconds"] == 4
    assert totals["duration_state"] == "partial"
    assert totals["tokens"]["input_tokens"] == {"value": 10, "state": "partial"}
    assert totals["tokens"]["cached_input_tokens"] == {"value": None, "state": "unknown"}


def test_historical_schema_upgrade_and_interrupted_recovery(tmp_path: Path):
    import json
    import sqlite3

    from agent_worker_service.git_operations import atomic_json
    from agent_worker_service.queue import Queue

    path = tmp_path / "queue.sqlite3"
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, fingerprint TEXT, "
                    "context TEXT, state TEXT, error TEXT DEFAULT '', UNIQUE(repo, issue, fingerprint))")
        old.execute("INSERT INTO jobs(id, repo, issue, fingerprint, context, state) "
                    "VALUES(1, 'owner/project', 1, 'digest', '{}', 'running')")
    queue = Queue(path)
    try:
        assert queue.execution(1) == {}
        queue.save_execution(1, {"marker": "marker", "comment_id": 88, "attempts": [
            {"state": "running", "model": "model", "reasoning_effort": "medium"}
        ]})
        atomic_json(tmp_path / "runs/1/telemetry.json", {
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            "usage_state": "partial",
        })
        assert queue.recover_running() == 1
        data = queue.execution(1)
        assert data["comment_id"] == 88
        assert data["attempts"][0]["state"] == "interrupted"
        assert data["attempts"][0]["usage"]["total_tokens"] == 12
        assert "duration_seconds" not in data["attempts"][0]
        assert queue.next()["id"] == 1
    finally:
        queue.db.close()

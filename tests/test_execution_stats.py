import sys
from pathlib import Path

from agent_worker_service.execution_stats import TokenUsage, account_changes, account_snapshot
from agent_worker_service.codex_process import run_process


def test_usage_is_cumulative_and_subsets_are_not_added():
    usage = TokenUsage()
    usage.event('{"type":"item.completed","item":{"text":"turn.completed"}}')
    usage.event('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5,"cached_input_tokens":9,"reasoning_output_tokens":2}}')
    usage.event('{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":5,"cached_input_tokens":9,"reasoning_output_tokens":2}}')
    usage.event('{"type":"turn.completed","usage":{"input_tokens":true,"output_tokens":5}}')
    assert usage.usage == {"input_tokens": 10, "output_tokens": 5, "cached_input_tokens": 9,
                           "reasoning_output_tokens": 2, "total_tokens": 15}
    usage.event('{"type":"turn.completed","usage":{"input_tokens":20,"output_tokens":7}}')
    assert usage.usage == {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27}


def test_only_stdout_is_used_for_telemetry(tmp_path: Path):
    usage = TokenUsage()
    log = tmp_path / "log"
    script = """import sys
print('{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2}}')
print('{"type":"turn.completed","usage":{"input_tokens":500,"output_tokens":200}}', file=sys.stderr)
"""
    assert run_process([sys.executable, "-c", script], cwd=tmp_path, input="", log_path=log,
                       timeout=5, stdout_line=usage.event) == 0
    assert usage.usage["total_tokens"] == 7
    assert "500" in log.read_text()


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

    from agent_worker_service.queue import Queue
    from agent_worker_service.git_operations import atomic_json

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

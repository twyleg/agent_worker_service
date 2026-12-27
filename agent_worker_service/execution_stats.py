"""Structured execution measurements and issue lifecycle formatting."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_worker_service.codex_app_server import CodexAppServerClient
from agent_worker_service.codex_usage import read_usage, usage_buckets


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def account_snapshot(client: CodexAppServerClient | None = None) -> dict[str, Any] | None:
    try:
        buckets = usage_buckets(read_usage(timeout=5, **({"client": client} if client else {})))
        result = {}
        for identifier, bucket in buckets.items():
            windows = {}
            for name in ("primary", "secondary"):
                window = bucket.get(name)
                if isinstance(window, dict):
                    fields = {}
                    for key in ("windowDurationMins", "resetsAt", "usedPercent"):
                        value = window.get(key)
                        fields[key] = value if type(value) in (int, float) and math.isfinite(value) else None
                    windows[name] = fields
            result[identifier] = windows
        return result
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


def account_changes(before: dict | None, after: dict | None) -> dict[str, dict[str, float | None]]:
    changes = {}
    for bucket, windows in (before or {}).items():
        result = {}
        for name, old in windows.items():
            new = (after or {}).get(bucket, {}).get(name, {})
            duration = old.get("windowDurationMins")
            reset = old.get("resetsAt")
            previous = old.get("usedPercent")
            current = new.get("usedPercent")
            if duration not in (300, 10080):
                continue
            delta = None
            if (reset is not None and reset == new.get("resetsAt")
                    and duration == new.get("windowDurationMins")
                    and type(previous) in (int, float) and type(current) in (int, float)
                    and 0 <= previous <= current <= 100):
                delta = current - previous
            result[str(duration)] = delta
        changes[bucket] = result
    return changes


def merge_measurement(attempt: dict[str, Any], telemetry: Path) -> None:
    try:
        measurement = json.loads(telemetry.read_text())
        if isinstance(measurement, dict):
            for key in ("started_at", "finished_at", "duration_seconds", "usage", "usage_state",
                        "account_before", "account_after", "account_changes", "thread_id", "turn_id",
                        "requested_model", "requested_reasoning_effort", "effective_model",
                        "effective_reasoning_effort", "conversation_recovery"):
                if key in measurement:
                    attempt[key] = measurement[key]
    except (OSError, ValueError):
        # A missing capture must not invalidate an otherwise saved result.
        pass


USAGE_FIELDS = {
    "inputTokens": "input_tokens",
    "cachedInputTokens": "cached_input_tokens",
    "outputTokens": "output_tokens",
    "reasoningOutputTokens": "reasoning_output_tokens",
    "totalTokens": "total_tokens",
    "cacheWriteInputTokens": "cache_write_input_tokens",
}


def token_counts(raw: dict) -> dict[str, int]:
    return {
        name: raw[key]
        for key, name in USAGE_FIELDS.items()
        if type(raw.get(key)) is int and raw[key] >= 0
    }


class TurnUsage:
    """Track a turn's delta from cumulative thread counts, including resumed threads."""

    def __init__(self, previous: dict, fresh: bool) -> None:
        self.previous = previous
        self.fresh = fresh
        self.baseline: dict | None = None
        self.total: dict = {}
        self.usage: dict | None = None
        self.complete = False

    def update(self, payload: dict) -> None:
        total = token_counts(payload.get("total") or {})
        last = token_counts(payload.get("last") or {})
        required = {"input_tokens", "output_tokens", "total_tokens"}
        if not required <= total.keys() or not required <= last.keys():
            self.complete = False
            return
        for counts in (total, last):
            if (
                counts.get("cached_input_tokens", 0) > counts["input_tokens"]
                or counts.get("reasoning_output_tokens", 0) > counts["output_tokens"]
            ):
                self.complete = False
                return
        if any(total.get(key, -1) < value for key, value in self.total.items()):
            self.complete = False
            return
        if self.baseline is None:
            candidate = {
                key: value - last[key] for key, value in total.items() if key in last
            }
            if any(value < 0 for value in candidate.values()):
                return
            self.complete = (
                self.fresh
                or all(candidate[key] == 0 for key in required)
                or all(candidate[key] == self.previous.get(key) for key in required)
            )
            self.baseline = {key: 0 for key in total} if self.fresh else candidate
        if any(total.get(key, -1) < value for key, value in self.baseline.items()):
            self.complete = False
            return
        self.total = total
        self.usage = {
            key: total[key] - value
            for key, value in self.baseline.items()
            if key in total
        }


TOKEN_FIELDS = (
    ("input_tokens", "Input tokens"),
    ("cached_input_tokens", "Cached input tokens"),
    ("cache_write_input_tokens", "Cache write input tokens"),
    ("output_tokens", "Output tokens"),
    ("reasoning_output_tokens", "Reasoning output tokens"),
    ("total_tokens", "Total tokens"),
)


def aggregate(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    durations = [a["duration_seconds"] for a in attempts if a.get("duration_seconds") is not None]
    totals = {}
    for key, _ in TOKEN_FIELDS:
        measured = [a["usage"][key] for a in attempts if key in (a.get("usage") or {})]
        state = "unknown"
        if measured:
            state = "partial" if len(measured) != len(attempts) or any(
                a.get("usage_state") != "complete" for a in attempts
            ) else "complete"
        totals[key] = {"value": sum(measured) if measured else None, "state": state}
    return {
        "duration_seconds": sum(durations) if durations else None,
        "duration_state": "unknown" if not durations else "complete" if len(durations) == len(attempts) else "partial",
        "tokens": totals,
    }


def statistics(data: dict[str, Any]) -> str:
    attempts = data.get("attempts", [])
    rows = ["| Execution statistics | Value |", "| --- | ---: |"]
    for field, label in (("model", "Model"), ("reasoning_effort", "Reasoning effort")):
        values = list(dict.fromkeys(attempt[field] for attempt in attempts))
        rows.append(f"| {label} | {', '.join(values) or 'Unknown'} |")
    for field, label in (("effective_model", "Effective model"), ("effective_reasoning_effort", "Effective reasoning effort")):
        values = list(dict.fromkeys(attempt[field] for attempt in attempts if attempt.get(field)))
        if values:
            rows.append(f"| {label} | {', '.join(values)} |")
    totals = aggregate(attempts)
    duration = f"{totals['duration_seconds']:.1f}s" if totals["duration_seconds"] is not None else "Unknown"
    if totals["duration_state"] == "partial":
        duration += " (partial)"
    rows.append(f"| Execution duration | {duration} |")
    for key, label in TOKEN_FIELDS:
        measurement = totals["tokens"][key]
        value = f"{measurement['value']:,}" if measurement["value"] is not None else "Unknown"
        if measurement["state"] == "partial":
            value += " (partial)"
        rows.append(f"| {label} | {value} |")
    buckets = {bucket for attempt in attempts for bucket in attempt.get("account_changes", {})}
    for duration, label in (("300", "5-hour"), ("10080", "Weekly")):
        for bucket in sorted(buckets) or [""]:
            values = [a.get("account_changes", {}).get(bucket, {}).get(duration) for a in attempts]
            resets = {
                window.get("resetsAt")
                for attempt in attempts
                for window in (attempt.get("account_before") or {}).get(bucket, {}).values()
                if window.get("windowDurationMins") == int(duration)
            }
            comparable = values and all(v is not None for v in values) and len(resets) == 1
            value = f"+{sum(values):g} percentage points" if comparable else "Unavailable"
            rows.append(f"| {label} observed account usage change {bucket} | {value} |")
    return "\n".join(rows)

"""Read account information from the Codex app-server without inference."""

from __future__ import annotations

import datetime
import json
import os
import selectors
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def app_server(timeout: float, purpose: str, *, cwd: Path | None = None) -> Iterator[Callable[..., dict[str, Any]]]:
    if not shutil.which("codex"):
        raise RuntimeError("Codex is not installed on the service machine.")
    process = subprocess.Popen(
        ["codex", "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=cwd,
    )
    assert process.stdin is not None and process.stdout is not None
    stdin = process.stdin
    stdout = process.stdout
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout
    pending = b""

    def send(message: dict[str, Any]) -> None:
        stdin.write((json.dumps(message) + "\n").encode())
        stdin.flush()

    def response(request_id: int) -> dict[str, Any]:
        nonlocal pending
        while True:
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if not line.strip():
                    continue
                message = json.loads(line)
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    error = message["error"]
                    detail = error.get("message", "request failed") if isinstance(error, dict) else str(error)
                    raise RuntimeError(f"Codex rejected the {purpose} query: {detail}. " "Check the service machine login (codex login).")
                return message["result"]
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise RuntimeError(f"Timed out after {timeout:g} seconds querying Codex {purpose}.")
            chunk = os.read(stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError(f"Codex app-server exited before returning {purpose}.")
            pending += chunk

    try:
        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "agent-worker-service",
                        "title": "Agent Worker Service",
                        "version": "1.0.0",
                    }
                },
            }
        )
        response(1)
        send({"method": "initialized", "params": {}})
        request_id = 1

        def query(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal request_id
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out after {timeout:g} seconds querying Codex {purpose}.")
            request_id += 1
            message: dict[str, Any] = {"id": request_id, "method": method}
            if params is not None:
                message["params"] = params
            send(message)
            return response(request_id)

        yield query
    finally:
        selector.close()
        process.stdin.close()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


def read_usage(timeout: float = 30) -> dict[str, Any]:
    with app_server(timeout, "usage") as query:
        return query("account/rateLimits/read")


def read_model_catalog(timeout: float = 10, *, include_hidden: bool = False, cwd: Path | None = None) -> list[dict[str, Any]]:
    """Return model capabilities from every requested catalog page."""
    models: dict[str, dict[str, Any]] = {}
    cursors: set[str] = set()
    params: dict[str, Any] = {"includeHidden": include_hidden}
    with app_server(timeout, "models", cwd=cwd) as query:
        while True:
            result = query("model/list", params)
            for item in result["data"]:
                name = item["model"]
                if (item.get("hidden") and not include_hidden) or not isinstance(name, str) or name in models:
                    continue
                if name.strip() and name.isprintable() and not name.startswith("-") and len(name) <= 200:
                    models[name] = item
            cursor = result.get("nextCursor")
            if cursor is None:
                return list(models.values())
            if not isinstance(cursor, str) or cursor in cursors:
                raise RuntimeError("Codex returned an invalid model catalog cursor.")
            cursors.add(cursor)
            params["cursor"] = cursor


def read_model_defaults(cwd: Path, timeout: float = 10) -> dict[str, Any]:
    with app_server(timeout, "configuration", cwd=cwd) as query:
        config = query("config/read", {"cwd": str(cwd), "includeLayers": False})["config"]
        return {key: config.get(key) for key in ("model", "model_reasoning_effort")}


def read_models(timeout: float = 10) -> list[str]:
    return [item["model"] for item in read_model_catalog(timeout)]


def usage_buckets(result: dict[str, Any]) -> dict[str, Any]:
    buckets = result.get("rateLimitsByLimitId") or {}
    if not buckets and result.get("rateLimits"):
        snapshot = result["rateLimits"]
        buckets = {snapshot.get("limitId") or "codex": snapshot}
    return buckets


def print_usage(result: dict[str, Any]) -> None:
    buckets = usage_buckets(result)
    if not buckets:
        raise RuntimeError("The account did not report rate limits; no usage percentages are available.")
    for bucket_id, snapshot in buckets.items():
        if not snapshot:
            continue
        print(f"{snapshot.get('limitName') or bucket_id} usage (service account)")
        if snapshot.get("planType"):
            print(f"Plan: {snapshot['planType']}")
        reported = set()
        for field in ("primary", "secondary"):
            window = snapshot.get(field)
            if not window:
                continue
            duration = window.get("windowDurationMins")
            label = {300: "5-hour", 10080: "Weekly"}.get(duration)
            if label is None:
                label = f"{duration}-minute" if duration is not None else field.capitalize()
            reported.add(label)
            percent = window.get("usedPercent")
            if percent is None:
                usage = "usage not reported"
            else:
                usage = f"{percent:g}% used, {max(0, 100 - percent):g}% remaining"
            reset = window.get("resetsAt")
            reset_text = "reset time not reported"
            if reset is not None:
                reset_text = "resets " + datetime.datetime.fromtimestamp(reset, datetime.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            print(f"  {label}: {usage}; {reset_text}")
        for label in ("5-hour", "Weekly"):
            if label not in reported:
                print(f"  {label}: not reported for this account")


def main() -> int:
    try:
        result = read_usage()
        if "--json" in sys.argv[1:]:
            print(json.dumps(result, indent=2))
        else:
            print_usage(result)
        return 0
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

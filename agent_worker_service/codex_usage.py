"""Read account information from the Codex app-server without inference."""

from __future__ import annotations

import datetime
import json
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_worker_service.codex_app_server import CodexAppServerClient, ConnectionLost, RequestRejected


@contextmanager
def app_server(timeout: float, purpose: str, *, cwd: Path | None = None,
               client: CodexAppServerClient | None = None) -> Iterator[Callable[..., dict[str, Any]]]:
    """Standalone CLI queries own a connection; service callers share Runtime's."""
    deadline = time.monotonic() + timeout

    def query(connection: CodexAppServerClient, method: str, params: dict | None = None) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Timed out querying Codex {purpose}")
        return connection.request(method, params, timeout=remaining)

    try:
        if client is not None:
            yield lambda method, params=None: query(client, method, params)
        else:
            with CodexAppServerClient(cwd=cwd, timeout=timeout) as connection:
                yield lambda method, params=None: query(connection, method, params)
    except ConnectionLost as error:
        raise RuntimeError(f"Codex app-server exited before returning {purpose}: {error}") from error
    except RequestRejected as error:
        raise RuntimeError(f"{error}. Check the service machine login (codex login).") from error


def read_usage(timeout: float = 30, *, client: CodexAppServerClient | None = None) -> dict[str, Any]:
    with app_server(timeout, "usage", client=client) as query:
        return query("account/rateLimits/read")


def read_account(timeout: float = 5, *, client: CodexAppServerClient | None = None) -> dict[str, Any]:
    with app_server(timeout, "account", client=client) as query:
        response = query("account/read", {"refreshToken": False})
    account = response.get("account")
    summary = {key: account[key] for key in ("type", "planType") if key in account} if isinstance(account, dict) else None
    return {"account": summary, "requiresOpenaiAuth": response.get("requiresOpenaiAuth")}


def read_model_catalog(timeout: float = 10, *, include_hidden: bool = False, cwd: Path | None = None,
                       client: CodexAppServerClient | None = None) -> list[dict[str, Any]]:
    """Return model capabilities from every requested catalog page."""
    models: dict[str, dict[str, Any]] = {}
    cursors: set[str] = set()
    params: dict[str, Any] = {"includeHidden": include_hidden}
    deadline = time.monotonic() + timeout
    with app_server(timeout, "models", cwd=cwd, client=client) as query:
        while time.monotonic() < deadline:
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
    raise RuntimeError("Timed out reading Codex model catalog")


def read_model_defaults(cwd: Path, timeout: float = 10, *,
                        client: CodexAppServerClient | None = None) -> dict[str, Any]:
    with app_server(timeout, "configuration", cwd=cwd, client=client) as query:
        config = query("config/read", {"cwd": str(cwd), "includeLayers": False})["config"]
        return {key: config.get(key) for key in ("model", "model_reasoning_effort")}


def read_models(timeout: float = 10, *, client: CodexAppServerClient | None = None) -> list[str]:
    return [item["model"] for item in read_model_catalog(timeout, client=client)]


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

"""Retry policy for Git and GitHub operations after execution has completed."""

from __future__ import annotations

import errno
import random
import re
import socket
import subprocess
from dataclasses import dataclass
from typing import Any

from agent_worker_service.github_client import GitHubHTTPError, RateLimitError

TRANSIENT_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
NETWORK_ERRORS = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.ENETRESET,
    errno.ECONNABORTED,
    errno.ECONNREFUSED,
    errno.ECONNRESET,
    errno.ETIMEDOUT,
}
TRANSIENT_MESSAGES = (
    "could not resolve host",
    "could not resolve proxy",
    "could not resolve hostname",
    "temporary failure in name resolution",
    "network is unreachable",
    "network is down",
    "no route to host",
    "temporary network failure",
    "network unavailable",
    "failed to connect to",
    "couldn't connect to server",
    "connection refused",
    "connection reset",
    "connection lost",
    "connection timed out",
    "connection timeout",
    "operation timed out",
    "empty reply from server",
    "remote end hung up unexpectedly",
    "github api connection failed",
)


def transient_publication_error(error: Exception) -> bool:
    if isinstance(error, RateLimitError):
        return False  # The shared API cooldown has its own recovery path.
    if isinstance(error, GitHubHTTPError):
        return error.status in TRANSIENT_HTTP_STATUS
    if isinstance(error, subprocess.TimeoutExpired):
        return (
            isinstance(error.cmd, (list, tuple))
            and len(error.cmd) >= 2
            and error.cmd[0] == "git"
            and error.cmd[1] in ("push", "fetch", "ls-remote", "clone")
        )
    if isinstance(error, (socket.gaierror, TimeoutError, ConnectionError)):
        return True
    if isinstance(error, OSError):
        return error.errno in NETWORK_ERRORS
    if not isinstance(error, RuntimeError):
        return False

    # Git reports both transport and authorization failures on stderr. A
    # rejection can be followed by a generic disconnect in the same message.
    message = str(error).lower()
    if any(
        reason in message
        for reason in (
            "authentication failed",
            "permission denied",
            "access denied",
            "bad credentials",
            "certificate problem",
            "non-fast-forward",
            "[rejected]",
            "[remote rejected]",
        )
    ):
        return False
    status = re.search(r"\b(?:http|returned error:) (\d{3})\b", message)
    if status:
        return int(status[1]) in TRANSIENT_HTTP_STATUS
    return any(reason in message for reason in TRANSIENT_MESSAGES)


@dataclass(frozen=True)
class PublicationRetry:
    failed_attempts: int
    max_attempts: int
    initial_delay_seconds: int
    last_error: str
    next_retry_at: float | None

    @classmethod
    def after_failure(
        cls, previous: dict[str, Any], config: dict[str, Any], message: str, *, transient: bool, now: float
    ) -> PublicationRetry:
        # Keep the original policy for this result even if live settings change.
        attempts = previous.get("failed_attempts", 0) + 1
        limit = previous.get("max_attempts", config["publication_max_attempts"])
        initial = previous.get("initial_delay_seconds", config["publication_retry_delay_seconds"])
        deadline = None
        if transient and attempts < limit:
            ceiling = min(3600, initial * 2 ** (attempts - 1))
            deadline = now + random.uniform(ceiling / 2, ceiling)
        return cls(attempts, limit, initial, message, deadline)

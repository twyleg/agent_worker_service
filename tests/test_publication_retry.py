"""Transient error classification and bounded publication backoff."""

from __future__ import annotations

import errno
import socket
import subprocess
from unittest.mock import Mock

import pytest
from requests.exceptions import ConnectTimeout, InvalidURL, SSLError

from agent_worker_service.config import RuntimeSettings
from agent_worker_service.github_client import GitHub, GitHubHTTPError, RateLimitError
from agent_worker_service.publication_retry import (
    PublicationRetry,
    transient_publication_error,
)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError(
            "git failed: fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com"
        ),
        RuntimeError("git failed: RPC failed; HTTP 503 curl 22"),
        RuntimeError("git failed: The requested URL returned error: 502"),
        RuntimeError("git failed: Failed to connect to github.com port 443: Connection timed out"),
        RuntimeError("GitHub API connection failed; check connectivity and retry"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        socket.gaierror(socket.EAI_AGAIN, "DNS failed"),
        ConnectionResetError(),
        TimeoutError(),
        subprocess.TimeoutExpired(("git", "push", "origin"), 120),
        GitHubHTTPError(408, "timeout"),
        GitHubHTTPError(503, "service unavailable"),
    ],
)
def test_transient_publication_errors(error: Exception) -> None:
    assert transient_publication_error(error)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("git failed: Authentication failed"),
        RuntimeError("git failed: Permission denied; remote end hung up unexpectedly"),
        RuntimeError("git failed: The requested URL returned error: 403"),
        RuntimeError("git failed: [rejected] non-fast-forward"),
        RuntimeError("Unexpected branch"),
        PermissionError(),
        OSError(errno.ENOSPC, "disk full"),
        subprocess.TimeoutExpired(["git", "commit"], 120),
        GitHubHTTPError(401, "bad credentials"),
        GitHubHTTPError(403, "permission denied"),
        GitHubHTTPError(422, "validation error"),
        RateLimitError("separate cooldown"),
    ],
)
def test_errors_outside_the_retry_policy(error: Exception) -> None:
    assert not transient_publication_error(error)


@pytest.mark.parametrize(
    "error, retryable",
    [(ConnectTimeout("secret"), True), (SSLError("secret"), False), (InvalidURL("secret"), False)],
)
def test_github_adapter_sanitizes_transport_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception, retryable: bool
) -> None:
    github = GitHub("synthetic-token")
    monkeypatch.setattr(github, "_api", Mock(side_effect=error))
    try:
        with pytest.raises(RuntimeError) as failure:
            github.api("user")
        assert transient_publication_error(failure.value) is retryable
        assert "secret" not in str(failure.value)
    finally:
        github.client.close()


def test_backoff_doubles_with_jitter_and_stops_at_limit() -> None:
    config = RuntimeSettings().model_dump()
    previous = {}
    for attempt, ceiling in enumerate((5, 10, 20, 40), start=1):
        retry = PublicationRetry.after_failure(previous, config, "offline", transient=True, now=100)
        assert retry.failed_attempts == attempt
        assert retry.next_retry_at is not None
        assert 100 + ceiling / 2 <= retry.next_retry_at <= 100 + ceiling
        previous = vars(retry)
    exhausted = PublicationRetry.after_failure(previous, config, "offline", transient=True, now=100)
    assert exhausted.failed_attempts == exhausted.max_attempts == 5
    assert exhausted.next_retry_at is None

"""Run a bounded Codex process while streaming redacted logs."""
from __future__ import annotations

import os
import selectors
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from agent_worker_service.log_stream import LOG_WRITE_LOCK, MAX_LINE
from agent_worker_service.redaction import Redactor


def run_process(args: list[str], *, cwd: Path, input: str, log_path: Path,
                timeout: int, redactor: Redactor | None = None,
                log_changed: Callable[[], None] | None = None) -> int:
    redactor = redactor or Redactor()
    environment = os.environ.copy()
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "AGENT_WORKER_GITHUB_TOKEN",
                 "AGENT_WORKER_SERVICE_GITHUB_TOKEN", "AGENT_WORKER_SERVICE_TOKEN_FILE"):
        environment.pop(name, None)
    # File-backed stdin avoids a pipe deadlock when a large task prompt is sent
    # while Codex is already emitting output.
    with tempfile.TemporaryFile() as prompt, log_path.open("a", encoding="utf-8") as log:
        log_path.chmod(0o600)
        prompt.write(input.encode("utf-8"))
        prompt.seek(0)
        process = subprocess.Popen(
            args, cwd=cwd, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=environment, start_new_session=True,
        )
        assert process.stdout is not None
        deadline = time.monotonic() + timeout
        pending = b""
        dropping = False
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(args, timeout)
                    data = os.read(process.stdout.fileno(), 65536)
                    if not data:
                        break
                    if dropping:
                        _, separator, data = data.partition(b"\n")
                        if not separator:
                            continue
                        dropping = False
                    pending += data
                    with LOG_WRITE_LOCK:
                        changed = False
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            changed = True
                            if len(line) > MAX_LINE:
                                log.write("[Oversized log line omitted]\n")
                            else:
                                log.write(redactor.text(line.decode("utf-8", errors="replace")) + "\n")
                        if len(pending) > MAX_LINE:
                            log.write("[Oversized log line omitted]\n")
                            pending = b""
                            dropping = True
                            changed = True
                        if changed:
                            log.flush()
                    if changed and log_changed:
                        log_changed()
                return process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            finally:
                # The process group includes any inherited stdout holders.
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                process.stdout.close()
                if pending:
                    with LOG_WRITE_LOCK:
                        log.write(redactor.text(pending.decode("utf-8", errors="replace")))
                        log.flush()
                    if log_changed:
                        log_changed()

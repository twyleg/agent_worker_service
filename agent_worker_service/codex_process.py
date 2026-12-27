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
                log_changed: Callable[[], None] | None = None,
                stdout_line: Callable[[str], None] | None = None,
                stderr_line: Callable[[str], None] | None = None) -> int:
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
            args, cwd=cwd, stdin=prompt, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=environment, start_new_session=True,
        )
        assert process.stdout is not None and process.stderr is not None
        deadline = time.monotonic() + timeout
        pending = {process.stdout: b"", process.stderr: b""}
        dropping = set()

        def emit(stream, line: bytes, newline: bool = True) -> None:
            text = line.decode("utf-8", errors="replace")
            if stream == process.stdout and stdout_line:
                stdout_line(text)
            if stream == process.stderr and stderr_line:
                stderr_line(text)
            with LOG_WRITE_LOCK:
                log.write(redactor.text(text) + ("\n" if newline else ""))
                log.flush()
            if log_changed:
                log_changed()

        with selectors.DefaultSelector() as selector:
            for stream in pending:
                selector.register(stream, selectors.EVENT_READ)
            try:
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    ready = selector.select(max(0, remaining))
                    if remaining <= 0 or not ready:
                        raise subprocess.TimeoutExpired(args, timeout)
                    for key, _ in ready:
                        stream = key.fileobj
                        data = os.read(stream.fileno(), 65536)
                        if not data:
                            selector.unregister(stream)
                            if pending[stream]:
                                emit(stream, pending[stream], newline=False)
                                pending[stream] = b""
                            continue
                        if stream in dropping:
                            _, separator, data = data.partition(b"\n")
                            if not separator:
                                continue
                            dropping.remove(stream)
                        pending[stream] += data
                        while b"\n" in pending[stream]:
                            line, pending[stream] = pending[stream].split(b"\n", 1)
                            emit(stream, line if len(line) <= MAX_LINE else b"[Oversized log line omitted]")
                        if len(pending[stream]) > MAX_LINE:
                            emit(stream, b"[Oversized log line omitted]")
                            pending[stream] = b""
                            dropping.add(stream)
                return process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                # The child may have exited while descendants still hold its
                # output pipes. Kill the group even if the leader is gone.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            finally:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                for stream, line in pending.items():
                    if line:
                        emit(stream, line, newline=False)
                    stream.close()

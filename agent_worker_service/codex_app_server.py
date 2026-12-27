"""Persistent, multiplexed JSON-RPC transport for the local Codex App Server."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import re
import select
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Self

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.redaction import Redactor

LOGGER = logging.getLogger("agent_worker_service.workflow")
MINIMUM_VERSION = (0, 180, 0)
MAX_MESSAGE = 16 * 1024 * 1024
REQUIRED_METHODS = frozenset(
    {
        "thread/start",
        "thread/resume",
        "thread/read",
        "thread/turns/list",
        "turn/start",
        "turn/interrupt",
        "config/read",
        "model/list",
        "account/read",
        "account/rateLimits/read",
    }
)


class ConnectionLost(RuntimeError):
    """The outcome of a sent request may be unknown."""


class ConnectionUnavailable(ConnectionLost):
    """The request could not be sent on the expected connection."""


class ExecutionLimitActive(RuntimeError):
    """Codex work has yet to start and the account is in cooldown."""


class ProtocolError(RuntimeError):
    pass


class RequestRejected(RuntimeError):
    def __init__(self, method: str, error: dict) -> None:
        self.code = error.get("code")
        self.data = error.get("data")
        super().__init__(
            f"Codex rejected {method}: {error.get('message', 'request failed')}"
        )


class Incompatible(ProtocolError):
    pass


def unsupported_method(method: str, error: dict) -> bool:
    if method not in REQUIRED_METHODS:
        return False
    if error.get("code") == -32601:
        return True
    if error.get("code") != -32600:
        return False
    detail = str(error.get("message", "")).lower()
    return (
        "method not found" in detail
        or "unknown method" in detail
        or "unsupported method" in detail
        or ("unknown variant" in detail and method.lower() in detail)
    )


class TurnEvents:
    """Bound a turn's pending notifications by both bytes and message count."""

    def __init__(self, process: subprocess.Popen) -> None:
        self.process = process
        self.queue: queue.Queue = queue.Queue(maxsize=256)
        self.lock = threading.Lock()
        self.bytes = 0

    def put(self, event: dict | Exception, size: int = 0) -> None:
        with self.lock:
            if self.bytes + size > 32 * 1024 * 1024:
                raise queue.Full
            self.queue.put_nowait((event, size))
            self.bytes += size

    def get(self, timeout: float) -> dict | Exception:
        event, size = self.queue.get(timeout=timeout)
        with self.lock:
            self.bytes -= size
        return event

    def fail(self, error: ConnectionLost) -> None:
        with self.lock:
            if self.queue.full():
                try:
                    _, size = self.queue.get_nowait()
                    self.bytes -= size
                except queue.Empty:
                    pass
            self.queue.put_nowait((error, 0))


class CodexAppServerClient:
    def __init__(
        self,
        redactor: Redactor | None = None,
        notify: Notify = ignore_change,
        *,
        cwd: Path | None = None,
        timeout: float = 30,
    ) -> None:
        self.redactor = redactor or Redactor()
        self.notify = notify
        self.cwd = cwd
        self.timeout = timeout
        self.lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.cleanup_lock = threading.Lock()
        self.pending: dict[int, queue.Queue] = {}
        self.subscribers: dict[str, TurnEvents] = {}
        self.active: dict[str, dict] = {}
        self.next_id = 0
        self.process: subprocess.Popen | None = None
        self.supervisor: threading.Thread | None = None
        self.stopping = threading.Event()
        self.incompatible = threading.Event()
        self.ready = threading.Event()
        self.state = "starting"
        self.last_error = ""
        self.version: str | None = None
        self.version_checked = False
        self.started_at: float | None = None
        self.process_started_at: float | None = None
        self.execution_retry_at = 0.0
        self.usage_windows = 0
        self.usage_generation = 0

    def status(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "version": self.version,
                "last_error": self.last_error,
                "uptime_seconds": (
                    int(time.monotonic() - self.started_at)
                    if self.started_at is not None
                    else None
                ),
                "started_at": self.process_started_at,
                "execution_retry_at": self.execution_retry_at,
                "active_turns": [
                    {"thread_id": thread, **turn}
                    for thread, turn in self.active.items()
                ],
            }

    def check_execution_capacity(self) -> None:
        with self.lock:
            if self.execution_retry_at > time.time():
                raise ExecutionLimitActive("Codex usage or rate-limit cooldown is active")

    def note_execution_limit(self, error: Any) -> None:
        if not isinstance(error, dict):
            return
        info = error.get("codexErrorInfo")
        exhausted = info in (
            "usageLimitExceeded", "apiKeySpendLimitExceeded", "projectSpendLimitExceeded",
            "organizationSpendLimitExceeded", "gatewaySpendLimitExceeded", "rateLimitExceeded",
        )
        if isinstance(info, dict):
            exhausted = any(isinstance(detail, dict) and detail.get("httpStatusCode") == 429
                            for detail in info.values())
        if exhausted:
            with self.lock:
                self.execution_retry_at = max(self.execution_retry_at, time.time() + 60)
            self.notify("worker.changed")

    def observe_usage(self, windows: dict | None) -> None:
        # Use the account's default Codex bucket to avoid treating a
        # model-specific quota as exhaustion for the entire account.
        reset_times = [window.get("resetsAt") for window in (windows or {}).get("codex", {}).values()
                       if window.get("usedPercent") == 100]
        resets = max((value for value in reset_times if type(value) in (float, int)), default=0)
        if resets > time.time():
            with self.lock:
                self.execution_retry_at = max(self.execution_retry_at, resets + 1)
            self.notify("worker.changed")

    @contextlib.contextmanager
    def measure_account_usage(self) -> Iterator[Callable[[], bool]]:
        with self.lock:
            if self.usage_windows:
                self.usage_generation += 1
            exclusive = self.usage_windows == 0
            generation = self.usage_generation
            self.usage_windows += 1

        def had_exclusive_window() -> bool:
            with self.lock:
                return exclusive and generation == self.usage_generation

        try:
            yield had_exclusive_window
        finally:
            with self.lock:
                self.usage_windows -= 1

    def set_state(self, state: str, error: str = "") -> None:
        with self.lock:
            self.state = state
            if error:
                self.last_error = self.redactor.text(error)
        self.notify("worker.changed")

    def start(self) -> None:
        if self.supervisor is not None or self.process is not None:
            raise RuntimeError("Codex client is already started")
        self.supervisor = threading.Thread(
            target=self.supervise, name="codex-supervisor", daemon=True
        )
        self.supervisor.start()

    def supervise(self) -> None:
        delay = 1
        while not self.stopping.is_set() and not self.incompatible.is_set():
            try:
                process = self.connect()
                connected_at = time.monotonic()
                process.wait()
                if time.monotonic() - connected_at >= 30:
                    delay = 1
                if not self.stopping.is_set() and not self.incompatible.is_set():
                    detail = (
                        self.last_error
                        if self.state == "error"
                        else "Codex app-server exited"
                    )
                    raise ConnectionLost(detail)
            except Incompatible as error:
                self.incompatible.set()
                self.set_state("incompatible", str(error))
                self.disconnect()
                return
            except (RuntimeError, OSError, ValueError) as error:
                if not self.stopping.is_set() and not self.incompatible.is_set():
                    self.set_state("restarting", str(error))
                    LOGGER.warning(
                        "Codex app-server connection lost: %s",
                        self.redactor.text(str(error)),
                    )
            finally:
                self.disconnect()
            if self.stopping.wait(delay):
                break
            delay = min(delay * 2, 30)

    def check_cli_version(self, environment: dict[str, str]) -> None:
        if self.version_checked:
            return
        # Older installations may not implement initialize at all. Probe
        # the executable itself once so they are not restarted indefinitely.
        with subprocess.Popen(
            ["codex", "--version"],
            cwd=self.cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            try:
                output, _ = process.communicate(timeout=min(5, self.timeout))
            except subprocess.TimeoutExpired as error:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise ConnectionLost("Timed out checking Codex CLI version") from error
        match = re.search(rb"\b(\d+)\.(\d+)\.(\d+)\b", output)
        if process.returncode == 0 and match:
            numbers = tuple(map(int, match.groups()))
            self.version = ".".join(str(number) for number in numbers)
            if numbers < MINIMUM_VERSION:
                raise Incompatible("Codex CLI 0.180.0 or newer is required")
        self.version_checked = True

    def connect(self) -> subprocess.Popen:
        environment = os.environ.copy()
        for name in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "AGENT_WORKER_GITHUB_TOKEN",
            "AGENT_WORKER_SERVICE_GITHUB_TOKEN",
            "AGENT_WORKER_SERVICE_TOKEN_FILE",
        ):
            environment.pop(name, None)
        self.check_cli_version(environment)
        with self.lock:
            if self.stopping.is_set():
                raise ConnectionLost("Codex connection is closing")
            process = subprocess.Popen(
                ["codex", "app-server"],
                cwd=self.cwd,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            self.process = process
            self.started_at = time.monotonic()
            self.process_started_at = time.time()
            assert process.stdin and process.stdout and process.stderr
            os.set_blocking(process.stdin.fileno(), False)
        threading.Thread(target=self.read_stdout, args=(process,), daemon=True).start()
        threading.Thread(target=self.read_stderr, args=(process,), daemon=True).start()
        try:
            result = self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "agent-worker-service",
                        "title": "Agent Worker Service",
                        "version": "1.0.0",
                    }
                },
                initializing=True,
            )
            user_agent = result.get("userAgent")
            match = (
                re.search(r"/(\d+)\.(\d+)\.(\d+)", user_agent)
                if isinstance(user_agent, str)
                else None
            )
            if match:
                self.version = ".".join(match.groups())
            if not match or tuple(map(int, match.groups())) < MINIMUM_VERSION:
                raise Incompatible(
                    "Codex CLI 0.180.0 or newer is required (initialize userAgent)"
                )
            self.send(process, {"method": "initialized", "params": {}}, self.timeout)
        except (RequestRejected, ProtocolError) as error:
            raise Incompatible(str(error)) from error
        with self.lock:
            if self.process is not process or process.poll() is not None:
                raise ConnectionLost("Codex app-server exited during initialization")
            self.ready.set()
            self.set_state("connected")
        return process

    def send(self, process: subprocess.Popen, message: dict, timeout: float) -> None:
        data = memoryview((json.dumps(message) + "\n").encode())
        deadline = time.monotonic() + timeout
        if not self.write_lock.acquire(timeout=timeout):
            raise ConnectionLost("Timed out waiting to write Codex request")
        try:
            assert process.stdin is not None
            fd = process.stdin.fileno()
            while data:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    raise ConnectionLost("Timed out writing Codex request")
                try:
                    data = data[os.write(fd, data) :]
                except BlockingIOError:
                    continue
        except (OSError, ValueError) as error:
            raise ConnectionLost("Codex app-server input closed") from error
        finally:
            self.write_lock.release()

    def request(
        self,
        method: str,
        params: dict | None = None,
        *,
        timeout: float | None = None,
        initializing: bool = False,
        expected_process: subprocess.Popen | None = None,
    ) -> dict:
        timeout = self.timeout if timeout is None else timeout
        with self.lock:
            process = self.process
            if self.incompatible.is_set():
                raise Incompatible(self.last_error)
            if expected_process is not None and process is not expected_process:
                raise ConnectionUnavailable(
                    "Codex connection changed before the request"
                )
            if process is None or (not initializing and not self.ready.is_set()):
                raise ConnectionUnavailable(
                    f"Codex app-server {self.state}: {self.last_error}"
                )
            self.next_id += 1
            identifier = self.next_id
            response: queue.Queue = queue.Queue(maxsize=1)
            self.pending[identifier] = response
        try:
            deadline = time.monotonic() + timeout
            try:
                self.send(
                    process,
                    {"id": identifier, "method": method, "params": params or {}},
                    timeout,
                )
            except ConnectionLost:
                self.disconnect(process)
                raise
            try:
                message = response.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as error:
                raise ConnectionLost(f"Timed out requesting Codex {method}") from error
            if isinstance(message, Exception):
                raise message
            if "error" in message:
                error = message["error"]
                if not isinstance(error, dict):
                    self.disconnect(process)
                    raise ProtocolError(f"Invalid error response to {method}")
                if unsupported_method(method, error):
                    self.incompatible.set()
                    self.set_state(
                        "incompatible",
                        f"Installed Codex does not support required method {method}",
                    )
                    self.disconnect(process)
                    raise Incompatible(self.last_error)
                raise RequestRejected(method, self.redactor.value(error))
            if not isinstance(message.get("result"), dict):
                self.disconnect(process)
                raise ProtocolError(f"Invalid response to {method}")
            return message["result"]
        finally:
            with self.lock:
                self.pending.pop(identifier, None)

    def read_stdout(self, process: subprocess.Popen) -> None:
        assert process.stdout is not None
        try:
            while line := process.stdout.readline(MAX_MESSAGE + 1):
                if len(line) > MAX_MESSAGE:
                    raise ProtocolError("Oversized Codex RPC message")
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ProtocolError("Invalid Codex RPC message")
                self.dispatch(process, message, len(line))
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            with self.lock:
                if process is self.process and not self.incompatible.is_set():
                    self.set_state(
                        "error", f"Codex protocol stream failed: {type(error).__name__}"
                    )
        finally:
            self.disconnect(process)

    def read_stderr(self, process: subprocess.Popen) -> None:
        assert process.stderr is not None
        try:
            dropping = False
            while line := process.stderr.readline(65536):
                if dropping or (len(line) == 65536 and not line.endswith(b"\n")):
                    dropping = not line.endswith(b"\n")
                    continue
                LOGGER.info(
                    "Codex stderr: %s",
                    self.redactor.text(line.decode(errors="replace").rstrip()),
                )
        except (OSError, ValueError):
            pass

    def dispatch(self, process: subprocess.Popen, message: dict, size: int) -> None:
        with self.lock:
            if process is not self.process:
                return
            method = message.get("method")
            if method is None:
                if "id" not in message or ("result" in message) == ("error" in message):
                    raise ProtocolError("Invalid Codex RPC response")
                response = self.pending.get(message["id"])
                if response is not None and response.empty():
                    response.put_nowait(message)
                return
            if not isinstance(method, str):
                raise ProtocolError("Invalid Codex RPC method")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise ProtocolError("Invalid Codex RPC parameters")
            if "id" not in message:
                subscriber = self.subscribers.get(params.get("threadId"))
                if subscriber is not None and subscriber.process is process:
                    try:
                        subscriber.put(message, size)
                    except queue.Full as error:
                        raise ProtocolError(
                            "Codex execution event buffer exceeded"
                        ) from error
                if method == "account/rateLimits/updated":
                    self.notify("usage.refresh")
                return
        # The worker never grants additional permissions or supplies credentials.
        decisions = {
            "item/commandExecution/requestApproval": {"decision": "decline"},
            "item/fileChange/requestApproval": {"decision": "decline"},
            "item/permissions/requestApproval": {"permissions": {}, "scope": "turn"},
            "item/tool/requestUserInput": {"answers": {}},
        }
        reply: dict[str, Any] = {"id": message["id"]}
        if method in decisions:
            reply["result"] = decisions[method]
        else:
            reply["error"] = {
                "code": -32601,
                "message": "Interactive requests are disabled",
            }
        self.send(process, reply, self.timeout)

    @contextlib.contextmanager
    def events(
        self, thread_id: str, *, job_id: int | None = None
    ) -> Iterator[TurnEvents]:
        with self.lock:
            if (
                not self.ready.is_set()
                or self.process is None
                or thread_id in self.subscribers
            ):
                raise ConnectionLost("Codex thread is unavailable or already executing")
            events = TurnEvents(self.process)
            self.subscribers[thread_id] = events
            self.active[thread_id] = {"turn_id": None, "job_id": job_id}
        self.notify("worker.changed")
        try:
            yield events
        finally:
            with self.lock:
                if self.subscribers.get(thread_id) is events:
                    self.subscribers.pop(thread_id)
                    self.active.pop(thread_id, None)
            self.notify("worker.changed")

    def active_turn(self, thread_id: str, turn_id: str) -> None:
        with self.lock:
            if thread_id in self.active:
                self.active[thread_id]["turn_id"] = turn_id
        self.notify("worker.changed")

    def disconnect(self, process: subprocess.Popen | None = None) -> None:
        # A new generation must not start until old descendants have been reaped.
        with self.cleanup_lock:
            self._disconnect(process)

    def _disconnect(self, process: subprocess.Popen | None) -> None:
        with self.lock:
            if process is not None and process is not self.process:
                return
            process = self.process
            if process is None:
                return
            self.process = None
            self.ready.clear()
            self.started_at = None
            self.process_started_at = None
            failure = ConnectionLost("Codex app-server exited or disconnected")
            for destination in self.pending.values():
                # A valid response can already be waiting. Preserve it.
                try:
                    destination.put_nowait(failure)
                except queue.Full:
                    pass
            for subscriber in self.subscribers.values():
                if subscriber.process is process:
                    subscriber.fail(failure)
            if self.state == "connected" and not self.stopping.is_set():
                self.set_state("restarting", str(failure))
        # Reap descendants even if the group leader has exited.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        with self.write_lock:
            if process.stdin:
                process.stdin.close()
        for stream in (process.stdout, process.stderr):
            if stream:
                stream.close()

    def close(self) -> None:
        self.stopping.set()
        with self.lock:
            self.ready.clear()
            process = self.process
        if process and process.stdin:
            with self.write_lock:
                process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
        self.disconnect()
        if self.supervisor:
            self.supervisor.join()
        self.set_state("unavailable")

    def __enter__(self) -> Self:
        try:
            self.connect()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

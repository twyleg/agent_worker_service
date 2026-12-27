"""Job-scoped turn execution and durable conversation recovery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_worker_service.activity import FLUSH_INTERVAL, ActivityRecorder
from agent_worker_service.codex_app_server import (
    CodexAppServerClient,
    ConnectionLost,
    ConnectionUnavailable,
    Incompatible,
    ProtocolError,
    RequestRejected,
    TurnEvents,
)
from agent_worker_service.codex_event_log import CodexEventLog
from agent_worker_service.codex_usage import read_model_catalog, read_model_defaults
from agent_worker_service.execution_stats import (
    TurnUsage,
    account_changes,
    account_snapshot,
    utc_now,
)
from agent_worker_service.git_operations import atomic_json
from agent_worker_service.job_configuration import (
    InvalidJobConfiguration,
    startup_error,
)
from agent_worker_service.redaction import Redactor

LOGGER = logging.getLogger("agent_worker_service.workflow")


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def read_record(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ProtocolError(f"Invalid Codex state file {path.name}")
    return value


def save_record(path: Path, value: dict) -> None:
    atomic_json(path, value)
    # A request intent must survive a crash before it is sent.
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def identifier(value: Any, kind: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"Codex returned an invalid {kind} ID")
    return value


def sandbox_policy(sandbox: str, cwd: Path) -> dict:
    if sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if sandbox == "workspace-write":
        return {
            "type": "workspaceWrite",
            "networkAccess": False,
            "writableRoots": [str(cwd)],
            "excludeSlashTmp": True,
            "excludeTmpdirEnvVar": True,
        }
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": False}
    raise ValueError("Invalid Codex sandbox")


def checkout_head(cwd: Path) -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def compatible_checkout(cwd: Path, previous: str | None) -> bool:
    if not previous:
        return False
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", previous, "HEAD"],
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        ).returncode
        == 0
    )


def context_delta(context: dict, previous: dict) -> tuple[dict, dict]:
    """Supply current metadata and only new/changed discussion, with current IDs."""
    updated = dict(context)
    manifest = {}

    def event_id(item: dict) -> str:
        # GitHub comment, inline-comment and review IDs belong to separate namespaces.
        kind = (
            "inline"
            if item.get("path") is not None
            else "review" if item.get("state") is not None else "comment"
        )
        return f"{kind}:{item['id']}"

    for field in ("comments", "reviews", "existing_reviews", "inline_comments"):
        if field not in context:
            continue
        items = context[field]
        hashes = {
            event_id(item): digest(item) for item in items if item.get("id") is not None
        }
        manifest[field] = hashes
        if previous:
            updated[field] = [
                item
                for item in items
                if item.get("id") is None
                or previous.get(field, {}).get(event_id(item)) != hashes[event_id(item)]
            ]
            updated[f"{field}_current_ids"] = list(hashes)
    return updated, manifest


class ConversationExecution:
    def __init__(
        self,
        client: CodexAppServerClient,
        cwd: Path,
        directory: Path,
        context: dict,
        sandbox: str,
        model: str | None,
        effort: str | None,
        schema: dict,
        redactor: Redactor,
        log_changed: Callable[[], None] | None = None,
        execution_attempt: int | None = None,
    ) -> None:
        self.client = client
        self.cwd = cwd.resolve()
        self.directory = directory
        self.context = context
        self.sandbox = sandbox
        self.model = model
        self.effort = effort
        self.schema = schema
        self.redactor = redactor
        self.result = directory / (
            "review-result.json" if sandbox == "read-only" else "result.json"
        )
        self.journal = directory / "codex-session.json"
        self.telemetry = directory / "telemetry.json"
        self.log_path = directory / "codex.log"
        self.activity: ActivityRecorder | None = None
        self.execution_attempt = execution_attempt
        self.activity_status = "failed"
        self.log = CodexEventLog(
            self.log_path, redactor, log_changed, self.record_activity
        )
        issue = context.get("issue") or {}
        if not isinstance(issue, dict):
            issue = {}
        identity = [
            context.get("repository_id")
            or context.get("fingerprint_repository", context.get("repository")),
            context.get("kind", "issue"),
            context.get("resource_id") or issue.get("number"),
            context.get("request_id") if sandbox == "read-only" else None,
        ]
        if not identity[0] or not identity[2]:
            # Standalone invocations without a GitHub identity are checkout-local.
            identity.append(str(self.cwd))
        self.conversation = (
            directory.parent.parent
            / "codex-conversations"
            / (digest(identity) + ".json")
        )
        self.measurement: dict[str, Any] = {}
        self.stage: dict[str, Any] = {}
        self.usage = TurnUsage({}, True)
        self.turn_in_flight = False
        self.turn_process: subprocess.Popen | None = None
        self.job_id = int(directory.name) if directory.name.isdecimal() else None

    def activity_changed(self) -> None:
        if self.job_id is not None:
            self.client.notify("job.activity.changed", self.job_id)

    def changes_changed(self) -> None:
        self.activity_changed()
        if self.job_id is not None:
            self.client.notify("job.changes.changed", self.job_id)

    def start_activity(self) -> None:
        try:
            self.activity = ActivityRecorder(
                self.directory,
                self.cwd,
                self.redactor,
                self.activity_changed,
                self.execution_attempt,
                self.changes_changed,
            )
        except (OSError, sqlite3.Error) as error:
            self.activity_error(error)

    def activity_error(self, error: Exception) -> None:
        LOGGER.warning(
            "Job=%s activity recording unavailable: %s",
            self.job_id,
            self.redactor.text(str(error)),
        )

    def update_activity(self, action: Callable[[ActivityRecorder], None]) -> None:
        if self.activity is None:
            return
        try:
            action(self.activity)
        except (OSError, sqlite3.Error) as error:
            self.activity_error(error)
            recorder, self.activity = self.activity, None
            try:
                recorder.close()
            except (OSError, sqlite3.Error) as close_error:
                self.activity_error(close_error)

    def record_activity(self, event: dict) -> None:
        self.update_activity(lambda activity: activity.event(event))

    def finish_activity(self, status: str, error: str) -> None:
        recorder, self.activity = self.activity, None
        if recorder is not None:
            try:
                recorder.finish(status, error)
            except (OSError, sqlite3.Error) as failure:
                self.activity_error(failure)

    def save_stage(self, **fields: Any) -> None:
        self.stage.update(fields)
        save_record(self.journal, self.stage)
        self.measurement.update(
            {
                key: self.stage[key]
                for key in ("thread_id", "turn_id", "conversation_recovery")
                if key in self.stage
            }
        )
        self.save_measurement()

    def save_measurement(self) -> None:
        atomic_json(self.telemetry, self.redactor.value(self.measurement))
        if self.job_id is not None:
            self.client.notify("jobs.changed", self.job_id)

    def resolve_defaults(self) -> tuple[str | None, str | None]:
        if self.model and self.effort:
            return self.model, self.effort
        defaults = read_model_defaults(self.cwd, client=self.client)
        model = self.model or defaults.get("model")
        effort = self.effort or defaults.get("model_reasoning_effort")
        if model is None or effort is None:
            catalog = read_model_catalog(include_hidden=True, client=self.client)
            if model is None:
                model = next(
                    (item["model"] for item in catalog if item.get("isDefault")), None
                )
            if effort is None:
                effort = next(
                    (
                        item.get("defaultReasoningEffort")
                        for item in catalog
                        if item["model"] == model
                    ),
                    None,
                )
        return model, effort

    def verify_thread(self, response: dict) -> None:
        expected = sandbox_policy(self.sandbox, self.cwd)
        actual = response.get("sandbox", {})
        if (
            response.get("cwd") != str(self.cwd)
            or response.get("approvalPolicy") != "never"
            or actual.get("type") != expected["type"]
        ):
            raise ProtocolError(
                "Codex thread returned unexpected working directory or permissions"
            )
        if self.sandbox != "danger-full-access" and actual.get("networkAccess", False):
            raise ProtocolError("Codex thread unexpectedly permits network access")
        if self.sandbox == "workspace-write":
            if not actual.get("excludeSlashTmp") or not actual.get(
                "excludeTmpdirEnvVar"
            ):
                raise ProtocolError(
                    "Codex thread permits writes to shared temporary directories"
                )
            for root in actual.get("writableRoots", []):
                if not Path(root).resolve().is_relative_to(self.cwd):
                    raise ProtocolError("Codex thread has an unexpected writable root")

    def incompatibility(
        self, previous: dict, model: str | None, effort: str | None
    ) -> str | None:
        if previous.get("state") != "completed":
            return "previous conversation has no validated completed turn"
        if previous.get("sandbox") != self.sandbox:
            return "execution permission policy changed"
        if previous.get("cwd") != str(self.cwd):
            return "checkout path changed"
        if previous.get("reopened") != self.context.get("reopened"):
            return "GitHub issue reopening changed"
        if not compatible_checkout(self.cwd, previous.get("head")):
            return "checkout history changed"
        if model is None or effort is None:
            return "Codex defaults could not be resolved explicitly"
        return None

    def get_thread(self, model: str | None, effort: str | None) -> tuple[dict, dict]:
        previous = read_record(self.conversation)
        params: dict[str, Any] = {
            "cwd": str(self.cwd),
            "sandbox": self.sandbox,
            "approvalPolicy": "never",
            "model": model,
            "config": {
                "sandbox_workspace_write.network_access": False,
                "sandbox_workspace_write.writable_roots": [],
                "sandbox_workspace_write.exclude_slash_tmp": True,
                "sandbox_workspace_write.exclude_tmpdir_env_var": True,
            },
        }
        if effort is not None:
            params["config"]["model_reasoning_effort"] = effort
        reason = "initial conversation"
        if previous:
            reason = self.incompatibility(previous, model, effort)
            if reason is None:
                thread_id = previous["thread_id"]
                try:
                    history, turns = self.read_history(thread_id)
                    if history.get("status", {}).get("type") == "active":
                        raise RuntimeError(
                            "Stored Codex conversation has an active turn"
                        )
                    if (
                        history.get("cwd", str(self.cwd)) == str(self.cwd)
                        and turns
                        and turns[0]["id"] == previous.get("turn_id")
                        and turns[0]["status"] == "completed"
                    ):
                        response = self.client.request(
                            "thread/resume",
                            {**params, "threadId": thread_id, "excludeTurns": True},
                        )
                        self.verify_thread(response)
                        if response["thread"]["id"] != thread_id:
                            raise ProtocolError("Unexpected resumed thread ID")
                        self.save_stage(
                            conversation_recovery="resumed compatible thread"
                        )
                        return response, previous
                    reason = (
                        "stored thread history no longer matches last completed turn"
                    )
                except RequestRejected as error:
                    if not self.unavailable_thread(error):
                        raise
                    reason = "stored thread unavailable or incompatible"
        self.log({"conversation_recovery": reason})
        # Starting a thread is also non-idempotent. Persist intent before sending.
        self.save_stage(state="creating_thread", conversation_recovery=reason)
        try:
            response = self.client.request(
                "thread/start", {**params, "ephemeral": False}
            )
        except (ConnectionUnavailable, Incompatible):
            self.save_stage(state="failed")
            raise
        except RequestRejected as error:
            if self.definitive_rejection(error):
                self.save_stage(state="failed")
            raise
        self.save_stage(
            state="thread_ready",
            thread_id=identifier(response["thread"]["id"], "thread"),
        )
        self.verify_thread(response)
        return response, {}

    @staticmethod
    def definitive_rejection(error: RequestRejected) -> bool:
        # Invalid request/parameters and explicit model rejection indicate
        # the turn was rejected. An internal server error may have executed it.
        return (
            error.code in (-32600, -32601, -32602)
            or startup_error(str(error)) is not None
        )

    @staticmethod
    def unavailable_thread(error: RequestRejected) -> bool:
        if (
            isinstance(error.data, dict)
            and error.data.get("type") == "modelProviderMismatch"
        ):
            return True
        return any(
            marker in str(error).lower()
            for marker in (
                "no rollout found",
                "thread not found",
                "thread unavailable",
                "unknown thread",
                "not materialized",
                "model provider mismatch",
                "modelprovidermismatch",
            )
        )

    def read_history(self, thread_id: str) -> tuple[dict, list[dict]]:
        thread = self.client.request(
            "thread/read", {"threadId": thread_id, "includeTurns": False}
        )["thread"]
        if thread.get("id") != thread_id:
            raise ProtocolError("Unexpected thread ID in read response")
        # Only the newest turn is needed for reconciliation. Avoid loading an
        # ever-growing thread, including all historical command output.
        turns = self.client.request(
            "thread/turns/list",
            {
                "threadId": thread_id,
                "limit": 1,
                "sortDirection": "desc",
                "itemsView": "notLoaded",
            },
        )["data"]
        return thread, turns

    def recover_uncertain(self) -> None:
        previous = read_record(self.journal)
        if previous.get("state") == "thread_ready":
            self.log(
                {
                    "conversation_recovery": "previous thread was created without a turn-start intent"
                }
            )
        if previous.get("state") not in (
            "creating_thread",
            "starting_turn",
            "running",
            "uncertain",
            "turn_completed",
            "completed",
        ):
            return
        self.stage = previous
        thread_id = previous.get("thread_id")
        if thread_id:
            try:
                history, turns = self.read_history(thread_id)
                turn = next(
                    (t for t in turns if t["id"] == previous.get("turn_id")), None
                )
                if not previous.get("turn_id") and turns:
                    candidate = turns[0]
                    self.save_stage(
                        observed_turn_id=candidate["id"],
                        observed_status=candidate["status"],
                    )
                    # A different newest turn alone is insufficient proof of
                    # ownership after losing the response. Use the optional
                    # caller-supplied ID if Codex reports it in stored history.
                    if (
                        previous.get("client_turn_id")
                        and candidate.get("clientTurnId") == previous["client_turn_id"]
                        and candidate["id"] != previous.get("previous_turn_id")
                    ):
                        turn = candidate
                if turn is not None:
                    self.save_stage(turn_id=turn["id"], observed_status=turn["status"])
                    if (
                        turn["status"] in ("failed", "interrupted")
                        and history.get("status", {}).get("type") != "active"
                    ):
                        self.save_stage(state="failed")
                        self.log(
                            {
                                "conversation_recovery": "previous turn confirmed unsuccessful; retrying with current checkout"
                            }
                        )
                        self.stage = {}
                        return
                    if turn["status"] == "inProgress" and history.get("status", {}).get("type") == "active":
                        with self.client.events(thread_id, job_id=self.job_id) as events:
                            self.interrupt(events, thread_id, turn["id"])
            except (RequestRejected, ConnectionLost):
                pass
        raise RuntimeError(
            "Previous Codex request has an uncertain outcome. Inspect Codex thread history and checkout before retrying."
        )

    def execute(
        self,
        instructions: str,
        validate: Callable[[Any], None],
        *,
        timeout: float = 7200,
    ) -> dict:
        if self.result.exists():
            result = self.redactor.value(read_record(self.result))
            validate(result)
            return result
        self.client.check_execution_capacity()
        with self.client.measure_account_usage() as exclusive:
            return self.execute_attempt(instructions, validate, timeout, exclusive)

    def execute_attempt(
        self, instructions: str, validate: Callable[[Any], None], timeout: float,
        exclusive: Callable[[], bool],
    ) -> dict:
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.log_path.touch(mode=0o600)
        self.log_path.chmod(0o600)
        before = account_snapshot(self.client)
        self.client.observe_usage(before)
        self.client.check_execution_capacity()
        started = time.monotonic()
        self.measurement = {
            "started_at": utc_now(),
            "usage_state": "unknown",
            "account_before": before,
            "requested_model": self.model,
            "requested_reasoning_effort": self.effort,
        }
        self.save_measurement()
        completed = False
        execution_error = ""
        try:
            self.start_activity()
            self.recover_uncertain()
            model, effort = self.resolve_defaults()
            response, previous = self.get_thread(model, effort)
            thread_id = identifier(response["thread"]["id"], "thread")
            # Resuming an already loaded thread can return its old defaults.
            # The explicit turn/start overrides apply the newly resolved configuration.
            selected_model = model or response.get("model")
            selected_effort = effort or response.get("reasoningEffort")
            if not previous and model is not None and response.get("model") != model:
                raise InvalidJobConfiguration(
                    "Codex did not select the requested model"
                )
            if (
                not previous
                and effort is not None
                and response.get("reasoningEffort") != effort
            ):
                raise InvalidJobConfiguration(
                    "Codex did not select the requested reasoning effort"
                )
            self.usage = TurnUsage(previous.get("token_total", {}), not previous)
            latest, manifest = context_delta(self.context, previous.get("manifest", {}))
            if previous:
                instructions += (
                    "\nContinuation of the same GitHub conversation. Current metadata is authoritative. "
                    "Discussion lists contain only new or changed entries; current_ids lists identify retained entries. "
                    "Ignore discussion entries that have been removed. Reinspect the current checkout.\n"
                )
            prompt = instructions + "\n\n" + json.dumps(latest, indent=2)
            self.save_stage(
                state="thread_ready",
                thread_id=thread_id,
                turn_id=None,
                previous_turn_id=previous.get("turn_id"),
            )
            save_record(
                self.conversation,
                {
                    "thread_id": thread_id,
                    "sandbox": self.sandbox,
                    "cwd": str(self.cwd),
                    "head": checkout_head(self.cwd),
                    "state": "pending",
                },
            )
            self.log(
                {
                    "method": "thread/resume" if previous else "thread/start",
                    "threadId": thread_id,
                }
            )
            self.update_activity(lambda activity: activity.bind(thread_id))
            self.update_activity(lambda activity: activity.start_capture())
            answer, turn_id = self.run_turn(
                thread_id,
                prompt,
                selected_model,
                selected_effort,
                started + timeout,
                timeout,
            )
            try:
                result = self.redactor.value(json.loads(answer))
                validate(result)
            except (ValueError, RuntimeError, TypeError):
                self.save_stage(state="failed")
                raise
            # Save the validated result before marking the turn complete so a service restart
            # can continue publication without starting another turn.
            save_record(
                self.conversation,
                {
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "sandbox": self.sandbox,
                    "state": "completed",
                    "cwd": str(self.cwd),
                    "reopened": self.context.get("reopened"),
                    "head": checkout_head(self.cwd),
                    "manifest": manifest,
                    "token_total": self.usage.total,
                },
            )
            save_record(self.result, result)
            self.save_stage(state="completed")
            completed = True
            return result
        except Exception as error:
            execution_error = str(error)
            if isinstance(error, (subprocess.TimeoutExpired, ConnectionLost)):
                self.activity_status = "interrupted"
            if self.turn_in_flight and self.turn_process is not None:
                self.client.disconnect(self.turn_process)
            diagnostic = (
                startup_error(str(error)) if self.model or self.effort else None
            )
            if diagnostic:
                raise InvalidJobConfiguration(diagnostic) from error
            raise
        finally:
            try:
                self.log.flush()
                finished_at = utc_now()
                duration = time.monotonic() - started
                after = (
                    account_snapshot(self.client)
                    if self.client.ready.is_set()
                    else None
                )
                self.measurement.update(
                    finished_at=finished_at,
                    duration_seconds=duration,
                    usage=self.usage.usage,
                    usage_state=(
                        "complete"
                        if completed and self.usage.complete and self.usage.usage
                        else "partial" if self.usage.usage else "unknown"
                    ),
                )
                self.client.observe_usage(after)
                if exclusive():
                    self.measurement.update(account_after=after, account_changes=account_changes(before, after))
                else:
                    self.measurement.pop("account_before", None)
                self.save_measurement()
            finally:
                self.finish_activity(
                    "completed" if completed else self.activity_status, execution_error
                )

    def run_turn(
        self,
        thread_id: str,
        prompt: str,
        model: str | None,
        effort: str | None,
        deadline: float,
        timeout: float,
    ) -> tuple[str, str]:
        with self.client.events(thread_id, job_id=self.job_id) as events:
            self.client.check_execution_capacity()
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("Codex turn", timeout)
            client_turn_id = uuid.uuid4().hex
            self.save_stage(state="starting_turn", client_turn_id=client_turn_id)
            self.turn_in_flight = True
            self.turn_process = events.process
            try:
                turn = self.client.request(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "clientUserMessageId": client_turn_id,
                        "input": [
                            {"type": "text", "text": prompt, "text_elements": []}
                        ],
                        "cwd": str(self.cwd),
                        "approvalPolicy": "never",
                        "sandboxPolicy": sandbox_policy(self.sandbox, self.cwd),
                        "model": model,
                        "effort": effort,
                        "outputSchema": self.schema,
                    },
                    expected_process=events.process,
                    timeout=min(
                        self.client.timeout, max(0.1, deadline - time.monotonic())
                    ),
                )["turn"]
            except (ConnectionUnavailable, Incompatible):
                self.turn_in_flight = False
                self.save_stage(state="failed")
                raise
            except RequestRejected as error:
                self.client.note_execution_limit(error.data)
                if self.definitive_rejection(error):
                    self.turn_in_flight = False
                    self.save_stage(state="failed")
                raise
            turn_id = identifier(turn["id"], "turn")
            # The accepted request applies these explicit turn overrides.
            self.measurement.update(
                effective_model=model, effective_reasoning_effort=effort
            )
            self.save_stage(state="running", turn_id=turn_id)
            self.update_activity(lambda activity: activity.bind(thread_id, turn_id))
            self.client.active_turn(thread_id, turn_id)
            try:
                answer = self.wait_for_turn(events, thread_id, turn_id, deadline, timeout)
            except (ProtocolError, OSError, TypeError, ValueError, KeyError):
                if self.turn_in_flight:
                    self.interrupt(events, thread_id, turn_id)
                raise
            return answer, turn_id

    @staticmethod
    def event_turn_id(params: dict) -> str | None:
        turn = params.get("turn")
        identifier = params.get("turnId")
        if identifier is None and isinstance(turn, dict):
            identifier = turn.get("id")
        return identifier if isinstance(identifier, str) else None

    def record_event(self, event: dict, thread_id: str, turn_id: str) -> None:
        method, params = event["method"], event["params"]
        if method in ("turn/started", "turn/completed"):
            if method == "turn/completed":
                self.log.flush()
            turn = params["turn"]
            if method == "turn/completed" and turn.get("status") == "interrupted":
                self.activity_status = "interrupted"
            self.record_activity(
                {"method": method, "params": {**params, "turnId": turn_id}}
            )
            self.log(
                {
                    "method": method,
                    "threadId": thread_id,
                    "turnId": turn_id,
                    "status": turn.get("status"),
                    "error": turn.get("error"),
                }
            )
        else:
            self.log.event(event)
        if method == "thread/tokenUsage/updated":
            self.usage.update(params["tokenUsage"])
            self.measurement.update(usage=self.usage.usage, usage_state="partial")
            self.save_measurement()
        elif method == "model/rerouted":
            self.measurement["effective_model"] = params.get("toModel")
            self.save_measurement()

    def wait_for_turn(
        self,
        events: TurnEvents,
        thread_id: str,
        turn_id: str,
        deadline: float,
        timeout: float = 7200,
    ) -> str:
        answer = None
        fatal_error = None
        while True:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                event = events.get(
                    timeout=(
                        min(remaining, FLUSH_INTERVAL) if self.activity else remaining
                    )
                )
            except queue.Empty as error:
                if time.monotonic() < deadline:
                    self.update_activity(lambda activity: activity.flush())
                    continue
                self.interrupt(events, thread_id, turn_id)
                raise subprocess.TimeoutExpired("Codex turn", timeout) from error
            if isinstance(event, Exception):
                raise event
            method, params = event["method"], event["params"]
            if self.event_turn_id(params) != turn_id:
                continue
            self.record_event(event, thread_id, turn_id)
            item = params.get("item") or {}
            if method == "error" and params.get("willRetry") is False:
                fatal_error = (
                    self.redactor.value(params.get("error")) or "Codex execution error"
                )
            elif method == "item/completed" and item.get("type") == "agentMessage":
                if item.get("phase") in (None, "final_answer"):
                    answer = item.get("text")
            elif method == "turn/completed":
                turn = params["turn"]
                if turn["status"] not in ("completed", "failed", "interrupted"):
                    raise ProtocolError("Invalid terminal Codex turn status")
                self.turn_in_flight = False
                if turn["status"] != "completed" or fatal_error is not None:
                    self.save_stage(state="failed")
                    detail = fatal_error or self.redactor.value(turn.get("error"))
                    self.client.note_execution_limit(detail)
                    raise RuntimeError(f"Codex turn {turn['status']}: {detail}")
                self.save_stage(state="turn_completed")
                if answer is None:
                    for final_item in turn.get("items", []):
                        if final_item.get("type") == "agentMessage" and final_item.get(
                            "phase"
                        ) in (None, "final_answer"):
                            answer = final_item.get("text")
                if not isinstance(answer, str) or not answer:
                    self.save_stage(state="failed")
                    raise ProtocolError("Codex completed without structured output")
                return answer

    def interrupt(self, events: TurnEvents, thread_id: str, turn_id: str) -> None:
        try:
            self.client.request(
                "turn/interrupt",
                {"threadId": thread_id, "turnId": turn_id},
                timeout=5,
                expected_process=events.process,
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                event = events.get(timeout=max(0, deadline - time.monotonic()))
                if isinstance(event, Exception):
                    raise event
                params = event.get("params", {})
                if self.event_turn_id(params) != turn_id:
                    continue
                self.record_event(event, thread_id, turn_id)
                turn = params.get("turn", {})
                if event.get("method") == "turn/completed":
                    if turn.get("status") in ("failed", "interrupted"):
                        self.turn_in_flight = False
                        self.save_stage(state="failed")
                        return
                    if turn.get("status") == "completed":
                        self.turn_in_flight = False
                        self.save_stage(state="turn_completed")
                        return
        except (RuntimeError, queue.Empty):
            pass
        # Acknowledging interrupt is not evidence that the turn stopped.
        # Kill the process group before allowing another job to use its checkout.
        self.client.disconnect(events.process)

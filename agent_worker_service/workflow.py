"""GitHub workflow operations shared by discovery and individual executions."""
from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any

from agent_worker_service import github_review
from agent_worker_service.codex_app_server import ConnectionLost, ExecutionLimitActive
from agent_worker_service.context import (
    branch_name,
    by_manager,
    collect_context,
    eligible_issue,
    fingerprint,
    is_workflow_pull,
    issue_marker,
    latest_publication,
    parse_issue_marker,
    validate_poll_config,
)
from agent_worker_service.discovery import Discovery
from agent_worker_service.execution_stats import merge_measurement, statistics, utc_now
from agent_worker_service.executor import Executor, LocalExecutor, validate_result
from agent_worker_service.git_operations import atomic_json, command
from agent_worker_service.github_client import GitHub, RateLimitError
from agent_worker_service.job_configuration import (
    InvalidJobConfiguration,
    resolve,
    validate,
)
from agent_worker_service.protection import (
    RepositoryAdmissionError,
    authenticate,
    check_branch_protection,
    repository_metadata,
    repository_owner,
    require_repository_access,
)
from agent_worker_service.publication_retry import PublicationRetry, transient_publication_error
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor
from agent_worker_service.storage import DiskSpaceUnavailable

LOGGER = logging.getLogger("agent_worker_service.workflow")

ResourceLocation = tuple[int | str, str, int]


def unguarded_context(*resources: ResourceLocation) -> AbstractContextManager[None]:
    return contextlib.nullcontext()


def workflow_branch_issue(ref: str) -> int | None:
    match = re.fullmatch(r"agent-worker/issue-([1-9]\d*)", ref)
    return int(match[1]) if match else None


class RepositoryRemoved(RuntimeError):
    """The repository approval was revoked during an operation."""


class WorkflowOperations:
    def __init__(
        self, config: dict[str, Any], github: GitHub, queue: Queue, *,
        state: Path | None = None, checkouts: Path | None = None,
        executor: Executor | None = None, credential_path: Path | None = None,
        redactor: Redactor | None = None,
        allowed: Callable[[str], bool] | None = None,
        mutation_guard: Callable[[str], Any] | None = None,
        cleanup_guard: Callable[[str], Any] | None = None,
        unrestricted_allowed: Callable[[str], bool] | None = None,
        admission_failed: Callable[[str, str, str], None] | None = None,
        context_guard: Callable[..., AbstractContextManager[None]] = unguarded_context,
        eligibility_guard: Callable[[], Any] | None = None,
        progress: Callable[..., None] | None = None,
        require_disk_space: Callable[..., None] | None = None,
        disk_blocked: Callable[[], bool] | None = None,
    ) -> None:
        validate_poll_config(config)
        self.config, self.github, self.queue = config, github, queue
        self.state = state or queue.path.parent
        self.checkouts = checkouts or self.state / "checkouts"
        self.redactor = redactor or Redactor()
        self.executor = executor or LocalExecutor(redactor)
        self.credential_path = credential_path
        self.allowed = allowed or (lambda repo: True)
        self.mutation_guard = mutation_guard or (lambda repo: contextlib.nullcontext())
        self.cleanup_guard = cleanup_guard
        self.unrestricted_allowed = unrestricted_allowed
        self.admission_failed = admission_failed
        self.context_guard = context_guard
        self.eligibility_guard = eligibility_guard or contextlib.nullcontext
        self.progress = progress or (lambda **fields: None)
        self.require_disk_space = require_disk_space or (lambda **options: None)
        self.disk_blocked = disk_blocked or (lambda: False)
        self.errors: dict[str, str] = {}
        self.error_timestamps: dict[str, float] = {}
        self.agent: dict[str, Any] | None = None
        self.verification_blockers: set[str] = set()

    def record_error(self, scope: str, message: str) -> None:
        if self.errors.get(scope) != message:
            self.errors[scope] = message
            self.error_timestamps[scope] = time.time()

    def clear_error(self, scope: str) -> None:
        self.errors.pop(scope, None)
        self.error_timestamps.pop(scope, None)

    def repository_allowed(self, repo: str) -> bool:
        return repo in self.config["repositories"] and self.allowed(repo)

    def write(self, repo: str, path: str, method: str, body: dict | None = None, *,
              guard: Callable[[str], Any] | None = None) -> Any:
        with self.authorized_repository_operation(repo, guard):
            return self.github.api(path, method, body)

    @contextlib.contextmanager
    def authorized_repository_operation(
        self, repo: str, guard: Callable[[str], Any] | None = None
    ) -> Iterator[dict[str, Any]]:
        try:
            with (guard or self.mutation_guard)(repo):
                if not self.repository_allowed(repo):
                    raise RepositoryRemoved(repo)
                yield self.repository_admission(repo)
        except RepositoryAdmissionError as error:
            # Admission failure changes authorization and must run after releasing the publication gate.
            self.record_admission_failure(repo, error)
            raise

    def git(self, *args: str, **kwargs: Any) -> str:
        if self.credential_path is not None:
            kwargs.update(credential_path=self.credential_path, redactor=self.redactor)
        return command(*args, **kwargs)

    def authenticated_agent(self, *, refresh: bool = False) -> dict[str, Any]:
        if refresh or self.agent is None:
            self.agent = authenticate(self.github, self.config)
        return self.agent

    def repository_admission(self, repo: str) -> dict[str, Any]:
        agent = self.authenticated_agent()
        metadata = repository_metadata(self.github, repo)
        expected = self.config.get("repository_ids", {}).get(repo)
        if expected is not None and metadata.get("id") != expected:
            raise RepositoryAdmissionError("Repository identity has changed; refresh discovery", "inaccessible")
        agent_owned = repository_owner(metadata).ownership(agent) == "agent"
        require_repository_access(repo, metadata, agent_owned)
        check_branch_protection(self.github, repo, metadata, agent_owned=agent_owned)
        return metadata

    def record_admission_failure(self, repo: str, error: RepositoryAdmissionError) -> None:
        if self.admission_failed is not None:
            self.admission_failed(repo, error.state, str(error))

    def verify_repository(self, repo: str, *, refresh_agent: bool = False) -> dict[str, Any]:
        if refresh_agent:
            self.authenticated_agent(refresh=True)
        try:
            return self.repository_admission(repo)
        except RepositoryAdmissionError as error:
            self.record_admission_failure(repo, error)
            raise

    def checkout_path(self, repo: str, resource: str) -> Path:
        namespace = self.config.get("checkout_namespaces", {}).get(repo) or repo
        return self.checkouts / namespace / resource

    def checkout_origin(self, repo: str, path: Path) -> bool:
        remote = self.git("git", "remote", "get-url", "origin", cwd=path)
        expected = f"https://github.com/{repo}.git"
        identifier = self.config.get("repository_ids", {}).get(repo)
        aliases = self.config.get("repository_aliases", {}).get(identifier, [])
        if remote != expected and remote in {f"https://github.com/{alias}.git" for alias in aliases}:
            self.git("git", "remote", "set-url", "origin", expected, cwd=path)
            return True
        return remote == expected

    def workflow_issue(self, repo: str, pull: dict[str, Any]) -> int | None:
        head = pull.get("head") or {}
        number = workflow_branch_issue(head.get("ref") or "")
        if number is not None and is_workflow_pull(self.config, repo, pull, number):
            return number
        return None

    def ensure_workflow_assignment(self, repo: str, pull: dict[str, Any], *, strict: bool = False) -> None:
        """Extend discovery coverage independently of job publication."""
        developer = self.config["developer"].lower()
        number = pull["number"]
        try:
            issue = self.workflow_issue(repo, pull)
            if not self.repository_allowed(repo) or issue is None or pull["state"] != "open":
                return
            if developer in [user["login"].lower() for user in pull.get("assignees", [])]:
                return
            # Recheck the PR and issue before writing, including instance routing.
            current = self.github.api(f"repos/{repo}/pulls/{number}")
            if current["state"] != "open" or self.workflow_issue(repo, current) != issue:
                return
            if developer in [user["login"].lower() for user in current.get("assignees", [])]:
                return
            if not eligible_issue(self.config, self.github.api(f"repos/{repo}/issues/{issue}")):
                return
            self.write(repo, f"repos/{repo}/issues/{number}/assignees", "POST", {"assignees": [self.config["developer"]]})
            verified = self.github.api(f"repos/{repo}/pulls/{number}")
            if developer not in [user["login"].lower() for user in verified.get("assignees", [])]:
                raise RuntimeError("Developer assignment was not confirmed by GitHub")
            LOGGER.info("Assigned @%s to workflow PR %s#%s", developer, repo, number)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            if strict:
                raise
            LOGGER.warning("Workflow PR %s#%s assignment failed; use manual reconciliation to retry: %s", repo, number, error)


class JobExecution(WorkflowOperations):
    def current_context(self, job: sqlite3.Row) -> dict[str, Any] | None:
        repo, number = job["repo"], job["issue"]
        if not self.repository_allowed(repo):
            return None
        issue = self.github.api(f"repos/{repo}/issues/{number}")
        if not eligible_issue(self.config, issue):
            return None
        context = collect_context(self.github, self.config, repo, issue, self.queue, reconcile=True)
        pull = context["pull_request"]
        if pull and pull["state"] == "closed":
            return None
        return context

    def confirm_issue_eligibility(self, job: sqlite3.Row) -> bool:
        repo, number = job["repo"], job["issue"]
        if self.repository_allowed(repo) and eligible_issue(self.config, self.github.api(f"repos/{repo}/issues/{number}")):
            associated = self.queue.associated_pull(repo, number)
            if associated is None:
                return True
            pull = self.github.api(f"repos/{repo}/pulls/{associated}")
            if pull["state"] == "open" and self.workflow_issue(repo, pull) == number:
                return True
        self.queue.update(job, "cancelled")
        return False

    def refresh_issue(self, job: sqlite3.Row) -> dict[str, Any] | None:
        with self.context_guard((job["repo"], "issue", job["issue"])):
            if self.queue.execution_only and self.queue.state(job["id"]) != "running":
                return None
            return self.collect_current_issue(job)

    def collect_current_issue(self, job: sqlite3.Row) -> dict[str, Any] | None:
        try:
            context = self.current_context(job)
        except RateLimitError:
            raise
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            if self.queue.has_result(job):
                # Recovery reads are part of the bounded publication attempt.
                raise
            # Missing history is not evidence that a turn is unpublished.
            # Retain this job and retry the targeted investigation first.
            self.queue.update(job, "queued")
            with self.queue.db:
                self.queue.investigate(job["repo"], job["issue"], "issue")
            self.record_error(job["repo"], str(error))
            LOGGER.warning("Issue=%s#%s context refresh failed; retained pending investigation", job["repo"], job["issue"])
            return None
        if context is None:
            self.queue.update(job, "cancelled")
            return None
        expected = job["id"] if self.queue.execution_only else None
        self.queue.enqueue(context, expected_job=expected)
        current = self.queue.db.execute(
            "SELECT id, state FROM jobs WHERE repo=? AND issue=? AND kind='issue' ORDER BY id DESC LIMIT 1", (job["repo"], job["issue"])
        ).fetchone()
        if current["id"] != job["id"]:
            self.queue.update(job, "superseded")
            return None
        if current["state"] not in ("queued", "running"):
            return None
        return context

    def reply(self, job: sqlite3.Row, number: int, text: str, state: str, context: dict[str, Any]) -> bool:
        repo = job["repo"]
        marker = issue_marker(job, self.config.get("agent_id"), state)
        comments = self.github.items(f"repos/{repo}/issues/{number}/comments")
        if not self.confirm_issue_eligibility(job):
            return False
        if number == job["issue"]:
            publication = latest_publication(comments, self.config["developer"], context["pull_request"])
            if publication and publication["fingerprint"] == job["fingerprint"]:
                self.queue.enqueue(dict(context, publication=publication))
                return False
        else:
            # Retrying intermediate PR publication may encounter the legacy
            # marker from this job. Only the issue reply completes the turn.
            legacy = {"version": 1, "job_id": job["id"], "fingerprint": job["fingerprint"]}
            current = parse_issue_marker(marker)
            if any(parse_issue_marker(item.get("body") or "") in (legacy, current) for item in by_manager(comments, self.config["developer"])):
                LOGGER.info("Reply already published: %s#%s; skipping duplicate", repo, number)
                return True
        if number == job["issue"]:
            data = self.queue.execution(job["id"])
            if data.get("marker"):
                heading = {"waiting": "Waiting for clarification", "review": "Ready for review", "done": "Completed without a PR"}[state]
                return self.lifecycle(job, f"**{heading}**\n\n{text}\n\nJob {job['id']}\n\n" + statistics(data), state, marker)
        LOGGER.info("Posting workflow reply to %s#%s", repo, number)
        self.write(repo, f"repos/{repo}/issues/{number}/comments", "POST", {"body": self.redactor.text(text) + "\n\n" + marker})
        return True

    def lifecycle(self, job: sqlite3.Row, body: str, state: str, final_marker: str = "") -> bool:
        repo, number = job["repo"], job["issue"]
        data = self.queue.execution(job["id"])
        if not data.get("marker"):
            data["marker"] = f"<!-- agent-worker-lifecycle:{uuid.uuid4().hex} -->"
        data["publication_state"] = "pending"
        self.queue.save_execution(job["id"], data)
        comments = self.github.items(f"repos/{repo}/issues/{number}/comments")
        marker = data["marker"]
        matches = [comment for comment in by_manager(comments, self.config["developer"])
                   if marker in (comment.get("body") or "").splitlines()]
        if len(matches) > 1:
            raise RuntimeError("Multiple matching lifecycle comments")
        if data.get("comment_id") and (not matches or matches[0]["id"] != data["comment_id"]):
            raise RuntimeError("Lifecycle comment identity could not be verified")
        if not self.confirm_issue_eligibility(job):
            return False
        body = self.redactor.text(body) + "\n\n" + marker
        if final_marker:
            body += "\n\n" + final_marker
        cleanup = self.cleanup_guard if state in ("cancelled", "superseded") and not final_marker else None
        if matches:
            existing_final = parse_issue_marker(matches[0].get("body") or "")
            if existing_final and not final_marker:
                data.update(comment_id=matches[0]["id"], publication_state=existing_final.get("state"))
                self.queue.save_execution(job["id"], data)
                return True
            identifier = matches[0]["id"]
            if matches[0]["body"] != body:
                self.write(repo, f"repos/{repo}/issues/{number}/comments/{identifier}",
                           "PATCH", {"body": body}, guard=cleanup)
        else:
            if cleanup is not None:
                return False  # Cleanup only updates the existing, marker-verified lifecycle comment.
            comment = self.write(repo, f"repos/{repo}/issues/{number}/comments", "POST", {"body": body})
            identifier = comment["id"]
        data.update(comment_id=identifier, publication_state=state)
        self.queue.save_execution(job["id"], data)
        return True

    def execute(self, job: sqlite3.Row) -> None:
        try:
            self.execute_issue(job)
        except (RateLimitError, ExecutionLimitActive, DiskSpaceUnavailable):
            raise
        except RepositoryRemoved:
            self.finish_incomplete_lifecycle(job, "cancelled")
            raise
        except Exception as error:
            if self.queue.execution_only and self.queue.has_result(job):
                # The scheduler handles both issue and review publication failures.
                # Leave the lifecycle comment intact while retries are pending.
                raise
            if isinstance(error, (subprocess.TimeoutExpired, ConnectionLost)):
                self.finish_incomplete_lifecycle(job, "interrupted")
            elif not self.queue.execution(job["id"]).get("configuration", {}).get("error"):
                self.finish_incomplete_lifecycle(job, "failed")
            raise
        state = self.queue.db.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        if state in ("cancelled", "superseded"):
            self.finish_incomplete_lifecycle(job, state)
        elif state in ("done", "review", "waiting"):
            data = self.queue.execution(job["id"])
            if data.get("comment_id") and data.get("publication_state") not in ("done", "review", "waiting"):
                self.finish_incomplete_lifecycle(job, "superseded")

    def publication_failed(self, job: sqlite3.Row, error: Exception) -> None:
        if self.queue.state(job["id"]) != "running":
            return
        message = self.redactor.text(str(error) or type(error).__name__)
        previous = self.queue.execution(job["id"]).get("publication_retry", {})
        transient = transient_publication_error(error)
        retry = PublicationRetry.after_failure(previous, self.config, message, transient=transient, now=time.time())
        if retry.next_retry_at is None:
            reason = "attempt limit reached" if transient else "non-retryable error"
            LOGGER.error("Job=%s publication attempt %s/%s failed (%s): %s",
                         job["id"], retry.failed_attempts, retry.max_attempts, reason, message)
            if job["kind"] == "issue":
                self.finish_incomplete_lifecycle(job, "failed")
            self.queue.update(job, "failed", message, publication_retry=retry)
            return
        deadline = datetime.fromtimestamp(retry.next_retry_at, UTC).isoformat()
        LOGGER.warning("Job=%s publication attempt %s/%s failed; next retry at %s: %s",
                       job["id"], retry.failed_attempts, retry.max_attempts, deadline, message)
        self.queue.update(job, "queued", message, publication_retry=retry)

    def finish_incomplete_lifecycle(self, job: sqlite3.Row, state: str) -> None:
        data = self.queue.execution(job["id"])
        if not data.get("comment_id"):
            return
        saved = self.state / "runs" / str(job["id"]) / "result.json"
        if state == "failed" and saved.exists():
            label = "Execution completed; publication pending"
            state = "publication pending"
        elif state == "failed":
            label = "Execution failed"
        else:
            label = state.capitalize()
        try:
            if not self.repository_allowed(job["repo"]) or not self.confirm_issue_eligibility(job):
                raise RepositoryRemoved(job["repo"])
            self.verify_repository(job["repo"], refresh_agent=True)
            self.lifecycle(job, f"**{label}**\n\nJob {job['id']}\n\n" + statistics(data), state)
        except Exception:
            data = self.queue.execution(job["id"])
            data["publication_state"] = "update pending"
            self.queue.save_execution(job["id"], data)
            LOGGER.warning("Job=%s lifecycle update unavailable; local state retained", job["id"])

    def reject_configuration(self, job: sqlite3.Row, configuration: dict[str, Any], error: str) -> None:
        data = self.queue.execution(job["id"])
        configuration["error"] = error
        data["configuration"] = self.redactor.value(configuration)
        self.queue.save_execution(job["id"], data)
        directory = self.state / "runs" / str(job["id"])
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        log = directory / "codex.log"
        with log.open("a", encoding="utf-8") as output:
            log.chmod(0o600)
            output.write(self.redactor.text(f"Invalid job configuration: {error}\n"))
        self.queue.notify("job.log.changed", job["id"])
        lines = ["**Agent Worker Service: Invalid job configuration**", ""]
        for field, label in (("model", "Model"), ("reasoning_effort", "Reasoning effort")):
            entry = configuration[field]
            # JSON quotes and HTML escaping keep malformed label values inert.
            value = entry["requested"] or [entry["value"] or "Codex default"]
            lines.append(f"- {label}: {escape(json.dumps(self.redactor.value(value), ensure_ascii=True))}")
        lines.extend([f"- Error: {error}", "", "Adjust or remove the `model:` and/or `reasoning:` labels and write a new comment to trigger another execution."])
        self.verify_repository(job["repo"], refresh_agent=True)
        if self.lifecycle(job, "\n".join(lines), "failed", issue_marker(job, self.config.get("agent_id"), "failed")):
            self.queue.update(job, "failed", self.redactor.text(error))

    def execute_issue(self, job: sqlite3.Row) -> None:
        repo, number = job["repo"], job["issue"]
        started = time.monotonic()
        LOGGER.info("Starting job=%s issue=%s#%s: validating identity, assignment and protection", job["id"], repo, number)
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        metadata = self.verify_repository(repo, refresh_agent=True)
        user = self.authenticated_agent()
        context = self.refresh_issue(job)
        if context is None:
            return
        directory = self.state / "runs" / str(job["id"])
        saved_result = directory / "result.json"
        data = self.queue.execution(job["id"])
        if data.get("attempts") and data["attempts"][-1]["state"] == "completed":
            if not saved_result.is_file():
                raise RuntimeError("Completed execution result is missing; restore it before retrying")
            self.progress(unrestricted=data["attempts"][-1].get("unrestricted", False))
        configuration = data.get("configuration")
        if configuration is None and not saved_result.exists():
            issue = self.github.api(f"repos/{repo}/issues/{number}")
            if not eligible_issue(self.config, issue):
                self.queue.update(job, "cancelled")
                return
            configuration = resolve(issue["labels"], self.config)
            if self.redactor.value(configuration) != configuration:
                configuration["error"] = "Configuration contains a sensitive value"
            data["configuration"] = self.redactor.value(configuration)
            self.queue.save_execution(job["id"], data)
        # A retry of error publication must never launch Codex again.
        if configuration and configuration.get("error"):
            self.reject_configuration(job, configuration, configuration["error"])
            return
        branch, base = branch_name(number), metadata["default_branch"]
        if branch == base:
            raise RuntimeError("The workflow branch is the repository's default branch")
        path = self.checkout_path(repo, f"issue-{number}")
        self.progress(checkout=str(path))
        if not path.exists():
            if saved_result.exists():
                raise RuntimeError("Completed execution checkout is missing; restore it before retrying")
            self.require_disk_space()
            path.parent.mkdir(parents=True, exist_ok=True)
            LOGGER.info("Job=%s cloning repository=%s into %s", job["id"], repo, path)
            self.git("git", "clone", "--", f"https://github.com/{repo}.git", str(path))
            start = branch if self.git("git", "branch", "-r", "--list", f"origin/{branch}", cwd=path) else base
            self.git("git", "checkout", "-b", branch, f"origin/{start}", cwd=path)
        if self.git("git", "branch", "--show-current", cwd=path) != branch:
            raise RuntimeError(f"Unexpected branch in {path}; resolve manually")
        if not self.checkout_origin(repo, path):
            raise RuntimeError(f"Unexpected origin in {path}; resolve manually")
        saved = saved_result.exists()
        self.require_disk_space(recovery=saved)
        recovery_only = saved and self.disk_blocked()
        if not recovery_only:
            LOGGER.info("Job=%s synchronizing branch=%s checkout=%s", job["id"], branch, path)
            self.git("git", "fetch", "origin", cwd=path)
            # Reuse the exact local result on recovery. A newly advanced remote
            # branch must not silently replace the commit we intended to publish.
            if not saved and self.git("git", "branch", "-r", "--list", f"origin/{branch}", cwd=path):
                # Fast-forward only. Never reset a checkout or discard local work.
                self.git("git", "merge", "--ff-only", f"origin/{branch}", cwd=path)
            self.git("git", "config", "user.name", user["login"], cwd=path)
            self.git("git", "config", "user.email", f"{user['id']}+{user['login']}@users.noreply.github.com", cwd=path)
        telemetry = directory / "telemetry.json"
        data = self.queue.execution(job["id"])
        attempts = data.get("attempts", [])
        if attempts and attempts[-1]["state"] in ("running", "interrupted"):
            attempt = attempts[-1]
            attempt["state"] = "completed" if saved_result.exists() else "interrupted"
            merge_measurement(attempt, telemetry)
            self.queue.save_execution(job["id"], self.redactor.value(data))
        if saved_result.exists():
            LOGGER.info("Job=%s reusing completed Codex result from %s", job["id"], saved_result)
            result = self.redactor.value(json.loads(saved_result.read_text()))
            validate_result(result)
        else:
            assert configuration is not None
            if not self.confirm_issue_eligibility(job):
                return
            # Cloning and fetching may take time. Collect current manager
            # feedback immediately before launching the executor.
            context = self.refresh_issue(job)
            if context is None:
                return
            self.verify_repository(repo, refresh_agent=True)
            try:
                client = self.executor.client if isinstance(self.executor, LocalExecutor) else None
                validate(configuration, path, **({"client": client} if client else {}))
            except InvalidJobConfiguration as error:
                self.reject_configuration(job, configuration, str(error))
                return
            LOGGER.info("Job=%s starting Codex; output=%s", job["id"], directory / "codex.log")
            config = dict(self.config)
            for field in ("model", "reasoning_effort"):
                config[field] = configuration[field]["value"]
            data = self.queue.execution(job["id"])
            attempt = {"model": config.get("model") or "Codex default",
                       "reasoning_effort": config.get("reasoning_effort") or "Codex default",
                       "started_at": utc_now(), "state": "running", "usage_state": "unknown"}
            start_text = (f"🚧 **Working on it!**\n\n- Job: {job['id']}\n"
                          f"- Model: `{attempt['model']}`\n- Reasoning effort: `{attempt['reasoning_effort']}`\n"
                          f"- Started: {attempt['started_at']}")
            if any(previous["state"] == "interrupted" for previous in data.get("attempts", [])):
                start_text += "\n\nResuming after an interrupted execution attempt."
            if not self.lifecycle(job, start_text, "running"):
                return
            context = self.refresh_issue(job)
            if context is None:
                return
            self.require_disk_space()
            data = self.queue.execution(job["id"])
            telemetry.unlink(missing_ok=True)
            data.setdefault("attempts", []).append(attempt)
            config["execution_attempt"] = len(data["attempts"])
            self.queue.save_execution(job["id"], self.redactor.value(data))
            execution_started = time.monotonic()
            try:
                if not self.repository_allowed(repo) or (
                    self.queue.execution_only and self.queue.state(job["id"]) != "running"
                ):
                    raise RepositoryRemoved(repo)
                if self.unrestricted_allowed is not None:
                    config["repository_unrestricted"] = self.unrestricted_allowed(repo)
                attempt["unrestricted"] = config.get("repository_unrestricted", False)
                self.progress(phase="executing", model=attempt["model"], reasoning_effort=attempt["reasoning_effort"],
                              unrestricted=attempt["unrestricted"])
                result = self.redactor.value(self.executor.issue(path, context, directory, config))
                validate_result(result)
                atomic_json(saved_result, result)
                attempt["state"] = "completed"
                data["publication_state"] = "publication pending"
            except InvalidJobConfiguration as error:
                attempt["state"] = "failed"
                configuration["error"] = str(error)
                data["configuration"] = configuration
            except (subprocess.TimeoutExpired, ConnectionLost, ExecutionLimitActive):
                attempt["state"] = "interrupted"
                raise
            except Exception:
                attempt["state"] = "failed"
                raise
            finally:
                attempt.update(finished_at=utc_now(), duration_seconds=time.monotonic() - execution_started)
                merge_measurement(attempt, telemetry)
                self.queue.save_execution(job["id"], self.redactor.value(data))
            if configuration.get("error"):
                self.reject_configuration(job, configuration, configuration["error"])
                return
            LOGGER.info("Job=%s Codex finished: result=%s elapsed=%.1fs", job["id"], result["status"], time.monotonic() - started)
        self.progress(phase="publishing")
        with self.context_guard((repo, "issue", number)):
            self.publish_issue(job, result, path, branch, base, recovery_only=recovery_only, saved=saved)

    def publish_issue(self, job: sqlite3.Row, result: dict[str, Any], path: Path, branch: str, base: str,
                      *, recovery_only: bool = False, saved: bool = False) -> None:
        repo, number = job["repo"], job["issue"]
        # Revalidate assignment, PR lifecycle and protections after a long run.
        LOGGER.info("Job=%s rechecking assignment, feedback and branch protection before publication", job["id"])
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        self.verify_repository(repo, refresh_agent=True)
        latest = self.refresh_issue(job)
        if latest is None:
            return
        if result["status"] == "waiting":
            LOGGER.info("Job=%s needs clarification; posting question and waiting for @%s", job["id"], self.config["manager"])
            if self.reply(job, number, result["message"], "waiting", latest):
                self.queue.update(job, "waiting")
            return
        if self.git("git", "branch", "--show-current", cwd=path) != branch:
            raise RuntimeError("Codex changed branch; refusing publication")
        if (self.git("git", "remote", "get-url", "origin", cwd=path) != f"https://github.com/{repo}.git"
                or self.git("git", "remote", "get-url", "--push", "origin", cwd=path) != f"https://github.com/{repo}.git"):
            raise RuntimeError("Codex changed origin; refusing publication")
        changed = self.git("git", "diff", "--name-only", "--no-renames", f"origin/{base}", cwd=path).splitlines()
        changed += self.git("git", "ls-files", "--others", "--exclude-standard", cwd=path).splitlines()
        if any(name in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS") for name in changed):
            raise RuntimeError("Task changes CODEOWNERS; project manager must handle ownership changes")
        if self.git("git", "status", "--porcelain", cwd=path):
            if recovery_only:
                raise DiskSpaceUnavailable("Saved result needs a local commit before publication")
            LOGGER.info("Job=%s committing implementation on branch=%s", job["id"], branch)
            self.git("git", "add", "--all", cwd=path)
            self.git("git", "commit", "-m", result["title"], cwd=path)
        pull = latest["pull_request"]
        if self.git("git", "diff", "--name-only", f"origin/{base}...HEAD", cwd=path):
            if not self.confirm_issue_eligibility(job):
                return
            pushed = False
            if saved:
                # A push may have succeeded even if its response was lost.
                remote = self.git("git", "ls-remote", "--refs", "origin", f"refs/heads/{branch}", cwd=path)
                head = self.git("git", "rev-parse", "HEAD", cwd=path)
                pushed = remote == f"{head}\trefs/heads/{branch}"
            if not pushed:
                if recovery_only:
                    raise DiskSpaceUnavailable("Saved result needs a branch push before publication")
                LOGGER.info("Job=%s pushing branch=%s", job["id"], branch)
                with self.authorized_repository_operation(repo) as current_repository:
                    if branch == current_repository["default_branch"]:
                        raise RuntimeError("The workflow branch is the repository's default branch")
                    self.git("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=path)
            if not self.confirm_issue_eligibility(job):
                return
            created = not pull
            if created:
                LOGGER.info("Job=%s creating pull request against %s", job["id"], base)
                pull = self.write(
                    repo, f"repos/{repo}/pulls",
                    "POST",
                    {
                        "title": result["title"],
                        "head": branch,
                        "base": base,
                        "body": f"Closes #{number}\n\n{result['message']}\n\n" + issue_marker(job, self.config.get("agent_id"), "review"),
                    },
                )
                self.queue.remember_association(repo, latest["issue"], pull, job["fingerprint"])
            else:
                LOGGER.info("Job=%s updating existing pull request=%s", job["id"], pull["html_url"])
                existing_pull = self.github.api(f"repos/{repo}/pulls/{pull['number']}")
                marker = parse_issue_marker(existing_pull.get("body") or "")
                created = bool(marker and marker["fingerprint"] == job["fingerprint"] and marker["job_id"] == job["id"])
                if created:
                    pull = existing_pull
                elif not self.reply(job, pull["number"], result["message"], "review", latest):
                    return
            with self.queue.job_changes(job["id"]):
                self.queue.db.execute("UPDATE jobs SET context=? WHERE id=?", (
                    json.dumps(dict(latest, pull_request={key: pull.get(key) for key in ("number", "state", "html_url", "merged_at")})), job["id"]
                ))
            if not self.confirm_issue_eligibility(job):
                return
            LOGGER.info("Job=%s requesting review from @%s for %s", job["id"], self.config["manager"], pull["html_url"])
            current_pull = self.github.api(f"repos/{repo}/pulls/{pull['number']}")
            if self.config["manager"].lower() not in [user["login"].lower() for user in current_pull.get("requested_reviewers", [])]:
                self.write(repo, f"repos/{repo}/pulls/{pull['number']}/requested_reviewers", "POST", {"reviewers": [self.config["manager"]]})
            if self.reply(job, number, f"Ready for review: {pull['html_url']}\n\n{result['message']}", "review", dict(latest, pull_request=pull)):
                if created:
                    self.ensure_workflow_assignment(repo, pull)
                self.queue.update(job, "review")
        else:
            LOGGER.info("Job=%s has no code changes to publish; posting result to issue", job["id"])
            if self.reply(job, number, result["message"], "done", latest):
                self.queue.update(job, "done")

    def execute_review(self, job: sqlite3.Row) -> None:
        repo, number = job["repo"], job["issue"]
        task = json.loads(job["context"])
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        self.verify_repository(repo, refresh_agent=True)
        with self.context_guard((repo, "review", number)):
            reviews = self.github.items(f"repos/{repo}/pulls/{number}/reviews")
            if github_review.published(task, reviews, self.config["developer"]):
                LOGGER.info("Review job=%s already published; skipping duplicate", job["id"])
                self.queue.update(job, "reviewed")
                return
            pull = self.github.api(f"repos/{repo}/pulls/{number}")
            if self.refresh_review(job, pull) is None:
                return
        path = self.checkout_path(repo, f"review-pr-{number}")
        self.progress(checkout=str(path))
        directory = self.state / "runs" / str(job["id"])
        saved = directory / "review-result.json"
        attempts = self.queue.execution(job["id"]).get("attempts", [])
        if attempts and attempts[-1]["state"] == "completed" and not saved.is_file():
            raise RuntimeError("Completed review result is missing; restore it before retrying")
        if not path.exists():
            self.require_disk_space()
            path.parent.mkdir(parents=True, exist_ok=True)
            LOGGER.info("Review job=%s cloning repository=%s", job["id"], repo)
            self.git("git", "clone", "--", f"https://github.com/{repo}.git", str(path))
        if not self.checkout_origin(repo, path):
            raise RuntimeError("Review checkout has an unexpected origin")
        if self.git("git", "status", "--porcelain", cwd=path):
            raise RuntimeError(f"Review checkout contains modifications; resolve manually: {path}")
        ref = f"refs/remotes/origin/review-pr-{number}"
        self.require_disk_space(recovery=saved.exists())
        if saved.exists() and self.disk_blocked():
            if self.git("git", "rev-parse", "HEAD", cwd=path) != task["head_sha"]:
                raise DiskSpaceUnavailable("Saved review needs its original checkout")
        else:
            self.git("git", "fetch", "origin", f"+refs/pull/{number}/head:{ref}", task["base_sha"], cwd=path)
            if self.git("git", "rev-parse", ref, cwd=path) != task["head_sha"]:
                self.queue.update(job, "superseded")
                with self.queue.db:
                    self.queue.investigate(repo, number, "pull")
                return  # Collect the new head during the next targeted poll.
            self.git("git", "checkout", "--detach", task["head_sha"], cwd=path)
        files = self.github.items(f"repos/{repo}/pulls/{number}/files")
        if saved.exists():
            result = json.loads(saved.read_text())
            LOGGER.info("Review job=%s reusing completed review result", job["id"])
        else:
            self.require_disk_space()
            if not self.repository_allowed(repo):
                self.queue.update(job, "cancelled")
                return
            with self.context_guard((repo, "review", number)):
                pull = self.github.api(f"repos/{repo}/pulls/{number}")
                current = self.refresh_review(job, pull)
                if current is None:
                    return
            self.verify_repository(repo, refresh_agent=True)
            review_task = dict(current, existing_reviews=reviews, inline_comments=self.github.items(f"repos/{repo}/pulls/{number}/comments"))
            LOGGER.info("Review job=%s starting Codex: PR=%s#%s head=%s output=%s", job["id"], repo, number, task["head_sha"], directory / "codex.log")
            config = dict(self.config)
            configuration = resolve(pull.get("labels", []), config)
            data = self.queue.execution(job["id"])
            try:
                if self.redactor.value(configuration) != configuration:
                    raise InvalidJobConfiguration("Configuration contains a sensitive value")
                client = self.executor.client if isinstance(self.executor, LocalExecutor) else None
                validate(configuration, path, **({"client": client} if client else {}))
            except InvalidJobConfiguration as error:
                configuration["error"] = str(error)
                data["configuration"] = configuration
                self.queue.save_execution(job["id"], self.redactor.value(data))
                raise
            for field in ("model", "reasoning_effort"):
                config[field] = configuration[field]["value"]
            data["configuration"] = configuration
            attempt = {"model": config.get("model") or "Codex default",
                       "reasoning_effort": config.get("reasoning_effort") or "Codex default",
                       "started_at": utc_now(), "state": "running", "usage_state": "unknown"}
            self.require_disk_space()
            telemetry = directory / "telemetry.json"
            telemetry.unlink(missing_ok=True)
            data.setdefault("attempts", []).append(attempt)
            config["execution_attempt"] = len(data["attempts"])
            self.queue.save_execution(job["id"], self.redactor.value(data))
            execution_started = time.monotonic()
            try:
                if not self.repository_allowed(repo) or (
                    self.queue.execution_only and self.queue.state(job["id"]) != "running"
                ):
                    raise RepositoryRemoved(repo)
                self.progress(phase="executing", model=attempt["model"], reasoning_effort=attempt["reasoning_effort"])
                result = self.redactor.value(self.executor.review(path, review_task, directory, config))
                github_review.validate_result(result)
                atomic_json(saved, result)
                attempt["state"] = "completed"
                data["publication_state"] = "publication pending"
            except InvalidJobConfiguration as error:
                attempt["state"] = "failed"
                configuration["error"] = str(error)
                raise
            except (subprocess.TimeoutExpired, ConnectionLost, ExecutionLimitActive):
                attempt["state"] = "interrupted"
                raise
            except Exception:
                attempt["state"] = "failed"
                raise
            finally:
                attempt.update(finished_at=utc_now(), duration_seconds=time.monotonic() - execution_started)
                merge_measurement(attempt, telemetry)
                self.queue.save_execution(job["id"], self.redactor.value(data))
        self.progress(phase="publishing")
        if self.git("git", "status", "--porcelain", cwd=path) or self.git("git", "rev-parse", "HEAD", cwd=path) != task["head_sha"]:
            raise RuntimeError("Review changed the checkout; refusing publication")
        self.publish_review(job, task, result, files)

    def refresh_review(self, job: sqlite3.Row, pull: dict[str, Any]) -> dict[str, Any] | None:
        if self.queue.execution_only and self.queue.state(job["id"]) != "running":
            return None
        current = github_review.context(self.github, self.config, job["repo"], pull)
        if current is None:
            self.queue.update(job, "cancelled")
            return None
        if fingerprint(current) != job["fingerprint"]:
            self.queue.update(job, "superseded")
            self.queue.enqueue(current)
            return None
        return current

    @staticmethod
    def review_branch_resources(repo: str, pull: dict[str, Any]) -> set[ResourceLocation]:
        resources = set()
        for side in ("head", "base"):
            revision = pull.get(side) or {}
            issue = workflow_branch_issue(revision.get("ref") or "")
            remote = revision.get("repo") or {}
            branch_repo = remote.get("id") or remote.get("full_name") or (repo if side == "base" else None)
            if issue is not None and branch_repo:
                resources.add((branch_repo, "issue", issue))
        return resources

    def publish_review(self, job: sqlite3.Row, task: dict[str, Any], result: dict[str, Any],
                       files: list[dict[str, Any]]) -> None:
        repo, number = job["repo"], job["issue"]
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        self.verify_repository(repo, refresh_agent=True)
        with self.context_guard((repo, "review", number)):
            path = f"repos/{repo}/pulls/{number}"
            pull = self.github.api(path)
            branches = self.review_branch_resources(repo, pull)
            # Issue publication can move a reviewed head or base. Re-read the
            # PR under the same locks held by issue publishers.
            with self.context_guard(*branches):
                if branches:
                    pull = self.github.api(path)
                    if self.review_branch_resources(repo, pull) != branches:
                        self.queue.update(job, "queued")
                        return
                if self.refresh_review(job, pull) is not None:
                    self.submit_review(job, task, result, files)

    def submit_review(self, job: sqlite3.Row, task: dict[str, Any], result: dict[str, Any],
                      files: list[dict[str, Any]]) -> None:
        repo, number = job["repo"], job["issue"]
        summary, comments = github_review.publication(result, files)
        body = summary + f"\n\nReviewed commit `{task['head_sha']}`.\n\n" + github_review.marker(task)
        LOGGER.info("Review job=%s publishing COMMENT review for PR=%s#%s inline_findings=%s", job["id"], repo, number, len(comments))
        # A successful review may consume the review request even if the
        # response is lost. Persist a targeted marker check before publishing.
        with self.queue.db:
            self.queue.investigate(repo, number, "pull")
        self.write(repo, f"repos/{repo}/pulls/{number}/reviews", "POST", {"commit_id": task["head_sha"], "body": body, "comments": comments})
        self.queue.update(job, "reviewed")
        self.queue.resolve_investigation(repo, number, "pull")


class DiscoveryWorker(Discovery, WorkflowOperations):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.next_responsibility = 0.0
        self.reconciliation_repository: str | None = None
        self.reconciliation_operation: str | None = None
        self.notification_polled_at: float = self.queue.setting("notification_polled_at", 0.0)
        self.notification_minimum: int = self.queue.setting("notification_minimum", 0)
        self.phase = "idle"
        self.last_poll: float | None = self.queue.setting("last_poll")
        self.snapshot_lock = threading.Lock()
        self.snapshot: dict[str, Any] = {}

    def publish_status(self) -> None:
        now = time.time()
        monotonic = time.monotonic()
        next_responsibility = now + max(0, self.next_responsibility - monotonic)
        next_notification = max(now, self.notification_polled_at + self.notification_interval)
        next_poll = max(getattr(self.github, "retry_at", 0), min(next_responsibility, next_notification))
        with self.snapshot_lock:
            previous = self.snapshot
            self.snapshot = self.redactor.value({
                "errors": self.errors.copy(),
                "error_timestamps": self.error_timestamps.copy(),
                "last_poll": self.last_poll,
                "developer": self.config["developer"],
                "agent_id": self.config.get("agent_id"),
                "responsibility_interval": self.config["interval"],
                "notification_interval": self.notification_interval,
                "reconciliation_repository": self.reconciliation_repository,
                "reconciliation_operation": self.reconciliation_operation,
                "phase": self.phase,
                "repositories": list(self.config["repositories"]),
                "rate_limit": getattr(self.github, "rate_limits", None),
                "rate_limited_until": getattr(self.github, "retry_at", 0),
                "next_poll": next_poll if self.config["repositories"] else None,
                "next_responsibility": next_responsibility if self.config["repositories"] else None,
                "next_notification": next_notification if self.config["repositories"] else None,
                "effective_config": {key: self.config.get(key) for key in (
                    "interval", "notification_overlap", "agent_id", "model", "reasoning_effort", "max_concurrent_jobs",
                    "publication_max_attempts", "publication_retry_delay_seconds", "repository_discovery_interval",
                    "invitation_poll_interval", "invitation_manager_enabled", "auto_accept_enabled",
                )},
            })

        if self.snapshot != previous:
            self.queue.notify("worker.changed")
        if self.snapshot.get("effective_config") != previous.get("effective_config"):
            self.queue.notify("configuration.changed")



class Worker(DiscoveryWorker, JobExecution):
    """Synchronous workflow entry point for standalone discovery and execution."""

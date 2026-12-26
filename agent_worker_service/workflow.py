"""Serial GitHub workflow, independent of HTTP."""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .context import (
    branch_name, by_manager, collect_context, eligible_issue, fingerprint,
    issue_marker, latest_publication, parse_issue_marker, validate_poll_config,
)
from .executor import Executor, LocalExecutor
from .discovery import Discovery
from .git_operations import atomic_json, command
from .github_client import GitHub, RateLimitError
from .protection import authenticate, check_repository
from .queue import Queue
from .redaction import Redactor
from . import github_review

LOGGER = logging.getLogger("agent_worker_service.workflow")

class RepositoryRemoved(RuntimeError):
    """The repository approval was revoked during an operation."""


class Worker(Discovery):
    def __init__(
        self, config: dict[str, Any], github: GitHub, queue: Queue, *,
        state: Path | None = None, checkouts: Path | None = None,
        executor: Executor | None = None, credential_path: Path | None = None,
        redactor: Redactor | None = None,
        allowed: Callable[[str], bool] | None = None,
        mutation_guard: Callable[[str], Any] | None = None,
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
        self.authenticated = False
        self.next_responsibility = 0.0
        self.next_reconciliation = 0.0
        self.last_reconciliation: float | None = queue.setting("last_reconciliation")
        self.notification_polled_at: float = queue.setting("notification_polled_at", 0.0)
        self.notification_minimum: int = queue.setting("notification_minimum", 0)
        self.phase = "idle"
        self.errors: dict[str, str] = {}
        self.active: str | None = None
        self.active_job: int | None = None
        self.last_poll: float | None = queue.setting("last_poll")
        self.snapshot_lock = threading.Lock()
        self.snapshot: dict[str, Any] = {}

    def publish_status(self) -> None:
        now = time.time()
        monotonic = time.monotonic()
        next_responsibility = now + max(0, self.next_responsibility - monotonic)
        next_notification = max(now, self.notification_polled_at + self.notification_interval)
        next_reconciliation = now + max(0, self.next_reconciliation - monotonic)
        next_poll = max(getattr(self.github, "retry_at", 0), min(next_responsibility, next_notification, next_reconciliation))
        with self.snapshot_lock:
            previous = self.snapshot
            self.snapshot = self.redactor.value({
                "active": self.active,
                "active_job": self.active_job,
                "errors": self.errors.copy(),
                "last_poll": self.last_poll,
                "developer": self.config["developer"],
                "agent_id": self.config.get("agent_id"),
                "responsibility_interval": self.config["interval"],
                "notification_interval": self.notification_interval,
                "last_reconciliation": self.last_reconciliation,
                "phase": self.phase,
                "repositories": list(self.config["repositories"]),
                "rate_limit": getattr(self.github, "rate_limits", None),
                "rate_limited_until": getattr(self.github, "retry_at", 0),
                "next_poll": next_poll if self.config["repositories"] else None,
                "next_responsibility": next_responsibility if self.config["repositories"] else None,
                "next_notification": next_notification if self.config["repositories"] else None,
                "next_reconciliation": next_reconciliation if self.config["repositories"] else None,
                "effective_config": {key: self.config.get(key) for key in ("interval", "reconciliation_interval", "notification_overlap", "agent_id", "model", "reasoning_effort")},
            })

        if self.snapshot != previous:
            self.queue.notify("worker.changed")
        if self.snapshot.get("effective_config") != previous.get("effective_config"):
            self.queue.notify("configuration.changed")

    def repository_allowed(self, repo: str) -> bool:
        return repo in self.config["repositories"] and self.allowed(repo)

    def write(self, repo: str, path: str, method: str, body: dict | None = None) -> Any:
        with self.mutation_guard(repo):
            if not self.repository_allowed(repo):
                raise RepositoryRemoved(repo)
            return self.github.api(path, method, body)

    def git(self, *args: str, **kwargs: Any) -> str:
        if self.credential_path is not None:
            kwargs.update(credential_path=self.credential_path, redactor=self.redactor)
        return command(*args, **kwargs)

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
        try:
            context = self.current_context(job)
        except RateLimitError:
            raise
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            # Missing history is not evidence that a turn is unpublished.
            # Retain this job and retry the targeted investigation first.
            self.queue.update(job, "queued")
            with self.queue.db:
                self.queue.investigate(job["repo"], job["issue"], "issue")
            self.errors[job["repo"]] = str(error)
            LOGGER.warning("Issue=%s#%s context refresh failed; retained pending investigation", job["repo"], job["issue"])
            return None
        if context is None:
            self.queue.update(job, "cancelled")
            return None
        self.queue.enqueue(context)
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
        LOGGER.info("Posting workflow reply to %s#%s", repo, number)
        self.write(repo, f"repos/{repo}/issues/{number}/comments", "POST", {"body": text + "\n\n" + marker})
        return True

    def execute(self, job: sqlite3.Row) -> None:
        repo, number = job["repo"], job["issue"]
        started = time.monotonic()
        LOGGER.info("Starting job=%s issue=%s#%s: validating identity, assignment and protection", job["id"], repo, number)
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        user = authenticate(self.github, self.config)
        metadata = check_repository(self.github, repo)
        context = self.refresh_issue(job)
        if context is None:
            return
        branch, base = branch_name(number), metadata["default_branch"]
        path = self.checkouts / repo / f"issue-{number}"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            LOGGER.info("Job=%s cloning repository=%s into %s", job["id"], repo, path)
            self.git("git", "clone", "--", f"https://github.com/{repo}.git", str(path))
            start = branch if self.git("git", "branch", "-r", "--list", f"origin/{branch}", cwd=path) else base
            self.git("git", "checkout", "-b", branch, f"origin/{start}", cwd=path)
        if self.git("git", "branch", "--show-current", cwd=path) != branch:
            raise RuntimeError(f"Unexpected branch in {path}; resolve manually")
        remote = self.git("git", "remote", "get-url", "origin", cwd=path)
        if remote != f"https://github.com/{repo}.git":
            raise RuntimeError(f"Unexpected origin in {path}; resolve manually")
        LOGGER.info("Job=%s synchronizing branch=%s checkout=%s", job["id"], branch, path)
        self.git("git", "fetch", "origin", cwd=path)
        if self.git("git", "branch", "-r", "--list", f"origin/{branch}", cwd=path):
            # Fast-forward only. Never reset a checkout or discard local work.
            self.git("git", "merge", "--ff-only", f"origin/{branch}", cwd=path)
        self.git("git", "config", "user.name", user["login"], cwd=path)
        self.git("git", "config", "user.email", f"{user['id']}+{user['login']}@users.noreply.github.com", cwd=path)
        directory = self.state / "runs" / str(job["id"])
        saved_result = directory / "result.json"
        if saved_result.exists():
            LOGGER.info("Job=%s reusing completed Codex result from %s", job["id"], saved_result)
            result = json.loads(saved_result.read_text())
        else:
            if not self.confirm_issue_eligibility(job):
                return
            # Cloning and fetching may take time. Collect current manager
            # feedback immediately before launching the executor.
            context = self.refresh_issue(job)
            if context is None:
                return
            authenticate(self.github, self.config)
            check_repository(self.github, repo)
            LOGGER.info("Job=%s starting Codex; output=%s", job["id"], directory / "codex.log")
            result = self.executor.issue(path, context, directory, self.config)
            LOGGER.info("Job=%s Codex finished: result=%s elapsed=%.1fs", job["id"], result["status"], time.monotonic() - started)
            atomic_json(saved_result, result)
        # Revalidate assignment, PR lifecycle and protections after a long run.
        LOGGER.info("Job=%s rechecking assignment, feedback and branch protection before publication", job["id"])
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        authenticate(self.github, self.config)
        check_repository(self.github, repo)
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
            LOGGER.info("Job=%s committing implementation on branch=%s", job["id"], branch)
            self.git("git", "add", "--all", cwd=path)
            self.git("git", "commit", "-m", result["title"], cwd=path)
        pull = latest["pull_request"]
        if self.git("git", "diff", "--name-only", f"origin/{base}...HEAD", cwd=path):
            if not self.confirm_issue_eligibility(job):
                return
            LOGGER.info("Job=%s pushing branch=%s", job["id"], branch)
            with self.mutation_guard(repo):
                if not self.repository_allowed(repo):
                    raise RepositoryRemoved(repo)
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
                if not (marker and marker["fingerprint"] == job["fingerprint"] and marker["job_id"] == job["id"]) and not self.reply(job, pull["number"], result["message"], "review", latest):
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
                self.queue.update(job, "review")
                if created:
                    self.ensure_workflow_assignment(repo, pull)
        else:
            LOGGER.info("Job=%s has no code changes to publish; posting result to issue", job["id"])
            if self.reply(job, number, result["message"], "done", latest):
                self.queue.update(job, "done")

    def execute_review(self, job: sqlite3.Row) -> None:
        repo, number = job["repo"], job["issue"]
        task = json.loads(job["context"])
        marker = github_review.marker(task)
        authenticate(self.github, self.config)
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        check_repository(self.github, repo)
        reviews = self.github.items(f"repos/{repo}/pulls/{number}/reviews")
        if github_review.published(task, reviews, self.config["developer"]):
            LOGGER.info("Review job=%s already published; skipping duplicate", job["id"])
            self.queue.update(job, "reviewed")
            return
        current = github_review.context(self.github, self.config, repo, self.github.api(f"repos/{repo}/pulls/{number}"))
        if current is None:
            self.queue.update(job, "cancelled")
            return
        if fingerprint(current) != job["fingerprint"]:
            self.queue.update(job, "superseded")
            self.queue.enqueue(current)
            return
        path = self.checkouts / repo / f"review-pr-{number}"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            LOGGER.info("Review job=%s cloning repository=%s", job["id"], repo)
            self.git("git", "clone", "--", f"https://github.com/{repo}.git", str(path))
        if self.git("git", "remote", "get-url", "origin", cwd=path) != f"https://github.com/{repo}.git":
            raise RuntimeError("Review checkout has an unexpected origin")
        if self.git("git", "status", "--porcelain", cwd=path):
            raise RuntimeError(f"Review checkout contains modifications; resolve manually: {path}")
        ref = f"refs/remotes/origin/review-pr-{number}"
        self.git("git", "fetch", "origin", f"+refs/pull/{number}/head:{ref}", task["base_sha"], cwd=path)
        if self.git("git", "rev-parse", ref, cwd=path) != task["head_sha"]:
            self.queue.update(job, "superseded")
            with self.queue.db:
                self.queue.investigate(repo, number, "pull")
            return  # Collect the new head during the next targeted poll.
        self.git("git", "checkout", "--detach", task["head_sha"], cwd=path)
        directory = self.state / "runs" / str(job["id"])
        saved = directory / "review-result.json"
        files = self.github.items(f"repos/{repo}/pulls/{number}/files")
        if saved.exists():
            result = json.loads(saved.read_text())
            LOGGER.info("Review job=%s reusing completed review result", job["id"])
        else:
            if not self.repository_allowed(repo):
                self.queue.update(job, "cancelled")
                return
            current = github_review.context(self.github, self.config, repo, self.github.api(f"repos/{repo}/pulls/{number}"))
            if current is None:
                self.queue.update(job, "cancelled")
                return
            if fingerprint(current) != job["fingerprint"]:
                self.queue.update(job, "superseded")
                self.queue.enqueue(current)
                return
            authenticate(self.github, self.config)
            check_repository(self.github, repo)
            review_task = dict(task, existing_reviews=reviews, inline_comments=self.github.items(f"repos/{repo}/pulls/{number}/comments"))
            LOGGER.info("Review job=%s starting Codex: PR=%s#%s head=%s output=%s", job["id"], repo, number, task["head_sha"], directory / "codex.log")
            result = self.executor.review(path, review_task, directory, self.config)
            atomic_json(saved, result)
        if self.git("git", "status", "--porcelain", cwd=path) or self.git("git", "rev-parse", "HEAD", cwd=path) != task["head_sha"]:
            raise RuntimeError("Review changed the checkout; refusing publication")
        if not self.repository_allowed(repo):
            self.queue.update(job, "cancelled")
            return
        authenticate(self.github, self.config)
        check_repository(self.github, repo)
        latest = github_review.context(self.github, self.config, repo, self.github.api(f"repos/{repo}/pulls/{number}"))
        if latest is None:
            self.queue.update(job, "cancelled")
            return
        if fingerprint(latest) != job["fingerprint"]:
            self.queue.update(job, "superseded")
            self.queue.enqueue(latest)
            return
        summary, comments = github_review.publication(result, files)
        body = summary + f"\n\nReviewed commit `{task['head_sha']}`.\n\n" + marker
        LOGGER.info("Review job=%s publishing COMMENT review for PR=%s#%s inline_findings=%s", job["id"], repo, number, len(comments))
        self.write(repo, f"repos/{repo}/pulls/{number}/reviews", "POST", {"commit_id": task["head_sha"], "body": body, "comments": comments})
        self.queue.update(job, "reviewed")


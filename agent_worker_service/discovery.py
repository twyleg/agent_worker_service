"""Lightweight issue and notification discovery with durable investigations."""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from agent_worker_service import github_review
from agent_worker_service.changes import ignore_change
from agent_worker_service.context import collect_context, eligible_issue, fingerprint
from agent_worker_service.github_client import GitHubHTTPError, RateLimitError

LOGGER = logging.getLogger("agent_worker_service.workflow")


class Discovery:
    @property
    def notification_interval(self) -> int:
        return max(self.config["interval"], self.notification_minimum)

    def registered_repo(self, name: str) -> str | None:
        if not isinstance(name, str):
            raise ValueError("Invalid repository name in GitHub collection")
        return next((repo for repo in self.config["repositories"] if repo.lower() == name.lower() and self.repository_allowed(repo)), None)

    @staticmethod
    def assigned_resource(issue: dict[str, Any]) -> tuple[str, int, str, int]:
        number, timestamp, comments = issue["number"], issue["updated_at"], issue["comments"]
        if (
            type(number) is not int
            or number < 1
            or not isinstance(timestamp, str)
            or datetime.fromisoformat(timestamp).tzinfo is None
            or type(comments) is not int
            or comments < 0
            or issue["state"] not in ("open", "closed")
            or not isinstance(issue["labels"], list)
            or any(not isinstance(label.get("name") if isinstance(label, dict) else label, str) for label in issue["labels"])
            or not isinstance(issue["assignees"], list)
            or any(not isinstance(user, dict) or not isinstance(user.get("login"), str) for user in issue["assignees"])
            or ("pull_request" in issue and not isinstance(issue["pull_request"], dict))
        ):
            raise ValueError("Invalid assigned issue response")
        kind = "pull" if "pull_request" in issue else "issue"
        return kind, number, timestamp, comments

    @staticmethod
    def assigned_repository(issue: dict[str, Any]) -> str:
        repository = issue.get("repository")
        name = repository.get("full_name") if isinstance(repository, dict) else None
        if not name:
            url = issue.get("repository_url")
            if not isinstance(url, str):
                raise ValueError("Assigned issue response is missing its repository")
            match = re.search(r"/repos/([^/]+/[^/]+)$", urlsplit(url).path)
            name = match[1] if match else None
        if not isinstance(name, str) or not name:
            raise ValueError("Invalid repository in assigned issues")
        return name

    def discover_responsibilities(self, repository: str | None = None) -> None:
        started = time.monotonic()
        responsibilities: set[tuple[str, int]] = set()
        observations: dict[tuple[str, str, int], tuple[str, int]] = {}
        seen: set[tuple[str, str, int]] = set()
        if repository is None:
            issues = self.github.get_assigned_issues()
        else:
            issues = self.github.items(f"repos/{repository}/issues?state=open&assignee={self.config['developer']}")
        for issue in issues:
            name = self.assigned_repository(issue) if repository is None else repository
            repo = self.registered_repo(name)
            # Validate the entire feed before changing any persistent state.
            kind, number, timestamp, comments = self.assigned_resource(issue)
            identity = (name.lower(), kind, number)
            if identity in seen:
                raise ValueError("Duplicate resource in assigned issues")
            seen.add(identity)
            if repo and issue["state"] == "open" and self.config["developer"].lower() in [user["login"].lower() for user in issue["assignees"]]:
                observations[repo, kind, number] = (timestamp, comments)
                if kind == "issue" and eligible_issue(self.config, issue):
                    responsibilities.add((repo, number))
        # A recovering repository has no running slots. Its local rebuild
        # only needs to serialize the eligibility check with database writes.
        guard = self.eligibility_guard() if repository is None else nullcontext()
        with guard, self.queue.db:
            if repository is not None:
                self.queue.db.execute("BEGIN IMMEDIATE")
            if repository is not None and not self.repository_allowed(repository):
                raise RuntimeError(f"{repository}: repository is no longer monitored or accessible")
            recovering = self.queue.recovering_repositories()

            def in_scope(repo: str) -> bool:
                return repo == repository if repository is not None else repo not in recovering

            responsibilities = {key for key in responsibilities if in_scope(key[0])}
            observations = {key: value for key, value in observations.items() if in_scope(key[0])}
            previous = {key for key in self.queue.responsibilities() if in_scope(key[0])}
            added, removed = responsibilities - previous, previous - responsibilities
            baseline = {key: value for key, value in self.queue.observations().items() if in_scope(key[0])}
            changed = {key for key, value in observations.items() if baseline.get(key) != value}
            missing = baseline.keys() - observations.keys()
            missing_pulls = {key for key in missing if key[1] == "pull" and key[0] in self.config["repositories"]}
            self.queue.db.executemany("DELETE FROM observations WHERE repo=? AND kind=? AND number=?", sorted(missing))
            self.queue.db.executemany("REPLACE INTO observations VALUES (?, ?, ?, ?, ?)", [(*key, *observations[key]) for key in sorted(changed)])
            self.queue.db.executemany("DELETE FROM responsibilities WHERE repo=? AND issue=?", sorted(removed))
            self.queue.db.executemany("INSERT INTO responsibilities VALUES (?, ?)", sorted(added))
            for repo, number in added:
                self.queue.investigate(repo, number, "issue")
            for repo, kind, number in changed | missing_pulls:
                if kind == "pull" or (repo, number) in responsibilities:
                    self.queue.investigate(repo, number, kind)
            self.schedule_closure_checks(responsibilities, removed, in_scope, backfill=repository is None)
            cancelled = self.cancel_unassigned_jobs(repository)
            for repo, number in removed:
                self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind='issue'", (repo, number))
        if cancelled:
            self.queue.notify("jobs.changed")
        if changed or added or removed or missing:
            self.queue.notify("repositories.changed")
        LOGGER.info(
            "Responsibility discovery in %.3fs: eligible=%s newly_eligible=%s removed=%s changed_issues=%s changed_pulls=%s missing_pulls=%s cancelled_jobs=%s",
            time.monotonic() - started,
            len(responsibilities),
            len(added),
            len(removed),
            sum(kind == "issue" for _, kind, _ in changed),
            sum(kind == "pull" for _, kind, _ in changed),
            len(missing_pulls),
            cancelled,
        )

    def cancel_unassigned_jobs(self, repository: str | None) -> int:
        # Include pending jobs from databases created before responsibility tracking.
        unassigned = (
            "UPDATE jobs SET state='cancelled' WHERE kind='issue' "
            "AND NOT EXISTS (SELECT 1 FROM responsibilities WHERE responsibilities.repo=jobs.repo AND responsibilities.issue=jobs.issue)"
        )
        if repository is not None:
            return self.queue.db.execute(unassigned + " AND repo=? AND state='queued'", (repository,)).rowcount
        query = unassigned + " AND state NOT IN ('cancelled', 'superseded', 'done', 'reviewed')"
        if "original_names" in self.config:
            query += " AND repo IN (SELECT name FROM repositories WHERE state='ready' AND blacklisted=0 "
            query += "AND (recovery_status IS NULL OR recovery_status='completed'))"
        cancelled = self.queue.db.execute(query).rowcount
        if "original_names" not in self.config:
            for row in self.queue.db.execute("SELECT DISTINCT repo FROM jobs WHERE kind='review'").fetchall():
                if row[0] not in self.config["repositories"]:
                    cancelled += self.queue.db.execute(
                        "UPDATE jobs SET state='cancelled' WHERE repo=? AND kind='review' AND state NOT IN ('cancelled', 'superseded', 'done', 'reviewed')",
                        (row[0],),
                    ).rowcount
        return cancelled

    def schedule_closure_checks(self, responsibilities: set[tuple[str, int]], removed: set[tuple[str, int]],
                                in_scope: Callable[[str], bool], *, backfill: bool) -> None:
        # The open-only feed cannot distinguish closure from unassignment.
        # Keep the verification durable while revoking eligibility immediately.
        backfill = backfill and not self.queue.setting("closure_checks_initialized", False)
        for job in self.queue.summary():
            repo, number = job["repo"], job["issue"]
            if not in_scope(repo):
                continue
            resource = (repo, number)
            if job["kind"] != "issue" or resource in responsibilities or repo not in self.config["repositories"]:
                continue
            if job["state"] in ("queued", "running", "failed", "waiting", "review"):
                self.queue.investigate(repo, number, "closure")
            elif job["state"] == "cancelled":
                # Older databases may have cancelled a successfully published
                # review turn before recording the issue's closure.
                published_for_review = backfill and self.queue.execution(job["id"]).get("publication_state") == "review"
                if resource in removed or published_for_review:
                    self.queue.investigate(repo, number, "closure")
        if backfill:
            self.queue.set_setting("closure_checks_initialized", True)

    def discover_notifications(self) -> None:
        started = time.monotonic()
        now = time.time()
        if getattr(self.github, "retry_at", 0) > now:
            raise RateLimitError("GitHub API rate-limit cooldown is active")
        cursor = self.queue.setting("notification_cursor", self.queue.setting("notification_initial", now))
        since = datetime.fromtimestamp(cursor, timezone.utc) - timedelta(seconds=self.config["notification_overlap"])
        # Persist the attempt time as well as the server's interval so restarting
        # the worker cannot continually bypass the notification schedule.
        self.notification_polled_at = now
        with self.queue.db:
            self.queue.set_setting("notification_polled_at", now)
            if self.queue.setting("notification_initial") is None:
                self.queue.set_setting("notification_initial", cursor)
        try:
            notifications = self.github.get_updated_notifications(since.isoformat(timespec="seconds").replace("+00:00", "Z"))
        finally:
            self.notification_polled_at = max(now, getattr(self.github, "notification_polled_at", now))
            minimum = getattr(self.github, "notification_interval", None)
            if minimum is not None:
                self.notification_minimum = minimum
            with self.queue.db:
                self.queue.set_setting("notification_polled_at", self.notification_polled_at)
                self.queue.set_setting("notification_minimum", self.notification_minimum)
        # Recording the cursor, thread versions, and all required investigations
        # together makes a crash before or during context collection recoverable.
        changed = relevant = 0
        responsibilities = self.queue.responsibilities()

        def updated_at(notification: dict[str, Any]) -> str:
            updated = datetime.fromisoformat(notification["updated_at"])
            if updated.tzinfo is None:
                raise ValueError("GitHub notification timestamp must include its timezone")
            return updated.astimezone(timezone.utc).isoformat(timespec="microseconds")

        with self.queue.db:
            recovering = self.queue.recovering_repositories()
            for notification in sorted(notifications, key=updated_at):
                thread = str(notification["id"])
                updated = updated_at(notification)
                subject = notification["subject"]
                if not isinstance(subject, dict):
                    raise ValueError("Invalid GitHub notification subject")
                comment_url = subject.get("latest_comment_url")
                version = [comment_url, notification.get("reason"), subject.get("type"), subject.get("url")]
                old = self.queue.db.execute("SELECT updated, seen_versions FROM notifications WHERE thread=?", (thread,)).fetchone()
                if old and old[0] > updated:
                    continue
                seen_versions = json.loads(old[1]) if old and old[0] == updated else []
                if version in seen_versions:
                    continue
                seen_versions.append(version)
                self.queue.db.execute("REPLACE INTO notifications VALUES (?, ?, ?, ?)", (thread, updated, comment_url, json.dumps(seen_versions)))
                changed += 1
                repo = self.registered_repo(notification["repository"]["full_name"])
                if not repo or subject["type"] not in ("Issue", "PullRequest"):
                    continue
                # Recovery reads current contexts for the whole repository.
                # The discovery thread cannot consume notifications during its scan.
                if repo in recovering:
                    continue
                # The API subject URL includes the resource number, not the thread ID.
                match = re.search(r"/(issues|pulls)/(\d+)$", subject.get("url") or "")
                if match is None:
                    continue
                number = int(match[2])
                if subject["type"] == "Issue":
                    if (repo, number) not in responsibilities:
                        continue
                    self.queue.investigate(repo, number, "issue")
                else:
                    self.queue.investigate(repo, number, "pull")
                relevant += 1
            self.queue.set_setting("notification_cursor", max(cursor, now))
        if relevant:
            self.queue.notify("repositories.changed")
        LOGGER.info(
            "Notification discovery in %.3fs: changed=%s relevant=%s effective_interval=%ss",
            time.monotonic() - started,
            changed,
            relevant,
            self.notification_interval,
        )

    def investigate_closure(self, repo: str, number: int, log: Callable[[str], None]) -> None:
        try:
            issue = self.github.api(f"repos/{repo}/issues/{number}")
        except GitHubHTTPError as error:
            if error.status not in (404, 410):
                raise
            # A deleted or inaccessible issue provides no evidence of completion.
            message = f"Closure investigation #{number}: issue unavailable (HTTP {error.status})"
            log(message)
            LOGGER.info("Repository=%s %s", repo, message)
            return
        if issue["state"] != "closed" or issue.get("state_reason") not in (None, "completed"):
            return
        # Only the current turn reflects the issue's disposition. Earlier
        # cancelled or superseded turns remain part of the execution history.
        with self.context_guard((repo, "issue", number)), self.authorized_repository_operation(repo):
            job = self.queue.db.execute(
                "SELECT * FROM jobs WHERE repo=? AND issue=? AND kind='issue' ORDER BY id DESC LIMIT 1",
                (repo, number),
            ).fetchone()
            if job and job["state"] == "cancelled":
                self.queue.update(job, "done")

    def investigate_issue(self, repo: str, number: int, reconcile: bool = False) -> bool:
        if not self.repository_allowed(repo):
            self.queue.cancel(repo, number, "issue")
            return False
        issue = self.github.api(f"repos/{repo}/issues/{number}")
        if not eligible_issue(self.config, issue):
            self.queue.cancel(repo, number, "issue")
            return False
        context = collect_context(self.github, self.config, repo, issue, self.queue, reconcile)
        pull = context["pull_request"]
        if pull and pull["state"] == "closed":
            self.queue.cancel(repo, number, "issue", "done" if pull["merged_at"] else "cancelled")
            return False
        return self.queue.enqueue(context)

    def investigate_issue_once(self, repo: str, number: int, collected: dict[tuple[str, int], bool], reconcile: bool = False) -> bool:
        key = (repo, number)
        if key in collected:
            if not collected[key]:
                raise RuntimeError(f"{repo}#{number}: context collection failed earlier in this poll")
            return False
        collected[key] = False
        with self.context_guard((repo, "issue", number)):
            queued = self.investigate_issue(repo, number, reconcile)
            self.queue.resolve_investigation(repo, number, "issue")
        collected[key] = True
        return queued

    def investigate_pull(self, repo: str, pull: dict[str, Any], collected: dict[tuple[str, int], bool]) -> int:
        number = pull["number"]
        issue = self.queue.associated_issue(repo, number)
        actual = self.workflow_issue(repo, pull)
        responsibilities = self.queue.responsibilities()
        queued = 0
        # Resolve stale associations as well as PRs created before the upgrade.
        if issue is not None and issue != actual and (repo, issue) in responsibilities:
            queued += self.investigate_issue_once(repo, issue, collected, reconcile=True)
        if actual is not None:
            self.queue.cancel(repo, number, "review")
            if (repo, actual) in responsibilities:
                queued += self.investigate_issue_once(repo, actual, collected, reconcile=self.queue.associated_pull(repo, actual) != number)
            return queued
        task = github_review.context(self.github, self.config, repo, pull)
        if task is not None:
            reviews = self.github.items(f"repos/{repo}/pulls/{number}/reviews")
            if github_review.published(task, reviews, self.config["developer"]):
                task["publication"] = {"state": "reviewed", "fingerprint": fingerprint(task)}
            return queued + self.queue.enqueue(task)
        # GitHub can consume the review request before a successful response
        # reaches us. Recover the marker before cancelling the local turn.
        jobs = self.queue.db.execute(
            "SELECT * FROM jobs WHERE repo=? AND issue=? AND kind='review' "
            "AND state IN ('queued','running','failed') ORDER BY id DESC", (repo, number)
        ).fetchall()
        if jobs:
            reviews = self.github.items(f"repos/{repo}/pulls/{number}/reviews")
            for job in jobs:
                if github_review.published(json.loads(job["context"]), reviews, self.config["developer"]):
                    self.queue.update(job, "reviewed")
        self.queue.cancel(repo, number, "review")
        return queued

    def collect_pull(self, repo: str, number: int,
                     collected: dict[tuple[str, int], bool], *, stale: bool = False) -> tuple[int, dict[str, Any]]:
        with self.context_guard((repo, "review", number)):
            try:
                pull = self.github.api(f"repos/{repo}/pulls/{number}")
            except GitHubHTTPError as error:
                # This only handles a missing PR. A failed read of publication
                # history on an existing PR leaves its investigation pending.
                if not stale or error.status not in (404, 410):
                    raise
                self.queue.cancel(repo, number, "review")
                self.queue.resolve_investigation(repo, number, "pull")
                return 0, {}
            queued = self.investigate_pull(repo, pull, collected)
            self.queue.resolve_investigation(repo, number, "pull")
        return queued, pull

    def verify_for_discovery(self, repo: str, checked: set[str], *, refresh_agent: bool = False) -> None:
        if repo in checked:
            return
        try:
            self.verify_repository(repo, refresh_agent=refresh_agent)
        except RateLimitError:
            raise
        except (RuntimeError, OSError, ValueError, KeyError, TypeError):
            self.verification_blockers.add(repo)
            raise
        self.verification_blockers.discard(repo)
        checked.add(repo)

    def collect_pending(self, collected: dict[tuple[str, int], bool], checked: set[str], processed_pulls: set[tuple[str, int]], reconcile: bool = False, repository: str | None = None, log: Callable[[str], None] = ignore_change) -> int:
        started = time.monotonic()
        before = len(collected)
        pull_count = queued = 0
        self.phase = "targeted context" if not reconcile else "reconciliation"
        # Resolve PR changes first so a recovered association is available to
        # an issue target for the same resource in this cycle.
        targets = list(self.queue.db.execute("SELECT * FROM investigations WHERE (? IS NULL OR repo=?) ORDER BY kind DESC, repo, number", (repository, repository)))
        if targets:
            self.publish_status()
        responsibilities = self.queue.responsibilities()
        recovering = self.queue.recovering_repositories() if repository is None else set()
        log(f"Pending investigations: {len(targets)}")
        for repo, number, kind in targets:
            if repo in recovering:
                continue
            key = (repo, kind, number)
            log(f"Investigating {kind} #{number}")
            if repo not in self.config["repositories"] or (kind == "issue" and (repo, number) not in responsibilities):
                self.queue.resolve_investigation(repo, number, kind)
                log(f"Removed obsolete investigation for {kind} #{number}")
                continue
            if not self.repository_allowed(repo):
                log(f"Skipping {kind} #{number}: repository access unavailable")
                continue  # Approved, but machine access is temporarily blocked.
            if kind == "closure":
                try:
                    if (repo, number) not in responsibilities:
                        self.investigate_closure(repo, number, log)
                    self.queue.resolve_investigation(repo, number, kind)
                    log(f"Closure investigation #{number} resolved")
                except RateLimitError:
                    raise
                except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                    self.investigation_errors[key] = str(error)
                    log(f"Closure investigation #{number} deferred for retry: {error}")
                    # A failed history check must not block work on other issues.
                    LOGGER.warning("Issue=%s#%s closure verification failed; will retry: %s", repo, number, error)
                continue
            if kind == "pull" and (repo, number) in processed_pulls:
                log(f"Pull request #{number} already investigated this poll")
                continue  # A failed pull target remains pending until the next poll.
            try:
                self.verify_for_discovery(repo, checked)
                before_queued = queued
                if kind == "issue":
                    queued += self.investigate_issue_once(repo, number, collected, reconcile)
                else:
                    processed_pulls.add((repo, number))
                    pull_count += 1
                    new_jobs, _ = self.collect_pull(repo, number, collected)
                    queued += new_jobs
                if not self.queue.has_blocking_investigations(repo):
                    self.clear_error(repo)
                log(f"{kind.capitalize()} #{number} resolved: {queued - before_queued} newly queued jobs")
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.record_error(repo, str(error))
                self.investigation_errors[key] = str(error)
                log(f"{kind.capitalize()} #{number} investigation failed: {error}")
                LOGGER.error("Repository=%s %s=%s investigation failed: %s", repo, kind, number, error)
                if reconcile and isinstance(error, OSError):
                    raise
        LOGGER.info(
            "%s in %.3fs: collections=%s newly_queued=%s pull_investigations=%s",
            self.phase,
            time.monotonic() - started,
            len(collected) - before,
            queued,
            pull_count,
        )
        return queued

    def reconcile(self, repo: str, collected: dict[tuple[str, int], bool] | None = None,
                  checked: set[str] | None = None, processed_pulls: set[tuple[str, int]] | None = None,
                  *, rebuild: bool = False, log: Callable[[str], None] = ignore_change) -> int:
        if not self.repository_allowed(repo):
            raise RuntimeError(f"{repo}: repository is not monitored or accessible")
        if getattr(self.github, "retry_at", 0) > time.time():
            raise RateLimitError("GitHub API rate-limit cooldown is active")
        collected = {} if collected is None else collected
        checked = set() if checked is None else checked
        processed_pulls = set() if processed_pulls is None else processed_pulls
        # A failed targeted investigation from this cycle must be retried
        # rather than mistaken for a successful part of the manual scan.
        collected = {key: success for key, success in collected.items() if success}
        processed_pulls = processed_pulls - {
            (row["repo"], row["number"])
            for row in self.queue.db.execute("SELECT repo, number FROM investigations WHERE repo=? AND kind='pull'", (repo,))
        }
        self.phase = "reconciliation"
        self.reconciliation_repository = repo
        self.reconciliation_operation = "Verify repository and investigate issues"
        self.publish_status()
        try:
            log("Verify repository and investigate issues")
            self.verify_for_discovery(repo, checked, refresh_agent=rebuild)
            log("Repository verified")
            if rebuild:
                log("Refresh repository assignments")
                self.discover_responsibilities(repo)
            responsibilities = {key for key in self.queue.responsibilities() if key[0] == repo}
            pending_issues = responsibilities - collected.keys()
            log(f"Eligible issues: {len(responsibilities)} ({len(responsibilities) - len(pending_issues)} already investigated this poll)")
            with self.queue.db:
                for resource, issue in sorted(pending_issues):
                    self.queue.investigate(resource, issue, "issue")
            queued = self.collect_pending(collected, checked, processed_pulls, reconcile=True, repository=repo, log=log)
            self.reconciliation_operation = "Scan open pull requests"
            self.publish_status()
            if not self.repository_allowed(repo):
                raise RuntimeError(f"{repo}: repository is no longer monitored or accessible")
            log("Scan open pull requests")
            pulls = self.github.items(f"repos/{repo}/pulls?state=open")
            log(f"Found {len(pulls)} open pull requests")
            open_numbers = {pull["number"] for pull in pulls if pull["state"] == "open"}
            for pull in pulls:
                if not self.repository_allowed(repo):
                    raise RuntimeError(f"{repo}: repository is no longer monitored or accessible")
                number = pull["number"]
                log(f"Checking pull request #{number}")
                if (repo, number) not in processed_pulls:
                    processed_pulls.add((repo, number))
                    new_jobs, pull = self.reconcile_pull(repo, number, collected)
                    queued += new_jobs
                    log(f"Pull request #{number} resolved: {new_jobs} newly queued jobs")
                else:
                    log(f"Pull request #{number} already investigated this poll")
                actual = self.workflow_issue(repo, pull)
                if not rebuild and actual is not None and (repo, actual) in self.queue.responsibilities():
                    log(f"Checking workflow assignment for PR #{number} (issue #{actual})")
                    with self.context_guard((repo, "issue", actual)):
                        self.ensure_workflow_assignment(repo, pull, strict=True)
                    log(f"Workflow assignment check completed for PR #{number}")
                    if getattr(self.github, "retry_at", 0) > time.time():
                        raise RateLimitError("GitHub API rate-limit cooldown is active")
            log("Checking stale review jobs and pending investigations")
            queued += self.reconcile_stale_reviews(repo, open_numbers, collected, log)
            # The complete open-PR scan plus successful investigations of
            # all eligible issues can resolve an inaccessible/closed PR
            # target. A failed issue collection or a still-open PR leaves
            # its target pending for the next poll.
            if all(collected.get(key) for key in self.queue.responsibilities() if key[0] == repo):
                observed = self.queue.observations()
                with self.queue.db:
                    for target in self.queue.db.execute("SELECT number FROM investigations WHERE repo=? AND kind='pull'", (repo,)).fetchall():
                        if target[0] not in open_numbers and (repo, "pull", target[0]) not in observed:
                            self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind='pull'", (repo, target[0]))
            if not self.repository_allowed(repo):
                raise RuntimeError(f"{repo}: repository is no longer monitored or accessible")
            if self.queue.has_blocking_investigations(repo):
                raise RuntimeError(self.errors.get(repo, "Pending investigations could not be resolved"))
            self.clear_error(repo)
            if self.queue.db.execute("SELECT 1 FROM investigations WHERE repo=?", (repo,)).fetchone():
                log(f"Reconciliation scan complete with closure checks pending; {queued} newly queued jobs")
            else:
                log(f"All pending investigations resolved; {queued} newly queued jobs")
            LOGGER.info("Repository reconciliation %s: newly_queued=%s", repo, queued)
            return queued
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            if not isinstance(error, RateLimitError):
                self.record_error(repo, str(error))
                if repo in self.verification_blockers:
                    LOGGER.error("Repository=%s reconciliation poll failed; work blocked: %s", repo, error)
                else:
                    LOGGER.error("Repository=%s reconciliation poll failed: %s", repo, error)
            raise
        finally:
            self.phase = "idle"
            self.reconciliation_repository = None
            self.reconciliation_operation = None
            self.publish_status()

    def reconcile_stale_reviews(self, repo: str, open_numbers: set[int],
                                collected: dict[tuple[str, int], bool], log: Callable[[str], None]) -> int:
        queued = 0
        for job in self.queue.summary():
            number = job["issue"]
            if (job["repo"] != repo or job["kind"] != "review" or number in open_numbers
                    or job["state"] not in ("queued", "running", "failed")):
                continue
            # The PR could have reopened since the listing. Use its current
            # state and let the normal investigation recover any review marker.
            new_jobs, _ = self.reconcile_pull(repo, number, collected, stale=True)
            queued += new_jobs
            log(f"Checked cancellation of review jobs for non-open PR #{number}")
        return queued

    def reconcile_pull(self, repo: str, number: int, collected: dict[tuple[str, int], bool],
                       *, stale: bool = False) -> tuple[int, dict[str, Any]]:
        with self.queue.db:
            self.queue.investigate(repo, number, "pull")
        try:
            return self.collect_pull(repo, number, collected, stale=stale)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            self.investigation_errors[repo, "pull", number] = str(error)
            raise

    def poll(self, manual: bool = False) -> tuple[dict[tuple[str, int], bool], set[str], set[tuple[str, int]]]:
        started = time.monotonic()
        if getattr(self.github, "retry_at", 0) > time.time():
            raise RateLimitError("GitHub API rate-limit cooldown is active")
        self.phase = "lightweight polling"
        LOGGER.info(
            "Poll started: developer=@%s repositories=%s agent=%s",
            self.config["developer"],
            len(self.config["repositories"]),
            f"assigned_agent:{self.config['agent_id']}" if self.config.get("agent_id") is not None else "default",
        )
        LOGGER.info("Accessible repositories being polled: %s", ", ".join(self.config["repositories"]) or "none")
        if not self.config["repositories"]:
            LOGGER.warning(
                "No eligible repositories in the current inventory"
            )
        self.authenticated_agent()
        self.publish_status()
        requests = getattr(self.github, "discovery_requests", 0)
        conditional = getattr(self.github, "not_modified", 0)
        if manual or started >= self.next_responsibility:
            self.next_responsibility = started + self.config["interval"]
            try:
                self.discover_responsibilities()
                self.clear_error("responsibility")
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.record_error("responsibility", str(error))
                LOGGER.error("Responsibility discovery failed: %s", error)
        if time.time() >= self.notification_polled_at + self.notification_interval:
            try:
                self.discover_notifications()
                self.clear_error("notifications")
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.record_error("notifications", str(error))
                LOGGER.error("Notification discovery failed: %s", error)
        collected: dict[tuple[str, int], bool] = {}
        checked: set[str] = set()
        processed_pulls: set[tuple[str, int]] = set()
        queued = self.collect_pending(collected, checked, processed_pulls)
        counts = {state: sum(job["state"] == state for job in self.queue.summary()) for state in ("queued", "waiting", "review", "failed")}
        LOGGER.info(
            "Poll completed in %.3fs: queued=%s waiting=%s review=%s failed=%s newly_queued=%s discovery_requests=%s conditional_304=%s",
            time.monotonic() - started,
            counts["queued"],
            counts["waiting"],
            counts["review"],
            counts["failed"],
            queued,
            getattr(self.github, "discovery_requests", 0) - requests,
            getattr(self.github, "not_modified", 0) - conditional,
        )
        budget = getattr(self.github, "rate_limits", None)
        if budget:
            LOGGER.info("GitHub API budget: %s/%s requests remaining; reset_epoch=%s", budget["remaining"], budget["limit"], budget["reset"])
        self.last_poll = time.time()
        with self.queue.db:
            self.queue.set_setting("last_poll", self.last_poll)
        self.phase = "idle"
        self.publish_status()
        return collected, checked, processed_pulls

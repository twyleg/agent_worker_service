"""Lightweight issue and notification discovery with durable investigations."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from agent_worker_service import github_review
from agent_worker_service.context import collect_context, eligible_issue, is_workflow_pull
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.protection import authenticate

LOGGER = logging.getLogger("agent_worker_service.workflow")


class Discovery:
    @property
    def notification_interval(self) -> int:
        return max(self.config["interval"], self.notification_minimum)

    def registered_repo(self, name: str) -> str | None:
        if not isinstance(name, str):
            raise ValueError("Invalid repository name in GitHub collection")
        return next((repo for repo in self.config["repositories"] if repo.lower() == name.lower() and self.repository_allowed(repo)), None)

    def discover_responsibilities(self) -> None:
        started = time.monotonic()
        responsibilities: set[tuple[str, int]] = set()
        observations: dict[tuple[str, str, int], tuple[str, int]] = {}
        seen: set[tuple[str, str, int]] = set()
        for issue in self.github.get_assigned_issues():
            repository = issue.get("repository")
            name = repository.get("full_name") if isinstance(repository, dict) else None
            if not name:
                # The issue representation also identifies its repository by URL.
                url = issue.get("repository_url")
                if not isinstance(url, str):
                    raise ValueError("Assigned issue response is missing its repository")
                match = re.search(r"/repos/([^/]+/[^/]+)$", urlsplit(url).path)
                name = match[1] if match else None
            if not isinstance(name, str) or not name:
                raise ValueError("Invalid repository in assigned issues")
            repo = self.registered_repo(name)
            # Validate the entire feed before changing any persistent state.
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
            identity = (name.lower(), kind, number)
            if identity in seen:
                raise ValueError("Duplicate resource in assigned issues")
            seen.add(identity)
            if repo and issue["state"] == "open" and self.config["developer"].lower() in [user["login"].lower() for user in issue["assignees"]]:
                key = (repo, kind, number)
                observations[key] = (timestamp, comments)
                if kind == "issue" and eligible_issue(self.config, issue):
                    responsibilities.add((repo, number))
        previous = self.queue.responsibilities()
        added, removed = responsibilities - previous, previous - responsibilities
        baseline = self.queue.observations()
        changed = {key for key, value in observations.items() if baseline.get(key) != value}
        missing = baseline.keys() - observations.keys()
        missing_pulls = {key for key in missing if key[1] == "pull" and key[0] in self.config["repositories"]}
        with self.queue.db:
            self.queue.db.executemany("DELETE FROM observations WHERE repo=? AND kind=? AND number=?", sorted(missing))
            self.queue.db.executemany("REPLACE INTO observations VALUES (?, ?, ?, ?, ?)", [(*key, *observations[key]) for key in sorted(changed)])
            self.queue.db.executemany("DELETE FROM responsibilities WHERE repo=? AND issue=?", sorted(removed))
            self.queue.db.executemany("INSERT INTO responsibilities VALUES (?, ?)", sorted(added))
            for repo, number in added:
                self.queue.investigate(repo, number, "issue")
            for repo, kind, number in changed | missing_pulls:
                if kind == "pull" or (repo, number) in responsibilities:
                    self.queue.investigate(repo, number, kind)
            self.schedule_closure_checks(responsibilities, removed)
            # Include pending jobs from databases created before responsibility tracking.
            cancelled = self.queue.db.execute(
                "UPDATE jobs SET state='cancelled' WHERE kind='issue' AND state NOT IN ('cancelled', 'superseded', 'done', 'reviewed') "
                "AND NOT EXISTS (SELECT 1 FROM responsibilities WHERE responsibilities.repo=jobs.repo AND responsibilities.issue=jobs.issue)"
                + (" AND repo IN (SELECT name FROM repositories WHERE state='ready' AND blacklisted=0)" if "original_names" in self.config else "")
            ).rowcount
            for row in self.queue.db.execute("SELECT DISTINCT repo FROM jobs WHERE kind='review'").fetchall():
                if row[0] not in self.config["repositories"] and "original_names" not in self.config:
                    cancelled += self.queue.db.execute(
                        "UPDATE jobs SET state='cancelled' WHERE repo=? AND kind='review' AND state NOT IN ('cancelled', 'superseded', 'done', 'reviewed')",
                        (row[0],),
                    ).rowcount
            for repo, number in removed:
                self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind='issue'", (repo, number))
        if cancelled:
            self.queue.notify("jobs.changed")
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

    def schedule_closure_checks(self, responsibilities: set[tuple[str, int]], removed: set[tuple[str, int]]) -> None:
        # The open-only feed cannot distinguish closure from unassignment.
        # Keep the verification durable while revoking eligibility immediately.
        backfill = not self.queue.setting("closure_checks_initialized", False)
        for job in self.queue.summary():
            repo, number = job["repo"], job["issue"]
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
        LOGGER.info(
            "Notification discovery in %.3fs: changed=%s relevant=%s effective_interval=%ss",
            time.monotonic() - started,
            changed,
            relevant,
            self.notification_interval,
        )

    def investigate_closure(self, repo: str, number: int) -> None:
        try:
            issue = self.github.api(f"repos/{repo}/issues/{number}")
        except RuntimeError as error:
            if "HTTP 404" not in str(error):
                raise
            # A deleted or inaccessible issue provides no evidence of completion.
            return
        if issue["state"] != "closed" or issue.get("state_reason") not in (None, "completed"):
            return
        # Only the current turn reflects the issue's disposition. Earlier
        # cancelled or superseded turns remain part of the execution history.
        with self.mutation_guard(repo):
            if not self.repository_allowed(repo):
                return
            job = self.queue.db.execute(
                "SELECT * FROM jobs WHERE repo=? AND issue=? AND kind='issue' ORDER BY id DESC LIMIT 1",
                (repo, number),
            ).fetchone()
            if job and job["state"] == "cancelled":
                self.queue.update(job, "done")

    def enqueue_discovered(self, context: dict[str, Any]) -> bool:
        queued = self.queue.enqueue(context)
        if queued:
            self.reconciliation.queued(context["repository"])
        return queued

    def investigate_issue(self, repo: str, number: int, reconcile: bool = False) -> bool:
        if not self.repository_allowed(repo):
            self.queue.cancel(repo, number, "issue")
            return False
        issue = self.github.api(f"repos/{repo}/issues/{number}")
        if not eligible_issue(self.config, issue):
            self.queue.cancel(repo, number, "issue")
            return False
        self.reconciliation.operation(repo, "Collecting issue context")
        context = collect_context(self.github, self.config, repo, issue, self.queue, reconcile)
        pull = context["pull_request"]
        if pull and pull["state"] == "closed":
            self.queue.cancel(repo, number, "issue", "done" if pull["merged_at"] else "cancelled")
            return False
        return self.enqueue_discovered(context)

    def workflow_issue(self, repo: str, pull: dict[str, Any]) -> int | None:
        head = pull.get("head") or {}
        branch = re.fullmatch(r"agent-worker/issue-(\d+)", head.get("ref", ""))
        if branch and is_workflow_pull(self.config, repo, pull, int(branch[1])):
            return int(branch[1])
        return None

    def ensure_workflow_assignment(self, repo: str, pull: dict[str, Any]) -> None:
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
            self.reconciliation.error(repo, str(error), unresolved=True)
            LOGGER.warning("Workflow PR %s#%s assignment failed; will retry during reconciliation: %s", repo, number, error)

    def investigate_issue_once(self, repo: str, number: int, collected: dict[tuple[str, int], bool], reconcile: bool = False) -> bool:
        key = (repo, number)
        if key in collected:
            if not collected[key]:
                raise RuntimeError(f"{repo}#{number}: context collection failed earlier in this poll")
            return False
        collected[key] = False
        queued = self.investigate_issue(repo, number, reconcile)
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
        if task is None:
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
        return queued + self.enqueue_discovered(task)

    def collect_pending(self, collected: dict[tuple[str, int], bool], checked: set[str], processed_pulls: set[tuple[str, int]], reconcile: bool = False) -> int:
        started = time.monotonic()
        before = len(collected)
        pull_count = queued = 0
        self.phase = "targeted context" if not reconcile else "reconciliation"
        # Resolve PR changes first so a recovered association is available to
        # an issue target for the same resource in this cycle.
        targets = list(self.queue.db.execute("SELECT * FROM investigations ORDER BY kind DESC, repo, number"))
        if targets:
            self.publish_status()
        responsibilities = self.queue.responsibilities()
        for repo, number, kind in targets:
            if repo not in self.config["repositories"] or (kind == "issue" and (repo, number) not in responsibilities):
                with self.queue.db:
                    self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind=?", (repo, number, kind))
                continue
            if reconcile and not self.reconciliation.includes(repo):
                continue
            if not self.repository_allowed(repo):
                continue  # Approved, but machine access is temporarily blocked.
            if reconcile:
                self.reconciliation.operation(repo, f"Investigating {kind}")
            if kind == "closure":
                try:
                    if (repo, number) not in responsibilities:
                        self.investigate_closure(repo, number)
                    with self.queue.db:
                        self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind=?", (repo, number, kind))
                except RateLimitError:
                    raise
                except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                    # A failed history check must not block work on other issues.
                    self.reconciliation.error(repo, str(error), unresolved=True)
                    LOGGER.warning("Issue=%s#%s closure verification failed; will retry: %s", repo, number, error)
                continue
            if kind == "pull" and (repo, number) in processed_pulls:
                continue  # A failed pull target remains pending until the next poll.
            try:
                if repo not in checked:
                    self.verify_repository(repo)
                    checked.add(repo)
                if kind == "issue":
                    queued += self.investigate_issue_once(repo, number, collected, reconcile)
                else:
                    processed_pulls.add((repo, number))
                    pull_count += 1
                    pull = self.github.api(f"repos/{repo}/pulls/{number}")
                    queued += self.investigate_pull(repo, pull, collected)
                with self.queue.db:
                    self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind=?", (repo, number, kind))
                if not self.queue.db.execute("SELECT 1 FROM investigations WHERE repo=?", (repo,)).fetchone():
                    self.errors.pop(repo, None)
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.errors[repo] = str(error)
                self.reconciliation.error(repo, str(error))
                LOGGER.error("Repository=%s context poll failed; work blocked: %s", repo, error)
        LOGGER.info(
            "%s in %.3fs: collections=%s newly_queued=%s pull_investigations=%s",
            self.phase,
            time.monotonic() - started,
            len(collected) - before,
            queued,
            pull_count,
        )
        return queued

    def reconcile(self, collected: dict[tuple[str, int], bool], checked: set[str], processed_pulls: set[tuple[str, int]],
                  *, started_at: float | None = None, baseline: tuple[int, int] | None = None) -> int:
        if self.reconciliation.running():
            return self.finish_reconciliation(collected, checked, processed_pulls)
        with self.reconciliation.attempt(list(self.config["repositories"]), started_at=started_at, baseline=baseline):
            self.reconciliation_started()
            return self.finish_reconciliation(collected, checked, processed_pulls)

    def finish_reconciliation(self, collected: dict[tuple[str, int], bool],
                              checked: set[str], processed_pulls: set[tuple[str, int]]) -> int:
        started = time.monotonic()
        before = len(collected)
        queued = self.reconcile_repositories(self.reconciliation.repositories(), collected, checked, processed_pulls)
        counts = self.reconciliation.snapshot()["repositories"]
        state = "completed_with_errors" if counts["failed"] or counts["skipped"] else "completed"
        successful_at = time.time() if state == "completed" and not self.errors.get("responsibility") else None
        self.reconciliation.finish(state, successful_at=successful_at)
        if successful_at is not None:
            self.last_reconciliation = successful_at
        LOGGER.info(
            "Full reconciliation in %.3fs: newly_queued=%s last_success=%s collections=%s",
            time.monotonic() - started, queued, self.last_reconciliation, len(collected) - before,
        )
        return queued

    def reconcile_repositories(self, repositories: list[str], collected: dict[tuple[str, int], bool],
                               checked: set[str], processed_pulls: set[tuple[str, int]]) -> int:
        self.phase = "reconciliation"
        self.publish_status()
        with self.queue.db:
            for repo, issue in self.queue.responsibilities() - collected.keys():
                self.queue.investigate(repo, issue, "issue")
        queued = self.collect_pending(collected, checked, processed_pulls, reconcile=True)
        for repo in repositories:
            if not self.repository_allowed(repo):
                self.reconciliation.complete_repository(repo, "skipped", "Repository unavailable or approval revoked")
                continue
            self.reconciliation.operation(repo, "Checking repository access")
            try:
                if repo not in checked:
                    self.verify_repository(repo)
                    checked.add(repo)
                self.reconciliation.operation(repo, "Listing open pull requests")
                pulls = self.github.items(f"repos/{repo}/pulls?state=open")
                open_numbers = {pull["number"] for pull in pulls if pull["state"] == "open"}
                for pull in pulls:
                    number = pull["number"]
                    if (repo, number) not in processed_pulls:
                        # Make failed reconciliation targets recoverable too.
                        with self.queue.db:
                            self.queue.investigate(repo, number, "pull")
                        processed_pulls.add((repo, number))
                        self.reconciliation.operation(repo, "Collecting pull request context")
                        queued += self.investigate_pull(repo, pull, collected)
                        with self.queue.db:
                            self.queue.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind='pull'", (repo, number))
                    actual = self.workflow_issue(repo, pull)
                    if actual is not None and (repo, actual) in self.queue.responsibilities():
                        self.reconciliation.operation(repo, "Checking workflow assignment")
                        self.ensure_workflow_assignment(repo, pull)
                        if getattr(self.github, "retry_at", 0) > time.time():
                            raise RateLimitError("GitHub API rate-limit cooldown is active")
                self.reconciliation.operation(repo, "Resolving stale investigations")
                for job in self.queue.summary():
                    if job["repo"] == repo and job["kind"] == "review" and job["issue"] not in open_numbers:
                        self.queue.cancel(repo, job["issue"], "review")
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
                if not self.queue.db.execute("SELECT 1 FROM investigations WHERE repo=?", (repo,)).fetchone():
                    self.errors.pop(repo, None)
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.errors[repo] = str(error)
                LOGGER.error("Repository=%s reconciliation poll failed; work blocked: %s", repo, error)
            if repo in self.errors:
                self.reconciliation.error(repo, self.errors[repo])
            if not self.repository_allowed(repo):
                self.reconciliation.complete_repository(repo, "skipped", "Repository approval revoked")
            else:
                self.reconciliation.complete_repository(repo, "failed" if repo in self.errors else "completed")
        self.next_reconciliation = time.monotonic() + self.config["reconciliation_interval"]
        return queued

    def poll(self, manual: bool = False, full: bool = False) -> None:
        if not full:
            self.poll_cycle(manual, full=False)
            return
        with self.reconciliation.attempt(list(self.config["repositories"])):
            self.reconciliation_started()
            self.poll_cycle(manual=True, full=True)
            if self.reconciliation.running():
                # Responsibility discovery must succeed before a full scan.
                self.reconciliation.operation(None, "Responsibility discovery failed")
                self.reconciliation.finish("failed", self.errors["responsibility"])

    def poll_cycle(self, manual: bool, full: bool) -> None:
        started = time.monotonic()
        started_at = time.time()
        baseline = self.reconciliation.counters()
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
        if not self.authenticated:
            self.reconciliation.operation(None, "Authenticating with GitHub")
            authenticate(self.github, self.config)
            self.authenticated = True
        self.publish_status()
        requests = getattr(self.github, "discovery_requests", 0)
        conditional = getattr(self.github, "not_modified", 0)
        if manual or started >= self.next_responsibility:
            self.next_responsibility = started + self.config["interval"]
            try:
                self.reconciliation.operation(None, "Discovering assigned issues")
                self.discover_responsibilities()
                self.errors.pop("responsibility", None)
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.errors["responsibility"] = str(error)
                LOGGER.error("Responsibility discovery failed: %s", error)
        if time.time() >= self.notification_polled_at + self.notification_interval:
            try:
                self.reconciliation.operation(None, "Discovering notifications")
                self.discover_notifications()
                self.errors.pop("notifications", None)
            except RateLimitError:
                raise
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
                self.errors["notifications"] = str(error)
                LOGGER.error("Notification discovery failed: %s", error)
        collected: dict[tuple[str, int], bool] = {}
        checked: set[str] = set()
        processed_pulls: set[tuple[str, int]] = set()
        # A requested full scan collects all pending targets itself, so their
        # jobs and diagnostics belong to that run. Ordinary polls keep the
        # targeted-first scheduling optimization.
        queued = 0
        if not full or self.errors.get("responsibility"):
            queued = self.collect_pending(collected, checked, processed_pulls)
        # Give newly discovered jobs a chance to execute before unrelated scans.
        if (full or (not queued and started >= self.next_reconciliation)) and not self.errors.get("responsibility"):
            queued += self.reconcile(collected, checked, processed_pulls, started_at=started_at, baseline=baseline)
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


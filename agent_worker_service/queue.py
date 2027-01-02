"""Persistent workflow queue and discovery state."""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.context import fingerprint
from agent_worker_service.execution_stats import merge_measurement
from agent_worker_service.publication_retry import PublicationRetry
from agent_worker_service.redaction import Redactor

LOGGER = logging.getLogger("agent_worker_service.workflow")

ResourceKey = tuple[int, str, int]


def resource_key(job: sqlite3.Row) -> ResourceKey:
    return job["github_id"], job["kind"], job["issue"]


class Queue:
    def __init__(self, path: Path, notify: Notify = ignore_change, *, initialize: bool = True,
                 execution_only: bool = False) -> None:
        self.notify = notify
        self.enforce_inventory = False
        self.execution_only = execution_only
        if initialize:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = path
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        if not initialize:
            return
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, fingerprint TEXT, "
            "context TEXT, state TEXT, error TEXT DEFAULT '', kind TEXT NOT NULL DEFAULT 'issue')"
        )
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
        if "kind" not in columns:
            self.db.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'issue'")
        # A manager can delete feedback and return to an earlier fingerprint.
        # Preserve historical job IDs while allowing a new turn for that change.
        if any(row["unique"] for row in self.db.execute("PRAGMA index_list(jobs)")):
            self.db.commit()
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("ALTER TABLE jobs RENAME TO previous_jobs")
                self.db.execute(
                    "CREATE TABLE jobs (id INTEGER PRIMARY KEY, repo TEXT, issue INTEGER, fingerprint TEXT, "
                    "context TEXT, state TEXT, error TEXT DEFAULT '', kind TEXT NOT NULL DEFAULT 'issue')"
                )
                self.db.execute(
                    "INSERT INTO jobs(id, repo, issue, fingerprint, context, state, error, kind) "
                    "SELECT id, repo, issue, fingerprint, context, state, error, kind FROM previous_jobs"
                )
                self.db.execute("DROP TABLE previous_jobs")
        if "execution" not in {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}:
            self.db.execute("ALTER TABLE jobs ADD COLUMN execution TEXT DEFAULT NULL")
        self.db.executescript(
            """
            CREATE INDEX IF NOT EXISTS jobs_resource ON jobs(repo, issue, kind, id);
            CREATE TABLE IF NOT EXISTS responsibilities (repo TEXT, issue INTEGER, PRIMARY KEY(repo, issue));
            CREATE TABLE IF NOT EXISTS observations (repo TEXT, kind TEXT, number INTEGER, updated_at TEXT, comments INTEGER,
                PRIMARY KEY(repo, kind, number));
            CREATE TABLE IF NOT EXISTS investigations (repo TEXT, number INTEGER, kind TEXT, PRIMARY KEY(repo, number, kind));
            CREATE TABLE IF NOT EXISTS notifications (thread TEXT PRIMARY KEY, updated TEXT, comment_url TEXT, seen_versions TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS polling_state (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS associations (repo TEXT, issue INTEGER, pull INTEGER, issue_id TEXT, pull_id TEXT,
                fingerprint TEXT, PRIMARY KEY(repo, issue));
            CREATE INDEX IF NOT EXISTS associations_pull ON associations(repo, pull);
        """
        )
        self.db.commit()

    @contextlib.contextmanager
    def job_changes(self, job_id: int | None = None) -> Iterator[None]:
        """Publish invalidations only after a job-writing transaction commits."""
        before = self.db.total_changes
        with self.db:
            yield
        if self.db.total_changes != before:
            self.notify("jobs.changed", job_id)

    def execution(self, job_id: int) -> dict[str, Any]:
        row = self.db.execute("SELECT execution FROM jobs WHERE id=?", (job_id,)).fetchone()
        return json.loads(row[0]) if row[0] else {}

    def save_execution(self, job_id: int, data: dict[str, Any]) -> None:
        with self.job_changes(job_id):
            self.db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(data), job_id))

    def recover_running(self, redactor: Redactor | None = None) -> int:
        with self.job_changes():
            for row in self.db.execute(
                "SELECT id, kind, state, execution FROM jobs WHERE execution IS NOT NULL "
                "AND json_extract(execution, '$.attempts[#-1].state')='running'"
            ).fetchall():
                data = json.loads(row["execution"])
                attempts = data.get("attempts", [])
                if attempts and attempts[-1]["state"] == "running":
                    attempt = attempts[-1]
                    directory = self.path.parent / "runs" / str(row["id"])
                    result_name = "review-result.json" if row["kind"] == "review" else "result.json"
                    attempt["state"] = "completed" if (directory / result_name).exists() else "interrupted"
                    merge_measurement(attempt, directory / "telemetry.json")
                    if row["state"] == "running":
                        data["publication_state"] = "interrupted" if attempt["state"] == "interrupted" else "publication pending"
                data = (redactor or Redactor()).value(data)
                self.db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(data), row["id"]))
            return self.db.execute("UPDATE jobs SET state='queued' WHERE state='running'").rowcount

    def setting(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM polling_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.db.execute("REPLACE INTO polling_state VALUES (?, ?)", (key, json.dumps(value)))

    def responsibilities(self) -> set[tuple[str, int]]:
        return {(row[0], row[1]) for row in self.db.execute("SELECT repo, issue FROM responsibilities")}

    def observations(self) -> dict[tuple[str, str, int], tuple[str, int]]:
        return {(row[0], row[1], row[2]): (row[3], row[4]) for row in self.db.execute("SELECT * FROM observations")}

    def investigate(self, repo: str, number: int, kind: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO investigations VALUES (?, ?, ?)", (repo, number, kind))

    def resolve_investigation(self, repo: str, number: int, kind: str) -> None:
        with self.job_changes():
            self.db.execute("DELETE FROM investigations WHERE repo=? AND number=? AND kind=?", (repo, number, kind))

    def associated_pull(self, repo: str, issue: int) -> int | None:
        row = self.db.execute("SELECT pull FROM associations WHERE repo=? AND issue=?", (repo, issue)).fetchone()
        return row[0] if row else None

    def associated_issue(self, repo: str, pull: int) -> int | None:
        row = self.db.execute("SELECT issue FROM associations WHERE repo=? AND pull=?", (repo, pull)).fetchone()
        return row[0] if row else None

    def remember_association(self, repo: str, issue: dict[str, Any], pull: dict[str, Any] | None, digest: str) -> None:
        previous = self.associated_pull(repo, issue["number"])
        with self.db:
            self.db.execute(
                "INSERT INTO associations VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(repo, issue) DO UPDATE SET "
                "pull=excluded.pull, issue_id=COALESCE(excluded.issue_id, associations.issue_id), pull_id=excluded.pull_id, fingerprint=excluded.fingerprint",
                (repo, issue["number"], pull["number"] if pull else None, issue.get("id"), pull.get("id") if pull else None, digest),
            )

        if previous != (pull["number"] if pull else None):
            self.notify("jobs.changed")

    def cancel(self, repo: str, number: int, kind: str, state: str = "cancelled") -> None:
        with self.job_changes():
            self.db.execute(
                "UPDATE jobs SET state=? WHERE repo=? AND issue=? AND kind=? AND state NOT IN ('superseded', 'cancelled', 'reviewed', 'done')",
                (state, repo, number, kind),
            )

    def enqueue(self, context: dict[str, Any], *, expected_job: int | None = None) -> bool:
        repo, issue, digest = context["repository"], context["issue"]["number"], fingerprint(context)
        with self.job_changes():
            self.db.execute("BEGIN IMMEDIATE")
            if self.enforce_inventory:
                if not self.db.execute("SELECT 1 FROM repositories WHERE name=? AND state='ready' AND blacklisted=0", (repo,)).fetchone():
                    return False
            if context.get("kind") == "review":
                for completed in self.db.execute("SELECT context FROM jobs WHERE repo=? AND issue=? AND kind='review' AND state='reviewed'", (repo, issue)):
                    previous = json.loads(completed["context"])
                    if previous["request_id"] == context["request_id"] and previous["head_sha"] == context["head_sha"]:
                        return False  # Moving the base alone does not request another review.
            kind = context.get("kind", "issue")
            exists = self.db.execute(
                "SELECT id, state, fingerprint, context FROM jobs WHERE repo=? AND issue=? AND kind=? ORDER BY id DESC LIMIT 1", (repo, issue, kind)
            ).fetchone()
            if expected_job is not None and (not exists or exists["id"] != expected_job or exists["state"] != "running"):
                return False
            previous = json.loads(exists["context"]) if exists else {}
            publication = context.get("publication") if kind == "issue" else None
            same_context = exists and exists["fingerprint"] == digest
            if publication and publication["fingerprint"] == digest:
                state = publication["state"]
                self.db.execute(
                    "UPDATE jobs SET state='superseded' WHERE repo=? AND issue=? AND kind=? AND state IN ('queued', 'running')",
                    (repo, issue, kind),
                )
                if same_context and exists["state"] == state and previous.get("publication") == publication:
                    return False
                if same_context:
                    data = self.execution(exists["id"])
                    error = data.get("configuration", {}).get("error", "Invalid job configuration") if state == "failed" else ""
                    self.db.execute("UPDATE jobs SET state=?, error=?, context=? WHERE id=?", (state, error, json.dumps(context), exists["id"]))
                    if data.get("comment_id") and data["comment_id"] == publication.get("comment_id"):
                        data["publication_state"] = state
                        self.db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(data), exists["id"]))
                else:
                    self.db.execute(
                        "INSERT INTO jobs(repo, issue, fingerprint, context, state, kind, error) VALUES(?,?,?,?,?,?,?)",
                        (repo, issue, digest, json.dumps(context), state, kind,
                         "Invalid job configuration" if state == "failed" else ""),
                    )
                LOGGER.info("Recovered published issue=%s#%s marker_version=%s state=%s", repo, issue, publication["version"], state)
                return False
            # A different final reply can have been published on another worker
            # since this instance last saw the issue. Even if feedback returns
            # to our old digest, the latest publication is the comparison point.
            changed_publication = publication and publication != previous.get("publication")
            if same_context and exists["state"] in ("queued", "running") and previous.get("publication") != publication:
                # The pending job already processes the current fingerprint.
                # Retain its local result and refresh the publication baseline.
                self.db.execute("UPDATE jobs SET context=? WHERE id=?", (json.dumps(context), exists["id"]))
                return False
            if same_context and changed_publication and "publication" not in previous and exists["state"] == "failed":
                # A failed job from before the upgrade is still eligible for
                # its original saved-result retry.
                self.db.execute("UPDATE jobs SET context=? WHERE id=?", (json.dumps(context), exists["id"]))
                return False
            if same_context and not changed_publication:
                if exists["state"] in ("cancelled", "superseded"):
                    if (previous.get("publication") or {}).get("fingerprint") != digest:
                        self.db.execute("UPDATE jobs SET state='queued', error='', context=? WHERE id=?", (json.dumps(context), exists["id"]))
                        LOGGER.info("Requeued job=%s issue=%s#%s after reassignment/reopening", exists["id"], repo, issue)
                        return True
                else:
                    return False
            self.db.execute(
                "UPDATE jobs SET state='superseded' WHERE repo=? AND issue=? AND kind=? AND state IN ('queued', 'running')",
                (repo, issue, kind),
            )
            inserted = self.db.execute(
                "INSERT INTO jobs(repo, issue, fingerprint, context, state, kind) VALUES(?,?,?,?, 'queued', ?)",
                (repo, issue, digest, json.dumps(context), context.get("kind", "issue")),
            )
            LOGGER.info(
                "Queued job=%s %s=%s#%s kind=%s: %s",
                inserted.lastrowid,
                "PR" if kind == "review" else "issue",
                repo,
                issue,
                kind,
                "new review request or changed commits" if kind == "review" else "new issue or updated manager feedback",
            )
            return True

    retry_deadline = "json_extract(jobs.execution, '$.publication_retry.next_retry_at')"

    def next_publication_retry(self, after: float) -> float | None:
        return self.db.execute(
            f"SELECT MIN({self.retry_deadline}) FROM jobs WHERE state='queued' AND {self.retry_deadline}>?",
            (after,),
        ).fetchone()[0]

    def next(self, blocked: set[str] | None = None, *, execution_available: bool = True) -> sqlite3.Row | None:
        for row in self.db.execute(
            f"SELECT * FROM jobs WHERE state='queued' AND COALESCE({self.retry_deadline}, 0)<=? ORDER BY id",
            (time.time(),),
        ):
            if row["repo"] in (blocked or set()):
                continue
            if execution_available:
                return row
            # A saved result is already past execution and can be published
            # independently of the Codex connection.
            if self.has_result(row):
                return row
        return None

    def has_result(self, job: sqlite3.Row) -> bool:
        directory = self.path.parent / "runs" / str(job["id"])
        name = "review-result.json" if job["kind"] == "review" else "result.json"
        return (directory / name).is_file()

    # Closure checks only verify history. Responsibility discovery separately
    # revokes work on an issue before scheduling its closure check.
    blocking_investigations = "SELECT 1 FROM investigations WHERE kind!='closure'"

    def has_blocking_investigations(self, repo: str) -> bool:
        return self.db.execute(self.blocking_investigations + " AND repo=?", (repo,)).fetchone() is not None

    scheduling_query = f"""SELECT jobs.*, repositories.github_id, repositories.generation, repositories.checkout_namespace,
        {retry_deadline} AS publication_retry_at,
        CASE
            WHEN repositories.github_id IS NULL OR repositories.state!='ready' OR repositories.blacklisted!=0
                THEN 'Repository monitoring or access is unavailable'
            WHEN EXISTS (SELECT 1 FROM jobs running
                WHERE running.repo=repositories.name AND running.issue=jobs.issue
                    AND running.kind=jobs.kind AND running.state='running')
                THEN 'Another job owns this resource'
            WHEN EXISTS ({blocking_investigations} AND investigations.repo=jobs.repo AND (
                (jobs.kind='review' AND investigations.kind='pull' AND investigations.number=jobs.issue)
                OR (jobs.kind='issue' AND investigations.kind='issue' AND investigations.number=jobs.issue)
                OR (jobs.kind='issue' AND investigations.kind='pull' AND investigations.number=(
                    SELECT pull FROM associations WHERE repo=jobs.repo AND issue=jobs.issue
                ))
            ))
                THEN 'Waiting for issue or pull request investigations'
        END AS database_blocker
        FROM jobs LEFT JOIN repositories ON repositories.name=jobs.repo
        WHERE jobs.state='queued'"""

    def claim_blocker(self, job: sqlite3.Row, generations: dict[str, str], blocked: set[str],
                      occupied: set[ResourceKey], execution_blocker: str | None, *,
                      cleaning: Collection[ResourceKey] = (), recovery_available: bool = True,
                      recovery_requires_checkout: Callable[[sqlite3.Row], bool] | None = None) -> str | None:
        if resource_key(job) in cleaning:
            return "Waiting for checkout garbage collection"
        if resource_key(job) in occupied:
            return "Another job owns this resource"
        if job["database_blocker"]:
            return job["database_blocker"]
        if job["publication_retry_at"] and job["publication_retry_at"] > time.time():
            return "Waiting to retry publication"
        if generations.get(job["repo"]) != job["generation"]:
            return "Waiting for refreshed repository admission"
        if job["repo"] in blocked:
            return "Repository discovery failed"
        if execution_blocker:
            if not recovery_available or not self.has_result(job):
                return execution_blocker
            if recovery_requires_checkout is not None and not recovery_requires_checkout(job):
                return execution_blocker
        return None

    def scheduling_reasons(self, job_ids: list[int], generations: dict[str, str], blocked: set[str],
                           occupied: set[ResourceKey], *, slots_full: bool,
                           execution_blocker: str | None, cleaning: Collection[ResourceKey] = (),
                           recovery_available: bool = True,
                           recovery_requires_checkout: Callable[[sqlite3.Row], bool] | None = None) -> dict[int, str]:
        placeholders = ", ".join("?" for _ in job_ids)
        rows = self.db.execute(self.scheduling_query + f" AND jobs.id IN ({placeholders})", job_ids)
        reasons = {}
        for job in rows:
            reason = self.claim_blocker(
                job, generations, blocked, occupied, execution_blocker, cleaning=cleaning,
                recovery_available=recovery_available, recovery_requires_checkout=recovery_requires_checkout,
            )
            if reason is None:
                reason = "All execution slots are occupied" if slots_full else "Waiting for the scheduler"
            reasons[job["id"]] = reason
        return reasons

    def claim(self, generations: dict[str, str], blocked: set[str], occupied: set[ResourceKey], *,
              execution_available: bool, cleaning: Collection[ResourceKey] = (),
              recovery_available: bool = True,
              recovery_requires_checkout: Callable[[sqlite3.Row], bool] | None = None) -> sqlite3.Row | None:
        execution_blocker = None if execution_available else "Waiting for Codex availability"
        with self.job_changes():
            self.db.execute("BEGIN IMMEDIATE")
            # Inventory keeps a single canonical name for each GitHub ID and
            # defers moving its job history while a resource is reserved.
            candidates = self.db.execute(self.scheduling_query + " ORDER BY jobs.id")
            for job in candidates:
                if self.claim_blocker(
                    job, generations, blocked, occupied, execution_blocker, cleaning=cleaning,
                    recovery_available=recovery_available, recovery_requires_checkout=recovery_requires_checkout,
                ):
                    continue
                self.db.execute("UPDATE jobs SET state='running', error='' WHERE id=?", (job["id"],))
                return job
        return None

    def state(self, job_id: int) -> str:
        return self.db.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def update(self, job: sqlite3.Row | dict[str, Any], state: str, error: str = "", *,
               publication_retry: PublicationRetry | None = None) -> None:
        with self.job_changes(job["id"]):
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.state(job["id"])
            if self.execution_only and previous != "running":
                return  # Discovery may have revoked this execution while Codex was running.
            if publication_retry is not None:
                # Persist the budget and deadline in the same transaction as the state transition.
                data = self.execution(job["id"])
                data["publication_retry"] = asdict(publication_retry)
                self.db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(data), job["id"]))
            self.db.execute("UPDATE jobs SET state=?, error=? WHERE id=? AND (state IS NOT ? OR error IS NOT ?)",
                            (state, error, job["id"], state, error))
            if state == "reviewed":
                data = self.execution(job["id"])
                if data and data.get("publication_state") != "reviewed":
                    data["publication_state"] = "reviewed"
                    self.db.execute("UPDATE jobs SET execution=? WHERE id=?", (json.dumps(data), job["id"]))
        LOGGER.log(
            logging.ERROR if state == "failed" else logging.INFO,
            "Job=%s %s=%s#%s state %s -> %s%s",
            job["id"],
            "PR" if job["kind"] == "review" else "issue",
            job["repo"],
            job["issue"],
            previous,
            state,
            f": {error}" if error else "",
        )

    def summary(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.db.execute(
                "SELECT id, repo, issue, state, error, kind FROM jobs WHERE id IN (SELECT MAX(id) FROM jobs GROUP BY repo, issue, kind) ORDER BY id"
            )
        ]



"""Database operations shared by the runtime, REST API and browser."""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.config import RuntimeSettings
from agent_worker_service.context import validate_repo
from agent_worker_service.execution_stats import aggregate, merge_measurement
from agent_worker_service.queue import Queue


# Keep the latest request's diagnostic output bounded for live dashboard refreshes.
RECONCILIATION_LOG_LIMIT = 65536
LOGGER = logging.getLogger(__name__)


def reconciliation_log_line(message: str) -> str:
    timestamp = datetime.now(UTC).isoformat(timespec="seconds")
    return f"{timestamp} {message}\n"


class Conflict(ValueError):
    pass


class Missing(ValueError):
    pass


class Store:
    def __init__(self, path: Path, notify: Notify = ignore_change) -> None:
        self.notify = notify
        self.path = path
        queue = Queue(path)
        try:
            queue.db.executescript("""
                CREATE TABLE IF NOT EXISTS service_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), runtime TEXT NOT NULL, paused INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repositories (
                    name TEXT PRIMARY KEY COLLATE NOCASE, generation TEXT NOT NULL,
                    state TEXT NOT NULL, error TEXT NOT NULL, approved_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_events (
                    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, state TEXT NOT NULL,
                    error TEXT NOT NULL, recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS job_events_job ON job_events(job_id, id);
                CREATE TRIGGER IF NOT EXISTS job_created AFTER INSERT ON jobs
                    BEGIN
                        INSERT INTO job_events(job_id, state, error, recorded_at)
                        VALUES (NEW.id, NEW.state, NEW.error, CAST(strftime('%s','now') AS REAL));
                    END;
                CREATE TRIGGER IF NOT EXISTS job_transition AFTER UPDATE OF state, error ON jobs
                    WHEN OLD.state != NEW.state OR OLD.error != NEW.error
                    BEGIN
                        INSERT INTO job_events(job_id, state, error, recorded_at)
                        VALUES (NEW.id, NEW.state, NEW.error, CAST(strftime('%s','now') AS REAL));
                    END;
            """)
            with queue.db:
                columns = {row["name"] for row in queue.db.execute("PRAGMA table_info(repositories)")}
                for name, definition in (
                    ("github_id", "INTEGER"), ("blacklisted", "INTEGER NOT NULL DEFAULT 0"),
                    ("visibility", "TEXT"), ("permissions", "TEXT"), ("discovered_at", "REAL"),
                    ("owner_id", "INTEGER"), ("owner_type", "TEXT"), ("owner_login", "TEXT"),
                    ("ownership", "TEXT NOT NULL DEFAULT 'unknown'"),
                    ("branch_protection", "TEXT NOT NULL DEFAULT 'unknown'"),
                    ("original_name", "TEXT"), ("original_url_name", "TEXT"),
                    ("last_name", "TEXT"), ("checkout_namespace", "TEXT"),
                    ("error_recorded_at", "REAL"),
                    ("unrestricted", "INTEGER NOT NULL DEFAULT 0"),
                    ("last_reconciliation", "REAL"),
                    ("reconciliation_status", "TEXT NOT NULL DEFAULT 'never'"),
                    ("reconciliation_error", "TEXT NOT NULL DEFAULT ''"),
                    ("reconciliation_requested", "REAL"),
                    ("reconciliation_started", "REAL"),
                    ("reconciliation_finished", "REAL"),
                    ("reconciliation_result", "TEXT"),
                    ("reconciliation_result_error", "TEXT NOT NULL DEFAULT ''"),
                    ("reconciliation_retry_at", "REAL NOT NULL DEFAULT 0"),
                    ("reconciliation_log", "TEXT NOT NULL DEFAULT ''"),
                    ("recovery_status", "TEXT"),
                ):
                    if name not in columns:
                        queue.db.execute(f"ALTER TABLE repositories ADD COLUMN {name} {definition}")
                        if name == "unrestricted":
                            queue.db.execute("UPDATE repositories SET unrestricted=1")
                queue.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS repositories_github_id ON repositories(github_id)")
                queue.db.execute("INSERT OR IGNORE INTO service_settings VALUES (1, ?, 0)", (self.runtime_json(RuntimeSettings()),))
                runtime = json.loads(queue.db.execute("SELECT runtime FROM service_settings").fetchone()[0])
                if "reconciliation_interval" in runtime:
                    del runtime["reconciliation_interval"]
                    validated = RuntimeSettings.model_validate(runtime)
                    queue.db.execute("UPDATE service_settings SET runtime=?", (self.runtime_json(validated),))
            queue.db.executescript("""
                CREATE TRIGGER IF NOT EXISTS repository_error_created AFTER INSERT ON repositories
                    WHEN NEW.error != ''
                    BEGIN
                        UPDATE repositories SET error_recorded_at=(julianday('now') - 2440587.5) * 86400
                        WHERE name=NEW.name;
                    END;
                CREATE TRIGGER IF NOT EXISTS repository_error_changed AFTER UPDATE OF error ON repositories
                    WHEN NEW.error != OLD.error
                    BEGIN
                        UPDATE repositories SET error_recorded_at=
                            CASE WHEN NEW.error != '' THEN (julianday('now') - 2440587.5) * 86400 END
                        WHERE name=NEW.name;
                    END;
            """)
        finally:
            queue.db.close()
        path.chmod(0o600)

    @contextlib.contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def settings(self) -> RuntimeSettings:
        with self.connection() as db:
            return self.read_settings(db)

    @staticmethod
    def runtime_json(settings: RuntimeSettings) -> str:
        # Concurrency is persisted separately in polling_state.
        return settings.model_dump_json(exclude={"max_concurrent_jobs"})

    @staticmethod
    def read_settings(db: sqlite3.Connection) -> RuntimeSettings:
        runtime, concurrency = db.execute(
            "SELECT runtime, (SELECT value FROM polling_state WHERE key='max_concurrent_jobs') "
            "FROM service_settings WHERE id=1"
        ).fetchone()
        values = json.loads(runtime)
        if concurrency is not None:
            values["max_concurrent_jobs"] = json.loads(concurrency)
        return RuntimeSettings.model_validate(values)

    def patch(self, changes: dict) -> RuntimeSettings:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.read_settings(db)
            updated = RuntimeSettings.model_validate({**current.model_dump(), **changes})
            if updated != current:
                db.execute("UPDATE service_settings SET runtime=?", (self.runtime_json(updated),))
                db.execute("REPLACE INTO polling_state VALUES ('max_concurrent_jobs', ?)",
                           (json.dumps(updated.max_concurrent_jobs),))
        if updated != current:
            self.notify("configuration.changed")
        return updated

    def paused(self) -> bool:
        with self.connection() as db:
            return bool(db.execute("SELECT paused FROM service_settings").fetchone()[0])

    def pause(self, paused: bool) -> None:
        with self.connection() as db:
            changed = db.execute("UPDATE service_settings SET paused=? WHERE paused!=?", (int(paused), int(paused))).rowcount
        if changed:
            self.notify("worker.changed")

    def repositories(self) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM repositories ORDER BY name")]

    def investigations(self) -> dict[str, list[dict]]:
        pending: dict[str, list[dict]] = {}
        with self.connection() as db:
            for repo, kind, number, blocking in db.execute(
                "SELECT repo, kind, number, kind!='closure' FROM investigations ORDER BY repo, kind, number"
            ):
                pending.setdefault(repo, []).append({"kind": kind, "number": number, "blocking": bool(blocking)})
        return pending

    def recover_reconciliations(self) -> None:
        with self.connection() as db:
            changed = db.execute(
                "UPDATE repositories SET reconciliation_status='queued', "
                "recovery_status=CASE WHEN recovery_status IN ('resetting','reconciling') THEN 'requested' ELSE recovery_status END, "
                "reconciliation_log=substr(reconciliation_log || ?, -?) WHERE reconciliation_status='running'",
                (reconciliation_log_line("Interrupted by service restart; queued for retry"), RECONCILIATION_LOG_LIMIT),
            ).rowcount
        if changed:
            self.notify("repositories.changed")
            self.notify("worker.changed")

    def request_reconciliation(self, identifier: int, *, reset: bool = False) -> None:
        if type(identifier) is not int or not 0 < identifier <= 2**63 - 1:
            raise ValueError("Invalid GitHub repository identity")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute("SELECT * FROM repositories WHERE github_id=?", (identifier,)).fetchone()
            if record is None:
                raise Missing("Repository is unknown")
            if record["state"] != "ready" or record["blacklisted"]:
                raise Conflict("Repository is not monitored or accessible")
            status = record["reconciliation_status"]
            recovery = record["recovery_status"]
            if recovery and recovery != "completed":
                if not reset:
                    raise Conflict("Repository discovery recovery is required. Use Reset and reconcile.")
                if recovery != "failed":
                    return
            if reset and status == "running":
                # The discovery thread finishes its current scan before it can
                # claim the reset. Execution claims are blocked immediately.
                db.execute(
                    "UPDATE repositories SET recovery_status='requested', "
                    "reconciliation_log=substr(reconciliation_log || ?, -?) WHERE github_id=?",
                    (reconciliation_log_line("Reset requested. Waiting for current reconciliation"),
                     RECONCILIATION_LOG_LIMIT, identifier),
                )
            elif reset or status not in ("queued", "running"):
                message = "Reset requested" if reset else "Reconciliation requested; waiting for worker"
                db.execute(
                    "UPDATE repositories SET reconciliation_status='queued', reconciliation_requested=?, "
                    "reconciliation_started=NULL, reconciliation_error='', reconciliation_retry_at=0, "
                    "reconciliation_log=?, recovery_status=? WHERE github_id=?",
                    (time.time(), reconciliation_log_line(message), "requested" if reset else None, identifier),
                )
            else:
                return
        self.notify("repositories.changed")
        self.notify("worker.changed")
        if reset:
            LOGGER.info("Repository=%s id=%s discovery reset requested", record["name"], identifier)

    def claim_reconciliation(self, active_repositories: Collection[int] = (), *, normal_available: bool = True) -> dict | None:
        claimed = None
        waiting = []
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            candidates = db.execute(
                "SELECT * FROM repositories WHERE reconciliation_status='queued' AND state='ready' "
                "AND blacklisted=0 AND github_id IS NOT NULL AND reconciliation_retry_at<=? "
                "AND NOT EXISTS (SELECT 1 FROM repositories WHERE reconciliation_status='running') "
                "ORDER BY reconciliation_requested, github_id", (time.time(),),
            ).fetchall()
            for record in candidates:
                identifier = record["github_id"]
                reset = record["recovery_status"] in ("requested", "waiting")
                if reset and identifier in active_repositories:
                    if record["recovery_status"] != "waiting":
                        db.execute(
                            "UPDATE repositories SET recovery_status='waiting', "
                            "reconciliation_log=substr(reconciliation_log || ?, -?) WHERE github_id=?",
                            (reconciliation_log_line("Waiting for active jobs"), RECONCILIATION_LOG_LIMIT, identifier),
                        )
                        waiting.append((record["name"], identifier))
                    continue
                if not reset and not normal_available:
                    continue
                phase = "resetting" if reset else None
                message = "Resetting discovery state" if reset else "Reconciliation started"
                db.execute(
                    "UPDATE repositories SET reconciliation_status='running', reconciliation_started=?, "
                    "reconciliation_error='', recovery_status=?, "
                    "reconciliation_log=substr(reconciliation_log || ?, -?) WHERE github_id=?",
                    (time.time(), phase, reconciliation_log_line(message), RECONCILIATION_LOG_LIMIT, identifier),
                )
                claimed = dict(record, recovery_status=phase)
                break
        for repo, identifier in waiting:
            LOGGER.info("Repository=%s id=%s recovery waiting for active jobs", repo, identifier)
        if claimed or waiting:
            self.notify("repositories.changed")
            self.notify("worker.changed")
        return claimed

    def reset_discovery(self, identifier: int, generation: str) -> int:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute(
                "SELECT name FROM repositories WHERE github_id=? AND generation=? AND state='ready' "
                "AND blacklisted=0 AND reconciliation_status='running' AND recovery_status='resetting'",
                (identifier, generation),
            ).fetchone()
            if record is None:
                raise Conflict("Repository admission changed before discovery reset")
            repo = record["name"]
            cleared = db.execute("DELETE FROM investigations WHERE repo=?", (repo,)).rowcount
            for table in ("associations", "responsibilities", "observations"):
                db.execute(f"DELETE FROM {table} WHERE repo=?", (repo,))
            db.execute(
                "UPDATE repositories SET recovery_status='reconciling', "
                "reconciliation_log=substr(reconciliation_log || ?, -?) WHERE github_id=?",
                (reconciliation_log_line(f"Discovery state reset. Cleared {cleared} investigations. Reconciling repository"),
                 RECONCILIATION_LOG_LIMIT, identifier),
            )
        self.notify("repositories.changed")
        self.notify("worker.changed")
        return cleared

    def log_reconciliation(self, identifier: int, message: str) -> None:
        with self.connection() as db:
            changed = db.execute(
                "UPDATE repositories SET reconciliation_log=substr(reconciliation_log || ?, -?) "
                "WHERE github_id=? AND reconciliation_status='running'",
                (reconciliation_log_line(message), RECONCILIATION_LOG_LIMIT, identifier),
            ).rowcount
        if changed:
            self.notify("repositories.changed")

    def finish_reconciliation(self, identifier: int, error: str = "", retry_at: float = 0, *, reset: bool = False) -> None:
        now = time.time()
        status = "queued" if retry_at else "failed" if error else "succeeded"
        message = f"Retry pending: {error}" if retry_at else f"Failed: {error}" if error else "Reconciliation completed successfully"
        recovery = ("requested" if retry_at else "failed" if error else "completed") if reset else None
        if recovery == "completed":
            message += ". Recovery completed and scheduling restored"
        with self.connection() as db:
            # A reset submitted during a normal scan takes precedence over its
            # result. Keep the claim blocked between those two operations.
            promoted = not reset and db.execute(
                "UPDATE repositories SET reconciliation_status='queued', reconciliation_started=NULL, "
                "reconciliation_retry_at=0, reconciliation_error='', "
                "reconciliation_log=substr(reconciliation_log || ?, -?) "
                "WHERE github_id=? AND reconciliation_status='running' AND recovery_status='requested'",
                (reconciliation_log_line(message), RECONCILIATION_LOG_LIMIT, identifier),
            ).rowcount
            if not promoted:
                db.execute(
                    "UPDATE repositories SET reconciliation_status=?, reconciliation_error=?, reconciliation_retry_at=?, "
                    "reconciliation_finished=?, reconciliation_result=?, reconciliation_result_error=?, "
                    "recovery_status=?, last_reconciliation=CASE WHEN ?='succeeded' THEN ? ELSE last_reconciliation END, "
                    "reconciliation_log=substr(reconciliation_log || ?, -?) "
                    "WHERE github_id=? AND reconciliation_status='running'",
                    (status, error, retry_at, now, "retry pending" if retry_at else status, error, recovery,
                     status, now, reconciliation_log_line(message), RECONCILIATION_LOG_LIMIT, identifier),
                )
        self.notify("repositories.changed")
        self.notify("worker.changed")

    def recovery_required(self, identifier: int) -> bool:
        with self.connection() as db:
            return db.execute(
                "SELECT 1 FROM repositories WHERE github_id=? AND recovery_status!='completed'", (identifier,)
            ).fetchone() is not None

    def register(self, repo: str) -> dict:
        repo = validate_repo(repo).lower()
        with self.connection() as db:
            changed = db.execute("INSERT OR IGNORE INTO repositories(name, generation, state, error, approved_at) VALUES (?, ?, 'pending', '', ?)", (repo, uuid.uuid4().hex, time.time())).rowcount
            result = dict(db.execute("SELECT * FROM repositories WHERE name=?", (repo,)).fetchone())
        if changed:
            self.notify("repositories.changed")
        return result

    def remove(self, repo: str) -> None:
        self.set_monitoring(repo, False)

    def set_monitoring(self, repo: str | int, enabled: bool) -> None:
        field, value = ("github_id", repo) if type(repo) is int else ("name", validate_repo(repo).lower())
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            record = db.execute(f"SELECT blacklisted FROM repositories WHERE {field}=?", (value,)).fetchone()
            if record is None:
                raise Missing("Repository is unknown")
            if bool(record["blacklisted"]) != (not enabled):
                # Revocation must invalidate the current worker's admission,
                # even if the repository is enabled again before Codex returns.
                db.execute(f"UPDATE repositories SET blacklisted=?, generation=? WHERE {field}=?",
                           (int(not enabled), uuid.uuid4().hex, value))
            if not enabled:
                db.execute(f"UPDATE repositories SET reconciliation_status='failed', reconciliation_error='Monitoring disabled', "
                           f"recovery_status=CASE WHEN recovery_status!='completed' THEN 'failed' ELSE recovery_status END, "
                           f"reconciliation_finished=?, reconciliation_result='failed', reconciliation_result_error='Monitoring disabled', "
                           f"reconciliation_log=substr(reconciliation_log || ?, -?) "
                           f"WHERE {field}=? AND reconciliation_status IN ('queued','running')",
                           (time.time(), reconciliation_log_line("Failed: Monitoring disabled"), RECONCILIATION_LOG_LIMIT, value))
        self.notify("repositories.changed")
        self.notify("worker.changed")
        self.notify("jobs.changed")

    def set_unrestricted(self, repo: str | int, enabled: bool) -> None:
        field, value = ("github_id", repo) if type(repo) is int else ("name", validate_repo(repo).lower())
        with self.connection() as db:
            if not db.execute(f"UPDATE repositories SET unrestricted=? WHERE {field}=?", (int(enabled), value)).rowcount:
                raise Missing("Repository is unknown")
        self.notify("repositories.changed")

    def admission(self, repo: str, generation: str | None, state: str, error: str = "") -> bool:
        with self.connection() as db:
            changed = db.execute(
                "UPDATE repositories SET state=?, error=?, generation=CASE WHEN state='ready' AND ?!='ready' "
                "THEN ? ELSE generation END WHERE name=? AND generation=? AND (state!=? OR error!=?)",
                (state, error, state, uuid.uuid4().hex, repo, generation, state, error),
            ).rowcount
        if changed:
            self.notify("repositories.changed")
        return bool(changed)

    def allowed(self, repo: str, generation: str | None, *, ready: bool = True) -> bool:
        with self.connection() as db:
            query = "SELECT 1 FROM repositories WHERE name=? AND generation=?"
            if ready:
                query += " AND state='ready' AND blacklisted=0"
            return db.execute(query, (repo, generation)).fetchone() is not None

    def repository_identity(self, repo: str) -> int | None:
        with self.connection() as db:
            row = db.execute("SELECT github_id FROM repositories WHERE name=?", (repo,)).fetchone()
            return row[0] if row else None

    def unrestricted(self, repo: str, generation: str | None) -> bool:
        with self.connection() as db:
            return db.execute(
                "SELECT 1 FROM repositories WHERE name=? AND generation=? AND state='ready' AND blacklisted=0 AND unrestricted=1",
                (repo, generation),
            ).fetchone() is not None

    def jobs(self, *, state: str | None = None, repo: str | None = None, kind: str | None = None,
             offset: int = 0, limit: int = 50) -> dict:
        filters, values = [], []
        for field, value in (("state", state), ("repo", repo), ("kind", kind)):
            if value is not None:
                filters.append(f"{field}=?")
                values.append(value)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connection() as db:
            db.execute("BEGIN")
            total = db.execute("SELECT count(*) FROM jobs" + where, values).fetchone()[0]
            rows = db.execute(self.job_query + where + " ORDER BY id DESC LIMIT ? OFFSET ?", (*values, limit, offset))
            return {"total": total, "offset": offset, "limit": limit, "items": [self.job_view(row) for row in rows]}

    job_query = """SELECT jobs.*,
        (SELECT pull FROM associations WHERE associations.repo=jobs.repo
            AND associations.issue=jobs.issue AND jobs.kind='issue') AS associated_pull
        FROM jobs"""

    def require_job(self, job_id: int) -> None:
        """Check existence without loading context or transitions for log reads."""
        with self.connection() as db:
            if db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is None:
                raise Missing("Job not found")

    def job_execution(self, job_id: int) -> tuple[str, str, dict]:
        with self.connection() as db:
            row = db.execute("SELECT state, error, execution FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise Missing("Job not found")
        try:
            execution = json.loads(row["execution"]) if row["execution"] else {}
        except ValueError:
            execution = {}
        return row["state"], row["error"], execution if isinstance(execution, dict) else {}

    def job_activity_state(self, job_id: int) -> tuple[str, dict[int, str]]:
        """Return authoritative attempt outcomes without loading GitHub context."""
        state, _, execution = self.job_execution(job_id)
        recorded_attempts = execution.get("attempts")
        if not isinstance(recorded_attempts, list):
            return state, {}
        attempts = {
            index: attempt["state"]
            for index, attempt in enumerate(recorded_attempts, start=1)
            if isinstance(attempt, dict) and isinstance(attempt.get("state"), str)
        }
        return state, attempts

    def job(self, job_id: int, *, active: bool = False) -> dict:
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(self.job_query + " WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise Missing("Job not found")
            result = self.job_view(row, details=True)
            execution = result.get("execution") or {}
            attempts = execution.get("attempts", [])
            if (active or row["state"] == "running") and attempts and attempts[-1]["state"] == "running":
                merge_measurement(attempts[-1], self.path.parent / "runs" / str(job_id) / "telemetry.json")
                execution["totals"] = aggregate(attempts)
            result["retryable"] = bool(db.execute(
                f"SELECT 1 FROM jobs WHERE id=? AND {self.retry_condition}", (job_id,)
            ).fetchone())
            result["transitions"] = [dict(event) for event in db.execute(
                "SELECT state, error, recorded_at FROM job_events WHERE job_id=? ORDER BY id", (job_id,))]
            return result

    @staticmethod
    def job_view(row: sqlite3.Row, details: bool = False) -> dict:
        job = dict(row)
        context = json.loads(job.pop("context"))
        job["execution"] = json.loads(job["execution"]) if job["execution"] else None
        if job["execution"] is not None:
            job["execution"]["totals"] = aggregate(job["execution"].get("attempts", []))
            if job["state"] in ("cancelled", "superseded") and job["execution"].get("publication_state") not in (
                "cancelled", "superseded", "done", "review", "reviewed", "waiting"
            ):
                job["execution"]["publication_update_unavailable"] = True
        parked = job["repo"].startswith("@")
        if parked:
            job["repository_id"] = int(job["repo"][1:])
            job["repo"] = context["repository"]
        job["title"] = context["issue"].get("title", "")
        job["issue_url"] = f"https://github.com/{job['repo']}/{'pull' if job['kind'] == 'review' else 'issues'}/{job['issue']}"
        pull = context.get("pull_request")
        associated = job.pop("associated_pull")
        pull_number = pull["number"] if pull else associated
        job["pull_url"] = f"https://github.com/{job['repo']}/pull/{pull_number}" if pull_number else (job["issue_url"] if job["kind"] == "review" else None)
        if parked:
            job["issue_url"] = job["pull_url"] = None
        if details:
            job["context"] = context
        return job

    def counts(self) -> dict:
        with self.connection() as db:
            return dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state"))

    def recent_errors(self) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT jobs.id, jobs.repo, jobs.issue, jobs.error, event.id AS event_id, event.recorded_at "
                "FROM jobs LEFT JOIN job_events AS event ON event.id = ("
                "    SELECT id FROM job_events WHERE job_id=jobs.id ORDER BY id DESC LIMIT 1"
                ") AND event.state='failed' "
                "WHERE jobs.state='failed' ORDER BY jobs.id DESC LIMIT 10"
            )]

    retry_condition = """state='failed'
        AND NOT (COALESCE(json_extract(context, '$.publication.state'), '') = 'failed'
            AND COALESCE(json_extract(context, '$.publication.fingerprint'), '') = fingerprint)
        AND NOT (COALESCE(json_extract(execution, '$.publication_state'), '') = 'failed'
            AND json_extract(execution, '$.configuration.error') IS NOT NULL)
        AND repo IN (SELECT name FROM repositories WHERE state='ready' AND blacklisted=0)
        AND id IN (SELECT MAX(id) FROM jobs GROUP BY repo, issue, kind)
        AND NOT EXISTS (SELECT 1 FROM jobs other WHERE other.repo=jobs.repo
            AND other.issue=jobs.issue AND other.kind=jobs.kind AND other.state IN ('queued','running'))"""

    def retry(self, job_id: int) -> None:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if job is None:
                raise Missing("Job not found")
            updated = db.execute(
                f"UPDATE jobs SET state='queued', error='' WHERE id=? AND {self.retry_condition}", (job_id,)
            )
            if not updated.rowcount:
                raise Conflict("Only the latest failed job in a ready repository can be retried")
        self.notify("jobs.changed", job_id)

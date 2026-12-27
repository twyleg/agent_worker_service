"""Database operations shared by the runtime, REST API and browser."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.config import RuntimeSettings
from agent_worker_service.context import validate_repo
from agent_worker_service.queue import Queue
from agent_worker_service.execution_stats import aggregate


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
                queue.db.execute("INSERT OR IGNORE INTO service_settings VALUES (1, ?, 0)", (RuntimeSettings().model_dump_json(),))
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
            return RuntimeSettings.model_validate_json(db.execute("SELECT runtime FROM service_settings").fetchone()[0])

    def patch(self, changes: dict) -> RuntimeSettings:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = RuntimeSettings.model_validate_json(db.execute("SELECT runtime FROM service_settings").fetchone()[0])
            updated = RuntimeSettings.model_validate({**current.model_dump(), **changes})
            if updated != current:
                db.execute("UPDATE service_settings SET runtime=?", (updated.model_dump_json(),))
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

    def register(self, repo: str) -> dict:
        repo = validate_repo(repo).lower()
        with self.connection() as db:
            changed = db.execute("INSERT OR IGNORE INTO repositories VALUES (?, ?, 'pending', '', ?)", (repo, uuid.uuid4().hex, time.time())).rowcount
            result = dict(db.execute("SELECT * FROM repositories WHERE name=?", (repo,)).fetchone())
        if changed:
            self.notify("repositories.changed")
        return result

    def remove(self, repo: str) -> None:
        repo = validate_repo(repo).lower()
        with self.connection() as db:
            if not db.execute("DELETE FROM repositories WHERE name=?", (repo,)).rowcount:
                raise Missing("Repository is not registered")
            db.execute("UPDATE jobs SET state='cancelled', error='' WHERE repo=? AND state IN ('queued','running','failed','waiting','review')", (repo,))
            for table in ("responsibilities", "observations", "investigations", "associations"):
                db.execute(f"DELETE FROM {table} WHERE repo=?", (repo,))
        self.notify("repositories.changed")
        self.notify("jobs.changed")

    def admission(self, repo: str, generation: str, state: str, error: str = "") -> None:
        with self.connection() as db:
            changed = db.execute(
                "UPDATE repositories SET state=?, error=? WHERE name=? AND generation=? AND (state!=? OR error!=?)",
                (state, error, repo, generation, state, error),
            ).rowcount
        if changed:
            self.notify("repositories.changed")

    def allowed(self, repo: str, generation: str | None, *, ready: bool = True) -> bool:
        with self.connection() as db:
            query = "SELECT 1 FROM repositories WHERE name=? AND generation=?"
            if ready:
                query += " AND state='ready'"
            return db.execute(query, (repo, generation)).fetchone() is not None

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

    def job(self, job_id: int) -> dict:
        with self.connection() as db:
            db.execute("BEGIN")
            row = db.execute(self.job_query + " WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise Missing("Job not found")
            result = self.job_view(row, details=True)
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
                "cancelled", "superseded", "done", "review", "waiting"
            ):
                job["execution"]["publication_update_unavailable"] = True
        job["title"] = context["issue"].get("title", "")
        job["issue_url"] = f"https://github.com/{job['repo']}/{'pull' if job['kind'] == 'review' else 'issues'}/{job['issue']}"
        pull = context.get("pull_request")
        associated = job.pop("associated_pull")
        pull_number = pull["number"] if pull else associated
        job["pull_url"] = f"https://github.com/{job['repo']}/pull/{pull_number}" if pull_number else (job["issue_url"] if job["kind"] == "review" else None)
        if details:
            job["context"] = context
        return job

    def counts(self) -> dict:
        with self.connection() as db:
            return dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state"))

    def recent_errors(self) -> list[dict]:
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, repo, issue, error FROM jobs WHERE state='failed' ORDER BY id DESC LIMIT 10"
            )]

    retry_condition = """state='failed'
        AND NOT (COALESCE(json_extract(context, '$.publication.state'), '') = 'failed'
            AND COALESCE(json_extract(context, '$.publication.fingerprint'), '') = fingerprint)
        AND NOT (COALESCE(json_extract(execution, '$.publication_state'), '') = 'failed'
            AND json_extract(execution, '$.configuration.error') IS NOT NULL)
        AND repo IN (SELECT name FROM repositories WHERE state='ready')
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

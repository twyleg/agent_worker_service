"""Single background scheduler and concurrent management operations."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.config import Identity, Paths
from agent_worker_service.codex_app_server import CodexAppServerClient, Incompatible
from agent_worker_service.executor import Executor, LocalExecutor
from agent_worker_service.git_operations import exclusive
from agent_worker_service.github_client import GitHub, RateLimitError
from agent_worker_service.inventory import Inventory
from agent_worker_service.managed_update import (
    Managed, UpdateError, claim_lock, frozen, managed_directory,
)
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Conflict, Store
from agent_worker_service.systemd import RUNNING_SOFTWARE
from agent_worker_service.workflow import RepositoryRemoved, Worker

LOGGER = logging.getLogger("agent_worker_service.workflow")


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor):
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self.redactor = redactor

    def format(self, record):
        return self.redactor.text(super().format(record))


class Runtime:
    def __init__(self, paths: Paths, *, github: Any = None, executor: Executor | None = None):
        self.notify: Notify = ignore_change
        self.paths = paths
        self.identity = Identity.model_validate_json(paths.identity.read_text())
        self.machine_token = paths.machine_token.read_text().strip()
        self.management_token = paths.management_token.read_text().strip()
        self.registration_token = paths.registration_token.read_text().strip()
        credentials = (self.machine_token, self.management_token, self.registration_token)
        if (not all(credentials) or any(any(char.isspace() for char in value) for value in credentials)
                or len(set(credentials)) != 3):
            raise ValueError("Machine, management and registration credentials must be nonempty and distinct")
        self.redactor = Redactor(self.machine_token, self.management_token, self.registration_token)
        self.github = github
        self.executor = executor
        self.codex: CodexAppServerClient | None = None
        self.lock = threading.RLock()
        self.admission_lock = threading.RLock()
        self.cycle_lock = threading.RLock()
        self.access_wake = threading.Event()
        self.inventory_initialized = threading.Event()
        self.access_errors: dict[str, str] = {}
        self.access_thread: threading.Thread | None = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.update_quiescent = threading.Event()
        self.poll_requested = False
        self.discovery_requested = True
        self.invitations_requested = True
        self.invitation_lock = threading.RLock()
        self.worker: Worker | None = None
        self.thread: threading.Thread | None = None
        self.heartbeat: float | None = None
        self.failure = ""
        self.generations: dict[str, str] = {}
        self.lease = None
        self.log_handler = None

    def start(self):
        self.paths.prepare()
        self.lease = exclusive(self.paths.state / "worker.lock")
        self.lease.__enter__()
        try:
            self.store = Store(self.paths.database, self.notify)
            self.inventory = Inventory(self.store, self.identity.model_dump(), self.redactor, self.access_guard)
            if self.github is None:
                self.github = GitHub(self.machine_token)
            with self.store.connection() as db:
                retry = db.execute("SELECT value FROM polling_state WHERE key='rate_retry_at'").fetchone()
                self.github.retry_at = max(getattr(self.github, "retry_at", 0), float(retry[0]) if retry else 0)
            self.log_handler = RotatingFileHandler(self.paths.logs / "workflow.log", maxBytes=5 * 1024 * 1024, backupCount=3)
            (self.paths.logs / "workflow.log").chmod(0o600)
            self.log_handler.setFormatter(RedactingFormatter(self.redactor))
            LOGGER.addHandler(self.log_handler)
            LOGGER.setLevel(logging.INFO)
            LOGGER.propagate = False
            self.codex = CodexAppServerClient(self.redactor, self.codex_changed, cwd=self.paths.state)
            self.codex.start()
            self.heartbeat = time.time()
            self.thread = threading.Thread(target=self.run, name="github-worker")
            self.access_thread = threading.Thread(target=self.run_access, name="github-access")
            self.access_thread.start()
            self.thread.start()
            self.heartbeat_thread = threading.Thread(target=self.beat, name="worker-heartbeat", daemon=True)
            self.heartbeat_thread.start()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.stopping.set()
        self.wake.set()
        self.access_wake.set()
        if self.thread and self.thread.ident is not None:
            self.thread.join()
        if self.access_thread and self.access_thread.ident is not None:
            self.access_thread.join()
        if self.codex:
            self.codex.close()
        if self.log_handler:
            LOGGER.removeHandler(self.log_handler)
            self.log_handler.close()
        if self.lease:
            self.lease.__exit__(None, None, None)
            self.lease = None

    def codex_changed(self, topic: str, job_id: int | None = None) -> None:
        self.notify(topic, job_id)
        if topic == "worker.changed":
            self.wake.set()

    def beat(self):
        previous_freeze = frozen(self.paths.root)
        previous_update = None
        while not self.stopping.wait(5):
            if self.thread and self.thread.is_alive():
                self.heartbeat = time.time()
                self.notify("heartbeat.changed")
            current_freeze = frozen(self.paths.root)
            if current_freeze and not self.update_quiescent.is_set():
                self.wake.set()
            if current_freeze != previous_freeze:
                previous_freeze = current_freeze
                self.wake.set()
                self.access_wake.set()
                self.notify("worker.changed")
            update = self.update_stamp()
            if update != previous_update:
                previous_update = update
                self.notify("software.changed")

    def update_stamp(self) -> tuple | None:
        directory = managed_directory()
        try:
            managed = Managed(directory)
            if managed.home != self.paths.root:
                return None
            stamp = managed.transaction_path.stat().st_mtime_ns
            helper = managed.helper_state(timeout=2) if managed.pending() else None
            return stamp, helper
        except (OSError, ValueError, UpdateError, KeyError, TypeError):
            return None

    def request_poll(self):
        with self.lock:
            if not self.poll_requested:
                self.poll_requested = True
                self.wake.set()
                self.notify("worker.changed")

    def request_reconciliation(self, identifier: int) -> None:
        with self.admission_lock:
            self.store.request_reconciliation(identifier)
        self.wake.set()

    def reconcile_requested(self, worker: Worker, collected: dict[tuple[str, int], bool],
                            checked: set[str], processed_pulls: set[tuple[str, int]]) -> bool:
        if worker.errors.get("responsibility") or getattr(worker.github, "retry_at", 0) > time.time():
            return False
        with claim_lock(self.paths.root), self.admission_lock:
            if frozen(self.paths.root) or self.stopping.is_set():
                return False
            record = self.store.claim_reconciliation()
        if record is None:
            return False
        repo = record["name"]
        identifier = record["github_id"]
        if not worker.repository_allowed(repo):
            self.store.finish_reconciliation(identifier, "Waiting for refreshed repository admission",
                                             time.time() + worker.config["interval"])
            return True
        try:
            worker.reconcile(
                repo, collected, checked, processed_pulls,
                log=lambda message: self.store.log_reconciliation(identifier, self.redactor.text(message)),
            )
        except RateLimitError as error:
            worker.errors["poll"] = self.redactor.text(str(error))
            worker.phase = "rate-limit cooldown"
            self.store.finish_reconciliation(identifier, self.redactor.text(str(error)),
                                             max(time.time() + 1, getattr(worker.github, "retry_at", 0)))
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            message = self.redactor.text(str(error) or type(error).__name__)
            retry_at = 0.0
            if (isinstance(error, OSError) or "connection failed" in message
                    or re.search(r"HTTP (?:408|5[0-9]{2})\b", message)):
                retry_at = time.time() + worker.config["interval"]
            self.store.finish_reconciliation(identifier, message, retry_at)
        else:
            self.store.finish_reconciliation(identifier)
        return True

    def pause(self, value: bool):
        with self.lock:
            self.store.pause(value)
            self.wake.set()

    def patch(self, changes: dict):
        with self.invitation_lock, self.lock:
            result = self.store.patch(changes)
            if set(changes) & {"invitation_poll_interval", "invitation_manager_enabled", "auto_accept_enabled"}:
                self.invitations_requested = True
            if "repository_discovery_interval" in changes:
                self.discovery_requested = True
            self.access_wake.set()
            self.request_poll()
            return result

    def register(self, repo: str):
        with self.admission_lock:
            result = self.store.register(repo)
        self.request_repository_refresh()
        return result

    def remove(self, repo: str):
        with self.admission_lock:
            self.store.remove(repo)
        self.request_poll()

    def retry(self, job_id: int):
        with self.lock:
            self.store.retry(job_id)
            self.wake.set()

    def allowed(self, repo: str):
        return self.store.allowed(repo, self.generations.get(repo))

    def admission_failed(self, repo: str, state: str, error: str) -> None:
        with self.admission_lock:
            self.store.admission(repo, self.generations.get(repo), state, self.redactor.text(error))
        self.wake.set()

    def unrestricted(self, repo: str) -> bool:
        return self.store.unrestricted(repo, self.generations.get(repo))

    @contextlib.contextmanager
    def guard(self, repo: str):
        # Serialize revocation with each irreversible GitHub write / Git push.
        # The lock is never held while Codex is running or while collecting context.
        with self.admission_lock:
            if not self.allowed(repo):
                raise RepositoryRemoved(repo)
            expected = self.store.repository_identity(repo)
            if expected is not None:
                metadata = self.github.api(f"repos/{repo}")
                if metadata.get("id") != expected:
                    raise RepositoryRemoved(repo)
            yield

    def set_unrestricted(self, repo: str | int, enabled: bool) -> None:
        if enabled and not self.identity.allow_unrestricted:
            raise Conflict("Unrestricted execution is disabled for this instance")
        with self.admission_lock:
            self.store.set_unrestricted(repo, enabled)
        self.request_poll()

    def set_monitoring(self, repo: str | int, enabled: bool) -> None:
        with self.admission_lock:
            self.store.set_monitoring(repo, enabled)
        self.request_poll()

    def request_repository_refresh(self) -> None:
        with self.lock:
            self.discovery_requested = True
            self.access_wake.set()

    def request_invitation_refresh(self) -> None:
        with self.lock:
            self.invitations_requested = True
            self.access_wake.set()

    def trust_inviter(self, login: str, expected_id: int | None = None) -> None:
        with self.invitation_lock:
            try:
                self.inventory.trust(self.github, login, expected_id)
            except (RuntimeError, KeyError, TypeError) as error:
                raise Conflict(self.redactor.text(str(error))) from error
        self.request_invitation_refresh()

    def untrust_inviter(self, identifier: int) -> None:
        with self.invitation_lock:
            self.inventory.untrust(identifier)

    def process_invitation(self, identifier: int, accept: bool, confirmed: bool = False) -> None:
        if not accept and not confirmed:
            raise Conflict("Confirm declining the invitation")
        with self.invitation_lock:
            try:
                accepted = self.inventory.process(self.github, identifier, accept=accept)
            except (RuntimeError, KeyError, TypeError) as error:
                raise Conflict(self.redactor.text(str(error))) from error
        if accepted:
            self.request_repository_refresh()

    def status(self):
        worker = self.worker
        if worker:
            with worker.snapshot_lock:
                result = dict(worker.snapshot)
        else:
            result = {"phase": "starting", "active_job": None, "errors": {}}
        paused = self.store.paused() or frozen(self.paths.root)
        result.update(
            heartbeat=self.heartbeat,
            app_server=self.codex.status() if self.codex else {"state": "unavailable"},
            paused=paused and not result.get("active_job"),
            pause_pending=paused and bool(result.get("active_job")),
            poll_requested=self.poll_requested,
            queue=self.store.counts(),
            recent_errors=self.store.recent_errors(),
            running=bool(self.thread and self.thread.is_alive() and self.access_thread and self.access_thread.is_alive()),
            pid=os.getpid(),
            software=RUNNING_SOFTWARE,
            update_quiescent=self.update_quiescent.is_set() and frozen(self.paths.root),
            desired_config=self.store.settings().model_dump(),
            last_repository_discovery=self.inventory.last_discovery(),
        )
        records = self.store.repositories()
        pending = [row for row in records if row["reconciliation_status"] == "queued"]
        current = next((row for row in records if row["reconciliation_status"] == "running"), None)
        latest = max((row for row in records if row["reconciliation_finished"] is not None),
                     key=lambda row: row["reconciliation_finished"], default=None)
        result["reconciliation"] = {
            "pending": [row["name"] for row in sorted(pending, key=lambda row: row["reconciliation_requested"])],
            "current": current["name"] if current else None,
            "started": current["reconciliation_started"] if current else None,
            "elapsed": max(0, int(time.time() - current["reconciliation_started"])) if current else None,
            "latest": {key: latest[key] for key in ("name", "reconciliation_result", "reconciliation_finished", "reconciliation_result_error")} if latest else None,
        }
        result["errors"] = dict(result.get("errors", {}), **self.access_errors)
        if self.failure:
            result["phase"] = "failed"
            result["errors"] = dict(result.get("errors", {}), worker=self.failure)
        if self.stopping.is_set():
            result["phase"] = "stopping" if result["running"] else "stopped"
        return self.redactor.value(result)

    def active_repository(self) -> str | None:
        worker = self.worker
        return worker.active.rsplit("#", 1)[0] if worker and worker.active_job and worker.active else None

    @contextlib.contextmanager
    def access_guard(self):
        with claim_lock(self.paths.root):
            if frozen(self.paths.root):
                raise Conflict("Repository and invitation changes are paused for software activation")
            yield

    @contextlib.contextmanager
    def inventory_guard(self):
        # Discovery may fetch while an issue poll or Codex execution is active.
        # Only the inventory transaction needs to serialize with issue discovery
        # and job claims; a running job's name migration is deferred.
        with self.cycle_lock, self.access_guard(), self.admission_lock:
            yield

    def refresh_access(self, github: Any, invitations_due: bool, discovery_due: bool) -> bool:
        if invitations_due:
            try:
                with self.invitation_lock:
                    pending = self.inventory.refresh_invitations(github)
                for invitation in pending:
                    with self.invitation_lock:
                        settings = self.store.settings()
                        if not settings.invitation_manager_enabled or not settings.auto_accept_enabled:
                            break
                        if invitation["trusted"] and self.inventory.process(
                                github, invitation["id"], accept=True, automatic=True,
                                expected_inviter_id=invitation["inviter_id"]):
                            discovery_due = True
                self.access_errors.pop("invitations", None)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
                self.access_errors["invitations"] = self.redactor.text(str(error))
                LOGGER.warning("Invitation discovery failed: %s", error)
        deferred = False
        if discovery_due:
            try:
                deferred = self.inventory.discover(github, self.inventory_guard(), self.active_repository)
                self.access_errors.pop("repository discovery", None)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
                self.access_errors["repository discovery"] = self.redactor.text(str(error))
                LOGGER.warning("Repository discovery failed: %s", error)
            finally:
                self.inventory_initialized.set()
                self.wake.set()
        self.notify("worker.changed")
        return deferred

    def run_access(self) -> None:
        github = self.github
        next_discovery = next_invitations = 0.0
        deferred = False
        try:
            while not self.stopping.is_set():
                self.access_wake.clear()
                if frozen(self.paths.root):
                    with self.lock:
                        self.discovery_requested = self.invitations_requested = True
                    self.access_wake.wait(1)
                    continue
                cooldown = getattr(github, "retry_at", 0) - time.time()
                if cooldown > 0:
                    self.access_wake.wait(min(cooldown, 60))
                    continue
                settings = self.store.settings()
                now = time.monotonic()
                with self.lock:
                    discovery_due = self.discovery_requested or now >= next_discovery or (deferred and not self.active_repository())
                    invitations_due = self.invitations_requested or now >= next_invitations
                    self.discovery_requested = self.invitations_requested = False
                if discovery_due:
                    next_discovery = now + settings.repository_discovery_interval
                if invitations_due:
                    next_invitations = now + settings.invitation_poll_interval
                if discovery_due or invitations_due:
                    result = self.refresh_access(github, invitations_due, discovery_due)
                    deferred = result if discovery_due else deferred or result
                    try:
                        with self.access_guard(), self.store.connection() as db:
                            db.execute("INSERT OR REPLACE INTO polling_state VALUES ('rate_retry_at', ?)",
                                       (str(getattr(github, "retry_at", 0)),))
                    except Conflict:
                        pass
                delay = max(0.1, min(next_discovery, next_invitations) - time.monotonic())
                self.access_wake.wait(min(delay, 60))
        except Exception as error:
            self.access_errors["repository discovery"] = self.redactor.text(str(error))
            LOGGER.exception("Access scheduler stopped unexpectedly")
            self.inventory_initialized.set()
            self.wake.set()
            self.notify("worker.changed")

    def run(self):
        queue = Queue(self.paths.database, self.notify)
        queue.enforce_inventory = True
        try:
            github = self.github if self.github is not None else GitHub(self.machine_token)
            github.retry_at = max(getattr(github, "retry_at", 0), queue.setting("rate_retry_at", 0))
            recover_pending = True
            settings = self.store.settings().model_dump()
            executor = self.executor or LocalExecutor(self.redactor, self.notify, self.codex)
            worker = Worker({**self.identity.model_dump(), **settings, "repositories": []}, github, queue,
                            state=self.paths.state, checkouts=self.paths.checkouts, executor=executor,
                            credential_path=self.paths.machine_token, redactor=self.redactor,
                            allowed=self.allowed, mutation_guard=self.guard, unrestricted_allowed=self.unrestricted,
                            admission_failed=self.admission_failed)
            self.worker = worker
            worker.publish_status()
            while not self.stopping.is_set():
                self.wake.clear()
                with claim_lock(self.paths.root):
                    maintenance = frozen(self.paths.root)
                    if maintenance:
                        self.update_quiescent.set()
                    else:
                        self.update_quiescent.clear()
                        if recover_pending:
                            queue.recover_running(self.redactor)
                            self.store.recover_reconciliations()
                            recover_pending = False
                if maintenance:
                    worker.phase = "software update paused"
                    worker.publish_status()
                    self.wake.wait(1)
                    continue
                if not self.inventory_initialized.is_set():
                    self.wake.wait(1)
                    continue
                settings = self.store.settings().model_dump()
                manual = False
                reconciled = False
                try:
                    with self.cycle_lock:
                        if getattr(github, "retry_at", 0) <= time.time():
                            records = self.store.repositories()
                            ready = {record["name"]: record["generation"] for record in records
                                     if record["state"] == "ready" and record["github_id"] is not None and not record["blacklisted"]}
                            registered = list(ready)
                            if (ready != self.generations or registered != worker.config["repositories"]
                                    or any(worker.config.get(key) != value for key, value in settings.items())):
                                self.generations = ready
                                worker.config.update(settings, repositories=registered,
                                                     original_names={row["name"]: row["original_name"] or row["name"] for row in records},
                                                     repository_ids={row["name"]: row["github_id"] for row in records},
                                                     original_url_names={row["name"]: row["original_url_name"] or row["name"] for row in records},
                                                     checkout_namespaces={row["name"]: row["checkout_namespace"] for row in records},
                                                     repository_aliases=self.inventory.aliases())
                                worker.next_responsibility = 0
                                worker.errors = {key: value for key, value in worker.errors.items()
                                                 if key in registered}
                            with self.lock:
                                manual = self.poll_requested
                                self.poll_requested = False
                                if manual:
                                    self.notify("worker.changed")
                        if worker.config["repositories"]:
                            collected, checked, processed_pulls = worker.poll(manual=manual)
                            worker.errors.pop("poll", None)
                            reconciled = self.reconcile_requested(worker, collected, checked, processed_pulls)
                        else:
                            # Access discovery wakes the worker when eligible
                            # repositories become available.
                            worker.phase = "idle"
                            worker.next_responsibility = time.monotonic() + settings["interval"]
                            worker.errors.pop("poll", None)
                except Exception as error:
                    worker.errors["poll"] = self.redactor.text(str(error))
                    worker.phase = "rate-limit cooldown" if isinstance(error, RateLimitError) else "idle"
                    LOGGER.error("Poll failed: %s", error)
                    if isinstance(error, RateLimitError) and manual:
                        with self.lock:
                            self.poll_requested = True
                            self.notify("worker.changed")

                job = None
                with claim_lock(self.paths.root), self.lock, self.admission_lock:
                    blocked = set(worker.errors)
                    if (not self.stopping.is_set() and not self.store.paused()
                            and not frozen(self.paths.root)
                            and getattr(github, "retry_at", 0) <= time.time()
                            and not (blocked & {"poll", "responsibility"})
                            and settings == self.store.settings().model_dump()):
                        blocked.update(row["repo"] for row in queue.summary() if not self.allowed(row["repo"]))
                        execution_available = self.executor is not None or bool(self.codex and self.codex.ready.is_set())
                        job = queue.next(blocked, execution_available=execution_available)
                        if job:
                            worker.phase = "job execution"
                            worker.active = f"{job['repo']}#{job['issue']}"
                            worker.active_job = job["id"]
                            queue.update(job, "running")
                            worker.publish_status()
                if job:
                    try:
                        if job["kind"] == "review":
                            worker.execute_review(job)
                        else:
                            worker.execute(job)
                    except RepositoryRemoved:
                        queue.update(job, "cancelled")
                    except Incompatible:
                        queue.update(job, "queued")
                    except RateLimitError as error:
                        queue.update(job, "queued")
                        worker.errors["poll"] = self.redactor.text(str(error))
                    except Exception as error:
                        current = queue.db.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()
                        if current["state"] not in ("cancelled", "superseded"):
                            queue.update(job, "failed", self.redactor.text(str(error)))
                    finally:
                        if not self.allowed(job["repo"]):
                            queue.update(job, "cancelled")
                        with self.admission_lock:
                            worker.active = worker.active_job = None
                        self.access_wake.set()
                        worker.phase = "idle"

                with queue.db:
                    queue.set_setting("rate_retry_at", getattr(github, "retry_at", 0))
                worker.publish_status()
                if (job or reconciled) and not worker.errors.get("poll") and getattr(github, "retry_at", 0) <= time.time():
                    continue
                now = time.time()
                delay = min(max(0, worker.next_responsibility - time.monotonic()),
                            max(0, worker.notification_polled_at + worker.notification_interval - now))
                # Pending admission/failures are retried at the responsibility interval.
                if worker.errors.get("poll") or worker.errors.get("responsibility"):
                    delay = max(delay, settings["interval"])
                delay = min(max(delay, 0.1), settings["interval"])
                if not worker.config["repositories"]:
                    delay = settings["interval"]
                cooldown = getattr(github, "retry_at", 0) - now
                # A deferred manual poll runs as soon as the API permits it.
                # An empty effective registry during cooldown must not postpone
                # newly approved repositories by another full poll interval.
                if cooldown > 0 and self.poll_requested:
                    delay = cooldown
                else:
                    delay = max(delay, cooldown)
                self.wake.wait(delay)
        except Exception as error:
            self.failure = self.redactor.text(str(error))
            LOGGER.exception("Worker stopped unexpectedly")
        finally:
            queue.db.close()
            self.notify("worker.changed")

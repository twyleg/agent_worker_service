"""Single background scheduler and concurrent management operations."""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from logging.handlers import RotatingFileHandler
from typing import Any

from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.config import Identity, Paths
from agent_worker_service.executor import Executor, LocalExecutor
from agent_worker_service.git_operations import exclusive
from agent_worker_service.github_client import GitHub, RateLimitError
from agent_worker_service.managed_update import (
    Managed, UpdateError, claim_lock, frozen, managed_directory,
)
from agent_worker_service.protection import authenticate, check_repository
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Store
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
        self.lock = threading.RLock()
        self.admission_lock = threading.RLock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.update_quiescent = threading.Event()
        self.poll_requested = False
        self.reconciliation_requested = False
        self.worker: Worker | None = None
        self.thread: threading.Thread | None = None
        self.heartbeat: float | None = None
        self.failure = ""
        self.generations: dict[str, str] = {}
        self.admission_due: dict[str, float] = {}
        self.lease = None
        self.log_handler = None

    def start(self):
        self.paths.prepare()
        self.lease = exclusive(self.paths.state / "worker.lock")
        self.lease.__enter__()
        try:
            self.store = Store(self.paths.database, self.notify)
            self.log_handler = RotatingFileHandler(self.paths.logs / "workflow.log", maxBytes=5 * 1024 * 1024, backupCount=3)
            (self.paths.logs / "workflow.log").chmod(0o600)
            self.log_handler.setFormatter(RedactingFormatter(self.redactor))
            LOGGER.addHandler(self.log_handler)
            LOGGER.setLevel(logging.INFO)
            LOGGER.propagate = False
            self.heartbeat = time.time()
            self.thread = threading.Thread(target=self.run, name="github-worker")
            self.thread.start()
            self.heartbeat_thread = threading.Thread(target=self.beat, name="worker-heartbeat", daemon=True)
            self.heartbeat_thread.start()
        except BaseException:
            self.lease.__exit__(None, None, None)
            raise

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.thread:
            self.thread.join()
        if self.log_handler:
            LOGGER.removeHandler(self.log_handler)
            self.log_handler.close()
        if self.lease:
            self.lease.__exit__(None, None, None)
            self.lease = None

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

    def request_reconciliation(self) -> None:
        with self.lock:
            if self.reconciliation_requested or (self.worker and self.worker.reconciliation.running()):
                return
            self.reconciliation_requested = True
            self.wake.set()
            self.notify("reconciliation.changed")

    def reconciliation_started(self) -> None:
        with self.lock:
            if self.reconciliation_requested and not self.store.paused():
                self.reconciliation_requested = False
                self.notify("reconciliation.changed")

    def pause(self, value: bool):
        with self.lock:
            self.store.pause(value)
            self.wake.set()

    def patch(self, changes: dict):
        with self.lock:
            result = self.store.patch(changes)
            self.request_poll()
            return result

    def register(self, repo: str):
        with self.admission_lock:
            result = self.store.register(repo)
        self.request_poll()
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

    @contextlib.contextmanager
    def guard(self, repo: str):
        # Serialize revocation with each irreversible GitHub write / Git push.
        # The lock is never held while Codex is running or while collecting context.
        with self.admission_lock:
            if not self.allowed(repo):
                raise RepositoryRemoved(repo)
            yield

    def prepare_repositories(self, github: Any, settings: dict):
        """Check approval, accept only matching invitations, then verify access."""
        ready = {}
        for record in self.store.repositories():
            repo, generation = record["name"], record["generation"]
            if self.generations.get(repo) == generation and record["state"] == "ready":
                ready[repo] = generation
                continue
            if self.admission_due.get(generation, 0) > time.monotonic():
                continue
            self.admission_due[generation] = time.monotonic() + settings["interval"]
            try:
                authenticate(github, self.identity.model_dump())
                # Check access first; already accepted collaborators need no invitation call.
                try:
                    check_repository(github, repo)
                except RateLimitError:
                    raise
                except RuntimeError as error:
                    if "HTTP 404" not in str(error) and "write permission" not in str(error):
                        raise
                    for invitation in github.items("user/repository_invitations"):
                        if invitation["repository"]["full_name"].lower() == repo:
                            with self.admission_lock:
                                if not self.store.allowed(repo, generation, ready=False):
                                    raise RepositoryRemoved(repo)
                                github.api(f"user/repository_invitations/{invitation['id']}", "PATCH")
                    check_repository(github, repo)
                self.store.admission(repo, generation, "ready")
                if self.store.allowed(repo, generation):
                    ready[repo] = generation
            except RateLimitError:
                raise
            except (RuntimeError, ValueError, OSError, KeyError, TypeError) as error:
                self.store.admission(repo, generation, "blocked", self.redactor.text(str(error)))
        self.admission_due = {key: value for key, value in self.admission_due.items()
                              if key in {row["generation"] for row in self.store.repositories()}}
        return ready

    def status(self):
        worker = self.worker
        if worker:
            with worker.snapshot_lock:
                result = dict(worker.snapshot)
        else:
            result = {"phase": "starting", "active_job": None, "errors": {}}
        reconciliation = worker.reconciliation.snapshot() if worker else {
            "state": "idle", "details": {}, "repositories": {
                "total": 0, "processed": 0, "successful": 0, "skipped": 0, "failed": 0},
        }
        reconciliation["requested"] = self.reconciliation_requested and reconciliation["state"] != "running"
        result["reconciliation"] = reconciliation
        paused = self.store.paused() or frozen(self.paths.root)
        result.update(
            heartbeat=self.heartbeat,
            paused=paused and not result.get("active_job"),
            pause_pending=paused and bool(result.get("active_job")),
            poll_requested=self.poll_requested,
            queue=self.store.counts(),
            recent_errors=self.store.recent_errors(),
            running=bool(self.thread and self.thread.is_alive()),
            pid=os.getpid(),
            software=RUNNING_SOFTWARE,
            update_quiescent=self.update_quiescent.is_set() and frozen(self.paths.root),
            desired_config=self.store.settings().model_dump(),
        )
        if self.failure:
            result["phase"] = "failed"
            result["errors"] = dict(result.get("errors", {}), worker=self.failure)
        if self.stopping.is_set():
            result["phase"] = "stopping" if result["running"] else "stopped"
        return self.redactor.value(result)

    def run(self):
        queue = Queue(self.paths.database, self.notify)
        try:
            github = self.github if self.github is not None else GitHub(self.machine_token)
            github.retry_at = max(getattr(github, "retry_at", 0), queue.setting("rate_retry_at", 0))
            recover_pending = True
            settings = self.store.settings().model_dump()
            executor = self.executor or LocalExecutor(self.redactor, self.notify)
            worker = Worker({**self.identity.model_dump(), **settings, "repositories": []}, github, queue,
                            state=self.paths.state, checkouts=self.paths.checkouts, executor=executor,
                            credential_path=self.paths.machine_token, redactor=self.redactor,
                            allowed=self.allowed, mutation_guard=self.guard,
                            reconciliation_started=self.reconciliation_started)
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
                            recover_pending = False
                if maintenance:
                    worker.phase = "software update paused"
                    worker.publish_status()
                    self.wake.wait(1)
                    continue
                settings = self.store.settings().model_dump()
                manual = False
                full = False
                try:
                    if getattr(github, "retry_at", 0) <= time.time():
                        ready = self.prepare_repositories(github, settings)
                        registered = [record["name"] for record in self.store.repositories()]
                        if (ready != self.generations or registered != worker.config["repositories"]
                                or any(worker.config.get(key) != value for key, value in settings.items())):
                            self.generations = ready
                            worker.config.update(settings, repositories=registered)
                            worker.next_responsibility = worker.next_reconciliation = 0
                            worker.errors = {key: value for key, value in worker.errors.items() if key in registered}
                        with self.lock:
                            full = self.reconciliation_requested and not self.store.paused()
                            manual = self.poll_requested
                            self.poll_requested = False
                            if manual:
                                self.notify("worker.changed")
                    if worker.config["repositories"]:
                        worker.poll(manual=manual or full, full=full)
                    elif full:
                        worker.reconcile({}, set(), set())
                        worker.phase = "idle"
                    else:
                        # An empty registry requires no GitHub traffic. A new
                        # approval wakes the worker and resets both schedules.
                        worker.phase = "idle"
                        worker.next_responsibility = time.monotonic() + settings["interval"]
                        worker.next_reconciliation = time.monotonic() + settings["reconciliation_interval"]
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
                with self.lock, claim_lock(self.paths.root):
                    blocked = set(worker.errors)
                    if (not self.stopping.is_set() and not self.store.paused()
                            and not frozen(self.paths.root)
                            and not (blocked & {"poll", "responsibility"})
                            and settings == self.store.settings().model_dump()):
                        blocked.update(row["repo"] for row in queue.summary() if not self.allowed(row["repo"]))
                        job = queue.next(blocked)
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
                        worker.active = worker.active_job = None
                        worker.phase = "idle"

                with queue.db:
                    queue.set_setting("rate_retry_at", getattr(github, "retry_at", 0))
                worker.publish_status()
                if job and not worker.errors.get("poll"):
                    continue
                now = time.time()
                delay = min(max(0, worker.next_responsibility - time.monotonic()),
                            max(0, worker.notification_polled_at + worker.notification_interval - now))
                if not worker.errors.get("responsibility"):
                    delay = min(delay, max(0, worker.next_reconciliation - time.monotonic()))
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
                if cooldown > 0 and (self.poll_requested or self.reconciliation_requested):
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

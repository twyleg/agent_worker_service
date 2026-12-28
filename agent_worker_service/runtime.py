"""Single background scheduler and concurrent management operations."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from functools import partial
from logging.handlers import RotatingFileHandler
from typing import Any
from weakref import WeakValueDictionary

from agent_worker_service.activity import read_activity
from agent_worker_service.changes import Notify, ignore_change
from agent_worker_service.codex_app_server import CodexAppServerClient, ExecutionLimitActive, Incompatible, ProtocolError
from agent_worker_service.codex_conversation import read_record
from agent_worker_service.config import STORAGE_SETTINGS, Identity, Paths, RuntimeSettings
from agent_worker_service.executor import Executor, LocalExecutor
from agent_worker_service.checkout_inventory import Checkout
from agent_worker_service.garbage_collection import GarbageCollector
from agent_worker_service.git_operations import exclusive
from agent_worker_service.github_client import GitHub, RateLimitError
from agent_worker_service.inventory import Inventory
from agent_worker_service.publication import PublicationGate
from agent_worker_service.queue import Queue
from agent_worker_service.redaction import Redactor
from agent_worker_service.scheduler import ExecutionSlot, JobScheduler
from agent_worker_service.storage import DiskMonitor, DiskSpaceUnavailable
from agent_worker_service.store import Conflict, Store
from agent_worker_service.version_info import RUNNING_SOFTWARE
from agent_worker_service.workflow import DiscoveryWorker, JobExecution, RepositoryRemoved, ResourceLocation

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
        self.storage_github = github
        self.executor = executor
        self.codex: CodexAppServerClient | None = None
        self.lock = threading.RLock()
        self.admission_lock = threading.RLock()
        self.publication_gate = PublicationGate()
        self.cycle_lock = threading.RLock()
        self.access_wake = threading.Event()
        self.inventory_initialized = threading.Event()
        self.access_errors: dict[str, tuple[str, float]] = {}
        self.access_thread: threading.Thread | None = None
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.poll_requested = False
        self.discovery_requested = True
        self.invitations_requested = True
        self.invitation_lock = threading.RLock()
        self.worker: DiscoveryWorker | None = None
        self.thread: threading.Thread | None = None
        self.heartbeat_thread: threading.Thread | None = None
        self.scheduler_thread: threading.Thread | None = None
        self.scheduler_wake = threading.Event()
        self.scheduler = JobScheduler(self.execute_slot, self.slots_changed, self.slot_finished)
        self.recovered = threading.Event()
        self.disk = DiskMonitor(paths, self.disk_changed)
        self.garbage: GarbageCollector | None = None
        self.storage_thread: threading.Thread | None = None
        self.disk_deferred_jobs: set[int] = set()
        self.execution_settings: dict[str, Any] | None = None
        self.execution_generations: dict[str, str] = {}
        self.blocked: set[str] = set()
        self.context_locks: WeakValueDictionary[tuple[str, str, int], threading.RLock] = WeakValueDictionary()
        self.context_locks_guard = threading.Lock()
        self.heartbeat: float | None = None
        self.failure = ""
        self.failure_recorded_at: float | None = None
        self.generations: dict[str, str] = {}
        self.lease = None
        self.log_handler = None

    def start(self) -> None:
        self.paths.prepare()
        self.lease = exclusive(self.paths.state / "worker.lock")
        self.lease.__enter__()
        try:
            try:
                self.store = Store(self.paths.database, self.changed)
                self.store.settings()
            except (sqlite3.Error, ValueError, OSError) as error:
                message = self.redactor.text(str(error))
                raise RuntimeError(f"Could not initialize or migrate the database at {self.paths.database}: {message}") from error
            self.inventory = Inventory(self.store, self.identity.model_dump(), self.redactor)
            if self.github is None:
                self.github = GitHub(self.machine_token)
                # A slow verification request must not hold up the workflow's
                # GitHub client, which serializes requests on its own lock.
                self.storage_github = GitHub(self.machine_token)
            with self.store.connection() as db:
                retry = db.execute("SELECT value FROM polling_state WHERE key='rate_retry_at'").fetchone()
                self.github.retry_at = max(getattr(self.github, "retry_at", 0), float(retry[0]) if retry else 0)
                if self.storage_github is not self.github:
                    self.storage_github.retry_at = self.github.retry_at
            self.log_handler = RotatingFileHandler(self.paths.logs / "workflow.log", maxBytes=5 * 1024 * 1024, backupCount=3)
            (self.paths.logs / "workflow.log").chmod(0o600)
            self.log_handler.setFormatter(RedactingFormatter(self.redactor))
            LOGGER.addHandler(self.log_handler)
            LOGGER.setLevel(logging.INFO)
            LOGGER.propagate = False
            self.codex = CodexAppServerClient(self.redactor, self.codex_changed, cwd=self.paths.state)
            self.codex.start()
            self.disk.sample(self.store.settings())
            self.garbage = GarbageCollector(
                self.paths, self.store, self.storage_github, self.scheduler, self.disk, self.redactor,
                self.changed, self.checkout_deletion_guard, self.stopping, self.recovered,
            )
            self.storage_thread = threading.Thread(target=self.garbage.run, name="checkout-garbage-collection")
            self.storage_thread.start()
            self.heartbeat = time.time()
            self.thread = threading.Thread(target=self.run, name="github-worker")
            self.access_thread = threading.Thread(target=self.run_access, name="github-access")
            self.scheduler_thread = threading.Thread(target=self.schedule, name="job-scheduler")
            self.access_thread.start()
            self.thread.start()
            self.scheduler_thread.start()
            self.heartbeat_thread = threading.Thread(target=self.beat, name="worker-heartbeat", daemon=True)
            self.heartbeat_thread.start()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self.lock:
            self.stopping.set()
        self.wake.set()
        self.access_wake.set()
        self.scheduler_wake.set()
        if self.garbage:
            self.garbage.wake.set()
        if self.storage_thread and self.storage_thread.ident is not None:
            self.storage_thread.join()
        if self.thread and self.thread.ident is not None:
            self.thread.join()
        if self.access_thread and self.access_thread.ident is not None:
            self.access_thread.join()
        if self.scheduler_thread and self.scheduler_thread.ident is not None:
            self.scheduler_thread.join()
        if self.heartbeat_thread and self.heartbeat_thread.ident is not None:
            self.heartbeat_thread.join()
        if self.codex:
            self.codex.close()
        if self.log_handler:
            LOGGER.removeHandler(self.log_handler)
            self.log_handler.close()
        if self.lease:
            self.lease.__exit__(None, None, None)
            self.lease = None

    def changed(self, topic: str, job_id: int | None = None) -> None:
        self.notify(topic, job_id)
        if topic in ("jobs.changed", "repositories.changed", "configuration.changed"):
            self.scheduler_wake.set()

    def disk_changed(self, scheduling_changed: bool) -> None:
        self.notify("storage.changed")
        if scheduling_changed:
            with self.lock:
                if self.disk.status.execution_blocker is None:
                    self.disk_deferred_jobs.clear()
            self.changed("jobs.changed")
            if self.garbage:
                self.garbage.wake.set()

    def codex_changed(self, topic: str, job_id: int | None = None) -> None:
        self.changed(topic, job_id)
        if topic == "worker.changed":
            self.scheduler_wake.set()

    def slots_changed(self) -> None:
        self.notify("worker.changed")
        self.scheduler_wake.set()

    def slot_finished(self) -> None:
        self.slots_changed()
        self.wake.set()
        self.access_wake.set()

    def beat(self) -> None:
        while not self.stopping.wait(5):
            try:
                self.disk.sample(self.store.settings())
            except sqlite3.Error:
                LOGGER.exception("Could not read disk space settings")
            if self.thread and self.thread.is_alive():
                self.heartbeat = time.time()
                self.notify("heartbeat.changed")

    def request_poll(self):
        with self.lock:
            if not self.poll_requested:
                self.poll_requested = True
                self.wake.set()
                self.notify("worker.changed")

    def request_reconciliation(self, identifier: int, *, reset: bool = False) -> None:
        with self.admission_lock:
            self.store.request_reconciliation(identifier, reset=reset)
        self.wake.set()

    def reconcile_requested(self, worker: DiscoveryWorker, collected: dict[tuple[str, int], bool],
                            checked: set[str], processed_pulls: set[tuple[str, int]]) -> bool:
        if getattr(worker.github, "retry_at", 0) > time.time():
            return False
        normal_available = not (worker.errors.get("responsibility") or worker.errors.get("poll"))
        with self.admission_lock:
            if self.stopping.is_set():
                return False
            record = self.store.claim_reconciliation(self.scheduler.repositories(), normal_available=normal_available)
        if record is None:
            return False
        repo = record["name"]
        identifier = record["github_id"]
        reset = record["recovery_status"] == "resetting"
        if not worker.repository_allowed(repo):
            self.store.finish_reconciliation(identifier, "Waiting for refreshed repository admission",
                                             time.time() + worker.config["interval"], reset=reset)
            return True
        try:
            if reset:
                LOGGER.info("Repository=%s id=%s resetting discovery state", repo, identifier)
                cleared = self.store.reset_discovery(identifier, record["generation"])
                worker.clear_error(repo)
                worker.verification_blockers.discard(repo)
                worker.investigation_errors = {key: error for key, error in worker.investigation_errors.items() if key[0] != repo}
                worker.publish_status()
                LOGGER.info("Repository=%s id=%s cleared %s investigations. Reconciling repository", repo, identifier, cleared)
                collected, checked, processed_pulls = {}, set(), set()
            worker.reconcile(
                repo, collected, checked, processed_pulls, rebuild=reset,
                log=lambda message: self.store.log_reconciliation(identifier, self.redactor.text(message)),
            )
            with self.admission_lock:
                if reset and (
                    not worker.repository_allowed(repo)
                    or self.store.settings().agent_id != worker.config["agent_id"]
                ):
                    self.store.finish_reconciliation(identifier, "Waiting for refreshed repository eligibility",
                                                     time.time() + 1, reset=True)
                else:
                    self.store.finish_reconciliation(identifier, reset=reset)
                    if reset:
                        LOGGER.info("Repository=%s id=%s recovery completed. Scheduling restored", repo, identifier)
        except RateLimitError as error:
            worker.record_error("poll", self.redactor.text(str(error)))
            worker.phase = "rate-limit cooldown"
            self.store.finish_reconciliation(identifier, self.redactor.text(str(error)),
                                             max(time.time() + 1, getattr(worker.github, "retry_at", 0)), reset=reset)
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
            message = self.redactor.text(str(error) or type(error).__name__)
            retry_at = 0.0
            if (isinstance(error, OSError) or "connection failed" in message
                    or re.search(r"HTTP (?:408|5[0-9]{2})\b", message)):
                retry_at = time.time() + worker.config["interval"]
            self.store.finish_reconciliation(identifier, message, retry_at, reset=reset)
            if reset:
                LOGGER.warning("Repository=%s id=%s discovery recovery failed: %s", repo, identifier, message)
        return True

    def pause(self, value: bool):
        with self.lock:
            self.store.pause(value)
            self.wake.set()
            self.scheduler_wake.set()

    def patch(self, changes: dict):
        authorization = self.change_authorization() if "agent_id" in changes else contextlib.nullcontext()
        with self.invitation_lock, authorization, self.lock:
            result = self.store.patch(changes)
            if set(changes) & {"invitation_poll_interval", "invitation_manager_enabled", "auto_accept_enabled"}:
                self.invitations_requested = True
            if "repository_discovery_interval" in changes:
                self.discovery_requested = True
            self.access_wake.set()
            if changes.keys() - (STORAGE_SETTINGS | {"max_concurrent_jobs"}):
                self.request_poll()
            self.wake.set()
        if changes.keys() & STORAGE_SETTINGS:
            self.disk.sample(result)
            if self.garbage:
                self.garbage.wake.set()
        return result

    def register(self, repo: str):
        with self.admission_lock:
            result = self.store.register(repo)
        self.request_repository_refresh()
        return result

    def remove(self, repo: str):
        with self.change_authorization():
            self.store.remove(repo)
        self.request_poll()

    def retry(self, job_id: int):
        with self.lock:
            self.store.retry(job_id)
            self.wake.set()

    @contextlib.contextmanager
    def context_guard(self, *resources: ResourceLocation) -> Iterator[None]:
        # A PR operation may lock issue branches after locking the PR. Issue
        # locks are taken in key order. All precede the publication gate and
        # any database write. Codex execution holds none of these locks.
        keys = set()
        for repo, kind, number in resources:
            if isinstance(repo, int):
                repository = f"@{repo}"
            else:
                identifier = self.store.repository_identity(repo)
                repository = f"@{identifier}" if identifier is not None else repo.lower()
            keys.add((repository, kind, number))
        locks = [self.resource_lock(key) for key in sorted(keys)]
        with contextlib.ExitStack() as stack:
            for lock in locks:
                stack.enter_context(lock)
            yield

    def resource_lock(self, key: tuple[str, str, int]) -> threading.RLock:
        with self.context_locks_guard:
            return self.context_locks.setdefault(key, threading.RLock())

    @contextlib.contextmanager
    def checkout_deletion_guard(self, checkout: Checkout) -> Iterator[bool]:
        identifier, kind, number = checkout.key
        resource = self.resource_lock((f"@{identifier}", kind, number))
        if not resource.acquire(blocking=False):
            yield False
            return
        try:
            # Admission serializes identity changes and discovery resets.
            # The runtime lock also serializes manual retries. Both are held
            # only for the final metadata check and atomic directory rename.
            with self.admission_lock, self.lock:
                yield not self.store.recovery_required(identifier)
        finally:
            resource.release()

    def allowed(self, repo: str):
        return self.store.allowed(repo, self.generations.get(repo))

    def admission_failed(self, repo: str, state: str, error: str) -> None:
        with self.change_authorization():
            changed = self.store.admission(repo, self.generations.get(repo), state, self.redactor.text(error))
        if changed:
            self.request_repository_refresh()
        self.wake.set()

    def unrestricted(self, repo: str) -> bool:
        return self.store.unrestricted(repo, self.generations.get(repo))

    @contextlib.contextmanager
    def change_authorization(self) -> Iterator[None]:
        with self.publication_gate.change_authorization(), self.admission_lock:
            yield

    @contextlib.contextmanager
    def guard(self, repo: str, *, allowed: Callable[[str], bool] | None = None) -> Iterator[None]:
        # Concurrent publishers share the gate. Revocation waits for writes
        # already underway and rechecks apply to every subsequent mutation.
        with self.publication_gate.publish():
            if not (allowed or self.allowed)(repo):
                raise RepositoryRemoved(repo)
            yield

    def publish_schedule(self, worker: DiscoveryWorker) -> None:
        with self.lock:
            self.execution_settings = dict(worker.config)
            self.execution_generations = self.generations
            self.blocked = (worker.errors.keys() & {"poll", "responsibility"}) | worker.verification_blockers
        self.scheduler_wake.set()

    def schedule(self) -> None:
        queue = Queue(self.paths.database, self.changed, initialize=False)
        try:
            while not self.stopping.is_set() and not self.failure:
                self.scheduler_wake.clear()
                while self.claim_job(queue):
                    pass
                retry_at = max(getattr(self.github, "retry_at", 0), self.codex.execution_retry_at if self.codex else 0)
                cooldown = max(0, retry_at - time.time())
                if not self.stopping.is_set():
                    self.scheduler_wake.wait(min(cooldown, 60) if cooldown else 60)
        except Exception as error:
            self.record_failure(error)
            LOGGER.exception("Job scheduler stopped unexpectedly")
        finally:
            self.scheduler.drain()
            queue.db.close()
            self.notify("worker.changed")

    def scheduling_blocker(self, settings: RuntimeSettings) -> str | None:
        if self.failure:
            return "The worker stopped after an error"
        if self.stopping.is_set():
            return "The worker is stopping"
        if self.store.paused():
            return "Execution is paused"
        if getattr(self.github, "retry_at", 0) > time.time():
            return "Waiting for the GitHub API cooldown"
        if self.blocked & {"poll", "responsibility"}:
            return "GitHub discovery failed"
        if not self.execution_settings or settings.agent_id != self.execution_settings["agent_id"]:
            return "Waiting for discovery to refresh issue responsibilities"
        return None

    def execution_blocker(self) -> str | None:
        disk = self.disk.status.execution_blocker
        if disk:
            return disk
        if self.executor is not None:
            return None
        if not self.codex or not self.codex.ready.is_set():
            return "Waiting for the Codex connection"
        if self.codex.execution_retry_at > time.time():
            return "Waiting for the Codex execution cooldown"
        return None

    def checkout_can_recover(self, job: sqlite3.Row) -> bool:
        if job["id"] in self.disk_deferred_jobs:
            return False
        namespace = job["checkout_namespace"] or job["repo"]
        resource = "review-pr" if job["kind"] == "review" else "issue"
        return (self.paths.checkouts / namespace / f"{resource}-{job['issue']}" / ".git").is_dir()

    def require_disk_space(self, *, recovery: bool = False) -> None:
        disk = self.disk.sample(self.store.settings())
        if disk.execution_blocker and not (recovery and disk.recovery_available):
            raise DiskSpaceUnavailable(disk.execution_blocker)

    def claim_job(self, queue: Queue) -> bool:
        settings = self.store.settings()
        self.disk.sample(settings)
        with self.admission_lock, self.lock:
            settings = self.store.settings()
            disk = self.disk.status
            if self.scheduling_blocker(settings):
                return False
            assert self.execution_settings is not None
            config = {**self.execution_settings, **settings.model_dump()}
            return self.scheduler.claim(
                queue, config, self.execution_generations, self.blocked,
                execution_available=self.execution_blocker() is None,
                recovery_available=disk.recovery_available if disk.execution_blocker else True,
                recovery_requires_checkout=self.checkout_can_recover if disk.execution_blocker else None,
            )

    def jobs(self, *, state: str | None, repo: str | None, kind: str | None, offset: int, limit: int) -> dict[str, Any]:
        history = self.store.jobs(state=state, repo=repo, kind=kind, offset=offset, limit=limit)
        queued = [job for job in history["items"] if job["state"] == "queued"]
        if not queued:
            return history
        with self.lock:
            settings = self.store.settings()
            blocker = self.scheduling_blocker(settings)
            generations = self.execution_generations
            blocked = self.blocked
            occupied = self.scheduler.resources()
            cleaning = self.scheduler.cleaning_resources()
            execution_blocker = self.execution_blocker()
            disk = self.disk.status
        queue = Queue(self.paths.database, initialize=False)
        try:
            reasons = queue.scheduling_reasons(
                [job["id"] for job in queued], generations, blocked, occupied,
                slots_full=len(occupied) >= settings.max_concurrent_jobs, execution_blocker=execution_blocker,
                cleaning=cleaning, recovery_available=disk.recovery_available if disk.execution_blocker else True,
                recovery_requires_checkout=self.checkout_can_recover if disk.execution_blocker else None,
                scheduler_blocker=blocker,
            )
        finally:
            queue.db.close()
        for job in queued:
            job["scheduling_reason"] = reasons.get(job["id"], "Waiting for the scheduler")
        return history

    def execute_slot(self, slot: ExecutionSlot) -> None:
        job = slot.job
        queue = Queue(self.paths.database, self.changed, initialize=False, execution_only=True)
        queue.enforce_inventory = True
        generation = job["generation"]
        repo = job["repo"]

        def allowed(name: str) -> bool:
            return (self.store.allowed(name, generation)
                    and self.store.settings().agent_id == slot.config["agent_id"])

        def unrestricted(name: str) -> bool:
            return self.store.unrestricted(name, generation)

        def admission_failed(name: str, state: str, error: str) -> None:
            with self.change_authorization():
                changed = self.store.admission(name, generation, state, self.redactor.text(error))
            if changed:
                self.request_repository_refresh()
            self.wake.set()

        @contextlib.contextmanager
        def mutation_guard(name: str, *, cleanup: bool = False) -> Iterator[None]:
            states = ("cancelled", "superseded") if cleanup else ("running",)

            def publishable(repo: str) -> bool:
                return (allowed(repo) and queue.state(job["id"]) in states
                        and (not slot.progress.get("unrestricted") or unrestricted(repo)))

            resource = (name, job["kind"], job["issue"])
            with self.context_guard(resource), self.guard(name, allowed=publishable):
                yield

        try:
            runner = JobExecution(
                slot.config, self.github, queue, state=self.paths.state, checkouts=self.paths.checkouts,
                executor=self.executor or LocalExecutor(self.redactor, self.changed, self.codex),
                credential_path=self.paths.machine_token, redactor=self.redactor,
                allowed=allowed, mutation_guard=mutation_guard, unrestricted_allowed=unrestricted,
                cleanup_guard=partial(mutation_guard, cleanup=True),
                admission_failed=admission_failed, context_guard=self.context_guard,
                progress=partial(self.scheduler.update, slot), require_disk_space=self.require_disk_space,
                disk_blocked=lambda: self.disk.status.execution_blocker is not None,
            )
            self.run_slot_workflow(slot, runner, allowed)
        except RepositoryRemoved:
            queue.update(job, "cancelled")
        except DiskSpaceUnavailable:
            if queue.has_result(job):
                with self.lock:
                    if self.disk.status.execution_blocker:
                        self.disk_deferred_jobs.add(job["id"])
            queue.update(job, "queued")
        except (Incompatible, ExecutionLimitActive):
            queue.update(job, "queued")
        except Exception as error:
            queue.update(job, "failed", self.redactor.text(str(error) or type(error).__name__))
        finally:
            try:
                if not allowed(repo):
                    queue.update(job, "cancelled")
                with queue.db:
                    queue.set_setting("rate_retry_at", getattr(self.github, "retry_at", 0))
            finally:
                queue.db.close()

    def run_slot_workflow(self, slot: ExecutionSlot, runner: JobExecution,
                          allowed: Callable[[str], bool]) -> None:
        job = slot.job
        queue = runner.queue
        execute = runner.execute_review if job["kind"] == "review" else runner.execute
        retry_at = 0.0
        while allowed(job["repo"]) and queue.state(job["id"]) == "running":
            remaining = retry_at - time.time()
            if remaining > 0:
                time.sleep(min(remaining, 1))
                continue
            try:
                execute(job)
                return
            except RateLimitError:
                cooldown = getattr(self.github, "retry_at", 0)
                with queue.db:
                    queue.set_setting("rate_retry_at", cooldown)
                if not queue.has_result(job):
                    queue.update(job, "queued")
                    return
                # Keep ownership during a publication cooldown so a drain
                # cannot hand the checkout to another job or installation.
                self.scheduler.update(slot, phase="publication cooldown")
                retry_at = max(time.time() + 1, cooldown)

    def set_unrestricted(self, repo: str | int, enabled: bool) -> None:
        if enabled and not self.identity.allow_unrestricted:
            raise Conflict("Unrestricted execution is disabled for this instance")
        with self.change_authorization():
            self.store.set_unrestricted(repo, enabled)
        self.request_poll()

    def set_monitoring(self, repo: str | int, enabled: bool) -> None:
        with self.change_authorization():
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

    def active_execution(self, slot: dict[str, Any]) -> dict[str, Any]:
        job_id = slot["job_id"]
        directory = self.paths.state / "runs" / str(job_id)
        state, error, execution = self.store.job_execution(job_id)
        attempts = execution.get("attempts", [])
        attempt = attempts[-1] if attempts else {}
        try:
            session = read_record(directory / "codex-session.json")
            telemetry = read_record(directory / "telemetry.json")
        except (OSError, ValueError, ProtocolError):
            session = {}
            telemetry = {}
        current = None
        if slot["phase"] == "executing":
            try:
                current = read_activity(directory, running=True, limit=0)["current"]
            except (OSError, sqlite3.Error, ValueError):
                LOGGER.debug("Could not read live activity for job %s", job_id)
        return {
            **{key: value for key, value in slot.items() if key != "unrestricted"},
            "state": state,
            "error": error,
            "model": telemetry.get("effective_model") or attempt.get("effective_model") or slot["model"],
            "reasoning_effort": telemetry.get("effective_reasoning_effort") or attempt.get("effective_reasoning_effort") or slot["reasoning_effort"],
            "thread_id": session.get("thread_id"),
            "turn_id": session.get("turn_id"),
            "publication_state": execution.get("publication_state"),
            "current_activity": current["summary"] if current else None,
        }

    def status(self) -> dict[str, Any]:
        worker = self.worker
        if worker:
            with worker.snapshot_lock:
                result = dict(worker.snapshot)
        else:
            result = {"phase": "starting", "active_job": None, "errors": {}}
        slots = self.scheduler.snapshot()
        active = slots[0] if slots else None
        settings = self.store.settings()
        limit = settings.max_concurrent_jobs
        paused = self.store.paused()
        if result.get("effective_config") is not None:
            result["effective_config"] = {
                **result["effective_config"], "max_concurrent_jobs": limit,
                **{key: getattr(settings, key) for key in STORAGE_SETTINGS},
            }
        if slots and result["phase"] == "idle":
            result["phase"] = "job execution"
        result.update(
            active_job=active["job_id"] if active else None,
            active=f"{active['repository']}#{active['issue']}" if active else None,
            execution={
                "max_concurrent_jobs": limit,
                "active_count": len(slots),
                "available_slots": max(0, limit - len(slots)),
                "active_jobs": [self.active_execution(slot) for slot in slots],
            },
            heartbeat=self.heartbeat,
            app_server=self.codex.status() if self.codex else {"state": "unavailable"},
            paused=paused and not slots,
            pause_pending=paused and bool(slots),
            poll_requested=self.poll_requested,
            queue=self.store.counts(),
            recent_errors=self.store.recent_errors(),
            running=self.healthy(),
            pid=os.getpid(),
            software=RUNNING_SOFTWARE,
            desired_config=settings.model_dump(),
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
        with self.lock:
            access_errors = dict(self.access_errors)
            failure = self.failure
            failure_recorded_at = self.failure_recorded_at
        errors = dict(result.get("errors", {}))
        timestamps = dict(result.get("error_timestamps", {}))
        for scope, (message, recorded_at) in access_errors.items():
            errors[scope] = message
            timestamps[scope] = recorded_at
        if failure:
            result["phase"] = "failed"
            errors["worker"] = failure
            timestamps["worker"] = failure_recorded_at
        result.update(errors=errors, error_timestamps=timestamps)
        if self.stopping.is_set():
            result["phase"] = "stopping" if result["running"] else "stopped"
        return self.redactor.value(result)

    def record_failure(self, error: Exception) -> None:
        with self.lock:
            self.failure = self.redactor.text(str(error))
            self.failure_recorded_at = time.time()

    def record_access_error(self, scope: str, error: Exception) -> None:
        message = self.redactor.text(str(error))
        with self.lock:
            previous = self.access_errors.get(scope)
            if previous is None or previous[0] != message:
                self.access_errors[scope] = (message, time.time())

    def healthy(self) -> bool:
        return not self.failure and all(thread is not None and thread.is_alive() for thread in (
            self.thread, self.access_thread, self.scheduler_thread,
        ))

    def active_repositories(self) -> dict[int, str]:
        return {slot["repository_id"]: slot["repository"] for slot in self.scheduler.snapshot()}

    @contextlib.contextmanager
    def inventory_guard(self) -> Iterator[None]:
        # Discovery may fetch while an issue poll or Codex execution is active.
        # Only the inventory transaction needs to serialize with issue discovery
        # and job claims; a running job's name migration is deferred.
        with self.cycle_lock, self.change_authorization():
            yield

    def refresh_access(self, github: Any, invitations_due: bool, discovery_due: bool) -> set[int]:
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
                with self.lock:
                    self.access_errors.pop("invitations", None)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
                self.record_access_error("invitations", error)
                LOGGER.warning("Invitation discovery failed: %s", error)
        deferred: set[int] = set()
        if discovery_due:
            try:
                deferred = self.inventory.discover(github, self.inventory_guard(), self.active_repositories)
                with self.lock:
                    self.access_errors.pop("repository discovery", None)
            except (RuntimeError, ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
                self.record_access_error("repository discovery", error)
                LOGGER.warning("Repository discovery failed: %s", error)
            finally:
                self.inventory_initialized.set()
                self.wake.set()
        self.notify("worker.changed")
        return deferred

    def run_access(self) -> None:
        github = self.github
        next_discovery = next_invitations = 0.0
        deferred_repositories: set[int] = set()
        try:
            while not self.stopping.is_set():
                self.access_wake.clear()
                cooldown = getattr(github, "retry_at", 0) - time.time()
                if cooldown > 0:
                    self.access_wake.wait(min(cooldown, 60))
                    continue
                settings = self.store.settings()
                now = time.monotonic()
                with self.lock:
                    discovery_due = self.discovery_requested or now >= next_discovery or bool(deferred_repositories - self.scheduler.repositories())
                    invitations_due = self.invitations_requested or now >= next_invitations
                    self.discovery_requested = self.invitations_requested = False
                if discovery_due:
                    next_discovery = now + settings.repository_discovery_interval
                if invitations_due:
                    next_invitations = now + settings.invitation_poll_interval
                if discovery_due or invitations_due:
                    deferred = self.refresh_access(github, invitations_due, discovery_due)
                    if discovery_due or deferred:
                        deferred_repositories = deferred
                    with self.store.connection() as db:
                        db.execute("INSERT OR REPLACE INTO polling_state VALUES ('rate_retry_at', ?)",
                                   (str(getattr(github, "retry_at", 0)),))
                delay = max(0.1, min(next_discovery, next_invitations) - time.monotonic())
                self.access_wake.wait(min(delay, 60))
        except Exception as error:
            self.record_access_error("repository discovery", error)
            LOGGER.exception("Access scheduler stopped unexpectedly")
            self.inventory_initialized.set()
            self.wake.set()
            self.notify("worker.changed")

    def run(self) -> None:
        queue = Queue(self.paths.database, self.changed, initialize=False)
        queue.enforce_inventory = True
        try:
            github = self.github
            settings = self.store.settings().model_dump()
            worker = DiscoveryWorker({**self.identity.model_dump(), **settings, "repositories": []}, github, queue,
                            state=self.paths.state, checkouts=self.paths.checkouts,
                            credential_path=self.paths.machine_token, redactor=self.redactor,
                            allowed=self.allowed, mutation_guard=self.guard, unrestricted_allowed=self.unrestricted,
                            admission_failed=self.admission_failed, context_guard=self.context_guard,
                            eligibility_guard=self.change_authorization)
            self.worker = worker
            queue.recover_running(self.redactor)
            self.store.recover_reconciliations()
            self.recovered.set()
            if self.garbage:
                self.garbage.wake.set()
            worker.publish_status()
            while not self.stopping.is_set():
                self.wake.clear()
                if not self.inventory_initialized.is_set():
                    self.wake.wait(1)
                    continue
                settings = self.store.settings().model_dump()
                manual = False
                reconciled = False
                collected: dict[tuple[str, int], bool] = {}
                checked: set[str] = set()
                processed_pulls: set[tuple[str, int]] = set()
                try:
                    with self.cycle_lock:
                        if getattr(github, "retry_at", 0) <= time.time():
                            records = self.store.repositories()
                            ready = {record["name"]: record["generation"] for record in records
                                     if record["state"] == "ready" and record["github_id"] is not None and not record["blacklisted"]}
                            registered = list(ready)
                            inventory_changed = ready != self.generations
                            routing_changed = settings["agent_id"] != worker.config["agent_id"]
                            if inventory_changed or routing_changed:
                                self.generations = ready
                                worker.config.update(repositories=registered,
                                                     original_names={row["name"]: row["original_name"] or row["name"] for row in records},
                                                     repository_ids={row["name"]: row["github_id"] for row in records},
                                                     original_url_names={row["name"]: row["original_url_name"] or row["name"] for row in records},
                                                     checkout_namespaces={row["name"]: row["checkout_namespace"] for row in records},
                                                     repository_aliases=self.inventory.aliases())
                                worker.next_responsibility = 0
                                for scope in worker.errors.keys() - ready.keys():
                                    worker.clear_error(scope)
                                worker.verification_blockers.intersection_update(registered)
                            worker.config.update(settings)
                            with self.lock:
                                manual = self.poll_requested
                                self.poll_requested = False
                                if manual:
                                    self.notify("worker.changed")
                        if worker.config["repositories"]:
                            collected, checked, processed_pulls = worker.poll(manual=manual)
                            worker.clear_error("poll")
                        else:
                            # Access discovery wakes the worker when eligible
                            # repositories become available.
                            worker.phase = "idle"
                            worker.next_responsibility = time.monotonic() + settings["interval"]
                            worker.clear_error("poll")
                except Exception as error:
                    worker.record_error("poll", self.redactor.text(str(error)))
                    worker.phase = "rate-limit cooldown" if isinstance(error, RateLimitError) else "idle"
                    LOGGER.error("Poll failed: %s", error)
                    if isinstance(error, RateLimitError) and manual:
                        with self.lock:
                            self.poll_requested = True
                            self.notify("worker.changed")

                self.publish_schedule(worker)
                if worker.config["repositories"]:
                    with self.cycle_lock:
                        reconciled = self.reconcile_requested(worker, collected, checked, processed_pulls)
                    self.publish_schedule(worker)

                with queue.db:
                    queue.set_setting("rate_retry_at", getattr(github, "retry_at", 0))
                worker.publish_status()
                if reconciled and not worker.errors.get("poll") and getattr(github, "retry_at", 0) <= time.time():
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
            self.record_failure(error)
            LOGGER.exception("Worker stopped unexpectedly")
        finally:
            queue.db.close()
            self.notify("worker.changed")

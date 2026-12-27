"""Plan and run conservative checkout cleanup independently of GitHub discovery."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agent_worker_service.checkout_files import (
    STAGING_NAME,
    CheckoutRoot,
    Tree,
    UnsafeCheckout,
    measure,
    read_marker,
)
from agent_worker_service.checkout_git import (
    SHA,
    Artifact,
    CheckoutGit,
    artifact_policy,
    find_artifacts,
    recognized_artifact,
)
from agent_worker_service.checkout_inventory import (
    MAX_ID,
    NAME,
    RESOURCE,
    STABLE,
    Checkout,
    CheckoutInventory,
    History,
    Repository,
)
from agent_worker_service.config import Paths, RuntimeSettings
from agent_worker_service.context import branch_name
from agent_worker_service.github_client import GitHub
from agent_worker_service.redaction import Redactor
from agent_worker_service.scheduler import JobScheduler
from agent_worker_service.storage import DiskMonitor
from agent_worker_service.store import Conflict, Store

LOGGER = logging.getLogger("agent_worker_service.workflow")
PREVIEW_LIFETIME = 600
PRESSURE_COOLDOWN = 60
Target = tuple[tuple[str, ...], tuple[int, int], str]
CANDIDATE_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    subprocess.SubprocessError,
    KeyError,
    TypeError,
    sqlite3.Error,
)


@dataclass(frozen=True)
class Request:
    trigger: str
    bypass_retention: bool = False
    targets: frozenset[Target] | None = None

    def includes(self, parts: tuple[str, ...], tree: Tree) -> bool:
        return self.targets is None or (parts, tree.identity, tree.revision) in self.targets


@dataclass
class Totals:
    scanned_checkouts: int = 0
    checkout_bytes: int = 0
    protected_checkouts: int = 0
    protected_bytes: int = 0
    eligible_checkouts: int = 0
    reclaimable_checkout_bytes: int = 0
    eligible_artifacts: int = 0
    reclaimable_artifact_bytes: int = 0
    removed_checkouts: int = 0
    removed_artifacts: int = 0
    estimated_reclaimed_bytes: int = 0
    reasons: Counter = field(default_factory=Counter)
    diagnostics: list[str] = field(default_factory=list)
    errors: int = 0
    targets: set[Target] = field(default_factory=set)

    def snapshot(self) -> dict:
        # dataclasses.asdict treats Counter as an iterable of pairs.
        fields = {key: value for key, value in vars(self).items() if key != "targets"}
        return {
            **fields,
            "reasons": dict(self.reasons),
            "diagnostics": list(self.diagnostics),
        }


@dataclass
class Candidate:
    tree: Tree | None = None
    history: History | None = None
    complete: bool = False
    artifacts: list[Artifact] = field(default_factory=list)
    reason: str = ""


class RemoteCheckout:
    def __init__(self, github: GitHub, checkout: Checkout) -> None:
        self.github = github
        repository = checkout.repository
        assert repository is not None
        self.repository = repository
        self.path = f"repos/{repository.remote}"
        self.metadata = github.api(self.path)
        if self.metadata.get("id") != repository.identifier:
            raise UnsafeCheckout("GitHub repository identity does not match the checkout")

    def pull(self, number: int) -> dict:
        if type(number) is not int or not 0 < number <= MAX_ID:
            raise UnsafeCheckout("Invalid associated pull request")
        pull = self.github.api(f"{self.path}/pulls/{number}")
        if (
            pull.get("number") != number
            or (pull.get("base", {}).get("repo") or {}).get("id") != self.repository.identifier
        ):
            raise UnsafeCheckout("GitHub returned an unrelated pull request")
        return pull

    def obsolete(self, checkout: Checkout, history: History) -> tuple[bool, dict | None]:
        if checkout.kind == "review":
            if history.jobs[0]["state"] != "reviewed":
                return False, None
            return True, self.pull(checkout.number)
        latest = history.jobs[0]
        pull_number = history.pull or (json.loads(latest["context"]).get("pull_request") or {}).get("number")
        pull = self.pull(pull_number) if pull_number is not None else None
        if pull and (
            pull.get("head", {}).get("ref") != branch_name(checkout.number)
            or (pull.get("head", {}).get("repo") or {}).get("id") != self.repository.identifier
        ):
            raise UnsafeCheckout("Associated pull request does not match the implementation branch")
        if latest["state"] == "done" or (pull and pull.get("merged_at")) or not self.repository.monitored:
            return True, pull
        issue = self.github.api(f"{self.path}/issues/{checkout.number}")
        return (
            issue.get("number") == checkout.number and issue.get("state") == "closed",
            pull,
        )

    def published_commits(self, git: CheckoutGit, checkout: Checkout, pull: dict | None) -> bool:
        commits, tags = git.commits_and_tags()
        if not commits:
            return False
        if tags:
            refs = self.github.items(f"{self.path}/git/matching-refs/tags")
            remote_tags = {ref["ref"]: ref["object"]["sha"] for ref in refs}
            if any(remote_tags.get(ref) != sha for ref, sha in tags.items()):
                return False
        branches = self.github.items(f"{self.path}/branches")
        tips = {branch["name"]: branch["commit"]["sha"] for branch in branches}
        relevant = {
            tips.get(self.metadata.get("default_branch")),
            tips.get(branch_name(checkout.number)),
        }
        if pull:
            relevant.update(pull[side].get("sha") for side in ("base", "head"))
        trusted = {
            sha for sha in set(tips.values()) | relevant if isinstance(sha, str) and SHA.fullmatch(sha)
        }
        remaining = git.commit_tips(commits - git.locally_reachable(trusted, commits))
        # A newly advanced remote branch may not exist in the local object
        # database. Verify ancestry on GitHub without fetching or writing.
        comparable = sorted(trusted - commits)
        comparable = sorted(comparable, key=lambda sha: sha not in relevant)
        if len(remaining) > 16:
            return False
        return all(self.remote_ancestor(sha, comparable[:8]) for sha in sorted(remaining))

    def remote_ancestor(self, sha: str, tips: list[str]) -> bool:
        for tip in tips:
            comparison = self.github.api(f"{self.path}/compare/{sha}...{tip}")
            if (
                comparison.get("status") in {"ahead", "identical"}
                and comparison.get("merge_base_commit", {}).get("sha") == sha
            ):
                return True
        return False


class GarbageCollector:
    def __init__(
        self,
        paths: Paths,
        store: Store,
        github: GitHub,
        scheduler: JobScheduler,
        disk: DiskMonitor,
        redactor: Redactor,
        notify: Callable[[str], None],
        deletion_guard: Callable[[Checkout], AbstractContextManager[bool]],
        stopping: threading.Event,
        recovered: threading.Event,
    ) -> None:
        self.paths = paths
        self.store = store
        self.github = github
        self.scheduler = scheduler
        self.disk = disk
        self.redactor = redactor
        self.notify = notify
        self.deletion_guard = deletion_guard
        self.stopping = stopping
        self.recovered = recovered
        self.inventory = CheckoutInventory(store)
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.request: Request | None = None
        self.operation: dict | None = None
        self.preview: dict | None = None
        self.preview_targets: frozenset[Target] = frozenset()
        self.metrics: dict | None = None
        self.last_result = self.read_last_result()
        self.last_scan = 0.0

    def read_last_result(self) -> dict | None:
        try:
            with self.store.connection() as db:
                row = db.execute(
                    "SELECT value FROM polling_state WHERE key='last_garbage_collection'"
                ).fetchone()
            return json.loads(row[0]) if row else None
        except (sqlite3.Error, ValueError):
            LOGGER.exception("Could not read the previous garbage collection result")
            return None

    def view(self) -> dict:
        with self.lock:
            return self.redactor.value(
                {
                    **self.disk.status.view(),
                    "operation": self.operation,
                    "preview": self.preview,
                    "inventory": self.metrics,
                    "last_result": self.last_result,
                }
            )

    def request_preview(self, bypass_retention: bool) -> None:
        with self.lock:
            if self.operation is not None:
                raise Conflict("A storage operation is already in progress")
            self.preview = None
            self.preview_targets = frozenset()
            self.queue(Request("preview", bypass_retention))
        self.announce()

    def request_cleanup(self, preview_id: str) -> None:
        with self.lock:
            if self.operation is not None:
                raise Conflict("A storage operation is already in progress")
            if (
                self.preview is None
                or self.preview["id"] != preview_id
                or self.preview["expires_at"] < time.time()
            ):
                raise Conflict("Request a new cleanup preview before confirming")
            self.queue(Request("manual", self.preview["bypass_retention"], self.preview_targets))
            self.preview = None
            self.preview_targets = frozenset()
        self.announce()

    def queue(self, request: Request) -> None:
        self.request = request
        self.operation = {
            "trigger": request.trigger,
            "phase": "requested",
            "scanned_checkouts": 0,
        }
        LOGGER.info("Checkout storage operation requested: %s", request.trigger)
        self.wake.set()

    def announce(self) -> None:
        self.notify("storage.changed")

    def next_request(self, settings: RuntimeSettings, now: float) -> Request | None:
        with self.lock:
            if self.request:
                return self.take_request()
            if self.stopping.is_set():
                return None
            last = self.last_result or {}
            elapsed = now - last.get("finished_at", 0)
            pressure_delay = PRESSURE_COOLDOWN
            if last.get("trigger") == "disk pressure":
                pressure_delay = max(pressure_delay, settings.gc_interval)
            trigger = None
            if settings.automatic_gc_enabled:
                if self.disk.status.level == "critical":
                    if elapsed >= pressure_delay:
                        trigger = "disk pressure"
                elif elapsed >= settings.gc_interval:
                    trigger = "automatic"
            if trigger is None and now - self.last_scan >= max(60, min(settings.gc_interval, 3600)):
                trigger = "inventory"
            if trigger is None:
                return None
            self.queue(Request(trigger))
            return self.take_request()

    def take_request(self) -> Request:
        assert self.request is not None
        request = self.request
        self.request = None
        return request

    def run(self) -> None:
        while not self.stopping.is_set():
            self.wake.clear()
            if not self.recovered.is_set():
                self.wake.wait(1)
                continue
            delay = 5
            try:
                settings = self.store.settings()
                delay = min(delay, settings.gc_interval)
                request = self.next_request(settings, time.time())
                if request:
                    self.announce()
                    self.perform(request, settings)
            except (sqlite3.Error, OSError, ValueError):
                LOGGER.exception("Could not run checkout storage maintenance")
            self.wake.wait(delay)

    def perform(self, request: Request, settings: RuntimeSettings) -> None:
        totals = Totals()
        remove = request.trigger not in {"preview", "inventory"}
        self.progress(request, totals)
        LOGGER.info("Checkout storage operation started: %s", request.trigger)
        try:
            with closing(CheckoutRoot(self.paths.checkouts)) as root:
                self.scan(root, request, settings, totals, remove=remove)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            self.diagnostic(
                totals,
                f"Could not finish scanning checkout storage: {error}",
                error=True,
            )
        finally:
            try:
                current_settings = self.store.settings()
            except sqlite3.Error:
                current_settings = settings
            disk = self.disk.sample(current_settings)
            now = time.time()
            result = {
                **totals.snapshot(),
                "trigger": request.trigger,
                "finished_at": now,
                "available_bytes": (disk.checkout.available_bytes if disk.checkout else None),
                "state_available_bytes": (disk.state.available_bytes if disk.state else None),
                "interrupted": self.stopping.is_set(),
                "skipped_targets": (
                    len(request.targets) - totals.removed_checkouts - totals.removed_artifacts
                    if request.targets is not None
                    else 0
                ),
            }
            if remove:
                self.persist_result(result)
            with self.lock:
                if not request.bypass_retention:
                    self.metrics = result
                    self.last_scan = now
                if remove:
                    self.last_result = result
                    if request.bypass_retention:
                        self.last_scan = 0
                if request.trigger == "preview" and not self.stopping.is_set():
                    self.preview = {
                        **result,
                        "id": uuid4().hex,
                        "expires_at": now + PREVIEW_LIFETIME,
                        "bypass_retention": request.bypass_retention,
                    }
                    self.preview_targets = frozenset(totals.targets)
                self.operation = None
            self.announce()
            LOGGER.info(
                "Checkout storage operation completed: %s, checkouts=%s artifacts=%s "
                "estimated_reclaimed_bytes=%s protected=%s errors=%s",
                request.trigger,
                totals.removed_checkouts,
                totals.removed_artifacts,
                totals.estimated_reclaimed_bytes,
                totals.protected_checkouts,
                totals.errors,
            )

    def persist_result(self, result: dict) -> None:
        try:
            with self.store.connection() as db:
                db.execute(
                    "REPLACE INTO polling_state VALUES ('last_garbage_collection', ?)",
                    (json.dumps(self.redactor.value(result)),),
                )
        except sqlite3.Error:
            LOGGER.exception("Could not save garbage collection result")

    def progress(self, request: Request, totals: Totals, checkout: str | None = None) -> None:
        with self.lock:
            self.operation = {
                "trigger": request.trigger,
                "phase": "running",
                "checkout": checkout,
                "scanned_checkouts": totals.scanned_checkouts,
                "removed_checkouts": totals.removed_checkouts,
                "removed_artifacts": totals.removed_artifacts,
            }
        self.announce()

    def diagnostic(self, totals: Totals, message: str, *, error: bool = False) -> None:
        if error:
            totals.errors += 1
        LOGGER.log(logging.WARNING if error else logging.INFO, "%s", message)
        if len(totals.diagnostics) < 30:
            totals.diagnostics.append(self.redactor.text(message))

    def scan(
        self,
        root: CheckoutRoot,
        request: Request,
        settings: RuntimeSettings,
        totals: Totals,
        *,
        remove: bool,
    ) -> None:
        namespaces = self.inventory.namespaces()
        now = time.time()
        for checkout in self.checkouts(root, namespaces, totals, remove=remove):
            if self.stopping.is_set():
                break
            self.progress(request, totals, checkout.name)
            totals.scanned_checkouts += 1
            if checkout.repository is None:
                self.inspect_unowned(root, checkout, totals)
                continue
            # Reserve only during a deletion run. A preview is advisory and
            # reads an inactive checkout without delaying its next job.
            if remove:
                with self.scheduler.reserve_checkout(checkout.key) as reserved:
                    self.inspect(
                        root,
                        checkout,
                        settings,
                        request,
                        totals,
                        now,
                        reserved=reserved,
                        remove=True,
                    )
            else:
                inactive = checkout.key not in self.scheduler.resources()
                self.inspect(
                    root,
                    checkout,
                    settings,
                    request,
                    totals,
                    now,
                    reserved=inactive,
                    remove=False,
                )

    def checkouts(
        self,
        root: CheckoutRoot,
        namespaces: dict[str, Repository | None],
        totals: Totals,
        *,
        remove: bool,
    ) -> Iterator[Checkout]:
        for first in sorted(os.listdir(root.fd)):
            if self.stopping.is_set():
                return
            if STAGING_NAME.fullmatch(first):
                self.recover_staging(root, first, totals, remove=remove)
                continue
            stable = STABLE.fullmatch(first)
            if stable and int(stable[1]) <= MAX_ID:
                yield from self.resources(root, (first,), namespaces, totals)
            elif NAME.fullmatch(first) and first not in {".", ".."}:
                try:
                    with root.open((first,)) as owner:
                        repositories = os.listdir(owner)
                except (OSError, UnsafeCheckout) as error:
                    self.diagnostic(totals, f"Skipping checkout namespace {first}: {error}")
                    continue
                for repo in sorted(repositories):
                    if NAME.fullmatch(repo):
                        yield from self.resources(root, (first, repo), namespaces, totals)
                    else:
                        self.diagnostic(
                            totals,
                            f"Skipping unrecognized checkout namespace {first}/{repo}",
                        )
            else:
                self.diagnostic(totals, f"Skipping unrecognized checkout namespace {first}")

    def resources(
        self,
        root: CheckoutRoot,
        parts: tuple[str, ...],
        namespaces: dict[str, Repository | None],
        totals: Totals,
    ) -> Iterator[Checkout]:
        repository = namespaces.get("/".join(parts).lower())
        try:
            with root.open(parts) as fd:
                names = os.listdir(fd)
        except (OSError, UnsafeCheckout) as error:
            self.diagnostic(totals, f"Skipping checkout namespace {'/'.join(parts)}: {error}")
            return
        for name in sorted(names):
            resource = RESOURCE.fullmatch(name)
            if resource and int(resource[2]) <= MAX_ID:
                yield Checkout(
                    parts + (name,),
                    "review" if resource[1] == "review-pr" else "issue",
                    int(resource[2]),
                    repository,
                )
            else:
                self.diagnostic(
                    totals,
                    f"Skipping unrecognized checkout path {'/'.join((*parts, name))}",
                )

    def recover_staging(self, root: CheckoutRoot, name: str, totals: Totals, *, remove: bool) -> None:
        try:
            with root.open((name,)) as fd:
                entries = set(os.listdir(fd))
                if not entries:
                    if remove:
                        root.clear_stage(name, fd)
                    return
                journal = json.loads(read_marker(fd, "restore.json", 65536))
                original = "/".join(journal["original"])
                if entries == {"restore.json"}:
                    if remove:
                        root.clear_stage(name, fd)
                    return
                for payload in entries & {"pending", "ready"}:
                    with root.open((name, payload)) as staged_fd:
                        staged = measure(staged_fd, root.mount)
                    totals.checkout_bytes += staged.bytes
                    totals.protected_bytes += staged.bytes
                if entries != {"restore.json", "ready"}:
                    raise UnsafeCheckout(
                        f"Interrupted cleanup for {original}; inspect the staged data before restoring it"
                    )
                if list(staged.identity) != journal["identity"] or staged.revision != journal["revision"]:
                    raise UnsafeCheckout(f"Partial cleanup for {original}; inspect the remaining staged data")
                if remove:
                    root.purge(fd)
                    root.clear_stage(name, fd)
                    totals.checkout_bytes -= staged.bytes
                    totals.protected_bytes -= staged.bytes
                    totals.estimated_reclaimed_bytes += staged.bytes
                    self.diagnostic(totals, f"Finished interrupted cleanup of {original}")
        except CANDIDATE_ERRORS as error:
            self.diagnostic(totals, f"Staged checkout data at {name}: {error}", error=True)

    def inspect_unowned(self, root: CheckoutRoot, checkout: Checkout, totals: Totals) -> None:
        candidate = Candidate(reason="Repository identity is unknown or ambiguous")
        try:
            with root.open(checkout.parts) as fd:
                candidate.tree = measure(fd, root.mount, checkout=True)
        except CANDIDATE_ERRORS as error:
            self.diagnostic(totals, f"Skipping {checkout.name}: {error}", error=True)
        self.record_candidate(checkout, candidate, totals)

    def inspect(
        self,
        root: CheckoutRoot,
        checkout: Checkout,
        settings: RuntimeSettings,
        request: Request,
        totals: Totals,
        now: float,
        *,
        reserved: bool,
        remove: bool,
    ) -> None:
        candidate = Candidate()
        try:
            self.assess(
                root,
                checkout,
                settings,
                request,
                totals,
                now,
                candidate,
                inactive=reserved,
            )
        except CANDIDATE_ERRORS as error:
            candidate.reason = f"Could not safely verify checkout: {error}"
            self.diagnostic(
                totals,
                f"Skipping complete cleanup of {checkout.name}: {error}",
                error=True,
            )
        self.record_candidate(checkout, candidate, totals)
        if request.trigger == "preview":
            if candidate.complete and candidate.tree:
                totals.targets.add((checkout.parts, candidate.tree.identity, candidate.tree.revision))
            else:
                totals.targets.update(
                    (
                        checkout.parts + artifact.parts,
                        artifact.tree.identity,
                        artifact.tree.revision,
                    )
                    for artifact in candidate.artifacts
                )
        if not remove or self.stopping.is_set():
            return
        if candidate.complete and candidate.tree and request.includes(checkout.parts, candidate.tree):
            if self.remove(root, checkout, (), candidate.tree, candidate, totals, settings, request):
                totals.removed_checkouts += 1
                totals.checkout_bytes -= candidate.tree.bytes
                totals.reclaimable_checkout_bytes -= candidate.tree.bytes
                totals.eligible_checkouts -= 1
            return
        for artifact in candidate.artifacts:
            if self.stopping.is_set():
                break
            if not request.includes(checkout.parts + artifact.parts, artifact.tree):
                continue
            if self.remove(
                root,
                checkout,
                artifact.parts,
                artifact.tree,
                candidate,
                totals,
                settings,
                request,
            ):
                totals.removed_artifacts += 1
                totals.checkout_bytes -= artifact.tree.bytes
                if candidate.complete:
                    totals.reclaimable_checkout_bytes -= artifact.tree.bytes
                else:
                    totals.reclaimable_artifact_bytes -= artifact.tree.bytes
                    totals.eligible_artifacts -= 1
                    if candidate.reason:
                        totals.protected_bytes -= artifact.tree.bytes

    def assess(
        self,
        root: CheckoutRoot,
        checkout: Checkout,
        settings: RuntimeSettings,
        request: Request,
        totals: Totals,
        now: float,
        candidate: Candidate,
        *,
        inactive: bool,
    ) -> None:
        with root.open(checkout.parts) as fd:
            candidate.tree = measure(fd, root.mount, checkout=True)
            if not inactive:
                candidate.reason = "Checkout is in use by an active job"
                return
            history = self.inventory.history(checkout)
            candidate.history = history
            protection = history.recovery_protection(self.paths.state, checkout.kind)
            if protection:
                candidate.reason = protection
                return
            if not history.jobs:
                candidate.reason = "Checkout has no matching job history"
                return
            if ".git" not in os.listdir(fd):
                candidate.reason = "Checkout lacks independent Git metadata"
                return
            with TemporaryDirectory(prefix="gc-git-", dir=self.paths.state) as scratch:
                git = CheckoutGit(fd, root.mount, Path(scratch))
                self.assess_git(
                    root,
                    checkout,
                    settings,
                    request,
                    totals,
                    now,
                    candidate,
                    history,
                    git,
                )

    def assess_git(
        self,
        root: CheckoutRoot,
        checkout: Checkout,
        settings: RuntimeSettings,
        request: Request,
        totals: Totals,
        now: float,
        candidate: Candidate,
        history: History,
        git: CheckoutGit,
    ) -> None:
        assert candidate.tree is not None
        assert checkout.repository is not None
        if git.origin not in checkout.repository.aliases:
            candidate.reason = "Git origin does not match repository history"
            return
        ignored = git.ignored()
        artifacts, diagnostics = find_artifacts(root, checkout.parts, ignored, git.tracked())
        for diagnostic in diagnostics:
            self.diagnostic(totals, f"{checkout.name}: {diagnostic}")
        candidate.artifacts = [
            artifact
            for artifact in artifacts
            if request.bypass_retention
            or now - max(history.last_activity, artifact.tree.activity)
            >= settings.artifact_retention_hours * 3600
        ]
        if candidate.tree.nested_repository:
            candidate.reason = "Checkout contains a nested Git repository"
            return
        artifact_paths = ["/".join(artifact.parts) + "/" for artifact in artifacts]
        if any(
            not any(path.startswith(prefix) for prefix in artifact_paths)
            for path in candidate.tree.git_placeholders
        ):
            candidate.reason = "Checkout contains unrecognized .git files"
            return
        branch = branch_name(checkout.number) if checkout.kind == "issue" else ""
        candidate.reason = git.complete_protection(ignored, artifacts, branch=branch) or ""
        if candidate.reason:
            return
        # Complete removal also removes its artifacts. Honor their
        # independent retention even when checkout retention is shorter.
        if not request.bypass_retention and (
            now - max(history.last_activity, candidate.tree.activity)
            < settings.checkout_retention_hours * 3600
            or len(candidate.artifacts) != len(artifacts)
        ):
            candidate.reason = "Checkout or development artifact retention has not expired"
            return
        remote = RemoteCheckout(self.github, checkout)
        obsolete, pull = remote.obsolete(checkout, history)
        if not obsolete:
            candidate.reason = "Issue or pull request still needs this checkout"
            return
        if not remote.published_commits(git, checkout, pull):
            candidate.reason = "Checkout may contain unpublished local commits or tags"
            return
        if remote.github.api(remote.path).get("id") != checkout.key[0]:
            raise UnsafeCheckout("GitHub repository identity changed during verification")
        candidate.complete = True

    def record_candidate(self, checkout: Checkout, candidate: Candidate, totals: Totals) -> None:
        size = candidate.tree.bytes if candidate.tree else 0
        totals.checkout_bytes += size
        if candidate.complete:
            totals.eligible_checkouts += 1
            totals.reclaimable_checkout_bytes += size
        else:
            totals.eligible_artifacts += len(candidate.artifacts)
            totals.reclaimable_artifact_bytes += sum(artifact.tree.bytes for artifact in candidate.artifacts)
            if candidate.reason:
                totals.protected_checkouts += 1
                totals.protected_bytes += size
                # Keep the displayed reason groups bounded even in a large inventory.
                group = (
                    " ".join(candidate.reason.split()[2:])
                    if candidate.reason.startswith("Job #")
                    else candidate.reason
                )
                if group in totals.reasons or len(totals.reasons) < 20:
                    totals.reasons[group] += 1
                LOGGER.info("Preserving checkout %s: %s", checkout.name, candidate.reason)

    def remove(
        self,
        root: CheckoutRoot,
        checkout: Checkout,
        artifact: tuple[str, ...],
        tree: Tree,
        candidate: Candidate,
        totals: Totals,
        settings: RuntimeSettings,
        request: Request,
    ) -> bool:
        parts = checkout.parts + artifact
        try:
            validate = self.verify_artifact(root, checkout, artifact) if artifact else None
            with self.deletion_guard(checkout) as eligible:
                if (
                    not eligible
                    or self.stopping.is_set()
                    or not self.retention_current(settings, request)
                    or self.inventory.history(checkout, check_identity=True) != candidate.history
                ):
                    self.diagnostic(
                        totals,
                        f"Skipping {'/'.join(parts)}: eligibility changed during cleanup",
                    )
                    return False
                if validate is not None:
                    validate()
                staged = root.stage(parts, tree)
            # Recursive verification and removal run after releasing the
            # admission lock. The resource reservation still blocks job claims.
            root.finish(staged, parts, tree, checkout=not artifact, validate=validate)
            totals.estimated_reclaimed_bytes += tree.bytes
            LOGGER.info(
                "Removed %s %s (repository_id=%s, estimated_bytes=%s)",
                "artifact" if artifact else "checkout",
                "/".join(parts),
                checkout.key[0],
                tree.bytes,
            )
            return True
        except CANDIDATE_ERRORS as error:
            self.diagnostic(totals, f"Cleanup error for {'/'.join(parts)}: {error}", error=True)
            return False

    def verify_artifact(
        self, root: CheckoutRoot, checkout: Checkout, artifact: tuple[str, ...]
    ) -> Callable[[], None]:
        policy = artifact_policy(root, checkout.parts, artifact)
        with (
            root.open(checkout.parts) as fd,
            TemporaryDirectory(prefix="gc-git-", dir=self.paths.state) as scratch,
        ):
            git = CheckoutGit(fd, root.mount, Path(scratch))
            assert checkout.repository is not None
            path = "/".join(artifact) + "/"
            tracked = git.tracked()
            if (
                git.origin not in checkout.repository.aliases
                or path not in git.ignored()
                or any(name.startswith(path) for name in tracked)
            ):
                raise UnsafeCheckout("Development artifact is no longer ignored or contains tracked files")
            parent = path[: -len(artifact[-1]) - 1]
            with (
                root.open(checkout.parts + artifact[:-1]) as parent_fd,
                root.open(checkout.parts + artifact) as target,
            ):
                if not recognized_artifact(target, artifact[-1], parent_fd, parent, tracked, root.mount):
                    raise UnsafeCheckout("Development artifact markers changed during cleanup")

        def validate() -> None:
            if artifact_policy(root, checkout.parts, artifact) != policy:
                raise UnsafeCheckout("Git index or ignore rules changed during artifact cleanup")

        return validate

    def retention_current(self, settings: RuntimeSettings, request: Request) -> bool:
        current = self.store.settings()
        if request.trigger in {"automatic", "disk pressure"} and not current.automatic_gc_enabled:
            return False
        return request.bypass_retention or (
            current.checkout_retention_hours == settings.checkout_retention_hours
            and current.artifact_retention_hours == settings.artifact_retention_hours
        )

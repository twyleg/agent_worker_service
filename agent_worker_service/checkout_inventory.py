"""Associate checkout paths with stable repository and job history."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_worker_service.queue import ResourceKey
from agent_worker_service.store import Store

NAME = re.compile(r"[A-Za-z0-9_.-]+")
STABLE = re.compile(r"@([1-9][0-9]{0,18})")
RESOURCE = re.compile(r"(issue|review-pr)-([1-9][0-9]{0,18})")
MAX_ID = 2**63 - 1


def github_name(name: str) -> bool:
    parts = name.split("/")
    return len(parts) == 2 and all(NAME.fullmatch(part) and part not in {".", ".."} for part in parts)


@dataclass(frozen=True)
class Repository:
    identifier: int
    name: str
    remote: str
    namespace: str
    aliases: frozenset[str]
    monitored: bool


@dataclass(frozen=True)
class Checkout:
    parts: tuple[str, ...]
    kind: str
    number: int
    repository: Repository | None

    @property
    def key(self) -> ResourceKey:
        assert self.repository is not None
        return self.repository.identifier, self.kind, self.number

    @property
    def name(self) -> str:
        return "/".join(self.parts)


@dataclass(frozen=True)
class History:
    jobs: tuple[dict[str, Any], ...]
    pull: int | None
    last_activity: float

    def recovery_protection(self, state: Path, kind: str) -> str | None:
        for job in self.jobs:
            status = job["state"]
            if status in {"queued", "running"}:
                return f"Job #{job['id']} is {status}"
            execution = json.loads(job["execution"] or "{}")
            attempts = execution.get("attempts", [])
            publication = execution.get("publication_state")
            if attempts and attempts[-1]["state"] in {"running", "interrupted"}:
                return f"Job #{job['id']} has an interrupted execution"
            if publication in {
                "pending",
                "publication pending",
                "update pending",
                "interrupted",
                "running",
            }:
                return f"Job #{job['id']} has pending execution or publication recovery"
            if status in {"failed", "waiting"}:
                return f"Job #{job['id']} is {status} and may need its local work"
            result = "review-result.json" if kind == "review" else "result.json"
            saved = state / "runs" / str(job["id"]) / result
            try:
                saved.lstat()
            except FileNotFoundError:
                continue
            context = json.loads(job["context"])
            marker = context.get("publication") or {}
            published = publication in {"done", "review", "reviewed", "waiting"} or (
                marker.get("fingerprint") == job["fingerprint"]
                and marker.get("state") in {"done", "review", "waiting"}
            )
            if not published and not (kind == "review" and status == "reviewed"):
                return f"Job #{job['id']} has an unpublished saved result"
        return None


class CheckoutInventory:
    def __init__(self, store: Store) -> None:
        self.store = store

    def namespaces(self) -> dict[str, Repository | None]:
        with self.store.connection() as db:
            aliases: dict[int, set[str]] = {}
            for identifier, name in db.execute("SELECT github_id, name FROM repository_aliases"):
                aliases.setdefault(identifier, set()).add(name.lower())
            records = db.execute(
                "SELECT github_id, name, last_name, original_name, checkout_namespace, state, blacklisted "
                "FROM repositories WHERE github_id IS NOT NULL"
            ).fetchall()

        configured: dict[str, Repository | None] = {}
        alternatives: dict[str, Repository | None] = {}
        for record in records:
            identifier = record["github_id"]
            remote = record["last_name"] or record["name"]
            if not github_name(remote) or not 0 < identifier <= MAX_ID:
                continue
            namespace = record["checkout_namespace"] or f"@{identifier}"
            names = aliases.get(identifier, set()) | {remote.lower()}
            if record["original_name"]:
                names.add(record["original_name"].lower())
            repository = Repository(
                identifier,
                record["name"],
                remote,
                namespace,
                frozenset(names),
                record["state"] == "ready" and not record["blacklisted"],
            )
            if namespace == f"@{identifier}" or github_name(namespace):
                configured[namespace.lower()] = repository if namespace.lower() not in configured else None
            alternatives[f"@{identifier}"] = repository
            for name in names:
                if github_name(name):
                    alternatives[name] = repository if name not in alternatives else None
        return {**alternatives, **configured}

    def history(self, checkout: Checkout, *, check_identity: bool = False) -> History:
        repository = checkout.repository
        assert repository is not None
        if check_identity and self.namespaces().get("/".join(checkout.parts[:-1]).lower()) != repository:
            raise ValueError("Repository identity or checkout namespace changed during cleanup")
        with self.store.connection() as db:
            jobs = tuple(
                dict(row)
                for row in db.execute(
                    """
                SELECT id, state, execution, context, fingerprint,
                    (SELECT MAX(recorded_at) FROM job_events WHERE job_id=jobs.id) AS last_activity
                FROM jobs WHERE repo=? AND issue=? AND kind=? ORDER BY id DESC
                """,
                    (repository.name, checkout.number, checkout.kind),
                )
            )
            association = (
                db.execute(
                    "SELECT pull FROM associations WHERE repo=? AND issue=?",
                    (repository.name, checkout.number),
                ).fetchone()
                if checkout.kind == "issue"
                else None
            )
        return History(
            jobs,
            association["pull"] if association else None,
            max((job["last_activity"] or 0 for job in jobs), default=0),
        )

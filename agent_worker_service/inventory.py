"""Authenticated repository inventory and locally persisted invitation decisions."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from agent_worker_service.context import validate_identity, validate_repo
from agent_worker_service.github_client import RateLimitError
from agent_worker_service.protection import (
    Ownership,
    ProtectionStatus,
    RepositoryAdmissionError,
    RepositoryOwner,
    authenticate,
    check_branch_protection,
    positive_id,
    repository_metadata,
    repository_owner,
    require_repository_access,
)
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Conflict, Store

REPOSITORY_HISTORY_TABLES = ("jobs", "responsibilities", "observations", "investigations", "associations")


def github_id(value: Any) -> int:
    identifier = positive_id(value)
    if identifier is None:
        raise ValueError("Invalid GitHub identity")
    return identifier


@dataclass(frozen=True)
class DiscoveredRepository:
    name: str
    full_name: str
    visibility: str
    permissions: dict[str, Any]
    owner: RepositoryOwner
    ownership: Ownership
    protection: ProtectionStatus
    state: str
    error: str


class Inventory:
    def __init__(self, store: Store, identity: dict, redactor: Redactor,
                 write_guard: Callable[[], AbstractContextManager] = contextlib.nullcontext) -> None:
        self.store = store
        self.identity = identity
        self.redactor = redactor
        self.write_guard = write_guard
        with store.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inventory_metadata (key TEXT PRIMARY KEY, value REAL);
                CREATE TABLE IF NOT EXISTS repository_aliases (github_id INTEGER, name TEXT, PRIMARY KEY(github_id, name));
                CREATE TABLE IF NOT EXISTS trusted_inviters (id INTEGER PRIMARY KEY, login TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS invitations (
                    id INTEGER PRIMARY KEY, data TEXT NOT NULL, state TEXT NOT NULL,
                    processed_at REAL, automatic INTEGER, error TEXT NOT NULL DEFAULT ''
                );
            """)

    def last_discovery(self) -> float | None:
        with self.store.connection() as db:
            row = db.execute("SELECT value FROM inventory_metadata WHERE key='discovery'").fetchone()
            return row[0] if row else None

    def fetch_repositories(self, github: Any) -> dict[int, DiscoveredRepository]:
        agent = authenticate(github, self.identity)
        records: dict[int, DiscoveredRepository] = {}
        listed: dict[int, tuple[Any, ...]] = {}
        names: set[str] = set()
        for item in github.get_accessible_repositories():
            identifier = github_id(item["id"])
            name = validate_repo(item["full_name"]).lower()
            if type(item["private"]) is not bool:
                raise ValueError("Invalid GitHub repository visibility")
            identity = (name, item["private"], item.get("permissions") or {}, repository_owner(item),
                        bool(item.get("archived")), bool(item.get("disabled")))
            if identifier in listed:
                if identity != listed[identifier]:
                    raise ValueError("Conflicting GitHub repository records")
                continue
            if name in names:
                raise ValueError("Conflicting GitHub repository names")
            listed[identifier] = identity
            names.add(name)
            records[identifier] = self.assess_repository(github, name, item, agent)
        return records

    def assess_repository(
        self, github: Any, name: str, listed: dict[str, Any], agent: dict[str, Any]
    ) -> DiscoveredRepository:
        metadata = listed
        owner = repository_owner(metadata)
        ownership = owner.ownership(agent)
        protection: ProtectionStatus = "unknown"
        state, error = "ready", ""
        try:
            require_repository_access(name, metadata, ownership == "agent")
            metadata = repository_metadata(github, name)
            owner = repository_owner(metadata)
            ownership = owner.ownership(agent)
            require_repository_access(name, metadata, ownership == "agent")
            if metadata.get("id") != listed["id"]:
                raise RepositoryAdmissionError("Repository identity changed during discovery", "inaccessible")
            protection = check_branch_protection(
                github, name, metadata, agent_owned=ownership == "agent", observe_optional=True
            )
        except RateLimitError:
            raise
        except RepositoryAdmissionError as exc:
            state, error = exc.state, self.redactor.text(str(exc))
            protection = exc.protection
        except RuntimeError as exc:
            # Retry a repository's failed check independently of the rest of the listing.
            state, error = "blocked", self.redactor.text(str(exc))
        permissions = metadata.get("permissions") or {}
        if not isinstance(permissions, dict):
            raise TypeError("Invalid GitHub repository permissions")
        return DiscoveredRepository(
            name, listed["full_name"], "private" if listed["private"] else "public",
            permissions, owner, ownership, protection, state, error,
        )

    def resolve_legacy_repositories(self, github: Any, records: dict[int, DiscoveredRepository]) -> dict[str, int]:
        by_name = {record.name: identifier for identifier, record in records.items()}
        resolved: dict[str, int] = {}
        for legacy in self.store.repositories():
            if legacy["github_id"] is not None or not legacy["unrestricted"]:
                continue
            if legacy["name"] in by_name:
                resolved[legacy["name"]] = by_name[legacy["name"]]
                continue
            # GitHub redirects the old repository URL after a rename. Resolve
            # only previously approved names, and admit only IDs returned by
            # the authenticated repository listing.
            try:
                metadata = github.api(f"repos/{legacy['name']}")
            except RateLimitError:
                raise
            except RuntimeError as error:
                if "HTTP 404" in str(error) or "HTTP 403" in str(error):
                    continue
                raise
            identifier = github_id(metadata["id"])
            if identifier in records:
                resolved[legacy["name"]] = identifier
        return resolved

    @staticmethod
    def bind_legacy_repositories(db: sqlite3.Connection, resolved: dict[str, int]) -> None:
        for name, identifier in resolved.items():
            previous = db.execute("SELECT * FROM repositories WHERE name=? AND github_id IS NULL", (name,)).fetchone()
            if previous is None:
                continue
            if db.execute("SELECT 1 FROM repositories WHERE github_id=?", (identifier,)).fetchone():
                raise Conflict("Multiple legacy records resolve to the same GitHub repository; reconcile their history before monitoring")
            url_name = name
            job = db.execute("SELECT context FROM jobs WHERE repo=? ORDER BY id LIMIT 1", (name,)).fetchone()
            if job:
                url = json.loads(job["context"])["issue"].get("html_url") or ""
                parts = url.removeprefix("https://github.com/").split("/")
                original = "/".join(parts[:2])
                if original.lower() == name:
                    url_name = original
            db.execute("""
                UPDATE repositories SET github_id=?, original_name=?, original_url_name=?,
                    last_name=?, checkout_namespace=? WHERE name=?
            """, (identifier, name, url_name, name, name, name))
            db.execute("INSERT OR IGNORE INTO repository_aliases VALUES (?, ?)", (identifier, name))

    def discover(self, github: Any, admission_lock: AbstractContextManager | None = None,
                 active_repositories: Callable[[], dict[int, str]] = dict) -> set[int]:
        generations = {row["github_id"]: row["generation"] for row in self.store.repositories()}
        records = self.fetch_repositories(github)
        resolved = self.resolve_legacy_repositories(github, records)
        names = {record.name for record in records.values()}
        now = time.time()
        with (admission_lock or contextlib.nullcontext()), self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.bind_legacy_repositories(db, resolved)
            active = active_repositories()
            deferred = {
                identifier for identifier, name in active.items()
                if (identifier in records and records[identifier].name != name)
                or (identifier not in records and name in names)
            }
            if deferred:
                # Revoke moved or reused names immediately. Their history and
                # checkout ownership stay with the occupied slots until cleanup.
                reserved = {active[identifier] for identifier in deferred}
                records = {key: value for key, value in records.items()
                           if key not in deferred and value.name not in reserved}
                names = {record.name for record in records.values()}
            stale = set()
            for row in db.execute("SELECT * FROM repositories").fetchall():
                identifier = row["github_id"]
                target = records.get(identifier)
                if (target and target.name == row["name"] and target.state == "ready"
                        and row["state"] != "ready" and generations.get(identifier) != row["generation"]):
                    # An execution check revoked admission after discovery started.
                    stale.add(identifier)
                    continue
                owner_changed = target and (
                    row["owner_id"], row["owner_type"], row["ownership"]
                ) != (target.owner.id, target.owner.type, target.ownership)
                if row["state"] == "ready" and (
                    not target or target.name != row["name"] or target.state != "ready" or owner_changed
                ):
                    db.execute("UPDATE repositories SET generation=? WHERE name=?", (uuid.uuid4().hex, row["name"]))
                if not target or target.name != row["name"]:
                    db.execute("UPDATE repositories SET state='inaccessible' WHERE name=?", (row["name"],))
            # Vacate names before assigning current names. The same name can
            # belong to a different repository after a transfer or deletion.
            # Park history under its immutable ID until access is restored.
            for row in db.execute("SELECT * FROM repositories WHERE github_id IS NOT NULL").fetchall():
                identifier = row["github_id"]
                target = records.get(identifier)
                if (target and target.name != row["name"]) or (not target and row["name"] in names):
                    self.move_repository(db, row, f"@{identifier}", None)
            for identifier, record in records.items():
                if identifier in stale:
                    continue
                name = record.name
                previous = db.execute("SELECT * FROM repositories WHERE github_id=?", (identifier,)).fetchone()
                named = db.execute("SELECT * FROM repositories WHERE name=?", (name,)).fetchone()
                if previous and previous["name"] != name:
                    if named:
                        # An unresolved legacy registration cannot establish an
                        # identity more reliably than an already known GitHub ID.
                        for table in REPOSITORY_HISTORY_TABLES:
                            if db.execute(f"SELECT 1 FROM {table} WHERE repo=?", (name,)).fetchone():
                                raise Conflict("Repository rename conflicts with unresolved legacy job history")
                        if named["blacklisted"]:
                            db.execute("UPDATE repositories SET blacklisted=1 WHERE github_id=?", (identifier,))
                        db.execute("DELETE FROM repositories WHERE name=? AND github_id IS NULL", (name,))
                    self.move_repository(db, previous, name, record.full_name)
                existing = previous or named
                namespace = existing["checkout_namespace"] if existing else None
                if namespace is None:
                    namespace = (existing["name"] if existing and existing["unrestricted"] else f"@{identifier}")
                db.execute("""
                    INSERT INTO repositories(name, generation, state, error, approved_at, github_id,
                                             visibility, permissions, discovered_at, original_name,
                                             original_url_name, last_name, checkout_namespace,
                                             owner_id, owner_type, owner_login, ownership, branch_protection)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET github_id=excluded.github_id, state=excluded.state,
                        error=excluded.error, visibility=excluded.visibility, permissions=excluded.permissions,
                        discovered_at=excluded.discovered_at, last_name=excluded.last_name,
                        owner_id=excluded.owner_id, owner_type=excluded.owner_type, owner_login=excluded.owner_login,
                        ownership=excluded.ownership, branch_protection=excluded.branch_protection,
                        checkout_namespace=COALESCE(repositories.checkout_namespace, excluded.checkout_namespace),
                        original_name=COALESCE(repositories.original_name, excluded.original_name),
                        original_url_name=COALESCE(repositories.original_url_name, excluded.original_url_name)
                """, (name, uuid.uuid4().hex, record.state, record.error, now, identifier,
                      record.visibility, json.dumps(record.permissions), now, name, record.full_name, name, namespace,
                      record.owner.id, record.owner.type, record.owner.login, record.ownership, record.protection))
                db.execute("INSERT OR IGNORE INTO repository_aliases VALUES (?, ?)", (identifier, name))
            db.execute("REPLACE INTO inventory_metadata VALUES ('discovery', ?)", (now,))
        self.store.notify("repositories.changed")
        self.store.notify("jobs.changed")
        return deferred

    @staticmethod
    def move_repository(db: sqlite3.Connection, previous: sqlite3.Row, name: str, url_name: str | None) -> None:
        old = previous["name"]
        for table in REPOSITORY_HISTORY_TABLES:
            db.execute(f"UPDATE {table} SET repo=? WHERE repo=?", (name, old))
        if url_name is not None:
            for job in db.execute("SELECT id, context FROM jobs WHERE repo=?", (name,)).fetchall():
                context = json.loads(job["context"])
                context["fingerprint_repository"] = previous["original_name"] or old
                context["fingerprint_url_repository"] = previous["original_url_name"] or old
                context["repository"] = name
                db.execute("UPDATE jobs SET context=? WHERE id=?", (json.dumps(context), job["id"]))
        db.execute("UPDATE repositories SET name=? WHERE github_id=?", (name, previous["github_id"]))

    def aliases(self) -> dict[int, list[str]]:
        result: dict[int, list[str]] = {}
        with self.store.connection() as db:
            for identifier, name in db.execute("SELECT github_id, name FROM repository_aliases"):
                result.setdefault(identifier, []).append(name)
        return result

    def trusted(self) -> list[dict]:
        with self.store.connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM trusted_inviters ORDER BY login COLLATE NOCASE")]

    def trust(self, github: Any, login: str, expected_id: int | None = None) -> None:
        authenticate(github, self.identity)
        user = github.api(f"users/{validate_identity(login)}")
        identifier = github_id(user["id"])
        if expected_id is not None and identifier != expected_id:
            raise Conflict("Inviter username no longer identifies the selected GitHub user")
        canonical = validate_identity(user["login"])
        with self.write_guard(), self.store.connection() as db:
            db.execute("REPLACE INTO trusted_inviters VALUES (?, ?)", (identifier, canonical))
        self.store.notify("configuration.changed")

    def untrust(self, identifier: int) -> None:
        with self.write_guard(), self.store.connection() as db:
            db.execute("DELETE FROM trusted_inviters WHERE id=?", (identifier,))
        self.store.notify("configuration.changed")

    def invitations(self) -> list[dict]:
        trusted = {user["id"] for user in self.trusted()}
        with self.store.connection() as db:
            result = []
            for row in db.execute("SELECT * FROM invitations ORDER BY state='pending' DESC, id DESC"):
                item = dict(row)
                item.update(json.loads(item.pop("data")))
                item["trusted"] = item.get("inviter_id") in trusted
                result.append(item)
            return result

    def refresh_invitations(self, github: Any) -> list[dict]:
        authenticate(github, self.identity)
        records = []
        for item in github.items("user/repository_invitations"):
            inviter = item.get("inviter") or {}
            identifier = inviter.get("id")
            login = inviter.get("login")
            if login is not None:
                login = validate_identity(login)
            records.append({
                "id": github_id(item["id"]),
                "repository": validate_repo(item["repository"]["full_name"]),
                "inviter": login,
                "inviter_id": identifier if type(identifier) is int and identifier > 0 else None,
                "permission": item.get("permissions"),
                "created_at": item.get("created_at"),
            })
        with self.write_guard(), self.store.connection() as db:
            before = db.total_changes
            pending = {row[0] for row in db.execute("SELECT id FROM invitations WHERE state='pending'")}
            for record in records:
                if record["inviter_id"] is not None and record["inviter"]:
                    db.execute("UPDATE trusted_inviters SET login=? WHERE id=? AND login!=?",
                               (record["inviter"], record["inviter_id"], record["inviter"]))
                db.execute("""INSERT INTO invitations(id,data,state) VALUES (?,?,'pending')
                    ON CONFLICT(id) DO UPDATE SET data=excluded.data, state='pending', processed_at=NULL
                    WHERE invitations.state='unavailable' OR (invitations.state='pending' AND invitations.data!=excluded.data)""",
                           (record["id"], json.dumps(record)))
            for identifier in pending - {record["id"] for record in records}:
                db.execute("UPDATE invitations SET state='unavailable', processed_at=? WHERE id=?", (time.time(), identifier))
            changed = db.total_changes != before
        if changed:
            self.store.notify("configuration.changed")
        return [row for row in self.invitations() if row["state"] == "pending"]

    def process(self, github: Any, identifier: int, *, accept: bool, automatic: bool = False,
                expected_inviter_id: int | None = None) -> bool:
        settings = self.store.settings()
        if not settings.invitation_manager_enabled:
            raise Conflict("Invitation management is disabled")
        current = next((row for row in self.refresh_invitations(github) if row["id"] == identifier), None)
        if current is None:
            return False
        if automatic and (not settings.auto_accept_enabled or not current["trusted"]
                          or (expected_inviter_id is not None and current["inviter_id"] != expected_inviter_id)):
            return False
        try:
            with self.write_guard():
                github.api(f"user/repository_invitations/{identifier}", "PATCH" if accept else "DELETE")
                with self.store.connection() as db:
                    db.execute("UPDATE invitations SET state=?, processed_at=?, automatic=?, error='' WHERE id=?",
                               ("accepted" if accept else "declined", time.time(), automatic, identifier))
        except RuntimeError as error:
            with self.write_guard(), self.store.connection() as db:
                db.execute("UPDATE invitations SET error=? WHERE id=?",
                           (self.redactor.text(str(error)), identifier))
            self.store.notify("configuration.changed")
            if "HTTP 404" in str(error):
                self.refresh_invitations(github)
                return False
            raise
        self.store.notify("configuration.changed")
        return accept

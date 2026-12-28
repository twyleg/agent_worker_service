"""Authenticated discovery and invitation management with a fake GitHub account."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
from test_github_workflow import FakeGitHub, git
from test_service import (
    AUTH,
    REGISTER,
    connect,
    state,
    wait_for,
)
from test_service import fake_codex as fake_codex  # noqa: PLC0414
from test_service import local_remote as local_remote  # noqa: PLC0414
from test_service import service_paths as service_paths  # noqa: PLC0414

from agent_worker_service import workflow
from agent_worker_service.config import Identity, Paths
from agent_worker_service.inventory import Inventory
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Conflict, Store


class Account(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.records = [self.repository(1, "owner/project")]
        self.pending = []
        self.failure = False
        self.refreshes = 0

    @staticmethod
    def repository(identifier, name, private=False, push=True, admin=False):
        return {"id": identifier, "full_name": name, "private": private,
                "permissions": {"push": push, "admin": admin}, "default_branch": "main"}

    def get_accessible_repositories(self):
        self.refreshes += 1
        if self.failure:
            raise RuntimeError("GitHub API connection failed")
        return copy.deepcopy(self.records)

    def items(self, path):
        if path == "user/repository_invitations":
            return copy.deepcopy(self.pending)
        return super().items(path)

    def api(self, path, method="GET", body=None, pages=False):
        if path.startswith("users/"):
            return {"id": 321, "login": "Trusted"}
        if path.startswith("user/repository_invitations/"):
            identifier = int(path.rsplit("/", 1)[1])
            self.pending = [item for item in self.pending if item["id"] != identifier]
            self.posts.append((path, method))
            return None
        for repo in self.records:
            if path == "repos/" + repo["full_name"]:
                return copy.deepcopy(repo)
        return super().api(path, method, body, pages)


@pytest.fixture
def inventory(tmp_path: Path):
    store = Store(tmp_path / "queue.sqlite3")
    return Inventory(store, Identity(developer="developer", manager="manager").model_dump(), Redactor())


def test_inventory_rename_blacklist_access_loss_and_failed_refresh(inventory):
    account = Account()
    account.records += [account.repository(2, "org/private", True), account.repository(3, "own/read", push=False)]
    account.records.append(account.records[0])
    inventory.store.register("owner/project")
    inventory.discover(account)
    rows = {row["github_id"]: row for row in inventory.store.repositories()}
    assert len(rows) == 3
    assert rows[2]["visibility"] == "private"
    assert rows[3]["state"] == "insufficient"
    inventory.store.set_monitoring("owner/project", False)
    first = inventory.last_discovery()
    account.failure = True
    with pytest.raises(RuntimeError):
        inventory.discover(account)
    assert inventory.last_discovery() == first
    account.failure = False
    account.records = [account.repository(1, "new/transferred")]
    inventory.discover(account)
    store = Store(inventory.store.path)
    rows = {row["github_id"]: row for row in store.repositories()}
    assert rows[1]["name"] == "new/transferred"
    assert rows[1]["blacklisted"]
    assert rows[2]["state"] == "inaccessible"
    account.records.append(account.repository(2, "org/private", True))
    inventory.discover(account)
    assert store.allowed("org/private", rows[2]["generation"])
    store.set_monitoring("new/transferred", True)
    assert not store.allowed("new/transferred", rows[1]["generation"])
    assert store.allowed("new/transferred", next(row["generation"] for row in store.repositories() if row["github_id"] == 1))


def invitation(identifier, inviter_id=None, repository="unrelated/project"):
    inviter = {"id": inviter_id, "login": "renamed"} if inviter_id else None
    return {"id": identifier, "inviter": inviter, "repository": {"full_name": repository},
            "permissions": "write", "created_at": "2026-01-01T00:00:00Z"}


def test_trust_and_invitation_decisions(inventory):
    account = Account()
    account.pending = [invitation(1, 321), invitation(2, 999, "trusted/project"), invitation(3)]
    with pytest.raises(Conflict):
        inventory.process(account, 1, accept=True)
    inventory.store.patch({"invitation_manager_enabled": True})
    inventory.trust(account, "trusted")
    inventory.trust(account, "TRUSTED")
    assert len(inventory.trusted()) == 1
    assert not inventory.process(account, 1, accept=True, automatic=True)
    inventory.store.patch({"auto_accept_enabled": True})
    assert inventory.process(account, 1, accept=True, automatic=True)
    assert not inventory.process(account, 2, accept=True, automatic=True)
    assert not inventory.process(account, 3, accept=True, automatic=True)
    assert not inventory.process(account, 2, accept=False)
    assert inventory.process(account, 3, accept=True)
    assert len(inventory.trusted()) == 1
    assert [row["state"] for row in sorted(inventory.invitations(), key=lambda row: row["id"])] == [
        "accepted", "declined", "accepted"]
    inventory.untrust(321)
    assert not inventory.trusted()


def test_runtime_refresh_and_invitation_authorization(service_paths):
    account = Account()
    account.issue["assignees"] = []
    account.pending = [invitation(1, 321)]
    with connect(service_paths, account) as client:
        wait_for(lambda: account.refreshes >= 1)
        assert client.get("/api/v1/invitations", headers=REGISTER).status_code == 401
        assert client.post("/api/v1/invitations/1/decision", headers=REGISTER, json={"accept": True}).status_code == 401
        assert client.post("/api/v1/invitations/1/decision", headers=AUTH, json={"accept": True}).status_code == 409
        client.patch("/api/v1/config", headers=AUTH, json={"invitation_manager_enabled": True})
        assert client.post("/api/v1/invitations/1/decision", headers=AUTH, json={"accept": False}).status_code == 409
        before = account.refreshes
        assert client.post("/api/v1/invitations/1/decision", headers=AUTH, json={"accept": True}).status_code == 200
        wait_for(lambda: account.refreshes > before)
        before = account.refreshes
        assert client.post("/api/v1/repositories/refresh", headers=AUTH).status_code == 202
        wait_for(lambda: account.refreshes > before)
        assert client.get("/settings", headers=AUTH).status_code == 200
        assert client.get("/repositories", headers=AUTH).status_code == 200


def test_repository_name_reuse_does_not_inherit_blacklist(inventory):
    account = Account()
    inventory.discover(account)
    inventory.store.set_monitoring(1, False)
    account.records = [account.repository(2, "owner/project")]
    inventory.discover(account)
    rows = {row["github_id"]: row for row in inventory.store.repositories()}
    assert rows[1]["state"] == "inaccessible"
    assert rows[1]["blacklisted"]
    assert rows[1]["checkout_namespace"] != rows[2]["checkout_namespace"]
    assert not rows[2]["blacklisted"]
    account.records.append(account.repository(1, "other/project"))
    inventory.discover(account)
    rows = {row["github_id"]: row for row in inventory.store.repositories()}
    assert rows[1]["name"] == "other/project" and rows[1]["blacklisted"]


def test_legacy_inventory_keeps_jobs_and_event_history(tmp_path):
    import sqlite3

    from agent_worker_service.context import fingerprint
    from agent_worker_service.queue import Queue

    path = tmp_path / "queue.sqlite3"
    queue = Queue(path)
    context = {"repository": "owner/project", "manager": "manager",
               "issue": {"number": 1, "html_url": "https://github.com/owner/project/issues/1"},
               "comments": [], "reviews": []}
    queue.enqueue(context)
    job = queue.next()
    queue.update(job, "done")
    with queue.db:
        queue.db.execute("CREATE TABLE repositories(name TEXT PRIMARY KEY COLLATE NOCASE, generation TEXT NOT NULL, state TEXT NOT NULL, error TEXT NOT NULL, approved_at REAL NOT NULL)")
        queue.db.execute("INSERT INTO repositories VALUES ('owner/project','legacy','ready','',1)")
        queue.db.execute("CREATE TABLE job_events (id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, state TEXT NOT NULL, error TEXT NOT NULL, recorded_at REAL NOT NULL)")
        queue.db.execute("INSERT INTO job_events VALUES (1, ?, 'done', '', 1)", (job["id"],))
        queue.investigate("owner/project", 1, "issue")
    queue.db.close()
    store = Store(path)
    inventory = Inventory(store, {"developer": "developer", "manager": "manager"}, Redactor())
    account = Account()
    account.records = [account.repository(1, "other/project")]
    inventory.discover(account)
    assert store.repositories()[0]["unrestricted"]
    assert store.repositories()[0]["checkout_namespace"] == "owner/project"
    saved = store.job(job["id"])
    assert saved["repo"] == "other/project"
    assert saved["state"] == "done"
    assert saved["transitions"] == [{"state": "done", "error": "", "recorded_at": 1.0}]
    assert saved["fingerprint"] == fingerprint(saved["context"])
    new_context = copy.deepcopy(saved["context"])
    new_context["issue"]["html_url"] = "https://github.com/other/project/issues/1"
    assert fingerprint(new_context) == saved["fingerprint"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT repo FROM investigations").fetchone()[0] == "other/project"


def test_withdrawn_invitation_and_failed_acceptance(inventory):
    account = Account()
    account.pending = [invitation(1, 321), invitation(2, 321)]
    inventory.store.patch({"invitation_manager_enabled": True, "auto_accept_enabled": True})
    inventory.trust(account, "Trusted")
    inventory.refresh_invitations(account)
    account.pending.pop()
    inventory.refresh_invitations(account)
    assert {row["id"]: row["state"] for row in inventory.invitations()}[2] == "unavailable"
    original_api = account.api

    def failure(path, method="GET", body=None, pages=False):
        if method == "PATCH":
            raise RuntimeError("GitHub API connection failed")
        return original_api(path, method, body, pages)

    account.api = failure
    with pytest.raises(RuntimeError):
        inventory.process(account, 1, accept=True, automatic=True)
    row = next(row for row in inventory.invitations() if row["id"] == 1)
    assert row["state"] == "pending" and row["error"]
    account.api = original_api
    assert inventory.process(account, 1, accept=True, automatic=True)
    assert not inventory.process(account, 1, accept=True, automatic=True)


def test_periodic_discovery_and_automatic_acceptance(service_paths):
    account = Account()
    account.issue["assignees"] = []
    account.pending = [invitation(1, 321)]
    with connect(service_paths, account) as client:
        wait_for(lambda: account.refreshes >= 1)
        client.patch("/api/v1/config", headers=AUTH, json={
            "repository_discovery_interval": 1, "invitation_poll_interval": 1,
            "invitation_manager_enabled": True, "auto_accept_enabled": True})
        assert client.post("/api/v1/trusted-inviters", headers=AUTH, json={"login": "trusted"}).status_code == 200
        wait_for(lambda: not account.pending)
        before = account.refreshes
        account.records.append(account.repository(2, "org/new", private=True, push=False))
        wait_for(lambda: account.refreshes > before)
        wait_for(lambda: any(row["github_id"] == 2 for row in client.get("/api/v1/repositories", headers=AUTH).json()))
        assert client.get("/api/v1/invitations", headers=AUTH).json()["invitations"][0]["automatic"] == 1


def test_access_refresh_revokes_publication_during_codex(service_paths, fake_codex, local_remote):
    trace, gate = fake_codex
    account = Account()
    with connect(service_paths, account) as client:
        try:
            wait_for(lambda: trace.exists())
            wait_for(lambda: state(client, "running"))
            account.records = [account.repository(2, "org/new", private=True, push=False)]
            assert client.post("/api/v1/repositories/refresh", headers=AUTH).status_code == 202

            def changed():
                rows = {row["github_id"]: row for row in client.get("/api/v1/repositories", headers=AUTH).json()}
                return rows.get(2) and rows[1]["state"] == "inaccessible"

            wait_for(changed)
            assert state(client, "running")
        finally:
            gate.touch()
        wait_for(lambda: state(client, "cancelled"))
        assert len(account.posts) == 1


def test_blacklist_preserves_pending_and_completed_jobs(inventory):
    from agent_worker_service.queue import Queue

    account = Account()
    inventory.discover(account)
    queue = Queue(inventory.store.path)
    queue.enforce_inventory = True
    context = {"repository": "owner/project", "manager": "manager",
               "issue": {"number": 1}, "comments": [], "reviews": []}
    assert queue.enqueue(context)
    job = queue.next()
    queue.update(job, "done")
    generation = inventory.store.repositories()[0]["generation"]
    inventory.store.set_monitoring(1, False)
    assert not queue.enqueue(dict(context, issue={"number": 2}))
    inventory.store.set_monitoring(1, True)
    assert not inventory.store.allowed("owner/project", generation)
    assert not queue.enqueue(context)
    assert queue.enqueue(dict(context, issue={"number": 2}))
    assert inventory.store.job(job["id"])["state"] == "done"
    queue.db.close()


def owner(identifier: object = 42, login: str = "developer", kind: str = "User") -> dict:
    return {"id": identifier, "login": login, "type": kind}


@pytest.mark.parametrize(("repository_owner", "push", "admin", "protected", "ownership", "state", "protection"), [
    (owner(), True, True, True, "agent", "ready", "enabled"),
    (owner(login="different-login"), True, True, False, "agent", "ready", "missing"),
    (owner(), True, True, None, "agent", "ready", "unknown"),
    (owner(), False, True, True, "agent", "insufficient", "unknown"),
    (owner(7), True, True, True, "external", "insufficient", "unknown"),
    (owner(7), True, False, True, "external", "ready", "enabled"),
    (owner(7), True, False, False, "external", "blocked", "missing"),
    (owner(7), True, False, None, "external", "blocked", "unknown"),
    (owner(kind="Organization"), True, True, True, "external", "insufficient", "unknown"),
    (owner("42"), True, True, True, "unknown", "insufficient", "unknown"),
    (owner(True), True, False, False, "unknown", "blocked", "missing"),
    (None, True, True, True, "unknown", "insufficient", "unknown"),
])
def test_admission_policy_uses_owner_id_and_account_type(
    inventory: Inventory, repository_owner: dict | None, push: bool, admin: bool,
    protected: bool | None, ownership: str, state: str, protection: str,
) -> None:
    account = Account()
    repo = account.repository(1, "developer/project", push=push, admin=admin)
    repo["owner"] = repository_owner
    account.records = [repo]
    account.protected = protected
    inventory.discover(account)
    row, = inventory.store.repositories()
    assert (row["ownership"], row["state"], row["branch_protection"]) == (ownership, state, protection)
    assert not account.posts


def test_agent_owned_repository_still_requires_active_and_accessible_repository(inventory: Inventory) -> None:
    account = Account()
    repo = dict(account.repository(1, "developer/project", admin=True), owner=owner())
    account.records = [repo]
    for field in ("archived", "disabled"):
        repo[field] = True
        inventory.discover(account)
        assert inventory.store.repositories()[0]["state"] == "blocked"
        del repo[field]
    inventory.discover(account)
    inventory.store.set_monitoring(repo["full_name"], False)
    row, = inventory.store.repositories()
    assert not inventory.store.allowed(row["name"], row["generation"])
    account.records = []
    inventory.discover(account)
    assert inventory.store.repositories()[0]["state"] == "inaccessible"


def test_owner_change_forces_readmission_even_under_same_name(inventory: Inventory) -> None:
    account = Account()
    old = dict(account.repository(1, "owner/project", admin=True), owner=owner())
    account.records = [old]
    account.protected = False
    inventory.discover(account)
    initial, = inventory.store.repositories()
    assert initial["state"] == "ready"

    old["owner"] = owner(7, "owner")
    inventory.discover(account)
    blocked, = inventory.store.repositories()
    assert blocked["state"] == "insufficient"
    assert blocked["generation"] != initial["generation"]

    old["permissions"]["admin"] = False
    inventory.discover(account)
    assert inventory.store.repositories()[0]["state"] == "blocked"

    account.protected = True
    inventory.discover(account)
    restored, = inventory.store.repositories()
    assert restored["state"] == "ready"
    assert restored["github_id"] == initial["github_id"]
    assert restored["checkout_namespace"] == initial["checkout_namespace"]


def test_compliant_transfer_keeps_repository_configuration(inventory: Inventory) -> None:
    account = Account()
    account.records = [dict(account.repository(1, "developer/project", admin=True), owner=owner())]
    inventory.discover(account)
    before, = inventory.store.repositories()
    inventory.store.set_unrestricted(1, True)

    account.records = [dict(account.repository(1, "manager/project"), owner=owner(7, "manager"))]
    inventory.discover(account)
    after, = inventory.store.repositories()
    assert after["state"] == "ready"
    assert after["ownership"] == "external"
    assert after["branch_protection"] == "enabled"
    assert after["unrestricted"]
    assert after["generation"] != before["generation"]
    assert after["github_id"] == before["github_id"]
    assert after["checkout_namespace"] == before["checkout_namespace"]


@pytest.mark.parametrize("protected", [True, False])
def test_agent_owned_repositories_publish_a_pull_request(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path, protected: bool,
) -> None:
    _, gate = fake_codex
    account = Account()
    account.records[0].update(owner=owner(), permissions={"push": True, "admin": True})
    account.protected = protected
    rules = copy.deepcopy(account.protection)
    gate.touch()
    with connect(service_paths, account) as client:
        wait_for(lambda: state(client, "review"))
        assert account.pull["base"] == "main"
        assert account.pull["head"]["ref"] == "agent-worker/issue-1"
        assert any(path.endswith("/requested_reviewers") for path, _ in account.posts)
        assert all("/protection" not in path for path, _ in account.posts)
        assert account.protection == rules


@pytest.mark.parametrize("transfer_at", ["during Codex", "after push"])
def test_transfer_during_active_job_blocks_remaining_publication(
    service_paths: Paths, fake_codex: tuple[Path, Path], local_remote: Path,
    monkeypatch: pytest.MonkeyPatch, transfer_at: str,
) -> None:
    trace, gate = fake_codex
    account = Account()
    old = dict(account.repository(1, "owner/project", admin=True), owner=owner())
    new = dict(account.repository(1, "manager/project"), owner=owner(7, "manager"))
    account.records = [old]
    account.protected = False

    original_api = account.api

    def redirect(path: str, method: str = "GET", body=None, pages: bool = False):
        if path == "repos/owner/project" and account.records == [new]:
            return copy.deepcopy(new)
        return original_api(path, method, body, pages)

    def transfer() -> None:
        account.records = [new]

    monkeypatch.setattr(account, "api", redirect)
    if transfer_at == "after push":
        original_command = workflow.command

        def command(*args: str, **kwargs) -> str:
            result = original_command(*args, **kwargs)
            if args[:2] == ("git", "push"):
                transfer()
            return result

        monkeypatch.setattr(workflow, "command", command)

    with connect(service_paths, account) as client:
        try:
            wait_for(trace.exists)
            job = wait_for(lambda: state(client, "running"))
            before = client.get("/api/v1/repositories", headers=AUTH).json()[0]
            assert before["ownership"] == "agent"
            assert before["branch_protection"] == "missing"
            if transfer_at == "during Codex":
                transfer()
        finally:
            gate.touch()
        wait_for(lambda: state(client, "failed") or state(client, "cancelled"))

        def moved_repository() -> dict | None:
            rows = client.get("/api/v1/repositories", headers=AUTH).json()
            return next((row for row in rows if row["name"] == "manager/project"), None)

        after = wait_for(moved_repository)
        assert after["state"] == "blocked"
        assert after["ownership"] == "external"
        assert after["branch_protection"] == "missing"
        assert after["github_id"] == before["github_id"]
        assert after["checkout_namespace"] == before["checkout_namespace"]
        saved = client.get("/api/v1/jobs", headers=AUTH).json()["items"][0]
        assert saved["id"] == job["id"]
        assert saved["repo"] == "manager/project"
        assert (service_paths.state / "runs" / str(job["id"]) / "codex.log").is_file()
        assert (service_paths.checkouts / after["checkout_namespace"] / "issue-1" / "feature.txt").is_file()
        assert len(account.posts) == 1 and account.posts[0][0].endswith("/issues/1/comments")
        branches = git("branch", "--list", cwd=local_remote)
        assert ("agent-worker/issue-1" in branches) == (transfer_at == "after push")


def test_stale_discovery_cannot_reinstate_revoked_admission(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = Account()
    repo = dict(account.repository(1, "developer/project", admin=True), owner=owner())
    account.records = [repo]
    inventory.discover(account)
    initial, = inventory.store.repositories()
    fetch = inventory.fetch_repositories

    def stale_fetch(github: Account):
        snapshot = fetch(github)
        inventory.store.admission(repo["full_name"], initial["generation"], "blocked", "Admission revoked")
        return snapshot

    with monkeypatch.context() as patch:
        patch.setattr(inventory, "fetch_repositories", stale_fetch)
        inventory.discover(account)
    blocked, = inventory.store.repositories()
    assert blocked["state"] == "blocked"
    assert blocked["generation"] != initial["generation"]

    inventory.discover(account)
    assert inventory.store.allowed(blocked["name"], blocked["generation"])


def test_branch_list_failure_does_not_block_agent_owned_repositories(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = Account()
    account.records = [
        dict(account.repository(1, "developer/project", admin=True), owner=owner()),
        dict(account.repository(2, "manager/project"), owner=owner(7, "manager")),
    ]

    def unavailable(path: str) -> list:
        assert path.endswith("/branches")
        raise RuntimeError("Branch listing unavailable")

    monkeypatch.setattr(account, "items", unavailable)
    inventory.discover(account)
    own, external = inventory.store.repositories()
    assert own["state"] == "ready"
    assert own["branch_protection"] == "unknown"
    assert external["state"] == "blocked"
    assert external["branch_protection"] == "unknown"
    assert "Branch protection is required" in external["error"]

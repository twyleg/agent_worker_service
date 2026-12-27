from __future__ import annotations

import base64
import copy
import json
import subprocess
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_worker_service import workflow, executor, git_operations
from agent_worker_service import protection as host

CONFIG: dict[str, Any] = {"developer": "developer", "manager": "manager", "interval": 30, "allow_unrestricted": True, "repositories": ["owner/project"]}
PROTECTION: dict[str, Any] = {
    "required_pull_request_reviews": {"required_approving_review_count": 1, "require_code_owner_reviews": True, "dismiss_stale_reviews": True},
    "enforce_admins": {"enabled": True},
    "allow_force_pushes": {"enabled": False},
    "allow_deletions": {"enabled": False},
}


class FakeGitHub(workflow.GitHub):
    def __init__(self) -> None:
        self.issue: dict[str, Any] = {
            "number": 1,
            "title": "Add a feature",
            "body": "Please implement",
            "state": "open",
            "html_url": "https://github.com/owner/project/issues/1",
            "assignees": [{"login": "developer"}],
            "labels": [],
            "updated_at": "2026-12-24T21:00:00Z",
            "comments": 0,
            "repository": {"full_name": "owner/project"},
        }
        self.comments: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
        self.pull: dict[str, Any] | None = None
        self.reviews: list[dict[str, Any]] = []
        self.inline: list[dict[str, Any]] = []
        self.protection = copy.deepcopy(PROTECTION)
        self.protected = True
        self.posts: list[tuple[str, Any]] = []
        self.login = "developer"
        self.notifications: list[dict[str, Any]] = []
        self.timeline: list[dict[str, Any]] = []
        self.notification_interval = 0
        self.discovery_calls: list[tuple[str, str]] = []

    def get_accessible_repositories(self) -> list[dict[str, Any]]:
        return [{"id": 1, "full_name": "owner/project", "private": False,
                 "permissions": {"push": True, "admin": False}}]

    def get_assigned_issues(self) -> list[dict[str, Any]]:
        self.discovery_calls.append(("issues", ""))
        assigned = [self.issue] if self.issue["state"] == "open" and self.issue["assignees"] else []
        if self.pull and self.pull["state"] == "open" and any(user["login"] == self.login for user in self.pull.get("assignees", [])):
            assigned.append(
                dict(
                    self.pull,
                    id=200,
                    repository=self.issue["repository"],
                    pull_request={},
                    labels=self.pull.get("labels", []),
                    updated_at=self.pull.get("updated_at", "2026-12-24T21:00:00Z"),
                    comments=self.pull.get("comments", 0),
                )
            )
        return copy.deepcopy(assigned)

    def get_updated_notifications(self, since: str) -> list[dict[str, Any]]:
        self.discovery_calls.append(("notifications", since))
        return copy.deepcopy(self.notifications)

    def api(self, path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        if method != "GET":
            self.posts.append((path, body))
            if path == "repos/owner/project/pulls":
                self.pull = dict(body, number=2, state="open", html_url="https://github.com/owner/project/pull/2", merged_at=None, user={"login": "developer"})
                self.pull["head"] = {"ref": workflow.branch_name(1), "repo": {"full_name": "owner/project"}}
                self.pull["assignees"] = []
                return self.pull
            if path == "repos/owner/project/issues/2/assignees" and self.pull is not None:
                assignees = self.pull.setdefault("assignees", [])
                for login in body["assignees"]:
                    if not any(user["login"] == login for user in assignees):
                        assignees.append({"login": login})
                return {}
            if method == "PATCH" and "/comments/" in path:
                identifier = int(path.rsplit("/", 1)[1])
                for comments in self.comments.values():
                    for comment in comments:
                        if comment["id"] == identifier:
                            comment["body"] = body["body"]
                            return copy.deepcopy(comment)
                raise AssertionError(path)
            if path.endswith("/comments"):
                number = int(path.split("/")[-2])
                self.comments[number].append(
                    {"id": len(self.posts), "body": body["body"], "user": {"login": "developer"}, "created_at": "2026-12-24T21:00:00Z"}
                )
                return copy.deepcopy(self.comments[number][-1])
            return {}
        if path == "user":
            return {"login": self.login, "id": 42}
        if path == "repos/owner/project":
            return {"id": 1, "default_branch": "main", "permissions": {"push": True, "admin": False}}
        if path.endswith("/permission"):
            return {"permission": "admin"}
        if path.endswith("/protection"):
            return self.protection
        if "/contents/" in path:
            return {"content": base64.b64encode(b"* @manager\n").decode()}
        if path == "repos/owner/project/issues/1":
            return copy.deepcopy(self.issue)
        if path == "repos/owner/project/pulls/2" and self.pull:
            return copy.deepcopy(self.pull)
        raise AssertionError(path)

    def items(self, path: str) -> list[dict[str, Any]]:
        if path == "user/repository_invitations":
            return []
        if path.endswith("/branches"):
            return [{"name": "main", "protected": self.protected}, {"name": "master", "protected": self.protected}]
        if "/issues?" in path:
            return [self.issue] if self.issue["state"] == "open" and self.issue["assignees"] else []
        if "/pulls?" in path:
            head = parse_qs(urlsplit(path).query).get("head")
            if head and self.pull and head != ["owner:" + self.pull["head"]["ref"]]:
                return []
            return [self.pull] if self.pull and ("state=all" in path or self.pull["state"] == "open") else []
        if path.endswith("/issues/1/timeline"):
            return copy.deepcopy(self.timeline)
        if path.endswith("/reviews"):
            return copy.deepcopy(self.reviews)
        if path.endswith("/pulls/2/comments"):
            return copy.deepcopy(self.inline)
        if path.endswith("/comments"):
            return copy.deepcopy(self.comments[int(path.split("/")[-2])])
        raise AssertionError(path)


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeGitHub, workflow.Worker, workflow.Queue]]:
    github = FakeGitHub()
    queue = workflow.Queue(tmp_path / "state/queue.sqlite3")
    worker = workflow.Worker(copy.deepcopy(CONFIG), github, queue)
    yield github, worker, queue
    queue.db.close()


def reconcile_poll(worker: workflow.Worker) -> None:
    # Existing workflow tests change GitHub fixtures without sending notifications.
    # Poll the feeds and explicitly request the reliability fallback.
    worker.next_responsibility = 0
    worker.notification_polled_at = 0
    contexts = worker.poll()
    for repo in worker.config["repositories"]:
        worker.reconcile(repo, *contexts)


def test_queue_coalesces_and_survives_restart(tmp_path: Path) -> None:
    queue = workflow.Queue(tmp_path / "queue.sqlite3")
    context: dict[str, Any] = {"repository": "owner/project", "issue": {"number": 1, "body": "initial"}}
    queue.enqueue(context)
    queue.enqueue(context)
    assert len(queue.summary()) == 1
    context["issue"]["body"] = "updated"
    queue.enqueue(context)
    assert queue.db.execute("SELECT state FROM jobs ORDER BY id").fetchall()[0][0] == "superseded"
    queue.db.close()
    queue = workflow.Queue(tmp_path / "queue.sqlite3")
    job = queue.next()
    assert job is not None and json.loads(job["context"])["issue"]["body"] == "updated"
    assert queue.next({"owner/project"}) is None
    queue.db.close()


@pytest.mark.parametrize("field", ["require_code_owner_reviews", "dismiss_stale_reviews", "required_approving_review_count"])
def test_protection_requires_reviews_and_sole_manager(field: str) -> None:
    assert host.protection_problems(PROTECTION, "# owners\n* @manager", "manager") == []
    protection = copy.deepcopy(PROTECTION)
    protection["required_pull_request_reviews"][field] = False
    assert host.protection_problems(protection, "* @manager", "manager")
    for owners in ("", "* @someone", "* @manager @someone", "* @manager\n/docs @someone"):
        assert host.protection_problems(PROTECTION, owners, "manager")


def test_protection_rejects_pr_bypass_force_and_delete() -> None:
    protection = copy.deepcopy(PROTECTION)
    protection["enforce_admins"]["enabled"] = False
    protection["allow_force_pushes"]["enabled"] = True
    protection["allow_deletions"]["enabled"] = True
    protection["required_pull_request_reviews"]["bypass_pull_request_allowances"] = {"users": [{"login": "developer"}]}
    assert len(host.protection_problems(protection, "* @manager", "manager")) == 3


def test_poll_ignores_own_replies_and_third_party_comments(environment: Any) -> None:
    github, worker, queue = environment
    reconcile_poll(worker)
    github.comments[1].extend([{"id": 1, "body": "Ready!", "user": {"login": "developer"}}, {"id": 2, "body": "Do something", "user": {"login": "stranger"}}])
    reconcile_poll(worker)
    assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    github.comments[1].append({"id": 3, "body": "Please change this", "user": {"login": "manager"}})
    reconcile_poll(worker)
    assert queue.summary()[0]["id"] == 2


def test_poll_blocks_unsafe_repository_and_wrong_account(environment: Any) -> None:
    github, worker, queue = environment
    github.protected = False
    worker.poll()
    assert worker.errors and queue.next() is None
    github.login = "manager"
    worker.authenticated = False  # A new service authenticates before discovery.
    with pytest.raises(RuntimeError, match="Machine token must authenticate"):
        reconcile_poll(worker)


def test_closure_and_unassignment_cancel_queued_tasks(environment: Any) -> None:
    github, worker, queue = environment
    reconcile_poll(worker)
    job = queue.next()
    github.issue["assignees"] = []
    assert worker.current_context(job) is None
    reconcile_poll(worker)
    assert queue.summary()[0]["state"] == "cancelled"


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()


@pytest.fixture
def local_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    remote, initial = tmp_path / "remote.git", tmp_path / "initial"
    git("init", "--bare", "--initial-branch=main", str(remote))
    git("clone", str(remote), str(initial))
    git("config", "user.name", "Manager", cwd=initial)
    git("config", "user.email", "manager@example.com", cwd=initial)
    (initial / "README.md").write_text("Project\n")
    git("add", ".", cwd=initial)
    git("commit", "-m", "Initial", cwd=initial)
    git("push", "origin", "main", cwd=initial)
    real_command = workflow.command

    def substitute(*args: str, **kwargs: Any) -> str:
        if args[:2] == ("git", "clone"):
            return real_command("git", "clone", "--", str(remote), args[-1], **kwargs)
        if args[:4] == ("git", "remote", "get-url", "origin") or args[:5] == ("git", "remote", "get-url", "--push", "origin"):
            return "https://github.com/owner/project.git"
        return real_command(*args, **kwargs)

    monkeypatch.setattr(workflow, "command", substitute)
    return remote


@pytest.mark.parametrize("submit_change_request", [True, False])
def test_issue_to_pr_and_review_followup_with_real_git(
    environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, submit_change_request: bool
) -> None:
    github, worker, queue = environment
    turns: list[dict[str, Any]] = []

    def codex(path: Path, context: dict[str, Any], directory: Path, manager: str, *, execution_attempt: int | None = None) -> dict[str, str]:
        turns.append(context)
        (path / "feature.txt").write_text(f"Version {len(turns)}\n")
        return {"status": "ready", "title": "Implement feature", "message": "Implemented and tested."}

    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    job = queue.next()
    worker.execute(job)
    assert queue.summary()[0]["state"] == "review"
    assert git("show", "refs/heads/agent-worker/issue-1:feature.txt", cwd=local_remote) == "Version 1"
    assert "Closes #1" in github.pull["body"]
    lifecycle_bodies = [
        body["body"] for path, body in github.posts
        if "/comments" in path and "agent-worker-lifecycle:" in body["body"]
    ]
    assert any(f"- Job: {job['id']}\n" in body for body in lifecycle_bodies)
    assert any(f"Job {job['id']}\n" in body for body in lifecycle_bodies)
    assert all(f"#{job['id']}" not in body for body in lifecycle_bodies)
    assert github.pull["assignees"] == [{"login": "developer"}]
    assert queue.associated_issue("owner/project", 2) == 1
    assert any(path.endswith("requested_reviewers") and body == {"reviewers": ["manager"]} for path, body in github.posts)
    reconcile_poll(worker)
    assert queue.next() is None  # Own PR and issue comments do not trigger a turn.
    if submit_change_request:
        github.reviews.append({"id": 100, "state": "CHANGES_REQUESTED", "body": "Improve it", "user": {"login": "manager"}})
    github.inline.append({"id": 101, "body": "This line", "path": "feature.txt", "line": 1, "user": {"login": "manager"}})
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert turns[-1]["reviews"][0]["path"] == "feature.txt"
    assert len(turns) == 2
    assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1
    assert git("show", "refs/heads/agent-worker/issue-1:feature.txt", cwd=local_remote) == "Version 2"
    github.pull["state"], github.pull["merged_at"] = "closed", "now"
    github.issue.update(state="closed", state_reason="completed")
    reconcile_poll(worker)
    assert queue.summary()[0]["state"] == "done"


def test_question_waits_for_manager_reply(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    monkeypatch.setattr(executor, "run_codex", lambda *args, execution_attempt=None: {"status": "waiting", "title": "Question", "message": "Which format?"})
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "waiting"
    assert github.pull is None
    reconcile_poll(worker)
    assert queue.next() is None
    github.comments[1].append({"id": 200, "body": "JSON", "user": {"login": "manager"}})
    reconcile_poll(worker)
    job = queue.next()
    assert job is not None
    context = json.loads(job["context"])
    assert any("Which format?" in item["body"] for item in context["comments"])


def test_publication_retry_reuses_result_and_existing_pr(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    calls = 0

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        nonlocal calls
        calls += 1
        (path / "feature.txt").write_text("Feature\n")
        return {"status": "ready", "title": "Feature", "message": "Done"}

    monkeypatch.setattr(executor, "run_codex", codex)
    original_api = github.api

    def fail_review_request(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("requested_reviewers"):
            raise RuntimeError("Temporary network failure")
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", fail_review_request)
    reconcile_poll(worker)
    job = queue.next()
    with pytest.raises(RuntimeError, match="network"):
        worker.execute(job)
    monkeypatch.setattr(github, "api", original_api)
    worker.execute(job)
    assert calls == 1
    assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1
    assert queue.summary()[0]["state"] == "review"


def test_assignment_removed_during_codex_prevents_push(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        github.issue["assignees"] = []
        return {"status": "ready", "title": "Feature", "message": "Done"}

    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "cancelled"
    assert git("branch", "--list", cwd=local_remote) == "* main"
    assert github.pull is None


def test_single_worker_lock(environment: Any) -> None:
    github, worker, queue = environment
    with git_operations.exclusive(worker.state / "worker.lock"):
        with pytest.raises(RuntimeError, match="already owns"):
            with git_operations.exclusive(worker.state / "worker.lock"):
                pass










def test_new_manager_feedback_during_turn_defers_publication(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Work in progress")
        github.comments[1].append({"id": 300, "body": "Use another format", "user": {"login": "manager"}})
        return {"status": "ready", "title": "Feature", "message": "Done"}

    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    job = queue.next()
    worker.execute(job)
    assert queue.db.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0] == "superseded"
    assert queue.next() is not None
    assert len(github.comments[1]) == 2 and "Superseded" in github.comments[1][0]["body"]
    assert len(github.posts) == 2


def test_protection_removed_during_turn_blocks_publication(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        github.protected = False
        return {"status": "ready", "title": "Feature", "message": "Done"}

    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    with pytest.raises(RuntimeError, match="unprotected"):
        worker.execute(queue.next())
    assert len(github.posts) == 1 and github.posts[0][0].endswith("/issues/1/comments")




def test_codex_runs_with_structured_output_and_logs(environment: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def execute(workdir, task, directory, prompt, schema, validate, **kwargs):
        assert workdir == tmp_path
        assert kwargs["sandbox"] == "danger-full-access"
        assert "Do not use GitHub" in prompt
        assert schema == executor.RESULT_SCHEMA
        result = {"status": "waiting", "title": "Question", "message": "Please clarify"}
        validate(result)
        return result

    monkeypatch.setattr(executor, "execute_conversation", execute)
    result = executor.run_codex(tmp_path, {"issue": "Test"}, tmp_path / "run", "manager")
    assert result["status"] == "waiting"


def test_guest_checks_protected_flag_without_administration_access(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    original_api = github.api
    calls: list[str] = []

    def api(path: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(path)
        if path.endswith("/protection") or "/contents/" in path or "/collaborators/" in path:
            raise AssertionError("Guest must not inspect full policy")
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", api)
    reconcile_poll(worker)
    assert not worker.errors and queue.next() is not None
    assert calls




def test_unprotected_branch_reports_setup_instead_of_token_error(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    items = github.items
    monkeypatch.setattr(github, "items", lambda path: [{"name": "master", "protected": False}] if path.endswith("/branches") else items(path))
    with pytest.raises(RuntimeError, match="master: GitHub reports this branch is unprotected") as error:
        host.verify_repository(github, "owner/project", "manager")
    assert "https://github.com/owner/project/settings/branches" in str(error.value)


def test_host_protection_404_explains_permissions_and_classic_rules(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    original_api = github.api

    def api(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("/protection"):
            raise RuntimeError("gh: Not Found (HTTP 404)")
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", api)
    with pytest.raises(RuntimeError, match="cannot read classic branch protection") as error:
        host.verify_repository(github, "owner/project", "manager")
    message = str(error.value)
    assert "rule is absent or the credential cannot read it" in message
    assert "ruleset-only protection is not supported" in message
    assert "Authenticate a token on the host" in message
    assert "protection-login" not in message






def test_guest_only_observes_protected_flag_after_host_verification(environment: Any) -> None:
    github, worker, queue = environment
    github.protection["required_pull_request_reviews"]["required_approving_review_count"] = 0
    reconcile_poll(worker)
    assert not worker.errors and queue.next() is not None
    with pytest.raises(RuntimeError, match="approving review"):
        host.verify_repository(github, "owner/project", "manager")




@pytest.mark.parametrize("protected", [False, None])
def test_guest_fails_closed_when_branch_protection_unknown(environment: Any, monkeypatch: pytest.MonkeyPatch, protected: bool | None) -> None:
    github, worker, queue = environment
    original_items = github.items
    monkeypatch.setattr(github, "items", lambda path: [{"name": "main", "protected": protected}] if path.endswith("/branches") else original_items(path))
    worker.poll()
    assert worker.errors and queue.next() is None


def test_poll_logs_results_and_unchanged_work_without_issue_content(environment: Any, caplog: pytest.LogCaptureFixture) -> None:
    github, worker, queue = environment
    github.issue["body"] = "private-task-content-must-not-be-logged"
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
        reconcile_poll(worker)
    messages = caplog.text
    assert "Poll started: developer=@developer repositories=1" in messages
    assert "eligible=1 newly_eligible=1 removed=0" in messages
    assert "Queued job=1 issue=owner/project#1" in messages
    assert "collections=1 newly_queued=1" in messages
    assert "collections=1 newly_queued=0" in messages
    assert "queued=1 waiting=0 review=0 failed=0" in messages
    assert "private-task-content" not in messages


def test_poll_and_job_failures_are_logged(environment: Any, caplog: pytest.LogCaptureFixture) -> None:
    github, worker, queue = environment
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
        job = queue.next()
        queue.update(job, "running")
        queue.update(job, "failed", "Codex unavailable")
    assert "state queued -> running" in caplog.text
    assert "state running -> failed: Codex unavailable" in caplog.text
    github.protected = False
    caplog.clear()
    with caplog.at_level("INFO", logger=workflow.LOGGER.name), pytest.raises(RuntimeError, match="unprotected"):
        reconcile_poll(worker)
    assert "poll failed; work blocked" in caplog.text


def test_codex_publication_steps_are_logged(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    github, worker, queue = environment

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        return {"status": "ready", "title": "Private title", "message": "Private result"}

    monkeypatch.setattr(executor, "run_codex", codex)
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
        worker.execute(queue.next())
    for step in (
        "cloning repository",
        "synchronizing branch",
        "starting Codex; output=",
        "Codex finished: result=ready",
        "before publication",
        "committing implementation",
        "pushing branch",
        "creating pull request",
        "requesting review",
        "-> review",
    ):
        assert step in caplog.text
    assert "Private title" not in caplog.text and "Private result" not in caplog.text




def test_poll_logs_registered_scope_and_warns_when_no_repositories(environment: Any, caplog: pytest.LogCaptureFixture) -> None:
    github, worker, queue = environment
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
    assert "Accessible repositories being polled: owner/project" in caplog.text
    assert worker.snapshot["repositories"] == ["owner/project"]
    assert worker.snapshot["developer"] == "developer"
    worker.config["repositories"] = []
    caplog.clear()
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
    assert "Accessible repositories being polled: none" in caplog.text
    assert "No eligible repositories in the current inventory" in caplog.text


@pytest.mark.parametrize(
    "stage, expected",
    [
        ("repository", "Host token cannot read repository owner/project"),
        ("permission", "Host could not verify @manager's access"),
        ("branches", "the host token needs Contents read permission"),
    ],
)
def test_host_404_reports_the_failed_setup_stage(environment: Any, monkeypatch: pytest.MonkeyPatch, stage: str, expected: str) -> None:
    github, worker, queue = environment
    if stage == "branches":
        monkeypatch.setattr(github, "items", Mock(side_effect=RuntimeError("HTTP 404")))
    else:
        original_api = github.api

        def api(path: str, *args: Any, **kwargs: Any) -> Any:
            if (stage == "repository" and path == "repos/owner/project") or (stage == "permission" and path.endswith("/permission")):
                raise RuntimeError("HTTP 404")
            return original_api(path, *args, **kwargs)

        monkeypatch.setattr(github, "api", api)
    with pytest.raises(RuntimeError) as error:
        host.verify_repository(github, "owner/project", "manager")
    assert expected in str(error.value)
    assert "HTTP 404" in str(error.value)


@pytest.mark.parametrize("enforce_admins", [True, False, None])
def test_protection_allows_administrator_bypass(enforce_admins: bool | None) -> None:
    protection = copy.deepcopy(PROTECTION)
    protection["enforce_admins"] = {"enabled": enforce_admins} if enforce_admins is not None else None
    assert host.protection_problems(protection, "* @manager", "manager") == []


def test_pending_review_does_not_queue_work_but_submission_does(environment: Any, caplog: pytest.LogCaptureFixture) -> None:
    github, worker, queue = environment
    github.pull = {
        "number": 2,
        "state": "open",
        "merged_at": None,
        "user": {"login": "developer"},
        "head": {"ref": "agent-worker/issue-1", "repo": {"full_name": "owner/project"}},
    }
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
    original = queue.next()
    queue.update(original, "review")
    assert "inline_comments=0 submitted_reviews=0" in caplog.text
    assert "pending review comments are visible only to their author" in caplog.text
    github.reviews.append({"id": 70, "state": "PENDING", "body": "", "user": {"login": "manager"}})
    reconcile_poll(worker)
    assert queue.next() is None
    github.reviews[0]["state"] = "COMMENTED"
    github.inline.append({"id": 71, "body": "Change this line", "path": "hello.py", "line": 1, "user": {"login": "manager"}})
    caplog.clear()
    with caplog.at_level("INFO", logger=workflow.LOGGER.name):
        reconcile_poll(worker)
    assert queue.next() is not None
    assert "inline_comments=1 submitted_reviews=1" in caplog.text
    assert "manager=@manager inline_comments=1" in caplog.text
















def test_issue_configuration_changes_between_jobs(environment, local_remote, monkeypatch):
    github, worker, queue = environment
    worker.config.update(model="default-model", reasoning_effort="medium")
    from agent_worker_service import job_configuration
    monkeypatch.setattr(job_configuration, "read_model_defaults", lambda path: {})
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": name, "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in ("medium", "high")]}
        for name in ("new-model", "other-model", "default-model")
    ])
    calls = []

    def codex(path, context, directory, manager, **options):
        calls.append(options)
        github.issue["labels"] = [{"name": "model:other-model"}, {"name": "reasoning:high"}]
        return {"status": "ready", "title": "Result", "message": "Done"}

    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    first = queue.next()
    github.issue["labels"] = [{"name": "model:new-model"}]
    worker.execute(first)
    assert calls[-1] == {"model": "new-model", "reasoning_effort": "medium", "execution_attempt": 1}
    original = queue.execution(first["id"])["configuration"]
    reconcile_poll(worker)
    assert queue.next() is None
    github.comments[1].append({"id": 200, "body": "Follow up", "user": {"login": "manager"}})
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert calls[-1] == {"model": "other-model", "reasoning_effort": "high", "execution_attempt": 1}
    github.issue["labels"] = []
    github.comments[1].append({"id": 201, "body": "Another turn", "user": {"login": "manager"}})
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert calls[-1] == {"model": "default-model", "reasoning_effort": "medium", "execution_attempt": 1}
    assert queue.execution(first["id"])["configuration"] == original
    assert original["model"]["source"] == "GitHub label"
    assert worker.config["model"] == "default-model"


@pytest.mark.parametrize("labels", [["model:missing"], ["reasoning:invalid"], ["model:a", "model:b"], ["model:available", "reasoning:high"]])
def test_configuration_rejection_and_recovery(environment, local_remote, monkeypatch, labels):
    from agent_worker_service import job_configuration
    github, worker, queue = environment
    monkeypatch.setattr(job_configuration, "read_model_defaults", lambda path: {})
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": "available", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
    ])
    codex = Mock(return_value={"status": "ready", "title": "Result", "message": "Done"})
    monkeypatch.setattr(executor, "run_codex", codex)
    github.issue["labels"] = [{"name": label} for label in labels]
    reconcile_poll(worker)
    job = queue.next()
    worker.execute(job)
    assert queue.summary()[0]["state"] == "failed"
    assert queue.execution(job["id"])["configuration"]["error"]
    assert "Invalid job configuration" in github.comments[1][0]["body"]
    assert "write a new comment" in github.comments[1][0]["body"]
    assert not codex.called
    github.issue["labels"] = []
    reconcile_poll(worker)
    assert queue.next() is None
    assert len(github.comments[1]) == 1
    github.comments[1].append({"id": 200, "body": "Try again", "user": {"login": "manager"}})
    reconcile_poll(worker)
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "done"
    assert codex.call_count == 1


def test_codex_configuration_error_published_once(environment, local_remote, monkeypatch):
    from agent_worker_service import job_configuration
    github, worker, queue = environment
    github.issue["labels"] = [{"name": "model:new-model"}]
    monkeypatch.setattr(job_configuration, "read_model_catalog", Mock(side_effect=RuntimeError("Catalog unavailable")))
    codex = Mock(side_effect=job_configuration.InvalidJobConfiguration("Codex rejected account access"))
    monkeypatch.setattr(executor, "run_codex", codex)
    reconcile_poll(worker)
    job = queue.next()
    worker.execute(job)
    assert queue.summary()[0]["state"] == "failed"
    assert queue.execution(job["id"])["attempts"][0]["state"] == "failed"
    assert "Codex rejected account access" in github.comments[1][0]["body"]
    reconcile_poll(worker)
    assert queue.next() is None
    assert len(github.comments[1]) == 1
    assert codex.call_count == 1

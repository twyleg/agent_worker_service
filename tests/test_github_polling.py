"""Discovery scheduling, durable change detection and instance routing."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from agent_worker_service import github_review as review
from agent_worker_service import workflow, executor, discovery, github_client
from agent_worker_service.store import Store
from test_github_reviews import review_environment, result  # noqa: F401
from test_github_workflow import CONFIG, environment, local_remote  # noqa: F401

REPO = "owner/project"


def labels(*names: str) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def notification(number: int, updated: str, kind: str = "Issue", thread: str = "1", comment: str = "1") -> dict[str, Any]:
    url = f"https://api.github.com/repos/{REPO}/{'issues' if kind == 'Issue' else 'pulls'}/{number}"
    return {
        "id": thread,
        "updated_at": updated,
        "reason": "assign",  # The reason can remain unchanged even after PR feedback.
        "repository": {"full_name": REPO},
        "subject": {"type": kind, "url": url, "latest_comment_url": f"{url}/comments/{comment}"},
    }


def manager_comment(body: str = "Use JSON", identifier: int = 1) -> dict[str, Any]:
    return {"id": identifier, "body": body, "user": {"login": "manager"}}


def due_poll(worker: workflow.Worker, notifications: bool = True, reconcile: bool = False) -> None:
    worker.next_responsibility = 0
    if notifications:
        worker.notification_polled_at = 0
    contexts = worker.poll()
    if reconcile:
        worker.reconcile(REPO, *contexts)


def establish_baseline(worker: workflow.Worker) -> None:
    worker.poll()
    worker.reconcile(REPO)


@pytest.mark.parametrize(
    "names,agent,expected",
    [
        (("bug",), None, True),
        (("enhancement",), "stable", False),
        (("assigned_agent:dev",), None, False),
        (("assigned_agent:dev",), "dev", True),
        (("assigned_agent:dev",), "stable", False),
        (("assigned_agent:dev", "bug"), "dev", True),
        (("assigned_agent:dev", "assigned_agent:stable"), "dev", False),
        (("assigned_agent:dev", "assigned_agent:stable"), None, False),
        (("assigned_agent:",), None, False),
        (("assigned_agent:",), "dev", False),
    ],
)
def test_agent_assignment_rules(names: tuple[str, ...], agent: str | None, expected: bool) -> None:
    assert github_client.matches_agent({"labels": labels(*names)}, agent) == expected
    assert github_client.matches_agent({"labels": list(names)}, agent) == expected


def test_responsibility_transfers_without_notifications(environment: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    github, default, queue = environment
    dev_queue = workflow.Queue(tmp_path / "dev.sqlite3")
    dev = workflow.Worker(dict(CONFIG, agent_id="dev"), github, dev_queue)
    try:
        establish_baseline(default)
        establish_baseline(dev)
        assert queue.next() is not None and dev_queue.next() is None
        github.issue["labels"] = labels("assigned_agent:dev")
        due_poll(default, notifications=False)
        due_poll(dev, notifications=False)
        assert queue.next() is None and dev_queue.next() is not None
        github.issue["labels"] = labels("assigned_agent:dev", "assigned_agent:stable")
        due_poll(default, notifications=False)
        due_poll(dev, notifications=False)
        assert queue.next() is None and dev_queue.next() is None
        assert "Ambiguous agent assignment" in caplog.text
        github.issue["labels"] = labels("assigned_agent:stable")
        due_poll(dev, notifications=False)
        assert dev_queue.next() is None
        github.issue["labels"] = labels("bug")
        due_poll(default, notifications=False)
        assert queue.next() is not None
        assert github.notifications == []
    finally:
        dev_queue.db.close()


def test_global_scope_filters_prs_and_wrong_account_and_preserves_baseline_on_failure(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    other_repo = dict(github.issue, number=2, repository={"full_name": "other/project"})
    pull: dict[str, Any] = dict(github.issue, number=3, pull_request={}, assignees=[{"login": "someone"}])
    unassigned = dict(github.issue, number=4, assignees=[{"login": "someone"}])
    assigned = dict(github.issue, repository_url="https://api.github.com/repos/Owner/Project")
    assigned.pop("repository")
    get_issues = Mock(return_value=[assigned, other_repo, pull, unassigned])
    monkeypatch.setattr(github, "get_assigned_issues", get_issues)
    establish_baseline(worker)
    assert queue.responsibilities() == {(REPO, 1)}
    get_issues.side_effect = RuntimeError("page 2 failed")
    due_poll(worker)
    assert queue.responsibilities() == {(REPO, 1)} and queue.next() is not None
    get_issues.side_effect = None
    get_issues.return_value = [dict(github.issue, labels=None)]
    due_poll(worker)
    assert queue.responsibilities() == {(REPO, 1)} and queue.next() is not None
    get_issues.return_value = []
    due_poll(worker)
    assert not queue.responsibilities() and queue.next() is None


def test_idle_discovery_only_calls_two_endpoints(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    api, items = Mock(side_effect=github.api), Mock(side_effect=github.items)
    monkeypatch.setattr(github, "api", api)
    monkeypatch.setattr(github, "items", items)
    github.discovery_calls.clear()
    due_poll(worker)
    assert [endpoint for endpoint, _ in github.discovery_calls] == ["issues", "notifications"]
    api.assert_not_called()
    items.assert_not_called()
    assert len(queue.summary()) == 1


def test_independent_notification_schedule_manual_poll_and_persistence(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    now = [1_800_000_000.0]
    monkeypatch.setattr(workflow.time, "time", lambda: now[0])
    worker.config["interval"] = 10
    github.notification_interval = 60
    establish_baseline(worker)
    assert worker.notification_interval == 60
    assert [call[0] for call in github.discovery_calls] == ["issues", "notifications"]
    for _ in range(5):
        now[0] += 10
        worker.poll(manual=True)
    assert [call[0] for call in github.discovery_calls].count("issues") == 6
    assert [call[0] for call in github.discovery_calls].count("notifications") == 1
    restarted = workflow.Worker(worker.config.copy(), github, queue)
    restarted.poll(manual=True)
    assert restarted.notification_interval == 60
    assert [call[0] for call in github.discovery_calls].count("notifications") == 1
    now[0] += 10
    github.notification_interval = 20
    restarted.poll(manual=True)
    assert restarted.notification_interval == 20
    assert [call[0] for call in github.discovery_calls].count("notifications") == 2
    before = len(github.discovery_calls)
    now[0] += 20
    restarted.next_responsibility = workflow.time.monotonic() + 10
    restarted.poll()
    assert [endpoint for endpoint, _ in github.discovery_calls[before:]] == ["notifications"]
    github.retry_at = now[0] + 30
    calls = len(github.discovery_calls)
    with pytest.raises(workflow.RateLimitError):
        restarted.poll(manual=True)
    assert len(github.discovery_calls) == calls


def test_changed_notification_queues_manager_feedback_and_deduplicates_old_versions(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "waiting")
    github.comments[1] = [manager_comment()]
    newer = notification(1, "2026-12-24T21:04:00Z", comment="2")
    older = notification(1, "2026-12-24T21:01:00Z")
    same_second = notification(1, "2026-12-24T21:04:00Z", comment="1")
    github.notifications = [same_second, newer, older]
    due_poll(worker)
    assert queue.next() is not None
    assert "Use JSON" in queue.next()["context"]
    collect = Mock(side_effect=worker.investigate_issue)
    monkeypatch.setattr(worker, "investigate_issue", collect)
    due_poll(worker)
    collect.assert_not_called()
    github.comments[1][0]["body"] = "Actually use YAML"
    github.notifications = [notification(1, "2026-12-24T21:05:00Z", comment="2")]
    due_poll(worker)
    collect.assert_called_once()
    assert "Actually use YAML" in queue.next()["context"]
    row = queue.db.execute("SELECT updated, comment_url FROM notifications WHERE thread='1'").fetchone()
    assert row is not None
    assert row[0].startswith("2026-12-24T21:05:00") and row[1].endswith("/2")


def test_notification_cursor_and_target_survive_interruption(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    now = [1_800_000_000.0]
    monkeypatch.setattr(workflow.time, "time", lambda: now[0])
    worker.config["notification_overlap"] = 90
    establish_baseline(worker)
    queue.update(queue.next(), "waiting")
    old_cursor = queue.setting("notification_cursor")
    now[0] += 180
    github.comments[1] = [manager_comment()]
    github.notifications = [notification(1, "2026-12-24T21:05:00Z")]
    worker.discover_notifications()  # Simulate interruption after committing the cursor, before collecting.
    assert queue.setting("notification_cursor") == now[0]
    assert github.discovery_calls[-1][1] == datetime.fromtimestamp(old_cursor - 90, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert queue.db.execute("SELECT count(*) FROM investigations").fetchone()[0] == 1
    github.notifications = []
    restarted_queue = workflow.Queue(worker.state / "queue.sqlite3")
    try:
        restarted = workflow.Worker(worker.config.copy(), github, restarted_queue)
        restarted.poll()
        job = restarted_queue.next()
        assert job is not None and "Use JSON" in job["context"]
        assert restarted_queue.db.execute("SELECT count(*) FROM investigations").fetchone()[0] == 0
    finally:
        restarted_queue.db.close()


def test_failed_target_is_retried_and_failed_notification_page_keeps_cursor(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "waiting")
    old_cursor = queue.setting("notification_cursor")
    original_notifications = github.get_updated_notifications
    monkeypatch.setattr(github, "get_updated_notifications", Mock(side_effect=RuntimeError("page failed")))
    due_poll(worker)
    assert queue.setting("notification_cursor") == old_cursor
    monkeypatch.setattr(github, "get_updated_notifications", original_notifications)
    github.notifications = [notification(1, "2026-12-24T21:05:00Z")]
    github.comments[1] = [manager_comment()]
    original_investigation = worker.investigate_issue
    monkeypatch.setattr(worker, "investigate_issue", Mock(side_effect=RuntimeError("context failure")))
    due_poll(worker)
    assert queue.db.execute("SELECT count(*) FROM investigations").fetchone()[0] == 1
    assert queue.next() is None
    monkeypatch.setattr(worker, "investigate_issue", original_investigation)
    github.notifications = []
    due_poll(worker)
    assert queue.next() is not None
    assert not worker.errors


def test_consolidated_close_reopen_notification_and_reconciliation_of_deleted_feedback(environment: Any) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    original = queue.next()
    queue.update(original, "done")
    github.timeline = [{"id": 80, "event": "closed"}, {"id": 81, "event": "reopened"}]
    github.notifications = [notification(1, "2026-12-24T21:05:00Z")]
    due_poll(worker)
    reopened = queue.next()
    assert reopened["id"] != original["id"]
    assert json.loads(reopened["context"])["reopened"] == "81"
    queue.update(reopened, "done")
    github.comments[1] = [manager_comment()]
    due_poll(worker, reconcile=True)
    changed = queue.next()
    assert changed["id"] > reopened["id"]
    queue.update(changed, "done")
    github.comments[1] = []
    due_poll(worker, reconcile=True)
    deleted = queue.next()
    assert deleted["id"] > changed["id"] and deleted["fingerprint"] == reopened["fingerprint"]


def test_observed_closure_and_reopening_without_notification(environment: Any) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    previous = queue.next()
    queue.update(previous, "waiting")
    github.issue["state"] = "closed"
    due_poll(worker, notifications=False)
    assert not queue.responsibilities() and queue.next() is None
    assert queue.summary()[0]["state"] == "done"
    github.issue["state"] = "open"
    github.timeline = [{"event": "reopened", "id": 88}]
    due_poll(worker, notifications=False)
    assert queue.next()["id"] != previous["id"]
    queue.update(queue.next(), "review")
    github.pull = dict(workflow_pull(), state="closed", merged_at="2026-12-24T21:01:00Z")
    github.timeline.append({"event": "reopened", "id": 99})
    due_poll(worker, notifications=False, reconcile=True)
    assert queue.next() is None and queue.summary()[0]["state"] == "done"


@pytest.mark.parametrize("reason,expected", [("completed", "done"), ("not_planned", "cancelled"), ("duplicate", "cancelled")])
def test_issue_closure_reason_controls_recent_job_state(environment: Any, reason: str, expected: str) -> None:
    github, worker, queue = environment
    store = Store(queue.path)
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    github.issue.update(state="closed", state_reason=reason)
    due_poll(worker, notifications=False)
    assert store.jobs()["items"][0]["state"] == expected
    assert queue.next() is None
    assert github.posts == []


@pytest.mark.parametrize("http_status", [404, 410])
@pytest.mark.parametrize("reconcile", [False, True])
def test_unavailable_historical_issue_resolves_closure(
    environment: Any,  # noqa: F811 (shared pytest fixture)
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    http_status: int, reconcile: bool,
) -> None:
    github, worker, queue = environment
    store = Store(queue.path)
    establish_baseline(worker)
    queue.update(queue.next(), "done")
    github.comments[1].append(manager_comment())
    worker.reconcile(REPO)
    queue.update(queue.next(), "cancelled")
    before = [store.job(job["id"]) for job in store.jobs()["items"]]
    assert [job["state"] for job in before] == ["cancelled", "done"]

    # Keep issue 1's records as history and scan a different assigned issue.
    original_api = github.api
    original_items = github.items
    github.issue.update(number=2, id=102)

    def api(path: str, *args: Any, **kwargs: Any) -> Any:
        if path == f"repos/{REPO}/issues/1":
            raise github_client.GitHubHTTPError(http_status, "Unavailable")
        if path == f"repos/{REPO}/issues/2":
            return copy.deepcopy(github.issue)
        return original_api(path, *args, **kwargs)

    def items(path: str) -> list[dict[str, Any]]:
        if path == f"repos/{REPO}/issues/2/timeline":
            return []
        return original_items(path)

    monkeypatch.setattr(github, "api", api)
    monkeypatch.setattr(github, "items", items)
    worker.discover_responsibilities()
    assert queue.db.execute("SELECT 1 FROM investigations WHERE kind='closure'").fetchone()
    log: list[str] = []
    with caplog.at_level("INFO", logger="agent_worker_service.workflow"):
        if reconcile:
            assert worker.reconcile(REPO, log=log.append) == 1
        else:
            assert worker.collect_pending({}, set(), set()) == 1
    diagnostic = f"Closure investigation #1: issue unavailable (HTTP {http_status})"
    assert diagnostic in caplog.text
    if reconcile:
        assert diagnostic in log
        assert "Scan open pull requests" in log
    assert not queue.db.execute("SELECT 1 FROM investigations").fetchone()
    assert not worker.errors
    assert queue.next()["issue"] == 2
    assert [store.job(job["id"]) for job in before] == before
    assert github.posts == []


def test_closure_verification_retries_after_restart(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    github.issue.update(state="closed", state_reason="completed")
    api = github.api

    def unavailable(path: str, *args: Any, **kwargs: Any) -> Any:
        if path == f"repos/{REPO}/issues/1":
            raise github_client.GitHubHTTPError(503, "HTTP 503")
        return api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", unavailable)
    due_poll(worker, notifications=False)
    assert queue.next() is None
    assert queue.summary()[0]["state"] == "cancelled"
    assert queue.db.execute("SELECT kind FROM investigations").fetchone()[0] == "closure"
    log: list[str] = []
    assert worker.reconcile(REPO, log=log.append) == 0
    assert "Closure investigation #1 deferred for retry: HTTP 503" in log
    assert not worker.errors
    assert queue.db.execute("SELECT kind FROM investigations").fetchone()[0] == "closure"

    monkeypatch.setattr(github, "api", api)
    restarted_queue = workflow.Queue(queue.path)
    try:
        restarted = workflow.Worker(worker.config.copy(), github, restarted_queue)
        due_poll(restarted, notifications=False)
        assert restarted_queue.summary()[0]["state"] == "done"
        assert not restarted_queue.db.execute("SELECT 1 FROM investigations").fetchone()
        assert restarted_queue.next() is None
    finally:
        restarted_queue.db.close()
    assert github.posts == []


def test_upgrade_rechecks_previously_cancelled_published_review(environment: Any) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    job = queue.next()
    queue.save_execution(job["id"], {"publication_state": "review"})
    queue.update(job, "cancelled")
    with queue.db:
        queue.db.execute("DELETE FROM responsibilities")
        queue.db.execute("DELETE FROM observations")
        queue.db.execute("DELETE FROM polling_state WHERE key='closure_checks_initialized'")
    github.issue.update(state="closed", state_reason="completed")
    due_poll(worker, notifications=False)
    assert queue.summary()[0]["state"] == "done"
    assert queue.setting("closure_checks_initialized") is True
    assert github.posts == []


def workflow_pull() -> dict[str, Any]:
    return {
        "id": 22,
        "number": 2,
        "state": "open",
        "merged_at": None,
        "labels": labels("assigned_agent:other"),
        "user": {"login": "developer"},
        "head": {"ref": workflow.branch_name(1), "repo": {"full_name": REPO}},
    }


def test_notification_without_published_manager_feedback_does_not_queue(environment: Any) -> None:
    github, worker, queue = environment
    github.pull = workflow_pull()
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    github.comments[1] = [{"id": 1, "body": "Own reply", "user": {"login": "developer"}}]
    github.reviews = [dict(manager_comment("Unsubmitted", 5), state="PENDING")]
    github.inline = [dict(manager_comment("Draft inline", 6), pull_request_review_id=5)]
    github.notifications = [notification(2, "2026-12-24T21:05:00Z", kind="PullRequest")]
    due_poll(worker)
    assert queue.next() is None
    assert len(queue.summary()) == 1


def test_associated_pr_inherits_issue_labels_and_notification_finds_legacy_association(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    worker.config["agent_id"] = "dev"
    github.issue["labels"] = labels("assigned_agent:dev")
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    # A PR created by an earlier worker is discovered from the branch name.
    github.pull = workflow_pull()
    github.inline = [dict(manager_comment("Fix this"), path="code.py", line=1)]
    github.notifications = [notification(2, "2026-12-24T21:05:00Z", kind="PullRequest")]
    due_poll(worker)
    assert queue.associated_issue(REPO, 2) == 1
    assert "Fix this" in queue.next()["context"]
    # With a persisted association, the next PR notification does not search by head.
    items = Mock(side_effect=github.items)
    monkeypatch.setattr(github, "items", items)
    github.reviews = [dict(manager_comment("Update again", 2), state="CHANGES_REQUESTED")]
    github.notifications = [notification(2, "2026-12-24T21:06:00Z", kind="PullRequest")]
    due_poll(worker)
    assert "Update again" in queue.next()["context"]
    assert not any("pulls?" in call.args[0] for call in items.call_args_list)
    github.comments[2] = [manager_comment("PR discussion", 3)]
    github.notifications = [notification(2, "2026-12-24T21:07:00Z", kind="PullRequest")]
    due_poll(worker)
    assert "PR discussion" in queue.next()["context"]
    github.issue["labels"] = labels("assigned_agent:other")
    assert worker.current_context(queue.next()) is None


@pytest.mark.parametrize("before_execution", [True, False])
def test_issue_label_transfer_blocks_execution_and_publication(
    environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, before_execution: bool
) -> None:
    github, worker, queue = environment
    github.issue["labels"] = labels("assigned_agent:dev")
    worker.config["agent_id"] = "dev"
    worker.poll()

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        github.issue["labels"] = labels("assigned_agent:stable")
        return {"status": "ready", "title": "Feature", "message": "Done"}

    run = Mock(side_effect=codex)
    monkeypatch.setattr(executor, "run_codex", run)
    if before_execution:
        github.issue["labels"] = labels("assigned_agent:stable")
    worker.execute(queue.next())
    assert run.call_count == int(not before_execution)
    assert queue.summary()[0]["state"] == "cancelled" and len(github.posts) == int(not before_execution)


@pytest.mark.parametrize("stage", ["commit", "push"])
def test_transfer_during_publication_stops_remaining_writes(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    github, worker, queue = environment
    github.issue["labels"] = labels("assigned_agent:dev")
    worker.config["agent_id"] = "dev"
    worker.poll()

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        return {"status": "ready", "title": "Feature", "message": "Done"}

    original_command = workflow.command

    def command(*args: str, **kwargs: Any) -> str:
        output = original_command(*args, **kwargs)
        if args[:2] == ("git", stage):
            github.issue["labels"] = labels("assigned_agent:stable")
        return output

    monkeypatch.setattr(executor, "run_codex", codex)
    monkeypatch.setattr(workflow, "command", command)
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "cancelled" and len(github.posts) == 1
    # Transfer after a local commit must also prevent the branch push.
    branch = original_command("git", "branch", "--list", workflow.branch_name(1), cwd=local_remote)
    assert bool(branch) == (stage == "push")


@pytest.mark.parametrize("before_execution", [True, False])
def test_standalone_review_notification_and_label_transfer(review_environment: Any, monkeypatch: pytest.MonkeyPatch, before_execution: bool) -> None:
    github, worker, queue, human = review_environment
    worker.config["agent_id"] = "dev"
    github.request["labels"] = labels("assigned_agent:stable")
    establish_baseline(worker)
    assert queue.next() is None
    github.request["labels"] = labels("assigned_agent:dev")
    github.notifications = [notification(2, "2026-12-24T21:05:00Z", kind="PullRequest")]
    due_poll(worker)
    job = queue.next()
    assert job["kind"] == "review"

    def codex(*args: Any, execution_attempt: int | None = None) -> dict[str, Any]:
        github.request["labels"] = labels("assigned_agent:stable")
        return result()

    run = Mock(side_effect=codex)
    monkeypatch.setattr(review, "run_review", run)
    if before_execution:
        github.request["labels"] = labels("assigned_agent:stable")
    worker.execute_review(job)
    assert run.call_count == int(not before_execution)
    assert not github.published and queue.summary()[0]["state"] == "cancelled"


@pytest.mark.parametrize("resource", ["issue", "pull", "inline", "review"])
@pytest.mark.parametrize("signal", ["timestamp", "count", "both"])
def test_feed_detects_manager_add_edit_and_delete_without_notifications(environment: Any, monkeypatch: pytest.MonkeyPatch, resource: str, signal: str) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}], comments=0)
    establish_baseline(worker)
    original = queue.next()
    queue.update(original, "review")
    collect = Mock(wraps=workflow.collect_context)
    monkeypatch.setattr(discovery, "collect_context", collect)
    feedback = {"issue": github.comments[1], "pull": github.comments[2], "inline": github.inline, "review": github.reviews}[resource]
    row = github.issue if resource == "issue" else github.pull
    comment = manager_comment("Add validation")
    if resource == "review":
        comment["state"] = "CHANGES_REQUESTED"
    if resource == "inline":
        comment.update(path="feature.py", line=4)
    github.discovery_calls.clear()
    for change in range(1, 4):
        if change == 1:
            feedback.append(comment)
        elif change == 2:
            feedback[0]["body"] = "Validate input first"
        else:
            feedback.clear()
        if signal in ("timestamp", "both"):
            row["updated_at"] = f"2026-12-24T21:0{change}:00Z"
        if signal in ("count", "both"):
            row["comments"] = change if change != 3 else 0
        collect.reset_mock()
        due_poll(worker, notifications=False)
        collect.assert_called_once()
        job = queue.next()
        assert job is not None and job["issue"] == 1 and job["id"] == original["id"] + change
        queue.update(job, "review")
    assert github.discovery_calls == [("issues", "")] * 3
    assert job["fingerprint"] == original["fingerprint"]
    # Later notification delivery of the same feedback must not enqueue again.
    github.notifications = [
        notification(1, "2026-12-24T21:05:00Z"),
        notification(2, "2026-12-24T21:05:00Z", kind="PullRequest", thread="2"),
    ]
    collect.reset_mock()
    due_poll(worker)
    collect.assert_called_once()
    assert queue.next() is None


def test_simultaneous_issue_pull_notification_and_reconciliation_collect_once(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}], comments=0)
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    # Both resources are updated by irrelevant activity. A manual reconciliation is requested too.
    github.issue["updated_at"] = github.pull["updated_at"] = "2026-12-24T21:01:00Z"
    github.issue["comments"] = 1
    github.comments[1] = [dict(manager_comment("Bot reply"), user={"login": "developer"})]
    github.comments[2] = [dict(manager_comment("Third party"), user={"login": "someone"})]
    github.pull["head"]["sha"] = "a" * 40
    github.reviews = [dict(manager_comment("Unpublished", 5), state="PENDING")]
    github.inline = [dict(manager_comment("Pending inline", 6), pull_request_review_id=5)]
    github.notifications = [notification(1, "2026-12-24T21:01:00Z"), notification(2, "2026-12-24T21:01:00Z", "PullRequest", "2")]
    collect = Mock(wraps=workflow.collect_context)
    monkeypatch.setattr(discovery, "collect_context", collect)
    due_poll(worker, reconcile=True)
    collect.assert_called_once()
    assert queue.next() is None
    assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


@pytest.mark.parametrize("merged", [True, False])
def test_pr_disappearance_distinguishes_unassignment_from_close(environment: Any, merged: bool) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}])
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    github.pull["assignees"] = []
    due_poll(worker, notifications=False)
    assert queue.summary()[0]["state"] == "review"
    assert queue.associated_issue(REPO, 2) == 1
    github.pull["assignees"] = [{"login": "developer"}]
    due_poll(worker, notifications=False)
    github.pull.update(state="closed", merged_at="2026-12-24T21:01:00Z" if merged else None)
    due_poll(worker, notifications=False)
    assert queue.summary()[0]["state"] == ("done" if merged else "cancelled")
    assert queue.next() is None


def test_unrelated_assigned_pr_is_observed_once_and_never_grants_work(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}], head={"ref": "unrelated", "repo": {"full_name": REPO}})
    establish_baseline(worker)
    queue.update(queue.next(), "done")
    api = Mock(wraps=github.api)
    monkeypatch.setattr(github, "api", api)
    due_poll(worker, notifications=False)
    api.assert_not_called()
    assert queue.responsibilities() == {(REPO, 1)}
    assert queue.associated_issue(REPO, 2) is None and queue.next() is None


def test_upgrade_preserves_jobs_associations_notifications_and_investigations(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}])
    establish_baseline(worker)
    original = queue.next()
    queue.update(original, "review")
    github.notifications = [notification(2, "2026-12-24T21:01:00Z", "PullRequest")]
    worker.discover_notifications()
    with queue.db:
        queue.db.execute("DROP TABLE observations")  # Schema used by issue #17.
    previous_cursor = queue.setting("notification_cursor")
    restarted_queue = workflow.Queue(worker.state / "queue.sqlite3")
    try:
        assert restarted_queue.associated_issue(REPO, 2) == 1
        assert restarted_queue.setting("notification_cursor") == previous_cursor
        assert restarted_queue.db.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 1
        assert restarted_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 1
        restarted = workflow.Worker(worker.config.copy(), github, restarted_queue)
        restarted.poll()
        assert len(restarted_queue.observations()) == 2
        assert restarted_queue.summary()[0]["id"] == original["id"]
        assert restarted_queue.next() is None
        assert restarted_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
    finally:
        restarted_queue.db.close()


def test_feed_investigation_is_atomic_and_retried_after_restart(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}])
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    old_baseline = queue.observations()
    github.pull["updated_at"] = "2026-12-24T21:05:00Z"
    github.comments[2] = [manager_comment()]
    original_get = github.get_assigned_issues
    monkeypatch.setattr(github, "get_assigned_issues", lambda: original_get() + [dict(github.issue, number=3, comments=None)])
    due_poll(worker, notifications=False)
    assert queue.observations() == old_baseline and queue.next() is None
    monkeypatch.setattr(github, "get_assigned_issues", original_get)
    original_collect = worker.investigate_issue
    monkeypatch.setattr(worker, "investigate_issue", Mock(side_effect=RuntimeError("discussion unavailable")))
    due_poll(worker, notifications=False)
    assert queue.observations() != old_baseline
    target = queue.db.execute("SELECT kind, number FROM investigations").fetchone()
    assert target is not None and target[:] == ("pull", 2)
    assert queue.next() is None
    monkeypatch.setattr(worker, "investigate_issue", original_collect)
    restarted_queue = workflow.Queue(worker.state / "queue.sqlite3")
    try:
        restarted = workflow.Worker(worker.config.copy(), github, restarted_queue)
        restarted.poll()
        job = restarted_queue.next()
        assert job is not None and "Use JSON" in job["context"]
        assert restarted_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
    finally:
        restarted_queue.db.close()


@pytest.mark.parametrize("failure", ["error", "unverified", "rate_limit"])
def test_assignment_failure_after_publication_is_retried_without_reexecution(
    environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    github, worker, queue = environment

    def codex(path: Path, *_: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Feature")
        return {"status": "ready", "message": "Done", "title": "Feature"}

    run = Mock(side_effect=codex)
    monkeypatch.setattr(executor, "run_codex", run)
    original_api = github.api

    def api(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("/assignees"):
            assert github.pull is not None
            github.pull["assignees"] = [{"login": "manager"}]
            if failure == "error":
                raise RuntimeError("assignment unavailable")
            if failure == "rate_limit":
                github.retry_at = workflow.time.time() + 60
                raise workflow.RateLimitError("cooldown")
            return {}  # Server silently ignores assignment.
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", api)
    worker.poll()
    worker.execute(queue.next())
    assert queue.summary()[0]["state"] == "review"
    assert queue.associated_issue(REPO, 2) == 1
    assert "PR owner/project#2 assignment failed" in caplog.text
    assert github.pull["assignees"] == [{"login": "manager"}]
    if failure == "rate_limit":
        with pytest.raises(workflow.RateLimitError):
            worker.poll()
        github.retry_at = 0
    monkeypatch.setattr(github, "api", original_api)
    due_poll(worker, notifications=False, reconcile=True)
    assert github.pull["assignees"] == [{"login": "manager"}, {"login": "developer"}]
    due_poll(worker, notifications=False)
    due_poll(worker, notifications=False, reconcile=True)
    run.assert_called_once()
    assert queue.next() is None
    assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1
    assert sum(path.endswith("/requested_reviewers") for path, _ in github.posts) == 1
    assert sum(path.endswith("/assignees") for path, _ in github.posts) == 1


def test_feed_pr_routing_transfer_and_standalone_review_checks(review_environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue, _ = review_environment
    worker.config["agent_id"] = "dev"
    github.request.update(
        assignees=[{"login": "developer"}], requested_reviewers=[], labels=labels("assigned_agent:dev"), comments=0, updated_at="2026-12-24T21:00:00Z"
    )
    monkeypatch.setattr(github, "get_assigned_issues", lambda: [dict(github.request, id=200, pull_request={}, repository={"full_name": REPO})])
    establish_baseline(worker)
    assert queue.next() is None and not queue.responsibilities()
    github.request.update(requested_reviewers=[{"login": "developer"}], labels=labels("assigned_agent:other"), updated_at="2026-12-24T21:01:00Z")
    due_poll(worker, notifications=False)
    assert queue.next() is None
    github.request.update(labels=labels("assigned_agent:dev"), updated_at="2026-12-24T21:02:00Z")
    due_poll(worker, notifications=False)
    assert queue.next()["kind"] == "review"
    github.request.update(labels=labels("assigned_agent:other"), updated_at="2026-12-24T21:03:00Z")
    due_poll(worker, notifications=False)
    assert queue.next() is None and github.posts == []


def test_manual_reconciliation_backfills_only_current_workflow_owner_and_tracks_routing_transfer(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    worker.config["agent_id"] = "dev"
    github.issue["labels"] = labels("assigned_agent:dev")
    github.pull = dict(workflow_pull(), assignees=[{"login": "manager"}])
    establish_baseline(worker)
    assert github.pull["assignees"] == [{"login": "manager"}, {"login": "developer"}]
    queue.update(queue.next(), "review")
    due_poll(worker, notifications=False)
    assert queue.next() is None
    github.issue["labels"] = labels("assigned_agent:other")
    github.pull["updated_at"] = "2026-12-24T21:05:00Z"
    github.comments[2] = [manager_comment()]
    collect = Mock(wraps=workflow.collect_context)
    monkeypatch.setattr(discovery, "collect_context", collect)
    due_poll(worker, notifications=False)
    collect.assert_not_called()
    assert queue.next() is None and not queue.responsibilities()
    github.pull["assignees"] = [{"login": "manager"}]
    due_poll(worker, notifications=False, reconcile=True)
    assert github.pull["assignees"] == [{"login": "manager"}]
    assert sum(path.endswith("/assignees") for path, _ in github.posts) == 1


@pytest.mark.parametrize("stale_pull", [None, 99])
def test_feed_recovers_missing_and_stale_associations(environment: Any, monkeypatch: pytest.MonkeyPatch, stale_pull: int | None) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    with queue.db:
        # Simulate an association from an older checkout or a stale PR lookup.
        queue.db.execute("UPDATE associations SET pull=? WHERE repo=? AND issue=1", (stale_pull, REPO))
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}])
    github.comments[2] = [manager_comment("Targeted feedback")]
    collect = Mock(wraps=workflow.collect_context)
    monkeypatch.setattr(discovery, "collect_context", collect)
    due_poll(worker, notifications=False)
    collect.assert_called_once()
    assert queue.associated_issue(REPO, 2) == 1
    assert "Targeted feedback" in queue.next()["context"]


@pytest.mark.parametrize("mismatch", ["author", "fork", "branch", "fresh_issue"])
def test_backfill_validates_author_head_and_current_eligibility(environment: Any, monkeypatch: pytest.MonkeyPatch, mismatch: str) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "done")
    github.pull = dict(workflow_pull(), assignees=[{"login": "manager"}])
    if mismatch == "author":
        github.pull["user"] = {"login": "manager"}
    elif mismatch == "fork":
        github.pull["head"]["repo"] = {"full_name": "other/project"}
    elif mismatch == "branch":
        github.pull["head"]["ref"] = "feature"
    else:
        original_api = github.api

        def api(path: str, *args: Any, **kwargs: Any) -> Any:
            if path == f"repos/{REPO}/issues/1":
                return dict(github.issue, labels=labels("assigned_agent:other"))
            return original_api(path, *args, **kwargs)

        monkeypatch.setattr(github, "api", api)
    if mismatch in ("author", "fork"):
        with pytest.raises(RuntimeError, match="workflow PR"):
            due_poll(worker, notifications=False, reconcile=True)
    else:
        due_poll(worker, notifications=False, reconcile=True)
    assert github.pull["assignees"] == [{"login": "manager"}]
    assert not any(path.endswith("/assignees") for path, _ in github.posts)


def test_reconciliation_resolves_inaccessible_notification_after_successful_issue_scan(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    establish_baseline(worker)
    queue.update(queue.next(), "review")
    original_api = github.api

    def api(path: str, *args: Any, **kwargs: Any) -> Any:
        if path == f"repos/{REPO}/pulls/99":
            raise RuntimeError("HTTP 404")
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", api)
    github.notifications = [notification(99, "2026-12-24T21:05:00Z", "PullRequest")]
    due_poll(worker)
    assert queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 1
    due_poll(worker, notifications=False, reconcile=True)
    assert queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
    assert not worker.errors and queue.summary()[0]["state"] == "review"

"""Recover issue publications across independent local queues."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import Mock

import pytest

from agent_worker_service import workflow, executor
from test_github_polling import due_poll, labels, manager_comment, workflow_pull
from test_github_workflow import CONFIG, environment, local_remote, reconcile_poll  # noqa: F401

REPO = CONFIG["repositories"][0]


@contextlib.contextmanager
def instance(github: Any, path: Path, agent: str | None = None) -> Iterator[tuple[workflow.Worker, workflow.Queue]]:
    queue = workflow.Queue(path)
    try:
        yield workflow.Worker(dict(CONFIG, agent_id=agent), github, queue), queue
    finally:
        queue.db.close()


def publication(job: Any, state: str = "waiting", *, identifier: int = 100, created: str = "2026-12-24T21:00:00Z", **fields: Any) -> dict[str, Any]:
    marker = dict(version=2, job_id=job["id"], agent_id=None, state=state, fingerprint=job["fingerprint"])
    marker.update(fields)
    return {
        "id": identifier,
        "created_at": created,
        "user": {"login": "developer"},
        "body": f"Response\n\n<!-- agent-worker:{json.dumps(marker)} -->",
    }


@pytest.mark.parametrize("state", ["waiting", "review", "done", "failed", "recovered", "legacy_review", "legacy_renamed_review"])
@pytest.mark.parametrize("rebuild", [False, True])
def test_fresh_instance_restores_published_state(
    environment: Any, tmp_path: Path, state: str, rebuild: bool, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    github, old, old_queue = environment
    legacy_review = state in ("legacy_review", "legacy_renamed_review")
    if state == "review" or legacy_review:
        github.pull = dict(workflow_pull(), html_url="https://github.com/owner/project/pull/2", assignees=[{"login": "developer"}])
    repository_identity = {}
    if state == "legacy_renamed_review":
        repository_identity = {"repository_ids": {REPO: 1}, "repository_aliases": {1: ["previous/project"]}}
        old.config.update(repository_identity)
    old.poll()
    job = old_queue.next()
    comment = publication(job, state, job_id=337)
    if legacy_review or state == "recovered":
        text = "Ambiguous response"
        if legacy_review:
            url = github.pull["html_url"]
            if state == "legacy_renamed_review":
                url = url.replace(REPO, "previous/project")
            text = f"Ready for review: {url}\n\nImplementation"
        comment["body"] = f"{text}\n\n<!-- agent-worker:337:{job['fingerprint']} -->"
    github.comments[1].append(comment)
    db = tmp_path / "fresh.sqlite3"
    expected = "review" if legacy_review else state
    version = 1 if legacy_review or state == "recovered" else 2
    with caplog.at_level("INFO", logger=workflow.LOGGER.name), instance(github, db) as (worker, queue):
        worker.config.update(repository_identity)
        if rebuild:
            worker.reconcile(REPO, rebuild=True)
        else:
            worker.poll()
        assert queue.next() is None
        error = "Invalid job configuration" if state == "failed" else ""
        assert queue.summary() == [{"id": 1, "repo": REPO, "issue": 1, "state": expected, "error": error, "kind": "issue"}]
        assert f"marker_version={version} state={expected}" in caplog.text
        reconcile_poll(worker)
        assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    with instance(github, db) as (worker, queue):
        worker.config.update(repository_identity)
        reconcile_poll(worker)
        assert queue.summary()[0]["state"] == expected
        assert queue.next() is None
        assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert github.posts == []


@pytest.mark.parametrize("delete_before_return", [True, False])
@pytest.mark.parametrize("first_state", ["waiting", "done"])
def test_transfer_recovers_latest_result_even_with_stale_local_history(environment: Any, tmp_path: Path, delete_before_return: bool, first_state: str) -> None:
    github, _, _ = environment
    github.issue["labels"] = labels("assigned_agent:stable")
    with instance(github, tmp_path / "stable.sqlite3", "stable") as (stable, stable_queue):
        stable.poll()
        original = stable_queue.next()
        assert original is not None
        first = publication(original, first_state, identifier=500, job_id=999, agent_id="stable")
        github.comments[1] = [first]
        reconcile_poll(stable)
        assert stable_queue.summary()[0]["state"] == first_state
        github.issue["labels"] = labels("assigned_agent:dev")
        due_poll(stable)
        assert stable_queue.summary()[0]["state"] == ("cancelled" if first_state == "waiting" else "done")
        with instance(github, tmp_path / "dev.sqlite3", "dev") as (dev, dev_queue):
            dev.poll()
            assert dev_queue.summary()[0]["state"] == first_state
            github.comments[1].append(manager_comment("Try again", 501))
            # A later bot comment must not mask published manager feedback.
            github.comments[1].append(dict(manager_comment("FYI", 502), user={"login": "developer"}))
            reconcile_poll(dev)
            new = dev_queue.next()
            assert new is not None
            assert new["id"] == 2 and new["fingerprint"] != original["fingerprint"]
            # The comment IDs and local job IDs need not increase with creation
            # time. Deliberately return the responses out of chronological order.
            second = publication(new, "done", identifier=200, created="2026-12-24T21:01:00Z", job_id=1, agent_id="dev")
            github.comments[1].insert(0, second)
            reconcile_poll(dev)
            assert dev_queue.summary()[0]["state"] == "done" and dev_queue.next() is None
        github.issue["labels"] = labels("assigned_agent:stable")
        if delete_before_return:
            github.comments[1] = [second, first]
        due_poll(stable)
        if not delete_before_return:
            assert stable_queue.summary()[0]["state"] == "done" and stable_queue.next() is None
            github.comments[1] = [second, first]
            reconcile_poll(stable)
        again = stable_queue.next()
        assert again is not None
        assert again["id"] > original["id"] and again["fingerprint"] == original["fingerprint"]
        reconcile_poll(stable)
        pending = stable_queue.next()
        assert pending is not None and pending["id"] == again["id"]
        assert stable_queue.db.execute("SELECT COUNT(*) FROM jobs WHERE state='queued'").fetchone()[0] == 1
    assert github.posts == []


def test_marker_order_breaks_creation_time_ties_by_comment_id(environment: Any, tmp_path: Path) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    github.comments[1] = [publication(job, "done", identifier=200, job_id=1), publication(job, "waiting", identifier=100, job_id=999)]
    with instance(github, tmp_path / "fresh.sqlite3") as (fresh, fresh_queue):
        fresh.poll()
        assert fresh_queue.summary()[0]["state"] == "done"
        assert fresh_queue.next() is None


def test_repeated_recovery_discards_older_interrupted_jobs(environment: Any) -> None:
    github, worker, queue = environment
    worker.poll()
    old = queue.next()
    github.comments[1].append(manager_comment("More details", 99))
    reconcile_poll(worker)
    latest = queue.next()
    github.comments[1].append(publication(latest, "waiting"))
    reconcile_poll(worker)
    assert queue.next() is None
    # A stale running row can be requeued during startup recovery.
    queue.update(old, "running")
    queue.recover_running()
    reconcile_poll(worker)
    assert queue.next() is None
    assert queue.summary()[0]["state"] == "waiting"
    assert queue.db.execute("SELECT state FROM jobs WHERE id=?", (old["id"],)).fetchone()[0] == "superseded"
    assert github.posts == []


@pytest.mark.parametrize(
    "invalid",
    [
        "author",
        "deleted_author",
        "version",
        "state",
        "fingerprint",
        "agent",
        "job_id",
        "malformed",
        "quoted",
        "fenced",
        "indented",
        "inline",
        "embedded",
        "review_marker",
        "pr_only",
    ],
)
def test_invalid_or_unrelated_markers_do_not_suppress_new_work(environment: Any, tmp_path: Path, invalid: str) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    item = publication(job)
    if invalid == "author":
        item["user"] = {"login": "stranger"}
    elif invalid == "deleted_author":
        item["user"] = None
    elif invalid == "version":
        item = publication(job, version=3)
    elif invalid == "state":
        item = publication(job, "queued")
    elif invalid == "fingerprint":
        item = publication(job, fingerprint="bad")
    elif invalid == "agent":
        item = publication(job, agent_id=42)
    elif invalid == "job_id":
        item = publication(job, job_id=True)
    elif invalid == "malformed":
        item["body"] = "Response\n\n<!-- agent-worker:{not json} -->"
    elif invalid == "quoted":
        item["body"] = "> " + item["body"].replace("\n", "\n> ")
    elif invalid == "fenced":
        item["body"] = "```html\n" + item["body"]  # No closing fence; the marker is still code.
    elif invalid == "indented":
        item["body"] = item["body"].replace("\n\n", "\n\n    ")
    elif invalid == "inline":
        item["body"] = item["body"].replace("\n\n", " ")
    elif invalid == "embedded":
        item["body"] += "\n\nMore text"
    elif invalid == "review_marker":
        item["body"] = item["body"].replace("agent-worker:", "agent-worker-review:")
    elif invalid == "pr_only":
        github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}])
    github.comments[2 if invalid == "pr_only" else 1].append(item)
    with instance(github, tmp_path / "fresh.sqlite3") as (fresh, fresh_queue):
        fresh.poll()
        assert fresh_queue.next() is not None
        assert fresh_queue.summary()[0]["state"] == "queued"
    assert github.posts == []


def test_preexecution_recovers_an_intervening_publication(environment: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    github.comments[1].append(publication(job, "done", job_id=123, agent_id="other"))
    codex = Mock(side_effect=AssertionError("Codex must not start"))
    command = Mock(side_effect=AssertionError("Git must not run"))
    monkeypatch.setattr(executor, "run_codex", codex)
    monkeypatch.setattr(workflow, "command", command)
    queue.update(job, "running")
    worker.execute(job)
    assert queue.summary()[0]["state"] == "done"
    assert queue.next() is None
    codex.assert_not_called()
    command.assert_not_called()
    assert github.posts == []


def test_prepublication_recovers_an_intervening_publication(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    assert job is not None

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        (path / "feature.txt").write_text("Local implementation\n")
        github.comments[1].append(publication(job, "done", job_id=337, agent_id="other"))
        return {"status": "ready", "title": "Result", "message": "Implemented"}

    monkeypatch.setattr(executor, "run_codex", codex)
    command = Mock(wraps=workflow.command)
    monkeypatch.setattr(workflow, "command", command)
    queue.update(job, "running")
    worker.execute(job)
    assert queue.summary()[0]["state"] == "done" and queue.next() is None
    assert len(github.posts) == 2
    assert not any(call.args[:2] in (("git", "commit"), ("git", "push")) for call in command.call_args_list)
    assert (worker.checkouts / REPO / "issue-1/feature.txt").read_text() == "Local implementation\n"


def test_fingerprint_ignores_publication_and_routing_metadata(environment: Any) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    context = json.loads(job["context"])
    github.comments[1].append(publication(job, "waiting", agent_id="other"))
    refreshed = workflow.collect_context(github, worker.config, REPO, github.issue)
    assert workflow.fingerprint(dict(refreshed, agent_id="dev", job_id=337, poll_timestamp="2026-12-24T21:05:00Z")) == job["fingerprint"]
    assert workflow.fingerprint(context) == job["fingerprint"]


@pytest.mark.parametrize("stage", ["poll", "execution"])
def test_failed_history_read_retains_target_for_restart(environment: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    github, worker, queue = environment
    worker.poll()
    job = queue.next()
    github.comments[1].append(publication(job))
    db = tmp_path / "second.sqlite3"
    original_items = github.items

    def fail_comments(path: str) -> Any:
        if path.endswith("/issues/1/comments"):
            raise RuntimeError("comment page failed")
        return original_items(path)

    with instance(github, db) as (fresh, fresh_queue):
        if stage == "execution":
            marker = github.comments[1].pop()
            fresh.poll()
            queued = fresh_queue.next()
            assert queued is not None
            github.comments[1].append(marker)
        monkeypatch.setattr(github, "items", fail_comments)
        if stage == "execution":
            assert queued is not None
            fresh.execute(queued)
            assert fresh_queue.next() is not None
        else:
            fresh.poll()
            assert fresh_queue.next() is None
        assert fresh_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 1
        assert REPO in fresh.errors
    monkeypatch.setattr(github, "items", original_items)
    with instance(github, db) as (fresh, fresh_queue):
        fresh.poll()
        assert fresh_queue.next() is None and fresh_queue.summary()[0]["state"] == "waiting"
        assert fresh_queue.db.execute("SELECT COUNT(*) FROM investigations").fetchone()[0] == 0
    assert github.posts == []




def test_published_pr_feedback_queues_one_turn(environment: Any, tmp_path: Path) -> None:
    github, old, old_queue = environment
    github.pull = dict(workflow_pull(), assignees=[{"login": "developer"}], updated_at=github.issue["updated_at"], comments=0)
    old.poll()
    github.comments[1] = [publication(old_queue.next(), "review")]
    with instance(github, tmp_path / "fresh.sqlite3") as (worker, queue):
        worker.poll()
        assert queue.summary()[0]["state"] == "review"
        github.inline.append(dict(manager_comment("Add validation", 555), path="feature.py", line=1))
        github.comments[2].append(dict(manager_comment("Own bot reply", 556), user={"login": "developer"}))
        github.pull["updated_at"] = "2026-12-24T21:05:00Z"
        due_poll(worker, notifications=False)
        job = queue.next()
        assert job is not None and job["id"] == 2
        assert "Add validation" in job["context"]
        reconcile_poll(worker)
        pending = queue.next()
        assert pending is not None and pending["id"] == job["id"]
        assert queue.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    assert github.posts == []


@pytest.mark.parametrize("condition", ["closed", "merged", "unassigned", "different_agent", "unregistered"])
def test_publication_cannot_override_eligibility(environment: Any, tmp_path: Path, condition: str) -> None:
    github, old, old_queue = environment
    old.poll()
    github.comments[1] = [publication(old_queue.next(), "review")]
    if condition in ("closed", "merged"):
        github.pull = dict(workflow_pull(), state="closed", merged_at="2026-12-24T21:00:00Z" if condition == "merged" else None)
    elif condition == "unassigned":
        github.issue["assignees"] = []
    elif condition == "different_agent":
        github.issue["labels"] = labels("assigned_agent:other")
    with instance(github, tmp_path / "fresh.sqlite3") as (worker, queue):
        if condition == "unregistered":
            worker.config["repositories"] = []
        worker.poll()
        assert queue.next() is None
        assert queue.summary() == []
    assert github.posts == []


@pytest.mark.parametrize("state", ["waiting", "done", "review"])
def test_new_final_marker_encodes_processed_context(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    github, worker, queue = environment
    # The routing label may contain characters that need escaping inside an HTML comment.
    agent = 'dev-->"<test>--'
    worker.config["agent_id"] = agent
    github.issue["labels"] = labels(f"assigned_agent:{agent}")

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        if state == "review":
            (path / "feature.txt").write_text("Feature\n")
        return {"status": "waiting" if state == "waiting" else "ready", "title": "Result", "message": "Human response mentioning `<!--`"}

    monkeypatch.setattr(executor, "run_codex", codex)
    worker.poll()
    job = queue.next()
    assert job is not None
    worker.execute(job)
    body = github.comments[1][0]["body"]
    assert "Human response mentioning `<!--`" in body
    assert body.count("<!-- agent-worker:") == 1 and body.count("-->") == 2
    assert workflow.parse_issue_marker(body) == {
        "version": 2,
        "job_id": job["id"],
        "agent_id": agent,
        "state": state,
        "fingerprint": job["fingerprint"],
    }
    assert queue.summary()[0]["state"] == state
    reconcile_poll(worker)
    assert queue.next() is None


def test_retry_legacy_intermediate_pr_reply_uses_saved_result(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    calls = 0

    def codex(path: Path, *args: Any, execution_attempt: int | None = None) -> dict[str, str]:
        nonlocal calls
        calls += 1
        (path / "feature.txt").write_text(f"Feature {calls}\n")
        return {"status": "ready", "title": "Feature", "message": "Implemented"}

    monkeypatch.setattr(executor, "run_codex", codex)
    worker.poll()
    first = queue.next()
    assert first is not None
    worker.execute(first)
    github.comments[1][0]["body"] = f"Ready for review: {github.pull['html_url']}\n\nImplemented\n\n<!-- agent-worker:{first['id']}:{first['fingerprint']} -->"
    github.comments[1].append(manager_comment("Improve the feature", 100))
    reconcile_poll(worker)
    job = queue.next()
    assert job is not None
    original_api = github.api

    def fail_review_request(path: str, *args: Any, **kwargs: Any) -> Any:
        if path.endswith("requested_reviewers"):
            raise RuntimeError("network failure")
        return original_api(path, *args, **kwargs)

    monkeypatch.setattr(github, "api", fail_review_request)
    with pytest.raises(RuntimeError, match="network failure"):
        worker.execute(job)
    # Simulate the intermediate response and persisted job from the old worker.
    github.comments[2][0]["body"] = f"Implemented\n\n<!-- agent-worker:{job['id']}:{job['fingerprint']} -->"
    previous = json.loads(job["context"])
    previous.pop("publication")
    with queue.db:
        queue.db.execute("UPDATE jobs SET context=?, state='failed' WHERE id=?", (json.dumps(previous), job["id"]))
    monkeypatch.setattr(github, "api", original_api)
    reconcile_poll(worker)
    assert queue.summary()[0]["state"] == "failed"  # PR reply is not a completion signal.
    queue.update(job, "queued")  # The existing retry command.
    worker.execute(job)
    assert calls == 2 and len(github.comments[2]) == 1
    assert len(github.comments[1]) == 3
    marker = workflow.parse_issue_marker(github.comments[1][-1]["body"])
    assert marker and marker["version"] == 2 and marker["state"] == "review"
    assert queue.summary()[0]["state"] == "review"


def test_lost_final_response_recovers_without_repeating_publication(environment: Any, local_remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github, worker, queue = environment
    codex = Mock(return_value={"status": "waiting", "title": "Question", "message": "Which format?"})
    monkeypatch.setattr(executor, "run_codex", codex)
    original_api = github.api

    def lost_response(path: str, *args: Any, **kwargs: Any) -> Any:
        result = original_api(path, *args, **kwargs)
        if "/comments/" in path and args and args[0] == "PATCH":
            raise RuntimeError("lost response")
        return result

    worker.poll()
    job = queue.next()
    assert job is not None
    monkeypatch.setattr(github, "api", lost_response)
    with pytest.raises(RuntimeError, match="lost response"):
        worker.execute(job)
    queue.update(job, "failed")
    monkeypatch.setattr(github, "api", original_api)
    reconcile_poll(worker)
    assert queue.summary()[0]["state"] == "waiting"
    assert queue.next() is None and len(github.posts) == 2
    codex.assert_called_once()


def test_lost_start_response_reconciles_marker_before_execution(environment, local_remote, monkeypatch):
    github, worker, queue = environment
    codex = Mock(return_value={"status": "waiting", "title": "Question", "message": "Which format?"})
    monkeypatch.setattr(executor, "run_codex", codex)
    original_api = github.api

    def lost_response(path, *args, **kwargs):
        result = original_api(path, *args, **kwargs)
        if path.endswith("/issues/1/comments") and args and args[0] == "POST":
            raise RuntimeError("lost response")
        return result

    worker.poll()
    job = queue.next()
    assert not github.comments[1]
    monkeypatch.setattr(github, "api", lost_response)
    with pytest.raises(RuntimeError, match="lost response"):
        worker.execute(job)
    codex.assert_not_called()
    assert len(github.comments[1]) == 1
    assert queue.execution(job["id"])["marker"] in github.comments[1][0]["body"]
    monkeypatch.setattr(github, "api", original_api)
    restarted_queue = workflow.Queue(queue.path)
    try:
        restarted = workflow.Worker(worker.config.copy(), github, restarted_queue)
        restarted.execute(restarted_queue.next())
    finally:
        restarted_queue.db.close()
    codex.assert_called_once()
    assert len(github.comments[1]) == 1
    assert queue.execution(job["id"])["comment_id"] == github.comments[1][0]["id"]
    assert queue.summary()[0]["state"] == "waiting"


def test_execution_failure_edits_start_comment(environment, local_remote, monkeypatch):
    github, worker, queue = environment
    monkeypatch.setattr(executor, "run_codex", Mock(side_effect=RuntimeError("failure")))
    worker.poll()
    job = queue.next()
    with pytest.raises(RuntimeError, match="failure"):
        worker.execute(job)
    assert len(github.comments[1]) == 1
    assert "Execution failed" in github.comments[1][0]["body"]
    assert f"Job {job['id']}\n" in github.comments[1][0]["body"]
    assert f"Job #{job['id']}" not in github.comments[1][0]["body"]
    assert workflow.parse_issue_marker(github.comments[1][0]["body"]) is None
    assert queue.execution(job["id"])["attempts"][0]["state"] == "failed"

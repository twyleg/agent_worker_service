"""End-to-end service tests with fake GitHub, real local Git and a fake Codex CLI."""
from __future__ import annotations

import base64
import io
import json
import re
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from agent_worker_service import __version__, cli, web, workflow
from agent_worker_service.config import Identity, Paths
from agent_worker_service.git_operations import atomic_json
from agent_worker_service.runtime import Runtime
from agent_worker_service.store import Store
from test_github_workflow import FakeGitHub, git, local_remote  # noqa: F401
from test_github_reviews import review_environment  # noqa: F401

REPO = "owner/project"
MANAGEMENT = "test-management-secret"
REGISTRATION = "test-registration-secret"
MACHINE = "test-machine-secret"
MANAGER = "test-manager-secret"
AUTH = {"Authorization": f"Bearer {MANAGEMENT}"}
REGISTER = {"Authorization": f"Bearer {REGISTRATION}"}
REGISTRATION_BODY = {"repository": REPO, "manager": "manager", "developer": "developer"}

FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
if args == ["app-server"]:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" in request:
            result = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 2000000000}}}
            print(json.dumps({"id": request["id"], "result": result}), flush=True)
    sys.exit(0)
prompt = sys.stdin.read()
trace = Path(os.environ["CODEX_TRACE"])
with trace.open("a") as out:
    out.write(json.dumps({"args": args, "prompt": prompt}) + "\\n")
print("Codex <script>untrusted</script> test-machine-secret test-management-secret", flush=True)
gate = Path(os.environ["CODEX_GATE"])
while not gate.exists():
    time.sleep(0.03)
if "danger-full-access" in args or "workspace-write" in args:
    feature = Path("feature.txt")
    feature.write_text((feature.read_text() if feature.exists() else "") + "feature\\n")
    result = {"title": "Implement feature", "message": "Implemented and tested.", "status": "ready"}
else:
    result = {"summary": "Reviewed", "findings": []}
if "--json" in args:
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20}}), flush=True)
print("Final test-registration-secret", end="", flush=True)
Path(args[args.index("--output-last-message") + 1]).write_text(json.dumps(result))
"""


def setup_paths(root: Path, *, unrestricted=True) -> Paths:
    paths = Paths(root)
    paths.prepare()
    atomic_json(paths.identity, Identity(developer="developer", manager="manager", allow_unrestricted=unrestricted).model_dump())
    for path, token in ((paths.machine_token, MACHINE), (paths.management_token, MANAGEMENT), (paths.registration_token, REGISTRATION)):
        path.write_text(token + "\n")
        path.chmod(0o600)
    return paths


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.025)
    raise AssertionError("Timed out waiting for service condition")


def state(client: TestClient, name: str):
    data = client.get("/api/v1/jobs", headers=AUTH).json()
    return data["items"][0] if data["items"] and data["items"][0]["state"] == name else None


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "codex"
    executable.write_text(FAKE_CODEX)
    executable.chmod(0o700)
    import os
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    trace, gate = tmp_path / "trace.jsonl", tmp_path / "gate"
    monkeypatch.setenv("CODEX_TRACE", str(trace))
    monkeypatch.setenv("CODEX_GATE", str(gate))
    try:
        yield trace, gate
    finally:
        gate.touch()


@pytest.fixture
def service_paths(tmp_path):
    return setup_paths(tmp_path / "service")


def connect(paths, github):
    return TestClient(web.create_app(paths, runtime=Runtime(paths, github=github)))


def admit(client):
    response = client.post("/api/v1/repositories", headers=REGISTER, json=REGISTRATION_BODY)
    assert response.status_code == 202, response.text


def test_registration_run_restart_recover_followup_and_browser(service_paths, fake_codex, local_remote, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "read_models", Mock(return_value=["next-model"]))
    trace, gate = fake_codex
    github = FakeGitHub()
    github.issue["title"] = "<script>unsafe</script>"
    with connect(service_paths, github) as client:
        try:
            assert client.get("/api/v1/health").status_code == 200
            assert client.patch("/api/v1/config", headers=AUTH, json={"interval": 1}).status_code == 200
            admit(client)
            wait_for(lambda: trace.exists())
            job = wait_for(lambda: state(client, "running"))
            started = time.monotonic()
            dashboard = client.get("/", auth=("admin", MANAGEMENT))
            detail = client.get(f"/jobs/{job['id']}", auth=("admin", MANAGEMENT))
            assert dashboard.status_code == detail.status_code == 200
            assert f'<strong>1</strong>\n    <small><a href="/jobs/{job["id"]}">{REPO}#{job["issue"]}</a></small>' in dashboard.text
            assert 'class="worker-phase active" title="Job execution"' in dashboard.text
            assert "unsafe</script>" not in detail.text
            assert "&lt;script&gt;" in detail.text
            assert "Model source" in detail.text and "Reasoning effort source" in detail.text
            assert "Codex default" in detail.text
            wait_for(lambda: "[redacted]" in client.get(f"/api/v1/jobs/{job['id']}/logs", headers=AUTH).json()["log"])
            assert time.monotonic() - started < 2
            assert MACHINE not in detail.text and MANAGEMENT not in detail.text
            raw_log = (service_paths.state / "runs" / str(job["id"]) / "codex.log").read_text()
            assert MACHINE not in raw_log and MANAGEMENT not in raw_log
            assert "[redacted]" in raw_log
            for url in ("/jobs", "/repositories", "/settings", "/static/style.css"):
                assert client.get(url, auth=("admin", MANAGEMENT)).status_code == 200
            # Runtime configuration is pending while the first Codex invocation is blocked.
            updated = client.patch("/api/v1/config", headers=AUTH, json={"model": "next-model", "reasoning_effort": "high"})
            assert updated.json()["pending"] is True
            assert updated.json()["effective"]["model"] is None
            paused = client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
            assert paused.json()["pause_pending"] is True
            for _ in range(3):
                assert client.post("/api/v1/polls", headers=AUTH).status_code == 202
            assert client.get("/api/v1/status", headers=AUTH).json()["poll_requested"]
        finally:
            gate.touch()
        done = wait_for(lambda: state(client, "review"))
        wait_for(lambda: client.get("/api/v1/status", headers=AUTH).json()["paused"])
        details = client.get(f"/api/v1/jobs/{done['id']}", headers=AUTH).json()
        assert details["pull_url"].endswith("/pull/2")
        attempt = details["execution"]["attempts"][0]
        assert attempt["model"] == "Codex default"
        assert attempt["usage"]["total_tokens"] == 120
        assert attempt["account_changes"]["codex"]["300"] == 0
        assert [event["state"] for event in details["transitions"]] == ["queued", "running", "review"]
        assert git("show", "refs/heads/agent-worker/issue-1:feature.txt", cwd=local_remote) == "feature"
        assert len(trace.read_text().splitlines()) == 1
        assert github.pull is not None
        assert len(github.comments[1]) == 1
        assert MACHINE not in (service_paths.state / "runs" / str(done["id"]) / "codex.log").read_text()

    # Restart with the same DB, then recover the publication from GitHub with a fresh DB.
    with connect(service_paths, github) as client:
        wait_for(lambda: client.get("/api/v1/status", headers=AUTH).json().get("last_poll"))
        assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
        assert state(client, "review")
        assert len(trace.read_text().splitlines()) == 1
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] == "next-model"

    fresh = setup_paths(tmp_path / "fresh")
    with connect(fresh, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1, "model": "next-model", "reasoning_effort": "high"})
        admit(client)
        wait_for(lambda: state(client, "review"))
        assert len(trace.read_text().splitlines()) == 1
        # A browser pause/resume uses the same service operations.
        dashboard = client.get("/", auth=("admin", MANAGEMENT))
        csrf = re.search(r'name="token" value="([^"]+)"', dashboard.text)[1]
        assert client.post("/actions/pause", auth=("admin", MANAGEMENT), data={"token": csrf, "paused": "true"}, follow_redirects=False).status_code == 303
        assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
        github.comments[1].append({"id": 100, "body": "Please extend the feature", "user": {"login": "manager"}})
        github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
        client.post("/api/v1/polls", headers=AUTH)
        wait_for(lambda: state(client, "queued"))
        assert len(trace.read_text().splitlines()) == 1
        client.post("/actions/pause", auth=("admin", MANAGEMENT), data={"token": csrf, "paused": "false"})
        wait_for(lambda: state(client, "review"))
        client.post("/actions/poll", auth=("admin", MANAGEMENT), data={"token": csrf})
        time.sleep(1.2)
        assert len(trace.read_text().splitlines()) == 2
        second = json.loads(trace.read_text().splitlines()[1])
        assert "next-model" in second["args"]
        assert 'model_reasoning_effort="high"' in second["args"]
        assert "Please extend the feature" in second["prompt"]
        assert len(github.comments[1]) == 3
        assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1


def test_removal_during_codex_prevents_all_publication(service_paths, fake_codex, local_remote):
    trace, gate = fake_codex
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        try:
            admit(client)
            wait_for(lambda: trace.exists())
            wait_for(lambda: state(client, "running"))
            start = time.monotonic()
            assert client.delete("/api/v1/repositories/owner/project", headers=AUTH).status_code == 204
            assert time.monotonic() - start < 2
            assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]
        finally:
            gate.touch()
        wait_for(lambda: not client.get("/api/v1/status", headers=AUTH).json().get("active_job"))
        assert state(client, "cancelled")
        assert len(github.posts) == 1 and github.posts[0][0].endswith("/issues/1/comments")
        assert git("branch", "--list", cwd=local_remote) == "* main"


def test_lost_pr_response_retry_reuses_completed_result(service_paths, fake_codex, local_remote, monkeypatch):
    trace, gate = fake_codex
    gate.touch()
    github = FakeGitHub()
    api = github.api

    def lost(path, method="GET", body=None, pages=False):
        result = api(path, method, body, pages)
        if path.endswith("/pulls") and method == "POST":
            raise RuntimeError("Connection lost after PR creation")
        return result

    monkeypatch.setattr(github, "api", lost)
    with connect(service_paths, github) as client:
        admit(client)
        failed = wait_for(lambda: state(client, "failed"))
        monkeypatch.setattr(github, "api", api)
        assert client.post(f"/api/v1/jobs/{failed['id']}/retries", headers=AUTH).status_code == 202
        wait_for(lambda: state(client, "review"))
        assert len(trace.read_text().splitlines()) == 1
        assert sum(path == "repos/owner/project/pulls" for path, _ in github.posts) == 1
        assert len(github.comments[1]) == 1
        assert github.comments[2] == []


def test_authentication_validation_csrf_and_assets(service_paths, monkeypatch):
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        assert client.get("/api/v1/version").json() == {"api_version": "v1", "version": __version__}
        assert client.get("/api/v1/status").status_code == 401
        assert client.get("/api/v1/status", headers=REGISTER).status_code == 401
        assert client.post("/api/v1/repositories", headers=AUTH, json=REGISTRATION_BODY).status_code == 403
        assert client.post("/api/v1/repositories", auth=("admin", MANAGEMENT), json=REGISTRATION_BODY).status_code == 403
        assert client.post("/api/v1/repositories", headers=REGISTER, json=dict(REGISTRATION_BODY, manager="other")).status_code == 409
        assert client.post("/api/v1/repositories", headers=REGISTER, json=dict(REGISTRATION_BODY, repository="../bad")).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"interval": 0}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"developer": "other"}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"agent_id": ""}).status_code == 422
        assert client.patch("/api/v1/config", headers=AUTH, json={"model": " "}).status_code == 422
        assert client.post("/actions/poll", auth=("admin", MANAGEMENT), data={"token": "wrong"}).status_code == 403
        assert client.post("/api/v1/polls", auth=("admin", MANAGEMENT)).status_code == 403
        assert client.get("/api/v1/jobs/99", headers=AUTH).status_code == 404
        assert client.get("/api/v1/jobs?limit=999", headers=AUTH).status_code == 422
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["interval"] == 10
        monkeypatch.setattr(web, "read_usage", Mock(side_effect=RuntimeError(MACHINE)))
        assert client.get("/api/v1/usage", headers=AUTH).json() == {"available": False, "error": "[redacted]"}
        dashboard = client.get("/", auth=("admin", MANAGEMENT)).text
        assert "stylesheet" in dashboard
        assert __version__ in dashboard
        assert client.get("/static/style.css").status_code == 200
        assert "/api/v1/repositories" in client.get("/openapi.json").json()["paths"]
        for url in ("/api/v1/config", "/api/v1/status", "/api/v1/repositories", "/api/v1/jobs"):
            response = client.get(url, headers=AUTH)
            assert all(secret not in response.text for secret in (MANAGEMENT, REGISTRATION, MACHINE))


def test_browser_monitoring_controls(service_paths: Paths) -> None:
    github = FakeGitHub()
    github.issue["assignees"] = []
    browser_auth = ("admin", MANAGEMENT)
    action = "/actions/monitoring-id/1"
    with connect(service_paths, github) as client:
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json())
        page = client.get("/repositories", auth=browser_auth)
        assert page.status_code == 200
        assert f'action="{action}"' in page.text
        assert page.text.count("data-repository-filter>") == 9
        assert re.search(r'data-enabled-when-checked="true" aria-label="Enable monitoring for owner/project"\s+checked', page.text)
        assert 'name="filter-monitoring" title="Filter Enable monitoring"' in page.text
        assert 'data-column="monitoring" data-label="Enable monitoring" data-filter-value="Yes"' in page.text
        assert '<noscript><button class="secondary">Disable monitoring</button></noscript>' in page.text
        assert 'aria-label="Allow unrestricted execution for owner/project"' in page.text
        assert page.text.count("data-repository-toggle ") == 2
        assert 'action="/actions/repository-execution-id/1"' in page.text
        csrf = re.search(r'name="token" value="([^"]+)"', page.text)[1]
        form = {"enabled": "false", "token": csrf}
        assert client.post(action, data=form).status_code == 401
        assert client.post(action, headers=REGISTER, data=form).status_code == 401
        assert client.post(action, auth=browser_auth, data=dict(form, token="wrong")).status_code == 403
        assert client.post(action, auth=browser_auth, data=form, follow_redirects=False).status_code == 303
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]
        fragment = client.get("/repositories", auth=browser_auth, headers={"X-Live-Fragment": "repository-table"})
        assert re.search(r'aria-label="Enable monitoring for owner/project"\s+hidden', fragment.text)
        assert 'data-column="monitoring" data-label="Enable monitoring" data-filter-value="No"' in fragment.text
        assert '<noscript><button class="secondary">Enable monitoring</button></noscript>' in fragment.text
        assert not re.search(r'aria-label="Allow unrestricted execution for owner/project"\s+checked', fragment.text)
        execution = "/actions/repository-execution-id/1"
        assert client.post(execution, auth=browser_auth, data=dict(form, enabled="true"),
                           headers={"X-Live-Action": "1"}).status_code == 204
        page = client.get("/repositories", auth=browser_auth)
        assert re.search(r'aria-label="Allow unrestricted execution for owner/project"\s+checked', page.text)
        assert client.post(action, auth=browser_auth, data=dict(form, enabled="true"), follow_redirects=False).status_code == 303
        assert not client.get("/api/v1/repositories", headers=AUTH).json()[0]["blacklisted"]
        fragment = client.get("/repositories", auth=browser_auth, headers={"X-Live-Fragment": "repository-table"})
        assert re.search(r'aria-label="Enable monitoring for owner/project"\s+checked', fragment.text)


def test_direct_api_registration_still_requires_machine_checks(service_paths: Paths) -> None:
    github = FakeGitHub()
    github.protected = False
    route = "/api/v1/repositories/direct"
    body = {"repository": REPO}
    browser_auth = ("admin", MANAGEMENT)
    with connect(service_paths, github) as client:
        assert client.post(route, json=body).status_code == 401
        assert client.post(route, headers=REGISTER, json=body).status_code == 401
        assert client.post(route, auth=browser_auth, json=body).status_code == 403
        assert client.post(route, headers=AUTH, json={"repository": "../bad"}).status_code == 422
        assert client.post(route, headers=AUTH, json=REGISTRATION_BODY).status_code == 422
        response = client.post(route, headers=AUTH, json=body)
        assert response.status_code == 202
        assert response.json()["name"] == REPO
        assert response.json()["state"] in ("pending", "blocked", "inaccessible")
        assert "generation" not in response.json()
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "blocked")
        registered = client.get("/api/v1/repositories", headers=AUTH).json()
        assert "unprotected" in registered[0]["error"]
        page = client.get("/repositories", auth=browser_auth)
        csrf = re.search(r'name="token" value="([^"]+)"', page.text)[1]
        assert client.post(route, auth=browser_auth, headers={"X-CSRF-Token": csrf}, json=body).status_code == 202
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "blocked"
        assert client.get("/api/v1/jobs", headers=AUTH).json()["total"] == 0
        assert not github.posts


def test_duplicate_worker_prevention(service_paths):
    with connect(service_paths, FakeGitHub()):
        with pytest.raises(RuntimeError, match="already owns"):
            with connect(service_paths, FakeGitHub()):
                pass


def test_manager_verification_never_sends_manager_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    github.login = "manager"
    github_client = Mock(return_value=github)
    monkeypatch.setattr(cli, "GitHub", github_client)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: REGISTRATION)
    post = Mock(return_value=Mock(status_code=202))
    monkeypatch.setattr(cli.requests, "post", post)
    home = tmp_path / "trusted-client"
    args = ["--home", str(home), "verify", REPO, "--manager", "manager", "--developer", "developer",
            "--token-stdin", "--service-url", "http://127.0.0.1:8765"]
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 0
    github_client.assert_called_once_with(MANAGER)
    assert MANAGER not in repr(post.call_args)
    assert post.call_args.kwargs["headers"] == REGISTER
    assert post.call_args.kwargs["json"] == REGISTRATION_BODY
    github.login = "developer"
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 1
    github.login = "manager"
    github.protection["required_pull_request_reviews"]["require_code_owner_reviews"] = False
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MANAGER + "\n"))
    assert cli.main(args) == 1
    post.assert_called_once()
    assert not home.exists()


def test_registration_does_not_authorize_invitation_acceptance(service_paths, monkeypatch):
    github = FakeGitHub()
    github.issue["assignees"] = []
    items = github.items
    github.get_accessible_repositories = lambda: []

    def fake_items(path):
        if path == "user/repository_invitations":
            return [{"id": 13, "repository": {"full_name": "other/repo"}},
                    {"id": 14, "repository": {"full_name": REPO}}]
        return items(path)

    monkeypatch.setattr(github, "items", fake_items)
    with connect(service_paths, github) as client:
        admit(client)
        wait_for(lambda: len(client.get("/api/v1/invitations", headers=AUTH).json()["invitations"]) == 2)
        assert not github.posts
        assert client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] != "ready"


class RecordingExecutor:
    def __init__(self):
        self.issues = []

    def issue(self, workdir, context, directory, config):
        self.issues.append(context)
        return {"status": "waiting", "title": "Clarification", "message": "Please clarify"}

    def review(self, workdir, context, directory, config):
        raise AssertionError("Unexpected review")


def test_coalesced_poll_rate_limit_and_persisted_pause(service_paths, local_remote):
    github = FakeGitHub()
    github.retry_at = time.time() + 0.8
    executor = RecordingExecutor()
    with TestClient(web.create_app(service_paths, runtime=Runtime(service_paths, github=github, executor=executor))) as client:
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": True})
        admit(client)
        for _ in range(3):
            assert client.post("/api/v1/polls", headers=AUTH).status_code == 202
        assert client.get("/api/v1/status", headers=AUTH).json()["poll_requested"]
        assert github.discovery_calls == []
        wait_for(lambda: state(client, "queued"))
        assert not executor.issues
        wait_for(lambda: not client.get("/api/v1/status", headers=AUTH).json()["poll_requested"])
        client.patch("/api/v1/worker", headers=AUTH, json={"paused": False})
        wait_for(lambda: state(client, "waiting"))
        assert len(executor.issues) == 1
        assert len(github.comments[1]) == 1


def test_blocked_admission_requires_confirmed_nonadmin_access(service_paths, monkeypatch):
    github = FakeGitHub()
    api = github.api

    def missing_admin(path, method="GET", body=None, pages=False):
        if path == f"repos/{REPO}":
            return {"default_branch": "main", "permissions": {"push": True}}
        return api(path, method, body, pages)

    monkeypatch.setattr(github, "api", missing_admin)
    with connect(service_paths, github) as client:
        admit(client)
        wait_for(lambda: client.get("/api/v1/repositories", headers=AUTH).json()[0]["state"] == "insufficient")
        assert client.get("/api/v1/jobs", headers=AUTH).json()["total"] == 0
        assert not github.posts


def test_init_uses_private_separate_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    github_client = Mock(return_value=github)
    monkeypatch.setattr(cli, "GitHub", github_client)
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(MACHINE + "\n"))
    root = tmp_path / "new"
    args = ["--home", str(root), "init", "--developer", "developer", "--manager", "manager", "--token-stdin"]
    assert cli.main(args) == 0
    github_client.assert_called_once_with(MACHINE)
    paths = Paths(root)
    assert paths.machine_token.read_text().strip() == MACHINE
    assert paths.management_token.read_text() != paths.registration_token.read_text()
    assert not Identity.model_validate_json(paths.identity.read_text()).allow_unrestricted
    for path in (paths.machine_token, paths.management_token, paths.registration_token, paths.identity):
        assert path.stat().st_mode & 0o777 == 0o600
    before = paths.management_token.read_text()
    assert cli.main(args) == 1
    assert paths.management_token.read_text() == before


def test_cli_init_interactive_prompts_and_default_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    usernames = Mock(side_effect=["developer", "manager"])
    token_prompt = Mock(return_value=MACHINE)
    monkeypatch.setattr("builtins.input", usernames)
    monkeypatch.setattr(cli.getpass, "getpass", token_prompt)
    github_client = Mock(return_value=FakeGitHub())
    monkeypatch.setattr(cli, "GitHub", github_client)

    assert cli.main(["init", "--allow-unrestricted"]) == 0

    assert usernames.call_count == 2
    token_prompt.assert_called_once_with("GitHub personal access token: ")
    github_client.assert_called_once_with(MACHINE)
    paths = Paths(tmp_path / "agent-worker-service")
    assert paths.machine_token.read_text().strip() == MACHINE
    assert Identity.model_validate_json(paths.identity.read_text()).allow_unrestricted


@pytest.mark.parametrize("options, host, port", [([], "127.0.0.1", 8765), (["--host", "localhost", "--port", "9000"], "localhost", 9000)])
def test_cli_serve_starts_one_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], host: str, port: int) -> None:
    paths = setup_paths(tmp_path / "service")
    application = Mock()
    create_app = Mock(return_value=application)
    run = Mock()
    monkeypatch.setattr(cli, "create_app", create_app)
    monkeypatch.setattr(cli.uvicorn, "run", run)

    assert cli.main(["--home", str(paths.root), "serve", *options]) == 0

    create_app.assert_called_once()
    assert create_app.call_args.args[0].root == paths.root
    run.assert_called_once_with(application, host=host, port=port, workers=1, timeout_graceful_shutdown=7300, access_log=False)


@pytest.mark.parametrize("args", [[], ["unknown"], ["--unknown"], ["init", "--unknown"], ["serve", "--port", "bad"],
                                  ["verify", REPO], ["verify", REPO, "--manager", "manager", "--developer", "developer", "--unknown"]])
def test_cli_invalid_arguments_do_not_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> None:
    github = Mock()
    create_app = Mock()
    monkeypatch.setattr(cli, "GitHub", github)
    monkeypatch.setattr(cli, "create_app", create_app)
    home = tmp_path / "uninitialized"

    with pytest.raises(SystemExit) as error:
        cli.main(["--home", str(home), *args])

    assert error.value.code == 2
    github.assert_not_called()
    create_app.assert_not_called()
    assert not home.exists()


@pytest.mark.parametrize("args", [["--help"], ["--version"], ["init", "--help"], ["serve", "--help"], ["verify", "--help"]])
def test_cli_help_and_version_before_init(tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str]) -> None:
    home = tmp_path / "uninitialized"
    with pytest.raises(SystemExit) as error:
        cli.main(["--home", str(home), *args])
    assert error.value.code == 0
    output = capsys.readouterr().out
    if args == ["--version"]:
        assert output.strip() == __version__
    else:
        assert "usage: agent-worker-service" in output
    assert not home.exists()


def test_cli_redacts_credentials_in_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    github = Mock(side_effect=RuntimeError(f"failed with {MANAGER} and ghp_example_secret"))
    monkeypatch.setattr(cli, "GitHub", github)
    monkeypatch.setattr(cli.getpass, "getpass", Mock(return_value=MANAGER))

    assert cli.main(["--home", str(tmp_path / "trusted-client"), "verify", REPO, "--manager", "manager", "--developer", "developer"]) == 1

    github.assert_called_once_with(MANAGER)
    captured = capsys.readouterr()
    assert captured.err == "ERROR: failed with [redacted] and [redacted]\n"
    assert MANAGER not in captured.out


def test_lost_review_response_recovers_consumed_request(service_paths, fake_codex, review_environment, monkeypatch):
    trace, gate = fake_codex
    gate.touch()
    github, old_worker, old_queue, human = review_environment
    from test_github_polling import notification
    github.notifications = [notification(2, "2026-12-24T21:05:00Z", "PullRequest")]
    api = github.api

    def lost(path, method="GET", body=None, pages=False):
        result = api(path, method, body, pages)
        if path.endswith("/reviews") and method == "POST":
            github.request["requested_reviewers"] = []
            raise RuntimeError("Connection lost after review")
        return result

    monkeypatch.setattr(github, "api", lost)
    with connect(service_paths, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1})
        admit(client)
        wait_for(lambda: state(client, "reviewed"))
        assert len(github.published) == 1
        assert github.published[0]["commit_id"] == github.request["head"]["sha"]
        attempts = trace.read_text().splitlines()
        assert len(attempts) == 1
        assert "read-only" in json.loads(attempts[0])["args"]

def test_dashboard_layout_and_worker_phase_fragments(service_paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    with connect(service_paths, FakeGitHub()) as client:
        runtime = client.app.state.runtime
        status = runtime.status()
        monkeypatch.setattr(runtime, "status", lambda: status)
        page = client.get("/", headers=AUTH).text
        assert page.count("<article>") == 4
        headings = ["Worker</span>", "Active jobs</span>", "Queued jobs</span>",
                    "Registered repositories</span>", "Codex usage</h2>",
                    "Recent errors</h2>", "Recent jobs</h2>", "Current activity</summary>"]
        positions = [page.index(heading) for heading in headings]
        assert positions == sorted(positions)
        assert '<strong>0</strong>\n    <small>None</small>' in page
        assert '<details class="panel activity-details">' in page

        summary_headers = AUTH | {"X-Live-Fragment": "worker-summary"}
        phases = ("starting", "idle", "lightweight polling", "targeted context", "reconciliation",
                  "job execution", "rate-limit cooldown", "failed", "stopping", "stopped", "paused")
        for phase in phases:
            status.update(phase="idle" if phase == "paused" else phase, paused=phase == "paused")
            response = client.get("/", headers=summary_headers)
            assert response.status_code == 200
            assert response.text.count('class="worker-phase active"') == 1
            assert f'class="worker-phase active" title="{phase.capitalize()}"' in response.text
            assert f'aria-label="Worker state: {phase.capitalize()}"' in response.text
            assert response.text.count('class="worker-phase') == len(phases) + 1  # Includes the container.
        for name, content in (("activity", '<details class="panel activity-details">'),
                              ("recent-errors", "Recent errors</h2>")):
            response = client.get("/", headers=AUTH | {"X-Live-Fragment": name})
            assert response.status_code == 200
            assert f'data-live="{name}"' in response.text
            assert content in response.text and "<html" not in response.text


def test_dashboard_usage_and_settings_model_update(service_paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    usage = Mock(return_value={"rateLimits": {
        "primary": {"usedPercent": 61.5, "windowDurationMins": 10080, "resetsAt": 1800600000},
        "secondary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1800000000},
    }})
    models = Mock(return_value=["model-a", "model-b"])
    monkeypatch.setattr(web, "read_usage", usage)
    monkeypatch.setattr(web, "read_models", models)
    with connect(service_paths, FakeGitHub()) as client:
        dashboard = client.get("/", headers=AUTH)
        assert dashboard.status_code == 200
        assert 'data-theme-select' in dashboard.text
        assert 'Loading Codex usage' in dashboard.text
        assert 'name="model"' not in dashboard.text
        usage.assert_not_called()
        models.assert_not_called()
        usage_headers = AUTH | {"X-Live-Fragment": "codex-usage"}
        model_headers = AUTH | {"X-Live-Fragment": "settings-desired"}
        assert client.get("/", headers={"X-Live-Fragment": "codex-usage"}).status_code == 401
        result = client.get("/", headers=usage_headers)
        assert result.status_code == 200
        assert 'value="25" max="100"' in result.text
        assert 'value="61.5" max="100"' in result.text
        assert result.text.count("data-local-time") == 2
        assert "5-hour limit" in result.text and "Weekly limit" in result.text
        models.assert_not_called()
        assert client.get("/settings", headers={"X-Live-Fragment": "settings-desired"}).status_code == 401
        settings = client.get("/settings", headers=AUTH)
        assert settings.status_code == 200
        assert '<select name="model">' in settings.text
        assert settings.text.count('name="model"') == 1
        assert 'value="model-a"' in settings.text and 'value="model-b"' in settings.text
        result = client.get("/settings", headers=model_headers)
        assert result.status_code == 200
        assert 'value="model-a"' in result.text and 'value="model-b"' in result.text
        csrf = client.get("/api/v1/session", headers=AUTH).json()["csrf"]
        assert client.post("/actions/settings/model", headers=AUTH, data={"token": "wrong", "model": "model-b"}).status_code == 403
        before = client.get("/api/v1/config", headers=AUTH).json()["desired"]
        form = {key: value for key, value in before.items() if value is not None}
        result = client.post("/actions/settings", headers=AUTH | {"X-Live-Action": "1"},
                             data=form | {"token": csrf, "model": "model-b"})
        assert result.status_code == 204
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"] == before | {"model": "model-b"}
        assert 'value="model-b" selected' in client.get("/settings", headers=model_headers).text
        models.return_value = ["model-a"]
        assert 'value="model-b" selected' in client.get("/settings", headers=model_headers).text
        assert client.post("/actions/settings", headers=AUTH | {"X-Live-Action": "1"},
                           data=form | {"token": csrf, "model": ""}).status_code == 204
        assert client.get("/api/v1/config", headers=AUTH).json()["desired"]["model"] is None
        usage.return_value = {"rateLimits": {"primary": {"usedPercent": 8, "windowDurationMins": 300}}}
        result = client.get("/", headers=usage_headers)
        assert "Usage unavailable" in result.text
        assert result.text.count("<progress") == 1
        usage.side_effect = RuntimeError(MACHINE)
        models.side_effect = RuntimeError(MACHINE)
        for path, headers in (("/", usage_headers), ("/settings", model_headers)):
            result = client.get(path, headers=headers)
            assert result.status_code == 200
            assert "[redacted]" in result.text
            assert MACHINE not in result.text
        assert '<input name="model"' in client.get("/settings", headers=model_headers).text


def test_issue_label_configuration_dashboard_and_recovery(service_paths, fake_codex, local_remote, tmp_path, monkeypatch):
    from agent_worker_service import job_configuration

    trace, gate = fake_codex
    gate.touch()
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    config_file = codex_home / "config.toml"
    config_file.write_text('model = "default-model"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": "new-model", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}
    ])
    github = FakeGitHub()
    github.issue["labels"] = [{"name": "model:new-model"}, {"name": "reasoning:unsupported"}]
    with connect(service_paths, github) as client:
        client.patch("/api/v1/config", headers=AUTH, json={"interval": 1})
        admit(client)
        failed = wait_for(lambda: state(client, "failed"))
        detail = client.get(f"/api/v1/jobs/{failed['id']}", headers=AUTH).json()
        assert detail["retryable"] is False
        assert detail["execution"]["configuration"]["reasoning_effort"]["requested"] == ["unsupported"]
        page = client.get(f"/jobs/{failed['id']}", auth=("admin", MANAGEMENT)).text
        assert "new-model" in page and "GitHub label" in page and "unsupported" in page
        assert not trace.exists()
        github.issue["labels"] = [{"name": "model:new-model"}, {"name": "reasoning:high"}]
        github.comments[1].append({"id": 200, "body": "Try again", "user": {"login": "manager"}})
        github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
        client.post("/api/v1/polls", headers=AUTH)
        done = wait_for(lambda: state(client, "review"))
        args = json.loads(trace.read_text().splitlines()[0])["args"]
        assert args[args.index("--model") + 1] == "new-model"
        assert args[args.index("-c") + 1] == 'model_reasoning_effort="high"'
        page = client.get(f"/jobs/{done['id']}", auth=("admin", MANAGEMENT)).text
        assert "new-model" in page and "GitHub label" in page and ">high<" in page
        old = client.get(f"/api/v1/jobs/{failed['id']}", headers=AUTH).json()
        assert old["execution"]["configuration"] == detail["execution"]["configuration"]
        assert config_file.read_text() == 'model = "default-model"\n'

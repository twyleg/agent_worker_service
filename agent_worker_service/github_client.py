"""PyGithub adapter and service-owned credential access."""

from __future__ import annotations

import copy
import getpass
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

DEPENDENCY = "PyGithub~=2.10.0"
TOKEN_PATH = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-worker-service/config/github-token"
TOKEN_ENV = "AGENT_WORKER_SERVICE_GITHUB_TOKEN"


def read_token() -> str:
    path = Path(os.environ.get("AGENT_WORKER_SERVICE_TOKEN_FILE", str(TOKEN_PATH)))
    token = os.environ.get(TOKEN_ENV) or (path.read_text().strip() if path.exists() else "")
    if not token or any(char.isspace() for char in token):
        raise RuntimeError("GitHub token missing or invalid. Run agent-worker-service init")
    return token


def prompt_token(stdin: bool = False) -> str:
    token = (sys.stdin.read() if stdin else getpass.getpass("GitHub personal access token: ")).strip()
    if not token or any(char.isspace() for char in token):
        raise ValueError("Pass a nonempty GitHub token without whitespace")
    return token


def save_token(token: str, expected: str | None = None) -> str:
    # Validate before replacing an existing working token. No token is returned
    # in configuration or included in errors, argv or git remote URLs.
    user = GitHub(token).api("user")
    login: str = user["login"]
    if expected and login.lower() != expected.lower():
        raise ValueError(f"Token belongs to @{login}; expected @{expected}")
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=TOKEN_PATH.parent, prefix=".github-token-")
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(token + "\n")
        Path(temporary).replace(TOKEN_PATH)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return login


class RateLimitError(RuntimeError):
    """No API calls may be made before the client's retry_at epoch."""


def matches_agent(resource: dict[str, Any], agent_id: str | None) -> bool:
    labels = resource.get("labels")
    if not isinstance(labels, list):
        raise ValueError("GitHub resource is missing assignment labels")
    assignments = set()
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else label
        if not isinstance(name, str):
            raise ValueError("GitHub returned an invalid assignment label")
        if name.startswith("assigned_agent:"):
            assignments.add(name)
    if len(assignments) > 1:
        logging.getLogger("agent_worker_service.workflow").warning(
            "Ambiguous agent assignment on resource %s (agent=%s)", resource.get("html_url") or resource.get("number"), agent_id or "default"
        )
        return False
    return not assignments if agent_id is None else assignments == {f"assigned_agent:{agent_id}"}


def snapshot(value: Any) -> dict[str, Any]:
    from github.GithubObject import GithubObject

    # List responses already contain the fields used by the workflow. Access the
    # public base property to avoid CompletableGithubObject.raw_data fetching each
    # object again (including invitation endpoints the developer cannot inspect).
    return GithubObject.raw_data.fget(value)  # type: ignore[attr-defined, no-any-return]


class GitHub:
    """Keep workflow snapshots as JSON while using PyGithub's public object API.

    Workflow operations load fresh objects for assignment, protection and review
    checks. Discovery collections use conditional requests scoped to this client.
    PyGithub handles the HTTP transport and typed HTTP exceptions.
    """

    def __init__(self, token: str | None = None) -> None:
        from github import Auth, Github

        self.client = Github(auth=Auth.Token(token or read_token()), per_page=100, timeout=30, retry=0)
        self.request_lock = threading.RLock()
        self.retry_at = 0.0
        self.rate_limits: dict[str, int] | None = None
        self.backoff = 0
        self.discovery_cache: dict[str, tuple[dict[str, Any], dict[int, tuple[list[dict[str, Any]], dict[str, str]]]]] = {}
        self.cache_requester = self.client.requester
        self.notification_interval: int | None = None
        self.notification_polled_at = 0.0
        self.discovery_requests = 0
        # Access discovery and workflow polling share this client. Attribute
        # reconciliation requests only to the workflow thread.
        self.request_progress = threading.local()
        self.not_modified = 0

    def api(self, path: str, method: str = "GET", body: Any = None, pages: bool = False) -> Any:
        return self._request(path, method, lambda: self._api(path, method, body or {}, pages))

    def _request(self, path: str, method: str, operation: Callable[[], Any]) -> Any:
        with self.request_lock:
            return self._request_locked(path, method, operation)

    def _request_locked(self, path: str, method: str, operation: Callable[[], Any]) -> Any:
        from github import GithubException, RateLimitExceededException
        from requests import RequestException

        now = time.time()
        if self.rate_limits and self.rate_limits["remaining"] == 0 and self.rate_limits["reset"] > now:
            self.retry_at = max(self.retry_at, self.rate_limits["reset"] + 1)
        if self.retry_at > now:
            raise RateLimitError(f"GitHub API rate limited; retry after {self.retry_at:.0f} (in {self.retry_at - now:.0f}s)")
        try:
            with self.observe_requests():
                result = operation()
            # The Requester already tracks these response headers. The high-level
            # properties can call /rate_limit when headers are unavailable.
            requester = self.client.requester
            remaining, limit = requester.rate_limiting
            reset = requester.rate_limiting_resettime
            if limit >= 0 and reset > 0:
                self.rate_limits = {"remaining": remaining, "limit": limit, "reset": reset}
                if remaining == 0 and reset > now:
                    self.retry_at = max(self.retry_at, reset + 1)
            self.backoff = 0
            return result
        except GithubException as error:
            headers = {key.lower(): value for key, value in (error.headers or {}).items()}
            message = str((error.data or {}).get("message", "")) if isinstance(error.data, dict) else ""
            limited = error.status in (403, 429) and (
                isinstance(error, RateLimitExceededException)
                or error.status == 429
                or headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in headers
                or "rate limit" in message.lower()
            )
            if limited:
                now = time.time()  # Retry-After starts when the response arrives.

                def numeric(field: str) -> float:
                    try:
                        return float(headers.get(field, 0))
                    except (ValueError, TypeError):
                        return 0

                self.backoff = min(3600, max(60, self.backoff * 2))
                self.retry_at = max(now + self.backoff, now + numeric("retry-after") + 1, numeric("x-ratelimit-reset") + 1)
                raise RateLimitError(
                    f"GitHub API rate limited (HTTP {error.status}); retry after {self.retry_at:.0f} (in {self.retry_at - now:.0f}s)"
                ) from None
            # Identify the logical operation, excluding query strings, request
            # bodies and headers, which can contain task data or credentials.
            endpoint = urlsplit(path).path
            raise RuntimeError(
                f"GitHub operation {method} /{endpoint.lstrip('/')} failed (HTTP {error.status}); check token permissions and repository settings"
            ) from None
        except RequestException:
            raise RuntimeError("GitHub API connection failed; check connectivity and retry") from None

    @property
    def api_requests(self) -> int:
        return getattr(self.request_progress, "requests", 0)

    @property
    def conditional_responses(self) -> int:
        return getattr(self.request_progress, "conditional", 0)

    @property
    def request_observer(self) -> Callable[[], None] | None:
        return getattr(self.request_progress, "observer", None)

    @request_observer.setter
    def request_observer(self, observer: Callable[[], None] | None) -> None:
        self.request_progress.observer = observer

    @contextmanager
    def observe_requests(self) -> Iterator[None]:
        # PyGithub operations can issue several JSON requests, including
        # pagination and lazy resource loads. Observe its public request method
        # for the duration of a discovery operation without issuing requests.
        requester = self.client.requester
        request = requester.requestJson

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.request_progress.requests = self.api_requests + 1
            observer = self.request_observer
            if observer is not None:
                observer()
            try:
                response = request(*args, **kwargs)
                if response[0] == 304:
                    self.request_progress.conditional = self.conditional_responses + 1
                return response
            finally:
                if observer is not None:
                    observer()

        requester.requestJson = counted
        try:
            yield
        finally:
            requester.requestJson = request

    def get_accessible_repositories(self) -> list[dict[str, Any]]:
        return self._collection("/user/repos", {
            "affiliation": "owner,collaborator,organization_member",
            "visibility": "all", "per_page": 100,
        })

    def get_assigned_issues(self) -> list[dict[str, Any]]:
        return self._collection("/issues", {"filter": "assigned", "state": "open", "per_page": 100})

    def get_updated_notifications(self, since: str) -> list[dict[str, Any]]:
        return self._collection("/notifications", {"all": "true", "per_page": 100, "since": since})

    def _collection(self, path: str, parameters: dict[str, Any]) -> list[dict[str, Any]]:
        # A client belongs to one authenticated credential. Keep only the latest
        # complete response per endpoint, keyed by its exact query and page.
        # No response survives replacement of the authenticated Requester.
        if self.cache_requester is not self.client.requester:
            self.discovery_cache.clear()
            self.cache_requester = self.client.requester
        previous_parameters, previous_pages = self.discovery_cache.get(path, ({}, {}))
        if previous_parameters != parameters:
            previous_pages = {}
        pages: dict[int, tuple[list[dict[str, Any]], dict[str, str]]] = {}
        result: list[dict[str, Any]] = []
        page = 1
        while page not in pages:
            cached = previous_pages.get(page)
            validators = {}
            if cached:
                if cached[1].get("etag"):
                    validators["If-None-Match"] = cached[1]["etag"]
                elif cached[1].get("last-modified"):
                    validators["If-Modified-Since"] = cached[1]["last-modified"]

            def fetch() -> tuple[int, dict[str, str], str]:
                from github.Requester import Requester

                self.discovery_requests += 1
                if path == "/notifications":
                    self.notification_polled_at = time.time()
                try:
                    status, raw_headers, body = self.client.requester.requestJson("GET", path, parameters=dict(parameters, page=page), headers=validators)
                finally:
                    if path == "/notifications":
                        self.notification_polled_at = time.time()
                headers = {key.lower(): value for key, value in raw_headers.items()}
                if path == "/notifications" and "x-poll-interval" in headers:
                    try:
                        self.notification_interval = max(0, int(headers["x-poll-interval"]))
                    except (ValueError, TypeError):
                        pass
                if status not in (200, 304):
                    try:
                        data = json.loads(body or "{}")
                    except ValueError:
                        data = {}
                    if not isinstance(data, dict) or not isinstance(data.get("message", ""), str):
                        data = {}
                    raise Requester.createException(status, headers, data)
                return status, headers, body

            conditional = bool(validators)
            status, headers, body = self._request(path, "GET", fetch)
            if status == 304:
                if not cached or not conditional:
                    raise RuntimeError("GitHub returned 304 without a cached collection page")
                self.not_modified += 1
                items, old_headers = cached
                headers = dict(old_headers, **headers)
            else:
                items = json.loads(body)
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    raise RuntimeError("GitHub returned an incomplete collection response")
            pages[page] = (items, {key: value for key, value in headers.items() if key in ("etag", "last-modified", "link")})
            result.extend(items)
            next_link = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("link", ""))
            if not next_link:
                # A formerly last, completely full page can acquire a next page
                # whose existence is not reflected in the cached body's ETag.
                if status == 304 and len(items) == parameters["per_page"]:
                    page += 1
                    continue
                self.discovery_cache[path] = (parameters.copy(), pages)
                return copy.deepcopy(result)
            next_url = urlsplit(next_link.group(1))
            next_page = parse_qs(next_url.query).get("page", [])
            if len(next_page) != 1 or not next_page[0].isdigit() or int(next_page[0]) != page + 1:
                raise RuntimeError("GitHub returned an invalid pagination link")
            page = int(next_page[0])
        raise RuntimeError("GitHub returned a circular pagination link")

    def items(self, path: str) -> list[dict[str, Any]]:
        return self.api(path, pages=True)  # type: ignore[no-any-return]

    def _api(self, path: str, method: str, body: dict[str, Any], pages: bool) -> Any:
        parsed = urlsplit(path)
        parts = parsed.path.split("/")
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        if path == "user" and method == "GET":
            return self.client.get_user().raw_data
        if len(parts) == 2 and parts[0] == "users" and method == "GET":
            return self.client.get_user(parts[1]).raw_data
        if parts[:2] == ["user", "repository_invitations"]:
            user = self.client.get_user()
            if method == "GET" and len(parts) == 2 and pages:
                return [snapshot(invitation) for invitation in user.get_invitations()]
            if method == "PATCH" and len(parts) == 3:
                user.accept_invitation(int(parts[2]))
                return None
            if method == "DELETE" and len(parts) == 3:
                self.client.requester.requestJsonAndCheck("DELETE", f"/user/repository_invitations/{int(parts[2])}")
                return None
        if len(parts) < 3 or parts[0] != "repos":
            raise ValueError("Unsupported GitHub workflow operation")
        tail = parts[3:]
        repo = self.client.get_repo("/".join(parts[1:3]))
        if not tail and method == "GET":
            return snapshot(repo)
        if tail[:1] == ["collaborators"]:
            if method == "GET" and tail[2:] == ["permission"]:
                return {"permission": repo.get_collaborator_permission(tail[1])}
            if method == "PUT" and len(tail) == 2:
                invitation = repo.add_to_collaborators(tail[1], permission=body["permission"])
                return snapshot(invitation) if invitation else None
        if tail[:1] == ["branches"] and method == "GET":
            if len(tail) == 1 and pages:
                return [snapshot(branch) for branch in repo.get_branches()]
            if len(tail) == 3 and tail[2] == "protection":
                return snapshot(repo.get_branch(unquote(tail[1])).get_protection())
        if tail[:1] == ["contents"] and method == "GET":
            content = repo.get_contents(unquote("/".join(tail[1:])), ref=query["ref"])
            if isinstance(content, list):
                raise ValueError("Expected a file from GitHub")
            return snapshot(content)
        if tail[:1] == ["issues"]:
            if len(tail) == 1 and pages and method == "GET":
                return [snapshot(issue) for issue in repo.get_issues(state=query["state"], assignee=query["assignee"])]
            if len(tail) == 4 and tail[2] == "comments" and method == "PATCH":
                comment = repo.get_issue(int(tail[1])).get_comment(int(tail[3]))
                comment.edit(body["body"])
                return None
            issue = repo.get_issue(int(tail[1]))
            if len(tail) == 2 and method == "GET":
                return snapshot(issue)
            if tail[2:] == ["assignees"] and method == "POST":
                issue.add_to_assignees(*body["assignees"])
                return None
            if tail[2:] == ["timeline"] and method == "GET" and pages:
                return [snapshot(event) for event in issue.get_timeline()]
            if tail[2:] == ["comments"]:
                if method == "GET" and pages:
                    comments = [snapshot(comment) for comment in issue.get_comments()]
                    # The issue was already fetched above. Detect a truncated
                    # collection even if the server omitted its next-page link.
                    expected = snapshot(issue).get("comments")
                    if (expected is not None and (type(expected) is not int or expected < 0 or len(comments) < expected)) or len(
                        {comment["id"] for comment in comments}
                    ) != len(comments):
                        raise RuntimeError("Incomplete GitHub issue comment collection; retry context investigation")
                    return comments
                if method == "POST":
                    return snapshot(issue.create_comment(body["body"]))
        if tail[:1] == ["pulls"]:
            if len(tail) == 1:
                if method == "GET" and pages:
                    options = {"state": query.get("state", "open")}
                    if "head" in query:
                        options["head"] = query["head"]
                    return [snapshot(pull) for pull in repo.get_pulls(**options)]
                if method == "POST":
                    return snapshot(repo.create_pull(title=body["title"], body=body["body"], head=body["head"], base=body["base"]))
            pull = repo.get_pull(int(tail[1]))
            if method == "GET" and len(tail) == 2:
                return pull.raw_data
            if method == "GET" and pages:
                if tail[2:] == ["files"]:
                    return [snapshot(file) for file in pull.get_files()]
                if tail[2:] == ["reviews"]:
                    return [snapshot(review) for review in pull.get_reviews()]
                if tail[2:] == ["comments"]:
                    return [snapshot(comment) for comment in pull.get_review_comments()]
            if method == "POST" and tail[2:] == ["reviews"]:
                return snapshot(pull.create_review(commit=repo.get_commit(body["commit_id"]), body=body["body"], event="COMMENT", comments=body["comments"]))
            if method == "POST" and tail[2:] == ["requested_reviewers"]:
                pull.create_review_request(reviewers=body["reviewers"])
                return None
        raise ValueError("Unsupported GitHub workflow operation")

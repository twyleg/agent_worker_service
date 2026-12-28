"""Eligibility, conversation collection and compatible publication fingerprints."""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Collection
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from agent_worker_service.github_client import GitHub, matches_agent

if TYPE_CHECKING:
    from agent_worker_service.queue import Queue

LOGGER = logging.getLogger("agent_worker_service.workflow")

def validate_identity(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", value):
        raise ValueError("Pass a GitHub username")
    return value


def validate_repo(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value) or value.split("/")[1] in (".", ".."):
        raise ValueError("Pass a GitHub repository as OWNER/REPO")
    return value


def validate_agent_id(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not value.strip() or not value.isprintable()):
        raise ValueError("Agent ID must be nonempty")
    return value


def eligible_issue(config: dict[str, Any], issue: dict[str, Any]) -> bool:
    return (
        "pull_request" not in issue
        and issue["state"] == "open"
        and config["developer"].lower() in [user["login"].lower() for user in issue["assignees"]]
        and matches_agent(issue, config.get("agent_id"))
    )


def validate_poll_config(config: dict[str, Any]) -> None:
    validate_agent_id(config.get("agent_id"))
    for key, default in (("interval", 10), ("notification_overlap", 60)):
        config.setdefault(key, default)
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(f"{key} must be a positive number of seconds")


def branch_name(issue: int) -> str:
    return f"agent-worker/issue-{issue}"


def is_workflow_pull(config: dict[str, Any], repo: str, pull: dict[str, Any], issue: int) -> bool:
    head = pull.get("head") or {}
    return (
        head.get("ref") == branch_name(issue)
        and (pull.get("user") or {}).get("login", "").lower() == config["developer"].lower()
        and (head.get("repo") or {}).get("full_name", "").lower() == repo.lower()
    )


def by_manager(items: list[dict[str, Any]], manager: str) -> list[dict[str, Any]]:
    return [item for item in items if ((item.get("user") or {}).get("login") or "").lower() == manager.lower()]


def issue_marker(job: sqlite3.Row, agent_id: str | None, state: str) -> str:
    payload = json.dumps(
        {"version": 2, "job_id": job["id"], "agent_id": agent_id, "state": state, "fingerprint": job["fingerprint"]},
        separators=(",", ":"),
    )
    # Agent IDs are configurable strings. Escape HTML comment delimiters even
    # inside JSON strings, while retaining the original value on JSON decoding.
    payload = payload.replace("-", r"\u002d").replace("<", r"\u003c").replace(">", r"\u003e")
    return f"<!-- agent-worker:{payload} -->"


def parse_issue_marker(body: str) -> dict[str, Any] | None:
    # The worker appends a standalone final paragraph. Ignore inline examples,
    # blockquotes, indented code, and markers inside an unfinished fenced block.
    match = re.search(r"(?:\A|\n[ \t]*\r?\n)<!-- agent-worker:([^\r\n]*?) -->\s*\Z", body)
    if not match:
        return None
    fence = None
    prefix = []
    for line in body[: match.start()].splitlines():
        opening = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if opening and opening[1][0] == fence[0] and len(opening[1]) >= len(fence) and not opening[2].strip():
                fence = None
        elif opening:
            fence = opening[1]
        else:
            prefix.append(line)
    # Literal HTML comment delimiters in inline code are ordinary response
    # text, including when the developer describes the publication protocol.
    preceding = re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", "\n".join(prefix), flags=re.DOTALL)
    if fence or preceding.rfind("<!--") > preceding.rfind("-->"):
        return None
    legacy = re.fullmatch(r"([1-9][0-9]*):([0-9a-f]{64})", match[1])

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("Duplicate publication marker field")
        return value

    try:
        if legacy:
            return {"version": 1, "job_id": int(legacy[1]), "fingerprint": legacy[2]}
        payload = json.loads(match[1], object_pairs_hook=unique_object)
        if (
            not isinstance(payload, dict)
            or payload.keys() != {"version", "job_id", "agent_id", "state", "fingerprint"}
            or type(payload["version"]) is not int
            or payload["version"] != 2
            or type(payload["job_id"]) is not int
            or payload["job_id"] < 1
            or payload["state"] not in ("waiting", "review", "done", "failed")
            or not isinstance(payload["fingerprint"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", payload["fingerprint"])
            or "--" in match[1]
        ):
            return None
        validate_agent_id(payload["agent_id"])
    except (ValueError, TypeError, RecursionError):
        return None
    return payload


def legacy_review_reply(body: str, pull: dict[str, Any] | None, aliases: Collection[str]) -> bool:
    if not pull or pull["state"] != "open":
        return False
    link = pull.get("html_url")
    if link and body.startswith(f"Ready for review: {link}\n\n"):
        return True
    # A legacy ready-for-review reply keeps the URL from before a transfer.
    match = re.match(r"Ready for review: https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)\n\n", body)
    return bool(match and match[2] == str(pull["number"]) and match[1].lower() in aliases)


def latest_publication(comments: list[dict[str, Any]], developer: str, pull: dict[str, Any] | None,
                       aliases: Collection[str] = ()) -> dict[str, Any] | None:
    latest = None
    order = None
    for item in by_manager(comments, developer):
        body = item.get("body") or ""
        marker = parse_issue_marker(body)
        if marker is None:
            continue
        created = item.get("created_at")
        identifier = item.get("id")
        if not isinstance(created, str) or type(identifier) is not int or identifier < 1:
            raise ValueError("Published issue reply is missing its GitHub creation time or comment ID")
        timestamp = datetime.fromisoformat(created)
        if timestamp.tzinfo is None:
            raise ValueError("Published issue reply creation time lacks a timezone")
        candidate = (timestamp, identifier)
        if order is not None and candidate <= order:
            continue
        order = candidate
        if marker["version"] == 1:
            # The old worker used this exact introduction for successful PR
            # publication. Other legacy replies could be questions or results.
            marker["state"] = "review" if legacy_review_reply(body, pull, aliases) else "recovered"
        latest = {key: marker[key] for key in ("version", "state", "fingerprint")}
        latest["comment_id"] = identifier
    return latest


def collect_context(
    github: GitHub, config: dict[str, Any], repo: str, issue: dict[str, Any], queue: Queue | None = None, reconcile: bool = False
) -> dict[str, Any]:
    number = issue["number"]
    comments = github.items(f"repos/{repo}/issues/{number}/comments")
    pull = None
    associated = queue.associated_pull(repo, number) if queue and not reconcile else None
    if associated is not None:
        try:
            pull = github.api(f"repos/{repo}/pulls/{associated}")
        except RuntimeError as error:
            if "HTTP 404" not in str(error):
                raise
        if pull and not is_workflow_pull(config, repo, pull, number):
            pull = None
    if pull is None:
        pulls = github.items(f"repos/{repo}/pulls?state=all&head={quote(repo.split('/')[0] + ':' + branch_name(number), safe='')}")
        if len(pulls) > 1:
            raise RuntimeError(f"{repo}#{number}: multiple PRs use the workflow branch; resolve manually")
        pull = pulls[0] if pulls else None
    discussion: list[dict[str, Any]] = []
    if pull:
        if not is_workflow_pull(config, repo, pull, number):
            raise RuntimeError(f"{repo}#{number}: workflow PR does not belong to the developer")
        pr = pull["number"]
        pr_comments = github.items(f"repos/{repo}/issues/{pr}/comments")
        inline = github.items(f"repos/{repo}/pulls/{pr}/comments")
        reviews = github.items(f"repos/{repo}/pulls/{pr}/reviews")
        discussion.extend(pr_comments)
        pending = {review["id"] for review in reviews if review.get("state") == "PENDING" and review.get("id") is not None}
        discussion.extend(comment for comment in inline if comment.get("pull_request_review_id") not in pending)
        discussion.extend(review for review in reviews if review.get("state") != "PENDING")
        LOGGER.info(
            "PR review poll %s#%s: discussion_comments=%s inline_comments=%s submitted_reviews=%s; manager=@%s inline_comments=%s",
            repo,
            pr,
            len(pr_comments),
            len(inline),
            sum(review.get("state") != "PENDING" for review in reviews),
            config["manager"],
            len(by_manager(inline, config["manager"])),
        )
        if not inline and not reviews:
            LOGGER.info("PR %s#%s has no published inline comments/reviews; pending review comments are visible only to their author", repo, pr)

    # Own replies, commits, review requests, reactions and timestamps on the PR
    # itself must never trigger another turn. Preserve inline review locations.
    def event(item: dict[str, Any]) -> dict[str, Any]:
        result = {key: item.get(key) for key in ("id", "body", "updated_at", "submitted_at", "state", "path", "line", "diff_hunk", "in_reply_to_id")}
        result["user"] = {"login": (item.get("user") or {}).get("login") or ""}
        return result

    repository_id = config.get("repository_ids", {}).get(repo)
    original = config.get("original_names", {}).get(repo, repo)
    aliases = {name.lower() for name in config.get("repository_aliases", {}).get(repository_id, ())}
    aliases.add(original.lower())
    context = {
        "repository": repo,
        "manager": config["manager"],
        "issue": {key: issue.get(key) for key in ("number", "title", "body", "html_url")},
        "comments": [event(item) for item in comments],
        "pull_request": {key: pull.get(key) for key in ("number", "state", "html_url", "merged_at")} if pull else None,
        "reviews": [event(item) for item in discussion],
        "publication": latest_publication(comments, config["developer"], pull, aliases),
    }
    if issue.get("id") is not None:
        context["resource_id"] = issue["id"]
    if repository_id is not None:
        context["repository_id"] = repository_id
    if original != repo or repo in config.get("original_url_names", {}):
        context["fingerprint_repository"] = original
        context["fingerprint_url_repository"] = config.get("original_url_names", {}).get(repo, original)
    reopened = [event for event in github.items(f"repos/{repo}/issues/{number}/timeline") if event.get("event") == "reopened"]
    if reopened:
        identifier = reopened[-1].get("id") or reopened[-1].get("node_id")
        if identifier is None:
            raise RuntimeError(f"{repo}#{number}: reopening event lacks an identifier")
        context["reopened"] = str(identifier)
    if queue:
        queue.remember_association(repo, issue, pull, fingerprint(context))
    return context


def fingerprint(context: dict[str, Any]) -> str:
    if context.get("kind") == "review":
        relevant = {key: context[key] for key in ("kind", "repository", "head_sha", "base_sha", "request_id")}
        relevant["repository"] = context.get("fingerprint_repository", context["repository"])
        relevant["number"] = context["issue"]["number"]
        return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()
    # PR creation and publishing replies are outcomes. Exclude their metadata
    # and keep the digest compatible with the original issue context format.
    relevant = {key: context[key] for key in ("repository", "manager", "issue", "comments", "reviews", "reopened") if key in context}
    original = context.get("fingerprint_repository")
    if original:
        relevant["repository"] = original
        relevant["issue"] = dict(relevant["issue"])
        url = relevant["issue"].get("html_url")
        if url:
            url_name = context.get("fingerprint_url_repository", original)
            relevant["issue"]["html_url"] = f"https://github.com/{url_name}/issues/{relevant['issue']['number']}"
    if context.get("manager"):
        for field in ("comments", "reviews"):
            relevant[field] = [item for item in by_manager(context[field], context["manager"]) if item.get("state") in (None, "CHANGES_REQUESTED", "COMMENTED")]
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()



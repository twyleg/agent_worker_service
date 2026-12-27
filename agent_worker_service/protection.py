"""Trusted manager-side and observable machine-side repository checks."""
from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from .github_client import GitHub, RateLimitError

def authenticate(github: GitHub, config: dict[str, Any]) -> dict[str, Any]:
    user: dict[str, Any] = github.api("user")
    if user["login"].lower() != config["developer"].lower():
        raise RuntimeError(f"Machine token must authenticate as {config['developer']}, currently {user['login']}")
    return user


class RepositoryAdmissionError(RuntimeError):
    """The machine account cannot safely process this repository."""

    def __init__(self, message: str, state: str = "blocked") -> None:
        super().__init__(message)
        self.state = state


def check_repository(github: GitHub, repo: str) -> dict[str, Any]:
    """Check developer access and observable protection, without admin API access.

    Detailed review settings and CODEOWNERS are verified on a trusted machine.
    The machine account can only observe whether protection is enabled.
    """
    metadata: dict[str, Any] = github.api(f"repos/{repo}")
    if (metadata.get("permissions") or {}).get("push") is not True:
        raise RepositoryAdmissionError(f"{repo}: developer needs write permission", "insufficient")
    if (metadata.get("permissions") or {}).get("admin") is not False:
        raise RepositoryAdmissionError(f"{repo}: developer must be a write collaborator, not a repository administrator", "insufficient")
    if metadata.get("archived") or metadata.get("disabled"):
        raise RepositoryAdmissionError(f"{repo}: repository is archived or disabled")
    branch_info = {item["name"]: item for item in github.items(f"repos/{repo}/branches")}
    branches = {metadata["default_branch"]}
    branches.update(name for name in branch_info if name in ("main", "master"))
    for branch in sorted(branches):
        if branch_info.get(branch, {}).get("protected") is not True:
            raise RepositoryAdmissionError(
                f"{repo}:{branch}: branch is unprotected or its protection status is unavailable. "
                "Restore protection, then run 'agent-worker-service verify' on a trusted machine to verify the full policy."
            )
    return metadata


def protection_problems(protection: dict[str, Any], owners: str, manager: str) -> list[str]:
    problems = []
    reviews = protection.get("required_pull_request_reviews") or {}
    if reviews.get("required_approving_review_count", 0) < 1:
        problems.append("require at least one approving review")
    if not reviews.get("require_code_owner_reviews"):
        problems.append("require code owner reviews")
    if not reviews.get("dismiss_stale_reviews"):
        problems.append("dismiss stale approvals after new commits")
    if any(reviews.get("bypass_pull_request_allowances", {}).get(key) for key in ("users", "teams", "apps")):
        problems.append("remove pull request bypass allowances")
    for field in ("allow_force_pushes", "allow_deletions"):
        if (protection.get(field) or {}).get("enabled"):
            problems.append(f"disable {field}")
    rules = [line.split("#", 1)[0].split() for line in owners.splitlines() if line.split("#", 1)[0].strip()]
    if not rules or [part.lower() for part in rules[-1]] != ["*", "@" + manager.lower()]:
        problems.append(f"end the effective CODEOWNERS file with '* @{manager}' (sole owner for every file)")
    return problems


def verify_repository(github: GitHub, repo: str, manager: str) -> dict[str, Any]:
    """Fail closed when protection cannot be verified. No settings are modified."""
    try:
        metadata: dict[str, Any] = github.api(f"repos/{repo}")
    except RateLimitError:
        raise
    except RuntimeError as error:
        raise RuntimeError(
            f"Host token cannot read repository {repo}. Check the repository name and, for a fine-grained token, "
            "its resource owner and selected repositories. Grant access to this project or save a replacement "
            "manager token during trusted verification. " + str(error)
        ) from error
    if metadata.get("archived") or metadata.get("disabled"):
        raise RuntimeError(f"{repo}: repository is archived or disabled")
    try:
        permission = github.api(f"repos/{repo}/collaborators/{manager}/permission")["permission"]
    except RateLimitError:
        raise
    except RuntimeError as error:
        raise RuntimeError(f"Host could not verify @{manager}'s access to {repo}; check host token repository/Metadata access. " + str(error)) from error
    if permission not in ("admin", "write", "maintain"):
        raise RuntimeError(f"{repo}: manager needs write permission to be a code owner")
    try:
        branch_info = {item["name"]: item for item in github.items(f"repos/{repo}/branches")}
    except RateLimitError:
        raise
    except RuntimeError as error:
        raise RuntimeError(f"Host could not list branches for {repo}; the host token needs Contents read permission. " + str(error)) from error
    branches = {metadata["default_branch"]}
    branches.update(name for name in branch_info if name in ("main", "master"))
    for branch in sorted(branches):
        ref = quote(branch, safe="")
        if branch_info.get(branch, {}).get("protected") is False:
            raise RuntimeError(
                f"{repo}:{branch}: GitHub reports this branch is unprotected. "
                f"Create a classic branch protection rule for '{branch}' at https://github.com/{repo}/settings/branches "
                f"requiring pull requests, code owner approval and stale approval dismissal; "
                f"disable force pushes/deletions. "
                f"The effective CODEOWNERS file must end with '* @{manager}'. "
                "The host check verifies policy; it does not create protection rules."
            )
        try:
            protection = github.api(f"repos/{repo}/branches/{ref}/protection")
        except RateLimitError:
            raise
        except RuntimeError as error:
            raise RuntimeError(
                f"{repo}:{branch}: cannot read classic branch protection. "
                "A 404 can mean the classic rule is absent or the credential cannot read it. "
                f"Check https://github.com/{repo}/settings/branches for a rule matching '{branch}'; "
                "ruleset-only protection is not supported by this verifier. "
                "Authenticate a token on the host as the configured project manager with permission to read branch protection. " + str(error)
            ) from error
        # GitHub's contents API returns 404 for absent CODEOWNERS; distinguish that
        # from permission/network failures rather than silently skipping them.
        owners = ""
        for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
            try:
                content = github.api(f"repos/{repo}/contents/{path}?ref={ref}")
            except RateLimitError:
                raise
            except RuntimeError as error:
                if "HTTP 404" in str(error):
                    continue
                raise
            owners = base64.b64decode(content["content"]).decode("utf-8")
            break
        problems = protection_problems(protection, owners, manager)
        if problems:
            raise RuntimeError(f"{repo}:{branch}: " + "; ".join(problems))
    return metadata



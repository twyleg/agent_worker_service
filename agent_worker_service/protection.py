"""Trusted manager-side and observable machine-side repository checks."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from agent_worker_service.github_client import GitHub, RateLimitError
from agent_worker_service.publication_retry import transient_publication_error


def authenticate(github: GitHub, config: dict[str, Any]) -> dict[str, Any]:
    user: dict[str, Any] = github.api("user")
    if user["login"].lower() != config["developer"].lower():
        raise RuntimeError(f"Machine token must authenticate as {config['developer']}, currently {user['login']}")
    return user


Ownership = Literal["agent", "external", "unknown"]
ProtectionStatus = Literal["enabled", "missing", "unknown"]


class RepositoryAdmissionError(RuntimeError):
    """The machine account cannot safely process this repository."""

    def __init__(self, message: str, state: str = "blocked", *,
                 protection: ProtectionStatus = "unknown") -> None:
        super().__init__(message)
        self.state = state
        self.protection = protection


@dataclass(frozen=True)
class RepositoryOwner:
    id: int | None = None
    login: str | None = None
    type: str | None = None

    def ownership(self, agent: dict[str, Any]) -> Ownership:
        if self.id is None or self.type not in ("User", "Organization"):
            return "unknown"
        if self.type == "Organization":
            return "external"
        agent_id = positive_id(agent.get("id"))
        if agent_id is None:
            return "unknown"
        return "agent" if self.id == agent_id else "external"


def positive_id(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def repository_owner(metadata: dict[str, Any]) -> RepositoryOwner:
    owner = metadata.get("owner")
    if not isinstance(owner, dict):
        return RepositoryOwner()
    login = owner.get("login")
    owner_type = owner.get("type")
    return RepositoryOwner(
        positive_id(owner.get("id")),
        login if isinstance(login, str) and login else None,
        owner_type if isinstance(owner_type, str) else None,
    )


def repository_metadata(github: GitHub, repo: str) -> dict[str, Any]:
    try:
        metadata: dict[str, Any] = github.api(f"repos/{repo}")
    except RateLimitError:
        raise
    except RuntimeError as error:
        if "HTTP 403" in str(error) or "HTTP 404" in str(error):
            raise RepositoryAdmissionError(str(error), "inaccessible") from error
        raise
    current_name = metadata.get("full_name")
    if current_name is not None and (not isinstance(current_name, str) or current_name.lower() != repo.lower()):
        raise RepositoryAdmissionError(f"{repo}: repository has moved; refreshing discovery", "inaccessible")
    return metadata


def require_repository_access(repo: str, metadata: dict[str, Any], agent_owned: bool) -> None:
    permissions = metadata.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("push") is not True:
        raise RepositoryAdmissionError(f"{repo}: developer needs write permission", "insufficient")
    if not agent_owned and permissions.get("admin") is not False:
        raise RepositoryAdmissionError(
            f"{repo}: externally owned repositories require write access without administrator privileges",
            "insufficient",
        )
    if metadata.get("archived") or metadata.get("disabled"):
        raise RepositoryAdmissionError(f"{repo}: repository is archived or disabled")


def observed_branch_protection(
    github: GitHub, repo: str, metadata: dict[str, Any]
) -> tuple[ProtectionStatus, str | None]:
    """Summarize protection for the default and any existing main/master branches."""
    default_branch = metadata.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        return "unknown", None
    branch_info: dict[str, bool | None] = {}
    for item in github.items(f"repos/{repo}/branches"):
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name in branch_info:
            return "unknown", None
        protected = item.get("protected")
        branch_info[name] = protected if type(protected) is bool else None
    branches = {default_branch}
    branches.update(name for name in ("main", "master") if name in branch_info)
    for branch in sorted(branches):
        if branch_info.get(branch) is False:
            return "missing", branch
    for branch in sorted(branches):
        if branch_info.get(branch) is not True:
            return "unknown", branch
    return "enabled", None


def check_branch_protection(
    github: GitHub, repo: str, metadata: dict[str, Any], *, agent_owned: bool, observe_optional: bool = False
) -> ProtectionStatus:
    if agent_owned and not observe_optional:
        return "unknown"
    try:
        status, branch = observed_branch_protection(github, repo, metadata)
    except RateLimitError:
        if agent_owned:
            return "unknown"
        raise
    except RuntimeError as error:
        if agent_owned:
            return "unknown"
        # A transport failure blocks this operation, but is not evidence that
        # protection was revoked. Let the caller retry the entire check.
        if transient_publication_error(error):
            raise
        raise RepositoryAdmissionError(
            f"{repo}: branch protection status is unavailable. "
            "Branch protection is required for externally owned repositories. " + str(error)
        ) from error
    if agent_owned or status == "enabled":
        return status
    target = f"{repo}:{branch}" if branch else repo
    problem = "branch is unprotected" if status == "missing" else "branch protection status is unavailable"
    raise RepositoryAdmissionError(
        f"{target}: {problem}. Branch protection is required for externally owned repositories. "
        "Restore protection, then run 'agent-worker-service verify' on a trusted machine to verify the full policy.",
        protection=status,
    )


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



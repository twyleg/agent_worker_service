"""Version and build metadata for the running distribution."""

from __future__ import annotations

import json
import re
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from agent_worker_service import __version__
from agent_worker_service._version import get_versions

PACKAGE = "agent-worker-service"
STARTUP_LOG_PREFIX = "Agent Worker Service startup "
COMMIT = re.compile(r"[0-9a-f]{40}")


def software_metadata() -> dict[str, str | None]:
    version = get_versions()
    revision = version.get("full-revisionid")
    commit = (
        revision if isinstance(revision, str) and COMMIT.fullmatch(revision) else None
    )
    ref = None
    try:
        direct = json.loads(distribution(PACKAGE).read_text("direct_url.json") or "{}")
        vcs = direct.get("vcs_info", {})
        installed = vcs.get("commit_id")
        if (
            vcs.get("vcs") == "git"
            and isinstance(installed, str)
            and COMMIT.fullmatch(installed)
            and (commit is None or commit == installed)
        ):
            commit = installed
            requested = vcs.get("requested_revision")
            ref = requested if isinstance(requested, str) else None
    except (PackageNotFoundError, ValueError, OSError, AttributeError):
        pass
    try:
        build_time = (
            Path(__file__)
            .with_name("build-time.txt")
            .read_text(encoding="ascii")
            .strip()
        )
    except FileNotFoundError:
        build_time = None
    return {
        "version": __version__,
        "commit": commit,
        "ref": ref,
        "build_time": build_time,
    }


# Capture provenance at startup so replacing the package cannot change it.
RUNNING_SOFTWARE = software_metadata()

"""Smoke checks run by tox against the installed wheel outside the checkout."""

import subprocess
import sys
from contextlib import chdir
from importlib.metadata import version
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_worker_service import __version__
from agent_worker_service._version import get_versions


def check_cli(command: list[str], home: Path) -> None:
    args = [*command, "--home", str(home)]
    installed_version = subprocess.check_output([*args, "--version"], text=True)
    assert installed_version.strip() == version("agent-worker-service")
    help_text = subprocess.check_output([*args, "--help"], text=True)
    for subcommand in ("init", "serve", "verify"):
        assert subcommand in help_text
        subprocess.run([*args, subcommand, "--help"], check=True, stdout=subprocess.DEVNULL)
    assert not home.exists(), "Help and version must work before initialization"


def main() -> None:
    with TemporaryDirectory() as directory, chdir(directory):
        home = Path(directory) / "uninitialized"
        console = Path(sys.executable).with_name("agent-worker-service")
        check_cli([str(console)], home)
        check_cli([sys.executable, "-m", "agent_worker_service"], home)

        package = files("agent_worker_service")
        for asset in (
            "templates/base.html", "templates/dashboard.html", "templates/jobs.html",
            "templates/job.html", "templates/repositories.html", "templates/settings.html",
            "templates/job_table.html", "static/style.css", "static/live.js",
            "templates/activity.html", "templates/recent-jobs.html",
            "templates/worker-summary.html", "templates/recent-errors.html",
            "templates/codex-usage.html", "templates/codex-model.html",
            "templates/job-state.html", "templates/job-transitions.html", "templates/job-context.html",
            "templates/history-table.html", "templates/repository-table.html",
            "templates/settings-desired.html", "templates/settings-effective.html", "systemd/agent-worker-service.service",
        ):
            assert package.joinpath("resources", asset).is_file(), asset
        for old_path in ("templates", "static", "agent-worker-service.service"):
            assert not package.joinpath(old_path).exists(), old_path
        assert find_spec("websockets") is not None
        assert find_spec("agent_worker") is None
        assert find_spec("versioneer") is None
        assert __version__ == version("agent-worker-service")
        version_info = get_versions()
        assert version_info["error"] is None
        checkout = Path(__file__).resolve().parents[1]
        if (checkout / ".git").exists():
            revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
            assert version_info["full-revisionid"] == revision
        print("Installed console, module, version, help and package assets verified.")


if __name__ == "__main__":
    main()

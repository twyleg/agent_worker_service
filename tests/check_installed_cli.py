"""Smoke checks run by tox against the installed wheel outside the checkout."""

import subprocess
import sys
from contextlib import chdir
from importlib.metadata import version
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory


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
            "templates/job_table.html", "static/style.css", "agent-worker-service.service",
        ):
            assert package.joinpath(asset).is_file(), asset
        assert find_spec("agent_worker") is None
        print("Installed console, module, version, help and package assets verified.")


if __name__ == "__main__":
    main()

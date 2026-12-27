"""Smoke checks run by tox against the installed wheel outside the checkout."""

import json
import subprocess
import sys
from contextlib import chdir
from datetime import UTC, datetime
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
    for subcommand in ("init", "serve", "verify", "systemd"):
        assert subcommand in help_text
        subprocess.run([*args, subcommand, "--help"], check=True, stdout=subprocess.DEVNULL)
    for action in ("install", "status", "uninstall", "metadata", "rollback", "recover"):
        action_help = subprocess.check_output([*args, "systemd", action, "--help"], text=True)
        if action == "install":
            assert "--forwarded-allow-ips" in action_help
    metadata = json.loads(subprocess.check_output([*args, "systemd", "metadata"], text=True))
    assert metadata["version"] == installed_version.strip()
    assert metadata["compatibility"] == {"protocol": 1, "state": 3}
    assert metadata["managed_proxy_trust"] is True
    assert not home.exists(), "Help and version must work before initialization"


def main() -> None:
    with TemporaryDirectory() as directory, chdir(directory):
        home = Path(directory) / "uninitialized"
        console = Path(sys.executable).with_name("agent-worker-service")
        check_cli([str(console)], home)
        check_cli([sys.executable, "-m", "agent_worker_service"], home)

        package = files("agent_worker_service")
        build_time = package.joinpath("build-time.txt").read_text(encoding="ascii").strip()
        assert datetime.fromisoformat(build_time).tzinfo == UTC
        for asset in (
            "frontend/index.html", "frontend/theme.js",
            "systemd/agent-worker-service.service",
        ):
            assert package.joinpath("resources", asset).is_file(), asset
        assets = package.joinpath("resources/frontend/assets")
        extensions = {Path(item.name).suffix for item in assets.iterdir()}
        assert {".js", ".css", ".woff", ".woff2"} <= extensions
        # Exercise the standalone helper resource under an isolated interpreter.
        helper = package.joinpath("managed_update.py")
        assert helper.is_file()
        copied = Path(directory) / "update-helper.py"
        copied.write_bytes(helper.read_bytes())
        result = subprocess.run([getattr(sys, "_base_executable", sys.executable), "-I", str(copied)], capture_output=True, check=False)
        assert result.returncode == 2, result.stderr
        assert not result.stderr, result.stderr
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

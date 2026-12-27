"""Install and manage the service's owned systemd user integration."""

from __future__ import annotations

import importlib.metadata
import ipaddress
import json
import os
import shutil
import sys
import time
from importlib.resources import files
from pathlib import Path
from typing import Any

from agent_worker_service import __version__
from agent_worker_service._version import get_versions
from agent_worker_service.config import Paths
from agent_worker_service.managed_update import (
    COMPATIBILITY,
    PACKAGE,
    UNIT,
    UPSTREAM,
    Managed,
    UpdateError,
    atomic_write,
    digest,
    executable,
    lock,
    managed_directory,
    normalize_forwarded_allow_ips,
    pipx_record,
    run_command,
    valid_sha,
)


def software_metadata() -> dict:
    """Report this interpreter's installed source, never the launcher target."""
    version = get_versions()
    revision = version.get("full-revisionid")
    commit = revision if valid_sha(revision) and not version.get("dirty") else None
    ref = None
    official = False
    try:
        direct = json.loads(
            importlib.metadata.distribution(PACKAGE).read_text("direct_url.json")
            or "{}"
        )
        vcs = direct.get("vcs_info", {})
        if (
            direct.get("url") in (UPSTREAM, UPSTREAM + ".git")
            and vcs.get("vcs") == "git"
        ):
            installed = vcs.get("commit_id")
            if valid_sha(installed):
                if commit is None or commit == installed:
                    official = True
                    commit = installed
                    requested = vcs.get("requested_revision")
                    ref = requested if isinstance(requested, str) else None
                else:
                    # Conflicting build and installation metadata make the
                    # source revision unverifiable.
                    commit = None
    except (
        importlib.metadata.PackageNotFoundError,
        ValueError,
        OSError,
        AttributeError,
        TypeError,
    ):
        pass
    return {
        "version": __version__,
        "commit": commit,
        "ref": ref,
        "official_source": official,
        "compatibility": COMPATIBILITY,
        "managed_proxy_trust": True,
        "prefix": str(Path(sys.prefix).resolve()),
    }


# Capture provenance while this environment is running. Manual pipx changes on
# disk must not alter the version reported by an existing process.
RUNNING_SOFTWARE = software_metadata()


def find_executable(name: str, path: str) -> str | None:
    found = shutil.which(name, path=path)
    return str(Path(found).resolve()) if found else None


def service_executable(search_path: str) -> Path:
    console = Path(sys.prefix).resolve() / "bin" / PACKAGE
    if console.is_file() and os.access(console, os.X_OK):
        return console
    found = find_executable(PACKAGE, search_path)
    if found is None:
        raise UpdateError(
            "Install the service's console entry point before installing systemd integration"
        )
    return executable(found)


def safe_environment() -> dict[str, str]:
    home = Path.home()
    directories = [
        str(home / ".local/bin"),
        str(Path(sys.prefix) / "bin"),
        *os.get_exec_path(),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    path = os.pathsep.join(
        dict.fromkeys(
            directory for directory in directories if Path(directory).is_absolute()
        )
    )
    environment = {
        "HOME": str(home),
        "PATH": path,
        "LANG": "C.UTF-8",
        "XDG_RUNTIME_DIR": os.environ.get(
            "XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"
        ),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_NO_INPUT": "1",
    }
    for key in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "PIPX_HOME",
        "PIPX_BIN_DIR",
        "PIPX_MAN_DIR",
        "PIPX_SHARED_LIBS",
    ):
        value = os.environ.get(key)
        if value and Path(value).is_absolute():
            environment[key] = value
    if os.environ.get("PIPX_HOME_ALLOW_SPACE") == "1":
        environment["PIPX_HOME_ALLOW_SPACE"] = "1"
    environment["DBUS_SESSION_BUS_ADDRESS"] = (
        f"unix:path={environment['XDG_RUNTIME_DIR']}/bus"
    )
    return environment


def quote(value: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(
            "Systemd paths and arguments must not contain control characters"
        )
    return (
        '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'
    )


def listener(host: str, port: int) -> tuple[str, int]:
    if host.lower() == "localhost":
        host = "localhost"
    if host != "localhost":
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError(
                "Listener host must be localhost or an IPv4/IPv6 address"
            ) from None
    if not 1 <= port <= 65535:
        raise ValueError("Listener port must be between 1 and 65535")
    return host, port


def unit_content(managed: Managed) -> bytes:
    template = (
        files("agent_worker_service").joinpath("resources/systemd", UNIT).read_text()
    )
    config = managed.config
    if any(char in str(managed.launcher) for char in ('"', "'", "\\")):
        raise UpdateError(
            "Systemd cannot use this configuration directory in an executable path"
        )
    args = [
        str(managed.launcher),
        "--home",
        config["home"],
        "serve",
        "--host",
        config["host"],
        "--port",
        str(config["port"]),
    ]
    # The ':' execution prefix disables systemd's dollar-variable expansion.
    start = "ExecStart=:" + " ".join(quote(arg) for arg in args)
    settings = [
        start,
        "Environment=" + quote("PATH=" + config["environment"]["PATH"]),
        "Environment="
        + quote("XDG_CONFIG_HOME=" + str(managed.directory.parent.parent)),
    ]
    if "forwarded_allow_ips" in config:
        settings.append(
            "Environment="
            + quote("FORWARDED_ALLOW_IPS=" + config["forwarded_allow_ips"])
        )
    placeholder = "ExecStart=%h/.local/bin/agent-worker-service serve"
    if template.count(placeholder) != 1:
        raise UpdateError("Bundled systemd unit has an unsupported ExecStart template")
    return template.replace(placeholder, "\n".join(settings)).encode()


class SystemdIntegration:
    def __init__(self, *, directory: Path | None = None, runner=run_command):
        self.directory = directory or managed_directory()
        self.unit = self.directory.parent.parent / "systemd/user" / UNIT
        self.runner = runner
        self.environment = safe_environment()
        self.tools = {
            name.replace("-", "_"): find_executable(name, self.environment["PATH"])
            for name in ("systemctl", "systemd-run", "loginctl", "git", "codex", "pipx")
        }

    def command(self, tool: str, *args: str, timeout: float = 30) -> str:
        path = self.tools.get(tool)
        if not path:
            raise UpdateError(f"Required executable is unavailable: {tool}")
        return self.runner([path, *args], env=self.environment, timeout=timeout)

    def systemctl(self, *args: str, timeout: float = 30) -> str:
        return self.command("systemctl", "--user", *args, timeout=timeout)

    def properties(self) -> dict:
        try:
            output = self.systemctl(
                "show",
                UNIT,
                "--property=FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,SubState,MainPID,UnitFileState",
            )
            return dict(
                line.split("=", 1) for line in output.splitlines() if "=" in line
            )
        except UpdateError:
            return {}

    def bus_available(self) -> bool:
        try:
            self.systemctl("show", "--property=Version")
            return True
        except UpdateError:
            return False

    def managed(self) -> Managed:
        return Managed(self.directory, runner=self.runner)

    def check_home(self, home: Path | None) -> None:
        if (
            home is not None
            and (self.directory / "installation.json").exists()
            and self.managed().home != Paths(home).root
        ):
            raise UpdateError(
                "The supplied --home does not match the managed service home"
            )

    def ensure_nonroot(self) -> None:
        if os.geteuid() == 0:
            raise UpdateError("Run systemd management as the non-root service account")
        if self.directory.is_symlink() or self.directory.parent.is_symlink():
            raise UpdateError(
                "Managed integration directory must not be a symbolic link"
            )

    def initial_slot(self, app: Path) -> tuple[dict, dict | None]:
        slot = {"executable": str(app), "info": RUNNING_SOFTWARE, "verified": True}
        if not self.tools["pipx"]:
            return slot, None
        try:
            home = Path(
                self.command("pipx", "environment", "--value", "PIPX_HOME")
            ).resolve()
            bin_dir = Path(
                self.command("pipx", "environment", "--value", "PIPX_BIN_DIR")
            ).resolve()
            listing = json.loads(self.command("pipx", "list", "--json", timeout=60))
            for name in (PACKAGE, PACKAGE + "-slot-a", PACKAGE + "-slot-b"):
                expected = home / "venvs" / name / "bin" / PACKAGE
                if app != expected:
                    continue
                record = pipx_record(listing, name, home)
                if record:
                    if any(
                        self.tools[key]
                        and Path(self.tools[key]).is_relative_to(home / "venvs")
                        for key in ("git", "codex", "pipx")
                    ):
                        break
                    self.environment.update(
                        PIPX_HOME=str(home), PIPX_BIN_DIR=str(bin_dir)
                    )
                    # The service and updater must never discover commands in
                    # whichever pipx slot happens to be inactive later.
                    self.environment["PATH"] = os.pathsep.join(
                        entry
                        for entry in self.environment["PATH"].split(os.pathsep)
                        if not Path(entry).resolve().is_relative_to(home / "venvs")
                    )
                    return {**slot, **record}, {
                        "executable": self.tools["pipx"],
                        "home": str(home),
                        "bin": str(bin_dir),
                    }
        except (UpdateError, OSError, ValueError):
            pass
        return slot, None

    def ensure_no_conflict(self, properties: dict) -> None:
        if os.path.lexists(self.unit):
            raise UpdateError(
                f"Unfamiliar user unit exists: {self.unit}; move it yourself before installing"
            )
        fragment = properties.get("FragmentPath")
        if fragment:
            raise UpdateError(f"Another unit is already installed: {fragment}")
        search = [
            Path.home() / ".config/systemd/user",
            Path("/etc/systemd/user"),
            Path("/run/systemd/user"),
            Path("/usr/local/lib/systemd/user"),
            Path("/usr/lib/systemd/user"),
            Path(self.environment["XDG_RUNTIME_DIR"]) / "systemd/user",
            Path(self.environment.get("XDG_DATA_HOME", Path.home() / ".local/share"))
            / "systemd/user",
        ]
        for key, default in (
            ("XDG_CONFIG_DIRS", "/etc/xdg"),
            ("XDG_DATA_DIRS", "/usr/local/share:/usr/share"),
        ):
            search.extend(
                Path(path) / "systemd/user"
                for path in os.environ.get(key, default).split(os.pathsep)
                if Path(path).is_absolute()
            )
        for parent in search:
            other = parent / UNIT
            if os.path.lexists(other):
                raise UpdateError(f"Unfamiliar service unit exists: {other}")
        for name in (PACKAGE, "update-helper.py"):
            if os.path.lexists(self.directory / name):
                raise UpdateError(
                    f"Unfamiliar integration file exists: {self.directory / name}"
                )

    def reload(self, managed: Managed, *, required: bool, wait_for_bus: bool) -> None:
        deadline = time.monotonic() + (10 if wait_for_bus else 0)
        while True:
            try:
                self.systemctl("daemon-reload")
                managed.config["reload_deferred"] = False
                break
            except UpdateError as error:
                if time.monotonic() < deadline and not self.bus_available():
                    time.sleep(0.5)
                    continue
                managed.config["reload_deferred"] = True
                managed.save_config()
                if required or self.bus_available():
                    raise
                print(
                    f"Daemon reload deferred until the user manager is available: {managed.redact(str(error))}"
                )
                break
        managed.save_config()

    def write_integration(
        self, managed: Managed, *, fresh: bool, properties: dict
    ) -> None:
        if not fresh:
            managed.check_files()
        unit = unit_content(managed)
        helper = (
            files("agent_worker_service").joinpath("managed_update.py").read_bytes()
        )
        old_unit = None if fresh else self.unit.read_bytes()
        old_helper = None if fresh else managed.helper.read_bytes()
        old_config = None if fresh else managed.config_path.read_bytes()
        unit_written = helper_written = link_written = False
        try:
            if fresh:
                managed.launcher.symlink_to(
                    Path(managed.slot(managed.config["active"])["executable"])
                )
                link_written = True
            if old_unit != unit:
                atomic_write(self.unit, unit, 0o644, replace=not fresh)
                unit_written = True
                if properties.get("MainPID", "0") != "0":
                    managed.config["restart_pid"] = properties["MainPID"]
            if old_helper != helper:
                atomic_write(managed.helper, helper, 0o700, replace=not fresh)
                helper_written = True
            managed.config.update(
                unit_hash=digest(self.unit), helper_hash=digest(managed.helper)
            )
            managed.save_config(replace=not fresh)
        except OSError:
            # A failed disk write must not leave new, apparently unfamiliar
            # integration files or a manifest that describes different files.
            if link_written:
                managed.launcher.unlink(missing_ok=True)
            for path, old, written, mode in (
                (self.unit, old_unit, unit_written, 0o644),
                (managed.helper, old_helper, helper_written, 0o700),
            ):
                if written:
                    if old is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write(path, old, mode)
            if old_config is not None:
                atomic_write(managed.config_path, old_config)
            raise

    def install(
        self,
        *,
        home: Path | None = None,
        host: str | None = None,
        port: int | None = None,
        forwarded_allow_ips: str | None = None,
        enable: bool = False,
        start: bool = False,
        enable_linger: bool = False,
    ) -> dict:
        if forwarded_allow_ips is not None:
            forwarded_allow_ips = normalize_forwarded_allow_ips(forwarded_allow_ips)
        self.ensure_nonroot()
        with lock(self.directory / "operation.lock"):
            properties = self.properties()
            manifest = self.directory / "installation.json"
            fresh = not manifest.exists()
            if fresh:
                self.ensure_no_conflict(properties)
                app = service_executable(self.environment["PATH"])
                slot, pipx = self.initial_slot(app)
                active = "b" if slot.get("name") == PACKAGE + "-slot-b" else "a"
                base_python = Path(
                    getattr(sys, "_base_executable", sys.executable)
                ).resolve()
                config = {
                    "format": 1,
                    "home": str(Paths(home).root),
                    "host": "127.0.0.1",
                    "port": 8765,
                    "unit": str(self.unit),
                    "active": active,
                    "slots": {active: slot},
                    "pipx": pipx,
                    "python": str(base_python),
                    "environment": self.environment,
                    **{
                        key: self.tools[key]
                        for key in ("systemctl", "systemd_run", "git", "codex")
                    },
                }
            else:
                managed = self.managed()
                if managed.pending():
                    raise UpdateError(
                        "An update is active or interrupted; recover it first"
                    )
                managed.check_files()
                managed.check_active_link()
                if properties.get("FragmentPath") not in (None, "", str(self.unit)):
                    raise UpdateError(
                        "The user manager has loaded a different service unit"
                    )
                config = managed.config
                active = managed.slot(config["active"])
                if active["info"]["prefix"] != RUNNING_SOFTWARE["prefix"]:
                    raise UpdateError(
                        "Refresh the integration through the active managed launcher"
                    )
                if home is not None:
                    config["home"] = str(Paths(home).root)
                # Preserve the adopted pipx environment and stable launcher on
                # idempotent installs, even when invoked via a pipx link.
                for key in ("systemctl", "systemd_run", "git", "codex"):
                    if not config.get(key) or not Path(config[key]).is_file():
                        config[key] = self.tools[key]
                        config["environment"]["PATH"] = self.environment["PATH"]
            config["host"], config["port"] = listener(
                host if host is not None else config["host"],
                port if port is not None else config["port"],
            )
            if forwarded_allow_ips is not None:
                config["forwarded_allow_ips"] = forwarded_allow_ips
            if enable or start:
                paths = Paths(Path(config["home"]))
                if not all(
                    path.is_file()
                    for path in (
                        paths.identity,
                        paths.machine_token,
                        paths.management_token,
                        paths.registration_token,
                        paths.database,
                    )
                ):
                    raise UpdateError(
                        "Initialize the selected service home before enabling or starting"
                    )
                for key in ("systemctl", "git", "codex"):
                    executable(config.get(key) or "")
                executable(config["slots"][config["active"]]["executable"])
                if not self.bus_available() and not enable_linger:
                    raise UpdateError(
                        "No active systemd user manager; enable lingering or log in first"
                    )
            if enable_linger:
                self.command("loginctl", "enable-linger", str(os.getuid()))
            # Write files only after checking ownership and prerequisites. Keep
            # an existing service running when changing its configuration.
            managed = Managed(self.directory, runner=self.runner, configuration=config)
            if managed.pending():
                raise UpdateError("An interrupted update exists for the selected home")
            self.write_integration(managed, fresh=fresh, properties=properties)
            self.reload(
                managed,
                required=enable or start,
                wait_for_bus=enable_linger and (enable or start),
            )
            if (
                config["host"] != "localhost"
                and not ipaddress.ip_address(config["host"]).is_loopback
            ):
                print(
                    "WARNING: Listener is beyond loopback. Restrict firewall access and use HTTPS for remote management."
                )
            if enable:
                self.systemctl("enable", UNIT)
            if start:
                self.systemctl("start", UNIT, timeout=90)
            result = self.status()
            if result.get("pending_restart"):
                print(
                    "Restart the service when the worker is idle to apply the installed configuration."
                )
            return result

    def status(self) -> dict:
        properties = self.properties()
        result: dict[str, Any] = {
            "unit": str(self.unit),
            "installed": os.path.lexists(self.unit),
            "managed": False,
            "user_bus": self.bus_available(),
            "enabled": properties.get("UnitFileState"),
            "state": properties.get("ActiveState"),
            "substate": properties.get("SubState"),
            "lingering": None,
            "fragment": properties.get("FragmentPath"),
            "drop_ins": properties.get("DropInPaths"),
        }
        try:
            result["lingering"] = (
                self.command(
                    "loginctl",
                    "show-user",
                    str(os.getuid()),
                    "--property=Linger",
                    "--value",
                )
                == "yes"
            )
        except UpdateError:
            pass
        if (self.directory / "installation.json").exists():
            managed = self.managed()
            config = managed.config
            result.update(
                managed=True,
                home=config["home"],
                host=config["host"],
                port=config["port"],
                forwarded_allow_ips=config.get("forwarded_allow_ips"),
                launcher=str(managed.launcher),
                effective_executable=(
                    str(managed.launcher.readlink())
                    if managed.launcher.is_symlink()
                    else None
                ),
                pending_restart=(
                    properties.get("NeedDaemonReload") == "yes"
                    or bool(
                        config.get("restart_pid")
                        and config["restart_pid"] == properties.get("MainPID")
                    )
                ),
                reload_deferred=bool(
                    config.get("reload_deferred")
                    and properties.get("NeedDaemonReload") != "no"
                ),
                active=config["active"],
                slots=config["slots"],
                update=managed.transaction,
                update_pending=managed.pending(),
                update_log=str(managed.log_path),
                main_pid=properties.get("MainPID"),
                update_helper=managed.helper_state() if managed.pending() else None,
            )
            try:
                managed.check_files()
                if not managed.pending():
                    managed.check_active_link()
            except (UpdateError, OSError) as error:
                result["integrity_error"] = managed.redact(str(error))
        return result

    def uninstall(self) -> dict:
        self.ensure_nonroot()
        with lock(self.directory / "operation.lock"):
            managed = self.managed()
            if managed.pending():
                raise UpdateError(
                    "An update is active or interrupted; recover it first"
                )
            managed.check_files()
            managed.check_active_link()
            if managed.properties().get("FragmentPath") != str(self.unit):
                raise UpdateError(
                    "The user manager has not loaded the managed service unit"
                )
            # Fail closed when stopping/disabling cannot be confirmed. Leave
            # unrelated user drop-ins and the lingering preference intact.
            managed.stop()
            managed.check_files()
            managed.check_active_link()
            self.systemctl("disable", UNIT)
            managed.check_files()
            self.unit.unlink()
            managed.launcher.unlink()
            managed.helper.unlink()
            managed.config_path.unlink()
            self.systemctl("daemon-reload")
            return self.status()

    def recover(self) -> dict:
        self.ensure_nonroot()
        with lock(self.directory / "operation.lock"):
            managed = self.managed()
            managed.check_systemd()
            if not managed.pending():
                raise UpdateError("No interrupted update requires recovery")
            managed.launch("recover")
            return managed.transaction

    def rollback(self) -> dict:
        self.ensure_nonroot()
        with lock(self.directory / "operation.lock"):
            return self.managed().begin("rollback")

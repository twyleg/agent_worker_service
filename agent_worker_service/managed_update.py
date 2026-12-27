"""Standalone systemd update transaction. This file is also copied outside the venv.

Keep this module standard-library only. The installed helper must remain runnable
when either application environment is stopped or replaced.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from http.client import HTTPException
from pathlib import Path
from typing import Any

UNIT = "agent-worker-service.service"
UPDATE_UNIT = "agent-worker-service-update.service"
PACKAGE = "agent-worker-service"
UPSTREAM = "https://github.com/twyleg/agent_worker_service"
SOURCE = "git+" + UPSTREAM + ".git@"
# Increment the protocol for changes to startup/gating/verification, and the
# state generation for changes that cannot be read and written by both slots.
# Older executors cannot reconcile uncertain App Server turn outcomes.
COMPATIBILITY = {"protocol": 1, "state": 3}
TERMINAL = {"succeeded", "failed", "rolled_back"}
SHA = re.compile(r"[0-9a-f]{40}")
SLOT_NAMES = {"a", "b"}
COMMAND_ENVIRONMENT = frozenset(
    {
        "HOME",
        "PATH",
        "LANG",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "PIPX_HOME",
        "PIPX_BIN_DIR",
        "PIPX_MAN_DIR",
        "PIPX_SHARED_LIBS",
        "PIPX_HOME_ALLOW_SPACE",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_TERMINAL_PROMPT",
        "PIP_CONFIG_FILE",
        "PIP_NO_INPUT",
    }
)


class UpdateError(RuntimeError):
    pass


def normalize_forwarded_allow_ips(value: str) -> str:
    error = (
        "Forwarded proxy trust requires comma-separated IP addresses or CIDR networks"
    )
    entries: dict[str, None] = {}
    ipv4: list[ipaddress.IPv4Network] = []
    ipv6: list[ipaddress.IPv6Network] = []
    for entry in value.split(","):
        entry = entry.strip()
        if "%" in entry:
            raise ValueError(error)
        try:
            parsed = (
                ipaddress.ip_network(entry)
                if "/" in entry
                else ipaddress.ip_address(entry)
            )
        except ValueError as cause:
            raise ValueError(error) from cause
        entries[str(parsed)] = None
        network = ipaddress.ip_network(parsed)
        if isinstance(network, ipaddress.IPv4Network):
            ipv4.append(network)
        else:
            ipv6.append(network)
    all_ipv4 = any(
        network.prefixlen == 0 for network in ipaddress.collapse_addresses(ipv4)
    )
    all_ipv6 = any(
        network.prefixlen == 0 for network in ipaddress.collapse_addresses(ipv6)
    )
    if all_ipv4 or all_ipv6:
        raise ValueError(
            "Forwarded proxy trust cannot cover all IPv4 or IPv6 addresses"
        )
    return ",".join(entries)


def valid_sha(value: Any) -> bool:
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def managed_directory() -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config.expanduser().resolve() / PACKAGE / "systemd"


def read_json(path: Path) -> dict:
    with path.open() as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise UpdateError(f"Invalid managed record: {path.name}")
    return data


def atomic_write(
    path: Path, data: bytes, mode: int = 0o600, *, replace: bool = True
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: Path, data: dict, *, replace: bool = True) -> None:
    atomic_write(
        path,
        json.dumps(data, indent=2, sort_keys=True).encode() + b"\n",
        replace=replace,
    )


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextlib.contextmanager
def lock(path: Path, *, wait: bool = False) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise UpdateError("Another managed operation or worker is active") from None
        yield


def gate_path(home: Path) -> Path:
    return home / "state" / "software-update.freeze"


def frozen(home: Path) -> bool:
    return gate_path(home).exists()


def mutations_blocked(home: Path) -> bool:
    try:
        return bool(read_json(gate_path(home))["block_mutations"])
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, UpdateError):
        return True


def claim_lock(home: Path) -> AbstractContextManager[None]:
    return lock(home / "state" / "software-update-claim.lock", wait=True)


def switch_link(link: Path, executable: Path) -> None:
    temporary = link.with_name(f".{link.name}.{uuid.uuid4().hex}")
    try:
        temporary.symlink_to(executable)
        os.replace(temporary, link)
        sync_directory(link.parent)
    finally:
        temporary.unlink(missing_ok=True)


def executable(path: str | Path) -> Path:
    result = Path(path)
    if (
        not result.is_absolute()
        or not result.is_file()
        or not os.access(result, os.X_OK)
    ):
        raise UpdateError(f"Required executable is unavailable: {result.name}")
    return result


def run_command(args: list[str], *, env: dict[str, str], timeout: float = 30) -> str:
    # pipx can launch pip, git and build subprocesses. Cancel the entire
    # command on timeout before examining or reusing the inactive slot.
    with subprocess.Popen(
        args,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise UpdateError(f"{Path(args[0]).name} timed out") from None
    if process.returncode:
        detail = (stderr or stdout).strip()
        raise UpdateError(
            f"{Path(args[0]).name} exited with status {process.returncode}: {detail}"
        )
    return stdout.strip()


def pipx_record(listing: dict, name: str, pipx_home: Path) -> dict | None:
    """Return only a verifiable main-package installation at the expected path."""
    record = listing.get("venvs", {}).get(name)
    if record is None:
        return None
    try:
        main = record["metadata"]["main_package"]
        app = pipx_home / "venvs" / name / "bin" / PACKAGE
        if (
            main["package"] != PACKAGE
            or name != PACKAGE + main["suffix"]
            or str(app) not in [item["__Path__"] for item in main["app_paths"]]
            or record["metadata"].get("injected_packages")
            or app.resolve() != app
        ):
            raise ValueError
        executable(app)
        metadata = app.parent.parent / "pipx_metadata.json"
        if metadata.is_symlink():
            raise ValueError
        return {"name": name, "executable": str(app), "ownership": digest(metadata)}
    except (KeyError, TypeError, ValueError, OSError, UpdateError):
        raise UpdateError(f"Unfamiliar pipx installation: {name}") from None


class Managed:
    def __init__(
        self, directory: Path, *, runner=run_command, configuration: dict | None = None
    ):
        self.directory = directory
        self.config_path = directory / "installation.json"
        self.transaction_path = directory / "update.json"
        self.launcher = directory / PACKAGE
        self.helper = directory / "update-helper.py"
        self.log_path = directory / "update.log"
        self.backup = directory / "activation.sqlite3"
        self.runner = runner
        self.config = (
            configuration if configuration is not None else read_json(self.config_path)
        )
        if self.config.get("format") != 1:
            raise UpdateError("Unsupported systemd integration format")
        if "forwarded_allow_ips" in self.config:
            trust = self.config["forwarded_allow_ips"]
            try:
                if (
                    not isinstance(trust, str)
                    or normalize_forwarded_allow_ips(trust) != trust
                ):
                    raise ValueError("Expected a normalized IP allowlist")
            except ValueError as error:
                raise UpdateError(
                    "Invalid managed forwarded_allow_ips setting"
                ) from error
        self.home = Path(self.config["home"])
        if (
            not self.home.is_absolute()
            or Path(self.config["unit"])
            != directory.parent.parent / "systemd/user" / UNIT
            or not isinstance(self.config.get("slots"), dict)
            or self.config.get("active") not in SLOT_NAMES
            or self.config["active"] not in self.config["slots"]
            or not set(self.config["slots"]) <= SLOT_NAMES
        ):
            raise UpdateError("Invalid managed integration paths or slot configuration")
        self.transaction = self.read_transaction()

    def read_transaction(self) -> dict:
        if self.transaction_path.exists():
            return read_json(self.transaction_path)
        return {}

    def pending(self) -> bool:
        return bool(
            self.transaction and self.transaction.get("stage") not in TERMINAL
        ) or frozen(self.home)

    def save_config(self, *, replace: bool = True) -> None:
        write_json(self.config_path, self.config, replace=replace)

    def redact(self, text: str) -> str:
        secrets = []
        for name in ("github-token", "management-token", "registration-token"):
            try:
                secret = (self.home / "config" / name).read_text().strip()
            except OSError:
                continue
            if secret:
                secrets.append(secret)
        for secret in sorted(secrets, key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        text = re.sub(r"https?://[^\s/@]+@", "https://[REDACTED]@", text)
        text = re.sub(
            r"(?:gh[pousr]_|github_pat_|sk-)[A-Za-z0-9_-]+", "[redacted]", text
        )
        text = re.sub(
            r"(?i)(authorization[\s\"':=]+(?:bearer|basic|token)\s+)[^\s\"',;]+",
            r"\1[redacted]",
            text,
        )
        text = re.sub(
            r"(?im)(^\s*(?:password|token)\s*=\s*)[^\r\n]+", r"\1[redacted]", text
        )
        return text[-4000:]

    def record(self, stage: str, **fields: Any) -> None:
        self.transaction.update(stage=stage, updated_at=time.time(), **fields)
        write_json(self.transaction_path, self.transaction)
        try:
            previous = (
                self.log_path.read_bytes()[-60000:] if self.log_path.exists() else b""
            )
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())} {stage} {self.transaction.get('error', '')}\n"
            atomic_write(self.log_path, (previous + line.encode())[-65536:])
        except OSError:
            # The transaction record is authoritative even when diagnostics cannot be written.
            pass

    def command(self, *args: str, timeout: float = 30) -> str:
        executable(args[0])
        environment = {
            key: value
            for key, value in self.config["environment"].items()
            if key in COMMAND_ENVIRONMENT
        }
        try:
            return self.runner(list(args), env=environment, timeout=timeout)
        except UpdateError as error:
            raise UpdateError(self.redact(str(error))) from None

    def systemctl(self, *args: str, timeout: float = 30) -> str:
        return self.command(self.config["systemctl"], "--user", *args, timeout=timeout)

    def properties(self) -> dict[str, str]:
        names = (
            "FragmentPath",
            "DropInPaths",
            "NeedDaemonReload",
            "ActiveState",
            "SubState",
            "MainPID",
            "UnitFileState",
        )
        output = self.systemctl("show", UNIT, *(f"--property={name}" for name in names))
        return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)

    def helper_state(self, *, timeout: float = 5) -> str:
        try:
            state = self.systemctl(
                "show",
                UPDATE_UNIT,
                "--property=ActiveState",
                "--value",
                timeout=timeout,
            )
            return state or "unknown"
        except UpdateError:
            return "unknown"

    def check_files(self) -> None:
        for path, key in (
            (Path(self.config["unit"]), "unit_hash"),
            (self.helper, "helper_hash"),
        ):
            if (
                path.is_symlink()
                or not path.is_file()
                or digest(path) != self.config[key]
            ):
                raise UpdateError(f"Managed file missing or modified: {path}")
        if not self.launcher.is_symlink():
            raise UpdateError("Managed launcher is missing or modified")
        if str(self.launcher.readlink()) not in {
            slot["executable"] for slot in self.config["slots"].values()
        }:
            raise UpdateError("Managed launcher points outside the recorded slots")

    def check_active_link(self) -> None:
        if self.launcher.readlink() != Path(
            self.slot(self.config["active"])["executable"]
        ):
            raise UpdateError(
                "Launcher differs from the committed active installation; recover the transaction first"
            )

    def check_systemd(self) -> dict:
        self.check_files()
        properties = self.properties()
        if (
            properties.get("FragmentPath") != self.config["unit"]
            or properties.get("DropInPaths")
            or properties.get("NeedDaemonReload") != "no"
        ):
            raise UpdateError(
                "Managed updates require the installed unit, no effective drop-ins and a reloaded user manager"
            )
        if self.config.get("restart_pid") and self.config[
            "restart_pid"
        ] == properties.get("MainPID"):
            raise UpdateError(
                "Restart the managed service to apply the installed configuration before updating"
            )
        return properties

    def pipx_list(self) -> dict:
        pipx = self.config.get("pipx")
        if not pipx:
            raise UpdateError("Managed updates require a suitable pipx installation")
        return json.loads(
            self.command(pipx["executable"], "list", "--json", timeout=60)
        )

    def slot(self, name: str) -> dict:
        if name not in SLOT_NAMES:
            raise UpdateError("Invalid installation slot")
        return self.config["slots"][name]

    def checked_slot(self, name: str, listing: dict) -> dict:
        slot = self.slot(name)
        pipx = self.config["pipx"]
        if slot["name"] not in (PACKAGE, PACKAGE + f"-slot-{name}"):
            raise UpdateError("Invalid recorded pipx slot name")
        actual = pipx_record(listing, slot["name"], Path(pipx["home"]))
        if not actual or any(actual[key] != slot.get(key) for key in actual):
            raise UpdateError(
                f"Slot {name.upper()} was changed outside managed updates; inspect pipx and reinstall the integration"
            )
        return slot

    def inspect(self, app: str) -> dict:
        try:
            info = json.loads(self.command(app, "systemd", "metadata", timeout=30))
        except (UpdateError, ValueError, TypeError):
            raise UpdateError(
                "Installation lacks the managed-update compatibility metadata"
            ) from None
        if (
            not isinstance(info, dict)
            or info.get("compatibility") != COMPATIBILITY
            or not isinstance(info.get("version"), str)
            or info.get("prefix") != str(Path(app).parent.parent.resolve())
            or (info.get("commit") is not None and not valid_sha(info["commit"]))
        ):
            raise UpdateError(
                "Installation is incompatible with the managed startup or state generation"
            )
        self.check_proxy_support(info)
        return info

    def check_proxy_support(self, info: dict) -> None:
        # Older releases share the update protocol but can remove the managed
        # environment setting when they regenerate the unit.
        if (
            "forwarded_allow_ips" in self.config
            and info.get("managed_proxy_trust") is not True
        ):
            raise UpdateError(
                "Installation does not support the configured --forwarded-allow-ips setting"
            )

    def prerequisites(self, *, require_running: bool = True) -> dict:
        if os.geteuid() == 0:
            raise UpdateError(
                "Managed updates must run as the non-root service account"
            )
        properties = self.check_systemd()
        if require_running and properties.get("ActiveState") != "active":
            raise UpdateError("The managed systemd service must be running")
        pipx = self.config.get("pipx")
        if not pipx:
            raise UpdateError("Managed updates require a suitable pipx installation")
        tools = {
            key: self.config.get(key)
            for key in ("python", "systemctl", "systemd_run", "git", "codex")
        }
        tools["pipx"] = pipx["executable"]
        for key, value in tools.items():
            path = executable(value or "").resolve()
            if any(
                path.is_relative_to(Path(slot["executable"]).parent.parent)
                for slot in self.config["slots"].values()
            ):
                raise UpdateError(
                    f"{key} must be installed outside the application slots"
                )
        listing = self.pipx_list()
        active = self.checked_slot(self.config["active"], listing)
        self.check_active_link()
        self.check_identity(active)
        return properties

    def check_identity(self, slot: dict) -> dict:
        info = self.inspect(slot["executable"])
        recorded = slot.get("info", {})
        if any(
            info.get(key) != recorded.get(key)
            for key in (
                "version",
                "commit",
                "prefix",
                "compatibility",
                "official_source",
                "managed_proxy_trust",
            )
        ):
            raise UpdateError(
                "Installed version differs from the recorded slot; inspect manual pipx changes"
            )
        return info

    def check_space(self, *, staging: bool) -> None:
        database = self.home / "state" / "queue.sqlite3"
        if not database.is_file():
            raise UpdateError("Service database is missing")
        required = database.stat().st_size
        wal = database.with_name(database.name + "-wal")
        if wal.exists():
            required += wal.stat().st_size
        # Allow room for the snapshot and SQLite's writes during a possible
        # restoration. The state and integration may live on different disks.
        reserve = 16 * 1024 * 1024
        same_disk = self.directory.stat().st_dev == database.parent.stat().st_dev
        backup_space = required * (2 if same_disk else 1) + reserve
        if shutil.disk_usage(self.directory).free < backup_space:
            raise UpdateError("Insufficient space for a consistent activation backup")
        if (
            not same_disk
            and shutil.disk_usage(database.parent).free < required + reserve
        ):
            raise UpdateError(
                "Insufficient space to restore the persistent database if activation fails"
            )
        if (
            staging
            and shutil.disk_usage(Path(self.config["pipx"]["home"])).free
            < 256 * 1024 * 1024
        ):
            raise UpdateError("At least 256 MiB of free space is required for staging")

    def begin(
        self, action: str, target: dict | None = None, *, pid: int | None = None
    ) -> dict:
        if self.pending():
            raise UpdateError(
                "An update is active or interrupted; use systemd recover if necessary"
            )
        properties = self.prerequisites(require_running=pid is not None)
        if pid is not None and properties.get("MainPID") != str(pid):
            raise UpdateError("This process is not the managed systemd service")
        previous = self.config["active"]
        inactive = "b" if previous == "a" else "a"
        if action == "install":
            if not target or not valid_sha(target.get("sha")):
                raise UpdateError("An exact commit SHA is required")
            active_info = self.slot(previous)["info"]
            if (
                active_info.get("official_source")
                and active_info.get("commit") == target["sha"]
            ):
                raise UpdateError("The confirmed upstream commit is already active")
        elif action == "rollback":
            if not self.config["slots"].get(inactive, {}).get("verified"):
                raise UpdateError(
                    "No previously verified installation is retained for rollback"
                )
            slot = self.checked_slot(inactive, self.pipx_list())
            info = self.check_identity(slot)
            target = {"sha": info.get("commit"), "ref": info.get("ref")}
        else:
            raise UpdateError("Unknown update action")
        self.check_space(staging=action == "install")
        self.transaction = {
            "id": uuid.uuid4().hex,
            "action": action,
            "target": target,
            "previous": previous,
            "candidate": inactive,
            "backup_ready": False,
            "error": "",
        }
        self.record("requested")
        try:
            self.launch("run")
        except (UpdateError, OSError) as error:
            # Starting the transient unit can fail after systemd accepts the job.
            # Leave the request pending so it cannot be repeated ambiguously.
            self.record("requested", error=self.redact(str(error)))
            raise UpdateError(
                "Could not confirm helper launch; inspect status and recover if the helper is inactive"
            ) from None
        return self.transaction

    def launch(self, action: str) -> None:
        self.command(
            self.config["systemd_run"],
            "--user",
            "--collect",
            f"--unit={UPDATE_UNIT}",
            "--property=UMask=0077",
            "--property=Type=exec",
            "--property=TimeoutStopSec=30s",
            self.config["python"],
            "-I",
            str(self.helper).replace("$", "$$"),
            action,
            self.transaction["id"],
        )

    def stage(self) -> dict:
        name = self.transaction["candidate"]
        if name not in SLOT_NAMES or name == self.config["active"]:
            raise UpdateError("Staging requires the inactive slot")
        listing = self.pipx_list()
        existing = self.config["slots"].get(name)
        if self.transaction["action"] == "rollback":
            slot = self.checked_slot(name, listing)
            return self.check_identity(slot)
        sha = self.transaction["target"]["sha"]
        if not valid_sha(sha):
            raise UpdateError("Invalid pinned SHA in transaction")
        pipx = self.config["pipx"]
        package = existing["name"] if existing else PACKAGE + f"-slot-{name}"
        suffix = package.removeprefix(PACKAGE)
        if (
            package not in (PACKAGE, PACKAGE + f"-slot-{name}")
            or package == self.slot(self.config["active"])["name"]
        ):
            raise UpdateError("Unsupported pipx slot name")
        app = Path(pipx["home"]) / "venvs" / package / "bin" / PACKAGE
        # pipx may remove an inactive environment when a forced install
        # fails. It is safe to recreate an owned name if the entire venv is
        # absent, but never take over an unfamiliar or partially present one.
        present = package in listing.get("venvs", {}) or os.path.lexists(
            app.parent.parent
        )
        if existing and present:
            self.checked_slot(name, listing)
            try:
                info = self.inspect(existing["executable"])
                if info.get("commit") == sha and info.get("official_source"):
                    existing["info"] = {
                        **info,
                        "ref": self.transaction["target"]["ref"],
                    }
                    self.save_config()
                    return info
            except UpdateError:
                pass
        elif present:
            raise UpdateError(f"Inactive pipx slot name is already in use: {package}")
        link = Path(pipx["bin"]) / (PACKAGE + suffix)
        if os.path.lexists(link) and (
            not existing or not link.is_symlink() or link.resolve() != app
        ):
            raise UpdateError(f"Unfamiliar pipx executable link: {link}")
        args = [pipx["executable"], "install"]
        args.append(f"--python={self.config['python']}")
        if suffix:
            args.append(f"--suffix={suffix}")
        if existing:
            # The retained installation is being overwritten. It must not be
            # offered for rollback until its new identity has been inspected.
            existing.pop("info", None)
            existing["verified"] = False
            self.save_config()
        args.append(SOURCE + sha)
        self.record("staging", staging_name=package)
        if existing and present:
            # A forced pipx install can overwrite unrelated exposed commands
            # if a new revision adds entry points. Remove only the verified
            # inactive environment using pipx, then install without --force.
            self.command(pipx["executable"], "uninstall", package, timeout=60)
        self.command(*args, timeout=1800)
        slot = pipx_record(self.pipx_list(), package, Path(pipx["home"]))
        if not slot:
            raise UpdateError("pipx did not create the expected candidate installation")
        self.config["slots"][name] = slot
        self.save_config()
        info = self.inspect(slot["executable"])
        if info.get("commit") != sha or not info.get("official_source"):
            raise UpdateError(
                "Candidate provenance does not match the confirmed upstream commit"
            )
        slot["info"] = {**info, "ref": self.transaction["target"]["ref"]}
        slot["verified"] = False
        self.save_config()
        return info

    def reconcile_staging(self) -> None:
        """Adopt a completed pinned install if the helper lost its response."""
        package = self.transaction.get("staging_name")
        name = self.transaction.get("candidate")
        sha = self.transaction.get("target", {}).get("sha")
        if (
            name not in SLOT_NAMES
            or package not in (PACKAGE, PACKAGE + f"-slot-{name}")
            or not valid_sha(sha)
        ):
            return
        if name == self.config["active"]:
            return
        try:
            listing = self.pipx_list()
            main = listing["venvs"][package]["metadata"]["main_package"]
            if main.get("package_or_url") != SOURCE + sha:
                return
            slot = pipx_record(listing, package, Path(self.config["pipx"]["home"]))
            if slot is None:
                return
            self.config["slots"][name] = slot
            self.save_config()
            info = self.inspect(slot["executable"])
            if info.get("commit") == sha and info.get("official_source"):
                slot.update(
                    info={**info, "ref": self.transaction["target"]["ref"]},
                    verified=False,
                )
                self.save_config()
        except (UpdateError, OSError, ValueError, KeyError, TypeError):
            # A partial or unfamiliar environment is left untouched for local
            # inspection. The active installation is never part of staging.
            pass

    def api(self, endpoint: str) -> dict:
        # Use the local listener, with proxies disabled and no redirects. Never
        # forward management credentials to a different host.
        host = self.config["host"]
        if host in ("0.0.0.0", "localhost"):
            host = "127.0.0.1"
        elif host == "::":
            host = "::1"
        address = ipaddress.ip_address(host)
        if not address.is_loopback:
            # A configured interface may have disappeared (for example after
            # reboot). Do not send the management credential to an address
            # that now belongs to a different machine.
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.bind((host, 0))
        if ":" in host:
            host = f"[{host}]"
        url = f"http://{host}:{self.config['port']}/api/v1/{endpoint}"
        headers = {}
        if endpoint == "status":
            token = (self.home / "config" / "management-token").read_text().strip()
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(url, headers=headers)

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        try:
            with opener.open(request, timeout=5) as response:
                result = json.loads(response.read(1024 * 1024))
        except HTTPException:
            raise UpdateError(
                "Local service returned an incomplete HTTP response"
            ) from None
        if not isinstance(result, dict):
            raise UpdateError("Local service returned invalid status data")
        return result

    def wait_for(
        self, description: str, condition: Callable[[], bool], *, seconds: float
    ) -> None:
        deadline = time.monotonic() + seconds
        last_error = ""
        while time.monotonic() < deadline:
            try:
                if condition():
                    return
            except (OSError, ValueError, UpdateError) as error:
                last_error = self.redact(str(error))
            time.sleep(1)
        raise UpdateError(
            f"Timed out waiting for {description}"
            + (f": {last_error}" if last_error else "")
        )

    def verify(self, info: dict) -> None:
        def ready() -> bool:
            properties = self.check_systemd()
            if (
                properties.get("ActiveState") != "active"
                or properties.get("MainPID", "0") == "0"
            ):
                return False
            health = self.api("health")
            version = self.api("version")
            status = self.api("status")
            running = status.get("software", {})
            if (
                health.get("status") != "ok"
                or not status.get("running")
                or not status.get("update_quiescent")
                or status.get("active_job") is not None
                or (status.get("execution") or {}).get("active_count", 0) != 0
                or (status.get("app_server") or {}).get("active_turns")
                or not isinstance(running, dict)
            ):
                raise UpdateError("Worker is not healthy and quiescent")
            if status.get("pid") != int(properties["MainPID"]):
                raise UpdateError(
                    "Local API process does not match the systemd MainPID"
                )
            if (
                version.get("version") != info["version"]
                or running.get("commit") != info.get("commit")
                or running.get("prefix") != info["prefix"]
                or running.get("compatibility") != COMPATIBILITY
                or running.get("official_source") != info.get("official_source")
            ):
                raise UpdateError(
                    "Local API version, commit or installation identity differs from the candidate"
                )
            self.check_proxy_support(running)
            return True

        self.wait_for(
            "healthy, paused service at the expected installation", ready, seconds=90
        )

    def freeze(self, *, block_mutations: bool = False) -> None:
        with claim_lock(self.home):
            marker = gate_path(self.home)
            if (
                marker.exists()
                and read_json(marker).get("id") != self.transaction["id"]
            ):
                raise UpdateError(
                    "An unfamiliar update gate is present; inspect local state"
                )
            write_json(
                marker,
                {"id": self.transaction["id"], "block_mutations": block_mutations},
            )

    def thaw(self) -> None:
        with claim_lock(self.home):
            marker = gate_path(self.home)
            if marker.exists():
                if read_json(marker).get("id") != self.transaction["id"]:
                    raise UpdateError(
                        "An unfamiliar update gate is present; inspect local state"
                    )
                marker.unlink()
                sync_directory(marker.parent)

    def stop(self) -> None:
        self.systemctl("stop", UNIT, timeout=10900)
        properties = self.properties()
        if (
            properties.get("ActiveState") not in ("inactive", "failed")
            or properties.get("MainPID") != "0"
        ):
            raise UpdateError("Systemd did not stop the service")

    def snapshot(self) -> None:
        database = self.home / "state" / "queue.sqlite3"
        self.check_space(staging=False)
        temporary = self.backup.with_suffix(".tmp")
        temporary.unlink(missing_ok=True)
        # SQLite backup includes committed WAL transactions and produces a
        # standalone database. The worker lease is held by the caller.
        with (
            contextlib.closing(
                sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
            ) as source,
            contextlib.closing(sqlite3.connect(temporary)) as target,
        ):
            source.backup(target)
        temporary.chmod(0o600)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, self.backup)
        sync_directory(self.directory)

    def schema(self) -> str:
        database = self.home / "state" / "queue.sqlite3"
        with contextlib.closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as db:
            objects = list(
                db.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
                )
            )
            generation = db.execute("PRAGMA user_version").fetchone()[0]
        return hashlib.sha256(json.dumps([generation, objects]).encode()).hexdigest()

    def restore_snapshot(self) -> None:
        if not self.transaction.get("backup_ready"):
            return
        database = self.home / "state" / "queue.sqlite3"
        if digest(self.backup) != self.transaction.get("backup_hash"):
            raise UpdateError(
                "Activation backup is missing or has changed; manual recovery required"
            )
        # Both processes have stopped and the gate prevents a new worker from
        # claiming work. Restore through SQLite so WAL handling is consistent.
        with (
            contextlib.closing(
                sqlite3.connect(f"{self.backup.as_uri()}?mode=ro", uri=True)
            ) as source,
            contextlib.closing(sqlite3.connect(database)) as target,
        ):
            source.backup(target)

    def activate(self, candidate_info: dict) -> None:
        self.prerequisites(require_running=False)
        self.check_identity(
            self.checked_slot(self.transaction["candidate"], self.pipx_list())
        )
        self.record("draining")
        self.freeze()
        if self.properties().get("ActiveState") == "active":

            def drained() -> bool:
                properties = self.properties()
                if (
                    properties.get("ActiveState") in ("inactive", "failed")
                    and properties.get("MainPID") == "0"
                ):
                    return True
                status = self.api("status")
                return (
                    status.get("pid") == int(properties["MainPID"])
                    and bool(status.get("update_quiescent"))
                    and status.get("active_job") is None
                    and (status.get("execution") or {}).get("active_count", 0) == 0
                    and not (status.get("app_server") or {}).get("active_turns")
                )

            self.wait_for(
                "active jobs and publication to finish", drained, seconds=10800
            )
        self.record("stopping")
        self.freeze(block_mutations=True)
        self.check_systemd()
        self.stop()
        with lock(self.home / "state" / "worker.lock"):
            self.check_systemd()
            self.check_active_link()
            self.check_identity(
                self.checked_slot(self.transaction["candidate"], self.pipx_list())
            )
            self.snapshot()
            self.record(
                "activating",
                backup_ready=True,
                backup_hash=digest(self.backup),
                schema=self.schema(),
            )
            switch_link(
                self.launcher,
                Path(self.slot(self.transaction["candidate"])["executable"]),
            )
        self.record("verifying")
        self.check_systemd()
        self.systemctl("start", UNIT, timeout=90)
        self.verify(candidate_info)
        if self.schema() != self.transaction["schema"]:
            raise UpdateError(
                "Candidate changed the persistent database schema; managed activation requires the same state generation and schema"
            )
        self.config["active"] = self.transaction["candidate"]
        self.slot(self.config["active"])["verified"] = True
        self.save_config()
        # Commit before reopening the gate. If interrupted here, recovery
        # verifies the committed installation and clears the gate.
        self.record("succeeded", error="")
        self.thaw()

    def restore_previous(self, error: str) -> None:
        self.record("rolling_back", error=error)
        try:
            self.freeze(block_mutations=True)
            self.check_systemd()
            previous = self.transaction["previous"]
            slot = self.checked_slot(previous, self.pipx_list())
            info = self.check_identity(slot)
            self.stop()
            with lock(self.home / "state" / "worker.lock"):
                self.restore_snapshot()
                switch_link(self.launcher, Path(slot["executable"]))
                self.config["active"] = previous
                # The candidate is retained for inspection/retry, but is no
                # longer advertised as a verified rollback target.
                candidate = self.config["slots"].get(self.transaction["candidate"])
                if candidate and self.transaction.get("backup_ready"):
                    candidate["verified"] = False
                self.save_config()
            self.systemctl("start", UNIT, timeout=90)
            self.verify(info)
            self.record("rolled_back", error=error)
            self.thaw()
        except (
            UpdateError,
            OSError,
            ValueError,
            sqlite3.Error,
            KeyError,
            TypeError,
        ) as failure:
            self.record(
                "recovery_required",
                error=self.redact(f"{error}\nRecovery failed: {failure}"),
            )

    def execute(self) -> None:
        try:
            self.prerequisites(require_running=False)
            self.record("staging")
            candidate = self.stage()
            self.activate(candidate)
        except (
            UpdateError,
            OSError,
            ValueError,
            sqlite3.Error,
            KeyError,
            TypeError,
        ) as error:
            message = self.redact(str(error))
            if self.transaction.get("stage") in TERMINAL:
                # Activation was committed. Do not restore an old snapshot.
                self.record(self.transaction["stage"], error=message)
            elif self.transaction.get("stage") == "draining" and frozen(self.home):
                # The launcher has not been switched and stop has not started.
                # A drain timeout should release the original worker rather
                # than interrupt the job we were waiting for.
                try:
                    self.check_active_link()
                    self.record("failed", error=message)
                    self.thaw()
                except (OSError, ValueError, UpdateError) as failure:
                    self.record(
                        "recovery_required",
                        error=self.redact(
                            f"{message}\nCould not release update gate: {failure}"
                        ),
                    )
            elif frozen(self.home):
                self.restore_previous(message)
            else:
                self.reconcile_staging()
                self.record("failed", error=message)

    def recover(self) -> None:
        if self.transaction.get("stage") in TERMINAL:
            if frozen(self.home):
                active = self.checked_slot(self.config["active"], self.pipx_list())
                self.verify(self.check_identity(active))
                self.thaw()
            return
        if frozen(self.home):
            self.restore_previous("Interrupted update; restoring previous installation")
        else:
            self.reconcile_staging()
            self.record(
                "failed",
                error="Interrupted before activation; original installation retained",
            )


def local_command(directory: Path, action: str) -> int:
    """Recovery entry points also work when neither service CLI can start."""
    if action == "status":
        managed = Managed(directory)
        print(
            json.dumps(
                {
                    "transaction": managed.transaction,
                    "active": managed.config["active"],
                    "pending": managed.pending(),
                    "helper": managed.helper_state(),
                    "launcher": str(managed.launcher),
                    "log": str(managed.log_path),
                },
                indent=2,
            )
        )
        return 0
    with lock(directory / "operation.lock"):
        managed = Managed(directory)
        if action == "request-recovery":
            managed.check_systemd()
            if not managed.pending():
                raise UpdateError("No interrupted update requires recovery")
            managed.launch("recover")
        else:
            managed.begin("rollback")
        print(json.dumps(managed.transaction, indent=2))
    return 0


def main() -> int:
    os.umask(0o077)
    if os.geteuid() == 0:
        return 2
    directory = Path(__file__).resolve().parent
    if sys.argv[1:] == ["status"] or (
        len(sys.argv) == 3
        and sys.argv[1] in ("request-recovery", "request-rollback")
        and sys.argv[2] == "--confirm"
    ):
        try:
            return local_command(directory, sys.argv[1])
        except (UpdateError, OSError, ValueError, KeyError) as error:
            try:
                message = Managed(directory).redact(str(error))
            except (UpdateError, OSError, ValueError, KeyError):
                message = "Managed integration is missing or unreadable"
            print(message, file=sys.stderr)
            return 1
    if len(sys.argv) != 3 or sys.argv[1] not in ("run", "recover"):
        return 2
    with lock(directory / "operation.lock", wait=True):
        managed = Managed(directory)
        if managed.transaction.get("id") != sys.argv[2]:
            return 2
        if sys.argv[1] == "recover":
            try:
                managed.recover()
            except (
                UpdateError,
                OSError,
                ValueError,
                sqlite3.Error,
                KeyError,
                TypeError,
            ) as error:
                stage = managed.transaction.get("stage")
                managed.record(
                    stage if stage in TERMINAL else "recovery_required",
                    error=managed.redact(str(error)),
                )
        elif managed.transaction.get("stage") == "requested":
            managed.execute()
        return (
            0
            if managed.transaction.get("stage") in TERMINAL and not managed.pending()
            else 1
        )


if __name__ == "__main__":
    sys.exit(main())

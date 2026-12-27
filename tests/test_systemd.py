"""Install and migrate user units without changing the host's systemd or pipx."""

import hashlib
import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from test_service import setup_paths

from agent_worker_service import cli, systemd
from agent_worker_service.config import Paths
from agent_worker_service.store import Store
from agent_worker_service.version_info import RUNNING_SOFTWARE, STARTUP_LOG_PREFIX

UNIT = systemd.UNIT
PACKAGE = systemd.PACKAGE
PROXY_IPS = "192.168.1.50,198.51.100.0/28,2001:db8::1,2001:db8:1::/48"


class UserManager:
    def __init__(self) -> None:
        self.unit: Path
        self.export: Path
        self.state = "inactive"
        self.enabled = "disabled"
        self.linger = "no"
        self.bus = True
        self.invocation = "a" * 32
        self.executable_version = None
        self.override: Path | None = None
        self.alternate: Path | None = None
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: list[str], *, timeout: float) -> str:
        tool = Path(args[0]).name
        flags = tuple(args[1:])
        self.calls.append((tool, *flags))
        if tool == "pipx":
            assert flags == ("environment", "--value", "PIPX_BIN_DIR")
            return str(self.export.parent)
        if tool == PACKAGE:
            assert flags == ("--version",)
            return self.executable_version or RUNNING_SOFTWARE["version"]
        if tool == "systemd-analyze":
            units = [self.unit.parent]
            if self.alternate:
                units.append(self.alternate.parent)
            return "\n".join(map(str, units))
        if tool == "loginctl":
            if flags[0] == "enable-linger":
                self.linger = "yes"
            return self.linger
        if tool == "journalctl":
            assert f"_SYSTEMD_INVOCATION_ID={self.invocation}" in flags
            return STARTUP_LOG_PREFIX + json.dumps(
                {**RUNNING_SOFTWARE, "version": "0.9"}
            )
        assert tool == "systemctl" and flags[0] == "--user"
        if not self.bus:
            raise RuntimeError("Could not connect to the user manager")
        match flags[1]:
            case "daemon-reload":
                return ""
            case "enable":
                self.enabled = "enabled"
            case "disable":
                self.enabled = "disabled"
            case "start":
                self.state = "active"
            case "stop":
                self.state = "inactive"
            case "show":
                if "--property=ExecStart" in flags:
                    settings = systemd.UnitSettings.read(self.unit.read_text())
                    return f"{{ path={self.override or settings.executable} ; argv[]={settings.executable} ; ... }}"
                if "--property=Version" in flags:
                    return "Version=259"
                drop_ins = sorted(self.unit.with_suffix(".service.d").glob("*.conf"))
                return "\n".join(
                    f"{key}={value}"
                    for key, value in {
                        "FragmentPath": (
                            self.unit if self.unit.is_file() else (self.alternate or "")
                        ),
                        "DropInPaths": " ".join(map(str, drop_ins)),
                        "NeedDaemonReload": "no",
                        "UnitFileState": self.enabled,
                        "ActiveState": self.state,
                        "SubState": "running" if self.state == "active" else "dead",
                        "MainPID": "1234" if self.state == "active" else "0",
                        "InvocationID": self.invocation,
                    }.items()
                )
            case _:
                pytest.fail(f"Unexpected systemctl command: {flags}")
        return ""


def executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[systemd.SystemdIntegration, UserManager]:
    config = tmp_path / "xdg config"
    prefix = tmp_path / "pipx" / "venvs" / PACKAGE
    console = executable(prefix / "bin" / PACKAGE)
    export = tmp_path / "export bin" / PACKAGE
    export.parent.mkdir()
    export.symlink_to(console)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("PIPX_BIN_DIR", raising=False)
    monkeypatch.setattr(systemd.sys, "prefix", str(prefix))
    monkeypatch.setattr(systemd.os, "geteuid", lambda: 1000)
    which = shutil.which
    supported = {"pipx", "systemctl", "systemd-analyze", "loginctl", "journalctl"}
    monkeypatch.setattr(
        systemd.shutil,
        "which",
        lambda tool, **kwargs: (
            "/fake/" + tool if tool in supported else which(tool, **kwargs)
        ),
    )
    fake = UserManager()
    service = systemd.SystemdIntegration(runner=fake)
    fake.export = export
    fake.unit = service.unit
    return service, fake


def drop_in(unit: Path) -> Path:
    path = unit.with_suffix(".service.d") / "proxy.conf"
    path.parent.mkdir(parents=True)
    path.write_text('[Service]\nEnvironment="FORWARDED_ALLOW_IPS=192.0.2.10"\n')
    return path


def test_install_reconfigure_and_uninstall_user_unit(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, manager = integration
    paths = setup_paths(tmp_path / 'service 50% "one" $STATE')
    Store(paths.database)
    override = drop_in(service.unit)
    installed = service.install(
        home=paths.root,
        host="::1",
        port=9876,
        forwarded_allow_ips=PROXY_IPS,
        enable=True,
        start=True,
        enable_linger=True,
    )
    assert installed["executable"] == str(manager.export)
    assert installed["home"] == str(paths.root)
    assert (installed["host"], installed["port"]) == ("::1", 9876)
    assert installed["forwarded_allow_ips"] == PROXY_IPS
    assert installed["enabled"] == "enabled"
    assert installed["lingering"] is True
    assert installed["state"] == "active"
    assert installed["drop_ins"] == str(override)
    assert installed["cli_software"] == RUNNING_SOFTWARE
    assert installed["running_software"]["version"] == "0.9"
    original = service.unit.read_bytes()
    start = next(
        line for line in original.decode().splitlines() if line.startswith("ExecStart=")
    )
    command = shlex.split(start.removeprefix("ExecStart=:").replace("%%", "%"))
    assert command == [
        str(manager.export),
        "--home",
        str(paths.root),
        "serve",
        "--host",
        "::1",
        "--port",
        "9876",
    ]
    if Path("/usr/bin/systemd-analyze").is_file():
        subprocess.run(
            ["/usr/bin/systemd-analyze", "verify", str(service.unit)],
            check=True,
            capture_output=True,
        )
    assert b"KillMode=mixed" in original and b"TimeoutStopSec=3h" in original

    before = len(manager.calls)
    assert service.install() == installed
    assert service.unit.read_bytes() == original
    assert b"FORWARDED_ALLOW_IPS" in override.read_bytes()
    assert not any(
        call[2:3] in [("stop",), ("restart",), ("start",), ("enable",)]
        for call in manager.calls[before:]
    )
    updated = service.install(port=9877)
    assert updated["home"] == str(paths.root)
    assert updated["state"] == "active"
    assert updated["port"] == 9877
    assert "Restart the service when the worker is idle" in capsys.readouterr().out

    assert not service.uninstall(home=paths.root)["installed"]
    assert manager.state == "inactive" and manager.enabled == "disabled"
    assert not service.unit.exists() and override.is_file()
    assert paths.database.is_file() and paths.machine_token.is_file()
    assert manager.export.is_symlink() and manager.linger == "yes"


def test_fresh_install_keeps_default_listener_and_proxy_trust(
    integration: tuple[systemd.SystemdIntegration, UserManager],
) -> None:
    service, _manager = integration
    status = service.install()
    assert (status["host"], status["port"]) == ("127.0.0.1", 8765)
    assert status["forwarded_allow_ips"] is None
    assert "FORWARDED_ALLOW_IPS" not in service.unit.read_text()


def test_proxy_trust_cli_reinstall_and_reset(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, manager = integration
    paths = setup_paths(tmp_path / "existing service")
    Store(paths.database)
    service.install(home=paths.root, host="192.168.1.100", port=9876, start=True)
    credentials = paths.management_token.read_bytes()
    monkeypatch.setattr(cli, "SystemdIntegration", lambda: service)
    before = len(manager.calls)
    value = (
        "192.168.1.50, 198.51.100.0/28, 2001:0DB8::1, 2001:0DB8:1::/48, 192.168.1.50"
    )
    assert (
        cli.Application().start(["systemd", "install", "--forwarded-allow-ips", value])
        == 0
    )
    assert "Restart the service when the worker is idle" in capsys.readouterr().out
    assert cli.Application().start(["systemd", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["forwarded_allow_ips"] == PROXY_IPS
    assert (status["home"], status["host"], status["port"]) == (
        str(paths.root),
        "192.168.1.100",
        9876,
    )
    assert status["drop_ins"] == ""
    unit = service.unit.read_text()
    assert f'Environment="FORWARDED_ALLOW_IPS={PROXY_IPS}"' in unit

    assert service.install()["forwarded_allow_ips"] == PROXY_IPS
    assert (
        service.install(forwarded_allow_ips=value)["forwarded_allow_ips"] == PROXY_IPS
    )
    assert not capsys.readouterr().out
    assert service.unit.read_text() == unit
    assert (
        service.install(forwarded_allow_ips="127.0.0.1")["forwarded_allow_ips"]
        == "127.0.0.1"
    )
    assert 'Environment="FORWARDED_ALLOW_IPS=127.0.0.1"' in service.unit.read_text()
    assert "Restart the service when the worker is idle" in capsys.readouterr().out
    assert (
        manager.state == "active" and paths.management_token.read_bytes() == credentials
    )
    assert not any(
        call[2:3] in [("stop",), ("restart",), ("start",)]
        for call in manager.calls[before:]
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "*",
        "192.0.2.1,*",
        "192.0.2.1,",
        "proxy.local",
        "192.0.2.1/99",
        "fe80::1%eth0",
        "0.0.0.0/0",
        "::/0",
        "0.0.0.0/1,128.0.0.0/1",
    ],
)
def test_invalid_proxy_trust_preserves_installed_unit(
    integration: tuple[systemd.SystemdIntegration, UserManager], value: str
) -> None:
    service, manager = integration
    service.install(forwarded_allow_ips=PROXY_IPS)
    original = service.unit.read_bytes()
    before = len(manager.calls)
    with pytest.raises(ValueError, match="Forwarded proxy trust"):
        service.install(forwarded_allow_ips=value, enable_linger=True)
    assert service.unit.read_bytes() == original
    assert len(manager.calls) == before


@pytest.mark.parametrize("proxy_ips", [None, PROXY_IPS])
def test_reinstall_after_pipx_upgrade(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proxy_ips: str | None,
) -> None:
    service, manager = integration
    service.install(forwarded_allow_ips=proxy_ips)
    original = service.unit.read_bytes()
    prefix = tmp_path / "new-pipx-home" / "venvs" / PACKAGE
    console = executable(prefix / "bin" / PACKAGE)
    manager.export.unlink()
    manager.export.symlink_to(console)
    monkeypatch.setattr(systemd.sys, "prefix", str(prefix))
    installed = service.install()
    assert installed["executable"] == str(manager.export)
    assert installed["forwarded_allow_ips"] == proxy_ips
    assert service.unit.read_bytes() == original


def test_install_without_user_manager_defers_reload(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, manager = integration
    manager.bus = False
    result = service.install()
    assert result["installed"] and not result["user_bus"]
    assert "Daemon reload deferred" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["unrelated", "symlink", "alternate"])
def test_install_and_uninstall_leave_unrelated_units_alone(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    kind: str,
) -> None:
    service, manager = integration
    service.unit.parent.mkdir(parents=True)
    unit = service.unit if kind == "unrelated" else tmp_path / UNIT
    unit.write_text("[Service]\nExecStart=/bin/true\n")
    if kind == "symlink":
        service.unit.symlink_to(unit)
    if kind == "alternate":
        manager.alternate = unit
    with pytest.raises(
        RuntimeError, match="different service unit|Unfamiliar user unit"
    ):
        service.install()
    with pytest.raises(RuntimeError, match="owned user unit|Unfamiliar user unit"):
        service.uninstall()
    assert unit.read_text() == "[Service]\nExecStart=/bin/true\n"
    assert not any(call[2:3] in [("stop",), ("disable",)] for call in manager.calls)


def legacy_installation(
    service: systemd.SystemdIntegration, paths: Paths, proxy_ips: str | None = None
) -> Path:
    legacy = service.config_home / PACKAGE / "systemd"
    launcher = legacy / PACKAGE
    slot = executable(
        service.config_home / "old-pipx/venvs" / (PACKAGE + "-slot-b") / "bin" / PACKAGE
    )
    legacy.mkdir(parents=True)
    launcher.symlink_to(slot)
    # This fixture represents the old unit and record, independent of the new renderer.
    proxy_environment = (
        f'Environment="FORWARDED_ALLOW_IPS={proxy_ips}"\n' if proxy_ips else ""
    )
    content = (
        "[Unit]\nDescription=Agent Worker Service\n\n[Service]\nType=simple\n"
        f'ExecStart=:"{launcher}" "--home" "{paths.root}" "serve" "--host" "127.0.0.2" "--port" "9876"\n'
        'Environment="PATH=/usr/bin:/bin"\n'
        f'Environment="XDG_CONFIG_HOME={service.config_home}"\n'
        f"{proxy_environment}"
        "[Install]\nWantedBy=default.target\n"
    ).encode()
    service.unit.parent.mkdir(parents=True)
    service.unit.write_bytes(content)
    (legacy / "installation.json").write_text(
        json.dumps(
            {
                "format": 1,
                "unit": str(service.unit),
                "home": str(paths.root),
                "unit_hash": hashlib.sha256(content).hexdigest(),
                "active": "b",
                "slots": {"b": {"executable": str(slot), "info": {"version": "0.5"}}},
            }
        )
    )
    (legacy / "update-helper.py").write_text("# original helper\n")
    (legacy / "activation.sqlite3").write_bytes(b"old update snapshot")
    return legacy


@pytest.mark.parametrize("enabled", ["enabled", "disabled"])
@pytest.mark.parametrize("proxy_ips", [None, PROXY_IPS])
def test_migration_preserves_state_settings_drop_ins_and_legacy_artifacts(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    enabled: str,
    proxy_ips: str | None,
) -> None:
    service, manager = integration
    paths = setup_paths(tmp_path / "existing service")
    Store(paths.database).pause(True)
    with Store(paths.database).connection() as db:
        db.execute(
            "INSERT INTO jobs(id,repo,issue,state,execution) VALUES(1,'org/repo',7,'queued',?)",
            (json.dumps({"attempts": [{"thread_id": "previous-turn"}]}),),
        )
        db.execute(
            "INSERT INTO repositories(name,generation,state,error,approved_at) VALUES('org/repo','existing','ready','',1)"
        )
    checkpoint = paths.state / "runs/1/codex-session.json"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text('{"thread_id":"previous-turn"}')
    checkout = paths.checkouts / "existing"
    checkout.mkdir()
    (checkout / "local.txt").write_text("unpublished changes")
    legacy = legacy_installation(service, paths, proxy_ips)
    (legacy / "update.json").write_text('{"stage":"succeeded"}')
    override = drop_in(service.unit)
    manager.enabled = enabled
    original_files = {
        file: file.read_bytes()
        for directory in (paths.config, paths.checkouts, paths.state, legacy)
        for file in directory.rglob("*")
        if file.is_file()
    }
    installed = service.install(migrate_from_managed=RUNNING_SOFTWARE["version"])
    assert installed["home"] == str(paths.root)
    assert (installed["host"], installed["port"]) == ("127.0.0.2", 9876)
    assert installed["executable"] == str(manager.export)
    assert installed["enabled"] == enabled and installed["state"] == "inactive"
    assert installed["forwarded_allow_ips"] == proxy_ips
    assert (
        f'Environment="FORWARDED_ALLOW_IPS={proxy_ips}"' in service.unit.read_text()
    ) == (proxy_ips is not None)
    assert (legacy / PACKAGE).is_symlink()
    assert installed["drop_ins"] == str(override)
    assert original_files == {file: file.read_bytes() for file in original_files}
    assert (str(manager.export.name), "--version") in manager.calls
    assert not any(
        call[2:3] in [("enable",), ("disable",), ("start",), ("stop",)]
        for call in manager.calls
    )


@pytest.mark.parametrize(
    "condition, diagnostic",
    [
        ("active", "Stop"),
        ("offline", "Stop"),
        ("transaction", "incomplete"),
        ("corrupt", "unreadable"),
        ("freeze", "incomplete"),
        ("version", "requested version"),
        ("drop-in", "effective ExecStart"),
        ("proxy-option", "existing settings before changing"),
    ],
)
def test_migration_refuses_unsafe_cutover(
    integration: tuple[systemd.SystemdIntegration, UserManager],
    tmp_path: Path,
    condition: str,
    diagnostic: str,
) -> None:
    service, manager = integration
    paths = setup_paths(tmp_path / "existing service")
    Store(paths.database)
    legacy = legacy_installation(service, paths)
    original = service.unit.read_bytes()
    if condition == "active":
        manager.state = "active"
    elif condition == "offline":
        manager.bus = False
    elif condition == "transaction":
        (legacy / "update.json").write_text('{"stage":"activating"}')
    elif condition == "corrupt":
        (legacy / "update.json").write_text('{"stage":')
    elif condition == "freeze":
        (paths.state / "software-update.freeze").write_text("{}")
    elif condition == "version":
        manager.executable_version = "0.5"
    elif condition == "drop-in":
        manager.override = legacy / PACKAGE
    if condition == "proxy-option":
        with pytest.raises(ValueError, match=diagnostic):
            service.install(
                migrate_from_managed=RUNNING_SOFTWARE["version"],
                forwarded_allow_ips=PROXY_IPS,
            )
    else:
        with pytest.raises(RuntimeError, match=diagnostic):
            service.install(migrate_from_managed=RUNNING_SOFTWARE["version"])
    assert service.unit.read_bytes() == original
    assert (legacy / PACKAGE).is_symlink()
    assert (legacy / "activation.sqlite3").read_bytes() == b"old update snapshot"

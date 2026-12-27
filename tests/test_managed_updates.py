"""Systemd and pipx are simulated; no real user services or packages are changed."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_service import (  # noqa: F401
    AUTH,
    MACHINE,
    MANAGEMENT,
    REGISTER,
    FakeGitHub,
    admit,
    connect,
    fake_codex,
    local_remote,
    service_paths,
    setup_paths,
    state,
    wait_for,
)

from agent_worker_service import cli, software, systemd, web
from agent_worker_service.managed_update import (
    COMPATIBILITY,
    PACKAGE,
    SOURCE,
    UNIT,
    Managed,
    UpdateError,
    claim_lock,
    digest,
    frozen,
    gate_path,
    lock,
    switch_link,
    write_json,
)
from agent_worker_service.store import Store

OLD = "1" * 40
NEW = "2" * 40
NEXT = "3" * 40
PROXY_IPS = "192.168.1.10,198.51.100.0/28,2001:db8::1,2001:db8:1::/48"


class FakeSystem:
    def __init__(self, root: Path):
        self.root = root
        self.directory = root / "config" / PACKAGE / "systemd"
        self.unit = root / "config/systemd/user" / UNIT
        self.pipx = root / "pipx"
        self.bin = root / "pipx-bin"
        self.bin.mkdir()
        self.tools = {}
        for name in ("systemctl", "systemd-run", "loginctl", "git", "codex", "pipx"):
            path = root / "tools" / name
            path.parent.mkdir(exist_ok=True)
            path.touch()
            path.chmod(0o700)
            self.tools[name] = str(path)
        self.calls = []
        self.venvs = {}
        self.infos = {}
        self.bus = True
        self.linger = False
        self.enabled = False
        self.running = False
        self.pid = os.getpid()
        self.drop_ins = ""
        self.fail_start = set()
        self.fail_stop = False
        self.fail_install = False
        self.fail_health = set()
        self.wrong_identity = set()
        self.change_schema = False
        self.incompatible = False
        self.previous_state_generation = False
        self.legacy_proxy_support = False
        self.wrong_commit = False
        self.quiescent = True
        self.home: Path | None = None
        self.app = self.add_slot(PACKAGE, OLD)

    def add_slot(self, name: str, commit: str, *, info: dict | None = None) -> Path:
        app = self.pipx / "venvs" / name / "bin" / PACKAGE
        app.parent.mkdir(parents=True, exist_ok=True)
        app.touch()
        app.chmod(0o700)
        suffix = name.removeprefix(PACKAGE)
        main = {
            "package": PACKAGE,
            "suffix": suffix,
            "app_paths": [{"__Path__": str(app)}],
            "package_or_url": SOURCE + commit,
        }
        record = {"metadata": {"main_package": main, "injected_packages": {}}}
        self.venvs[name] = record
        write_json(app.parent.parent / "pipx_metadata.json", record)
        link = self.bin / (PACKAGE + suffix)
        if link.is_symlink():
            link.unlink()
        link.symlink_to(app)
        self.infos[str(app)] = info or {
            "version": f"1.0+{commit[:7]}",
            "commit": commit,
            "ref": commit,
            "official_source": True,
            "prefix": str(app.parent.parent),
            "compatibility": COMPATIBILITY,
            "managed_proxy_trust": True,
        }
        return app

    def selected(self) -> dict:
        return self.infos[str((self.directory / PACKAGE).readlink())]

    def runner(self, args: list[str], *, env: dict, timeout: float) -> str:
        self.calls.append(args)
        assert MACHINE not in str(env) and MANAGEMENT not in str(env)
        name = Path(args[0]).name
        if name == "loginctl":
            if args[1] == "enable-linger":
                self.linger = self.bus = True
            return "yes" if self.linger else "no"
        if name == "systemctl":
            if not self.bus:
                raise UpdateError("Failed to connect to bus")
            action = args[2]
            if action == "show":
                if "--property=Version" in args:
                    return "Version=259"
                return "\n".join(
                    f"{key}={value}"
                    for key, value in {
                        "FragmentPath": str(self.unit) if self.unit.exists() else "",
                        "DropInPaths": self.drop_ins,
                        "NeedDaemonReload": "no",
                        "ActiveState": "active" if self.running else "inactive",
                        "SubState": "running" if self.running else "dead",
                        "MainPID": self.pid if self.running else 0,
                        "UnitFileState": "enabled" if self.enabled else "disabled",
                    }.items()
                )
            if action == "enable":
                self.enabled = True
            if action == "disable":
                self.enabled = False
            if action == "stop":
                if self.fail_stop:
                    raise UpdateError("stop failed")
                self.running = False
            if action == "start":
                if self.selected()["commit"] in self.fail_start:
                    raise UpdateError("start failed")
                self.running = True
                if self.change_schema and self.selected()["commit"] == NEW:
                    assert self.home is not None
                    with sqlite3.connect(self.home / "state/queue.sqlite3") as db:
                        db.execute("CREATE TABLE candidate_only (value TEXT)")
                        db.execute("DELETE FROM repositories")
            return ""
        if name == "systemd-run":
            assert "--user" in args and "--collect" in args
            assert args[-3].endswith("update-helper.py")
            return ""
        if name == "pipx":
            if args[1] == "environment":
                return str(self.pipx if args[-1] == "PIPX_HOME" else self.bin)
            if args[1:3] == ["list", "--json"]:
                return json.dumps({"venvs": self.venvs})
            if args[1] == "uninstall":
                name = args[2]
                app = self.pipx / "venvs" / name / "bin" / PACKAGE
                assert app != (self.directory / PACKAGE).readlink()
                self.venvs.pop(name)
                self.infos.pop(str(app))
                shutil.rmtree(app.parent.parent)
                (self.bin / name).unlink()
                return ""
            assert args[1] == "install" and args[-1].startswith(SOURCE)
            assert self.running, "staging must leave the current service running"
            if self.fail_install:
                raise UpdateError(f"pipx build failure: {MACHINE}")
            suffix = next(
                (arg.split("=", 1)[1] for arg in args if arg.startswith("--suffix=")),
                "",
            )
            sha = args[-1].removeprefix(SOURCE)
            app = self.add_slot(PACKAGE + suffix, OLD if self.wrong_commit else sha)
            if self.incompatible:
                self.infos[str(app)]["compatibility"] = {"protocol": 0, "state": COMPATIBILITY["state"]}
            if self.previous_state_generation:
                self.infos[str(app)]["compatibility"] = {"protocol": 1, "state": 2}
            if self.legacy_proxy_support:
                self.infos[str(app)].pop("managed_proxy_trust")
            return ""
        if name == PACKAGE:
            assert args[1:] == ["systemd", "metadata"]
            return json.dumps(self.infos[args[0]])
        raise AssertionError(args)

    def api(self, endpoint: str) -> dict:
        assert self.home is not None
        assert self.running
        info = self.selected()
        if endpoint == "health":
            if info["commit"] in self.fail_health:
                return {"status": "unavailable"}
            return {"status": "ok"}
        if endpoint == "version":
            return {"version": info["version"]}
        if endpoint == "status":
            return {
                "software": info,
                "pid": self.pid + (info["commit"] in self.wrong_identity),
                "running": True,
                "update_quiescent": self.quiescent and frozen(self.home),
            }
        raise AssertionError(endpoint)

    def managed(self) -> Managed:
        managed = Managed(self.directory, runner=self.runner)
        managed.api = self.api

        def bounded_wait(description, condition, *, seconds):
            # Keep deterministic failure tests fast while executing all actual
            # verification conditions and preserving their exceptions.
            if not condition():
                raise UpdateError(f"Timed out waiting for {description}")

        managed.wait_for = bounded_wait
        return managed

    def install_calls(self) -> list[list[str]]:
        return [
            call
            for call in self.calls
            if Path(call[0]).name == "pipx" and call[1] == "install"
        ]

    def system_actions(self) -> list[str]:
        return [
            call[2]
            for call in self.calls
            if Path(call[0]).name == "systemctl" and call[2] != "show"
        ]


@pytest.fixture
def fake_system(tmp_path, monkeypatch):
    fake = FakeSystem(tmp_path)
    monkeypatch.setattr(
        systemd, "find_executable", lambda name, path: fake.tools.get(name)
    )
    monkeypatch.setattr(systemd, "service_executable", lambda path: fake.app)
    monkeypatch.setattr(systemd, "RUNNING_SOFTWARE", fake.infos[str(fake.app)])
    monkeypatch.setattr(systemd.Path, "home", lambda: tmp_path)
    integration = systemd.SystemdIntegration(
        directory=fake.directory, runner=fake.runner
    )
    return fake, integration


@pytest.fixture
def installed(fake_system):
    fake, integration = fake_system
    paths = setup_paths(fake.root / "service")
    Store(paths.database)
    fake.home = paths.root
    integration.install(home=paths.root, enable=True, start=True)
    fake.calls.clear()
    return fake, integration, paths


def test_install_only_before_init_without_bus_and_later_enable(fake_system):
    fake, integration = fake_system
    fake.bus = False
    home = fake.root / 'space %h $HOME " quote'
    result = integration.install(home=home, host="0.0.0.0", port=9876)
    assert result["installed"] and result["reload_deferred"] and not result["user_bus"]
    assert not home.exists()
    assert not fake.running and not fake.enabled and not fake.linger
    unit = fake.unit.read_text()
    assert (
        'ExecStart=:"' in unit and '"--home"' in unit and '%%h $HOME \\" quote' in unit
    )
    assert '"serve" "--host" "0.0.0.0" "--port" "9876"' in unit
    assert (
        "Restart=on-failure" in unit
        and "TimeoutStopSec=3h" in unit
        and "UMask=0077" in unit
    )
    assert "KillMode=mixed" in unit
    with pytest.raises(UpdateError, match="Initialize"):
        integration.install(enable=True)
    paths = setup_paths(home)
    Store(paths.database)
    result = integration.install(enable=True, start=True, enable_linger=True)
    assert (
        result["enabled"] == "enabled"
        and result["state"] == "active"
        and result["lingering"]
    )
    assert (
        result["host"] == "0.0.0.0"
        and result["port"] == 9876
        and result["home"] == str(home)
    )
    assert result["effective_executable"] == str(fake.app)
    assert not result["reload_deferred"] and not fake.install_calls()
    assert fake.unit.read_text() == unit


@pytest.mark.parametrize(
    "enable,start", [(False, False), (True, False), (False, True), (True, True)]
)
def test_independent_flags(fake_system, enable, start):
    fake, integration = fake_system
    paths = setup_paths(fake.root / "service")
    Store(paths.database)
    result = integration.install(home=paths.root, enable=enable, start=start)
    assert fake.enabled is enable and fake.running is start
    assert result["host"] == "127.0.0.1" and result["port"] == 8765
    assert result["forwarded_allow_ips"] is None
    assert "forwarded_allow_ips" not in fake.managed().config
    assert "FORWARDED_ALLOW_IPS" not in fake.unit.read_text()
    assert not fake.linger


def test_fresh_install_restricts_proxy_trust_to_the_allowlist(fake_system) -> None:
    fake, integration = fake_system
    status = integration.install(host="192.168.1.100", forwarded_allow_ips=PROXY_IPS)
    assert (status["host"], status["port"]) == ("192.168.1.100", 8765)
    assert status["forwarded_allow_ips"] == PROXY_IPS
    assert not status["pending_restart"]
    assert f'Environment="FORWARDED_ALLOW_IPS={PROXY_IPS}"' in fake.unit.read_text()
    fake.managed().check_systemd()


def test_cli_proxy_trust_reinstall_and_reset(installed, monkeypatch, capsys) -> None:
    fake, integration, paths = installed
    monkeypatch.setattr(cli, "SystemdIntegration", lambda: integration)
    original_config = fake.managed().config
    assert (
        cli.main(
            [
                "systemd",
                "install",
                "--forwarded-allow-ips",
                "192.168.1.10, 198.51.100.0/28, 2001:0DB8::1, 2001:0DB8:1::/48, 192.168.1.10",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli.main(["systemd", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["forwarded_allow_ips"] == PROXY_IPS
    assert status["pending_restart"]
    assert status["home"] == str(paths.root)
    assert (status["host"], status["port"]) == (
        original_config["host"],
        original_config["port"],
    )
    assert paths.management_token.read_text().strip() == MANAGEMENT
    managed = fake.managed()
    assert managed.config["forwarded_allow_ips"] == PROXY_IPS
    unit = fake.unit.read_text()
    assert f'Environment="FORWARDED_ALLOW_IPS={PROXY_IPS}"' in unit
    assert not fake.unit.with_suffix(".service.d").exists()
    assert fake.system_actions() == ["daemon-reload"]
    with pytest.raises(UpdateError, match="Restart the managed service"):
        managed.check_systemd()

    fake.pid += 1
    managed.check_systemd()
    assert not integration.install()["pending_restart"]
    assert not integration.install(forwarded_allow_ips=PROXY_IPS)["pending_restart"]
    assert fake.unit.read_text() == unit
    status = integration.install(forwarded_allow_ips="127.0.0.1")
    assert status["pending_restart"] and status["forwarded_allow_ips"] == "127.0.0.1"
    assert 'Environment="FORWARDED_ALLOW_IPS=127.0.0.1"' in fake.unit.read_text()
    assert (
        fake.running
        and "stop" not in fake.system_actions()
        and "start" not in fake.system_actions()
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
def test_invalid_proxy_trust_leaves_installation_unchanged(
    installed, value: str
) -> None:
    fake, integration, _paths = installed
    integration.install(forwarded_allow_ips=PROXY_IPS)
    files = (fake.unit, fake.managed().config_path, fake.managed().helper)
    contents = [path.read_bytes() for path in files]
    fake.calls.clear()
    with pytest.raises(ValueError, match="Forwarded proxy trust"):
        integration.install(forwarded_allow_ips=value)
    assert [path.read_bytes() for path in files] == contents
    assert not fake.calls


def test_idempotent_install_pending_restart_and_overrides(installed):
    fake, integration, _paths = installed
    old = fake.unit.read_bytes()
    drop_in = fake.unit.with_suffix(".service.d") / "override.conf"
    drop_in.parent.mkdir()
    drop_in.write_text("[Service]\nNice=1\n")
    fake.drop_ins = str(drop_in)
    result = integration.install()
    assert fake.unit.read_bytes() == old and not result["pending_restart"]
    assert fake.system_actions() == ["daemon-reload"]
    result = integration.install(port=9001)
    assert result["pending_restart"] and fake.running and fake.enabled
    assert drop_in.read_text() == "[Service]\nNice=1\n"
    fake.pid += 1
    assert not integration.status()["pending_restart"]
    with pytest.raises(UpdateError, match="drop-ins"):
        fake.managed().prerequisites()


def test_manual_unit_conflict_and_modified_owned_file(fake_system):
    fake, integration = fake_system
    fake.unit.parent.mkdir(parents=True)
    fake.unit.write_text("manual unit")
    with pytest.raises(UpdateError, match="Unfamiliar user unit"):
        integration.install()
    assert fake.unit.read_text() == "manual unit"
    fake.unit.unlink()
    integration.install()
    fake.unit.write_text("user edited unit")
    assert "modified" in integration.status()["integrity_error"]
    with pytest.raises(UpdateError, match="modified"):
        integration.install()
    with pytest.raises(UpdateError, match="modified"):
        integration.uninstall()
    assert fake.unit.read_text() == "user edited unit"


def test_failed_start_safe_uninstall_and_data_preserved(fake_system):
    fake, integration = fake_system
    paths = setup_paths(fake.root / "service")
    Store(paths.database)
    fake.fail_start.add(OLD)
    with pytest.raises(UpdateError, match="start failed"):
        integration.install(
            home=paths.root, enable=True, start=True, enable_linger=True
        )
    assert fake.unit.exists() and fake.enabled and fake.linger
    fake.fail_start.clear()
    integration.install(start=True)
    fake.fail_stop = True
    with pytest.raises(UpdateError, match="stop failed"):
        integration.uninstall()
    assert fake.unit.exists() and fake.enabled and fake.running
    fake.fail_stop = False
    override = fake.unit.with_suffix(".service.d") / "override.conf"
    override.parent.mkdir()
    override.write_text("user override")
    unrelated = fake.unit.parent / "other.service"
    unrelated.write_text("unrelated")
    result = integration.uninstall()
    assert not result["installed"] and not fake.enabled and not fake.running
    assert override.exists() and unrelated.exists() and fake.linger
    assert (
        paths.machine_token.read_text().strip() == MACHINE and paths.database.exists()
    )
    assert fake.app.exists() and (fake.bin / PACKAGE).resolve() == fake.app
    assert not (fake.directory / PACKAGE).exists()


def test_ordinary_venv_installation(fake_system, monkeypatch):
    fake, integration = fake_system
    app = fake.root / "venv/bin/agent-worker-service"
    app.parent.mkdir(parents=True)
    app.touch()
    app.chmod(0o700)
    monkeypatch.setattr(systemd, "service_executable", lambda path: app)
    result = integration.install()
    assert result["effective_executable"] == str(app)
    assert fake.managed().config["pipx"] is None


def request_update(fake: FakeSystem, sha: str = NEW) -> Managed:
    managed = fake.managed()
    managed.begin(
        "install", {"source": "branches", "ref": "dev", "sha": sha}, pid=fake.pid
    )
    return managed


@pytest.mark.parametrize("proxy_ips", [None, PROXY_IPS])
def test_success_then_manual_rollback_preserves_newer_data(
    installed, proxy_ips: str | None
) -> None:
    fake, integration, paths = installed
    if proxy_ips is not None:
        integration.install(forwarded_allow_ips=proxy_ips)
        fake.pid += 1
    unit = fake.unit.read_bytes()
    store = Store(paths.database)
    store.register("owner/project")
    store.pause(True)
    initial = fake.managed().launcher.readlink()
    managed = request_update(fake)
    with pytest.raises(UpdateError, match="active or interrupted"):
        fake.managed().begin("install", {"sha": NEXT})
    with pytest.raises(UpdateError, match="active or interrupted"):
        integration.install()
    with pytest.raises(UpdateError, match="active or interrupted"):
        integration.uninstall()
    managed.execute()
    assert managed.transaction["stage"] == "succeeded", managed.transaction
    assert managed.config["active"] == "b" and managed.launcher.readlink() != initial
    assert (
        managed.config["slots"]["a"]["verified"]
        and managed.config["slots"]["b"]["verified"]
    )
    assert fake.install_calls()[0][-1] == SOURCE + NEW
    assert "--suffix=-slot-b" in fake.install_calls()[0]
    assert fake.running and not frozen(paths.root) and store.paused()
    assert store.repositories()[0]["name"] == "owner/project"
    assert (fake.bin / PACKAGE).resolve() == initial
    assert fake.managed().transaction["stage"] == "succeeded"
    store.pause(False)
    store.register("owner/newer")
    managed = fake.managed()
    managed.begin("rollback", pid=fake.pid)
    managed.execute()
    assert (
        managed.transaction["stage"] == "succeeded"
        and managed.launcher.readlink() == initial
    )
    assert {row["name"] for row in store.repositories()} == {
        "owner/project",
        "owner/newer",
    }
    assert not store.paused() and len(fake.install_calls()) == 1
    assert integration.status()["forwarded_allow_ips"] == proxy_ips
    assert fake.unit.read_bytes() == unit


def test_managed_proxy_trust_blocks_legacy_rollback_and_activation(
    fake_system, monkeypatch
) -> None:
    fake, integration = fake_system
    paths = setup_paths(fake.root / "service")
    Store(paths.database)
    fake.home = paths.root
    fake.infos[str(fake.app)].pop("managed_proxy_trust")
    integration.install(home=paths.root, host="127.0.0.1", port=9876, start=True)
    assert integration.status()["forwarded_allow_ips"] is None
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "succeeded", managed.transaction
    active = managed.launcher.readlink()
    monkeypatch.setattr(systemd, "RUNNING_SOFTWARE", fake.selected())
    status = integration.install(forwarded_allow_ips=PROXY_IPS)
    assert (status["home"], status["host"], status["port"]) == (
        str(paths.root),
        "127.0.0.1",
        9876,
    )
    fake.pid += 1
    fake.calls.clear()

    with pytest.raises(UpdateError, match="does not support.*--forwarded-allow-ips"):
        integration.rollback()
    assert not fake.managed().pending()
    fake.legacy_proxy_support = True
    managed = request_update(fake, NEXT)
    managed.execute()
    assert managed.transaction["stage"] == "failed"
    assert (
        "does not support the configured --forwarded-allow-ips"
        in managed.transaction["error"]
    )
    assert "stop" not in fake.system_actions() and managed.launcher.readlink() == active
    assert integration.status()["forwarded_allow_ips"] == PROXY_IPS


def test_reuse_inactive_slot_and_prevent_unrelated_pipx_overwrite(installed):
    fake, _integration, _paths = installed
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "succeeded"
    managed = request_update(fake, NEXT)
    managed.execute()
    assert (
        managed.transaction["stage"] == "succeeded" and managed.config["active"] == "a"
    )
    assert (
        "--force" not in fake.install_calls()[-1]
        and fake.install_calls()[-1][-1] == SOURCE + NEXT
    )
    assert [fake.tools["pipx"], "uninstall", PACKAGE] in fake.calls
    # An unmanaged pipx change to the inactive slot invalidates ownership.
    fake.add_slot(PACKAGE + "-slot-b", OLD)
    managed = request_update(fake, OLD)
    managed.execute()
    assert (
        managed.transaction["stage"] == "failed"
        and "changed outside" in managed.transaction["error"]
    )
    assert fake.running and managed.config["active"] == "a"


def test_retry_after_inactive_replacement_fails(installed):
    fake, _integration, paths = installed
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "succeeded"
    active = managed.launcher.readlink()

    fake.fail_install = True
    managed = request_update(fake, NEXT)
    managed.execute()
    assert managed.transaction["stage"] == "failed"
    assert fake.running and managed.launcher.readlink() == active
    assert not fake.app.exists() and not frozen(paths.root)
    assert not managed.slot("a")["verified"]

    fake.fail_install = False
    managed = request_update(fake, NEXT)
    managed.execute()
    assert managed.transaction["stage"] == "succeeded"
    assert managed.slot("a")["info"]["commit"] == NEXT


def test_installing_active_commit_preserves_retained_slot(installed):
    fake, _integration, _paths = installed
    managed = request_update(fake)
    managed.execute()
    with pytest.raises(UpdateError, match="already active"):
        request_update(fake, NEW)
    assert managed.slot("a")["verified"] and len(fake.install_calls()) == 1


@pytest.mark.parametrize("failure", ["fail_install", "incompatible", "previous_state_generation", "wrong_commit"])
def test_staging_failure_leaves_original_running(installed, failure):
    fake, _integration, paths = installed
    setattr(fake, failure, True)
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "failed", managed.transaction
    assert (
        fake.running
        and not frozen(paths.root)
        and managed.launcher.readlink() == fake.app
    )
    assert "stop" not in fake.system_actions()
    assert (
        MACHINE not in managed.transaction_path.read_text()
        and MACHINE not in managed.log_path.read_text()
    )


@pytest.mark.parametrize(
    "failure", ["fail_start", "fail_health", "wrong_identity", "change_schema"]
)
def test_activation_failure_rolls_back_and_restores_snapshot(installed, failure):
    fake, _integration, paths = installed
    store = Store(paths.database)
    store.register("owner/project")
    if failure == "change_schema":
        fake.change_schema = True
    else:
        getattr(fake, failure).add(NEW)
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "rolled_back", managed.transaction
    assert managed.config["active"] == "a" and managed.launcher.readlink() == fake.app
    assert fake.running and not frozen(paths.root) and not store.paused()
    assert store.repositories()[0]["name"] == "owner/project"
    with sqlite3.connect(paths.database) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_master WHERE name='candidate_only'"
            ).fetchone()
            is None
        )
    assert not managed.config["slots"]["b"]["verified"]


def test_failed_recovery_keeps_gate_and_local_recovery_can_retry(installed):
    fake, integration, paths = installed
    integration.install(forwarded_allow_ips=PROXY_IPS)
    fake.pid += 1
    unit = fake.unit.read_bytes()
    fake.fail_health.update({OLD, NEW})
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "recovery_required" and frozen(paths.root)
    assert "Recovery failed" in managed.transaction["error"]
    fake.fail_health.clear()
    integration.recover()
    recovered = fake.managed()
    recovered.recover()
    assert recovered.transaction["stage"] == "rolled_back" and not frozen(paths.root)
    assert recovered.launcher.readlink() == fake.app
    assert integration.status()["forwarded_allow_ips"] == PROXY_IPS
    assert fake.unit.read_bytes() == unit


def test_interruption_after_launcher_switch_and_committed_before_thaw(installed):
    fake, _integration, paths = installed
    store = Store(paths.database)
    store.register("owner/project")
    managed = request_update(fake)
    managed.record("staging")
    info = managed.stage()
    managed.record("draining")
    managed.freeze(block_mutations=True)
    managed.stop()
    with lock(paths.state / "worker.lock"):
        managed.snapshot()
        managed.record(
            "activating",
            backup_ready=True,
            backup_hash=digest(managed.backup),
            schema=managed.schema(),
        )
        switch_link(managed.launcher, Path(managed.slot("b")["executable"]))
    # Simulate reboot: systemd starts the candidate but the persistent gate
    # still prevents job execution. The recovery uses the recorded old slot.
    fake.running = True
    recovered = fake.managed()
    recovered.recover()
    assert recovered.transaction["stage"] == "rolled_back" and not frozen(paths.root)
    assert recovered.launcher.readlink() == fake.app and store.repositories()
    # The previously staged exact SHA is reusable without another install.
    managed = request_update(fake)
    managed.thaw = Mock(side_effect=OSError("interrupted after commit"))
    managed.execute()
    assert managed.transaction["stage"] == "succeeded" and frozen(paths.root)
    assert len(fake.install_calls()) == 1
    recovered = fake.managed()
    recovered.recover()
    assert recovered.transaction["stage"] == "succeeded" and not frozen(paths.root)
    assert (
        recovered.config["active"] == "b"
        and recovered.slot("b")["info"]["commit"] == info["commit"]
    )


def test_lock_serializes_management(installed):
    fake, integration, _paths = installed
    with lock(fake.directory / "operation.lock"):
        with pytest.raises(UpdateError, match="Another managed operation"):
            integration.install()
        with pytest.raises(UpdateError, match="Another managed operation"):
            integration.rollback()


def test_public_refs_paginate_fixed_endpoints_and_rate_limit(monkeypatch):
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    first = Mock(status_code=200, links={"next": {"url": "https://untrusted.invalid/"}})
    first.json.return_value = [{"name": "first", "commit": {"sha": OLD}}]
    last = Mock(status_code=200, links={})
    last.json.return_value = [{"name": "second", "commit": {"sha": NEW}}]
    session.get.side_effect = [first, last]
    monkeypatch.setattr(software.requests, "Session", lambda: session)
    assert software.available_refs("branches") == [
        {"ref": "first", "sha": OLD},
        {"ref": "second", "sha": NEW},
    ]
    assert [call.args[0] for call in session.get.call_args_list] == [
        software.REF_ENDPOINT + "/branches"
    ] * 2
    assert [call.kwargs["params"]["page"] for call in session.get.call_args_list] == [
        1,
        2,
    ]
    assert session.trust_env is False
    session.get.side_effect = [Mock(status_code=429)]
    with pytest.raises(UpdateError, match="rate-limited"):
        software.available_refs("tags")


def test_software_api_authorization_pin_confirmation_and_reconnect(
    installed, monkeypatch
):
    fake, _integration, paths = installed
    monkeypatch.setattr(
        software.SoftwareUpdates, "managed", lambda self: fake.managed()
    )
    monkeypatch.setattr(software, "managed_directory", lambda: fake.directory)
    refs = Mock(return_value=[{"ref": "dev", "sha": NEW}])
    monkeypatch.setattr(software, "available_refs", refs)
    monkeypatch.setattr(web, "available_refs", refs)
    monkeypatch.setattr(web, "read_models", Mock(return_value=[]))
    body = {"source": "branches", "ref": "dev", "sha": NEW, "confirmed": True}
    with connect(paths, FakeGitHub()) as client:
        assert client.get("/api/v1/software", headers=REGISTER).status_code == 401
        assert (
            client.get(
                "/api/v1/software/refs?source=branches", headers=REGISTER
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/software/install", headers=REGISTER, json=body
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/software/install", auth=("admin", MANAGEMENT), json=body
            ).status_code
            == 403
        )
        refs.assert_not_called()
        assert client.get("/api/v1/software", headers=AUTH).json()["available"]
        assert (
            client.get("/api/v1/software/refs?source=branches", headers=AUTH).json()
            == refs.return_value
        )
        assert (
            client.post(
                "/api/v1/software/install",
                headers=AUTH,
                json={**body, "confirmed": False},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/software/install", headers=AUTH, json={**body, "sha": OLD}
            ).status_code
            == 422
        )
        page = client.get(
            f"/settings?source=branches&selected={NEW}:dev", auth=("admin", MANAGEMENT)
        )
        assert page.status_code == 200 and NEW not in page.text
        refs.reset_mock()
        assert client.get("/api/v1/software", headers=AUTH).json()["install_available"]
        refs.assert_not_called()
        assert (
            client.post("/api/v1/software/install", headers=AUTH, json=body).status_code
            == 202
        )
        assert (
            client.post("/api/v1/software/install", headers=AUTH, json=body).status_code
            == 409
        )
        assert (
            client.get("/api/v1/software", headers=AUTH).json()["transaction"]["stage"]
            == "requested"
        )
        assert not client.get("/api/v1/software", headers=AUTH).json().get("install_available")
    # A new API process can read the durable transaction after reconnect.
    with connect(paths, FakeGitHub()) as client:
        status = client.get("/api/v1/software", headers=AUTH).json()
        assert status["pending"] and status["transaction"]["target"]["sha"] == NEW
        assert status["running"]["version"]


def test_worker_drains_active_job_and_reboot_gate(
    service_paths, fake_codex, local_remote  # noqa: F811
):
    trace, codex_gate = fake_codex
    github = FakeGitHub()
    with connect(service_paths, github) as client:
        try:
            admit(client)
            wait_for(lambda: trace.exists())
            wait_for(lambda: state(client, "running"))
            with claim_lock(service_paths.root):
                write_json(
                    gate_path(service_paths.root),
                    {"id": "test", "block_mutations": False},
                )
            status = client.get("/api/v1/status", headers=AUTH).json()
            assert status["pause_pending"] and not status["update_quiescent"]
            assert status["app_server"]["active_turns"]
            assert not Store(service_paths.database).paused()
        finally:
            codex_gate.touch()
        wait_for(
            lambda: client.get("/api/v1/status", headers=AUTH).json()[
                "update_quiescent"
            ]
        )
        assert state(client, "review") and github.pull is not None
        assert not client.get("/api/v1/status", headers=AUTH).json()["app_server"]["active_turns"]
        assert len(trace.read_text().splitlines()) == 1
        github.comments[1].append(
            {"id": 100, "body": "Follow-up", "user": {"login": "manager"}}
        )
        github.issue.update(updated_at="2026-12-25T13:00:00Z", comments=2)
        with claim_lock(service_paths.root):
            write_json(
                gate_path(service_paths.root), {"id": "test", "block_mutations": True}
            )
        assert (
            client.patch(
                "/api/v1/worker", headers=AUTH, json={"paused": False}
            ).status_code
            == 409
        )
    # On a restart the gate blocks recovery polling and new work before the
    # first worker cycle, even though persisted operator pause is still false.
    with connect(service_paths, github) as client:
        wait_for(
            lambda: client.get("/api/v1/status", headers=AUTH).json()[
                "update_quiescent"
            ]
        )
        assert len(trace.read_text().splitlines()) == 1
        assert client.get("/api/v1/status", headers=AUTH).json()["paused"]
        assert not Store(service_paths.database).paused()
        with claim_lock(service_paths.root):
            gate_path(service_paths.root).unlink()
        client.post("/api/v1/polls", headers=AUTH)
        wait_for(lambda: len(trace.read_text().splitlines()) == 2)


def test_unknown_provenance_is_not_guessed(monkeypatch):
    monkeypatch.setattr(
        systemd, "get_versions", lambda: {"full-revisionid": None, "dirty": False}
    )
    distribution = Mock()
    distribution.read_text.return_value = None
    monkeypatch.setattr(
        systemd.importlib.metadata, "distribution", lambda package: distribution
    )
    metadata = systemd.software_metadata()
    assert (
        metadata["commit"] is None
        and metadata["ref"] is None
        and not metadata["official_source"]
    )
    assert metadata["version"] and metadata["compatibility"] == COMPATIBILITY


def test_interrupted_staging_reconciles_exact_candidate_without_reinstall(installed):
    fake, _integration, paths = installed
    managed = request_update(fake)
    managed.record("staging", staging_name=PACKAGE + "-slot-b")
    fake.add_slot(PACKAGE + "-slot-b", NEW)
    recovered = fake.managed()
    recovered.recover()
    assert (
        recovered.transaction["stage"] == "failed" and recovered.config["active"] == "a"
    )
    assert (
        recovered.slot("b")["info"]["commit"] == NEW
        and not recovered.slot("b")["verified"]
    )
    assert not frozen(paths.root)
    retry = request_update(fake)
    retry.execute()
    assert retry.transaction["stage"] == "succeeded" and not fake.install_calls()


def test_failed_update_stop_keeps_gate_and_original_launcher(installed):
    fake, _integration, paths = installed
    fake.fail_stop = True
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "recovery_required"
    assert managed.launcher.readlink() == fake.app and frozen(paths.root)
    fake.fail_stop = False
    managed = fake.managed()
    managed.recover()
    assert managed.transaction["stage"] == "rolled_back" and not frozen(paths.root)


def test_drain_timeout_releases_original_worker_without_stopping(installed):
    fake, _integration, paths = installed
    fake.quiescent = False
    managed = request_update(fake)
    managed.execute()
    assert managed.transaction["stage"] == "failed"
    assert "active jobs and publication" in managed.transaction["error"]
    assert "stop" not in fake.system_actions()
    assert fake.running and managed.launcher.readlink() == fake.app
    assert not frozen(paths.root)

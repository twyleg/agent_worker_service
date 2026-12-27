"""Installation, service startup and trusted repository verification."""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests
import uvicorn
from simple_python_app.subcommand_application import Command, SubcommandApplication

from agent_worker_service import __version__
from agent_worker_service.config import Identity, Paths
from agent_worker_service.context import validate_repo
from agent_worker_service.git_operations import atomic_json, exclusive
from agent_worker_service.github_client import GitHub, prompt_token
from agent_worker_service.protection import authenticate, verify_repository
from agent_worker_service.redaction import Redactor
from agent_worker_service.store import Store
from agent_worker_service.systemd import RUNNING_SOFTWARE, SystemdIntegration
from agent_worker_service.web import create_app


def private_write(path: Path, content: str) -> None:
    with path.open("x") as stream:
        path.chmod(0o600)
        stream.write(content + "\n")


def loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Application(SubcommandApplication):
    def __init__(self) -> None:
        super().__init__(
            application_name="agent-worker-service",
            version=__version__,
            shell_enabled=False,
            application_config_init_enabled=False,
            logging_init_custom_logging_enabled=False,
            logging_init_default_logging_enabled=False,
        )
        self._credentials: list[str] = []
        self.add_arguments(self.root_command.parser)

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("-h", "--help", action="help", help="show this help message and exit")
        parser.add_argument("--version", action="version", version=__version__)
        parser.add_argument("--home", type=Path, help="Service data directory (default: XDG state directory)")

        init: Command = self.add_subcommand(
            command="init",
            help="Configure service-owned identities and credentials",
            description="Initialize service-owned identities and credentials.",
            handler=self.initialize,
        )
        init.parser.add_argument("--developer")
        init.parser.add_argument("--manager")
        init.parser.add_argument("--token-stdin", action="store_true", help="Read machine token from standard input")
        init.parser.add_argument("--allow-unrestricted", action="store_true", help="Allow issue Codex runs with unrestricted machine access")

        serve: Command = self.add_subcommand(
            command="serve",
            help="Start the API, browser UI and one worker",
            description="Start the API, browser UI and one worker.",
            handler=self.serve,
        )
        serve.parser.add_argument("--host", default="127.0.0.1")
        serve.parser.add_argument("--port", type=int, default=8765)

        verify: Command = self.add_subcommand(
            command="verify",
            help="Verify repository protection on a trusted machine",
            description="Verify repository protection on a trusted machine.",
            handler=self.verify,
        )
        verify.parser.add_argument("repository")
        verify.parser.add_argument("--manager", required=True)
        verify.parser.add_argument("--developer", required=True)
        verify.parser.add_argument("--token-stdin", action="store_true", help="Read manager token from standard input")
        verify.parser.add_argument("--service-url", help="After verification, request repository discovery through this authenticated API")

        systemd = self.root_command.add_subcommand("systemd", "Manage the systemd user service", "Manage the systemd user service")
        install = systemd.add_subcommand("install", "Install the managed unit and launcher", handler=self.systemd_install)
        install.parser.add_argument("--host", help="Listener address (fresh default: 127.0.0.1)")
        install.parser.add_argument("--port", type=int, help="Listener port (fresh default: 8765)")
        install.parser.add_argument(
            "--forwarded-allow-ips",
            help="Comma-separated IP addresses or CIDR networks trusted to send proxy headers",
        )
        install.parser.add_argument("--enable-linger", action="store_true", help="Enable the user manager at boot")
        install.parser.add_argument("--enable", action="store_true", help="Enable automatic service startup")
        install.parser.add_argument("--start", action="store_true", help="Start the service now")
        systemd.add_subcommand("status", "Show service and software update status", handler=self.systemd_status)
        systemd.add_subcommand("uninstall", "Stop and disable the owned unit and remove its integration", handler=self.systemd_uninstall)
        systemd.add_subcommand("metadata", "Report installed version and compatibility metadata", handler=self.systemd_metadata)
        rollback = systemd.add_subcommand("rollback", "Activate the retained compatible installation", handler=self.systemd_rollback)
        rollback.parser.add_argument("--confirm", action="store_true", required=True, help="Confirm activation of the retained version")
        recover = systemd.add_subcommand("recover", "Recover an interrupted update", handler=self.systemd_recover)
        recover.parser.add_argument("--confirm", action="store_true", required=True, help="Confirm recovery of the interrupted transaction")

    def systemd_install(self, args: argparse.Namespace) -> int:
        result = SystemdIntegration().install(
            home=args.home,
            host=args.host,
            port=args.port,
            forwarded_allow_ips=args.forwarded_allow_ips,
            enable=args.enable,
            start=args.start,
            enable_linger=args.enable_linger,
        )
        print(json.dumps(result, indent=2))
        return 0

    def systemd_status(self, args: argparse.Namespace) -> int:
        integration = SystemdIntegration()
        integration.check_home(args.home)
        print(json.dumps(integration.status(), indent=2))
        return 0

    def systemd_uninstall(self, args: argparse.Namespace) -> int:
        integration = SystemdIntegration()
        integration.check_home(args.home)
        print(json.dumps(integration.uninstall(), indent=2))
        return 0

    def systemd_metadata(self, args: argparse.Namespace) -> int:
        print(json.dumps(RUNNING_SOFTWARE))
        return 0

    def systemd_rollback(self, args: argparse.Namespace) -> int:
        integration = SystemdIntegration()
        integration.check_home(args.home)
        print(json.dumps(integration.rollback(), indent=2))
        return 0

    def systemd_recover(self, args: argparse.Namespace) -> int:
        integration = SystemdIntegration()
        integration.check_home(args.home)
        print(json.dumps(integration.recover(), indent=2))
        return 0

    def start(self, argv: list[str] | None = None) -> int:
        # The framework's default startup uses parse_known_args and handles parser
        # errors as successful exits. Preserve the service's strict argument and
        # exit-code contract, with configuration and logging owned by the service.
        parser = self.root_command.parser
        parser.exit_on_error = True
        try:
            args = parser.parse_args(argv)
        except self.CustomHelpAction.HelpRequested:
            raise SystemExit(0) from None
        return self.run(args)

    def run(self, args: argparse.Namespace) -> int:
        try:
            return super().run(args)
        except (RuntimeError, ValueError, OSError, KeyError) as error:
            print(f"ERROR: {Redactor(*self._credentials).text(str(error))}", file=sys.stderr)
            return 1
        finally:
            self._credentials.clear()

    def initialize(self, args: argparse.Namespace) -> int:
        paths = Paths(args.home)
        identity = Identity(developer=args.developer or input("Machine GitHub username: "),
                            manager=args.manager or input("Manager GitHub username: "),
                            allow_unrestricted=args.allow_unrestricted)
        paths.prepare()
        with exclusive(paths.state / "worker.lock"):
            files = (paths.machine_token, paths.management_token, paths.registration_token, paths.identity)
            if any(path.exists() for path in files):
                raise ValueError(f"Service credentials already exist in {paths.config}; initialization will not replace them")
            token = prompt_token(args.token_stdin)
            self._credentials.append(token)
            authenticate(GitHub(token), identity.model_dump())
            try:
                private_write(paths.machine_token, token)
                private_write(paths.management_token, secrets.token_urlsafe(32))
                private_write(paths.registration_token, secrets.token_urlsafe(32))
                Store(paths.database)
                atomic_json(paths.identity, identity.model_dump())
            except BaseException:
                for path in files:
                    path.unlink(missing_ok=True)
                raise
        print(f"Initialized {paths.root}")
        print(f"Browser login: admin; password stored in {paths.management_token}")
        print(f"Registration credential stored separately in {paths.registration_token}")
        if not identity.allow_unrestricted:
            print("Issue execution is disabled until unrestricted Codex execution is explicitly enabled.")
        return 0

    def serve(self, args: argparse.Namespace) -> int:
        # Uvicorn is explicitly single process, with worker shutdown handled by lifespan.
        uvicorn.run(
            create_app(Paths(args.home)), host=args.host, port=args.port,
            workers=1, timeout_graceful_shutdown=7300, access_log=False,
        )
        return 0

    def verify(self, args: argparse.Namespace) -> int:
        identity = Identity(manager=args.manager, developer=args.developer)
        repo = validate_repo(args.repository)
        manager_token = prompt_token(args.token_stdin)
        self._credentials.append(manager_token)
        github = GitHub(manager_token)
        user = github.api("user")
        if user["login"].lower() != identity.manager.lower():
            raise ValueError("Trusted verification requires authentication as the configured manager")
        verify_repository(github, repo, identity.manager)
        print(f"{repo}: manager identity, branch protection and CODEOWNERS verified")
        if args.service_url is None:
            return 0
        parsed = urlsplit(args.service_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                or (parsed.scheme == "http" and not loopback(parsed.hostname))):
            raise ValueError("Use an HTTPS service URL or a loopback HTTP address through SSH forwarding")
        registration_token = getpass.getpass("Service registration credential: ").strip()
        self._credentials.append(registration_token)
        if not registration_token or registration_token == manager_token:
            raise ValueError("The registration credential must be separate from the manager token")
        try:
            response = requests.post(
                args.service_url.rstrip("/") + "/api/v1/repositories",
                json={"repository": repo, "manager": identity.manager, "developer": identity.developer},
                headers={"Authorization": "Bearer " + registration_token},
                timeout=30, allow_redirects=False,
            )
        except requests.RequestException:
            raise RuntimeError("Could not reach service registration API") from None
        if response.status_code != 202:
            raise RuntimeError(f"Service rejected repository registration (HTTP {response.status_code})")
        print(f"{repo}: inventory refresh requested; check the service repository page for machine access validation")
        return 0


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    return Application().start(argv)


if __name__ == "__main__":
    sys.exit(main())

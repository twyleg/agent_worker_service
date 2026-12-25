"""Installation, service startup and trusted repository verification."""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests
import uvicorn

from . import __version__
from .config import Identity, Paths
from .context import validate_repo
from .git_operations import atomic_json, exclusive
from .github_client import GitHub, prompt_token
from .protection import authenticate, verify_repository
from .redaction import Redactor
from .store import Store
from .web import create_app


def private_write(path: Path, content: str) -> None:
    with path.open("x") as stream:
        path.chmod(0o600)
        stream.write(content + "\n")


def initialize(args, paths: Paths):
    identity = Identity(developer=args.developer or input("Machine GitHub username: "),
                        manager=args.manager or input("Manager GitHub username: "),
                        allow_unrestricted=args.allow_unrestricted)
    paths.prepare()
    with exclusive(paths.state / "worker.lock"):
        files = (paths.machine_token, paths.management_token, paths.registration_token, paths.identity)
        if any(path.exists() for path in files):
            raise ValueError(f"Service credentials already exist in {paths.config}; initialization will not replace them")
        token = prompt_token(args.token_stdin)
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


def loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def verify(args):
    identity = Identity(manager=args.manager, developer=args.developer)
    repo = validate_repo(args.repository)
    manager_token = prompt_token(args.token_stdin)
    github = GitHub(manager_token)
    user = github.api("user")
    if user["login"].lower() != identity.manager.lower():
        raise ValueError("Trusted verification requires authentication as the configured manager")
    verify_repository(github, repo, identity.manager)
    print(f"{repo}: manager identity, branch protection and CODEOWNERS verified")
    if args.service_url is None:
        return
    parsed = urlsplit(args.service_url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("", "/")
            or (parsed.scheme == "http" and not loopback(parsed.hostname))):
        raise ValueError("Use an HTTPS service URL or a loopback HTTP address through SSH forwarding")
    registration_token = getpass.getpass("Service registration credential: ").strip()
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
    print(f"{repo}: registration queued; check the service repository page for machine access validation")


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="agent-worker-service")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--home", type=Path, help="Service data directory (default: XDG state directory)")
    actions = parser.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="Configure service-owned identities and credentials")
    init.add_argument("--developer")
    init.add_argument("--manager")
    init.add_argument("--token-stdin", action="store_true", help="Read machine token from standard input")
    init.add_argument("--allow-unrestricted", action="store_true", help="Allow issue Codex runs with unrestricted machine access")
    serve = actions.add_parser("serve", help="Start the API, browser UI and one worker")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    check = actions.add_parser("verify", help="Verify repository protection on a trusted machine")
    check.add_argument("repository")
    check.add_argument("--manager", required=True)
    check.add_argument("--developer", required=True)
    check.add_argument("--token-stdin", action="store_true", help="Read manager token from standard input")
    check.add_argument("--service-url", help="After verification, register through this authenticated API")
    args = parser.parse_args(argv)
    try:
        paths = Paths(args.home)
        if args.action == "init":
            initialize(args, paths)
        elif args.action == "verify":
            verify(args)
        elif args.action == "serve":
            # The registration credential and machine token remain service-owned.
            # Uvicorn is explicitly single process, with worker shutdown handled by lifespan.
            uvicorn.run(create_app(paths), host=args.host, port=args.port, workers=1, timeout_graceful_shutdown=7300, access_log=False)
        return 0
    except (RuntimeError, ValueError, OSError, KeyError) as error:
        print(f"ERROR: {Redactor().text(str(error))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

"""Git commands with isolated credentials and state directory locking."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

from .redaction import Redactor

def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, indent=2)
    temporary.replace(path)


def command(*args: str, cwd: Path | None = None, input: str | None = None, timeout: int = 120, credential_path: Path | None = None, redactor: Redactor | None = None) -> str:
    environment = None
    if args[0] == "git":
        # Reset inherited helpers, including an old gh helper. The helper emits
        # the token only through Git's credential pipe for github.com HTTPS.
        helper = "!" + shlex.join([sys.executable, str(Path(__file__).with_name("git_credential.py"))])
        environment = dict(
            os.environ,
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_0="credential.helper",
            GIT_CONFIG_VALUE_0="",
            GIT_CONFIG_KEY_1="credential.https://github.com.helper",
            GIT_CONFIG_VALUE_1=helper,
        )
        if credential_path is not None:
            environment.pop("AGENT_WORKER_SERVICE_GITHUB_TOKEN", None)
            environment["AGENT_WORKER_SERVICE_TOKEN_FILE"] = str(credential_path)
    result = subprocess.run(args, cwd=cwd, input=input, text=True, capture_output=True, timeout=timeout, env=environment)
    if result.returncode:
        raise RuntimeError((redactor or Redactor()).text(f"{args[0]} failed: {result.stderr.strip()}"))
    return result.stdout.strip()


@contextlib.contextmanager
def exclusive(path: Path, *, busy: str = "A worker already owns this state directory") -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(busy) from None
        yield



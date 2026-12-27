"""Default to a non-executing App Server in tests without an explicit fake."""

import os
from pathlib import Path

import pytest

from agent_worker_service import storage
from agent_worker_service.config import GIB


@pytest.fixture(autouse=True)
def ample_disk_space(monkeypatch: pytest.MonkeyPatch) -> None:
    def capacity(path: Path) -> storage.Filesystem:
        return storage.Filesystem(path.stat().st_dev, 20 * GIB, 10 * GIB, 10 * GIB)

    monkeypatch.setattr(storage, "filesystem", capacity)


@pytest.fixture(autouse=True)
def isolated_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "codex-guard"
    bin_dir.mkdir()
    executable = bin_dir / "codex"
    executable.write_text("""#!/usr/bin/env python3
import json
import sys
if sys.argv[1:] == ["--version"]:
    print("codex-cli 0.180.0")
    sys.exit(0)
assert sys.argv[1:] == ["app-server"]
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"userAgent": "test/0.180.0"}
    elif method == "model/list":
        result = {"data": []}
    elif method == "account/rateLimits/read":
        result = {}
    elif method == "account/read":
        result = {"account": None, "requiresOpenaiAuth": True}
    else:
        print(json.dumps({"id": request["id"], "error": {"code": -32600, "message": "Test did not configure a Codex execution server"}}), flush=True)
        continue
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
""")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

"""Bounded checkout snapshots captured while the job still owns its checkout."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import select
import stat
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from agent_worker_service.git_operations import atomic_json
from agent_worker_service.redaction import Redactor

LOGGER = logging.getLogger("agent_worker_service.workflow")
MAX_GIT_OUTPUT = 2 * 1024 * 1024
MAX_FILES = 100
MAX_DIFF = 8192
MAX_TOTAL_DIFF = 256 * 1024
SNAPSHOT_INTERVAL = 5.0


def git_output(
    cwd: Path,
    args: list[str],
    deadline: float,
    limit: int = MAX_GIT_OUTPUT,
    *,
    differences: bool = False,
) -> tuple[bytes, bool]:
    """Drain bounded Git output without invoking repository diff drivers."""
    with subprocess.Popen(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0"),
    ) as process:
        assert process.stdout is not None
        output = bytearray()
        try:
            while len(output) <= limit:
                remaining = deadline - time.monotonic()
                if (
                    remaining <= 0
                    or not select.select([process.stdout], [], [], remaining)[0]
                ):
                    raise subprocess.TimeoutExpired("git diff", 5)
                chunk = os.read(
                    process.stdout.fileno(), min(65536, limit + 1 - len(output))
                )
                if not chunk:
                    if process.wait(timeout=max(0.1, remaining)) not in (
                        (0, 1) if differences else (0,)
                    ):
                        raise RuntimeError("Git could not capture checkout changes")
                    return bytes(output), False
                output.extend(chunk)
            # Discard the incomplete final line before redacting any textual diff.
            return bytes(output[:limit]), True
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def decode(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def diff_details(raw: bytes, truncated: bool, redactor: Redactor) -> dict:
    if truncated:
        raw = raw.rsplit(b"\n", 1)[0] if b"\n" in raw else b""
    text = decode(raw)
    additions = deletions = 0
    in_hunk = False
    binary = False
    for line in text.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
        elif line.startswith(("Binary files ", "GIT binary patch")):
            binary = True
        elif in_hunk:
            additions += line.startswith("+")
            deletions += line.startswith("-")
    # Redact complete content before imposing the presentation limit.
    sanitized = redactor.text(text)
    return {
        "diff": sanitized[:MAX_DIFF],
        "additions": None if truncated or binary else additions,
        "deletions": None if truncated or binary else deletions,
        "truncated": truncated or len(sanitized) > MAX_DIFF,
        "binary": binary,
        "fingerprint": hashlib.sha256(raw).hexdigest() if not truncated else None,
    }


def patch_path(prefix: bytes, path: bytes) -> bytes:
    # Match Git's C-style quoting of control characters in patch headers.
    # core.quotePath=false leaves non-ASCII bytes untouched.
    escapes = {
        7: b"\\a",
        8: b"\\b",
        9: b"\\t",
        10: b"\\n",
        11: b"\\v",
        12: b"\\f",
        13: b"\\r",
        34: b'\\"',
        92: b"\\\\",
    }
    value = prefix + path
    quoted = bytearray()
    changed = False
    for character in value:
        escape = escapes.get(character)
        if escape is None and (character < 32 or character == 127):
            escape = f"\\{character:03o}".encode()
        if escape is None:
            quoted.append(character)
        else:
            quoted.extend(escape)
            changed = True
    return b'"' + bytes(quoted) + b'"' if changed else value


def tracked_changes(
    raw: bytes, truncated: bool, redactor: Redactor
) -> tuple[list[dict], int, bool]:
    if not raw:
        return [], 0, truncated
    header, separator, patch = raw.partition(b"\0\0")
    if not separator:
        return [], 0, True
    fields = header.split(b"\0")
    paths = {}
    index = 0
    while index < len(fields):
        status = fields[index].split()[-1][:1]
        old = fields[index + 1]
        index += 2
        path = old
        if status in (b"R", b"C"):
            path = fields[index]
            index += 1
        paths[path] = (status, old)
    # Match each raw record to its own patch header. A missing patch (e.g.
    # a conflict or a truncated capture) must not shift subsequent diffs.
    blocks = {}
    chunks = patch.split(b"\ndiff --git ") if patch else []
    for index, chunk in enumerate(chunks):
        block = b"diff --git " + chunk if index else chunk
        name = block.split(b"\n", 1)[0]
        blocks[name] = (block, truncated and index == len(chunks) - 1)
    files = []
    kinds = {b"A": "created", b"D": "deleted", b"R": "renamed", b"C": "created"}
    for path, (status, old) in list(paths.items())[:MAX_FILES]:
        name = b"diff --git " + patch_path(b"a/", old) + b" " + patch_path(b"b/", path)
        block, partial = blocks.get(name, (b"", True))
        details = diff_details(block, partial, redactor)
        files.append(
            {
                "path": redactor.text(decode(path)),
                "old_path": redactor.text(decode(old)) if status == b"R" else None,
                "kind": kinds.get(status, "modified"),
                **details,
            }
        )
    return files, len(paths), truncated or len(paths) > MAX_FILES


def untracked_change(
    cwd: Path, raw: bytes, deadline: float, redactor: Redactor
) -> dict:
    path = os.fsdecode(raw)
    file = cwd / path
    details = {
        "diff": "",
        "additions": None,
        "deletions": None,
        "truncated": True,
        "binary": False,
        "fingerprint": None,
    }
    try:
        # Git supplies these paths, never the Codex event stream. Skip special
        # files and symlinks, including symlinked parent directories.
        if file.parent.resolve().is_relative_to(cwd) and stat.S_ISREG(
            file.lstat().st_mode
        ):
            patch, truncated = git_output(
                cwd,
                [
                    "diff",
                    "--no-index",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--",
                    "/dev/null",
                    "./" + path,
                ],
                deadline,
                MAX_DIFF * 4,
                differences=True,
            )
            details = diff_details(patch, truncated, redactor)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return {
        "path": redactor.text(decode(raw)),
        "old_path": None,
        "kind": "created",
        **details,
    }


def checkout_changes(cwd: Path, head: str, redactor: Redactor) -> dict:
    deadline = time.monotonic() + 5
    raw, truncated = git_output(
        cwd,
        [
            "diff",
            "--raw",
            "-z",
            "--patch",
            "--find-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--submodule=short",
            head,
            "--",
        ],
        deadline,
    )
    files, count, partial = tracked_changes(raw, truncated, redactor)
    unknown, unknown_truncated = git_output(
        cwd, ["ls-files", "--others", "--exclude-standard", "-z"], deadline
    )
    paths = unknown.split(b"\0")[:-1]
    for path in paths[: max(0, MAX_FILES - len(files))]:
        files.append(untracked_change(cwd, path, deadline, redactor))
    count += len(paths)
    return {
        "files": files,
        "count": None if truncated or unknown_truncated else count,
        "truncated": partial or unknown_truncated or count > len(files),
    }


def changes_path(directory: Path, attempt: int) -> Path:
    return directory / f"activity-changes-{attempt}.json"


def read_snapshot(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def read_changes(directory: Path, attempt: int) -> dict | None:
    return read_snapshot(changes_path(directory, attempt))


def summary_path(directory: Path, attempt: int) -> Path:
    return directory / f"activity-change-summary-{attempt}.json"


def read_changes_summary(directory: Path, attempt: int) -> dict | None:
    return read_snapshot(summary_path(directory, attempt))


class ChangeCapture:
    """Coalesce change hints into asynchronous Git snapshots, then freeze the final view."""

    def __init__(
        self,
        cwd: Path,
        directory: Path,
        attempt: int,
        redactor: Redactor,
        changed: Callable[[], None],
    ) -> None:
        self.cwd = cwd
        self.directory = directory
        self.attempt = attempt
        self.redactor = redactor
        self.changed = changed
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.head: str | None = None
        self.baseline: dict[str, str | None] = {}
        self.baseline_known = False
        self.thread = threading.Thread(
            target=self.run, name=f"job-changes-{directory.name}", daemon=True
        )

    def start(self) -> None:
        try:
            head, truncated = git_output(
                self.cwd, ["rev-parse", "HEAD"], time.monotonic() + 5, 256
            )
            if not truncated:
                self.head = decode(head).strip()
                snapshot = checkout_changes(self.cwd, self.head, self.redactor)
                self.baseline = {
                    file["path"]: file["fingerprint"] for file in snapshot["files"]
                }
                self.baseline_known = not snapshot["truncated"]
                self.save(snapshot, final=False)
        except (
            OSError,
            RuntimeError,
            ValueError,
            IndexError,
            subprocess.TimeoutExpired,
        ) as error:
            LOGGER.debug(
                "Initial activity change snapshot unavailable: %s",
                self.redactor.text(str(error)),
            )
        try:
            self.thread.start()
        except RuntimeError as error:
            LOGGER.warning(
                "Live checkout snapshots unavailable: %s",
                self.redactor.text(str(error)),
            )

    def request(self) -> None:
        self.wake.set()

    def snapshot(self, *, final: bool) -> None:
        if not self.head:
            return
        try:
            self.save(checkout_changes(self.cwd, self.head, self.redactor), final=final)
        except (
            OSError,
            RuntimeError,
            ValueError,
            IndexError,
            subprocess.TimeoutExpired,
        ) as error:
            LOGGER.warning(
                "Activity change snapshot unavailable: %s",
                self.redactor.text(str(error)),
            )
            previous = read_changes(self.directory, self.attempt)
            if previous is not None and final:
                previous["snapshot_error"] = (
                    "Final checkout snapshot unavailable; showing last captured changes."
                )
                atomic_json(changes_path(self.directory, self.attempt), previous)
                atomic_json(
                    summary_path(self.directory, self.attempt),
                    {key: value for key, value in previous.items() if key != "files"},
                )
                self.changed()

    def save(self, snapshot: dict, *, final: bool) -> None:
        files = snapshot["files"]
        remaining = MAX_TOTAL_DIFF
        for file in files:
            prior = self.baseline.get(file["path"])
            fingerprint = file.pop("fingerprint")
            file["preexisting"] = file["path"] in self.baseline
            file["unchanged_since_start"] = prior is not None and prior == fingerprint
            if len(file["diff"]) > remaining:
                file["diff"] = file["diff"][:remaining]
                file["truncated"] = True
                snapshot["truncated"] = True
            remaining -= len(file["diff"])
        snapshot.update(
            attempt=self.attempt,
            recorded_at=time.time(),
            final=final,
            baseline_known=self.baseline_known,
            base_head=self.head,
            captured_count=len(files),
        )
        atomic_json(changes_path(self.directory, self.attempt), snapshot)
        atomic_json(
            summary_path(self.directory, self.attempt),
            {key: value for key, value in snapshot.items() if key != "files"},
        )
        self.changed()

    def run(self) -> None:
        while not self.stopping.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stopping.is_set():
                break
            self.snapshot(final=False)
            self.stopping.wait(SNAPSHOT_INTERVAL)

    def finish(self) -> None:
        self.stop()
        self.snapshot(final=True)

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        if self.thread.ident is not None:
            self.thread.join()

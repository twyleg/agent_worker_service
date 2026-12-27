"""Inspect and remove checkout trees without following directory links or mounts."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
RENAME_NOREPLACE = 1
STAGING_NAME = re.compile(r"\.aws-gc-[0-9a-f]{32}")


class UnsafeCheckout(ValueError):
    """The tree could not be identified or was changed during cleanup."""


def mount_id(fd: int) -> str:
    with open(f"/proc/self/fdinfo/{fd}") as info:
        mount = next((line.split()[1] for line in info if line.startswith("mnt_id:")), None)
    if mount is None:
        raise UnsafeCheckout("Cannot establish filesystem mount identity")
    return mount


def identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def restore_directory(source: int, destination: int, name: str) -> None:
    # POSIX rename can replace an empty destination directory. On Linux
    # renameat2 makes restoration safe even if a directory just appeared.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise UnsafeCheckout("Atomic restoration is unavailable; staged files were preserved")
    if rename(source, b"pending", destination, os.fsencode(name), RENAME_NOREPLACE):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), name)


@contextmanager
def directory(parent: int, name: str, mount: str) -> Iterator[int]:
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    try:
        if mount_id(fd) != mount:
            raise UnsafeCheckout("Directory crosses a filesystem mount")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def descendant(root: int, parts: tuple[str, ...], mount: str) -> Iterator[int]:
    with ExitStack() as stack:
        fd = root
        for part in parts:
            if part in ("", ".", "..") or "/" in part:
                raise UnsafeCheckout("Invalid checkout path")
            fd = stack.enter_context(directory(fd, part, mount))
        yield fd


@dataclass(frozen=True)
class Tree:
    identity: tuple[int, int]
    revision: str
    bytes: int
    activity: float
    nested_repository: bool
    git_placeholders: tuple[str, ...]


def measure(fd: int, mount: str, *, checkout: bool = False) -> Tree:
    """Summarize allocated blocks and detect edits across the detach operation."""
    digest = hashlib.sha256()
    root = os.fstat(fd)
    size = root.st_blocks * 512
    activity = max(root.st_mtime, root.st_ctime)
    nested = False
    seen = {identity(root)}
    git_placeholders = []

    def visit(parent: int, parts: tuple[str, ...]) -> None:
        nonlocal size, activity, nested
        names = sorted(os.listdir(parent))
        in_primary_metadata = checkout and parts and parts[0] == ".git"
        if not in_primary_metadata and {"HEAD", "objects", "refs"} <= set(names):
            # Bare repositories can also contain unpublished objects and refs.
            nested = (
                all(
                    stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
                    for name in ("objects", "refs")
                )
                or nested
            )
        for name in names:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            inode = identity(info)
            if inode not in seen:
                size += info.st_blocks * 512
                seen.add(inode)
            activity = max(activity, info.st_mtime, info.st_ctime)
            digest.update(os.fsencode(name) + b"\0")
            digest.update(
                f"{inode}:{info.st_mode}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}\n".encode()
            )
            inspect_git = name == ".git" and not in_primary_metadata and not (checkout and not parts)
            if stat.S_ISDIR(info.st_mode):
                with directory(parent, name, mount) as child:
                    if identity(os.fstat(child)) != inode:
                        raise UnsafeCheckout("Directory changed while scanning")
                    if inspect_git:
                        entries = set(os.listdir(child))
                        if entries & {
                            "HEAD",
                            "objects",
                            "refs",
                            "config",
                            "index",
                            "logs",
                            "packed-refs",
                            "commondir",
                        }:
                            nested = True
                        elif entries:
                            git_placeholders.append("/".join((*parts, name)))
                    visit(child, (*parts, name))
                digest.update(b"\0")
            elif stat.S_ISLNK(info.st_mode):
                if inspect_git:
                    nested = True
            elif stat.S_ISREG(info.st_mode):
                if inspect_git:
                    if info.st_size > 4096 or git_directory_pointer(parent, name):
                        nested = True
                    elif info.st_size:
                        git_placeholders.append("/".join((*parts, name)))
            else:
                raise UnsafeCheckout("Tree contains a special file")

    visit(fd, ())
    if os.fstat(fd).st_mtime_ns != root.st_mtime_ns:
        raise UnsafeCheckout("Directory changed while scanning")
    # Moving the root changes its ctime. Its inode and descendants still
    # identify the same tree after the rename.
    digest.update(f"{root.st_mode}:{root.st_mtime_ns}".encode())
    return Tree(
        identity(root),
        digest.hexdigest(),
        size,
        activity,
        nested,
        tuple(git_placeholders),
    )


def read_marker(fd: int, name: str, limit: int = 1024 * 1024) -> str:
    marker = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(marker, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise UnsafeCheckout("Cleanup marker is not a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise UnsafeCheckout("Cleanup marker exceeds the supported size")
    return data.decode("utf-8")


def git_directory_pointer(fd: int, name: str) -> bool:
    try:
        # Linked worktrees and submodules can hold their Git data elsewhere.
        return read_marker(fd, name, 4096).startswith("gitdir:")
    except UnicodeError:
        return False


class CheckoutRoot:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd = os.open(path, DIRECTORY)
        try:
            self.identity = identity(os.fstat(self.fd))
            self.mount = mount_id(self.fd)
        except BaseException:
            os.close(self.fd)
            raise

    def close(self) -> None:
        os.close(self.fd)

    def verify_root(self) -> None:
        if identity(self.path.lstat()) != self.identity:
            raise UnsafeCheckout("Checkout root moved during cleanup")

    def open(self, parts: tuple[str, ...]):
        return descendant(self.fd, parts, self.mount)

    def stage(self, parts: tuple[str, ...], tree: Tree) -> str:
        """Move a verified inode out of the workflow namespace in one rename."""
        self.verify_root()
        name = f".aws-gc-{uuid4().hex}"
        os.mkdir(name, mode=0o700, dir_fd=self.fd)
        try:
            with self.open((name,)) as staging, self.open(parts[:-1]) as parent:
                journal = json.dumps(
                    {
                        "original": parts,
                        "revision": tree.revision,
                        "identity": tree.identity,
                    }
                )
                marker = os.open(
                    "restore.json",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=staging,
                )
                with os.fdopen(marker, "w") as stream:
                    stream.write(journal)
                self.verify_root()
                target = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISDIR(target.st_mode) or identity(target) != tree.identity:
                    raise UnsafeCheckout("Cleanup target changed before removal")
                os.rename(parts[-1], "pending", src_dir_fd=parent, dst_dir_fd=staging)
        except (OSError, UnsafeCheckout):
            with self.open((name,)) as staging:
                if set(os.listdir(staging)) <= {"restore.json"}:
                    self.clear_stage(name, staging)
            raise
        return name

    def clear_stage(self, name: str, staging: int) -> None:
        try:
            os.unlink("restore.json", dir_fd=staging)
        except FileNotFoundError:
            pass
        os.rmdir(name, dir_fd=self.fd)

    def finish(
        self,
        name: str,
        parts: tuple[str, ...],
        tree: Tree,
        *,
        checkout: bool,
        validate: Callable[[], None] | None = None,
    ) -> None:
        with self.open((name,)) as staging:
            try:
                with directory(staging, "pending", self.mount) as fd:
                    moved = measure(fd, self.mount, checkout=checkout)
                if (moved.identity, moved.revision) != (tree.identity, tree.revision):
                    raise UnsafeCheckout("Cleanup target changed during removal")
                if validate is not None:
                    validate()
            except (OSError, UnsafeCheckout):
                # Never replace a directory that appeared at the original path.
                with self.open(parts[:-1]) as parent:
                    restore_directory(staging, parent, parts[-1])
                    self.clear_stage(name, staging)
                raise
            os.rename("pending", "ready", src_dir_fd=staging, dst_dir_fd=staging)
            self.purge(staging)
            self.clear_stage(name, staging)

    def purge(self, staging: int) -> None:
        self.verify_root()
        with directory(staging, "ready", self.mount) as fd:
            self.remove_contents(fd)
        os.rmdir("ready", dir_fd=staging)

    def remove_contents(self, fd: int) -> None:
        for name in os.listdir(fd):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                with directory(fd, name, self.mount) as child:
                    if identity(os.fstat(child)) != identity(info):
                        raise UnsafeCheckout("Cleanup directory changed")
                    self.remove_contents(child)
                if identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != identity(info):
                    raise UnsafeCheckout("Cleanup directory changed")
                os.rmdir(name, dir_fd=fd)
            elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                os.unlink(name, dir_fd=fd)
            else:
                raise UnsafeCheckout("Cleanup encountered a special file")

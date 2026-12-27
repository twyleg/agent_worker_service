"""Read-only Git and artifact checks for existing independent checkouts."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from agent_worker_service.checkout_files import (
    CheckoutRoot,
    Tree,
    UnsafeCheckout,
    directory,
    measure,
    read_marker,
)

CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55"
ARTIFACT_NAMES = {"venv", ".venv", ".tox", "node_modules", ".pytest_cache"}
SHA = re.compile(r"[0-9a-f]{40}")
ORIGIN = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\.git")
# Only accept the configuration produced by clone and the job workflow.
# In particular, Git must not run a checkout's filters, hooks or fsmonitor.
LOCAL_CONFIGURATION = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates)"
    r"|remote\.origin\.(url|fetch)|branch\..+\.(remote|merge)|user\.(name|email)"
)
GIT_OPERATION_FILES = {
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "REBASE_HEAD",
    "rebase-apply",
    "rebase-merge",
    "sequencer",
    "index.lock",
    "shallow",
    "commondir",
    "gitdir",
    "worktrees",
    "config.worktree",
    "config.lock",
}


@dataclass(frozen=True)
class Artifact:
    parts: tuple[str, ...]
    tree: Tree


class CheckoutGit:
    def __init__(self, fd: int, mount: str, scratch: Path) -> None:
        self.fd = fd
        self.prefix = f"/proc/self/fd/{fd}"
        with directory(fd, ".git", mount) as metadata:
            self.check_metadata(metadata, mount)
        self.origin = self.verify_config()
        self.scratch = scratch
        # The checkout's config can change after inspection. Use our own Git
        # directory configuration so read-only inspection cannot run its programs.
        (scratch / "config").write_text("[core]\nrepositoryformatversion = 0\nbare = false\n")
        for name in ("objects", "refs", "info"):
            (scratch / name).symlink_to(f"/proc/{os.getpid()}/fd/{fd}/.git/{name}", target_is_directory=True)
        for name in ("HEAD", "packed-refs"):
            try:
                with directory(fd, ".git", mount) as metadata:
                    payload = read_marker(metadata, name, 32 * 1024**2)
            except FileNotFoundError:
                if name == "HEAD":
                    raise
            else:
                (scratch / name).write_text(payload)

    def run(self, *args: str, configure: bool = True, revisions: set[str] | None = None) -> str:
        # Keep inherited Git settings and credentials out of these local reads.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_NO_LAZY_FETCH="1",
        )
        options: tuple[str, ...] = ()
        if configure:
            options = (
                f"--git-dir={self.scratch}",
                f"--work-tree={self.prefix}",
                "-c",
                "core.excludesFile=/dev/null",
            )
            env["GIT_INDEX_FILE"] = f"{self.prefix}/.git/index"
        result = subprocess.run(
            ["git", *options, *args],
            cwd=self.prefix,
            env=env,
            pass_fds=(self.fd,),
            capture_output=True,
            timeout=60,
            check=False,
            input=("".join(sha + "\n" for sha in sorted(revisions)).encode() if revisions else None),
        )
        if result.returncode:
            raise UnsafeCheckout(f"Git inspection failed ({args[0]})")
        return os.fsdecode(result.stdout)

    @staticmethod
    def check_metadata(fd: int, mount: str) -> None:
        names = set(os.listdir(fd))
        if names & GIT_OPERATION_FILES:
            raise UnsafeCheckout("Git operation in progress or unsupported repository layout")
        for parts in (("objects", "info"), ("info",)):
            parent = parts[0]
            with directory(fd, parent, mount) as opened:
                if len(parts) == 2:
                    with directory(opened, parts[1], mount) as info:
                        if {"alternates", "http-alternates"} & set(os.listdir(info)):
                            raise UnsafeCheckout("Git uses an external object store")
                elif "grafts" in os.listdir(opened):
                    raise UnsafeCheckout("Git uses rewritten commit ancestry")

        def verify(parent: int) -> None:
            for name in os.listdir(parent):
                mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    with directory(parent, name, mount) as child:
                        verify(child)
                elif not stat.S_ISREG(mode):
                    raise UnsafeCheckout("Git metadata contains a link or special file")

        verify(fd)

    def verify_config(self) -> str:
        values = {}
        entries = self.run(
            "config",
            "--file",
            f"{self.prefix}/.git/config",
            "--no-includes",
            "--null",
            "--list",
            configure=False,
        )
        for entry in entries.rstrip("\0").split("\0"):
            key, _, value = entry.partition("\n")
            if not LOCAL_CONFIGURATION.fullmatch(key) or key in values:
                raise UnsafeCheckout("Git has unrecognized local configuration")
            values[key] = value
        if values.get("core.bare") != "false" or values.get("core.repositoryformatversion") != "0":
            raise UnsafeCheckout("Git is not a supported independent clone")
        origin = ORIGIN.fullmatch(values.get("remote.origin.url", ""))
        if origin is None:
            raise UnsafeCheckout("Git origin is not a GitHub repository")
        return origin[1].lower()

    def tracked(self) -> set[str]:
        return set(self.run("ls-files", "-z").rstrip("\0").split("\0")) - {""}

    def ignored(self) -> set[str]:
        ignored = self.run(
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "-z",
        )
        return set(ignored.rstrip("\0").split("\0")) - {""}

    def complete_protection(self, ignored: set[str], artifacts: list[Artifact], *, branch: str) -> str | None:
        if self.run(
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=all",
        ):
            return "Working tree has uncommitted changes or untracked files"
        if any(entry.startswith("160000 ") for entry in self.run("ls-files", "--stage", "-z").split("\0")):
            return "Checkout contains Git submodules"
        if any(
            entry.startswith("S ") or entry[:1].islower()
            for entry in self.run("ls-files", "-v", "-z").split("\0")
        ):
            return "Git index hides local changes"
        if self.run("branch", "--show-current").strip() != branch:
            return "Checkout is on an unexpected branch"
        covered = {"/".join(artifact.parts) + "/" for artifact in artifacts}
        if ignored - covered:
            return "Checkout contains ignored files without a recognized cleanup rule"
        return None

    def commits_and_tags(self) -> tuple[set[str], dict[str, str]]:
        refs = self.run("for-each-ref", "--format=%(refname) %(objectname)").splitlines()
        tags = {}
        for ref in refs:
            name, sha = ref.split(" ", 1)
            if name.startswith("refs/tags/"):
                tags[name] = sha
            elif not name.startswith(("refs/heads/", "refs/remotes/origin/")):
                raise UnsafeCheckout("Checkout contains a stash or unrecognized Git reference")
        # A local commit can be unreachable from HEAD, including after a
        # reset, rebase or manual branch deletion.
        commits = set()
        objects = self.run(
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname) %(objecttype)",
        )
        for line in objects.splitlines():
            sha, kind = line.split(" ", 1)
            if kind == "commit":
                if not SHA.fullmatch(sha):
                    raise UnsafeCheckout("Git returned an unsupported commit identifier")
                commits.add(sha)
        return commits, tags

    def commit_tips(self, commits: set[str]) -> set[str]:
        if not commits:
            return set()
        parents = set()
        for line in self.run("rev-list", "--stdin", "--parents", revisions=commits).splitlines():
            parents.update(line.split()[1:])
        return commits - parents

    def locally_reachable(self, tips: set[str], commits: set[str]) -> set[str]:
        known = sorted(tips & commits)
        if not known:
            return set()
        # Git receives the tips through arguments in bounded batches to avoid
        # the kernel argument length limit for repositories with many branches.
        reachable: set[str] = set()
        for start in range(0, len(known), 256):
            reachable.update(self.run("rev-list", *known[start : start + 256]).splitlines())
        return reachable


def tox_temporary_files(fd: int, mount: str) -> bool:
    with directory(fd, ".tmp", mount) as temporary:
        entries = set(os.listdir(temporary))
        if not entries:
            return True
        if entries != {"package"}:
            return False
        with directory(temporary, "package", mount) as packages:
            for name in os.listdir(packages):
                if not name.isascii() or not name.isdecimal():
                    return False
                with directory(packages, name, mount) as package:
                    if any(not entry.endswith((".whl", ".tar.gz", ".zip")) for entry in os.listdir(package)):
                        return False
    return True


def recognized_artifact(fd: int, name: str, parent: str, tracked: set[str], mount: str) -> bool:
    names = set(os.listdir(fd))
    if name in {"venv", ".venv"}:
        # POSIX venv and virtualenv both write this marker and interpreter.
        # The allowlist keeps custom top-level files out of the removal set.
        if not names <= {
            "pyvenv.cfg",
            "bin",
            "include",
            "lib",
            "lib64",
            "share",
            ".gitignore",
            "CACHEDIR.TAG",
        }:
            return False
        config = read_marker(fd, "pyvenv.cfg", 65536)
        if not re.search(r"^home\s*=\s*\S", config, re.MULTILINE):
            return False
        with directory(fd, "bin", mount) as binary:
            interpreter = os.stat("python", dir_fd=binary, follow_symlinks=False)
        return stat.S_ISREG(interpreter.st_mode) or stat.S_ISLNK(interpreter.st_mode)
    if name == "node_modules":
        if (
            parent + "package.json" not in tracked
            or not {parent + "package-lock.json", parent + "npm-shrinkwrap.json"} & tracked
        ):
            return False
        lock = json.loads(read_marker(fd, ".package-lock.json", 32 * 1024**2))
        packages = lock.get("packages") if isinstance(lock, dict) else None
        if not isinstance(packages, dict) or lock.get("lockfileVersion") not in (2, 3):
            return False
        roots = {path.split("/")[1] for path in packages if path.startswith("node_modules/")}
        if not names <= roots | {".bin", ".package-lock.json"}:
            return False
        for scope in sorted(item for item in names if item.startswith("@")):
            with directory(fd, scope, mount) as scoped:
                if any(f"node_modules/{scope}/{package}" not in packages for package in os.listdir(scoped)):
                    return False
        return True
    if not read_marker(fd, "CACHEDIR.TAG", 4096).startswith(CACHE_TAG + "\n"):
        return False
    if name == ".pytest_cache":
        return names <= {"CACHEDIR.TAG", "README.md", ".gitignore", "v"}
    if not {parent + file for file in ("tox.ini", "tox.toml", "pyproject.toml", "setup.cfg")} & tracked:
        return False
    if ".tmp" in names and not tox_temporary_files(fd, mount):
        return False
    for environment in names - {"CACHEDIR.TAG", ".gitignore", ".lock", ".tmp"}:
        try:
            with directory(fd, environment, mount) as tox:
                files = set(os.listdir(tox))
                if re.fullmatch(r"\.pkg(?:-[A-Za-z0-9]+)?", environment) and files <= {"file.lock"}:
                    # tox can reserve a package environment before creating it.
                    continue
                details = json.loads(read_marker(tox, ".tox-info.json"))
                if not isinstance(details, dict) or (details.get("ToxEnv") or {}).get("name") != environment:
                    return False
                if "pyvenv.cfg" not in files:
                    return False
        except FileNotFoundError:
            return False
    return True


def find_artifacts(
    root: CheckoutRoot, checkout: tuple[str, ...], ignored: set[str], tracked: set[str]
) -> tuple[list[Artifact], list[str]]:
    artifacts = []
    diagnostics = []
    for path in sorted(ignored):
        if not path.endswith("/"):
            continue
        parts = tuple(path[:-1].split("/"))
        name = parts[-1]
        if (
            name not in ARTIFACT_NAMES
            or ".git" in parts
            or PurePosixPath(*parts).is_absolute()
            or any(item.startswith(path) for item in tracked)
        ):
            continue
        parent = path[: -len(name) - 1]
        try:
            with root.open(checkout + parts) as fd:
                if not recognized_artifact(fd, name, parent, tracked, root.mount):
                    diagnostics.append(f"{path} lacks recognized development artifact markers")
                    continue
                tree = measure(fd, root.mount)
                if tree.nested_repository:
                    diagnostics.append(f"{path} contains a nested Git repository")
                    continue
                artifacts.append(Artifact(parts, tree))
        except (OSError, UnsafeCheckout, ValueError) as error:
            diagnostics.append(f"{path} could not be verified ({type(error).__name__})")
    return artifacts, diagnostics


def artifact_policy(root: CheckoutRoot, checkout: tuple[str, ...], artifact: tuple[str, ...]) -> tuple:
    """Identify the index and ignore policy used to prove an artifact disposable."""

    def stamp(fd: int, name: str) -> tuple | None:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return (
            info.st_ino,
            info.st_dev,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    with root.open(checkout + (".git",)) as metadata:
        if stamp(metadata, "index.lock") is not None:
            raise UnsafeCheckout("Git index is being changed")
        index = stamp(metadata, "index")
        config = stamp(metadata, "config")
    with root.open(checkout + (".git", "info")) as info:
        excludes = stamp(info, "exclude")
    ignore_files = []
    for depth in range(len(artifact)):
        with root.open(checkout + artifact[:depth]) as ancestor:
            ignore_files.append(stamp(ancestor, ".gitignore"))
    return index, config, excludes, tuple(ignore_files)

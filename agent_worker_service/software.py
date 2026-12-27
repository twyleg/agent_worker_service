"""Management operations shared by Settings and the authenticated REST API."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Literal

import requests

from agent_worker_service.config import Paths
from agent_worker_service.managed_update import (
    Managed,
    UpdateError,
    lock,
    managed_directory,
    valid_sha,
)
from agent_worker_service.systemd import RUNNING_SOFTWARE

RefSource = Literal["tags", "branches"]
REF_ENDPOINT = "https://api.github.com/repos/twyleg/agent_worker_service"


def available_refs(source: RefSource) -> list[dict]:
    if source not in ("tags", "branches"):
        raise ValueError("Choose GitHub tags or branches")
    refs = []
    deadline = time.monotonic() + 40
    with requests.Session() as session:
        # Public upstream only. In particular, do not use netrc or the
        # application's machine-account GitHub client for these requests.
        session.trust_env = False
        for page in range(1, 101):
            if time.monotonic() >= deadline:
                raise UpdateError(
                    "GitHub ref listing exceeded its time budget; try again later"
                )
            try:
                response = session.get(
                    f"{REF_ENDPOINT}/{source}",
                    params={"per_page": 100, "page": page},
                    headers={"Accept": "application/vnd.github+json"},
                    timeout=(3, 5),
                    allow_redirects=False,
                )
            except requests.RequestException:
                raise UpdateError("Could not reach the public GitHub ref API") from None
            if response.status_code in (403, 429):
                raise UpdateError(
                    "GitHub denied or rate-limited the public ref request; try again later"
                )
            if response.status_code != 200:
                raise UpdateError(
                    f"GitHub ref request failed (HTTP {response.status_code})"
                )
            try:
                rows = response.json()
                if not isinstance(rows, list):
                    raise TypeError
                for row in rows:
                    name, sha = row["name"], row["commit"]["sha"]
                    if (
                        not isinstance(name, str)
                        or not name
                        or len(name) > 1024
                        or not name.isprintable()
                        or not valid_sha(sha)
                    ):
                        raise ValueError
                    refs.append({"ref": name, "sha": sha})
            except (ValueError, KeyError, TypeError):
                raise UpdateError("GitHub returned invalid ref data") from None
            # Use page numbers on the fixed endpoint instead of following
            # arbitrary URLs from response Link headers.
            if not response.links.get("next") and len(rows) < 100:
                return refs
    raise UpdateError("GitHub ref listing exceeded 100 pages")


class SoftwareUpdates:
    def __init__(self, paths: Paths, directory: Path | None = None):
        self.paths = paths
        self.directory = directory or managed_directory()

    def managed(self) -> Managed:
        if not (self.directory / "installation.json").is_file():
            raise UpdateError(
                "Install the systemd user integration from a suitable pipx installation to enable updates"
            )
        managed = Managed(self.directory)
        if managed.home != self.paths.root:
            raise UpdateError(
                "This service home differs from the managed systemd service"
            )
        return managed

    def status(self) -> dict:
        result = {
            "running": RUNNING_SOFTWARE,
            "available": False,
            "reason": "",
            "active": None,
            "previous": None,
            "transaction": {},
            "pending": False,
        }
        try:
            managed = self.managed()
            config = managed.config
            active = config["active"]
            previous = "b" if active == "a" else "a"
            for key, name in (("active", active), ("previous", previous)):
                slot = config["slots"].get(name)
                if (
                    slot
                    and slot.get("info")
                    and (key == "active" or slot.get("verified"))
                ):
                    result[key] = {
                        "slot": name,
                        "selection": slot.get("ownership"),
                        **slot["info"],
                    }
            active_info = result["active"]
            if active_info and all(
                active_info.get(key) == RUNNING_SOFTWARE.get(key)
                for key in ("commit", "prefix", "version")
            ):
                result["running"] = {
                    **RUNNING_SOFTWARE,
                    "ref": active_info.get("ref") or RUNNING_SOFTWARE.get("ref"),
                }
            result.update(transaction=managed.transaction, pending=managed.pending())
            if managed.pending():
                result["helper"] = managed.helper_state()
                result["reason"] = (
                    "An update is in progress or interrupted. Inspect systemd status and use systemd recover if the helper has stopped."
                )
            else:
                properties = managed.prerequisites()
                if properties.get("MainPID") != str(os.getpid()):
                    raise UpdateError("This process is not the managed systemd service")
                result["available"] = True
                try:
                    managed.check_space(staging=True)
                    result["install_available"] = True
                except (UpdateError, OSError) as error:
                    result["install_reason"] = str(error)
                if result["previous"]:
                    try:
                        managed.check_space(staging=False)
                        managed.check_identity(
                            managed.checked_slot(previous, managed.pipx_list())
                        )
                        result["rollback_available"] = True
                    except (UpdateError, OSError, ValueError, KeyError) as error:
                        result["rollback_reason"] = str(error)
        except (UpdateError, OSError, ValueError, KeyError) as error:
            result["reason"] = str(error)
        return result

    def install(self, source: RefSource, ref: str, sha: str, confirmed: bool) -> dict:
        if not confirmed or not valid_sha(sha):
            raise ValueError("Confirm the exact target commit before installing")
        with lock(self.directory / "operation.lock"):
            managed = self.managed()
            if managed.pending():
                raise UpdateError("An update is already active or interrupted")
            if {"ref": ref, "sha": sha} not in available_refs(source):
                raise ValueError(
                    "The selected ref no longer resolves to the confirmed commit. Refresh and confirm again."
                )
            return managed.begin(
                "install", {"source": source, "ref": ref, "sha": sha}, pid=os.getpid()
            )

    def rollback(self, selection: str, confirmed: bool) -> dict:
        if not confirmed:
            raise ValueError("Confirm the retained installation before restoring it")
        with lock(self.directory / "operation.lock"):
            managed = self.managed()
            if managed.pending():
                raise UpdateError("An update is already active or interrupted")
            previous = "b" if managed.config["active"] == "a" else "a"
            slot = managed.config["slots"].get(previous, {})
            if (
                not selection
                or slot.get("ownership") != selection
                or not slot.get("verified")
            ):
                raise ValueError(
                    "The retained installation has changed. Refresh and confirm again."
                )
            return managed.begin("rollback", pid=os.getpid())

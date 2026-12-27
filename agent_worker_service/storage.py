"""Filesystem capacity sampling and the execution disk-space safeguard."""

import logging
import os
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_worker_service.config import GIB, Paths, RuntimeSettings

LOGGER = logging.getLogger("agent_worker_service.workflow")
RECOVERY_SPACE = 64 * 1024**2


class DiskSpaceUnavailable(RuntimeError):
    """Execution can be retried after filesystem space has been restored."""


@dataclass(frozen=True)
class Filesystem:
    device: int
    total_bytes: int
    used_bytes: int
    available_bytes: int

    @property
    def utilization(self) -> float:
        return round(100 * self.used_bytes / self.total_bytes, 1) if self.total_bytes else 0


def filesystem(path: Path) -> Filesystem | None:
    try:
        device = path.stat().st_dev
        capacity = os.statvfs(path)
    except OSError:
        return None
    return Filesystem(
        device,
        capacity.f_blocks * capacity.f_frsize,
        (capacity.f_blocks - capacity.f_bfree) * capacity.f_frsize,
        capacity.f_bavail * capacity.f_frsize,
    )


@dataclass(frozen=True)
class DiskStatus:
    checkout: Filesystem | None
    state: Filesystem | None
    warning_bytes: int
    minimum_bytes: int

    @property
    def limiting(self) -> tuple[str, Filesystem | None]:
        if self.checkout is None:
            return ("Checkout filesystem", None)
        if self.state is None:
            return ("State filesystem", None)
        if self.state.available_bytes < self.checkout.available_bytes:
            return ("State filesystem", self.state)
        return ("Checkout filesystem", self.checkout)

    @property
    def level(self) -> str:
        _, disk = self.limiting
        if disk is None:
            return "unavailable"
        if disk.available_bytes < self.minimum_bytes:
            return "critical"
        if disk.available_bytes < self.warning_bytes:
            return "warning"
        return "normal"

    @property
    def execution_blocker(self) -> str | None:
        label, disk = self.limiting
        if disk is None:
            return f"Waiting for available disk space information ({label.lower()})"
        if self.level == "critical":
            return (
                f"Insufficient disk space for execution · {label}: "
                f"{disk.available_bytes / GIB:.2f} GiB available, {self.minimum_bytes / GIB:g} GiB required"
            )
        return None

    @property
    def recovery_available(self) -> bool:
        _, disk = self.limiting
        return disk is not None and disk.available_bytes >= min(self.minimum_bytes, RECOVERY_SPACE)

    def view(self) -> dict:
        return {
            "checkout": self.capacity(self.checkout),
            "state": self.capacity(self.state) if self.state != self.checkout else None,
            "state_separate": self.state is None
            or self.checkout is None
            or self.state.device != self.checkout.device,
            "level": self.level,
            "limiting_filesystem": self.limiting[0],
            "execution_blocker": self.execution_blocker,
            "warning_bytes": self.warning_bytes,
            "minimum_bytes": self.minimum_bytes,
        }

    @staticmethod
    def capacity(disk: Filesystem | None) -> dict | None:
        return dict(asdict(disk), utilization=disk.utilization) if disk else None


class DiskMonitor:
    def __init__(self, paths: Paths, changed: Callable[[bool], None]) -> None:
        self.paths = paths
        self.changed = changed
        self.lock = threading.Lock()
        self.status = DiskStatus(None, None, 5 * GIB, 2 * GIB)

    def sample(self, settings: RuntimeSettings) -> DiskStatus:
        with self.lock:
            checkout = filesystem(self.paths.checkouts)
            try:
                same_disk = checkout and self.paths.state.stat().st_dev == checkout.device
            except OSError:
                same_disk = False
            state = checkout if same_disk else filesystem(self.paths.state)
            current = DiskStatus(
                checkout,
                state,
                int(settings.low_disk_warning_gib * GIB),
                int(settings.minimum_free_space_gib * GIB),
            )
            previous = self.status
            self.status = current
        if current.level != previous.level:
            LOGGER.info(
                "Disk threshold changed %s -> %s (%s)",
                previous.level,
                current.level,
                current.execution_blocker or current.limiting[0],
            )
        if current != previous:
            # Notify jobs only for threshold transitions, including a change
            # in whether a saved result can be recovered.
            self.changed(
                (current.level, current.recovery_available, current.minimum_bytes)
                != (previous.level, previous.recovery_available, previous.minimum_bytes)
            )
        return current

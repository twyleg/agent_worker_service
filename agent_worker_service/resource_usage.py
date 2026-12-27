"""Read Linux system usage for the management dashboard."""

from dataclasses import dataclass
from pathlib import Path
from shutil import disk_usage
from time import sleep


@dataclass(frozen=True)
class CapacityUsage:
    used_bytes: int
    total_bytes: int


@dataclass(frozen=True)
class ResourceUsage:
    cpu_percent: float | None
    memory: CapacityUsage | None
    swap: CapacityUsage | None
    disk: CapacityUsage | None


def _cpu_times() -> tuple[int, int]:
    with Path("/proc/stat").open() as counters:
        label, *fields = counters.readline().split()
    if label != "cpu" or len(fields) < 8:
        raise ValueError("Missing aggregate CPU counters")
    # Guest time is already counted in user and nice time.
    times = [int(field) for field in fields[:8]]
    idle = times[3] + times[4]
    return sum(times) - idle, idle


def _cpu_percent() -> float | None:
    try:
        busy_before, idle_before = _cpu_times()
        # A short sample also gives the first dashboard request a usable reading.
        sleep(0.2)
        busy_after, idle_after = _cpu_times()
    except (OSError, ValueError):
        return None
    busy = busy_after - busy_before
    idle = idle_after - idle_before
    total = busy + idle
    if busy < 0 or idle < 0 or total == 0:
        return None
    return round(100 * busy / total, 1)


def _memory_counters() -> dict[str, int]:
    keys = {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}
    counters: dict[str, int] = {}
    try:
        lines = Path("/proc/meminfo").read_text().splitlines()
    except (OSError, UnicodeError):
        return counters
    for line in lines:
        key, _, value = line.partition(":")
        if key not in keys:
            continue
        fields = value.split()
        if (
            len(fields) == 2
            and fields[1] == "kB"
            and fields[0].isascii()
            and fields[0].isdigit()
        ):
            counters[key] = int(fields[0]) * 1024
    return counters


def _capacity(total: int | None, available: int | None) -> CapacityUsage | None:
    if total is None or available is None or not 0 <= available <= total:
        return None
    return CapacityUsage(used_bytes=total - available, total_bytes=total)


def _disk_usage(path: Path) -> CapacityUsage | None:
    try:
        disk = disk_usage(path)
    except OSError:
        return None
    return CapacityUsage(used_bytes=disk.used, total_bytes=disk.total)


def read_resource_usage(service_root: Path) -> ResourceUsage:
    cpu_percent = _cpu_percent()
    memory = _memory_counters()
    return ResourceUsage(
        cpu_percent=cpu_percent,
        memory=_capacity(memory.get("MemTotal"), memory.get("MemAvailable")),
        swap=_capacity(memory.get("SwapTotal"), memory.get("SwapFree")),
        disk=_disk_usage(service_root),
    )

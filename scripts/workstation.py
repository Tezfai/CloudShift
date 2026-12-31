"""Aggregate CPU and RAM on a native Linux host or Windows running Docker Desktop."""

import ctypes
import os
import platform
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

from pydantic import TypeAdapter

from cloudshift.inventory import digest
from cloudshift.safety import Blocked
from cloudshift.workstation import READY_MEMORY_LIMIT, STEP_SECONDS, Reading, Usage, usage

PREFLIGHT_SECONDS = 20
SETUP_CHECKS = 9


class _Memory(ctypes.Structure):
    # MEMORYSTATUSEX contains two DWORDs followed by seven DWORDLONGs.
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("load", ctypes.c_uint32),
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("unused", ctypes.c_uint64 * 5),
    ]


def system() -> str:
    if sys.platform == "linux":
        if "microsoft" in platform.release().lower() or "WSL_INTEROP" in os.environ:
            raise Blocked("use_windows_host_or_native_linux")
        return "linux"
    if sys.platform == "win32":
        return "windows"
    raise Blocked("unsupported_benchmark_host")


def identity() -> str:
    """Local matching hint only. Do not persist machine names or machine IDs."""
    return digest(
        [system(), platform.node(), platform.release(), platform.machine(), os.cpu_count()]
    )


def linux_reading(stat: str, meminfo: str) -> Reading:
    try:
        name, *fields = stat.splitlines()[0].split()
        ticks = [int(field) for field in fields[:8]]
        memory = {
            line.split(":")[0]: int(line.split()[1])
            for line in meminfo.splitlines()
            if line.startswith(("MemTotal:", "MemAvailable:")) and line.endswith(" kB")
        }
        total, available = memory["MemTotal"], memory["MemAvailable"]
        if (
            name != "cpu"
            or len(ticks) != 8
            or min(ticks) < 0
            or not 0 <= available <= total
            or total == 0
        ):
            raise ValueError
    except (ValueError, IndexError, KeyError):
        raise Blocked("linux_counters_unavailable") from None
    # Exclude guest time already counted in user/nice. Count I/O wait as busy,
    # matching the existing Docker worker pressure check.
    return Reading(
        at=datetime.now(UTC),
        total_ticks=sum(ticks),
        idle_ticks=ticks[3],
        memory_fraction=(total - available) / total,
    )


def read() -> Reading:
    if system() == "linux":
        return linux_reading(Path("/proc/stat").read_text(), Path("/proc/meminfo").read_text())
    if sys.platform != "win32":
        raise Blocked("windows_required")
    # GetSystemTimes covers only one processor group on larger machines.
    if not 1 <= (os.cpu_count() or 0) <= 64:
        raise Blocked("unsupported_windows_cpu_count")
    api = ctypes.windll.kernel32
    idle, kernel, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
    memory = _Memory()
    memory.length = ctypes.sizeof(memory)
    if (
        not api.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        or not api.GlobalMemoryStatusEx(ctypes.byref(memory))
        or memory.total == 0
        or memory.available > memory.total
    ):
        raise Blocked("windows_counters_unavailable")
    # Kernel time already includes idle time. Deltas are computed on replay.
    return Reading(
        at=datetime.now(UTC),
        total_ticks=kernel.value + user.value,
        idle_ticks=idle.value,
        memory_fraction=(memory.total - memory.available) / memory.total,
    )


def collect(start: float, seconds: int, stop: Event) -> tuple[Reading, ...]:
    samples = []
    for offset in range(0, seconds + 1, STEP_SECONDS):
        if stop.wait(max(0, start + offset - time.time())):
            break
        samples.append(read())
    return tuple(samples)


@contextmanager
def monitor(enabled: bool, start: int, seconds: int) -> Iterator[list[Reading]]:
    """Schedule absolute sample times alongside k6, cancelling promptly on failure."""
    samples: list[Reading] = []
    if not enabled:
        yield samples
        return
    stop = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(collect, start, seconds, stop)
        try:
            yield samples
        finally:
            stop.set()
        samples.extend(task.result())


def check_planning_window(
    samples: tuple[Reading, ...], start: int, seconds: int, path: Path
) -> None:
    """Check the loaded host before preparing a short-lived review. Never select another window."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(TypeAdapter(tuple[Reading, ...]).dump_json(samples))
    result = usage(samples, datetime.fromtimestamp(start, UTC), seconds, system=system())
    print(
        f"{system().title()} under planning load, peak CPU {result.peak_cpu_fraction:.1%}, "
        f"RAM {samples[0].memory_fraction:.2%} to {samples[-1].memory_fraction:.2%}, "
        f"peak {result.peak_memory_fraction:.2%}. Host record {path.name}",
        flush=True,
    )
    if result.saturated:
        raise Blocked(f"{system()}_host_pressure")
    if result.peak_memory_fraction >= READY_MEMORY_LIMIT:
        raise Blocked("insufficient_host_reserve")


def _sample_host() -> Usage:
    start = time.time()
    samples = collect(start, PREFLIGHT_SECONDS, Event())
    result = usage(samples, datetime.fromtimestamp(start, UTC), PREFLIGHT_SECONDS, system=system())
    print(
        f"{system().title()} CPU average {result.mean_cpu_fraction:.1%}, "
        f"peak {result.peak_cpu_fraction:.1%}, RAM peak {result.peak_memory_fraction:.2%}",
        flush=True,
    )
    return result


def preflight(*, after_setup: bool = False, diagnostic_smoke: bool = False) -> Usage:
    """Allow transient startup pressure to settle before planning or issuing a review."""
    checks = SETUP_CHECKS if after_setup else 1
    print(
        f"Checking {system().title()} activity for up to {checks * PREFLIGHT_SECONDS} seconds...",
        flush=True,
    )
    for attempt in range(checks):
        result = _sample_host()
        if not result.saturated and (
            diagnostic_smoke or result.peak_memory_fraction < READY_MEMORY_LIMIT
        ):
            break
        if attempt + 1 < checks:
            print("Waiting for cluster startup load to settle...", flush=True)
    if result.saturated:
        raise Blocked(f"{system()}_host_pressure")
    if result.peak_memory_fraction >= READY_MEMORY_LIMIT:
        if not diagnostic_smoke:
            raise Blocked("insufficient_host_reserve")
        print(
            "Diagnostic smoke only. Insufficient RAM reserve prevents a passing result.",
            flush=True,
        )
    if result.mean_cpu_fraction >= 0.20:
        print("Background CPU load is elevated.", flush=True)
    return result


if __name__ == "__main__":
    try:
        preflight()
    except (Blocked, ValueError) as exc:
        raise SystemExit(f"Host check stopped ({exc})") from None

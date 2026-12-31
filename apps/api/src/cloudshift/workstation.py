"""Replayable workstation readings, separate from the worker endpoint counters."""

from datetime import datetime
from itertools import pairwise
from typing import Annotated

from pydantic import AwareDatetime, Field, StrictInt

from cloudshift.inventory import Record

STEP_SECONDS = 5
CPU_LIMIT = 0.90
MEMORY_LIMIT = 0.95
READY_MEMORY_LIMIT = 0.90
Fraction = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]


class Reading(Record):
    at: AwareDatetime
    total_ticks: StrictInt = Field(ge=0)
    idle_ticks: StrictInt = Field(ge=0)
    memory_fraction: Fraction


class Usage(Record):
    mean_cpu_fraction: Fraction
    peak_cpu_fraction: Fraction
    peak_memory_fraction: Fraction

    @property
    def saturated(self) -> bool:
        return self.peak_cpu_fraction >= CPU_LIMIT or self.peak_memory_fraction >= MEMORY_LIMIT


def usage(
    samples: tuple[Reading, ...], start: datetime, seconds: int, *, system: str = "windows"
) -> Usage:
    """Require both endpoints and every intervening five-second boundary."""
    if (
        seconds < STEP_SECONDS
        or seconds % STEP_SECONDS
        or len(samples) != seconds // STEP_SECONDS + 1
        or any(
            abs((sample.at - start).total_seconds() - i * STEP_SECONDS) > 1
            for i, sample in enumerate(samples)
        )
    ):
        raise ValueError(f"incomplete_{system}_samples")
    cpu = []
    for before, after in pairwise(samples):
        elapsed = after.total_ticks - before.total_ticks
        idle = after.idle_ticks - before.idle_ticks
        if elapsed <= 0 or not 0 <= idle <= elapsed or before.idle_ticks > before.total_ticks:
            raise ValueError(f"invalid_{system}_counters")
        cpu.append((elapsed - idle) / elapsed)
    total = samples[-1].total_ticks - samples[0].total_ticks
    idle_total = samples[-1].idle_ticks - samples[0].idle_ticks
    return Usage(
        mean_cpu_fraction=(total - idle_total) / total,
        peak_cpu_fraction=max(cpu),
        peak_memory_fraction=max(sample.memory_fraction for sample in samples),
    )

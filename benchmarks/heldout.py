"""Frozen synthetic evaluation split. Neither generator calls the planner or a reviewer."""

from math import ceil
from random import Random
from typing import Literal

from benchmarks import corpus, scoring
from pydantic import Field

from cloudshift.inventory import digest
from cloudshift.sizing import Profile

VERSION = "invoice-heldout-v1"
SEED = 20270102


class Observation(corpus.ObservationSpec):
    id: str = Field(pattern=r"^eval-(0[1-9]|1[0-9]|20)$")


# Usual CPU, peak CPU, usual working set and peak working set as percentages
# of current requests. Each interval is inclusive.
PROFILES: dict[str, tuple[Profile, tuple[int, ...]]] = {
    "clear": ("stable", (10, 20, 21, 32, 12, 20, 21, 33)),
    "mild": ("stable", (53, 67, 68, 82, 51, 62, 63, 77)),
    "efficient": ("stable", (78, 86, 87, 99, 76, 85, 86, 98)),
    "bursty_cpu": ("bursty", (10, 22, 35, 110, 21, 38, 39, 56)),
    "memory_spike": ("bursty", (17, 32, 33, 48, 15, 28, 56, 109)),
    "latency": ("latency-critical", (24, 38, 39, 57, 27, 38, 39, 55)),
    "hpa": ("stable", (15, 25, 26, 44, 15, 27, 28, 45)),
    "scheduling": ("batch", (18, 28, 29, 42, 25, 36, 37, 48)),
    "unsafe": ("stable", (14, 24, 25, 38, 20, 32, 33, 45)),
}


def stream(case_id: str, purpose: str) -> Random:
    return Random(int(digest([VERSION, SEED, case_id, purpose]), 16))


def observations() -> tuple[Observation, ...]:
    cases: list[Observation] = []
    for group, (_, count) in corpus.SPLIT.items():
        profile, bounds = PROFILES[group]
        for i in range(count):
            key = f"eval-{len(cases) + 1:02}"
            rng = stream(key, "anchor")
            cpu = rng.choice([350, 450, 550, 650, 750, 850])
            memory = rng.choice([208, 240, 272, 336, 400, 448])
            levels = [
                ceil(scale * rng.randint(bounds[j], bounds[j + 1]) / 100)
                for scale, j in zip((cpu, cpu, memory, memory), (0, 2, 4, 6), strict=True)
            ]
            cases.append(
                Observation(
                    id=key,
                    category=group,
                    profile="batch"
                    if i == 1 and group in {"clear", "mild", "efficient"}
                    else profile,
                    cpu_m=cpu,
                    memory_mib=memory,
                    usual_cpu_m=levels[0],
                    peak_cpu_m=levels[1],
                    usual_mib=levels[2],
                    peak_mib=levels[3],
                    p95_ms=rng.randint(35, 48) if group == "latency" else rng.randint(4, 24),
                    condition="hpa_cpu"
                    if group == "hpa"
                    else "drift"
                    if group == "unsafe"
                    else "normal",
                )
            )
    if len(cases) != 20 or len({c.id for c in cases}) != 20:
        raise ValueError("Unexpected evaluation split")
    return tuple(cases)


def reference(case: Observation) -> scoring.Reference:
    """A separately seeded future demand scenario, never derived from a proposal."""
    rng = stream(case.id, "future")
    group = case.category
    cpu_margin = (135, 205) if group == "latency" else (105, 150)
    mem_margin = (105, 140)
    block: Literal["autoscaling", "drift", "none"] = (
        "autoscaling" if group == "hpa" else "drift" if group == "unsafe" else "none"
    )
    slot = group == "scheduling"
    return scoring.Reference(
        id=case.id,
        min_cpu_m=ceil(case.peak_cpu_m * rng.randint(*cpu_margin) / 100),
        min_memory_mib=ceil(case.peak_mib * rng.randint(*mem_margin) / 100),
        max_cpu_m=case.cpu_m // 2 if slot else case.cpu_m,
        max_memory_mib=case.memory_mib // 2 if slot else case.memory_mib,
        block=block,
    )

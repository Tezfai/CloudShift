"""One synthetic week per development workload, kept separate from live telemetry."""

from datetime import datetime, timedelta
from math import ceil
from random import Random
from statistics import median
from typing import Literal, Self

from benchmarks import corpus
from pydantic import AwareDatetime, Field, NonNegativeInt, PositiveInt, model_validator

from cloudshift.agent_evidence import Evidence, Fact, project
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review
from cloudshift.sizing import MIB, Requests

VERSION = "synthetic-week-v1"
HOURS = 7 * 24
MINUTES = HOURS * 60


class Hour(Record):
    start: AwareDatetime
    workload: Digest
    cpu_m: tuple[NonNegativeInt, ...] = Field(min_length=60, max_length=60)
    memory_mib: tuple[PositiveInt, ...] = Field(min_length=60, max_length=60)
    min_rps: PositiveInt
    max_rps: PositiveInt
    worst_p95_ms: PositiveInt
    worst_p99_ms: PositiveInt
    max_throttle_bp: NonNegativeInt = Field(le=10000)
    demand_over_memory_limit: NonNegativeInt = Field(le=60)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.min_rps > self.max_rps or self.worst_p95_ms > self.worst_p99_ms:
            raise ValueError("Invalid service measurements")
        return self


class Week(Record):
    source: Literal["synthetic-week-v1"] = "synthetic-week-v1"
    hours: tuple[Hour, ...] = Field(min_length=HOURS, max_length=HOURS)

    def check(self, plan: Review) -> None:
        plan.verify(plan.workload.scan_id)
        expected = binding(plan)
        end = plan.evidence.observation.window_start
        for i, hour in enumerate(self.hours):
            if hour.workload != expected or hour.start != end - timedelta(hours=HOURS - i):
                raise ValueError("Wrong workload, coverage gap or overlapping window")

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump(mode="json"))


def binding(plan: Review) -> str:
    w = plan.workload
    return digest(
        [
            w.cluster_id.hex,
            w.deployment_uid.hex,
            w.manifest_digest,
            w.resource_version,
            plan.evidence.observation.workload.image_id,
            plan.evidence.evidence_id,
        ]
    )


class Demand(Record):
    """Only observable inputs. No case labels, future bounds, or proposed amounts."""

    cpu_m: PositiveInt
    cpu_peak_m: PositiveInt
    cpu_limit_m: PositiveInt
    memory_mib: PositiveInt
    memory_peak_mib: PositiveInt
    memory_limit_mib: PositiveInt
    rps: PositiveInt
    p95_ms: PositiveInt
    p99_ms: PositiveInt


def demand(plan: Review) -> Demand:
    obs = plan.evidence.observation
    usage = obs.usage
    limits = plan.workload.details.containers[0].limits
    if not usage or not limits.cpu_millicores or not limits.memory_bytes:
        raise ValueError("Incomplete baseline")

    def measurement(key: str) -> float:
        value = obs.measurements[key].value
        if value is None:
            raise ValueError("Missing baseline measurement")
        return value

    return Demand(
        cpu_m=round(median(usage.cpu_millicores)),
        cpu_peak_m=round(max(usage.cpu_millicores)),
        cpu_limit_m=limits.cpu_millicores,
        memory_mib=round(median(usage.memory_bytes) / MIB),
        memory_peak_mib=round(max(usage.memory_bytes) / MIB),
        memory_limit_mib=limits.memory_bytes // MIB,
        rps=round(measurement("throughput")),
        p95_ms=round(measurement("latency_p95") * 1000),
        p99_ms=round(measurement("latency_p99") * 1000),
    )


def _hour(start: datetime, source: Digest, d: Demand, rng: Random) -> Hour:
    # Daily traffic cycle, subdued weekends and one weekly demand surge.
    factor = (65, 80, 100, 120, 110, 85)[start.hour // 4]
    if start.weekday() >= 5:
        factor = factor * 80 // 100
    if start.weekday() == 2 and 12 <= start.hour < 14:
        factor = 150
    cpu = []
    memory = []
    traffic = []
    tail = 0
    throttle = 0
    over_limit = 0
    cpu_spike = rng.randrange(240)
    memory_spike = rng.randrange(360)
    for minute in range(60):
        load = factor + rng.randint(-10, 10)
        traffic.append(max(1, round(d.rps * load / 100)))
        cpu_base = d.cpu_peak_m if cpu_spike == minute else d.cpu_m
        mem_base = d.memory_peak_mib if memory_spike == minute else d.memory_mib
        wanted_cpu = max(1, round(cpu_base * load / 100))
        wanted_mem = max(1, round(mem_base * (300 + load + rng.randint(-8, 8)) / 400))
        cpu.append(min(wanted_cpu, d.cpu_limit_m))
        memory.append(min(wanted_mem, d.memory_limit_mib))
        over_limit += int(wanted_mem > d.memory_limit_mib)
        # Illustrative saturation proxy, not a measurement of throttled CFS periods.
        throttle = max(throttle, max(0, wanted_cpu - d.cpu_limit_m) * 10000 // wanted_cpu)
        tail = max(tail, 100 + max(0, load - 100) * 2)
    return Hour(
        start=start,
        workload=source,
        cpu_m=tuple(cpu),
        memory_mib=tuple(memory),
        min_rps=min(traffic),
        max_rps=max(traffic),
        worst_p95_ms=ceil(d.p95_ms * tail / 100),
        worst_p99_ms=ceil(d.p99_ms * tail / 100),
        max_throttle_bp=throttle,
        demand_over_memory_limit=over_limit,
    )


def generate(plan: Review) -> Week:
    plan.verify(plan.workload.scan_id)
    if plan.decision.candidate is None:
        raise ValueError("Cannot add history to a held case")
    source = binding(plan)
    rng = Random(int(digest([VERSION, corpus.SEED, source]), 16))
    d = demand(plan)
    start = plan.evidence.observation.window_start - timedelta(hours=HOURS)
    return Week(
        hours=tuple(_hour(start + timedelta(hours=i), source, d, rng) for i in range(HOURS))
    )


class Exposure(Record):
    p95: int
    p99: int
    peak: int
    minutes_above: int
    days_above: int
    longest_run: int

    def describe(self, unit: str) -> str:
        return (
            f"Week p95/p99/peak {self.p95}/{self.p99}/{self.peak} {unit}. "
            f"Above proposal {self.minutes_above}/{MINUTES} min on {self.days_above}/7 days, "
            f"longest run {self.longest_run} min."
        )


def exposure(samples: list[int], threshold: int) -> Exposure:
    if len(samples) != MINUTES:
        raise ValueError("Expected a complete week")
    current = longest = above = 0
    days = set()
    for i, value in enumerate(samples):
        if value > threshold:
            current += 1
            above += 1
            days.add(i // 1440)
            longest = max(longest, current)
        else:
            current = 0
    ordered = sorted(samples)
    return Exposure(
        p95=ordered[ceil(MINUTES * 0.95) - 1],
        p99=ordered[ceil(MINUTES * 0.99) - 1],
        peak=ordered[-1],
        minutes_above=above,
        days_above=len(days),
        longest_run=longest,
    )


class Context(Record):
    history_id: Digest
    evidence: Evidence
    cpu: Exposure
    memory: Exposure


def contextualize(plan: Review, week: Week) -> Context:
    week.check(plan)
    original = project(plan)
    candidate = plan.decision.candidate
    if not original or not candidate:
        raise ValueError("Cannot override a hold")
    hours = week.hours
    target: Requests = candidate.proposed
    cpu = exposure([v for h in hours for v in h.cpu_m], target.cpu_millicores)
    memory = exposure([v for h in hours for v in h.memory_mib], target.memory_bytes // MIB)
    # Keep the same citation vocabulary and all original anchor-window facts.
    history = {
        "window": (
            "Synthetic sensitivity study. 168 contiguous baseline hours, 10080/10080 "
            "minute samples before the 120s anchor. Generated from anchor parameters with "
            "load cycles and bursts, not independent measurements. Demand beyond this is unknown."
        ),
        "cpu": cpu.describe("m"),
        "memory": memory.describe("MiB"),
        "load": (
            f"Modeled week {min(h.min_rps for h in hours)}-{max(h.max_rps for h in hours)} "
            f"req/s. Worst minute p95/p99 {max(h.worst_p95_ms for h in hours)}/"
            f"{max(h.worst_p99_ms for h in hours)} ms."
        ),
        "health": (
            f"Modeled CPU demand unmet at limit, worst minute "
            f"{max(h.max_throttle_bp for h in hours) / 100:.2f}%. Memory demand above "
            f"limit for {sum(h.demand_over_memory_limit for h in hours)} min. "
            "No historical CFS, error or restart measurements."
        ),
        "change": "Demand above a request indicates exposure, not an observed service failure.",
    }
    facts = tuple(
        Fact(
            ref=f.ref,
            observation=history["window"]
            if f.ref == "window"
            else ("Anchor window. " if f.ref in ("cpu", "memory", "load", "health") else "")
            + f.observation
            + (" " + history[f.ref] if f.ref in history else ""),
        )
        for f in original.facts
    )
    return Context(
        history_id=week.fingerprint, evidence=Evidence(facts=facts), cpu=cpu, memory=memory
    )

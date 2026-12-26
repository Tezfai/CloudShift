"""Deterministic request sizing for a single observed application container."""

from decimal import ROUND_CEILING, Decimal
from math import ceil
from typing import Literal

from pydantic import NonNegativeInt, PositiveInt

from cloudshift.evidence import UsageSamples
from cloudshift.inventory import Autoscaler, Record
from cloudshift.pricing import Charges, RateCard, price

MIB = 1024**2
Profile = Literal["stable", "bursty", "latency-critical", "batch", "unknown"]


class Policy(Record):
    version: Literal["local-v1"] = "local-v1"
    cpu_percentile: PositiveInt
    cpu_headroom_pct: NonNegativeInt
    memory_percentile: PositiveInt
    memory_headroom_pct: NonNegativeInt
    peak_memory_margin_pct: NonNegativeInt
    max_reduction_pct: PositiveInt
    cpu_floor_m: PositiveInt = 50
    memory_floor_mib: PositiveInt = 64
    cpu_step_m: PositiveInt = 10
    memory_step_mib: PositiveInt = 16


# Development policies for review. No profile is inferred from an arbitrary workload.
POLICIES: dict[Profile, Policy] = {
    "stable": Policy(
        cpu_percentile=95,
        cpu_headroom_pct=30,
        memory_percentile=99,
        memory_headroom_pct=25,
        peak_memory_margin_pct=10,
        max_reduction_pct=50,
    ),
    "bursty": Policy(
        cpu_percentile=99,
        cpu_headroom_pct=60,
        memory_percentile=100,
        memory_headroom_pct=40,
        peak_memory_margin_pct=25,
        max_reduction_pct=30,
    ),
    "latency-critical": Policy(
        cpu_percentile=99,
        cpu_headroom_pct=80,
        memory_percentile=100,
        memory_headroom_pct=50,
        peak_memory_margin_pct=35,
        max_reduction_pct=20,
    ),
    "batch": Policy(
        cpu_percentile=95,
        cpu_headroom_pct=20,
        memory_percentile=99,
        memory_headroom_pct=15,
        peak_memory_margin_pct=10,
        max_reduction_pct=60,
    ),
}


class Requests(Record):
    cpu_millicores: PositiveInt
    memory_bytes: PositiveInt


class Derivation(Record):
    cpu_sample_count: int
    memory_sample_count: int
    cpu_percentile_m: Decimal
    cpu_peak_m: Decimal
    memory_percentile_bytes: Decimal
    memory_peak_bytes: Decimal
    cpu_required_m: int
    memory_required_bytes: int


class Estimate(Record):
    baseline_hourly_usd: Charges
    candidate_hourly_usd: Charges
    potential_reduction_hourly_usd: Decimal
    potential_reduction_pct: Decimal
    replicas: int
    rates: RateCard
    feasible_node_cost: None = None
    actual_billed_cost: None = None


class ScalingCheck(Record):
    resource: Literal["cpu", "memory"]
    target_pct: int
    current_utilization_pct: Decimal
    proposed_utilization_pct: Decimal
    current_replicas: int
    projected_replicas: int


def percentile(values: list[float], pct: int) -> Decimal:
    """Nearest rank, without interpolation between observations."""
    return Decimal(str(sorted(values)[ceil(len(values) * pct / 100) - 1]))


def _rounded(value: Decimal, step: int) -> int:
    return int((value / step).to_integral_value(rounding=ROUND_CEILING)) * step


def size(current: Requests, usage: UsageSamples, policy: Policy) -> tuple[Requests, Derivation]:
    cpu = percentile(usage.cpu_millicores, policy.cpu_percentile)
    memory = percentile(usage.memory_bytes, policy.memory_percentile)
    cpu_peak = Decimal(str(max(usage.cpu_millicores)))
    memory_peak = Decimal(str(max(usage.memory_bytes)))
    retain = Decimal(100 - policy.max_reduction_pct) / 100
    cpu_target = max(
        cpu * (100 + policy.cpu_headroom_pct) / 100,
        cpu_peak,
        Decimal(policy.cpu_floor_m),
        current.cpu_millicores * retain,
    )
    memory_target = max(
        memory * (100 + policy.memory_headroom_pct) / 100,
        memory_peak * (100 + policy.peak_memory_margin_pct) / 100,
        Decimal(policy.memory_floor_mib * MIB),
        current.memory_bytes * retain,
    )
    cpu_m = _rounded(cpu_target, policy.cpu_step_m)
    mem_bytes = _rounded(memory_target, policy.memory_step_mib * MIB)
    return (
        Requests(
            cpu_millicores=min(current.cpu_millicores, cpu_m),
            memory_bytes=min(current.memory_bytes, mem_bytes),
        ),
        Derivation(
            cpu_sample_count=len(usage.cpu_millicores),
            memory_sample_count=len(usage.memory_bytes),
            cpu_percentile_m=cpu,
            cpu_peak_m=cpu_peak,
            memory_percentile_bytes=memory,
            memory_peak_bytes=memory_peak,
            cpu_required_m=cpu_m,
            memory_required_bytes=mem_bytes,
        ),
    )


def compare(current: Requests, proposed: Requests, replicas: int, rates: RateCard) -> Estimate:
    """Compare requests at fixed replica count, independent of historical usage charges."""

    def hourly(request: Requests) -> Charges:
        return price(
            Decimal(request.cpu_millicores * replicas) / 1000,
            Decimal(request.memory_bytes * replicas),
            rates,
        )

    baseline, candidate = hourly(current), hourly(proposed)
    change = baseline.total - candidate.total
    if replicas < 1 or change <= 0:
        raise ValueError("A candidate must reduce modeled request cost")
    return Estimate(
        baseline_hourly_usd=baseline,
        candidate_hourly_usd=candidate,
        potential_reduction_hourly_usd=change,
        potential_reduction_pct=(change * 100 / baseline.total).quantize(Decimal("0.01")),
        replicas=replicas,
        rates=rates,
    )


def project_scaling(
    hpa: Autoscaler,
    container: str,
    replicas: int,
    usage: UsageSamples,
    current: Requests,
    proposed: Requests,
) -> list[ScalingCheck]:
    """Illustrate utilization sensitivity at mean demand. Still abstain on every HPA."""
    results = []
    for metric in hpa.resource_targets:
        target = metric.utilization_percent
        if not target or metric.container not in (None, container):
            continue
        if metric.resource == "cpu":
            samples = usage.cpu_millicores
            old, new = current.cpu_millicores, proposed.cpu_millicores
        else:
            samples = usage.memory_bytes
            old, new = current.memory_bytes, proposed.memory_bytes
        mean = sum((Decimal(str(v)) for v in samples), Decimal(0)) / len(samples)
        utilization = mean * 100 / new
        desired = ceil(replicas * utilization / target)
        results.append(
            ScalingCheck(
                resource=metric.resource,
                target_pct=target,
                current_utilization_pct=(mean * 100 / old).quantize(Decimal("0.01")),
                proposed_utilization_pct=utilization.quantize(Decimal("0.01")),
                current_replicas=replicas,
                projected_replicas=max(hpa.min_replicas, min(hpa.max_replicas, desired)),
            )
        )
    return results

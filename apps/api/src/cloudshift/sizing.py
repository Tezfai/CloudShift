"""Deterministic request sizing for a single observed application container."""

from decimal import ROUND_CEILING, Decimal
from math import ceil
from typing import Literal

from pydantic import Field, NonNegativeInt, PositiveInt

from cloudshift.evidence import UsageSamples
from cloudshift.inventory import Autoscaler, Record
from cloudshift.pricing import Charges, RateCard, price

MIB = 1024**2
Profile = Literal["stable", "bursty", "latency-critical", "batch", "unknown"]
Binding = Literal["peak", "percentile_headroom", "floor", "reduction_cap"]


class Policy(Record):
    version: Literal["local-v1"] = "local-v1"
    cpu_percentile: PositiveInt = Field(le=100)
    cpu_headroom_pct: NonNegativeInt
    memory_percentile: PositiveInt = Field(le=100)
    memory_headroom_pct: NonNegativeInt
    peak_memory_margin_pct: NonNegativeInt
    max_reduction_pct: PositiveInt = Field(le=100)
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
    # Absent only from older reports. These describe the largest bound before
    # rounding up to the policy step and clamping to the current request.
    cpu_binding: Binding | None = None
    memory_binding: Binding | None = None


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
    autoscaler_name: str
    resource: Literal["cpu", "memory"]
    target_pct: int
    current_utilization_pct: Decimal
    proposed_utilization_pct: Decimal
    current_replicas: int
    unconstrained_replicas: int
    projected_replicas: int
    proposed_peak_utilization_pct: Decimal
    unconstrained_peak_replicas: int
    projected_peak_replicas: int


def percentile(values: list[float], pct: int) -> Decimal:
    """Nearest rank, without interpolation between observations."""
    if not values or not 1 <= pct <= 100:
        raise ValueError("Expected samples and a percentile from 1 to 100")
    return Decimal(str(sorted(values)[(len(values) * pct - 1) // 100]))


def _rounded(value: Decimal, step: int) -> int:
    return int((value / step).to_integral_value(rounding=ROUND_CEILING)) * step


def bounds(
    current: Requests,
    policy: Policy,
    cpu: Decimal,
    cpu_peak: Decimal,
    memory: Decimal,
    memory_peak: Decimal,
) -> tuple[tuple[Binding, Decimal], tuple[Binding, Decimal]]:
    """Return the binding constraint and unrounded request for each resource.

    On ties prefer observed peaks, then percentile headroom, ahead of policy limits.
    """
    retain = Decimal(100 - policy.max_reduction_pct) / 100
    cpu_limits: dict[Binding, Decimal] = {
        "peak": cpu_peak,
        "percentile_headroom": cpu * (100 + policy.cpu_headroom_pct) / 100,
        "floor": Decimal(policy.cpu_floor_m),
        "reduction_cap": current.cpu_millicores * retain,
    }
    memory_limits: dict[Binding, Decimal] = {
        "peak": memory_peak * (100 + policy.peak_memory_margin_pct) / 100,
        "percentile_headroom": memory * (100 + policy.memory_headroom_pct) / 100,
        "floor": Decimal(policy.memory_floor_mib * MIB),
        "reduction_cap": current.memory_bytes * retain,
    }
    return max(cpu_limits.items(), key=lambda p: p[1]), max(
        memory_limits.items(), key=lambda p: p[1]
    )


def size(current: Requests, usage: UsageSamples, policy: Policy) -> tuple[Requests, Derivation]:
    cpu = percentile(usage.cpu_millicores, policy.cpu_percentile)
    memory = percentile(usage.memory_bytes, policy.memory_percentile)
    cpu_peak = Decimal(str(max(usage.cpu_millicores)))
    memory_peak = Decimal(str(max(usage.memory_bytes)))
    (cpu_binding, cpu_target), (memory_binding, memory_target) = bounds(
        current, policy, cpu, cpu_peak, memory, memory_peak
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
            cpu_binding=cpu_binding,
            memory_binding=memory_binding,
        ),
    )


def compare(current: Requests, proposed: Requests, replicas: int, rates: RateCard) -> Estimate:
    """Compare requests at fixed replica count, independent of historical usage charges."""
    if (
        replicas < 1
        or proposed.cpu_millicores > current.cpu_millicores
        or proposed.memory_bytes > current.memory_bytes
    ):
        raise ValueError("A reduction requires positive replicas and non-increasing requests")

    def hourly(request: Requests) -> Charges:
        return price(
            Decimal(request.cpu_millicores * replicas) / 1000,
            Decimal(request.memory_bytes * replicas),
            rates,
        )

    baseline, candidate = hourly(current), hourly(proposed)
    change = baseline.total - candidate.total
    if change <= 0:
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
    """Illustrate mean and peak demand sensitivity. Still abstain on every HPA."""

    def clamp(desired: int) -> int:
        return max(hpa.min_replicas, min(hpa.max_replicas, desired))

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
        if metric.resource == "cpu" and usage.cpu_evidence is not None:
            # Source refreshes need not be equally spaced. Use the counter
            # change over the actual span in ms, retaining the peak separately.
            points = usage.cpu_evidence.source
            (begin, first), (end, last) = points[0], points[-1]
            total = (Decimal(str(last)) - Decimal(str(first))) * 1_000_000
            span = end - begin
        else:
            total = sum((Decimal(str(v)) for v in samples), Decimal(0))
            span = len(samples)
        mean = total / span
        utilization = mean * 100 / new
        peak = Decimal(str(max(samples)))
        # Delay division until the final step so a repeating mean at an exact
        # utilization threshold cannot spuriously add a replica.
        desired = ceil(replicas * total * 100 / (target * new * span))
        peak_desired = ceil(replicas * peak * 100 / (target * new))
        results.append(
            ScalingCheck(
                autoscaler_name=hpa.name,
                resource=metric.resource,
                target_pct=target,
                current_utilization_pct=(mean * 100 / old).quantize(Decimal("0.01")),
                proposed_utilization_pct=utilization.quantize(Decimal("0.01")),
                current_replicas=replicas,
                unconstrained_replicas=desired,
                projected_replicas=clamp(desired),
                proposed_peak_utilization_pct=(peak * 100 / new).quantize(Decimal("0.01")),
                unconstrained_peak_replicas=peak_desired,
                projected_peak_replicas=clamp(peak_desired),
            )
        )
    return results

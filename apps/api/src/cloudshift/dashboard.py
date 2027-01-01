"""Read-only display records. Keep approval payloads, raw manifests and host IDs out."""

from decimal import Decimal
from statistics import median
from typing import Literal

from pydantic import AwareDatetime, Field

from cloudshift.agent_evidence import Fact
from cloudshift.agents import AnalysisView
from cloudshift.evidence import Observation, UsageSamples
from cloudshift.experiments import (
    Arm,
    Interval,
    Protocol,
    Setup,
    Trial,
    Verdict,
    baseline_cv,
    failures,
    quantile,
)
from cloudshift.inventory import Digest, Record
from cloudshift.planner import request_diff
from cloudshift.pricing import LOCAL_RATES, RateCard
from cloudshift.sizing import MIB, POLICIES, Policy, Requests, compare, size
from cloudshift.workstation import MEMORY_LIMIT, READY_MEMORY_LIMIT, Usage


class Audit(Record):
    reviewed: AwareDatetime
    issued: AwareDatetime
    approved: AwareDatetime
    expires: AwareDatetime
    reviewer_alias: str | None = None
    evidence: Digest | None = None
    policy: Digest | None = None
    preview: Digest | None = None
    review: Digest | None = None
    resource_version: str | None = None
    planning_facts: tuple[Fact, ...] = Field(default=(), exclude_if=lambda v: not v)
    analyses: list[AnalysisView] = Field(default_factory=list, exclude_if=lambda v: not v)


class Trace(Record):
    start: AwareDatetime
    end: AwareDatetime
    cpu_m: list[float]
    memory_mib: list[float]
    cpu_p95: float
    cpu_p99: float
    memory_p99: float
    memory_peak: float
    scrapes: int
    source_updates: int | None
    allocation: Decimal
    cpu_limit_m: float
    memory_limit_mib: float
    restarts: int
    oom: int
    coverage: int


def trace(obs: Observation, allocation: Decimal) -> Trace:
    usage = obs.usage
    if not obs.usable or not usage or not usage.memory_bytes or not usage.cpu_millicores:
        raise ValueError("missing_observation")

    def metric(name: str) -> float:
        value = obs.measurements[name].value
        if value is None:
            raise ValueError("missing_measurement")
        return value

    memory = [v / MIB for v in usage.memory_bytes]
    return Trace(
        start=obs.window_start,
        end=obs.window_end,
        cpu_m=usage.cpu_millicores,
        memory_mib=memory,
        cpu_p95=quantile(usage.cpu_millicores, 95),
        cpu_p99=quantile(usage.cpu_millicores, 99),
        memory_p99=quantile(memory, 99),
        memory_peak=max(memory),
        scrapes=obs.coverage["cpu"].sample_count,
        source_updates=len(usage.cpu_evidence.source) if usage.cpu_evidence else None,
        allocation=allocation,
        cpu_limit_m=metric("cpu_limit") * 1000,
        memory_limit_mib=metric("memory_limit") / MIB,
        restarts=obs.workload.restarts,
        oom=int(metric("oom_events")),
        coverage=len(obs.coverage),
    )


class Measurement(Record):
    ordinal: int
    arm: Arm
    start: AwareDatetime
    end: AwareDatetime
    requests: int
    errors: int
    dropped: int
    restarts: int
    oom: int | None
    throttle: float | None
    allocation: Decimal
    cpu_m: float | None
    memory_mib: float | None
    p50: float
    p95: float
    p99: float
    rps: float
    host_peak: float | None
    host_cpu: float | None
    vm_peak: float
    steady_p95: float | None
    burst_p95: float | None
    steady_p99: float | None
    burst_p99: float | None
    issues: tuple[str, ...]


class ArmStats(Record):
    count: int
    p95: float
    p99: float
    cpu_m: float | None
    memory_mib: float | None
    rps: float
    errors: int
    requests: int
    allocation: Decimal
    restarts: int


def aggregate(rows: list[Measurement], arm: Arm) -> ArmStats | None:
    subset = [r for r in rows if r.arm == arm]
    if not subset:
        return None
    cpu = [r.cpu_m for r in subset if r.cpu_m is not None]
    memory = [r.memory_mib for r in subset if r.memory_mib is not None]
    return ArmStats(
        count=len(subset),
        p95=median(r.p95 for r in subset),
        p99=median(r.p99 for r in subset),
        cpu_m=median(cpu) if len(cpu) == len(subset) else None,
        memory_mib=max(memory) if len(memory) == len(subset) else None,
        rps=median(r.rps for r in subset),
        errors=sum(r.errors for r in subset),
        restarts=sum(r.restarts for r in subset),
        requests=sum(r.requests for r in subset),
        allocation=sum((r.allocation for r in subset), Decimal(0)),
    )


class Report(Record):
    id: Digest | Literal["example"]
    cluster: str | None
    protocol: str
    version: str
    mode: Literal["controlled", "calibration", "smoke"]
    status: Literal["invalid", "rejected", "inconclusive", "accepted", "smoke", "calibrated"]
    reasons: tuple[str, ...]
    start: AwareDatetime
    end: AwareDatetime
    client: str
    warmup: int
    duration: int
    cooldown: int
    target_rps: int
    p95_limit: int
    p99_limit: int
    throttle_limit: int
    host_memory_limit: float
    tolerance: int
    cv_limit: int
    current: Requests
    proposed: Requests | None
    diff: str | None
    profile: str | None
    policy: Policy | None
    replicas: int
    hpas: int | None
    pdbs: int | None
    trace: Trace | None
    audit: Audit | None
    rates: RateCard
    hourly: Decimal
    proposed_hourly: Decimal | None
    reduction: Decimal | None
    p95_interval: Interval | None
    p99_interval: Interval | None
    variability: dict[str, float]
    baseline: ArmStats | None
    candidate: ArmStats | None
    measurements: list[Measurement]
    readiness: tuple[Usage, Usage] | None


class Rejection(Record):
    samples: list[int]
    current_mib: int
    proposed_mib: int
    minimum_mib: int
    peak_margin: int
    reduction_pct: Decimal
    binding: str
    rejected: bool


def rejection() -> Rejection:
    """Simulate a naive memory cut and check it against the real sizing function."""
    samples = [196 + (i * 13 % 31) for i in range(120)]
    samples[12:15] = [253, 410, 260]
    samples[63:67] = [264, 870, 387, 314]
    samples[97] = 241
    usage = UsageSamples(cpu_millicores=[150.0] * 119, memory_bytes=[v * MIB for v in samples])
    current = Requests(cpu_millicores=500, memory_bytes=1024 * MIB)
    proposed = 320
    policy = POLICIES["stable"]
    _, limits = size(current, usage, policy)
    minimum = limits.memory_required_bytes // MIB
    return Rejection(
        samples=samples,
        current_mib=current.memory_bytes // MIB,
        proposed_mib=proposed,
        minimum_mib=minimum,
        peak_margin=policy.peak_memory_margin_pct,
        reduction_pct=Decimal(100) * (1024 - proposed) / 1024,
        binding=limits.memory_binding or "unknown",
        rejected=proposed < minimum,
    )


class Archive(Record):
    reports: list[Report]
    rejected_example: Rejection
    incomplete: int = Field(ge=0)
    unverifiable: int = Field(ge=0)
    sample: bool


def measurement(row: Trial, p: Protocol, result: Verdict) -> Measurement:
    # Invalid runs can have raw observations but no usable summaries. Never
    # compute a passing state or fill missing telemetry with zeros.
    summary = result.summaries[row.index] if result.summaries else None
    obs = row.observation
    load = row.load
    samples = row.windows_samples or row.linux_samples
    steady, burst = (summary.steady, summary.burst) if summary else (None, None)
    oom = obs.measurements.get("oom_events")
    return Measurement(
        ordinal=row.index + 1,
        arm=row.arm,
        start=obs.window_start,
        end=obs.window_end,
        requests=len(load.latencies_ms),
        errors=load.errors,
        dropped=load.dropped,
        restarts=obs.workload.restarts,
        oom=int(oom.value) if oom and oom.value is not None else None,
        throttle=summary.throttle_fraction if summary else None,
        cpu_m=summary.cpu_mean_m if summary else None,
        memory_mib=summary.memory_peak_bytes / MIB if summary else None,
        allocation=row.cost.workload_allocation_cost.total,
        p50=quantile(load.latencies_ms, 50),
        p95=quantile(load.latencies_ms, 95),
        p99=quantile(load.latencies_ms, 99),
        rps=(len(load.latencies_ms) - load.errors)
        / (obs.window_end - obs.window_start).total_seconds(),
        host_peak=max((s.memory_fraction for s in samples), default=None),
        host_cpu=host.peak_cpu_fraction
        if summary and (host := summary.windows or summary.linux)
        else None,
        vm_peak=row.host.memory_fraction,
        steady_p95=steady.p95_ms if steady else None,
        burst_p95=burst.p95_ms if burst else None,
        steady_p99=steady.p99_ms if steady else None,
        burst_p99=burst.p99_ms if burst else None,
        issues=tuple(failures(p, row, summary)) if summary else result.reasons,
    )


def project(
    setup: Setup,
    rows: list[Trial],
    result: Verdict,
    *,
    audit: Audit | None = None,
    source: Trace | None = None,
    profile: str | None = None,
    policy: Policy | None = None,
    replicas: int = 1,
    hpas: int | None = None,
    pdbs: int | None = None,
) -> Report:
    p = setup.protocol
    if not rows or (p.mode == "controlled") != (audit is not None):
        raise ValueError("missing_verified_records")
    entries = [measurement(r, p, result) for r in rows]
    if not source and result.summaries:
        source = trace(rows[0].observation, entries[0].allocation)
    estimate = (
        compare(setup.current, setup.proposed, replicas, LOCAL_RATES) if setup.proposed else None
    )
    baselines = [s for r, s in zip(rows, result.summaries, strict=False) if r.arm == "baseline"]
    return Report(
        id=setup.run_id,
        cluster=setup.cluster,
        protocol=p.version,
        version=p.k6_version,
        mode=p.mode,
        status=result.status,
        reasons=result.reasons,
        start=entries[0].start,
        end=entries[-1].end,
        client=p.client_path,
        warmup=p.warmup,
        duration=p.seconds,
        cooldown=p.cooldown,
        target_rps=p.rate,
        p95_limit=p.p95_limit_ms,
        p99_limit=p.p99_limit_ms,
        tolerance=p.max_regression_pct,
        throttle_limit=p.max_throttle_pct,
        host_memory_limit=READY_MEMORY_LIMIT
        if p.v6 and p.mode in ("smoke", "calibration")
        else MEMORY_LIMIT,
        cv_limit=p.max_baseline_cv_pct,
        current=setup.current,
        proposed=setup.proposed,
        diff=request_diff(setup.current, setup.proposed) if setup.proposed else None,
        profile=profile,
        policy=policy,
        replicas=replicas,
        hpas=hpas,
        pdbs=pdbs,
        trace=source,
        audit=audit,
        rates=LOCAL_RATES,
        hourly=estimate.baseline_hourly_usd.total
        if estimate
        else rows[0].cost.hourly_request_estimate.total,
        proposed_hourly=estimate.candidate_hourly_usd.total if estimate else None,
        reduction=result.allocation_reduction_pct,
        p95_interval=result.p95_regression,
        p99_interval=result.p99_regression,
        variability=baseline_cv(baselines)
        if result.p95_regression or result.status == "calibrated"
        else {},
        baseline=aggregate(entries, "baseline"),
        candidate=aggregate(entries, "candidate"),
        measurements=entries,
        readiness=setup.smoke_checks,
    )

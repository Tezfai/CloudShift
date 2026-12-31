"""Reproducible, paired invoice trials. No I/O or authority to deploy."""

from datetime import timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from math import ceil, sqrt
from statistics import fmean, median, stdev
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from cloudshift import study
from cloudshift.cpu import MAX_SOURCE_GAP
from cloudshift.evidence import (
    INTERVAL,
    LATENCY_BOUNDS,
    Observation,
    consistent_usage,
    queries,
    selectors,
)
from cloudshift.inventory import Digest, Record, digest
from cloudshift.opencost import CostSnapshot, allocation_query, costs_reconcile, metric_checks
from cloudshift.planner import Host
from cloudshift.sizing import Requests
from cloudshift.workstation import CPU_LIMIT, MEMORY_LIMIT, READY_MEMORY_LIMIT, Reading, Usage
from cloudshift.workstation import usage as host_usage

Arm = Literal["baseline", "candidate"]
Millis = Annotated[float, Field(strict=True, ge=0, le=60000, allow_inf_nan=False)]
Count = Annotated[StrictInt, Field(ge=0)]
ORDER: tuple[Arm, ...] = ("candidate", "baseline", "baseline", "candidate") * 2 + (
    "candidate",
    "baseline",
)
# Two-sided 95% paired t interval, 5 independent pairs, 4 degrees of freedom.
T_975 = 2.7764451051977987


class Protocol(Record):
    version: Literal[
        "invoice-paired-v1",
        "invoice-paired-v2",
        "invoice-paired-v3",
        "invoice-paired-v4",
        "invoice-paired-v5-loopback",
        "invoice-paired-v5-bridge",
        "invoice-paired-v5-windows",
        "invoice-paired-v6-linux",
        "invoice-paired-v6-windows",
    ] = "invoice-paired-v5-loopback"
    mode: Literal["controlled", "smoke", "calibration"]
    script_sha256: Digest
    k6_version: Literal["2.4.0"] = "2.4.0"
    rate: Literal[8] = 8
    p95_limit_ms: Literal[50] = 50
    p99_limit_ms: Literal[100] = 100
    max_regression_pct: Literal[15] = 15
    max_throttle_pct: Literal[5] = 5
    max_errors: Literal[0] = 0
    max_baseline_cv_pct: Literal[15] = 15
    design: study.Design | None = Field(default=None, exclude_if=lambda v: v is None)
    host_digest: Digest | None = Field(default=None, exclude_if=lambda v: v is None)

    @property
    def v6(self) -> bool:
        return self.version in ("invoice-paired-v6-linux", "invoice-paired-v6-windows")

    @model_validator(mode="after")
    def validate_design(self) -> "Protocol":
        if (self.host_digest is not None) != self.v6 or (
            (self.design is not None) != (self.v6 and self.mode == "controlled")
        ):
            raise ValueError("wrong_study_binding")
        return self

    @property
    def pairs(self) -> int:
        return self.design.pairs if self.design else study.MIN_PAIRS

    @property
    def lease_minutes(self) -> int:
        return 24 * self.pairs

    @property
    def client_path(self) -> str:
        return {
            "invoice-paired-v1": "kubectl port forward",
            "invoice-paired-v2": "host loopback",
            "invoice-paired-v3": "Linux k6 on the kind bridge",
            "invoice-paired-v4": "Linux k6 on the kind bridge with Windows host monitoring",
            "invoice-paired-v5-loopback": "host loopback",
            "invoice-paired-v5-bridge": "Linux k6 on the kind bridge",
            "invoice-paired-v5-windows": "Linux k6 on the kind bridge with Windows host monitoring",
            "invoice-paired-v6-linux": "Linux k6 on the kind bridge, native Linux host",
            "invoice-paired-v6-windows": "Linux k6 on the kind bridge, monitored Windows host",
        }[self.version]

    @property
    def timed(self) -> bool:
        return self.v6 or self.version in (
            "invoice-paired-v5-loopback",
            "invoice-paired-v5-bridge",
            "invoice-paired-v5-windows",
        )

    @property
    def bridge(self) -> bool:
        return (
            self.v6
            or self.monitor_windows
            or self.version
            in (
                "invoice-paired-v3",
                "invoice-paired-v5-bridge",
            )
        )

    @property
    def monitor_windows(self) -> bool:
        return self.version in (
            "invoice-paired-v4",
            "invoice-paired-v5-windows",
            "invoice-paired-v6-windows",
        )

    @property
    def order(self) -> tuple[Arm, ...]:
        if self.mode == "calibration":
            baseline: tuple[Arm, ...] = ("baseline",)
            return baseline * (2 * study.MIN_PAIRS if self.v6 else 5)
        if self.v6 and self.mode == "controlled":
            return tuple(ORDER[i % 4] for i in range(2 * self.pairs))
        return ORDER if self.mode == "controlled" else ("baseline",)

    @property
    def warmup(self) -> int:
        if self.v6 and self.mode == "smoke":
            return 60
        return 30 if self.mode == "smoke" else 120

    @property
    def seconds(self) -> int:
        return 120 if self.mode == "smoke" else 300

    @property
    def cooldown(self) -> int:
        return 10 if self.mode == "smoke" else 60

    @property
    def fingerprint(self) -> str:
        if self.v6:
            return digest(
                [
                    self.model_dump(),
                    self.order,
                    self.warmup,
                    self.seconds,
                    self.cooldown,
                    self.lease_minutes,
                    study.PROFILE,
                    study.TARGET_PP,
                ]
            )
        return digest([self.model_dump(), self.order, self.warmup, self.seconds, self.cooldown])


class Setup(Record):
    protocol: Protocol
    prepared_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)
    # Windows / native Linux usage before and after creating the smoke fixture.
    smoke_checks: tuple[Usage, Usage] | None = Field(default=None, exclude_if=lambda v: v is None)
    cluster_id: UUID
    cluster: str = Field(pattern="^cloudshift-[a-f0-9]{12}$")
    namespace: str = Field(pattern="^finops-test-[a-f0-9]{16}$")
    namespace_uid: UUID
    kubernetes: str
    worker: str
    host_cpus: StrictInt = Field(gt=0)
    host_memory_bytes: StrictInt = Field(gt=0)
    image_id: str = Field(min_length=1)
    source_digest: Digest
    current: Requests
    proposed: Requests | None
    candidate_id: Digest | None
    review_id: Digest | None

    @model_validator(mode="after")
    def check_smoke_scope(self) -> "Setup":
        if self.smoke_checks and (not self.protocol.v6 or self.protocol.mode != "smoke"):
            raise ValueError("unexpected_smoke_checks")
        return self

    @property
    def run_id(self) -> str:
        if self.protocol.version == "invoice-paired-v1" and self.protocol.mode == "smoke":
            # Retain offline replay of the original port-forward diagnostics.
            return digest([str(self.namespace_uid), self.protocol.version, self.protocol.mode])
        return digest([self.model_dump(mode="json"), self.protocol.fingerprint])


class Load(Record):
    started: AwareDatetime
    warmup_completed: Count
    latencies_ms: tuple[Millis, ...]
    errors: Count
    dropped: Count
    # Array index is the k6 scenario slot, including warm-up.
    start_offsets_ms: tuple[StrictInt, ...] = ()
    finish_offsets_ms: tuple[StrictInt, ...] = ()

    def timing_issue(self, p: Protocol) -> str | None:
        if not p.timed:
            return (
                "unexpected_load_timing"
                if self.start_offsets_ms or self.finish_offsets_ms
                else None
            )
        if self.dropped:
            return "dropped_iterations"
        count = (p.warmup + p.seconds) * p.rate
        if (
            len(self.start_offsets_ms) != count
            or len(self.finish_offsets_ms) != count
            or (p.v6 and len(self.latencies_ms) != p.seconds * p.rate)
        ):
            return "incomplete_load_timing"
        zero_durations = 0
        warmup_count = p.warmup * p.rate
        for slot, (start, finish) in enumerate(
            zip(self.start_offsets_ms, self.finish_offsets_ms, strict=True)
        ):
            # Each request must start in the first half of its own 125 ms slot.
            # Completion may overlap later slots, but cannot spill into another phase.
            warm = slot < warmup_count
            end = (p.warmup if warm else p.warmup + p.seconds) * 1000
            if start < 0:
                return "missing_load_slot"
            scheduled = study.scheduled_ms(slot) if p.v6 else slot * 1000 // p.rate
            if (
                p.v6
                and slot
                and scheduled == study.scheduled_ms(slot - 1)
                and start != self.start_offsets_ms[slot - 1]
            ):
                return "split_load_batch"
            delay = (start - scheduled) * p.rate
            if delay < 0:
                return "early_load_slot"
            if delay >= 500:
                return "late_load_slot"
            if finish < start:
                return "reversed_load_timing"
            if finish >= end:
                return "load_phase_overrun"
            if p.v6 and not warm:
                # The point is emitted after the HTTP call (or both calls in a
                # batch). Both wall-clock endpoints have millisecond resolution.
                duration = self.latencies_ms[slot - warmup_count]
                zero_durations += int(duration == 0)
                if duration > finish - start + 1 or zero_durations > self.errors:
                    return "inconsistent_load_duration"
        return None


class Trial(Record):
    index: Count
    arm: Arm
    run_id: Digest
    protocol_digest: Digest
    load: Load
    observation: Observation
    host: Host
    cost: CostSnapshot
    unschedulable: StrictBool
    windows_samples: tuple[Reading, ...] = ()
    linux_samples: tuple[Reading, ...] = Field(default=(), exclude_if=lambda v: not v)


class PhaseLatency(Record):
    requests: int
    p95_ms: float
    p99_ms: float


class Summary(Record):
    p50_ms: float
    p95_ms: float
    p99_ms: float
    throughput: float
    error_fraction: float
    cpu_mean_m: float
    cpu_p95_m: float
    cpu_p99_m: float
    memory_p95_bytes: float
    memory_p99_bytes: float
    memory_peak_bytes: float
    throttle_fraction: float
    allocation_usd: Decimal
    windows: Usage | None = None
    linux: Usage | None = Field(default=None, exclude_if=lambda v: v is None)
    steady: PhaseLatency | None = Field(default=None, exclude_if=lambda v: v is None)
    burst: PhaseLatency | None = Field(default=None, exclude_if=lambda v: v is None)


class Interval(Record):
    pairs: int = Field(default=5, ge=study.MIN_PAIRS, le=study.MAX_PAIRS)
    mean_pct: float
    median_pct: float
    sd_pct: float
    lower95_pct: float
    upper95_pct: float


class Verdict(Record):
    status: Literal["invalid", "rejected", "inconclusive", "accepted", "smoke", "calibrated"]
    reasons: tuple[str, ...]
    summaries: tuple[Summary, ...] = ()
    p95_regression: Interval | None = None
    p99_regression: Interval | None = None
    allocation_reduction_pct: Decimal | None = None
    candidate_slo_fraction: float | None = None
    feasible_node_reduction: None = None
    billed_savings: None = None
    precision: study.Precision | None = Field(default=None, exclude_if=lambda v: v is None)


def quantile(values: list[float] | tuple[float, ...], pct: int) -> float:
    return sorted(values)[ceil(len(values) * pct / 100) - 1]


def paired(baseline: list[float], candidate: list[float], *, legacy: bool = False) -> Interval:
    n = len(baseline)
    if n not in study.T975 or len(candidate) != n or min(baseline) <= 0 or (legacy and n != 5):
        raise ValueError("Expected complete positive baseline pairs")
    if not legacy:
        # Use the decimal values present in JSON through both confidence bounds.
        # In binary floats even 3.00 -> 3.45 exceeds the inclusive 15% limit.
        with localcontext() as ctx:
            ctx.prec = 40
            deltas = [
                100 * (Decimal(str(c)) - Decimal(str(b))) / Decimal(str(b))
                for b, c in zip(baseline, candidate, strict=True)
            ]
            center = sum(deltas, Decimal(0)) / n
            deviation = (sum(((d - center) ** 2 for d in deltas), Decimal(0)) / (n - 1)).sqrt()
            half_width = study.critical(n) * deviation / Decimal(n).sqrt()
            return Interval(
                pairs=n,
                mean_pct=float(center),
                median_pct=float(median(deltas)),
                sd_pct=float(deviation),
                lower95_pct=float(center - half_width),
                upper95_pct=float(center + half_width),
            )
    # Preserve exact historical summaries for replay of v1 through v4.
    changes = [100 * (c - b) / b for b, c in zip(baseline, candidate, strict=True)]
    mean, sd = fmean(changes), stdev(changes)
    radius = T_975 * sd / sqrt(5)
    return Interval(
        mean_pct=mean,
        median_pct=median(changes),
        sd_pct=sd,
        lower95_pct=mean - radius,
        upper95_pct=mean + radius,
    )


def summarize(setup: Setup, trial: Trial) -> Summary:
    """Validate retained evidence again during offline replay."""
    p, obs, load, cost = setup.protocol, trial.observation, trial.load, trial.cost
    n = p.seconds // INTERVAL
    expected = setup.current if trial.arm == "baseline" else setup.proposed
    end = int(obs.window_end.timestamp())
    if not expected or trial.run_id != setup.run_id or trial.protocol_digest != p.fingerprint:
        raise ValueError("wrong_experiment")
    if (
        load.dropped
        or load.warmup_completed != p.warmup * p.rate
        or len(load.latencies_ms) != p.seconds * p.rate
        or load.errors > len(load.latencies_ms)
        or load.started + timedelta(seconds=p.warmup) != obs.window_start
    ):
        raise ValueError("unequal_load")
    if issue := load.timing_issue(p):
        raise ValueError(issue)
    if (
        obs.window_end.timestamp() % 60
        or obs.window_end - obs.window_start != timedelta(seconds=p.seconds)
        or not 0 <= (obs.collected_at - obs.window_end).total_seconds() <= 30
        or not 0 <= (cost.collected_at - obs.window_end).total_seconds() <= 90
        or cost.window.start != obs.window_start
        or cost.window.end != obs.window_end
    ):
        raise ValueError("misaligned_window")
    try:
        uid = UUID(obs.workload.workload_uid)
    except ValueError:
        raise ValueError("identity_or_cost_mismatch") from None
    if (
        not uid.int
        or str(uid) != obs.workload.workload_uid
        or not obs.workload.manifest_resource_version.strip()
        or obs.workload.image_id != setup.image_id
        or obs.workload.pod != cost.target.pod
        or not cost.pod_uid.int
        or str(cost.pod_uid) != obs.workload.pod_uid
        or cost.target.namespace != setup.namespace
        or cost.target.cluster != setup.cluster
        or cost.target.node != setup.worker
        or setup.worker != f"{setup.cluster}-worker"
        or cost.resolution_seconds != 60
        or cost.request_cores * 1000 != expected.cpu_millicores
        or cost.request_bytes != expected.memory_bytes
        or not costs_reconcile(cost, p.seconds)
        or cost.allocation_query != allocation_query(end, p.seconds)
    ):
        raise ValueError("identity_or_cost_mismatch")
    if (
        not trial.host.healthy
        or trial.host.cpu_fraction >= CPU_LIMIT
        or trial.host.memory_fraction >= MEMORY_LIMIT
    ):
        raise ValueError("host_pressure")
    windows = None
    if p.monitor_windows:
        windows = host_usage(trial.windows_samples, obs.window_start, p.seconds)
        if windows.saturated:
            raise ValueError("windows_host_pressure")
    elif trial.windows_samples:
        raise ValueError("unexpected_windows_samples")
    linux = None
    if p.version == "invoice-paired-v6-linux":
        linux = host_usage(trial.linux_samples, obs.window_start, p.seconds, system="linux")
        if linux.saturated:
            raise ValueError("linux_host_pressure")
    elif trial.linux_samples:
        raise ValueError("unexpected_linux_samples")
    raw = selectors(obs.workload, setup.namespace, source_cpu=p.v6)
    checks = metric_checks(
        setup.worker, cost.request_cores, Decimal(cost.request_bytes), setup.namespace
    )
    for coverage, expected_queries in (
        (obs.coverage, raw),
        (cost.coverage, {k: v[0] for k, v in checks.items()}),
    ):
        if coverage.keys() != expected_queries.keys() or any(
            c.issues
            or c.series_count != (len(LATENCY_BOUNDS) if key == "latency" else 1)
            or (
                not p.seconds // 20 <= c.sample_count <= n + 1
                if key == "cpu_source"
                else c.sample_count != n
            )
            or c.missing_sample_ratio != 0
            or c.query != f"{expected_queries[key]}[{p.seconds}s]"
            or c.last_sample_at is None
            or not 0
            <= (obs.window_end - c.last_sample_at).total_seconds()
            <= (MAX_SOURCE_GAP if key == "cpu_source" else 7.5)
            for key, c in coverage.items()
        ):
            raise ValueError("incomplete_coverage")
    usage = obs.usage
    expressions = queries(raw, p.seconds)
    values = {
        key: m.value
        for key, m in obs.measurements.items()
        if m.value is not None and m.value >= 0 and expressions.get(key) == (m.unit, m.query)
    }
    if (
        not obs.usable
        or not usage
        or obs.scrape_interval_seconds != INTERVAL
        or obs.measurements.keys() != expressions.keys()
        or values.keys() != expressions.keys()
        or (usage.cpu_evidence is not None) != p.v6
        or len(usage.cpu_millicores) != (obs.coverage["cpu_source"].sample_count if p.v6 else n) - 1
        or len(usage.memory_bytes) != n
        or min(usage.cpu_millicores) < 0
        or min(usage.memory_bytes) <= 0
        or max(usage.memory_bytes) >= 2**63
        or max(usage.cpu_millicores) >= 2**63
        or values["cpu_usage"] <= 0
        or not consistent_usage(obs, p.seconds, values, require_timing=p.timed)
        or not 0 < values["latency_p50"] <= values["latency_p95"] <= values["latency_p99"]
        or values["cpu_limit"] != 1
        or values["memory_limit"] != 512 * 1024**2
        or values["cpu_request"] * 1000 != expected.cpu_millicores
        or values["memory_request"] != expected.memory_bytes
        or not 7.6 <= values["throughput"] <= 8.4
    ):
        raise ValueError("invalid_telemetry")
    lat = load.latencies_ms
    if quantile(lat, 95) <= 0 and not load.errors:
        raise ValueError("missing_latency")

    def phase(burst: bool) -> PhaseLatency | None:
        if not p.v6:
            return None
        samples = [v for i, v in enumerate(lat) if study.is_burst(i) == burst]
        return PhaseLatency(
            requests=len(samples), p95_ms=quantile(samples, 95), p99_ms=quantile(samples, 99)
        )

    return Summary(
        steady=phase(False),
        burst=phase(True),
        p50_ms=quantile(lat, 50),
        p95_ms=quantile(lat, 95),
        p99_ms=quantile(lat, 99),
        throughput=(len(lat) - load.errors) / p.seconds,
        error_fraction=max(load.errors / len(lat), values["error_rate"]),
        cpu_mean_m=values["cpu_usage"] * 1000,
        cpu_p95_m=quantile(usage.cpu_millicores, 95),
        cpu_p99_m=quantile(usage.cpu_millicores, 99),
        memory_p95_bytes=quantile(usage.memory_bytes, 95),
        memory_p99_bytes=quantile(usage.memory_bytes, 99),
        memory_peak_bytes=max(usage.memory_bytes),
        throttle_fraction=values["throttle_fraction"],
        allocation_usd=cost.workload_allocation_cost.total,
        windows=windows,
        linux=linux,
    )


def insufficient_reserve(p: Protocol, s: Summary) -> bool:
    host = s.windows or s.linux
    return (
        p.v6
        and p.mode in ("smoke", "calibration")
        and host is not None
        and host.peak_memory_fraction >= READY_MEMORY_LIMIT
    )


def failures(p: Protocol, t: Trial, s: Summary) -> list[str]:
    m = t.observation.measurements
    return [
        reason
        for reason, failed in (
            ("errors", s.error_fraction > p.max_errors),
            ("p95", s.p95_ms > p.p95_limit_ms),
            ("p99", s.p99_ms > p.p99_limit_ms),
            ("steady_p95", s.steady is not None and s.steady.p95_ms > p.p95_limit_ms),
            ("steady_p99", s.steady is not None and s.steady.p99_ms > p.p99_limit_ms),
            ("burst_p95", s.burst is not None and s.burst.p95_ms > p.p95_limit_ms),
            ("burst_p99", s.burst is not None and s.burst.p99_ms > p.p99_limit_ms),
            ("throughput", s.throughput < p.rate),
            ("throttling", s.throttle_fraction * 100 > p.max_throttle_pct),
            ("oom", bool(m["oom_events"].value)),
            ("restarts", bool(t.observation.workload.restarts or m["restarts"].value)),
            ("unschedulable", t.unschedulable),
        )
        if failed
    ]


def baseline_cv(baseline: list[Summary]) -> dict[str, float]:
    """Sample coefficient of variation (%) across independent baseline pods."""
    if len(baseline) not in study.T975:
        raise ValueError("incomplete_baseline")
    result = {}
    for key in ("p95", "p99"):
        samples = [getattr(s, key + "_ms") for s in baseline]
        result[key] = stdev(samples) * 100 / fmean(samples)
    return result


def sequence_issue(setup: Setup, trials: list[Trial]) -> str | None:
    """Check each completed prefix, without computing an interim statistical outcome."""
    p = setup.protocol
    if (
        p.v6
        and p.mode == "calibration"
        and (setup.prepared_at is None or (trials and setup.prepared_at > trials[0].load.started))
    ):
        return "invalid_calibration_time"
    if (
        not trials
        or tuple(t.arm for t in trials) != p.order[: len(trials)]
        or [t.index for t in trials] != list(range(len(trials)))
    ):
        return "incomplete_or_out_of_order"
    if len({t.cost.pod_uid for t in trials}) != len(trials) or any(
        b.load.started < a.observation.window_end + timedelta(seconds=p.cooldown)
        for a, b in pairwise(trials)
    ):
        return "overlap_or_reused_pod"
    if len({t.observation.workload.workload_uid for t in trials}) != len(trials):
        return "reused_deployment"
    return None


def evaluate(setup: Setup, trials: list[Trial]) -> Verdict:
    p = setup.protocol
    try:
        Protocol.model_validate(p.model_dump())
    except ValueError:
        return Verdict(status="invalid", reasons=("wrong_study_binding",))
    if p.version == "invoice-paired-v1" and p.mode != "smoke":
        return Verdict(status="invalid", reasons=("obsolete_protocol",))
    if p.mode == "controlled" and not (
        setup.candidate_id
        and setup.review_id
        and setup.proposed
        and setup.proposed != setup.current
        and setup.proposed.cpu_millicores <= setup.current.cpu_millicores
        and setup.proposed.memory_bytes <= setup.current.memory_bytes
    ):
        return Verdict(status="invalid", reasons=("missing_or_invalid_proposal",))
    if p.mode == "smoke" and any((setup.candidate_id, setup.review_id, setup.proposed)):
        return Verdict(status="invalid", reasons=("unexpected_smoke_proposal",))
    if setup.smoke_checks:
        if not p.v6 or p.mode != "smoke":
            return Verdict(status="invalid", reasons=("unexpected_smoke_checks",))
        if any(check.saturated for check in setup.smoke_checks):
            return Verdict(status="invalid", reasons=("saturated_smoke_preflight",))
    if p.mode == "calibration" and (
        not p.bridge or any((setup.candidate_id, setup.review_id, setup.proposed))
    ):
        return Verdict(status="invalid", reasons=("invalid_calibration",))
    if issue := sequence_issue(setup, trials):
        return Verdict(status="invalid", reasons=(issue,))
    try:
        summaries = tuple(summarize(setup, t) for t in trials)
    except ValueError as exc:
        return Verdict(status="invalid", reasons=(str(exc),))
    issues = [failures(p, t, s) for t, s in zip(trials, summaries, strict=True)]
    if any(why for t, why in zip(trials, issues, strict=True) if t.arm == "baseline"):
        return Verdict(status="invalid", reasons=("unhealthy_baseline",), summaries=summaries)
    if any(insufficient_reserve(p, s) for s in summaries) or any(
        check.peak_memory_fraction >= READY_MEMORY_LIMIT for check in setup.smoke_checks or ()
    ):
        return Verdict(
            status="inconclusive", reasons=("insufficient_host_reserve",), summaries=summaries
        )
    if len(trials) < len(p.order):
        if issues[-1] and not any(issues[:-1]):
            return Verdict(status="rejected", reasons=tuple(issues[-1]), summaries=summaries)
        return Verdict(status="invalid", reasons=("incomplete_or_out_of_order",))
    if p.mode == "smoke":
        return Verdict(status="smoke", reasons=("baseline_only",), summaries=summaries)
    baseline = [s for t, s in zip(trials, summaries, strict=True) if t.arm == "baseline"]
    cv = baseline_cv(baseline)
    if p.mode == "calibration":
        noisy = tuple(k + "_noisy_baseline" for k, v in cv.items() if v > p.max_baseline_cv_pct)
        pilot = None
        if p.v6:
            peaks = [host.peak_memory_fraction for s in baseline if (host := s.linux or s.windows)]
            pilot = study.precision(
                [s.p95_ms for s in baseline], [s.p99_ms for s in baseline], peaks
            )
            if pilot.required_pairs is None:
                noisy += ("insufficient_precision",)
            if pilot.projected_memory_fraction >= MEMORY_LIMIT:
                noisy += ("insufficient_host_reserve",)
        return Verdict(
            status="inconclusive" if noisy else "calibrated",
            reasons=noisy or ("baseline_only",),
            summaries=summaries,
            precision=pilot,
        )
    candidate = [s for t, s in zip(trials, summaries, strict=True) if t.arm == "candidate"]
    violations = {reason for reasons in issues for reason in reasons}
    compliant = (p.pairs - sum(bool(i) for i in issues)) / p.pairs
    b = sum(s.allocation_usd for s in baseline)
    c = sum(s.allocation_usd for s in candidate)
    reduction = (b - c) * 100 / b
    if c >= b:
        violations.add("no_allocation_reduction")
    p95 = paired([s.p95_ms for s in baseline], [s.p95_ms for s in candidate], legacy=not p.timed)
    p99 = paired([s.p99_ms for s in baseline], [s.p99_ms for s in candidate], legacy=not p.timed)
    insufficient = []
    for key, interval in (("p95", p95), ("p99", p99)):
        if interval.lower95_pct > p.max_regression_pct:
            violations.add(key + "_regression")
        elif interval.upper95_pct > p.max_regression_pct:
            insufficient.append(key + "_uncertain")
        if cv[key] > p.max_baseline_cv_pct:
            insufficient.append(key + "_noisy_baseline")
    return Verdict(
        status="rejected" if violations else "inconclusive" if insufficient else "accepted",
        reasons=tuple(sorted(violations) + insufficient),
        summaries=summaries,
        p95_regression=p95,
        p99_regression=p99,
        allocation_reduction_pct=reduction,
        candidate_slo_fraction=compliant,
    )

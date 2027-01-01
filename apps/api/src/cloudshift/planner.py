"""Read-only, repeatable analysis of the instrumented single-replica invoice fixture."""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, ValidationInfo, field_validator

from cloudshift.cpu import MAX_SOURCE_GAP
from cloudshift.evidence import (
    INTERVAL,
    LATENCY_BOUNDS,
    MAX_GAP,
    Coverage,
    Observation,
    Traffic,
    consistent_usage,
    queries,
    selectors,
)
from cloudshift.inventory import Cluster, Digest, Record, digest
from cloudshift.inventory_store import StoredWorkload
from cloudshift.opencost import (
    RESOLUTION,
    SECONDS,
    AllocationIssue,
    CostSnapshot,
    allocation_query,
    costs_reconcile,
    metric_checks,
)
from cloudshift.sizing import (
    MIB,
    POLICIES,
    Derivation,
    Estimate,
    Policy,
    Profile,
    Requests,
    ScalingCheck,
    bounds,
    compare,
    project_scaling,
    size,
)

MAX_AGE = timedelta(minutes=5)
SAMPLES = SECONDS // INTERVAL


class Host(Record):
    cpu_fraction: float = Field(strict=True, ge=0, le=1)
    memory_fraction: float = Field(strict=True, ge=0, le=1)
    healthy: StrictBool


class PlanningEvidence(Record):
    scan_id: UUID
    workload_id: UUID
    cluster: Cluster
    source_manifest_digest: Digest
    workload_changed: StrictBool
    observation: Observation
    cost: CostSnapshot | None
    cost_issue: AllocationIssue | None = Field(default=None, exclude_if=lambda value: value is None)
    traffic: Traffic
    host: Host

    @property
    def evidence_id(self) -> str:
        return digest(self.model_dump(mode="json"))


class Candidate(Record):
    id: Digest
    container: Literal["invoice"] = "invoice"
    current: Requests
    proposed: Requests
    diff: str
    estimate: Estimate


class Decision(Record):
    status: Literal["proposed", "abstained"]
    reasons: list[str]
    workload_id: UUID
    deployment_uid: UUID
    resource_version: str
    manifest_digest: Digest
    scan_id: UUID
    evidence_id: Digest | None
    profile: Profile
    policy: Policy | None
    candidate: Candidate | None
    derivation: Derivation | None
    scaling_checks: list[ScalingCheck]

    @field_validator("derivation")
    @classmethod
    def restore_bindings(cls, stats: Derivation | None, info: ValidationInfo) -> Derivation | None:
        """Recover the pre-rounding constraints for previously saved candidate reports."""
        candidate = info.data.get("candidate")
        policy = info.data.get("policy")
        if (
            stats is None
            or stats.cpu_binding is not None
            or stats.memory_binding is not None
            or candidate is None
            or policy is None
        ):
            return stats
        (cpu, _), (memory, _) = bounds(
            candidate.current,
            policy,
            stats.cpu_percentile_m,
            stats.cpu_peak_m,
            stats.memory_percentile_bytes,
            stats.memory_peak_bytes,
        )
        return stats.model_copy(update={"cpu_binding": cpu, "memory_binding": memory})


def _complete(check: Coverage, end: datetime, series: int = 1, *, source: bool = False) -> bool:
    return (
        not check.issues
        and check.series_count == series
        and (
            SECONDS // 20 <= check.sample_count <= SAMPLES + 1
            if source
            else check.sample_count == SAMPLES
        )
        and check.missing_sample_ratio == 0
        and check.last_sample_at is not None
        and 0
        <= (end - check.last_sample_at).total_seconds()
        <= (MAX_SOURCE_GAP if source else MAX_GAP)
    )


def _telemetry(obs: Observation, item: StoredWorkload) -> list[str]:
    source_cpu = "cpu_source" in obs.coverage
    raw = selectors(obs.workload, source_cpu=source_cpu)
    expected = queries(raw, SECONDS)
    usage = obs.usage
    if (
        not obs.usable
        or obs.scrape_interval_seconds != INTERVAL
        or obs.coverage.keys() != raw.keys()
        or obs.measurements.keys() != expected.keys()
        or any(
            check.query != f"{raw[key]}[{SECONDS}s]"
            or not _complete(
                check,
                obs.window_end,
                len(LATENCY_BOUNDS) if key == "latency" else 1,
                source=key == "cpu_source",
            )
            for key, check in obs.coverage.items()
        )
        or usage is None
        or len(usage.cpu_millicores)
        != (obs.coverage["cpu_source"].sample_count if source_cpu else SAMPLES) - 1
        or len(usage.memory_bytes) != SAMPLES
        or min(usage.cpu_millicores) < 0
        or not 0 < max(usage.cpu_millicores) < 2**63
        or min(usage.memory_bytes) <= 0
        or max(usage.memory_bytes) >= 2**63
    ):
        return ["incomplete_telemetry"]
    values: dict[str, float] = {}
    for key, reading in obs.measurements.items():
        if (
            reading.value is None
            or reading.value < 0
            or (reading.unit, reading.query) != expected[key]
        ):
            return ["invalid_measurement"]
        values[key] = reading.value
    problems = []
    if not consistent_usage(obs, SECONDS, values):
        problems.append("inconsistent_usage")
    if (
        values["restarts"]
        or values["oom_events"]
        or values["error_rate"]
        or values["throttle_fraction"] > 0.05
        or not 7.6 <= values["throughput"] <= 8.4
        or not 0 < values["latency_p50"] <= values["latency_p95"] <= values["latency_p99"]
        or not values["cpu_usage"]
        or not values["memory_working_set"]
        or values["cpu_usage"] > values["cpu_request"]
        or values["memory_working_set"] > values["memory_request"]
    ):
        problems.append("unhealthy_baseline")
    app = item.details.containers[0]
    for key, resources in (("request", app.requests), ("limit", app.limits)):
        if (
            Decimal(str(values[f"cpu_{key}"])) * 1000 != resources.cpu_millicores
            or values[f"memory_{key}"] != resources.memory_bytes
        ):
            problems.append("resource_mismatch")
            break
    return problems


def _cost_valid(evidence: PlanningEvidence, item: StoredWorkload, now: datetime) -> bool:
    obs, cost = evidence.observation, evidence.cost
    if cost is None or evidence.cost_issue is not None or not cost.pod_uid.int:
        return False
    request = item.details.containers[0].requests
    end = obs.window_end
    checks = metric_checks(cost.target.node, cost.request_cores, Decimal(cost.request_bytes))
    return (
        cost.target.cluster == evidence.cluster.name
        and cost.target.node == f"{evidence.cluster.name}-worker"
        and cost.target.namespace == item.namespace
        and cost.target.pod == obs.workload.pod
        and str(cost.pod_uid) == obs.workload.pod_uid
        and cost.window.start == obs.window_start
        and cost.window.end == end
        and cost.resolution_seconds == RESOLUTION
        and cost.allocation_query == allocation_query(int(end.timestamp()))
        and 0 <= (cost.collected_at - end).total_seconds() <= 90
        and cost.collected_at <= item.collected_at <= now
        and cost.request_cores * 1000 == request.cpu_millicores
        and cost.request_bytes == request.memory_bytes
        and costs_reconcile(cost)
        and cost.coverage.keys() == checks.keys()
        and all(
            _complete(check, end) and check.query == f"{checks[key][0]}[{SECONDS}s]"
            for key, check in cost.coverage.items()
        )
    )


def _issues(item: StoredWorkload, evidence: PlanningEvidence, now: datetime) -> list[str]:
    obs, traffic, host = evidence.observation, evidence.traffic, evidence.host
    identity = obs.workload
    issues = []
    if (
        evidence.scan_id != item.scan_id
        or evidence.workload_id != item.id
        or evidence.cluster.id != item.cluster_id
        or evidence.workload_changed
        or identity.workload_uid != str(item.deployment_uid)
        or identity.manifest_resource_version != item.resource_version
        or evidence.source_manifest_digest != item.manifest_digest
        or identity.restarts
        or not identity.image_id
    ):
        issues.append("workload_changed")
    if (
        obs.window_end - obs.window_start != timedelta(seconds=SECONDS)
        or obs.window_end.timestamp() % RESOLUTION
        or not 0 <= (obs.collected_at - obs.window_end).total_seconds() <= 30
        or not obs.collected_at <= item.collected_at <= now
        or now - obs.window_end >= MAX_AGE
    ):
        issues.append("stale_or_misaligned_window")
    if (
        traffic.completed != 1120
        or (traffic.profile is not None and "cpu_source" not in obs.coverage)
        or not 139 <= traffic.elapsed <= 145
        or traffic.end - traffic.elapsed > obs.window_start.timestamp()
        or not obs.window_end.timestamp() <= traffic.end <= obs.collected_at.timestamp()
    ):
        issues.append("unverified_load")
    if not host.healthy or host.cpu_fraction >= 0.90 or host.memory_fraction >= 0.95:
        issues.append("host_pressure")
    issues.extend(_telemetry(obs, item))
    if not _cost_valid(evidence, item, now):
        issues.append("unverified_cost")
        if evidence.cost_issue is not None and evidence.cost_issue != AllocationIssue.UNKNOWN:
            issues.append(evidence.cost_issue.value)
    return issues


def _memory(value: int) -> str:
    return f"{value // MIB}Mi" if value % MIB == 0 else str(value)


def request_diff(old: Requests, new: Requests) -> str:
    """Human review text, with no executable patch or manifest."""
    lines = ["@@ containers[name=invoice].resources.requests @@"]
    if old.cpu_millicores != new.cpu_millicores:
        lines += [f"- cpu: {old.cpu_millicores}m", f"+ cpu: {new.cpu_millicores}m"]
    if old.memory_bytes != new.memory_bytes:
        lines += [
            f"- memory: {_memory(old.memory_bytes)}",
            f"+ memory: {_memory(new.memory_bytes)}",
        ]
    return "\n".join(lines)


def analyze(
    item: StoredWorkload, evidence: PlanningEvidence | None, profile: Profile, now: datetime
) -> Decision:
    policy = POLICIES.get(profile)
    reasons = []
    details = item.details
    app = details.containers[0]
    if not policy:
        reasons.append("unknown_profile")
    if (
        item.namespace != "finops-bench"
        or item.name != "invoice"
        or len(details.containers) != 1
        or app.kind != "app"
        or app.name != "invoice"
    ):
        reasons.append("unsupported_workload")
    if details.generation != details.observed_generation or {
        details.replicas,
        details.current_replicas,
        details.available_replicas,
        details.ready_replicas,
        details.updated_replicas,
    } != {1}:
        reasons.append("unstable_or_unsupported_replicas")
    cpu, memory = app.requests.cpu_millicores, app.requests.memory_bytes
    if (
        not cpu
        or not memory
        or memory % MIB
        or (policy and (cpu < policy.cpu_floor_m or memory < policy.memory_floor_mib * MIB))
        or cpu > (app.limits.cpu_millicores or 0)
        or memory > (app.limits.memory_bytes or 0)
    ):
        reasons.append("invalid_resources")
    if not evidence:
        reasons.append("missing_evidence")
    else:
        # The fixed fan-in workload carries its own sizing policy. This applies
        # equally to the HTTP analysis endpoint and to the controlled runner.
        if evidence.traffic.profile is not None and policy and profile != "bursty":
            reasons.append("traffic_profile_mismatch")
        reasons.extend(_issues(item, evidence, now))
    candidate, derivation = None, None
    checks: list[ScalingCheck] = []
    if not reasons:
        assert (
            evidence and evidence.observation.usage and evidence.cost and policy and cpu and memory
        )
        current = Requests(cpu_millicores=cpu, memory_bytes=memory)
        usage = evidence.observation.usage
        proposed, derivation = size(current, usage, policy)
        if derivation.cpu_peak_m > cpu or derivation.memory_peak_bytes > memory:
            reasons.append("peak_exceeds_request")
        if proposed == current:
            reasons.append("no_safe_reduction")
        for hpa in details.autoscalers:
            checks.extend(
                project_scaling(hpa, app.name, details.replicas, usage, current, proposed)
            )
        if not reasons and not details.autoscalers:
            candidate = Candidate(
                id=digest(
                    [
                        evidence.evidence_id,
                        profile,
                        policy.model_dump(mode="json"),
                        current.model_dump(),
                        proposed.model_dump(),
                    ]
                ),
                current=current,
                proposed=proposed,
                diff=request_diff(current, proposed),
                estimate=compare(current, proposed, details.replicas, evidence.cost.rates),
            )
    if details.autoscalers:
        reasons.append("autoscaler_present")
    return Decision(
        status="proposed" if candidate else "abstained",
        reasons=reasons,
        workload_id=item.id,
        deployment_uid=item.deployment_uid,
        resource_version=item.resource_version,
        manifest_digest=item.manifest_digest,
        scan_id=item.scan_id,
        evidence_id=evidence.evidence_id if evidence else None,
        profile=profile,
        policy=policy,
        derivation=derivation,
        scaling_checks=checks,
        candidate=candidate,
    )


class Review(Record):
    """All normalized inputs for reproducing a historical decision offline."""

    reviewed_at: AwareDatetime
    workload: StoredWorkload
    evidence: PlanningEvidence
    decision: Decision

    def verify(self, scan_id: UUID) -> None:
        if (
            self.workload.scan_id != scan_id
            or self.evidence.scan_id != scan_id
            or self.decision
            != analyze(self.workload, self.evidence, self.decision.profile, self.reviewed_at)
        ):
            raise RuntimeError("Historical review does not reproduce")

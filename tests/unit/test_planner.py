"""Decision and failure cases with synthetic responses. No Kubernetes access."""

from datetime import timedelta
from decimal import Decimal
from statistics import fmean
from unittest.mock import call, patch
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl, ValidationError
from scripts import plan
from scripts.plan import Review, Worker, capacity
from tests.planning_data import example

from cloudshift import study
from cloudshift.config import Settings
from cloudshift.cpu import CpuEvidence
from cloudshift.evidence import UsageSamples
from cloudshift.inventory import Autoscaler, ResourceTarget
from cloudshift.main import create_app
from cloudshift.opencost import AllocationIssue, IncompleteAllocation
from cloudshift.planner import MAX_AGE, analyze, request_diff
from cloudshift.pricing import LOCAL_RATES
from cloudshift.services import QueryError
from cloudshift.sizing import (
    MIB,
    POLICIES,
    Requests,
    compare,
    percentile,
    project_scaling,
    size,
)


def test_stable_analysis_is_reproducible_and_traceable() -> None:
    scan, item, data = example()
    result = analyze(item, data, "stable", scan.collected_at)
    assert analyze(item, data, "stable", scan.collected_at + timedelta(seconds=1)) == result
    assert result.status == "proposed" and result.reasons == []
    assert result.evidence_id == data.evidence_id and result.scan_id == scan.id
    assert result.resource_version == "v1" and result.deployment_uid == item.deployment_uid
    assert result.derivation and result.derivation.cpu_percentile_m == 100
    assert result.derivation.cpu_sample_count == 23 and result.derivation.memory_sample_count == 24
    assert result.derivation.cpu_binding == result.derivation.memory_binding == "reduction_cap"
    candidate = result.candidate
    assert candidate
    assert candidate.diff.splitlines() == [
        "@@ containers[name=invoice].resources.requests @@",
        "- cpu: 500m",
        "+ cpu: 250m",
        "- memory: 256Mi",
        "+ memory: 128Mi",
    ]
    assert candidate.estimate.potential_reduction_hourly_usd == Decimal("0.00825")
    assert candidate.estimate.potential_reduction_pct == 50
    assert candidate.estimate.actual_billed_cost is None
    assert candidate.estimate.feasible_node_cost is None
    other = analyze(item, data, "latency-critical", scan.collected_at)
    assert other.candidate and other.candidate.id != candidate.id
    assert other.candidate.proposed.cpu_millicores == 400
    assert other.candidate.proposed.memory_bytes == 208 * MIB


def test_calculator_uses_all_replicas_and_gib_without_rounding_hourly_cost() -> None:
    before = Requests(cpu_millicores=500, memory_bytes=512 * MIB)
    after = Requests(cpu_millicores=250, memory_bytes=320 * MIB)
    estimate = compare(before, after, 3, LOCAL_RATES)
    assert estimate.baseline_hourly_usd.total == Decimal("0.0525")
    assert estimate.candidate_hourly_usd.total == Decimal("0.027")
    assert estimate.potential_reduction_pct == Decimal("48.57")
    with pytest.raises(ValueError):
        compare(before, before, 3, LOCAL_RATES)
    with pytest.raises(ValueError):
        compare(before, Requests(cpu_millicores=250, memory_bytes=513 * MIB), 3, LOCAL_RATES)


def test_sizing_validates_percentile_bounds_and_nonempty_samples() -> None:
    assert percentile([45, 30, 15, 60], 50) == 30
    with pytest.raises(ValueError):
        percentile([], 95)
    with pytest.raises(ValueError):
        percentile([12], 0)
    policy = POLICIES["stable"]
    for key in ("cpu_percentile", "memory_percentile", "max_reduction_pct"):
        with pytest.raises(ValidationError):
            type(policy).model_validate({**policy.model_dump(), key: 101})


def test_historical_replay_detects_input_or_scan_mismatch() -> None:
    scan, item, data = example()
    decision = analyze(item, data, "stable", scan.collected_at)
    saved = Review(reviewed_at=scan.collected_at, workload=item, evidence=data, decision=decision)
    report = Review.model_validate_json(saved.model_dump_json())
    report.verify(scan.id)
    legacy = saved.model_dump(mode="json")
    del legacy["decision"]["derivation"]["cpu_binding"]
    del legacy["decision"]["derivation"]["memory_binding"]
    Review.model_validate(legacy).verify(scan.id)
    legacy["decision"]["derivation"]["cpu_binding"] = "floor"
    with pytest.raises(RuntimeError, match="does not reproduce"):
        Review.model_validate(legacy).verify(scan.id)
    with pytest.raises(RuntimeError, match="does not reproduce"):
        report.verify(uuid4())
    report.evidence.traffic.completed -= 1
    with pytest.raises(RuntimeError, match="does not reproduce"):
        report.verify(scan.id)


def test_single_spike_survives_percentile_and_rounding() -> None:
    current = Requests(cpu_millicores=500, memory_bytes=256 * MIB)
    observations = UsageSamples(
        cpu_millicores=[10.0] * 199 + [351.1], memory_bytes=[10.0 * MIB] * 199 + [161.0 * MIB]
    )
    proposed, stats = size(current, observations, POLICIES["stable"])
    assert stats.cpu_percentile_m == 10 and stats.memory_percentile_bytes == 10 * MIB
    assert stats.cpu_binding == stats.memory_binding == "peak"
    assert proposed == Requests(cpu_millicores=360, memory_bytes=192 * MIB)
    tiny = Requests(cpu_millicores=80, memory_bytes=80 * MIB)
    samples = UsageSamples(cpu_millicores=[0.5], memory_bytes=[1024.0])
    lower, stats = size(tiny, samples, POLICIES["batch"])
    assert lower == Requests(cpu_millicores=50, memory_bytes=64 * MIB)
    assert stats.cpu_binding == stats.memory_binding == "floor"


def test_bursty_policy_and_minimal_diff() -> None:
    scan, item, data = example()
    usage = data.observation.usage
    assert usage
    usage.cpu_millicores[-1] = 320
    data.observation.measurements["cpu_usage"].value = fmean(usage.cpu_millicores) / 1000
    stable = analyze(item, data, "stable", scan.collected_at).candidate
    burst = analyze(item, data, "bursty", scan.collected_at).candidate
    assert stable and stable.proposed.cpu_millicores == 320
    assert burst and burst.proposed.cpu_millicores == 500 and "cpu" not in burst.diff
    assert "memory" not in request_diff(
        stable.current, Requests(cpu_millicores=330, memory_bytes=stable.current.memory_bytes)
    )


def autoscaler() -> Autoscaler:
    target = ResourceTarget(
        resource="cpu", container=None, utilization_percent=60, average_value=None
    )
    return Autoscaler(
        name="invoice",
        uid=uuid4(),
        resource_version="12",
        min_replicas=1,
        max_replicas=5,
        current_replicas=1,
        desired_replicas=1,
        metric_types=["Resource"],
        resource_targets=[target],
    )


def test_batch_evidence_cannot_be_reclassified_to_size_a_smaller_candidate() -> None:
    scan, item, data = example(source_cpu=True)
    data.traffic.profile = study.PROFILE
    for decision in (
        analyze(item, data, "stable", scan.collected_at),
        analyze(item, data, "batch", scan.collected_at),
        analyze(item, data, "latency-critical", scan.collected_at),
    ):
        assert decision.candidate is None and decision.reasons == ["traffic_profile_mismatch"]
    assert analyze(item, data, "unknown", scan.collected_at).reasons == ["unknown_profile"]
    assert analyze(item, data, "bursty", scan.collected_at).candidate is not None


def test_hpa_mean_uses_elapsed_cpu_time_instead_of_the_number_of_refreshes() -> None:
    # 300m for 5 seconds, 50m for 15 seconds. The time-weighted mean is 112.5m.
    source = ((3000, 1.0), (8000, 2.5), (23000, 3.25))
    usage = UsageSamples(
        cpu_millicores=[300.0, 50.0],
        memory_bytes=[100 * MIB],
        cpu_evidence=CpuEvidence(source=source, process=source, scrapes=source),
    )
    current = Requests(cpu_millicores=500, memory_bytes=256 * MIB)
    proposed = Requests(cpu_millicores=250, memory_bytes=128 * MIB)
    (check,) = project_scaling(autoscaler(), "invoice", 1, usage, current, proposed)
    assert check.current_utilization_pct == Decimal("22.50")
    assert check.proposed_utilization_pct == Decimal("45")
    assert check.projected_replicas == 1 and check.projected_peak_replicas == 2


def test_hpa_sensitivity_rejects_hidden_scale_out_and_unknown_metrics() -> None:
    scan, item, data = example()
    hpa = autoscaler()
    item.details.autoscalers.append(hpa)
    usage = data.observation.usage
    assert usage
    usage.cpu_millicores = [200.0] * 23
    data.observation.measurements["cpu_usage"].value = 0.2
    current = Requests(cpu_millicores=500, memory_bytes=256 * MIB)
    proposed = Requests(cpu_millicores=250, memory_bytes=128 * MIB)
    (check,) = project_scaling(hpa, "invoice", 1, usage, current, proposed)
    assert check.current_utilization_pct == 40 and check.proposed_utilization_pct == 80
    assert check.projected_replicas == 2
    result = analyze(item, data, "stable", scan.collected_at)
    assert result.candidate is None and result.reasons == ["autoscaler_present"]
    assert result.derivation and result.derivation.cpu_binding == "percentile_headroom"
    assert result.scaling_checks[0].projected_replicas == 2
    hpa.resource_targets.clear()
    hpa.metric_types[:] = ["External"]
    blocked = analyze(item, data, "stable", scan.collected_at)
    assert not blocked.candidate and not blocked.scaling_checks
    assert blocked.reasons == ["autoscaler_present"]


def test_autoscaler_peak_pressure_is_visible_even_when_mean_would_not_scale() -> None:
    hpa = autoscaler()
    usage = UsageSamples(cpu_millicores=[25] * 22 + [500], memory_bytes=[100 * MIB])
    current = Requests(cpu_millicores=500, memory_bytes=256 * MIB)
    proposed = Requests(cpu_millicores=250, memory_bytes=128 * MIB)
    (check,) = project_scaling(hpa, "invoice", 1, usage, current, proposed)
    assert check.autoscaler_name == hpa.name
    assert check.unconstrained_replicas == check.projected_replicas == 1
    assert check.proposed_peak_utilization_pct == 200
    assert check.unconstrained_peak_replicas == check.projected_peak_replicas == 4


def test_container_targets_only_apply_to_matching_container_and_respect_max() -> None:
    hpa = autoscaler()
    hpa.resource_targets[:] = [
        ResourceTarget(
            resource="memory", container=name, utilization_percent=10, average_value=None
        )
        for name in ("invoice", "proxy")
    ]
    usage = UsageSamples(cpu_millicores=[50], memory_bytes=[100 * MIB])
    current = Requests(cpu_millicores=500, memory_bytes=256 * MIB)
    proposed = Requests(cpu_millicores=250, memory_bytes=128 * MIB)
    (check,) = project_scaling(hpa, "invoice", 1, usage, current, proposed)
    assert check.resource == "memory" and check.projected_replicas == 5
    assert check.unconstrained_replicas == check.unconstrained_peak_replicas == 8
    assert check.projected_peak_replicas == hpa.max_replicas


def test_missing_unknown_expired_and_changed_version_all_abstain() -> None:
    scan, item, data = example()
    assert analyze(item, None, "stable", scan.collected_at).reasons == ["missing_evidence"]
    assert analyze(item, data, "unknown", scan.collected_at).reasons == ["unknown_profile"]
    stale = analyze(item, data, "stable", data.observation.window_end + MAX_AGE)
    assert not stale.candidate and "stale_or_misaligned_window" in stale.reasons
    for update in (
        {"resource_version": "v2"},
        {"scan_id": uuid4()},
        {"deployment_uid": uuid4()},
        {"manifest_digest": "0" * 64},
    ):
        result = analyze(item.model_copy(update=update), data, "stable", scan.collected_at)
        assert not result.candidate and "workload_changed" in result.reasons


@pytest.mark.parametrize(
    "case", ["reset", "memory_gap", "oversized_memory", "cpu_gap", "stale_sample", "query"]
)
def test_invalid_samples_are_reported(case: str) -> None:
    scan, item, data = example(reset=case == "reset")
    obs = data.observation
    if case == "reset":
        assert obs.usage is None and "cpu:counter_reset" in obs.issues
    elif case == "memory_gap":
        assert obs.usage
        obs.usage.memory_bytes.pop()
    elif case == "oversized_memory":
        assert obs.usage
        obs.usage.memory_bytes = [1e308] * 24
    elif case == "cpu_gap":
        obs.coverage["cpu"].sample_count -= 1
    elif case == "stale_sample":
        obs.coverage["memory"].last_sample_at = obs.window_start
    else:
        obs.coverage["cpu"].query = obs.coverage["memory"].query
    result = analyze(item, data, "stable", scan.collected_at)
    assert result.candidate is None and result.reasons == ["incomplete_telemetry"]


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("error_rate", 0.001, "unhealthy_baseline"),
        ("throttle_fraction", 0.06, "unhealthy_baseline"),
        ("oom_events", 1.0, "unhealthy_baseline"),
        ("throughput", 1.0, "unhealthy_baseline"),
        ("cpu_usage", 0.51, "unhealthy_baseline"),
        ("memory_working_set", 260 * MIB, "unhealthy_baseline"),
        ("cpu_usage", 0.4, "inconsistent_usage"),
        ("cpu_usage", 0.01, "inconsistent_usage"),
        ("memory_working_set", 220 * MIB, "inconsistent_usage"),
        ("latency_p99", None, "invalid_measurement"),
        ("cpu_request", 0.25, "resource_mismatch"),
        ("cpu_limit", 0.75, "resource_mismatch"),
        ("memory_request", 128 * MIB, "resource_mismatch"),
    ],
)
def test_unhealthy_or_inconsistent_metrics(key: str, value: float | None, reason: str) -> None:
    scan, item, data = example()
    data.observation.measurements[key].value = value
    result = analyze(item, data, "stable", scan.collected_at)
    assert result.status == "abstained" and result.candidate is None and reason in result.reasons


@pytest.mark.parametrize(
    "case", ["missing", "rate", "gap", "time", "pod", "request", "query", "cost", "allocation"]
)
def test_evidence_must_have_consistent_prices(case: str) -> None:
    scan, item, data = example()
    cost = data.cost
    assert cost
    if case == "missing":
        data = data.model_copy(update={"cost": None})
    elif case == "rate":
        cost.rates = cost.rates.model_copy(update={"version": "other"})
    elif case == "gap":
        cost.coverage.pop("cpu_rate")
    elif case == "time":
        cost.window.start -= timedelta(minutes=1)
    elif case == "pod":
        cost.pod_uid = uuid4()
    elif case == "request":
        cost.request_bytes += 1
    elif case == "query":
        cost.coverage["cpu_rate"].query = cost.coverage["memory_rate"].query
    elif case == "allocation":
        cost.allocated_core_hours *= 2
    else:
        cost.allocation_minus_request_usd += Decimal("0.0001")
    result = analyze(item, data, "stable", scan.collected_at)
    assert result.candidate is None and result.reasons == ["unverified_cost"]


@pytest.mark.parametrize(
    "change", [{"cpu_fraction": 0.9}, {"memory_fraction": 0.95}, {"healthy": False}]
)
def test_busy_host(change: dict[str, float | bool]) -> None:
    scan, item, data = example()
    unstable = data.model_copy(update={"host": data.host.model_copy(update=change)})
    result = analyze(item, unstable, "stable", scan.collected_at)
    assert not result.candidate and result.reasons == ["host_pressure"]


@pytest.mark.parametrize(
    "change", [{"elapsed": 120}, {"completed": 1119}, {"elapsed": 145, "end": 1.0}]
)
def test_incomplete_or_out_of_window_load(change: dict[str, float]) -> None:
    scan, item, data = example()
    unverified = data.model_copy(update={"traffic": data.traffic.model_copy(update=change)})
    result = analyze(item, unverified, "stable", scan.collected_at)
    assert not result.candidate and result.reasons == ["unverified_load"]


@pytest.mark.parametrize("case", ["peak_cpu", "peak_memory", "no_reduction"])
def test_excessive_peaks_and_insufficient_headroom(case: str) -> None:
    scan, item, data = example()
    usage = data.observation.usage
    assert usage
    reason = "peak_exceeds_request"
    if case == "peak_cpu":
        usage.cpu_millicores[-1] = 501
    elif case == "peak_memory":
        usage.memory_bytes[-1] = 257 * MIB
    else:
        reason = "no_safe_reduction"
        usage.cpu_millicores = [450.0] * 23
        usage.memory_bytes = [250.0 * MIB] * 24
    data.observation.measurements["cpu_usage"].value = fmean(usage.cpu_millicores) / 1000
    data.observation.measurements["memory_working_set"].value = fmean(usage.memory_bytes)
    result = analyze(item, data, "stable", scan.collected_at)
    assert not result.candidate and reason in result.reasons


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("sidecar", "unsupported_workload"),
        ("wrong_namespace", "unsupported_workload"),
        ("replicas", "unstable_or_unsupported_replicas"),
        ("missing_request", "invalid_resources"),
        ("below_floor", "invalid_resources"),
        ("partial_mib", "invalid_resources"),
        ("changed", "workload_changed"),
        ("restart", "workload_changed"),
    ],
)
def test_requires_a_single_stable_fully_specified_workload(case: str, reason: str) -> None:
    scan, item, data = example()
    app = item.details.containers[0]
    if case == "sidecar":
        item.details.containers.append(app.model_copy(update={"kind": "sidecar"}))
    elif case == "replicas":
        item = item.model_copy(
            update={"details": item.details.model_copy(update={"ready_replicas": 0})}
        )
    elif case in ("missing_request", "below_floor", "partial_mib"):
        memory = {"missing_request": None, "below_floor": 32 * MIB, "partial_mib": 256 * MIB - 1}
        item.details.containers[0] = app.model_copy(
            update={"requests": app.requests.model_copy(update={"memory_bytes": memory[case]})}
        )
    elif case == "changed":
        data = data.model_copy(update={"workload_changed": True})
    elif case == "restart":
        data.observation.workload.restarts = 1
    else:
        item = item.model_copy(update={"namespace": "other"})
    result = analyze(item, data, "stable", scan.collected_at)
    assert not result.candidate and reason in result.reasons


@pytest.mark.parametrize("case", ["valid", "unpriced", "pricing", "scope_changed"])
def test_collection_uses_one_cost_response_and_does_not_mix_clusters(case: str) -> None:
    scan, item, data = example()
    name = scan.cluster.name
    after = scan
    if case == "scope_changed":
        after = scan.model_copy(update={"cluster": scan.cluster.model_copy(update={"id": uuid4()})})
    endpoints = Settings(
        prometheus_url=HttpUrl("http://metrics.test"), opencost_url=HttpUrl("http://cost.test")
    )
    with (
        httpx2.Client(trust_env=False) as client,
        patch("scripts.plan.time") as clock,
        patch("scripts.cost.wait_for_prices"),
        patch("scripts.inventory.collect", side_effect=[scan, after]) as read_inventory,
        patch("scripts.observe.identity", return_value=data.observation.workload),
        patch("scripts.observe.drive", return_value=data.traffic) as drive,
        patch(
            "scripts.plan.worker", side_effect=[Worker(0, 0, 0.4, True), Worker(10, 8, 0.4, True)]
        ),
        patch("cloudshift.evidence.collect", return_value=data.observation) as observe,
        patch("cloudshift.main.snapshot", return_value=data.cost) as price_window,
    ):
        clock.time.return_value = data.observation.window_start.timestamp() - 30
        if case == "unpriced":
            price_window.side_effect = QueryError("service unavailable")
        if case == "pricing":
            price_window.side_effect = IncompleteAllocation(
                "private-marker", AllocationIssue.PRICING
            )
        if case == "scope_changed":
            with pytest.raises(RuntimeError, match="scope changed"):
                plan.collect(name, client, endpoints)
            return
        stored, observed = plan.collect(name, client, endpoints)
    assert read_inventory.call_args_list == [call(name), call(name, bootstrap=False)]
    drive.assert_called_once_with(name, extended=True, batch_start=None)
    observe.assert_called_once_with(
        client,
        data.observation.workload,
        data.observation.window_end.timestamp(),
        seconds=120,
        source_cpu=True,
    )
    price_window.assert_called_once()
    assert stored == scan
    decision = analyze(item, observed, "stable", scan.collected_at)
    if case == "unpriced":
        assert observed.cost is None and decision.reasons == ["unverified_cost"]
    elif case == "pricing":
        assert observed.cost is None and observed.cost_issue == AllocationIssue.PRICING
        assert decision.reasons == ["unverified_cost", "allocation_pricing"]
        assert "private-marker" not in observed.model_dump_json()
        assert decision.candidate is None
        inconsistent = observed.model_copy(update={"cost": data.cost})
        assert analyze(item, inconsistent, "stable", scan.collected_at).candidate is None
    else:
        assert observed.cost == data.cost and decision.status == "proposed"


def test_worker_pressure_uses_deltas_and_preserves_a_failed_initial_check() -> None:
    start = Worker(100, 80, 0.6, False)
    after = Worker(300, 230, 0.3, True)
    host = capacity(start, after)
    assert host.cpu_fraction == 0.25 and host.memory_fraction == 0.6 and not host.healthy
    with pytest.raises(RuntimeError):
        capacity(after, start)


def test_planner_routes_deny_inputs_and_unconfigured_database() -> None:
    path = f"/api/workloads/{uuid4()}"
    with TestClient(create_app(Settings(database_url=None))) as client:
        for body in ({"profile": "arbitrary"}, {"profile": "stable", "usage": {}}, {"replicas": 1}):
            assert client.post(path + "/analyze", json=body).status_code == 422
        assert client.post(path + "/analyze", json={}).status_code == 503
        assert client.get(path + "/evidence").status_code == 503

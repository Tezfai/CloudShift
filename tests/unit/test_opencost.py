"""Synthetic OpenCost/Prometheus contracts. The kind smoke command exercises live services."""

import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl, ValidationError
from scripts import cluster, cost

from cloudshift.config import Settings
from cloudshift.main import create_app
from cloudshift.opencost import (
    Allocation,
    AllocationIssue,
    CostSnapshot,
    IncompleteAllocation,
    Target,
    allocation_query,
    costs_reconcile,
    fetch,
    priced_window,
    reconcile,
    snapshot,
)
from cloudshift.pricing import GIB, LOCAL_RATES, price, prorate
from cloudshift.services import QueryError

TARGET = {
    "cluster": "cloudshift-123456abcdef",
    "node": "cloudshift-123456abcdef-worker",
    "namespace": "finops-bench",
    "pod": "invoice-7b678f67bd-abcde",
    "container": "invoice",
}
KEY = "/".join(TARGET.values())
UID = "00000000-1111-2222-3333-444444444444"


def invoice(end: int) -> dict[str, object]:
    start_at = datetime.fromtimestamp(end - 120, UTC).isoformat()
    end_at = datetime.fromtimestamp(end, UTC).isoformat()
    return {
        "name": KEY,
        "properties": {**TARGET, "annotations": {"ignored": "private-marker"}},
        "start": start_at,
        "end": end_at,
        "window": {"start": start_at, "end": end_at},
        "minutes": 2,
        "cpuCoreRequestAverage": 0.5,
        "cpuCores": 0.5,
        "cpuCoreHours": 0.01667,
        "ramByteRequestAverage": GIB // 4,
        "ramBytes": GIB // 4,
        "ramByteHours": 8947848.53333,
        "cpuCost": 0.00052,
        "ramCost": 0.00003,
        "totalCost": 0.00055,
        "cpuCostIdle": 0,
        "ramCostIdle": 0,
        "cpuCostAdjustment": 0,
        "ramCostAdjustment": 0,
        "networkCost": 0,
        "gpuCost": 0,
        "pvCost": 0,
        "loadBalancerCost": 0,
        "externalCost": 0,
        "sharedCost": 0,
    }


def allocation_client(body: object) -> httpx2.Client:
    return httpx2.Client(
        base_url="http://cost.test/",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=body)),
    )


def metrics_client(end: int, issue: str = "", seconds: int = 120) -> httpx2.Client:
    def handle(request: httpx2.Request) -> httpx2.Response:
        params = request.url.params
        assert int(params["time"]) == end
        expr = params["query"]
        assert expr.endswith(f"[{seconds}s]")
        labels = {"pod": TARGET["pod"], "uid": UID, "node": TARGET["node"]}
        if issue == "nil":
            labels["uid"] = "00000000-0000-0000-0000-000000000000"
        if 'resource="cpu"' in expr:
            value = "0.25" if issue == "requests" else "0.5"
        elif 'resource="memory"' in expr:
            value = str(GIB // 4)
            if issue == "identity":
                labels["uid"] = "10000000-1111-2222-3333-444444444444"
        elif "restarts" in expr:
            value = "1" if issue == "restart" else "0"
        elif "node_cpu_hourly_cost" in expr:
            value = "0.032" if issue == "pricing" else "0.031"
        elif "node_ram_hourly_cost" in expr:
            value = "0.004"
        else:
            value = "0" if issue == "target" else "1"
        values = [[end - i, value] for i in range(seconds - 2, 0, -5)]
        if issue == "gap":
            values.pop(4)
        rows = [{"metric": labels, "values": values}]
        if issue == "replicas":
            rows *= 2
        return httpx2.Response(
            200, json={"status": "success", "data": {"resultType": "matrix", "result": rows}}
        )

    return httpx2.Client(base_url="http://metrics.test/", transport=httpx2.MockTransport(handle))


def test_requests_use_gib_and_hours_without_rounding_drift() -> None:
    hourly = price(Decimal("0.5"), Decimal(GIB // 4))
    assert hourly.cpu == Decimal("0.0155")
    assert hourly.memory == Decimal("0.001")
    assert prorate(hourly, 120).total == Decimal("0.00055")
    assert price(Decimal("1.5"), Decimal(3 * GIB // 2)).total == Decimal("0.0525")
    assert LOCAL_RATES.version == "kind-usd-v1"


@pytest.mark.parametrize(
    "issue", ["requests", "pricing", "restart", "identity", "nil", "gap", "replicas", "target"]
)
def test_disagreeing_or_missing_metrics_prevent_a_result(issue: str) -> None:
    now = int(time.time())
    end = (now - 10) // 60 * 60
    with (
        allocation_client({"code": 200, "data": [{KEY: invoice(end)}]}) as oc,
        metrics_client(end, issue) as prom,
        patch("cloudshift.opencost.time.time", return_value=now),
        pytest.raises(IncompleteAllocation),
    ):
        snapshot(oc, prom)


def test_allocation_can_exceed_requests_when_use_is_higher() -> None:
    data = invoice(600)
    data.update(cpuCores=0.75, cpuCoreHours=0.025, cpuCost=0.00078, totalCost=0.00081)
    charges = reconcile(Allocation.model_validate(data), 600)
    assert charges.total == Decimal("0.00081")


def stored_cost(**fields: object) -> CostSnapshot:
    now = int(time.time())
    end = (now - 10) // 60 * 60
    row = {**invoice(end), **fields}
    with (
        allocation_client({"code": 200, "data": [{KEY: row}]}) as oc,
        metrics_client(end) as prom,
        patch("cloudshift.opencost.time.time", return_value=now),
    ):
        return snapshot(oc, prom)


def test_stored_cost_retains_independent_rounding_and_usage_above_requests() -> None:
    cost = stored_cost(cpuCores=0.5166, cpuCoreHours=0.01722, cpuCost=0.00053, totalCost=0.00057)
    observed = cost.workload_allocation_cost
    assert observed.cpu + observed.memory != observed.total
    assert cost.allocation_minus_request_usd == Decimal("0.00002")
    assert costs_reconcile(CostSnapshot.model_validate_json(cost.model_dump_json()))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("allocated_core_hours", Decimal("0.01666")),
        ("allocated_byte_hours", Decimal("8947847.53333")),
        ("allocated_core_hours", Decimal("0.1")),
        ("allocated_byte_hours", Decimal("17895697.06667")),
        ("allocation_minus_request_usd", Decimal("0.00001")),
    ],
)
def test_stored_resource_hours_and_delta_must_reconcile(field: str, value: Decimal) -> None:
    cost = stored_cost()
    assert costs_reconcile(cost)
    assert not costs_reconcile(cost.model_copy(update={field: value}))


def test_stored_charge_swaps_and_invented_totals_do_not_reconcile() -> None:
    cost = stored_cost()
    original = cost.workload_allocation_cost
    swapped = original.model_copy(update={"cpu": original.memory, "memory": original.cpu})
    assert not costs_reconcile(cost.model_copy(update={"workload_allocation_cost": swapped}))
    inflated = original.model_copy(update={"total": original.total + Decimal("0.001")})
    assert not costs_reconcile(
        cost.model_copy(
            update={
                "workload_allocation_cost": inflated,
                "allocation_minus_request_usd": Decimal("0.001"),
            }
        )
    )


def test_stored_request_components_and_local_rates_are_verified() -> None:
    cost = stored_cost()
    for field in ("hourly_request_estimate", "window_request_estimate"):
        assert not costs_reconcile(cost.model_copy(update={field: cost.workload_allocation_cost}))
    different = cost.rates.model_copy(update={"per_core_hour": Decimal("0.032")})
    assert not costs_reconcile(cost.model_copy(update={"rates": different}))


def test_large_resource_hours_retain_wire_precision() -> None:
    raw = json.dumps({"code": 200, "data": [{KEY: invoice(600)}]})
    raw = raw.replace("8947848.53333", "9007199254740993.12345")
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, content=raw.encode()))
    with httpx2.Client(base_url="http://cost.test/", transport=transport) as client:
        row = fetch(client, allocation_query(600))
    assert row.ramByteHours == Decimal("9007199254740993.12345")


def test_duplicate_wire_fields_do_not_silently_replace_costs() -> None:
    raw = json.dumps({"code": 200, "data": [{KEY: invoice(600)}]})
    raw = raw.replace('"cpuCost":', '"cpuCost": 7, "cpuCost":')
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, content=raw.encode()))
    with (
        httpx2.Client(base_url="http://cost.test/", transport=transport) as client,
        pytest.raises(IncompleteAllocation, match="Invalid OpenCost response"),
    ):
        fetch(client, allocation_query(600))


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("minutes", 1),
        ("start", "1970-01-01T00:09:00Z"),
        ("cpuCoreHours", 0.01),
        ("ramByteHours", 0.00833),
        ("cpuCost", 0.00051),
        ("ramCost", 0),
        ("totalCost", 0.00065),
        ("cpuCores", 0.25),
        ("ramByteRequestAverage", 0),
    ],
)
def test_refuse_partial_or_wrongly_priced_allocations(field: str, bad_value: object) -> None:
    data = invoice(600)
    data[field] = bad_value
    with pytest.raises(IncompleteAllocation):
        reconcile(Allocation.model_validate(data), 600)


@pytest.mark.parametrize(
    "body",
    [
        {"code": 200, "data": []},
        {"code": 200, "data": [{}, {}]},
        {"code": 200, "data": [{KEY: invoice(600)}], "warnings": ["partial"]},
        {"code": 200, "data": [{KEY: invoice(600), "other/finops-bench/another/invoice": {}}]},
        {"code": 200, "data": [{KEY: {**invoice(600), "name": "another"}}]},
        {"code": 200, "data": [{KEY: {**invoice(600), "totalCost": "NaN"}}]},
        {"code": 200, "data": [{KEY: {**invoice(600), "cpuCost": -1}}]},
        {"code": 200, "data": [{KEY: {**invoice(600), "sharedCost": 0.0001}}]},
        {"code": 200, "data": [{KEY: {"cpuCost": 0.0}}]},
    ],
)
def test_malformed_or_ambiguous_response_fails_closed(body: object) -> None:
    with allocation_client(body) as oc, pytest.raises(IncompleteAllocation):
        fetch(oc, allocation_query(600))


def test_only_retry_service_failures_with_bounded_backoff() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/allocation"
        assert request.url.params["window"] == "480,600"
        assert request.url.params["shareIdle"] == "false"
        return httpx2.Response(503, text="private-marker")

    with (
        httpx2.Client(base_url="http://cost.test/", transport=httpx2.MockTransport(fail)) as client,
        patch("cloudshift.services.time.sleep") as delay,
        pytest.raises(QueryError, match="three retries") as exc,
    ):
        fetch(client, allocation_query(600))
    assert [call.args[0] for call in delay.call_args_list] == [0.25, 0.5, 1.0]
    assert "private-marker" not in str(exc.value)


def test_late_trial_cost_reuses_the_same_five_minute_window() -> None:
    end = (int(time.time()) - 11) // 60 * 60
    start = datetime.fromtimestamp(end - 300, UTC).isoformat()
    complete = invoice(end)
    complete.update(
        start=start,
        window={"start": start, "end": complete["end"]},
        minutes=5,
        cpuCoreHours=0.04167,
        ramByteHours=22369621.33333,
        cpuCost=0.00129,
        ramCost=0.00008,
        totalCost=0.00138,
    )
    partial = dict(complete)
    partial.update(
        end=datetime.fromtimestamp(end - 60, UTC).isoformat(),
        minutes=4,
        cpuCoreHours=0.03333,
        ramByteHours=17895697.06667,
        cpuCost=0.00103,
        ramCost=0.00007,
        totalCost=0.00110,
    )
    replies = iter([{}, {KEY: partial}, {KEY: complete}])

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert dict(request.url.params) == allocation_query(end, 300)
        return httpx2.Response(200, json={"code": 200, "data": [next(replies)]})

    with (
        httpx2.Client(base_url="http://cost.test/", transport=httpx2.MockTransport(handle)) as oc,
        metrics_client(end, seconds=300) as prom,
        patch("cloudshift.opencost.time.sleep") as sleep,
    ):
        result = priced_window(
            oc, prom, TARGET["namespace"], end, 300, trial_target=Target.model_validate(TARGET)
        )
    assert [c.args for c in sleep.call_args_list] == [(5,), (5,)]
    assert result.workload_allocation_cost.total == Decimal("0.00138")
    assert result.window.start.timestamp() == end - 300
    assert str(result.pod_uid) == UID
    assert all(c.sample_count == 60 for c in result.coverage.values())


@pytest.mark.parametrize(
    ("issue", "expected", "delays"),
    [
        ("absent", AllocationIssue.MISSING, 3),
        ("pricing", AllocationIssue.PRICING, 0),
        ("identity", AllocationIssue.IDENTITY, 0),
        ("missed_scrape", AllocationIssue.COVERAGE, 0),
        ("duplicate", AllocationIssue.AMBIGUOUS, 0),
        ("shifted", AllocationIssue.WINDOW, 0),
        ("stale", AllocationIssue.STALE, 0),
    ],
)
def test_trial_retry_stops_on_conflicts_or_expiry(
    issue: str, expected: AllocationIssue, delays: int
) -> None:
    end = (int(time.time()) - 11) // 60 * 60
    row = invoice(end)
    rows = {KEY: row}
    target = Target.model_validate(TARGET)
    if issue == "absent":
        rows.clear()
    elif issue == "pricing":
        row["totalCost"] = 0
    elif issue == "identity":
        target.pod = "invoice-12345-other"
    elif issue == "duplicate":
        rows["other/finops-bench/another/invoice"] = row
    elif issue == "shifted":
        row["window"] = invoice(end - 60)["window"]
    elif issue == "stale":
        end -= 120
    with (
        allocation_client({"code": 200, "data": [rows]}) as oc,
        metrics_client(end, "gap" if issue == "missed_scrape" else "") as prom,
        patch("cloudshift.opencost.time.sleep") as sleep,
        pytest.raises(IncompleteAllocation) as exc,
    ):
        priced_window(oc, prom, target.namespace, end, 120, trial_target=target)
    assert exc.value.issue == expected
    assert sleep.call_count == delays
    if issue == "missed_scrape":
        assert exc.value.metric == "cpu_request" and exc.value.sample_count == 23


def test_unconfigured_api_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCOST_URL", "http://cost.test/?query=private-marker")
    with pytest.raises(ValidationError) as exc:
        Settings()
    assert "private-marker" not in str(exc.value)
    with TestClient(create_app(Settings(opencost_url=None, prometheus_url=None))) as client:
        assert client.get("/health/live").status_code == 200
        error = client.get("/v1/costs/invoice")
        assert error.status_code == 503 and error.headers["cache-control"] == "no-store"


def test_cost_api_exposes_provenance_and_keeps_billing_unavailable() -> None:
    now = int(time.time())
    end = (now - 10) // 60 * 60
    config = Settings(
        opencost_url=HttpUrl("http://cost.test"), prometheus_url=HttpUrl("http://metrics.test")
    )
    oc = allocation_client({"code": 200, "data": [{KEY: invoice(end)}]})
    prom = metrics_client(end)
    with (
        TestClient(create_app(config)) as client,
        patch("cloudshift.opencost.time.time", return_value=now),
        patch("cloudshift.main.httpx2.Client", side_effect=[oc, prom]),
    ):
        result = client.get("/v1/costs/invoice")
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert "private-marker" not in result.text
    body = result.json()
    assert body["pod_uid"] == UID
    assert body["rates"]["source"] == "synthetic"
    assert body["workload_allocation_cost"]["total"] == "0.00055"
    assert Decimal(body["allocation_minus_request_usd"]) == 0
    assert body["actual_billed_cost"] is None and body["feasible_node_cost"] is None
    assert all(check["sample_count"] == 24 for check in body["coverage"].values())


def test_even_complete_data_expires_during_slow_collection() -> None:
    with (
        allocation_client({"code": 200, "data": [{KEY: invoice(600)}]}) as oc,
        metrics_client(600) as prom,
        patch("cloudshift.opencost.time.time", return_value=615),
        pytest.raises(IncompleteAllocation, match="Stale"),
    ):
        snapshot(oc, prom)


@pytest.mark.parametrize("failed", ["opencost", "prometheus"])
def test_allocation_outage_identifies_the_service_without_storing_response_text(
    failed: str,
) -> None:
    now = int(time.time())
    end = (now - 10) // 60 * 60
    body = {"code": 200, "data": [{KEY: invoice(end)}]}
    with (
        allocation_client(body) as oc,
        metrics_client(end) as prom,
        patch("cloudshift.opencost.time.time", return_value=now),
        patch(
            "cloudshift.opencost.read" if failed == "opencost" else "cloudshift.opencost.query",
            side_effect=QueryError("private-marker"),
        ),
        pytest.raises(IncompleteAllocation) as exc,
    ):
        snapshot(oc, prom)
    assert exc.value.issue == (
        AllocationIssue.SERVICE if failed == "opencost" else AllocationIssue.METRICS
    )
    assert exc.value.metric == (None if failed == "opencost" else "cpu_request")
    assert "private-marker" not in str(exc.value)


def test_api_redacts_allocation_exceptions_and_keeps_the_safe_category() -> None:
    config = Settings(
        opencost_url=HttpUrl("http://cost.test"), prometheus_url=HttpUrl("http://metrics.test")
    )
    with (
        TestClient(create_app(config)) as client,
        patch(
            "cloudshift.main.snapshot",
            side_effect=IncompleteAllocation("private-marker", AllocationIssue.PRICING),
        ),
    ):
        response = client.get("/v1/costs/invoice")
    assert response.status_code == 503 and response.json() == {"detail": "allocation_pricing"}
    assert "private-marker" not in response.text


def test_api_redacts_monitoring_errors() -> None:
    config = Settings(
        opencost_url=HttpUrl("http://cost.test"), prometheus_url=HttpUrl("http://metrics.test")
    )
    with (
        TestClient(create_app(config)) as client,
        patch("cloudshift.main.snapshot", side_effect=QueryError("private-marker")),
    ):
        response = client.get("/v1/costs/invoice")
    assert response.status_code == 503
    assert "private-marker" not in response.text


def test_reject_modified_chart_before_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cluster, "ROOT", tmp_path)
    cache = tmp_path / ".local" / "opencost"
    cache.mkdir(parents=True)
    (cache / f"opencost-{cost.CHART_VERSION}.tgz").write_bytes(b"bad archive")
    with pytest.raises(RuntimeError, match="checksum"):
        cost.fetch_chart()

import math
import threading
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from benchmarks.workloads.invoice import invoice
from pydantic import ValidationError
from scripts import cluster, observe

from cloudshift.evidence import LATENCY_BOUNDS, Identity, collect, coverage
from cloudshift.prometheus import PrometheusSettings, QueryError, Series, query


def test_smoke_never_removes_an_existing_cluster() -> None:
    with (
        patch.object(cluster, "execute", side_effect=SystemExit("already active")),
        patch.object(cluster, "remove") as remove,
        pytest.raises(SystemExit, match="already active"),
        observe.managed_cluster(disposable=True),
    ):
        pytest.fail("Existing cluster must block smoke")
    remove.assert_not_called()


def test_failure_only_tears_down_own_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "active"
    monkeypatch.setattr(cluster, "OWNER", marker)
    with (
        patch.object(cluster, "execute", return_value="cloudshift-aaaaaaaaaaaa"),
        patch.object(cluster, "remove") as remove,
        pytest.raises(RuntimeError, match="failed"),
        observe.managed_cluster(disposable=True) as name,
    ):
        marker.write_text("cloudshift-bbbbbbbbbbbb")
        raise RuntimeError("collection failed")
    remove.assert_called_once_with(name)
    assert cluster.active_cluster() == "cloudshift-bbbbbbbbbbbb"


def counter(metric: str) -> float:
    value = invoice.REGISTRY.get_sample_value(metric)
    assert value is not None
    return value


def test_business_metrics_exclude_probes_and_count_actual_failures() -> None:
    initial = counter("http_requests_total")
    failures = counter("http_request_errors_total")
    count = counter("http_request_duration_seconds_count")
    with HTTPServer(("127.0.0.1", 0), invoice.Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx2.Client(
                base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False
            ) as client:
                assert client.get("/healthz").status_code == 200
                assert client.get("/invoice").status_code == 200
                with patch.object(invoice, "calculate_invoice", side_effect=ValueError("internal")):
                    failed = client.get("/invoice")
                    assert failed.status_code == 500
                    assert "internal" not in failed.text
                metrics = client.get("/metrics")
                assert metrics.status_code == 200
                assert "http_request_duration_seconds_bucket" in metrics.text
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert counter("http_requests_total") - initial == 2
    assert counter("http_request_errors_total") - failures == 1
    assert counter("http_request_duration_seconds_count") - count == 2


def samples(value: float = 1.0) -> list[tuple[float, float]]:
    return [(float(t), value) for t in range(64, 100, 5)]


def test_coverage_checks_real_histogram_boundaries() -> None:
    query_text = "http_request_duration_seconds_bucket{}[40s]"
    rows = [
        Series(metric={"le": s.labels["le"]}, values=samples())
        for family in invoice.REGISTRY.collect()
        for s in family.samples
        if s.name == "http_request_duration_seconds_bucket"
    ]
    assert not coverage(query_text, rows, 100).issues
    rows[-1].metric["le"] = "4.0"
    assert "invalid_histogram_buckets" in coverage(query_text, rows, 100).issues


@pytest.mark.parametrize("issue", ["out_of_order", "misaligned", "missing"])
def test_histogram_samples_must_be_cumulative_and_scraped_together(issue: str) -> None:
    rows = [Series(metric={"le": str(b)}, values=samples()) for b in sorted(LATENCY_BOUNDS)]
    first = rows[0].values
    assert first
    if issue == "missing":
        first.pop()
    elif issue == "misaligned":
        first[-1] = (99.5, 1)
    else:
        first[-1] = (99, 2)
    report = coverage("http_request_duration_seconds_bucket{}[40s]", rows, 100)
    assert "inconsistent_histogram" in report.issues


@pytest.mark.parametrize(
    ("expression", "points", "issue"),
    [
        ("up{}", samples(0), "target_down"),
        ("container_last_seen{}", samples(25), "stale_container_stats"),
        ("container_last_seen{}", samples(200), "stale_container_stats"),
        ("kube_pod_container_status_restarts_total{}", samples(), "container_restarted"),
        ("kube_pod_container_resource_requests{}", [*samples()[:-1], (99, 2)], "resource_changed"),
        ("http_requests_total{}", [*samples()[:-1], (99, 0)], "counter_reset"),
        ("container_oom_events_total{}", [*samples()[:-1], (99, 0)], "counter_reset"),
        ("counter", samples()[:-3], "stale"),
        ("counter", samples()[1:], "scrape_gap"),
        ("counter", [*samples()[:-1], (95, 1)], "scrape_gap"),
        ("counter", [*samples(), (100, 1)], "excess_samples"),
        ("counter", samples()[:3] + samples()[4:], "scrape_gap"),
        ("counter", samples(-1), "negative_sample"),
        ("counter", samples(float("nan")), "nonfinite"),
        ("counter", [], "missing_samples"),
    ],
)
def test_invalid_samples_are_explicit(
    expression: str, points: list[tuple[float, float]], issue: str
) -> None:
    result = coverage(expression, [Series(metric={}, values=points)], 100)
    assert issue in result.issues
    assert result.missing_sample_ratio == max(0, 1 - len(points) / 8)


def test_absent_series_cannot_pass_as_zero() -> None:
    result = coverage("metric", [], 100)
    assert result.sample_count == 0
    assert result.missing_sample_ratio == 1
    assert "unexpected_series_count" in result.issues


def test_retry_transport_and_server_errors_only() -> None:
    calls = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url)
        if len(calls) == 1:
            raise httpx2.ConnectError("offline")
        return httpx2.Response(503 if len(calls) == 2 else 400)

    with (
        httpx2.Client(base_url="http://test/", transport=httpx2.MockTransport(respond)) as client,
        patch("cloudshift.services.time.sleep") as sleep,
        pytest.raises(QueryError, match="400"),
    ):
        query(client, "up", 100)
    assert len(calls) == 3 and sleep.call_count == 2


@pytest.mark.parametrize(
    "body",
    [
        b"bad json",
        b'{"status":"success","warnings":["partial"],"warnings":[],"data":{"resultType":"vector","result":[]}}',
        b'{"status":"success","data":{"resultType":"vector","result":[{"metric":{},"value":[100,true]}]}}',
        b'{"status":"success","data":{"resultType":"vector","result":[{"metric":{},"value":[true,"1"]}]}}',
        b'{"status":"success","data":{"resultType":"vector","result":[{"metric":{},"values":[[100,"1"]]}]}}',
        b'{"status":"success","data":{"resultType":"vector","result":[{"metric":{},"value":[100,"1"],"values":[]}]}}',
        b'{"status":"success","data":{"resultType":"matrix","result":[]}}',
        b'{"status":"success","warnings":["partial"],"data":{"resultType":"vector","result":[]}}',
    ],
)
def test_invalid_or_partial_response_is_rejected(body: bytes) -> None:
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, content=body))
    with (
        httpx2.Client(base_url="http://test/", transport=transport) as client,
        pytest.raises(QueryError),
    ):
        query(client, "up", 100)


def test_url_rejects_embedded_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROMETHEUS_URL", "http://example.invalid/?key=private-marker")
    with pytest.raises(ValidationError) as exc:
        PrometheusSettings()
    assert "private-marker" not in str(exc.value)


def test_observation_rejects_stale_window_and_undefined_latency() -> None:
    identity = Identity(
        workload_uid="x",
        manifest_resource_version="3",
        pod="invoice-abc",
        pod_uid="ace-123",
        image_id="image",
        restarts=0,
    )

    def fake_query(
        client: httpx2.Client, expression: str, end: float, *, matrix: bool = False
    ) -> list[Series]:
        assert end == 100
        if not matrix:
            if "avg_over_time" in expression:
                return [Series(metric={}, value=(end - 5, 1))]
            if "kube_pod_container_resource_requests" in expression:
                return [Series(metric={}, value=(end, 2))]
            return [
                Series(
                    metric={}, value=(end, math.nan if "histogram_quantile" in expression else 1)
                )
            ]
        if "duration_seconds_bucket" in expression:
            return [Series(metric={"le": str(b)}, values=samples()) for b in LATENCY_BOUNDS]
        if expression.startswith("http_requests_total"):
            return [Series(metric={}, values=samples(2))]
        return [Series(metric={}, values=samples(0) if "restarts" in expression else samples())]

    with httpx2.Client() as client, patch("cloudshift.evidence.query", side_effect=fake_query):
        report = collect(client, identity, 100)
    assert report.measurements["latency_p95"].value is None
    assert "latency_p95:invalid_measurement" in report.issues
    assert "memory_working_set:misaligned_measurement" in report.issues
    assert "cpu_request:inconsistent_gauge" in report.issues
    assert "cpu_usage:inconsistent_rate" in report.issues
    assert "throughput:inconsistent_rate" in report.issues
    assert "latency:request_count_mismatch" in report.issues
    assert "stale_or_future_window" in report.issues
    assert not report.usable

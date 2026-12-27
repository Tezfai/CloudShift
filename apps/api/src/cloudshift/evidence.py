"""A short, attributable observation for one stable invoice pod on the local fixture."""

import math
import time
from datetime import UTC, datetime
from itertools import pairwise
from typing import Literal

import httpx2
from pydantic import AwareDatetime, BaseModel, Field, FiniteFloat

from cloudshift.prometheus import Series, query

INTERVAL = 5
MIN_GAP = INTERVAL / 2
MAX_GAP = 1.5 * INTERVAL
WINDOW = 40
LATENCY_BOUNDS = frozenset(
    (
        0.00025,
        0.0005,
        0.00075,
        0.001,
        0.0015,
        0.002,
        0.003,
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        1.0,
        math.inf,
    )
)


class Traffic(BaseModel):
    completed: int
    elapsed: FiniteFloat
    end: FiniteFloat


class Identity(BaseModel):
    workload_uid: str
    manifest_resource_version: str
    pod: str = Field(pattern=r"^invoice-[a-z0-9-]+$")
    pod_uid: str = Field(pattern=r"^[a-f0-9-]+$")
    image_id: str
    restarts: int


class Coverage(BaseModel):
    query: str
    series_count: int
    sample_count: int
    missing_sample_ratio: float
    last_sample_at: AwareDatetime | None
    issues: list[str]


class Measurement(BaseModel):
    unit: str
    query: str
    value: FiniteFloat | None


class UsageSamples(BaseModel):
    """CPU deltas per actual scrape interval and memory working-set samples."""

    cpu_millicores: list[FiniteFloat]
    memory_bytes: list[FiniteFloat]


class Observation(BaseModel):
    source: Literal["prometheus"] = "prometheus"
    workload: Identity
    window_start: AwareDatetime
    window_end: AwareDatetime
    collected_at: AwareDatetime
    scrape_interval_seconds: int = INTERVAL
    coverage: dict[str, Coverage]
    measurements: dict[str, Measurement]
    usage: UsageSamples | None = None
    issues: list[str]

    @property
    def usable(self) -> bool:
        return not self.issues


def coverage(expression: str, rows: list[Series], end: float, *, seconds: int = WINDOW) -> Coverage:
    """Inspect actual samples. A range query with a fixed step can conceal missed scrapes."""
    issues: set[str] = set()
    expected = seconds // INTERVAL
    metric = expression.partition("{")[0]
    if metric == "http_request_duration_seconds_bucket":
        try:
            buckets = {float(row.metric["le"]): row.values or [] for row in rows}
        except (KeyError, ValueError):
            buckets = {}
        if len(rows) != len(LATENCY_BOUNDS) or buckets.keys() != LATENCY_BOUNDS:
            issues.add("invalid_histogram_buckets")
        else:
            # Histogram quantiles can hide invalid cumulative buckets by
            # repairing the input. Check the original samples before trusting it.
            for low, high in pairwise(sorted(buckets)):
                left, right = buckets[low], buckets[high]
                if len(left) != len(right) or any(
                    t1 != t2 or v1 > v2 for (t1, v1), (t2, v2) in zip(left, right, strict=True)
                ):
                    issues.add("inconsistent_histogram")
                    break
    elif len(rows) != 1:
        issues.add("unexpected_series_count")
    lengths = []
    latest = []
    for row in rows:
        points = row.values or []
        lengths.append(len(points))
        if len(points) > expected:
            issues.add("excess_samples")
        if not points:
            issues.add("empty")
            continue
        times = [t for t, _ in points]
        if not all(math.isfinite(t) and end - seconds < t <= end for t in times):
            issues.add("outside_window")
            continue
        latest.append(times[-1])
        if end - times[-1] > MAX_GAP:
            issues.add("stale")
        if times[0] - (end - seconds) > MAX_GAP or any(
            not MIN_GAP <= b - a <= MAX_GAP for a, b in pairwise(times)
        ):
            issues.add("scrape_gap")
        if any(not math.isfinite(value) for _, value in points):
            issues.add("nonfinite")
        if any(value < 0 for _, value in points):
            issues.add("negative_sample")
        if metric.endswith(("_total", "_bucket")) and any(
            b < a for (_, a), (_, b) in pairwise(points)
        ):
            issues.add("counter_reset")
        if (
            expression.startswith("kube_pod_container_resource_")
            and len({v for _, v in points}) > 1
        ):
            issues.add("resource_changed")
        if expression.startswith("up{") and any(value != 1 for _, value in points):
            issues.add("target_down")
        if expression.startswith("container_last_seen{") and any(
            not -INTERVAL <= t - value <= 4 * INTERVAL for t, value in points
        ):
            issues.add("stale_container_stats")
        if expression.startswith("kube_pod_container_status_restarts_total") and any(
            value != 0 for _, value in points
        ):
            issues.add("container_restarted")
    samples = min(lengths, default=0)
    missing = max(0, expected - samples) / expected
    if missing:
        issues.add("missing_samples")
    return Coverage(
        query=expression,
        series_count=len(rows),
        sample_count=samples,
        missing_sample_ratio=missing,
        last_sample_at=datetime.fromtimestamp(min(latest), UTC) if latest else None,
        issues=sorted(issues),
    )


def selectors(identity: Identity) -> dict[str, str]:
    target = f'namespace="finops-bench",pod="{identity.pod}",container="invoice"'
    cadvisor = f'job="kubelet",{target}'
    state = f'job="kube-state-metrics",{target},uid="{identity.pod_uid}"'
    app = 'job="invoice",namespace="finops-bench",service="invoice"'
    expressions = {
        "cpu": f'container_cpu_usage_seconds_total{{{cadvisor},cpu="total"}}',
        "memory": f"container_memory_working_set_bytes{{{cadvisor}}}",
        "throttled": f"container_cpu_cfs_throttled_periods_total{{{cadvisor}}}",
        "periods": f"container_cpu_cfs_periods_total{{{cadvisor}}}",
        "oom": f"container_oom_events_total{{{cadvisor}}}",
        "last_seen": f"container_last_seen{{{cadvisor}}}",
        "restarts": f"kube_pod_container_status_restarts_total{{{state}}}",
        "requests": f"http_requests_total{{{app}}}",
        "errors": f"http_request_errors_total{{{app}}}",
        "latency": f"http_request_duration_seconds_bucket{{{app}}}",
    }
    for job in ("invoice", "kube-state-metrics", "kubelet"):
        expressions[f"up_{job}"] = f'up{{job="{job}"}}'
    for kind in ("request", "limit"):
        for resource, unit in (("cpu", "core"), ("memory", "byte")):
            expressions[f"{resource}_{kind}"] = (
                f'kube_pod_container_resource_{kind}s{{{state},resource="{resource}",unit="{unit}"}}'
            )
    return expressions


def queries(raw: dict[str, str], seconds: int = WINDOW) -> dict[str, tuple[str, str]]:
    def rate(key: str) -> str:
        return f"rate({raw[key]}[{seconds}s])"

    throughput = rate("requests")
    results = {
        "cpu_usage": ("cores", rate("cpu")),
        "memory_working_set": ("bytes", f"avg_over_time({raw['memory']}[{seconds}s])"),
        "throttle_fraction": ("fraction", f"{rate('throttled')} / {rate('periods')}"),
        "oom_events": ("count", f"increase({raw['oom']}[{seconds}s])"),
        "throughput": ("requests/second", throughput),
        "error_rate": ("fraction", f"{rate('errors')} / {throughput}"),
        "restarts": ("count", raw["restarts"]),
    }
    for kind in ("request", "limit"):
        for resource, unit in (("cpu", "cores"), ("memory", "bytes")):
            key = f"{resource}_{kind}"
            results[key] = (unit, raw[key])
    for percentile in (50, 95, 99):
        results[f"latency_p{percentile}"] = (
            "seconds",
            f"histogram_quantile({percentile / 100}, sum by (le) ({rate('latency')}))",
        )
    return results


def collect(
    client: httpx2.Client, identity: Identity, end: float, *, seconds: int = WINDOW
) -> Observation:
    if seconds < 2 * INTERVAL or seconds % INTERVAL:
        raise ValueError("Expected a window of at least two whole scrape intervals")
    raw = selectors(identity)
    cpu: list[float] = []
    memory: list[float] = []
    inputs: dict[str, Coverage] = {}
    gauges: dict[str, float] = {}
    rate_bounds: dict[str, tuple[float, float]] = {}
    requests: list[tuple[float, float]] = []
    histogram_total: list[tuple[float, float]] = []
    results: dict[str, Measurement] = {}
    issues: list[str] = []
    for key, selector in raw.items():
        expression = f"{selector}[{seconds}s]"
        rows = query(client, expression, end, matrix=True)
        inputs[key] = coverage(expression, rows, end, seconds=seconds)
        issues.extend(f"{key}:{issue}" for issue in inputs[key].issues)
        if inputs[key].issues:
            continue
        points = rows[0].values or []
        if key in ("cpu", "requests"):
            # With no resets, edge extrapolation can only place the window
            # rate between the full-window and sampled-span mean rates.
            (start, first), (stop, last) = points[0], points[-1]
            delta = last - first
            metric = "cpu_usage" if key == "cpu" else "throughput"
            rate_bounds[metric] = (delta / seconds, delta / (stop - start))
        if key == "restarts" or key.endswith(("_request", "_limit")):
            gauges[key] = points[-1][1]
        elif key == "requests":
            requests = points
        elif key == "latency":
            histogram_total = next(
                row.values or [] for row in rows if float(row.metric["le"]) == math.inf
            )
        elif key == "cpu":
            for (t0, v0), (t1, v1) in pairwise(points):
                rate = (v1 - v0) * 1000 / (t1 - t0)
                if rate < 0 or not math.isfinite(rate):
                    issues.append("cpu:invalid_delta")
                    break
                cpu.append(rate)
        elif key == "memory":
            memory = [value for _, value in points]
    # The single-threaded fixture records a latency for every completed invoice.
    if requests and histogram_total and requests != histogram_total:
        issues.append("latency:request_count_mismatch")
    for key, (unit, expression) in queries(raw, seconds).items():
        values = query(client, expression, end)
        point = values[0].value if len(values) == 1 else None
        value = point[1] if point and math.isfinite(point[1]) else None
        if value is None or value < 0 or (unit == "fraction" and value > 1):
            issues.append(f"{key}:invalid_measurement")
        elif point and not math.isclose(point[0], end, rel_tol=0, abs_tol=0.001):
            # Prometheus evaluation instants have millisecond precision.
            issues.append(f"{key}:misaligned_measurement")
        elif key in gauges and value != gauges[key]:
            issues.append(f"{key}:inconsistent_gauge")
        elif key in rate_bounds:
            low, high = rate_bounds[key]
            # Allow for subtracting floating-point epoch timestamps.
            if value < low * (1 - 1e-7) or value > high * (1 + 1e-7):
                issues.append(f"{key}:inconsistent_rate")
        results[key] = Measurement(query=expression, unit=unit, value=value)
    if not results["throughput"].value:
        issues.append("no_traffic")
    if identity.restarts:
        issues.append("container_restarted")
    collected = time.time()
    if not 0 <= collected - end <= 30:
        issues.append("stale_or_future_window")
    return Observation(
        workload=identity,
        window_start=datetime.fromtimestamp(end - seconds, UTC),
        window_end=datetime.fromtimestamp(end, UTC),
        collected_at=datetime.fromtimestamp(collected, UTC),
        coverage=inputs,
        measurements=results,
        usage=UsageSamples(cpu_millicores=cpu, memory_bytes=memory) if not issues else None,
        issues=issues,
    )

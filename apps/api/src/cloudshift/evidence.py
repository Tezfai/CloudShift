"""A short, attributable observation for one stable invoice pod on the local fixture."""

import math
import re
import time
from datetime import UTC, datetime
from itertools import pairwise
from statistics import fmean
from typing import Annotated, Literal

import httpx2
from pydantic import AwareDatetime, BaseModel, Field, StrictInt

from cloudshift.cpu import MAX_SOURCE_GAP, CpuEvidence, trace, valid_counter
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


# Wire-format conversions belong in the adapters. Persisted observations must
# contain numbers, never flags or strings that happen to convert to numbers.
Sample = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class Traffic(BaseModel):
    completed: StrictInt
    elapsed: Sample
    end: Sample
    profile: Literal["invoice-32768-fan-in-v1"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class Identity(BaseModel):
    workload_uid: str
    manifest_resource_version: str
    pod: str = Field(pattern=r"^invoice-[a-z0-9-]+$")
    pod_uid: str = Field(pattern=r"^[a-f0-9-]+$")
    image_id: str
    restarts: StrictInt


class Coverage(BaseModel):
    query: str
    series_count: StrictInt
    sample_count: StrictInt
    missing_sample_ratio: Sample
    last_sample_at: AwareDatetime | None
    issues: list[str]


class Measurement(BaseModel):
    unit: str
    query: str
    value: Sample | None


class UsageSamples(BaseModel):
    """CPU per distinct source interval (per scrape on legacy records) and working set."""

    cpu_millicores: list[Sample]
    memory_bytes: list[Sample]
    # Omit absent timestamps so historical planning evidence keeps its original digest.
    cpu_scrape_offsets_ms: list[StrictInt] | None = Field(
        default=None, exclude_if=lambda offsets: offsets is None
    )
    cpu_evidence: CpuEvidence | None = Field(default=None, exclude_if=lambda value: value is None)


class Observation(BaseModel):
    source: Literal["prometheus"] = "prometheus"
    workload: Identity
    window_start: AwareDatetime
    window_end: AwareDatetime
    collected_at: AwareDatetime
    scrape_interval_seconds: StrictInt = INTERVAL
    coverage: dict[str, Coverage]
    measurements: dict[str, Measurement]
    usage: UsageSamples | None = None
    issues: list[str]

    @property
    def usable(self) -> bool:
        return not self.issues


def consistent_usage(
    obs: Observation, seconds: int, values: dict[str, float], *, require_timing: bool = False
) -> bool:
    """Reconcile avg_over_time and the feasible range of Prometheus counter extrapolation."""
    usage = obs.usage
    if not usage or not math.isclose(fmean(usage.memory_bytes), values["memory_working_set"]):
        return False
    rates = usage.cpu_millicores
    offsets = usage.cpu_scrape_offsets_ms
    if usage.cpu_evidence is not None:
        source = usage.cpu_evidence
        try:
            if rates != source.rates(seconds):
                return False
        except ValueError:
            return False
        if offsets != [t for t, _ in source.scrapes]:
            return False
        for key, points in (
            ("cpu", source.scrapes),
            ("cpu_source", source.source),
            ("process_cpu", source.process),
        ):
            check = obs.coverage.get(key)
            if (
                not check
                or not check.last_sample_at
                or check.sample_count != len(points)
                or round((check.last_sample_at - obs.window_start).total_seconds() * 1000)
                != points[-1][0]
            ):
                return False
        (start, a), (finish, b) = source.source[0], source.source[-1]
        low, high = (b - a) * 1000 / seconds, (b - a) * 1_000_000 / (finish - start)
    elif "cpu_source" in obs.coverage:
        return False
    elif offsets is None:
        # Older records contain interval rates only. Bound both edge gaps conservatively.
        if require_timing or seconds <= 2 * MAX_GAP:
            return False
        total = math.fsum(rates)
        low = total * MIN_GAP / seconds
        high = min(max(rates), total * MAX_GAP / (seconds - 2 * MAX_GAP))
    else:
        last = obs.coverage["cpu"].last_sample_at
        if (
            len(offsets) != len(rates) + 1
            or not 0 < offsets[0] <= MAX_GAP * 1000
            or not 0 <= seconds * 1000 - offsets[-1] <= MAX_GAP * 1000
            or last is None
            or offsets[-1] != round((last - obs.window_start).total_seconds() * 1000)
        ):
            return False
        gaps = [(b - a) / 1000 for a, b in pairwise(offsets)]
        if any(not MIN_GAP <= gap <= MAX_GAP for gap in gaps):
            return False
        delta = math.fsum(rate * gap for rate, gap in zip(rates, gaps, strict=True))
        low, high = delta / seconds, delta / math.fsum(gaps)
    mean = values["cpu_usage"] * 1000
    return low * (1 - 1e-7) <= mean <= high * (1 + 1e-7)


def coverage(expression: str, rows: list[Series], end: float, *, seconds: int = WINDOW) -> Coverage:
    """Inspect actual samples. A range query with a fixed step can conceal missed scrapes."""
    issues: set[str] = set()
    expected = seconds // INTERVAL
    metric = expression.partition("{")[0]
    source = metric == "cloudshift_source_cpu_seconds_total"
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
        if len(points) > expected + int(source):
            issues.add("excess_samples")
        if not points:
            issues.add("empty")
            continue
        times = [t for t, _ in points]
        if not all(math.isfinite(t) and end - seconds < t <= end for t in times):
            issues.add("outside_window")
            continue
        latest.append(times[-1])
        if end - times[-1] > (MAX_SOURCE_GAP if source else MAX_GAP):
            issues.add("stale")
        if source:
            if not valid_counter(trace(points, end - seconds), seconds, source=True):
                issues.add("source_gap")
        elif times[0] - (end - seconds) > MAX_GAP or any(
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
    minimum = max(2, seconds // 20) if source else expected
    missing = max(0, minimum - samples) / minimum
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


def check_namespace(namespace: str) -> None:
    if namespace != "finops-bench" and not re.fullmatch("finops-test-[0-9a-f]{16}", namespace):
        raise ValueError("Unexpected measurement namespace")


def selectors(
    identity: Identity, namespace: str = "finops-bench", *, source_cpu: bool = False
) -> dict[str, str]:
    check_namespace(namespace)
    target = f'namespace="{namespace}",pod="{identity.pod}",container="invoice"'
    cadvisor = f'job="kubelet",{target}'
    state = f'job="kube-state-metrics",{target},uid="{identity.pod_uid}"'
    app_job = "invoice" if namespace == "finops-bench" else "invoice-trial"
    app = f'job="{app_job}",namespace="{namespace}",service="invoice"'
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
    if source_cpu:
        expressions["cpu_source"] = (
            f'cloudshift_source_cpu_seconds_total{{job="invoice-cpu-source",{target},cpu="total"}}'
        )
        expressions["process_cpu"] = f"invoice_process_cpu_seconds{{{app}}}"
        expressions["up_invoice-cpu-source"] = 'up{job="invoice-cpu-source"}'
    for job in (app_job, "kube-state-metrics", "kubelet"):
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
        "cpu_usage": ("cores", rate("cpu_source" if "cpu_source" in raw else "cpu")),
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
    client: httpx2.Client,
    identity: Identity,
    end: float,
    *,
    seconds: int = WINDOW,
    namespace: str = "finops-bench",
    source_cpu: bool = False,
) -> Observation:
    if seconds < 2 * INTERVAL or seconds % INTERVAL:
        raise ValueError("Expected a window of at least two whole scrape intervals")
    raw = selectors(identity, namespace, source_cpu=source_cpu)
    counters: dict[str, list[tuple[float, float]]] = {}
    source: CpuEvidence | None = None
    cpu: list[float] = []
    cpu_offsets: list[int] = []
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
        if source_cpu and key in ("cpu", "cpu_source", "process_cpu"):
            counters[key] = points
        if key in ("cpu_source" if source_cpu else "cpu", "requests"):
            # With no resets, edge extrapolation can only place the window
            # rate between the full-window and sampled-span mean rates.
            (start, first), (stop, last) = points[0], points[-1]
            delta = last - first
            metric = "throughput" if key == "requests" else "cpu_usage"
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
            cpu_offsets = [round((t - (end - seconds)) * 1000) for t, _ in points]
            if source_cpu:
                continue
            for (t0, v0), (t1, v1) in pairwise(points):
                rate = (v1 - v0) * 1000 / (t1 - t0)
                if rate < 0 or not math.isfinite(rate):
                    issues.append("cpu:invalid_delta")
                    break
                cpu.append(rate)
        elif key == "memory":
            memory = [value for _, value in points]
    if source_cpu and len(counters) == 3:
        source = CpuEvidence(
            source=trace(counters["cpu_source"], end - seconds),
            scrapes=trace(counters["cpu"], end - seconds),
            process=trace(counters["process_cpu"], end - seconds),
        )
        try:
            cpu = source.rates(seconds)
        except ValueError as exc:
            issues.append(f"cpu:{exc}")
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
        usage=UsageSamples(
            cpu_millicores=cpu,
            memory_bytes=memory,
            cpu_scrape_offsets_ms=cpu_offsets,
            cpu_evidence=source,
        )
        if not issues
        else None,
        issues=issues,
    )

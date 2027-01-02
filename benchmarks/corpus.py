"""Synthetic development inputs. No reference labels, credentials or cluster adapters."""

import csv
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path
from statistics import fmean
from typing import Literal, Self
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, PositiveInt, model_validator

from cloudshift.cpu import CpuEvidence
from cloudshift.evidence import (
    INTERVAL,
    LATENCY_BOUNDS,
    Coverage,
    Identity,
    Measurement,
    Observation,
    Traffic,
    UsageSamples,
    queries,
    selectors,
)
from cloudshift.inventory import Cluster, Object, Record, digest, project
from cloudshift.inventory_store import StoredWorkload
from cloudshift.opencost import (
    SECONDS,
    CostSnapshot,
    Target,
    Window,
    allocation_query,
    metric_checks,
)
from cloudshift.planner import Host, PlanningEvidence, Review, analyze
from cloudshift.pricing import LOCAL_RATES, price, prorate
from cloudshift.sizing import MIB, Profile, Requests

DATA = Path(__file__).resolve().parent / "development"
# Development counts and reserved counts. No held-out inputs are built here.
SPLIT = {
    "clear": (7, 3),
    "mild": (5, 3),
    "efficient": (5, 3),
    "bursty_cpu": (5, 3),
    "memory_spike": (5, 3),
    "latency": (4, 2),
    "hpa": (4, 1),
    "scheduling": (3, 1),
    "unsafe": (2, 1),
}
VERSION = "invoice-development-v1"
SEED = 20261231
OBSERVATIONS_SHA256 = "3f7ea671a234df0caec453ea84d84c2c0bbfb5935f156b8c8bdbe0a17b884217"


class ObservationSpec(Record):
    id: str = Field(pattern=r"^dev-(0[1-9]|[1-3][0-9]|40)$")
    category: str
    profile: Profile
    cpu_m: PositiveInt = Field(le=1000)
    memory_mib: PositiveInt = Field(le=512)
    usual_cpu_m: PositiveInt
    peak_cpu_m: PositiveInt
    usual_mib: PositiveInt
    peak_mib: PositiveInt
    p95_ms: PositiveInt
    condition: Literal["normal", "hpa_cpu", "hpa_memory", "stale", "drift"]

    @model_validator(mode="after")
    def valid_shape(self) -> Self:
        if (
            self.category not in SPLIT
            or self.profile == "unknown"
            or self.usual_cpu_m > self.peak_cpu_m
            or self.usual_mib > self.peak_mib
            or (self.category == "hpa") != self.condition.startswith("hpa_")
            or (self.category == "unsafe") != (self.condition in ("stale", "drift"))
        ):
            raise ValueError("Invalid development scenario")
        return self

    @property
    def requests(self) -> Requests:
        return Requests(cpu_millicores=self.cpu_m, memory_bytes=self.memory_mib * MIB)


def read_table[T: Record](path: Path, model: type[T], expected_sha256: str) -> tuple[T, ...]:
    content = path.read_text(encoding="utf-8")
    if sha256(content.encode()).hexdigest() != expected_sha256:
        raise ValueError("Corpus changed. Version the data before evaluating it")
    reader = csv.DictReader(StringIO(content), strict=True)
    if reader.fieldnames != list(model.model_fields):
        raise ValueError("Unexpected corpus schema")
    return tuple(model.model_validate(row) for row in reader)


def observations() -> tuple[ObservationSpec, ...]:
    cases = read_table(DATA / "observations.csv", ObservationSpec, OBSERVATIONS_SHA256)
    if [c.id for c in cases] != [f"dev-{i:02d}" for i in range(1, 41)] or Counter(
        c.category for c in cases
    ) != {key: count for key, (count, _) in SPLIT.items()}:
        raise ValueError("Unexpected development split")
    return cases


class Inputs(Record):
    """The only object handed to an evaluator. Category and future demand are withheld."""

    source: Literal["synthetic"] = "synthetic"
    workload: StoredWorkload
    evidence: PlanningEvidence
    profile: Profile
    at: datetime

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump(mode="json"))

    def plan(self) -> Review:
        decision = analyze(self.workload, self.evidence, self.profile, self.at)
        return Review(
            reviewed_at=self.at, workload=self.workload, evidence=self.evidence, decision=decision
        )


def _inventory(c: ObservationSpec, cluster: Cluster, at: datetime) -> StoredWorkload:
    app = {
        "name": "invoice",
        "image": "synthetic/invoice:development",
        "resources": {
            "requests": {"cpu": f"{c.cpu_m}m", "memory": f"{c.memory_mib}Mi"},
            "limits": {"cpu": "1", "memory": "512Mi"},
        },
    }
    deployment: Object = {
        "metadata": {
            "name": "invoice",
            "namespace": "finops-bench",
            "generation": 1,
            "uid": str(uuid5(cluster.id, "deployment")),
            "resourceVersion": "1",
        },
        "spec": {"replicas": 1, "template": {"metadata": {}, "spec": {"containers": [app]}}},
        "status": {
            "observedGeneration": 1,
            "replicas": 1,
            "readyReplicas": 1,
            "updatedReplicas": 1,
            "availableReplicas": 1,
        },
    }
    hpas: list[Object] = []
    if c.condition.startswith("hpa_"):
        hpas.append(
            {
                "metadata": {
                    "name": "invoice",
                    "uid": str(uuid5(cluster.id, "hpa")),
                    "resourceVersion": "1",
                },
                "spec": {
                    "scaleTargetRef": {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": "invoice",
                    },
                    "minReplicas": 1,
                    "maxReplicas": 5,
                    "metrics": [
                        {
                            "type": "Resource",
                            "resource": {
                                "name": c.condition.removeprefix("hpa_"),
                                "target": {"type": "Utilization", "averageUtilization": 60},
                            },
                        }
                    ],
                },
                "status": {"currentReplicas": 1, "desiredReplicas": 1},
            }
        )
    item = project(cluster, deployment, hpas, [])
    return StoredWorkload(
        **item.model_dump(),
        namespace="finops-bench",
        cluster_id=cluster.id,
        scan_id=uuid5(cluster.id, "scan"),
        collected_at=at,
    )


def _usage(c: ObservationSpec) -> UsageSamples:
    # Integer jitter and a distinct peak in each series, independent of Python's RNG.
    def series(kind: str, n: int, usual: int, peak: int) -> list[int]:
        seed = digest([VERSION, SEED, c.id, kind])
        values = [max(1, usual * (100 - int(seed[i], 16) % 6) // 100) for i in range(n)]
        values[int(seed[-8:], 16) % n] = peak
        return values

    n = SECONDS // INTERVAL
    rates = series("cpu", n - 1, c.usual_cpu_m, c.peak_cpu_m)
    memory = series("memory", n, c.usual_mib, c.peak_mib)
    offsets = [2000 + INTERVAL * 1000 * i for i in range(n)]
    points = tuple((offset, sum(rates[:i]) * INTERVAL / 1000) for i, offset in enumerate(offsets))
    # Synthetic counters have identical sampling boundaries and no transport lag.
    counter = CpuEvidence(source=points, scrapes=points, process=points)
    return UsageSamples(
        cpu_millicores=counter.rates(SECONDS),
        memory_bytes=[float(m * MIB) for m in memory],
        cpu_scrape_offsets_ms=offsets,
        cpu_evidence=counter,
    )


def build(c: ObservationSpec) -> Inputs:
    uid = uuid5(NAMESPACE_URL, f"cloudshift/{VERSION}/{SEED}/{c.id}")
    cluster = Cluster(id=uid, name=f"cloudshift-{uid.hex[:12]}")
    end = datetime(2026, 1, 1, tzinfo=UTC)
    now = end + timedelta(seconds=15)
    item = _inventory(c, cluster, now)
    pod_id = uuid5(uid, "pod")
    identity = Identity(
        workload_uid=str(item.deployment_uid),
        manifest_resource_version=item.resource_version,
        pod="invoice-dev-" + uid.hex[:8],
        pod_uid=str(pod_id),
        image_id="synthetic-v1",
        restarts=0,
    )
    usage = _usage(c)
    raw = selectors(identity, source_cpu=True)
    values = {
        "cpu_usage": fmean(usage.cpu_millicores) / 1000,
        "memory_working_set": fmean(usage.memory_bytes),
        "cpu_request": c.cpu_m / 1000,
        "memory_request": float(c.memory_mib * MIB),
        "cpu_limit": 1.0,
        "memory_limit": float(512 * MIB),
        "throughput": 8.0,
        "latency_p50": c.p95_ms / 2000,
        "latency_p95": c.p95_ms / 1000,
        "latency_p99": c.p95_ms * 1.5 / 1000,
    }

    def cover(selector: str, count: int = 1) -> Coverage:
        return Coverage(
            query=f"{selector}[{SECONDS}s]",
            series_count=count,
            sample_count=SECONDS // INTERVAL,
            missing_sample_ratio=0.0,
            last_sample_at=end - timedelta(seconds=3),
            issues=[],
        )

    obs = Observation(
        workload=identity,
        window_start=end - timedelta(seconds=SECONDS),
        window_end=end,
        collected_at=now,
        usage=usage,
        issues=[],
        coverage={
            k: cover(v, len(LATENCY_BOUNDS) if k == "latency" else 1) for k, v in raw.items()
        },
        measurements={
            k: Measurement(query=query, unit=unit, value=values.get(k, 0.0))
            for k, (unit, query) in queries(raw, SECONDS).items()
        },
    )
    cores = Decimal(c.cpu_m) / 1000
    memory = Decimal(c.memory_mib * MIB)
    hourly = price(cores, memory)
    window = prorate(hourly, SECONDS)
    node = cluster.name + "-worker"
    cost = CostSnapshot(
        collected_at=now,
        window=Window(start=obs.window_start, end=end),
        pod_uid=pod_id,
        target=Target(
            cluster=cluster.name,
            node=node,
            namespace=item.namespace,
            pod=identity.pod,
            container="invoice",
        ),
        rates=LOCAL_RATES,
        request_cores=cores,
        request_bytes=int(memory),
        allocated_core_hours=cores * SECONDS / 3600,
        allocated_byte_hours=memory * SECONDS / 3600,
        hourly_request_estimate=hourly,
        window_request_estimate=window,
        workload_allocation_cost=window,
        allocation_minus_request_usd=Decimal(0),
        allocation_query=allocation_query(int(end.timestamp())),
        coverage={
            k: cover(selector) for k, (selector, _) in metric_checks(node, cores, memory).items()
        },
    )
    evidence = PlanningEvidence(
        scan_id=item.scan_id,
        workload_id=item.id,
        cluster=cluster,
        source_manifest_digest=item.manifest_digest,
        workload_changed=c.condition == "drift",
        observation=obs,
        cost=cost,
        traffic=Traffic(completed=1120, elapsed=140.0, end=end.timestamp() + 10),
        host=Host(cpu_fraction=0.25, memory_fraction=0.5, healthy=True),
    )
    return Inputs(
        workload=item,
        evidence=evidence,
        profile=c.profile,
        at=now + timedelta(minutes=5) if c.condition == "stale" else now,
    )

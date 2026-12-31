"""Synthetic, aligned data for decision tests and PostgreSQL round trips."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import httpx2

from cloudshift.evidence import (
    LATENCY_BOUNDS,
    Identity,
    Traffic,
    collect,
    queries,
    selectors,
)
from cloudshift.inventory import Cluster, Scan, project
from cloudshift.inventory_store import StoredWorkload
from cloudshift.opencost import CostSnapshot, Target, Window, allocation_query, metric_checks
from cloudshift.planner import Host, PlanningEvidence
from cloudshift.pricing import LOCAL_RATES, Charges, price, prorate
from cloudshift.prometheus import Series
from cloudshift.sizing import MIB


def fixture_spec() -> dict[str, object]:
    resources = {
        "requests": {"cpu": "500m", "memory": "256Mi"},
        "limits": {"cpu": "1", "memory": "512Mi"},
    }
    return {
        "replicas": 1,
        "template": {
            "metadata": {},
            "spec": {
                "automountServiceAccountToken": False,
                "containers": [
                    {
                        "name": "invoice",
                        "image": "cloudshift.local/invoice:v3",
                        "securityContext": {"allowPrivilegeEscalation": False},
                        "resources": resources,
                    }
                ],
            },
        },
    }


def example(
    *, reset: bool = False, source_cpu: bool = False
) -> tuple[Scan, StoredWorkload, PlanningEvidence]:
    # Keep the collection order and freshness checks meaningful with a real API clock.
    stamp = (int(datetime.now(UTC).timestamp()) - 20) // 60 * 60
    end = datetime.fromtimestamp(stamp, UTC)
    now = end + timedelta(seconds=15)
    cluster = Cluster(id=uuid4(), name="cloudshift-0123456789ab")
    obj = {
        "metadata": {
            "name": "invoice",
            "uid": str(uuid4()),
            "namespace": "finops-bench",
            "generation": 1,
            "resourceVersion": "v1",
        },
        "spec": fixture_spec(),
        "status": {
            "observedGeneration": 1,
            "replicas": 1,
            "readyReplicas": 1,
            "availableReplicas": 1,
            "updatedReplicas": 1,
        },
    }
    item = project(cluster, obj, [], [])
    scan = Scan(cluster=cluster, namespace="finops-bench", collected_at=now, workloads=[item])
    workload = StoredWorkload(
        **item.model_dump(),
        cluster_id=cluster.id,
        namespace=scan.namespace,
        scan_id=scan.id,
        collected_at=now,
    )
    pod_uid = uuid4()
    identity = Identity(
        workload_uid=str(item.deployment_uid),
        manifest_resource_version="v1",
        pod="invoice-123-pod",
        pod_uid=str(pod_uid),
        image_id="fixture",
        restarts=0,
    )
    raw = selectors(identity, source_cpu=source_cpu)
    values = {
        "cpu_usage": 0.1,
        "memory_working_set": 40 * MIB,
        "cpu_request": 0.5,
        "memory_request": 256 * MIB,
        "cpu_limit": 1,
        "memory_limit": 512 * MIB,
        "throughput": 8,
        "latency_p50": 0.001,
        "latency_p95": 0.002,
        "latency_p99": 0.003,
    }
    metrics = {expr: values.get(key, 0) for key, (_, expr) in queries(raw, 120).items()}

    def response(
        client: httpx2.Client, expression: str, end: float, *, matrix: bool = False
    ) -> list[Series]:
        if not matrix:
            return [Series(metric={}, value=(end, metrics[expression]))]
        times = [end - offset for offset in range(118, 0, -5)]
        key = next(k for k, v in raw.items() if expression == v + "[120s]")
        points = [(t, 1.0) for t in times]
        if key in ("requests", "latency"):
            points = [(t, 40.0 * (i + 1)) for i, t in enumerate(times)]
            if key == "latency":
                return [
                    Series(metric={"le": str(bound)}, values=points) for bound in LATENCY_BOUNDS
                ]
        if key in ("cpu", "cpu_source", "process_cpu"):
            points = [(t, i * 0.5) for i, t in enumerate(times)]
            if key == "cpu_source":
                points = points[::3]
            if key == "cpu" and source_cpu:
                points = [(t, (i // 3) * 1.5) for i, t in enumerate(times)]
            if reset:
                points[-1] = (times[-1], 0.0)
        elif key == "last_seen":
            points = [(t, t) for t in times]
        elif key.endswith(("_request", "_limit")):
            points = [(t, values[key]) for t in times]
        elif key in ("restarts", "memory"):
            points = [(t, 0.0 if key == "restarts" else float(40 * MIB)) for t in times]
        return [Series(metric={}, values=points)]

    with (
        patch("cloudshift.evidence.query", side_effect=response),
        patch("cloudshift.evidence.time.time", return_value=stamp + 12),
        httpx2.Client(trust_env=False) as client,
    ):
        obs = collect(client, identity, stamp, seconds=120, source_cpu=source_cpu)
    hourly = price(Decimal("0.5"), Decimal(256 * MIB))
    total = prorate(hourly, 120)
    reported = Charges(cpu=Decimal("0.00052"), memory=Decimal("0.00003"), total=Decimal("0.00055"))
    checks = metric_checks(cluster.name + "-worker", Decimal("0.5"), Decimal(256 * MIB))
    cost = CostSnapshot(
        collected_at=now,
        window=Window(start=obs.window_start, end=end),
        pod_uid=pod_uid,
        target=Target(
            cluster=cluster.name,
            node=cluster.name + "-worker",
            namespace="finops-bench",
            pod=identity.pod,
            container="invoice",
        ),
        rates=LOCAL_RATES,
        request_cores=Decimal("0.5"),
        request_bytes=256 * MIB,
        allocated_core_hours=Decimal("0.01667"),
        allocated_byte_hours=Decimal("8947848.53333"),
        hourly_request_estimate=hourly,
        window_request_estimate=total,
        workload_allocation_cost=reported,
        allocation_minus_request_usd=reported.total - total.total,
        allocation_query=allocation_query(stamp),
        coverage={
            k: obs.coverage["cpu_request"].model_copy(
                deep=True, update={"query": f"{selector}[120s]"}
            )
            for k, (selector, _) in checks.items()
        },
    )
    return (
        scan,
        workload,
        PlanningEvidence(
            scan_id=scan.id,
            workload_id=item.id,
            cluster=cluster,
            source_manifest_digest=item.manifest_digest,
            workload_changed=False,
            observation=obs,
            cost=cost,
            traffic=Traffic(completed=1120, elapsed=139.9, end=stamp + 10),
            host=Host(cpu_fraction=0.2, memory_fraction=0.4, healthy=True),
        ),
    )

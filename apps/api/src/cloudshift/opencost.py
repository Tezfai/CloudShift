"""Validate and reconcile one local invoice allocation against independent telemetry."""

import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from cloudshift.evidence import Coverage, coverage
from cloudshift.pricing import GIB, LOCAL_RATES, Charges, RateCard, price, prorate
from cloudshift.prometheus import query
from cloudshift.services import QueryError, read

SECONDS = 120
RESOLUTION = 60
# OpenCost 1.122 encodes costs and resource hours to five decimal places.
HALF_UNIT = Decimal("0.000005")
HOURS = Decimal(SECONDS) / 3600
Quantity = Annotated[Decimal, Field(ge=0, le=10**18, allow_inf_nan=False)]


class IncompleteAllocation(QueryError):
    """Do not present incomplete, stale or irreconcilable data as a cost."""


class Target(BaseModel):
    cluster: str = Field(pattern=r"^cloudshift-[a-f0-9]{12}$")
    node: str = Field(pattern=r"^cloudshift-[a-f0-9]{12}-worker$")
    namespace: Literal["finops-bench"]
    pod: str = Field(pattern=r"^invoice-[a-z0-9]+-[a-z0-9]+$")
    container: Literal["invoice"]


class Window(BaseModel):
    start: AwareDatetime
    end: AwareDatetime


class Allocation(BaseModel):
    """Keep only the required OpenCost fields. Never return labels or annotations."""

    model_config = ConfigDict(hide_input_in_errors=True)
    name: str
    properties: Target
    window: Window
    start: AwareDatetime
    end: AwareDatetime
    minutes: Quantity
    cpuCores: Quantity
    cpuCoreHours: Quantity
    cpuCoreRequestAverage: Quantity
    cpuCost: Quantity
    ramBytes: Quantity
    ramByteHours: Quantity
    ramByteRequestAverage: Quantity
    ramCost: Quantity
    totalCost: Quantity
    cpuCostIdle: Literal[0]
    ramCostIdle: Literal[0]
    cpuCostAdjustment: Literal[0]
    ramCostAdjustment: Literal[0]
    networkCost: Literal[0]
    gpuCost: Literal[0]
    pvCost: Literal[0]
    loadBalancerCost: Literal[0]
    sharedCost: Literal[0]
    externalCost: Literal[0]


class Response(BaseModel):
    code: Literal[200]
    data: list[dict[str, object]] = Field(min_length=1, max_length=1)
    warnings: list[str] | None = None
    error: str | None = None


class CostSnapshot(BaseModel):
    source: Literal["opencost"] = "opencost"
    basis: Literal["modeled_cpu_and_memory"] = "modeled_cpu_and_memory"
    collected_at: AwareDatetime
    window: Window
    resolution_seconds: int = RESOLUTION
    target: Target
    pod_uid: UUID
    rates: RateCard
    request_cores: Quantity
    request_bytes: int = Field(ge=0, le=10**18)
    allocated_core_hours: Quantity
    allocated_byte_hours: Quantity
    hourly_request_estimate: Charges
    window_request_estimate: Charges
    workload_allocation_cost: Charges
    allocation_minus_request_usd: Decimal
    feasible_node_cost: None = None
    actual_billed_cost: None = None
    allocation_query: dict[str, str]
    coverage: dict[str, Coverage]


def allocation_query(end: int) -> dict[str, str]:
    return {
        "window": f"{end - SECONDS},{end}",
        "resolution": f"{RESOLUTION // 60}m",
        "step": f"{SECONDS // 60}m",
        "aggregate": "cluster,node,namespace,pod,container",
        "includeIdle": "false",
        "shareIdle": "false",
    }


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in OpenCost response")
    return result


def fetch(client: httpx2.Client, params: dict[str, str]) -> Allocation:
    body = read(client, "OpenCost", "allocation", params)
    try:
        # Decode decimals directly. A float can lose an entire five-place wire unit
        # when byte-hours become large.
        response = Response.model_validate(
            json.loads(body, parse_float=Decimal, object_pairs_hook=_unique_fields)
        )
        if response.warnings or response.error:
            raise IncompleteAllocation("Partial OpenCost response")
        matches = [
            (key, value)
            for key, value in response.data[0].items()
            if "/finops-bench/" in key and key.endswith("/invoice")
        ]
        if len(matches) != 1:
            raise IncompleteAllocation("Expected one invoice allocation")
        key, value = matches[0]
        row = Allocation.model_validate(value)
    except (ValueError, RecursionError, ArithmeticError):
        raise IncompleteAllocation("Invalid OpenCost response") from None
    target = row.properties
    expected = "/".join(
        (target.cluster, target.node, target.namespace, target.pod, target.container)
    )
    if row.name != key or expected != key or target.node != f"{target.cluster}-worker":
        raise IncompleteAllocation("Inconsistent workload identity")
    return row


def metric_checks(node: str, cpu: Decimal, memory: Decimal) -> dict[str, tuple[str, Decimal]]:
    # Select all invoice request series so an overlapping replica invalidates the window.
    container = 'job="kube-state-metrics",namespace="finops-bench",container="invoice"'
    worker = f'job="opencost",node="{node}"'
    requests = "kube_pod_container_resource_requests"
    checks = {
        "cpu_request": (
            f'{requests}{{{container},resource="cpu",unit="core"}}',
            cpu,
        ),
        "memory_request": (
            f'{requests}{{{container},resource="memory",unit="byte"}}',
            memory,
        ),
        "restarts": (f"kube_pod_container_status_restarts_total{{{container}}}", Decimal(0)),
        "cpu_rate": (f"node_cpu_hourly_cost{{{worker}}}", LOCAL_RATES.per_core_hour),
        "memory_rate": (f"node_ram_hourly_cost{{{worker}}}", LOCAL_RATES.per_gib_hour),
    }
    for job in ("opencost", "kube-state-metrics", "kubelet"):
        checks[f"up_{job}"] = (f'up{{job="{job}"}}', Decimal(1))
    return checks


def verify_metrics(
    client: httpx2.Client, row: Allocation, end: int
) -> tuple[UUID, dict[str, Coverage]]:
    checks = metric_checks(
        row.properties.node, row.cpuCoreRequestAverage, row.ramByteRequestAverage
    )
    results: dict[str, Coverage] = {}
    identifiers: set[UUID] = set()
    for key, (selector, expected) in checks.items():
        expr = f"{selector}[{SECONDS}s]"
        rows = query(client, expr, end, matrix=True)
        check = coverage(expr, rows, end, seconds=SECONDS)
        if check.issues:
            raise IncompleteAllocation(f"Insufficient metric coverage for {key}")
        series = rows[0]
        if any(Decimal(str(value)) != expected for _, value in series.values or []):
            raise IncompleteAllocation(f"Inconsistent {key}")
        if key in ("cpu_request", "memory_request", "restarts"):
            labels = series.metric
            if labels.get("pod") != row.properties.pod or (
                key != "restarts" and labels.get("node") != row.properties.node
            ):
                raise IncompleteAllocation("Pod or worker changed")
            try:
                identifiers.add(UUID(labels.get("uid", "")))
            except ValueError:
                raise IncompleteAllocation("Missing pod identity") from None
        results[key] = check
    if len(identifiers) != 1:
        raise IncompleteAllocation("Pod was replaced")
    return identifiers.pop(), results


def _allocation_matches(
    request_cores: Decimal,
    request_bytes: Decimal,
    core_hours: Decimal,
    byte_hours: Decimal,
    observed: Charges,
) -> bool:
    """Check the allocation floor and reconcile three independently rounded wire charges."""
    if (
        request_cores <= 0
        or request_bytes <= 0
        or core_hours <= 0
        or byte_hours <= 0
        or observed.total <= 0
        or core_hours + HALF_UNIT < request_cores * HOURS
        or byte_hours + HALF_UNIT < request_bytes * HOURS
    ):
        return False
    expected = price(core_hours, byte_hours)
    # Both the resource hours and their resulting charge are rounded. The total
    # gets one output rounding allowance, independent of the rounded components.
    cpu_input_error = HALF_UNIT * LOCAL_RATES.per_core_hour
    ram_input_error = HALF_UNIT * LOCAL_RATES.per_gib_hour / GIB
    return (
        abs(observed.cpu - expected.cpu) <= HALF_UNIT + cpu_input_error
        and abs(observed.memory - expected.memory) <= HALF_UNIT + ram_input_error
        and abs(observed.total - expected.total) <= HALF_UNIT + cpu_input_error + ram_input_error
    )


def costs_reconcile(cost: CostSnapshot) -> bool:
    """Recheck stored evidence against the same pricing rules as a live allocation."""
    if cost.rates != LOCAL_RATES:
        return False
    memory = Decimal(cost.request_bytes)
    if not _allocation_matches(
        cost.request_cores,
        memory,
        cost.allocated_core_hours,
        cost.allocated_byte_hours,
        cost.workload_allocation_cost,
    ):
        return False
    hourly = price(cost.request_cores, memory)
    window = prorate(hourly, SECONDS)
    return (
        cost.hourly_request_estimate == hourly
        and cost.window_request_estimate == window
        and cost.allocation_minus_request_usd == cost.workload_allocation_cost.total - window.total
    )


def reconcile(row: Allocation, end: int) -> Charges:
    """Check the observed resource hours before comparing independently rounded charges."""
    start = datetime.fromtimestamp(end - SECONDS, UTC)
    finish = datetime.fromtimestamp(end, UTC)
    if (
        row.window != Window(start=start, end=finish)
        or row.start != start
        or row.end != finish
        or row.minutes * 60 != SECONDS
    ):
        raise IncompleteAllocation("OpenCost window incomplete or misaligned")
    if (
        row.ramByteRequestAverage != int(row.ramByteRequestAverage)
        or row.cpuCores < row.cpuCoreRequestAverage
        or row.ramBytes < row.ramByteRequestAverage
        or abs(row.cpuCores * HOURS - row.cpuCoreHours) > HALF_UNIT * (1 + HOURS)
        or abs(row.ramBytes * HOURS - row.ramByteHours) > HALF_UNIT * (1 + HOURS)
    ):
        raise IncompleteAllocation("Invalid resource allocation")
    observed = Charges(cpu=row.cpuCost, memory=row.ramCost, total=row.totalCost)
    if not _allocation_matches(
        row.cpuCoreRequestAverage,
        row.ramByteRequestAverage,
        row.cpuCoreHours,
        row.ramByteHours,
        observed,
    ):
        raise IncompleteAllocation("Allocation does not reconcile with synthetic rates")
    return observed


def snapshot(opencost: httpx2.Client, prometheus: httpx2.Client) -> CostSnapshot:
    # Leave two scrape intervals for ingestion and use a closed whole-minute window.
    end = (int(time.time()) - 10) // RESOLUTION * RESOLUTION
    params = allocation_query(end)
    row = fetch(opencost, params)
    observed = reconcile(row, end)
    uid, checks = verify_metrics(prometheus, row, end)
    collected = datetime.now(UTC)
    if not 0 <= collected.timestamp() - end <= 90:
        raise IncompleteAllocation("Stale cost observation")
    cpu = row.cpuCoreRequestAverage
    memory = row.ramByteRequestAverage
    hourly = price(cpu, memory)
    estimate = prorate(hourly, SECONDS)
    return CostSnapshot(
        collected_at=collected,
        window=row.window,
        target=row.properties,
        pod_uid=uid,
        rates=LOCAL_RATES,
        request_cores=cpu,
        request_bytes=int(memory),
        allocated_core_hours=row.cpuCoreHours,
        allocated_byte_hours=row.ramByteHours,
        hourly_request_estimate=hourly,
        window_request_estimate=estimate,
        workload_allocation_cost=observed,
        allocation_minus_request_usd=observed.total - estimate.total,
        allocation_query=params,
        coverage=checks,
    )

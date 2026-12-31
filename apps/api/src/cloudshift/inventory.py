"""Typed inventory records and safe projections of Kubernetes API objects."""

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,252}$")]
Version = Annotated[str, Field(min_length=1, max_length=256)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
BudgetValue = NonNegativeInt | Annotated[str, Field(pattern=r"^(100|[0-9]{1,2})%$")]
Object = dict[str, Any]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class Resources(Record):
    cpu_millicores: NonNegativeInt | None
    memory_bytes: NonNegativeInt | None


class Container(Record):
    name: Name
    kind: Literal["app", "init", "sidecar"]
    requests: Resources
    limits: Resources


class ResourceTarget(Record):
    resource: Literal["cpu", "memory"]
    container: Name | None
    utilization_percent: NonNegativeInt | None
    average_value: Resources | None


class Autoscaler(Record):
    name: Name
    uid: UUID
    resource_version: Version
    min_replicas: NonNegativeInt
    max_replicas: NonNegativeInt
    current_replicas: NonNegativeInt | None
    desired_replicas: NonNegativeInt | None
    metric_types: list[Literal["Resource", "ContainerResource", "Object", "Pods", "External"]]
    resource_targets: list[ResourceTarget]


class DisruptionBudget(Record):
    name: Name
    uid: UUID
    resource_version: Version
    min_available: BudgetValue | None
    max_unavailable: BudgetValue | None
    disruptions_allowed: NonNegativeInt | None
    current_healthy: NonNegativeInt | None
    desired_healthy: NonNegativeInt | None


class Details(Record):
    generation: NonNegativeInt
    observed_generation: NonNegativeInt | None
    replicas: NonNegativeInt
    current_replicas: NonNegativeInt
    ready_replicas: NonNegativeInt
    available_replicas: NonNegativeInt
    updated_replicas: NonNegativeInt
    containers: list[Container] = Field(min_length=1)
    autoscalers: list[Autoscaler]
    disruption_budgets: list[DisruptionBudget]


class Workload(Record):
    id: UUID
    name: Name
    deployment_uid: UUID
    resource_version: Version
    manifest_digest: Digest
    details: Details


class Cluster(Record):
    id: UUID
    name: Name


class Scan(Record):
    id: UUID = Field(default_factory=uuid4)
    cluster: Cluster
    namespace: Name
    collected_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    workloads: list[Workload]


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


_DECIMAL = {"n": -9, "u": -6, "m": -3, "": 0, "k": 3, "M": 6, "G": 9, "T": 12, "P": 15, "E": 18}
_BINARY = {f"{unit}i": 1024**i for i, unit in enumerate("KMGTPE", 1)}


def quantity(raw: str, *, cpu: bool) -> int:
    """Return whole millicores or bytes. Reject unsupported CPU precision."""
    if len(raw) > 32 or not raw.isascii():
        raise ValueError("Invalid Kubernetes quantity")
    match = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([a-zA-Z]*|[eE][+-]?\d+)", raw)
    if not match:
        raise ValueError("Invalid Kubernetes quantity")
    number, suffix = match.groups()
    # Keep all input digits through binary-unit and millicore scaling. A
    # rounded intermediate could hide fractional CPU or round memory down.
    with localcontext() as ctx:
        ctx.prec = 64
        value = Decimal(number)
        if suffix in _BINARY:
            value *= _BINARY[suffix]
        elif suffix in _DECIMAL:
            value = value.scaleb(_DECIMAL[suffix])
        elif re.fullmatch(r"[eE][+-]?\d{1,2}", suffix):
            value = value.scaleb(int(suffix[1:]))
        else:
            raise ValueError("Unknown quantity suffix")
        if cpu:
            value *= 1000
            if value != value.to_integral_value():
                raise ValueError("CPU precision below a millicore")
        if value > 2**63 - 1:
            raise ValueError("Quantity out of range")
        return int(value.to_integral_value(rounding=ROUND_CEILING))


def resources(values: dict[str, str]) -> Resources:
    return Resources(
        cpu_millicores=quantity(values["cpu"], cpu=True) if "cpu" in values else None,
        memory_bytes=quantity(values["memory"], cpu=False) if "memory" in values else None,
    )


def matches(selector: Object | None, labels: dict[str, str]) -> bool:
    """policy/v1 distinguishes a missing selector from an empty selector."""
    if selector is None:
        return False
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for requirement in selector.get("matchExpressions", []):
        key, op = requirement["key"], requirement["operator"]
        values = requirement.get("values", [])
        if op not in ("In", "NotIn", "Exists", "DoesNotExist"):
            raise ValueError("Unsupported label selector")
        if op in ("In", "NotIn"):
            if not values:
                raise ValueError("Missing selector values")
            if (labels.get(key) in values) != (op == "In"):
                return False
        elif (key in labels) != (op == "Exists"):
            return False
    return True


def autoscaler(item: Object) -> Autoscaler:
    meta, spec, status = item["metadata"], item["spec"], item.get("status", {})
    metrics = spec.get("metrics", [])
    targets = []
    for metric in metrics:
        if metric["type"] not in ("Resource", "ContainerResource"):
            continue
        by_container = metric["type"] == "ContainerResource"
        resource = metric["containerResource" if by_container else "resource"]
        if resource["name"] not in ("cpu", "memory"):
            continue
        target = resource["target"]
        if target["type"] not in ("Utilization", "AverageValue"):
            raise ValueError("Unsupported autoscaling target")
        utilization = target["type"] == "Utilization"
        targets.append(
            ResourceTarget(
                resource=resource["name"],
                container=resource["container"] if by_container else None,
                utilization_percent=target["averageUtilization"] if utilization else None,
                average_value=None
                if utilization
                else resources({resource["name"]: target["averageValue"]}),
            )
        )
    return Autoscaler(
        name=meta["name"],
        uid=meta["uid"],
        resource_version=meta["resourceVersion"],
        min_replicas=spec.get("minReplicas", 1),
        max_replicas=spec["maxReplicas"],
        current_replicas=status.get("currentReplicas"),
        desired_replicas=status.get("desiredReplicas"),
        metric_types=[m["type"] for m in metrics],
        resource_targets=targets,
    )


def budget(item: Object) -> DisruptionBudget:
    meta, spec, status = item["metadata"], item["spec"], item.get("status", {})
    return DisruptionBudget(
        name=meta["name"],
        uid=meta["uid"],
        resource_version=meta["resourceVersion"],
        min_available=spec.get("minAvailable"),
        max_unavailable=spec.get("maxUnavailable"),
        disruptions_allowed=status.get("disruptionsAllowed"),
        current_healthy=status.get("currentHealthy"),
        desired_healthy=status.get("desiredHealthy"),
    )


def project(
    cluster: Cluster, deployment: Object, hpas: list[Object], pdbs: list[Object]
) -> Workload:
    """Hash the source spec in memory. Persist only explicitly selected fields."""
    meta, spec, status = deployment["metadata"], deployment["spec"], deployment.get("status", {})
    uid = UUID(meta["uid"])
    template = spec["template"]
    labels = template["metadata"].get("labels", {})
    containers = []
    for group in ("containers", "initContainers"):
        for item in template["spec"].get(group, []):
            res = item.get("resources", {})
            containers.append(
                Container(
                    name=item["name"],
                    kind="app"
                    if group == "containers"
                    else ("sidecar" if item.get("restartPolicy") == "Always" else "init"),
                    requests=resources(res.get("requests", {})),
                    limits=resources(res.get("limits", {})),
                )
            )
    scaling = []
    for hpa in hpas:
        ref = hpa["spec"]["scaleTargetRef"]
        # The HPA controller resolves the target by API group and kind, independent
        # of which version of the same Deployment resource the reference names.
        if (
            ref["kind"] == "Deployment"
            and ref["name"] == meta["name"]
            and ref["apiVersion"].partition("/")[0] == "apps"
        ):
            scaling.append(autoscaler(hpa))
    budgets = [budget(p) for p in pdbs if matches(p["spec"].get("selector"), labels)]
    return Workload(
        id=uuid5(cluster.id, str(uid)),
        name=meta["name"],
        deployment_uid=uid,
        resource_version=meta["resourceVersion"],
        manifest_digest=digest(
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "namespace": meta["namespace"],
                "name": meta["name"],
                "labels": meta.get("labels", {}),
                "spec": spec,
            }
        ),
        details=Details(
            generation=meta["generation"],
            observed_generation=status.get("observedGeneration"),
            replicas=spec.get("replicas", 1),
            current_replicas=status.get("replicas", 0),
            ready_replicas=status.get("readyReplicas", 0),
            available_replicas=status.get("availableReplicas", 0),
            updated_replicas=status.get("updatedReplicas", 0),
            containers=containers,
            autoscalers=scaling,
            disruption_budgets=budgets,
        ),
    )

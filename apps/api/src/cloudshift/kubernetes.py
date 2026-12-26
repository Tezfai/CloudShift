"""Namespace-bound Kubernetes list calls. No writes or user-provided API paths."""

import json
import time

import httpx2

from cloudshift.inventory import Cluster, Object, Scan, project
from cloudshift.services import QueryError, read

NAMESPACE = "finops-bench"
RESOURCES = (
    ("apps/v1", "deployments", "Deployment"),
    ("autoscaling/v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler"),
    ("policy/v1", "poddisruptionbudgets", "PodDisruptionBudget"),
)


def _lists(client: httpx2.Client) -> list[list[Object]]:
    result = []
    for version, resource, kind in RESOURCES:
        path = f"apis/{version}/namespaces/{NAMESPACE}/{resource}"
        payload = json.loads(read(client, "Kubernetes", path, {}))
        if (
            payload["apiVersion"] != version
            or payload["kind"] != f"{kind}List"
            or payload["metadata"].get("continue")
            or not isinstance(payload["items"], list)
        ):
            raise QueryError("Unexpected or incomplete Kubernetes list")
        items = payload["items"]
        seen: set[str] = set()
        for item in items:
            meta = item["metadata"]
            if (
                meta["namespace"] != NAMESPACE
                or meta["name"] in seen
                or not meta["uid"]
                or not meta["resourceVersion"]
                or meta.get("deletionTimestamp")
            ):
                raise QueryError("Ambiguous or unstable Kubernetes identity")
            seen.add(meta["name"])
        result.append(sorted(items, key=lambda item: item["metadata"]["name"]))
    return result


def _versions(groups: list[list[Object]]) -> list[list[tuple[str, str]]]:
    return [
        [(i["metadata"]["uid"], i["metadata"]["resourceVersion"]) for i in group]
        for group in groups
    ]


def capture(client: httpx2.Client, cluster: Cluster) -> Scan:
    """Require consecutive reads to agree. Kubernetes lacks cross-kind transactions."""
    try:
        previous = _lists(client)
        for attempt in range(3):
            current = _lists(client)
            if _versions(previous) == _versions(current):
                deployments, hpas, pdbs = current
                return Scan(
                    cluster=cluster,
                    namespace=NAMESPACE,
                    workloads=[project(cluster, d, hpas, pdbs) for d in deployments],
                )
            previous = current
            if attempt < 2:
                time.sleep(0.25 * 2**attempt)
        raise QueryError("Inventory changed during collection")
    except (AttributeError, KeyError, ArithmeticError, TypeError, ValueError):
        raise QueryError("Invalid Kubernetes inventory response") from None

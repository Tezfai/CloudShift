"""Namespace-bound Kubernetes list calls. No writes or user-provided API paths."""

import json
import time
from datetime import UTC, datetime

import httpx2

from cloudshift.inventory import Cluster, Object, Scan, project
from cloudshift.services import QueryError, read, unique_fields

NAMESPACE = "finops-bench"
RESOURCES = (
    ("apps/v1", "deployments", "Deployment"),
    ("autoscaling/v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler"),
    ("policy/v1", "poddisruptionbudgets", "PodDisruptionBudget"),
)


def _lists(client: httpx2.Client) -> list[list[Object]]:
    result = []
    uids: set[str] = set()
    for version, resource, kind in RESOURCES:
        path = f"apis/{version}/namespaces/{NAMESPACE}/{resource}"
        payload = json.loads(read(client, "Kubernetes", path, {}), object_pairs_hook=unique_fields)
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
                item.get("kind", kind) != kind
                or item.get("apiVersion", version) != version
                or meta["namespace"] != NAMESPACE
                or meta["name"] in seen
                or not meta["uid"]
                or meta["uid"] in uids
                or not meta["resourceVersion"]
                or not isinstance(meta["resourceVersion"], str)
                or meta.get("deletionTimestamp")
            ):
                raise QueryError("Ambiguous or unstable Kubernetes identity")
            seen.add(meta["name"])
            uids.add(meta["uid"])
        result.append(sorted(items, key=lambda item: item["metadata"]["name"]))
    return result


def _versions(groups: list[list[Object]]) -> list[list[tuple[str, str, str]]]:
    return [
        [(m["name"], m["uid"], m["resourceVersion"]) for m in (i["metadata"] for i in group)]
        for group in groups
    ]


def capture(client: httpx2.Client, cluster: Cluster) -> Scan:
    """Require consecutive reads to agree. Kubernetes lacks cross-kind transactions."""
    try:
        previous = _versions(_lists(client))
        for attempt in range(3):
            # Timestamp the boundary between matching passes. Slow HPA/PDB reads
            # must not move an older Deployment ahead of a newer retirement scan.
            collected_at = datetime.now(UTC)
            current = _lists(client)
            versions = _versions(current)
            if previous == versions:
                deployments, hpas, pdbs = current
                return Scan(
                    cluster=cluster,
                    namespace=NAMESPACE,
                    collected_at=collected_at,
                    workloads=[project(cluster, d, hpas, pdbs) for d in deployments],
                )
            previous = versions
            del current
            if attempt < 2:
                time.sleep(0.25 * 2**attempt)
        raise QueryError("Inventory changed during collection")
    except (AttributeError, KeyError, ArithmeticError, TypeError, ValueError, RecursionError):
        raise QueryError("Invalid Kubernetes inventory response") from None

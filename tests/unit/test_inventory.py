"""Synthetic Kubernetes objects. No cluster, database or account required."""

import json
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Cluster, Object, matches, project, quantity
from cloudshift.kubernetes import NAMESPACE, RESOURCES, capture
from cloudshift.main import create_app
from cloudshift.services import QueryError


@pytest.mark.parametrize(
    ("raw", "cpu", "expected"),
    [
        ("500m", True, 500),
        ("1", True, 1000),
        (".125", True, 125),
        ("1e-3", True, 1),
        ("256Mi", False, 268435456),
        ("1.5Gi", False, 1610612736),
        ("64M", False, 64000000),
        ("1e6", False, 1000000),
        ("400m", False, 1),
        ("0", False, 0),
    ],
)
def test_kubernetes_quantities(raw: str, cpu: bool, expected: int) -> None:
    assert quantity(raw, cpu=cpu) == expected


@pytest.mark.parametrize("raw", ["0.1m", "-1", "NaN", "1e100000", "1MB", "250MiB", ""])
def test_invalid_cpu_quantities(raw: str) -> None:
    with pytest.raises(ValueError):
        quantity(raw, cpu=True)


def meta(name: str = "invoice") -> Object:
    return {
        "name": name,
        "namespace": NAMESPACE,
        "uid": str(uuid4()),
        "generation": 1,
        "resourceVersion": "r7",
    }


def deployment() -> Object:
    return {
        "metadata": {**meta(), "annotations": {"ignored": "private-marker"}},
        "spec": {
            "replicas": 2,
            "template": {
                "metadata": {"labels": {"app": "web"}},
                "spec": {
                    "containers": [
                        {
                            "name": "api",
                            "resources": {"requests": {"cpu": "250m"}},
                            "env": [{"name": "IGNORED", "value": "private-marker"}],
                        },
                        {"name": "metrics"},
                    ],
                    "initContainers": [
                        {"name": "prepare"},
                        {"name": "proxy", "restartPolicy": "Always"},
                    ],
                },
            },
        },
        "status": {"replicas": 2, "readyReplicas": 1, "observedGeneration": 1},
    }


def test_canonical_manifest_and_minimized_snapshot() -> None:
    cluster = Cluster(id=uuid4(), name="dev")
    raw = deployment()
    first = project(cluster, raw, [], [])
    assert "private-marker" not in first.model_dump_json()
    assert first.details.ready_replicas == 1
    assert [c.kind for c in first.details.containers] == ["app", "app", "init", "sidecar"]
    assert first.details.containers[0].requests.cpu_millicores == 250
    assert first.details.containers[1].limits.memory_bytes is None
    raw["metadata"]["resourceVersion"] = "r8"
    raw["status"]["readyReplicas"] = 2
    raw["spec"] = dict(reversed(list(raw["spec"].items())))
    second = project(cluster, raw, [], [])
    assert first.manifest_digest == second.manifest_digest and first.id == second.id
    assert first.resource_version != second.resource_version
    raw["spec"]["replicas"] = 3
    assert project(cluster, raw, [], []).manifest_digest != first.manifest_digest
    raw["metadata"]["uid"] = str(uuid4())
    assert project(cluster, raw, [], []).id != first.id


def test_budget_selector_semantics() -> None:
    labels = {"app": "invoice", "region": "east"}
    assert not matches(None, labels)
    assert matches({}, labels)
    assert matches(
        {
            "matchLabels": {"app": "invoice"},
            "matchExpressions": [
                {"key": "app", "operator": "Exists"},
                {"key": "region", "operator": "In", "values": ["east"]},
                {"key": "tier", "operator": "NotIn", "values": ["experimental"]},
                {"key": "tier", "operator": "DoesNotExist"},
            ],
        },
        labels,
    )
    assert not matches(
        {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["invoice"]}]}, labels
    )
    with pytest.raises(ValueError):
        matches({"matchExpressions": [{"key": "region", "operator": "Unknown"}]}, labels)


def test_only_related_autoscalers_and_budgets_are_retained() -> None:
    cluster = Cluster(id=uuid4(), name="dev")
    hpa = {
        "metadata": meta(),
        "spec": {
            "scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "invoice"},
            "maxReplicas": 4,
            "metrics": [
                {
                    "type": "Resource",
                    "resource": {
                        "name": "cpu",
                        "target": {"type": "Utilization", "averageUtilization": 60},
                    },
                },
                {
                    "type": "ContainerResource",
                    "containerResource": {
                        "name": "memory",
                        "container": "api",
                        "target": {"type": "AverageValue", "averageValue": "100Mi"},
                    },
                },
            ],
        },
        "status": {"currentReplicas": 2, "desiredReplicas": 3},
    }
    other = deepcopy(hpa)
    other["spec"]["scaleTargetRef"]["kind"] = "StatefulSet"
    pdbs = [
        {
            "metadata": meta("active"),
            "spec": {"selector": {"matchLabels": {"app": "web"}}, "maxUnavailable": "25%"},
            "status": {"disruptionsAllowed": 0},
        },
        {"metadata": meta("unused"), "spec": {"selector": {"matchLabels": {"app": "different"}}}},
    ]
    view = project(cluster, deployment(), [hpa, other], pdbs).details
    assert len(view.autoscalers) == 1
    cpu, memory = view.autoscalers[0].resource_targets
    assert cpu.utilization_percent == 60 and cpu.container is None
    assert memory.container == "api" and memory.average_value is not None
    assert memory.average_value.memory_bytes == 100 * 1024**2
    assert view.autoscalers[0].desired_replicas == 3
    assert len(view.disruption_budgets) == 1
    assert view.disruption_budgets[0].max_unavailable == "25%"
    assert view.disruption_budgets[0].disruptions_allowed == 0


@pytest.mark.parametrize(
    "problem", ["none", "namespace", "incomplete", "drift", "forbidden", "malformed"]
)
def test_scoped_reader(problem: str) -> None:
    raw = deployment()
    calls = 0

    def serve(req: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        version, path, kind = RESOURCES[calls % 3]
        calls += 1
        assert req.method == "GET"
        assert req.url.path == f"/apis/{version}/namespaces/{NAMESPACE}/{path}"
        if problem == "forbidden":
            return httpx2.Response(403, text="private-marker")
        if problem == "malformed":
            return httpx2.Response(200, text="private-marker")
        if problem == "drift":
            raw["metadata"]["resourceVersion"] = str(calls)
        if problem == "namespace":
            raw["metadata"]["namespace"] = "other"
        body = {
            "apiVersion": version,
            "kind": kind + "List",
            "metadata": {"continue": "next" if problem == "incomplete" else ""},
            "items": [raw] if path == "deployments" else [],
        }
        return httpx2.Response(200, content=json.dumps(body).encode())

    cluster = Cluster(id=uuid4(), name="kind")
    with (
        httpx2.Client(
            base_url="https://kube.test", transport=httpx2.MockTransport(serve)
        ) as client,
        patch("cloudshift.kubernetes.time.sleep"),
    ):
        if problem == "none":
            result = capture(client, cluster)
            assert len(result.workloads) == 1 and calls == 6
        else:
            with pytest.raises(QueryError) as exc:
                capture(client, cluster)
            assert "private-marker" not in str(exc.value)
            if problem == "forbidden":
                assert calls == 1


def test_unconfigured_inventory_and_writer_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INVENTORY_DATABASE_URL", "private-marker")
    with pytest.raises(ValidationError) as error:
        InventorySettings()
    assert "private-marker" not in str(error.value)
    with TestClient(create_app(Settings(database_url=None))) as api:
        assert api.get("/api/clusters").status_code == 503
        assert api.get("/api/workloads/invalid").status_code == 422
        assert api.get("/health/live").status_code == 200
        assert "INVENTORY_DATABASE_URL" not in api.get("/openapi.json").text

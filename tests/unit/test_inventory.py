"""Synthetic Kubernetes objects. No cluster, database or account required."""

import json
import subprocess
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from scripts import inventory

from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Cluster, Object, Scan, matches, project, quantity
from cloudshift.inventory_store import InventoryConflict, save
from cloudshift.kubernetes import NAMESPACE, RESOURCES, capture
from cloudshift.main import create_app
from cloudshift.services import QueryError


def test_inventory_rejects_conflicting_list_properties_before_projection() -> None:
    body = (
        b'{"apiVersion":"apps/v1","kind":"DeploymentList",'
        b'"metadata":{"continue":"more","continue":""},"items":[]}'
    )
    with (
        httpx2.Client() as client,
        patch("cloudshift.kubernetes.read", return_value=body) as read,
        pytest.raises(QueryError, match="Invalid Kubernetes"),
    ):
        capture(client, Cluster(id=uuid4(), name="fixture"))
    read.assert_called_once()


def test_namespace_ca_retries_only_read_on_transient_failure_or_missing_data() -> None:
    certificate = "-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----"
    with (
        patch("scripts.inventory.time.sleep") as delay,
        patch(
            "scripts.inventory.kubectl",
            side_effect=[subprocess.CalledProcessError(1, "kubectl"), "", certificate],
        ) as command,
    ):
        assert inventory.namespace_ca("fixture", NAMESPACE) == certificate
    assert command.call_count == 3
    assert [wait.args[0] for wait in delay.call_args_list] == [0.5, 1.0]
    for request in command.call_args_list:
        assert request.args[:6] == (
            "fixture",
            "-n",
            NAMESPACE,
            "get",
            "configmap",
            "kube-root-ca.crt",
        )
        assert "--request-timeout=5s" in request.args


@pytest.mark.parametrize("ca", ["", "invalid", "-----BEGIN CERTIFICATE-----\ninvalid"])
def test_namespace_ca_failure_never_requests_a_token(ca: str) -> None:
    with (
        patch("scripts.inventory.time.sleep"),
        patch(
            "scripts.inventory.kubectl", side_effect=["https://127.0.0.1:1234", ca, ca, ca]
        ) as command,
        pytest.raises(QueryError, match=r"[Nn]amespace CA"),
    ):
        inventory.scoped_client("fixture", NAMESPACE, "reader")
    assert command.call_count == (4 if not ca else 2)
    assert all("token" not in request.args for request in command.call_args_list)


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


def test_quantity_never_rounds_away_a_fraction_before_validation() -> None:
    raw = "1." + "0" * 27 + "1"
    assert quantity(raw, cpu=False) == 2
    with pytest.raises(ValueError, match="CPU precision"):
        quantity(raw, cpu=True)
    with pytest.raises(ValueError, match="out of range"):
        quantity("9223372036854775807.00000000001", cpu=False)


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


def test_rejects_workloads_from_another_cluster_before_writing() -> None:
    first = Cluster(id=uuid4(), name="first")
    second = Cluster(id=uuid4(), name="second")
    workload = project(first, deployment(), [], [])
    scan = Scan(cluster=second, namespace=NAMESPACE, workloads=[workload])
    with patch("cloudshift.inventory_store.psycopg.connect") as connect:
        with pytest.raises(InventoryConflict, match="identity"):
            save(SecretStr(""), scan)
        connect.assert_not_called()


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


@pytest.mark.parametrize("target_version", ["apps/v1", "apps/v1beta2"])
def test_only_related_autoscalers_and_budgets_are_retained(target_version: str) -> None:
    cluster = Cluster(id=uuid4(), name="dev")
    hpa = {
        "metadata": meta(),
        "spec": {
            "scaleTargetRef": {
                "apiVersion": target_version,
                "kind": "Deployment",
                "name": "invoice",
            },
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
    custom = deepcopy(hpa)
    custom["spec"]["scaleTargetRef"]["apiVersion"] = "custom.example/v1"
    pdbs = [
        {
            "metadata": meta("active"),
            "spec": {"selector": {"matchLabels": {"app": "web"}}, "maxUnavailable": "25%"},
            "status": {"disruptionsAllowed": 0},
        },
        {"metadata": meta("unused"), "spec": {"selector": {"matchLabels": {"app": "different"}}}},
    ]
    view = project(cluster, deployment(), [hpa, other, custom], pdbs).details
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
    "problem",
    [
        "none",
        "namespace",
        "incomplete",
        "drift",
        "forbidden",
        "malformed",
        "renamed",
        "duplicate_uid",
        "version_type",
        "kind",
        "group",
    ],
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
        if problem == "renamed":
            raw["metadata"]["name"] = f"renamed-{calls}"
        if problem == "version_type":
            raw["metadata"]["resourceVersion"] = 7
        if problem == "kind":
            raw["kind"] = "Service"
        if problem == "group":
            raw["apiVersion"] = "custom.example/v1"
        items = [raw] if path == "deployments" else []
        if problem == "duplicate_uid" and items:
            alias = deepcopy(raw)
            alias["metadata"]["name"] = "second"
            items.append(alias)
        body = {
            "apiVersion": version,
            "kind": kind + "List",
            "metadata": {"continue": "next" if problem == "incomplete" else ""},
            "items": items,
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


def test_delayed_confirmation_does_not_supersede_a_newer_empty_scan() -> None:
    cluster = Cluster(id=uuid4(), name="kind")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    retired = Scan(
        cluster=cluster,
        namespace=NAMESPACE,
        collected_at=start + timedelta(seconds=5),
        workloads=[],
    )
    raw = deployment()
    calls = 0

    def serve(req: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        version, path, kind = RESOURCES[calls % len(RESOURCES)]
        calls += 1
        assert req.url.path.endswith("/" + path)
        if kind == "Deployment" and calls > 1:
            # Force a retry before the final two passes agree.
            raw["metadata"]["resourceVersion"] = "r8"
        if kind == "PodDisruptionBudget":
            # The final response arrives after a concurrent scan observed deletion.
            clock.now.return_value += timedelta(seconds=2)
        body = {
            "apiVersion": version,
            "kind": kind + "List",
            "metadata": {},
            "items": [raw] if kind == "Deployment" else [],
        }
        return httpx2.Response(200, content=json.dumps(body).encode())

    with (
        httpx2.Client(
            base_url="https://kube.test", transport=httpx2.MockTransport(serve)
        ) as client,
        patch("cloudshift.kubernetes.time.sleep"),
        patch("cloudshift.kubernetes.datetime") as clock,
    ):
        clock.now.return_value = start
        result = capture(client, cluster)
        assert result.workloads[0].resource_version == "r8"
        assert result.collected_at == start + timedelta(seconds=4)
        assert result.collected_at < retired.collected_at < clock.now.return_value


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

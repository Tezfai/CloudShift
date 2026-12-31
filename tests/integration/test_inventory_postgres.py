"""Exercise the inventory migration, limited roles, rollbacks and API against PostgreSQL."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb
from tests.planning_data import example

from cloudshift import study
from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Cluster, Scan, project
from cloudshift.inventory_store import InventoryConflict, save
from cloudshift.main import create_app
from cloudshift.opencost import AllocationIssue
from cloudshift.planner import Decision, PlanningEvidence
from cloudshift.planning_api import save_evidence

pytestmark = pytest.mark.integration


@pytest.fixture
def config() -> InventorySettings:
    settings = InventorySettings()
    assert settings.database_url is not None
    for url, role in (
        (settings.database_url, "cloudshift_api"),
        (settings.inventory_database_url, "cloudshift_inventory"),
    ):
        fields = conninfo_to_dict(url.get_secret_value())
        if (
            fields["host"] != "127.0.0.1"
            or fields["user"] != role
            or fields["dbname"] != "cloudshift"
        ):
            pytest.fail("Use the disposable PostgreSQL test helper")
    return settings


def sample(*, cluster: Cluster | None = None, namespace: str = "test", count: int = 1) -> Scan:
    cluster = cluster or Cluster(id=uuid4(), name="example")
    workloads = []
    for n in range(count):
        deployment = {
            "metadata": {
                "name": f"invoice-{n}" if n else "invoice",
                "namespace": namespace,
                "resourceVersion": "v1",
                "uid": str(uuid4()),
                "generation": 1,
            },
            "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "invoice"}]}}},
        }
        workloads.append(project(cluster, deployment, [], []))
    return Scan(cluster=cluster, namespace=namespace, workloads=workloads)


def test_inventory_is_append_only_and_api_cannot_write(config: InventorySettings) -> None:
    assert config.database_url is not None
    for credential, writer in ((config.database_url, False), (config.inventory_database_url, True)):
        with psycopg.connect(credential.get_secret_value()) as db:
            for table in (
                "clusters",
                "workloads",
                "scans",
                "workload_versions",
                "planning_evidence",
            ):
                rights = db.execute(
                    """SELECT has_table_privilege(%(table)s,'SELECT'),
                       has_table_privilege(%(table)s,'INSERT'),
                       has_table_privilege(%(table)s,'UPDATE,DELETE,TRUNCATE'),
                       has_schema_privilege('inventory','CREATE')""",
                    {"table": "inventory." + table},
                ).fetchone()
                assert rights == (True, writer, False, False)


def test_replay_conflicts_versions_and_retirement(config: InventorySettings) -> None:
    first = sample()
    item = first.workloads[0]
    writer = config.inventory_database_url
    assert save(writer, first)
    assert not save(writer, first)
    with pytest.raises(InventoryConflict):
        save(writer, first.model_copy(update={"workloads": []}))
    changed = item.model_copy(update={"resource_version": "v2"})
    second = first.model_copy(
        update={
            "id": uuid4(),
            "workloads": [changed],
            "collected_at": first.collected_at + timedelta(seconds=1),
        }
    )
    assert save(writer, second)
    # New API instance and fresh connections read the persisted records.
    path = f"/api/workloads/{item.id}"
    listing = f"/api/clusters/{first.cluster.id}/workloads"
    with TestClient(create_app(Settings())) as api:
        assert first.cluster.model_dump(mode="json") in api.get("/api/clusters").json()
        assert api.get(listing).json()[0]["id"] == str(item.id)
        current = api.get(path)
        assert current.status_code == 200 and current.headers["cache-control"] == "no-store"
        assert current.json()["resource_version"] == "v2"
        assert current.json()["details"]["containers"][0]["requests"]["cpu_millicores"] is None
        history = api.get(path + "/versions").json()
        assert [row["resource_version"] for row in history] == ["v2", "v1"]
        assert len(api.get(path + "/versions?limit=1").json()) == 1
        assert api.get(path + "/versions?limit=0").status_code == 422
        assert api.get(f"/api/clusters/{uuid4()}/workloads").status_code == 404
        empty = first.model_copy(
            update={
                "id": uuid4(),
                "workloads": [],
                "collected_at": second.collected_at + timedelta(seconds=1),
            }
        )
        assert save(writer, empty)
        assert api.get(listing).json() == []
        assert api.get(path).status_code == 404
        assert len(api.get(path + "/versions").json()) == 2


def test_error_rolls_back_whole_scan(config: InventorySettings) -> None:
    scan = sample()
    duplicate = scan.model_copy(update={"workloads": scan.workloads * 2})
    with pytest.raises(psycopg.errors.UniqueViolation):
        save(config.inventory_database_url, duplicate)
    with TestClient(create_app(Settings())) as api:
        assert api.get(f"/api/clusters/{scan.cluster.id}/workloads").status_code == 404
    assert save(config.inventory_database_url, scan)


def test_inventory_statement_count_stays_flat(config: InventorySettings) -> None:
    """Count application statements, excluding connection and transaction control."""
    execute = psycopg.Connection.execute
    counts = []
    for size in (1, 64):
        with patch.object(psycopg.Connection, "execute", autospec=True, side_effect=execute) as sql:
            assert save(config.inventory_database_url, sample(count=size))
        counts.append(sql.call_count)
    assert 0 < counts[0] == counts[1] <= 5


def test_batch_write_rejects_identity_conflict_without_partial_versions(
    config: InventorySettings,
) -> None:
    writer = config.inventory_database_url
    first = sample(count=64)
    assert save(writer, first)
    assert not save(writer, first)
    records = first.workloads.copy()
    records[-1] = records[-1].model_copy(update={"name": "renamed"})
    conflict = first.model_copy(
        update={
            "id": uuid4(),
            "workloads": records,
            "collected_at": first.collected_at + timedelta(seconds=1),
        }
    )
    with pytest.raises(InventoryConflict, match="identity"):
        save(writer, conflict)
    with TestClient(create_app(Settings())) as api:
        listing = api.get(f"/api/clusters/{first.cluster.id}/workloads").json()
        assert {row["scan_id"] for row in listing} == {str(first.id)}
        assert {row["id"] for row in listing} == {str(w.id) for w in first.workloads}
    records[-1] = first.workloads[-1]
    # The failed write left neither its header nor the 63 otherwise valid rows behind.
    assert save(writer, conflict.model_copy(update={"workloads": records}))


def test_inventory_and_planning_agree_on_latest_scope_even_for_late_arrivals(
    config: InventorySettings,
) -> None:
    writer = config.inventory_database_url
    scan, item, bundle = example()
    earlier, later = sorted([uuid4(), uuid4()])
    retired = scan.model_copy(update={"id": later, "workloads": []})
    late_arrival = scan.model_copy(update={"id": earlier})
    another = sample(cluster=scan.cluster, namespace="other")
    unrelated = sample(namespace=scan.namespace)
    # The tie-breaker must be identical even when insertion order disagrees.
    for record in (retired, late_arrival, another, unrelated):
        assert save(writer, record)
    assert save_evidence(writer, bundle.model_copy(update={"scan_id": earlier}))
    listing = f"/api/clusters/{scan.cluster.id}/workloads"
    base = f"/api/workloads/{item.id}"
    with TestClient(create_app(Settings())) as api:
        assert [w["id"] for w in api.get(listing).json()] == [str(another.workloads[0].id)]
        assert api.get(base).status_code == 404
        assert api.get(base + "/evidence").status_code == 404
        assert api.post(base + "/analyze", json={"profile": "stable"}).status_code == 404
        assert api.get(base + "/versions").json()[0]["scan_id"] == str(earlier)
        replacement = sample(cluster=scan.cluster, namespace=scan.namespace)
        assert save(writer, replacement)
        assert api.get(base).status_code == 404
        current = f"/api/workloads/{replacement.workloads[0].id}"
        assert api.get(current).json()["name"] == item.name
        assert api.get(current + "/evidence").status_code == 404


def test_plan_uses_only_evidence_from_latest_scan(config: InventorySettings) -> None:
    scan, item, bundle = example()
    url = config.inventory_database_url
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        save_evidence(url, bundle)
    assert save(url, scan)
    base = f"/api/workloads/{item.id}"
    params = {"profile": "stable"}
    with TestClient(create_app(Settings())) as client:
        assert client.get(base + "/evidence").status_code == 404
        missing = client.post(base + "/analyze", json=params)
        assert missing.json()["reasons"] == ["missing_evidence"]
        assert save_evidence(url, bundle)
        assert not save_evidence(url, bundle)
        with pytest.raises(InventoryConflict):
            save_evidence(url, bundle.model_copy(update={"workload_changed": True}))
        response = client.get(base + "/evidence")
        assert response.headers["cache-control"] == "no-store"
        assert PlanningEvidence.model_validate_json(response.content) == bundle
        decision = client.post(base + "/analyze", json=params)
        assert decision.status_code == 200 and decision.headers["cache-control"] == "no-store"
        result = Decision.model_validate_json(decision.content)
        assert result.candidate and result.evidence_id == bundle.evidence_id
        assert client.post(base + "/analyze", json=params).json() == decision.json()
        assert client.post(base + "/analyze", json={}).json()["reasons"] == ["unknown_profile"]
        assert client.post(base + "/analyze", json={"cost": {}}).status_code == 422
        newer = scan.model_copy(
            update={"id": uuid4(), "collected_at": scan.collected_at + timedelta(seconds=1)}
        )
        assert save(url, newer)
        assert client.get(base + "/evidence").status_code == 404
        assert client.post(base + "/analyze", json=params).json()["candidate"] is None
        empty = newer.model_copy(
            update={
                "id": uuid4(),
                "workloads": [],
                "collected_at": newer.collected_at + timedelta(seconds=1),
            }
        )
        assert save(url, empty)
        assert client.post(base + "/analyze", json=params).status_code == 404


@pytest.mark.parametrize("outage", [True, False])
def test_mixed_workload_and_cost_diagnosis_survive_jsonb_round_trip(
    config: InventorySettings, outage: bool
) -> None:
    scan, item, bundle = example(source_cpu=True)
    bundle.traffic.profile = study.PROFILE
    if outage:
        bundle = bundle.model_copy(update={"cost": None, "cost_issue": AllocationIssue.METRICS})
    assert save(config.inventory_database_url, scan)
    assert save_evidence(config.inventory_database_url, bundle)
    path = f"/api/workloads/{item.id}"
    with TestClient(create_app(Settings())) as client:
        raw = client.get(path + "/evidence")
        assert PlanningEvidence.model_validate_json(raw.content) == bundle
        mismatch = client.post(path + "/analyze", json={"profile": "stable"}).json()
        assert mismatch["candidate"] is None and "traffic_profile_mismatch" in mismatch["reasons"]
        result = Decision.model_validate_json(
            client.post(path + "/analyze", json={"profile": "bursty"}).content
        )
    assert result.evidence_id == bundle.evidence_id
    if outage:
        assert result.candidate is None and result.reasons == [
            "unverified_cost",
            "allocation_metric_unavailable",
        ]
    else:
        assert result.candidate and result.candidate.proposed.cpu_millicores >= 350


def test_corrupt_evidence_is_never_served(config: InventorySettings) -> None:
    scan, item, bundle = example()
    assert save(config.inventory_database_url, scan)
    with psycopg.connect(config.inventory_database_url.get_secret_value()) as db:
        db.execute(
            """INSERT INTO inventory.planning_evidence(scan_id,workload_id,evidence_id,payload)
               VALUES (%s,%s,%s,%s)""",
            (scan.id, item.id, "0" * 64, Jsonb(bundle.model_dump(mode="json"))),
        )
    with TestClient(create_app(Settings())) as client:
        base = f"/api/workloads/{item.id}"
        for response in (client.get(base + "/evidence"), client.post(base + "/analyze", json={})):
            assert response.status_code == 503
            assert response.json() == {"detail": "Planning evidence unavailable"}

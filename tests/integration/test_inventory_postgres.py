"""Exercise the inventory migration, limited roles, rollbacks and API against PostgreSQL."""

from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict

from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Cluster, Scan, project
from cloudshift.inventory_store import InventoryConflict, save
from cloudshift.main import create_app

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


def sample() -> Scan:
    cluster = Cluster(id=uuid4(), name="example")
    deployment = {
        "metadata": {
            "name": "invoice",
            "namespace": "test",
            "resourceVersion": "v1",
            "uid": str(uuid4()),
            "generation": 1,
        },
        "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "invoice"}]}}},
    }
    return Scan(cluster=cluster, namespace="test", workloads=[project(cluster, deployment, [], [])])


def test_inventory_is_append_only_and_api_cannot_write(config: InventorySettings) -> None:
    assert config.database_url is not None
    for credential, writer in ((config.database_url, False), (config.inventory_database_url, True)):
        with psycopg.connect(credential.get_secret_value()) as db:
            for table in ("clusters", "workloads", "scans", "workload_versions"):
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

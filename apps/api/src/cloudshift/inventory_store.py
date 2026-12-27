"""Append-only, transactional PostgreSQL inventory storage and read models."""

from uuid import UUID, uuid5

import psycopg
from fastapi import APIRouter, HTTPException, Query, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime, SecretStr, ValidationError

from cloudshift.config import Settings
from cloudshift.inventory import Cluster, Scan, Workload, digest


class StoredWorkload(Workload):
    cluster_id: UUID
    namespace: str
    scan_id: UUID
    collected_at: AwareDatetime


class InventoryConflict(RuntimeError):
    """An existing identifier cannot be reused with different content."""


# Keep the current workload and its evidence on the same namespace snapshot.
# The scan lookup must precede the version join so empty scans retire workloads.
_FIELDS = """
    w.id,w.name,w.deployment_uid,v.resource_version,v.manifest_digest,
    v.details,s.cluster_id,s.namespace,s.id AS scan_id,s.collected_at
"""
CURRENT_WORKLOAD = f"""
    SELECT {_FIELDS}
    FROM inventory.workloads w
    JOIN inventory.scans s ON s.id=(
        SELECT id FROM inventory.scans
        WHERE cluster_id=w.cluster_id AND namespace=w.namespace
        ORDER BY collected_at DESC,id DESC LIMIT 1
    )
    JOIN inventory.workload_versions v ON v.scan_id=s.id AND v.workload_id=w.id
    WHERE w.id=%s
"""
_CLUSTER_WORKLOADS = f"""
    SELECT {_FIELDS}
    FROM (
        SELECT DISTINCT ON (namespace) id,cluster_id,namespace,collected_at
        FROM inventory.scans WHERE cluster_id=%s
        ORDER BY namespace,collected_at DESC,id DESC
    ) s
    JOIN inventory.workload_versions v ON v.scan_id=s.id
    JOIN inventory.workloads w ON w.id=v.workload_id
    ORDER BY s.collected_at DESC,s.id DESC,w.name,w.id
"""
_HISTORY = f"""
    SELECT {_FIELDS}
    FROM inventory.workload_versions v
    JOIN inventory.scans s ON s.id=v.scan_id
    JOIN inventory.workloads w ON w.id=v.workload_id
    WHERE v.workload_id=%s ORDER BY s.collected_at DESC,s.id DESC LIMIT %s
"""


def save(url: SecretStr, scan: Scan) -> bool:
    """Insert an entire namespace snapshot, or do nothing on an identical retry."""
    if any(w.id != uuid5(scan.cluster.id, str(w.deployment_uid)) for w in scan.workloads):
        raise InventoryConflict("Workload identity mismatch")
    payload = scan.model_dump(mode="json")
    fingerprint = digest(payload)
    scope = (scan.cluster.id, scan.namespace)
    with psycopg.connect(
        url.get_secret_value(), connect_timeout=4, options="-c statement_timeout=10000"
    ) as conn:
        conn.execute(
            "INSERT INTO inventory.clusters (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (scan.cluster.id, scan.cluster.name),
        )
        if conn.execute(
            "SELECT name FROM inventory.clusters WHERE id=%s", (scan.cluster.id,)
        ).fetchone() != (scan.cluster.name,):
            raise InventoryConflict("Cluster identity mismatch")
        inserted = conn.execute(
            """INSERT INTO inventory.scans (id, cluster_id, namespace, collected_at, payload_digest)
               VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
            (scan.id, *scope, scan.collected_at, fingerprint),
        )
        if not inserted.rowcount:
            prior = conn.execute(
                "SELECT payload_digest FROM inventory.scans WHERE id=%s", (scan.id,)
            ).fetchone()
            if prior != (fingerprint,):
                raise InventoryConflict("Conflicting inventory replay")
            return False
        if scan.workloads:
            # Two set operations instead of three synchronous round trips per Deployment.
            identities = [
                {key: row[key] for key in ("id", "name", "deployment_uid")}
                for row in payload["workloads"]
            ]
            conn.execute(
                """INSERT INTO inventory.workloads (id, cluster_id, namespace, name, deployment_uid)
                   SELECT id,%s,%s,name,deployment_uid
                   FROM jsonb_to_recordset(%s) AS x(id uuid,name text,deployment_uid uuid)
                   ORDER BY id ON CONFLICT DO NOTHING""",
                (*scope, Jsonb(identities)),
            )
            versions = conn.execute(
                """INSERT INTO inventory.workload_versions
                   (scan_id, cluster_id, namespace, workload_id, resource_version,
                    manifest_digest, details)
                   SELECT %s,w.cluster_id,w.namespace,w.id,
                          x.resource_version,x.manifest_digest,x.details
                   FROM jsonb_to_recordset(%s) AS x(
                       id uuid,name text,deployment_uid uuid,resource_version text,
                       manifest_digest text,details jsonb
                   )
                   JOIN inventory.workloads w USING (id,name,deployment_uid)
                   WHERE w.cluster_id=%s AND w.namespace=%s""",
                (scan.id, Jsonb(payload["workloads"]), *scope),
            )
            if versions.rowcount != len(scan.workloads):
                raise InventoryConflict("Workload identity mismatch")
    return True


def inventory_router(settings: Settings) -> APIRouter:
    router = APIRouter(prefix="/api", tags=["Inventory"])
    headers = {"Cache-Control": "no-store"}

    def unavailable() -> HTTPException:
        return HTTPException(503, "Inventory unavailable", headers=headers)

    @router.get("/clusters")
    def clusters(response: Response) -> list[Cluster]:
        """List clusters with stored observations. This performs no Kubernetes calls."""
        response.headers.update(headers)
        if settings.database_url is None:
            raise unavailable()
        try:
            with psycopg.connect(
                settings.database_url.get_secret_value(),
                connect_timeout=3,
                options="-c statement_timeout=3000",
                row_factory=dict_row,
            ) as db:
                rows = db.execute("SELECT id, name FROM inventory.clusters ORDER BY name, id")
                return [Cluster.model_validate(row) for row in rows]
        except (psycopg.Error, ValidationError):
            raise unavailable() from None

    def records(
        *,
        cluster_id: UUID | None = None,
        workload_id: UUID | None = None,
        history: bool = False,
        limit: int = 1,
    ) -> list[StoredWorkload]:
        if settings.database_url is None:
            raise unavailable()
        try:
            with psycopg.connect(
                settings.database_url.get_secret_value(),
                connect_timeout=3,
                options="-c statement_timeout=3000",
                row_factory=dict_row,
            ) as db:
                if (
                    cluster_id
                    and not db.execute(
                        "SELECT 1 FROM inventory.clusters WHERE id=%s", (cluster_id,)
                    ).fetchone()
                ):
                    raise HTTPException(404, "Cluster not found", headers=headers)
                if cluster_id is not None:
                    rows = db.execute(_CLUSTER_WORKLOADS, (cluster_id,))
                elif history:
                    rows = db.execute(_HISTORY, (workload_id, limit))
                else:
                    rows = db.execute(CURRENT_WORKLOAD, (workload_id,))
                return [StoredWorkload.model_validate(row) for row in rows]
        except (psycopg.Error, ValidationError):
            raise unavailable() from None

    @router.get("/clusters/{cluster_id}/workloads")
    def workloads(cluster_id: UUID, response: Response) -> list[StoredWorkload]:
        """Return Deployments in each namespace's latest complete scan."""
        response.headers.update(headers)
        return records(cluster_id=cluster_id)

    @router.get("/workloads/{workload_id}")
    def workload(workload_id: UUID, response: Response) -> StoredWorkload:
        response.headers.update(headers)
        items = records(workload_id=workload_id)
        if not items:
            raise HTTPException(404, "Workload not in current inventory", headers=headers)
        return items[0]

    @router.get("/workloads/{workload_id}/versions")
    def versions(
        workload_id: UUID, response: Response, limit: int = Query(default=20, ge=1, le=100)
    ) -> list[StoredWorkload]:
        """Return the latest observed versions, including retired Deployments."""
        response.headers.update(headers)
        items = records(workload_id=workload_id, history=True, limit=limit)
        if not items:
            raise HTTPException(404, "Workload not found", headers=headers)
        return items

    return router

"""Append-only, transactional PostgreSQL inventory storage and read models."""

from datetime import datetime
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, Query, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr, ValidationError

from cloudshift.config import Settings
from cloudshift.inventory import Cluster, Scan, Workload, digest


class StoredWorkload(Workload):
    cluster_id: UUID
    namespace: str
    scan_id: UUID
    collected_at: datetime


class InventoryConflict(RuntimeError):
    """An existing identifier cannot be reused with different content."""


def save(url: SecretStr, scan: Scan) -> bool:
    """Insert an entire namespace snapshot, or do nothing on an identical retry."""
    fingerprint = digest(scan.model_dump(mode="json"))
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
        for item in scan.workloads:
            conn.execute(
                """INSERT INTO inventory.workloads (id, cluster_id, namespace, name, deployment_uid)
                   VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                (item.id, *scope, item.name, item.deployment_uid),
            )
            identity = conn.execute(
                "SELECT name, deployment_uid FROM inventory.workloads WHERE id=%s", (item.id,)
            ).fetchone()
            if identity != (item.name, item.deployment_uid):
                raise InventoryConflict("Workload identity mismatch")
            conn.execute(
                """INSERT INTO inventory.workload_versions
                   (scan_id, cluster_id, namespace, workload_id, resource_version,
                    manifest_digest, details) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    scan.id,
                    *scope,
                    item.id,
                    item.resource_version,
                    item.manifest_digest,
                    Jsonb(item.details.model_dump(mode="json")),
                ),
            )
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
                rows = db.execute(
                    """
                    WITH latest AS (
                      SELECT DISTINCT ON (cluster_id, namespace) id
                      FROM inventory.scans
                      ORDER BY cluster_id, namespace, collected_at DESC, id DESC
                    )
                    SELECT w.id,w.name,w.deployment_uid,v.resource_version,v.manifest_digest,
                           v.details,s.cluster_id,s.namespace,s.id AS scan_id,s.collected_at
                    FROM inventory.workload_versions v
                    JOIN inventory.scans s ON s.id=v.scan_id
                    JOIN inventory.workloads w ON w.id=v.workload_id
                    WHERE (%(history)s OR s.id IN (SELECT id FROM latest))
                      AND (%(cluster)s::uuid IS NULL OR s.cluster_id=%(cluster)s)
                      AND (%(workload)s::uuid IS NULL OR w.id=%(workload)s)
                    ORDER BY s.collected_at DESC,s.id DESC,w.name,w.id
                    LIMIT %(limit)s
                    """,
                    {
                        "history": history,
                        "cluster": cluster_id,
                        "workload": workload_id,
                        "limit": limit if history else None,
                    },
                )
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

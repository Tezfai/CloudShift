"""Append a collector's evidence once. The HTTP interface can only read it."""

from datetime import UTC, datetime
from uuid import UUID

import psycopg
from fastapi import APIRouter, HTTPException, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr, ValidationError

from cloudshift.config import Settings
from cloudshift.inventory import Record
from cloudshift.inventory_store import InventoryConflict, StoredWorkload
from cloudshift.planner import Decision, PlanningEvidence, analyze
from cloudshift.sizing import Profile


def save_evidence(url: SecretStr, evidence: PlanningEvidence) -> bool:
    key = (evidence.scan_id, evidence.workload_id)
    fingerprint = evidence.evidence_id
    with psycopg.connect(
        url.get_secret_value(), connect_timeout=4, options="-c statement_timeout=10000"
    ) as db:
        result = db.execute(
            """INSERT INTO inventory.planning_evidence(scan_id,workload_id,evidence_id,payload)
               VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (*key, fingerprint, Jsonb(evidence.model_dump(mode="json"))),
        )
        if result.rowcount:
            return True
        previous = db.execute(
            """SELECT evidence_id FROM inventory.planning_evidence
               WHERE scan_id=%s AND workload_id=%s""",
            key,
        ).fetchone()
        if previous != (fingerprint,):
            raise InventoryConflict("Conflicting evidence replay")
        return False


class AnalysisRequest(Record):
    profile: Profile = "unknown"


def planning_router(settings: Settings) -> APIRouter:
    router = APIRouter(prefix="/api/workloads", tags=["Planning"])
    headers = {"Cache-Control": "no-store"}

    def latest(workload_id: UUID) -> tuple[StoredWorkload, PlanningEvidence | None]:
        unavailable = HTTPException(503, "Planning evidence unavailable", headers=headers)
        if settings.database_url is None:
            raise unavailable
        try:
            with psycopg.connect(
                settings.database_url.get_secret_value(),
                connect_timeout=3,
                options="-c statement_timeout=3000",
                row_factory=dict_row,
            ) as db:
                # Resolve the latest namespace scan and its exact evidence in one snapshot.
                row = db.execute(
                    """
                    SELECT w.id,w.name,w.deployment_uid,v.resource_version,v.manifest_digest,
                           v.details,s.cluster_id,s.namespace,s.id AS scan_id,s.collected_at,
                           c.name AS cluster_name,p.evidence_id,p.payload
                    FROM inventory.workloads w
                    JOIN inventory.clusters c ON c.id=w.cluster_id
                    JOIN inventory.scans s ON s.id=(
                        SELECT id FROM inventory.scans
                        WHERE cluster_id=w.cluster_id AND namespace=w.namespace
                        ORDER BY collected_at DESC,id DESC LIMIT 1
                    )
                    JOIN inventory.workload_versions v ON v.scan_id=s.id AND v.workload_id=w.id
                    LEFT JOIN inventory.planning_evidence p
                        ON p.scan_id=s.id AND p.workload_id=w.id
                    WHERE w.id=%s
                    """,
                    (workload_id,),
                ).fetchone()
            if not row:
                raise HTTPException(404, "Workload not in current inventory", headers=headers)
            name, fingerprint, payload = (
                row.pop("cluster_name"),
                row.pop("evidence_id"),
                row.pop("payload"),
            )
            item = StoredWorkload.model_validate(row)
            if payload is None:
                return item, None
            evidence = PlanningEvidence.model_validate(payload)
            if (
                evidence.evidence_id != fingerprint
                or evidence.cluster.name != name
                or evidence.cluster.id != item.cluster_id
                or evidence.scan_id != item.scan_id
                or evidence.workload_id != item.id
            ):
                raise unavailable
            return item, evidence
        except (psycopg.Error, ValidationError, ValueError):
            raise unavailable from None

    @router.get("/{workload_id}/evidence")
    def evidence(workload_id: UUID, response: Response) -> PlanningEvidence:
        """Inspect the source queries, coverage, usage, traffic and reconciled prices."""
        response.headers.update(headers)
        _, data = latest(workload_id)
        if data is None:
            raise HTTPException(404, "No evidence for this scan", headers=headers)
        return data

    @router.post("/{workload_id}/analyze")
    def plan(workload_id: UUID, request: AnalysisRequest, response: Response) -> Decision:
        """Evaluate a profile against stored evidence without writing or contacting Kubernetes."""
        response.headers.update(headers)
        item, data = latest(workload_id)
        return analyze(item, data, request.profile, datetime.now(UTC))

    return router

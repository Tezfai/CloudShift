"""The isolated review API has no deployment or patch-export endpoint."""

import secrets
from typing import Annotated, Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg import sql
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from pydantic import AwareDatetime

from cloudshift.config import ReviewSettings
from cloudshift.inventory import Digest, Record
from cloudshift.safety import Blocked, Gate, Ticket

Action = Literal["approve-experiment", "reject"]
ReviewStatus = Literal["pending", "approved", "rejected", "consumed", "expired", "superseded"]

# Use the same snapshot for the eligibility check and the associated write.
# Cluster validation runs outside the transaction, never while holding a connection.
ELIGIBILITY = sql.SQL("""
    WITH eligible AS (
        SELECT 1 FROM inventory.planning_evidence e
        JOIN inventory.workload_versions v USING (scan_id, workload_id)
        WHERE e.scan_id=%(scan)s AND e.workload_id=%(workload)s
          AND e.evidence_id=%(evidence)s AND v.resource_version=%(version)s
          AND v.manifest_digest=%(manifest)s AND v.cluster_id=%(cluster)s
          AND v.scan_id=(SELECT id FROM inventory.scans
                         WHERE cluster_id=v.cluster_id AND namespace=v.namespace
                         ORDER BY collected_at DESC,id DESC LIMIT 1)
          AND clock_timestamp()>=%(issued)s AND clock_timestamp()<%(expires)s
    )
""")


class Confirmation(Record):
    review_id: Digest


class Receipt(Record):
    id: UUID
    review_id: Digest
    reviewer: str
    action: Action
    decided_at: AwareDatetime
    expires_at: AwareDatetime


class Recommendation(Record):
    review_id: Digest
    ticket: Ticket
    decision: Receipt | None
    expired: bool
    # Historical offline records have no live status.
    status: ReviewStatus | None = None


class ReviewSession:
    """Bind a single preview to an authenticated reviewer. Never renew an expired review."""

    def __init__(self, settings: ReviewSettings, gate: Gate) -> None:
        self.settings = settings
        self.gate = gate
        self.ticket = gate.prepare()

    def _connect(self) -> psycopg.Connection[DictRow]:
        return psycopg.connect(
            self.settings.approval_database_url.get_secret_value(),
            connect_timeout=3,
            options="-c statement_timeout=4000",
            row_factory=dict_row,
        )

    def _params(self) -> dict[str, object]:
        ticket = self.ticket
        return {
            "scan": ticket.scan_id,
            "workload": ticket.workload_id,
            "evidence": ticket.evidence_id,
            "version": ticket.resource_version,
            "manifest": ticket.source_digest,
            "cluster": ticket.cluster.id,
            "issued": ticket.issued_at,
            "expires": ticket.expires_at,
            "candidate": ticket.candidate_id,
            "review": ticket.review_id,
        }

    def inspect(self) -> Recommendation:
        with self._connect() as db:
            row = db.execute(
                ELIGIBILITY
                + sql.SQL("""
                SELECT EXISTS (SELECT 1 FROM eligible) AS eligible,
                       clock_timestamp()>=%(expires)s AS expired,
                       c.id IS NOT NULL AS consumed,
                       d.id,d.review_id,d.reviewer,d.action,d.decided_at,d.expires_at
                FROM (SELECT 1) AS request
                LEFT JOIN safety.decisions d ON d.candidate_id=%(candidate)s
                LEFT JOIN safety.consumed c USING (id)
            """),
                self._params(),
            ).fetchone()
        if row is None:
            raise Blocked("review_unavailable")
        eligible, expired, consumed = row.pop("eligible"), row.pop("expired"), row.pop("consumed")
        receipt = Receipt.model_validate(row) if row["id"] else None
        if receipt and receipt.review_id != self.ticket.review_id:
            raise Blocked("different_review")
        status: ReviewStatus
        if consumed:
            status = "consumed"
        elif receipt and receipt.action == "reject":
            status = "rejected"
        elif expired:
            status = "expired"
        elif not eligible:
            status = "superseded"
        else:
            status = "approved" if receipt else "pending"
        return Recommendation(
            review_id=self.ticket.review_id,
            ticket=self.ticket,
            decision=receipt,
            expired=expired,
            status=status,
        )

    def decide(self, confirmation: Confirmation, action: Action) -> Receipt:
        ticket = self.ticket
        if confirmation.review_id != ticket.review_id:
            raise Blocked("review_mismatch")
        # Reject duplicate requests before admission checks. A concurrent
        # winner or newer scan can still invalidate this check, so guard the INSERT too.
        review = self.inspect()
        if review.decision:
            raise Blocked("already_decided")
        if review.status != "pending":
            raise Blocked("expired_or_superseded")
        if action == "approve-experiment":
            self.gate.recheck(ticket)
        with self._connect() as db:
            row = db.execute(
                ELIGIBILITY
                + sql.SQL("""
                INSERT INTO safety.decisions
                    (id,candidate_id,review_id,scan_id,workload_id,reviewer,action,expires_at,ticket)
                SELECT %(id)s,%(candidate)s,%(review)s,%(scan)s,%(workload)s,%(reviewer)s,
                       %(action)s,%(expires)s,%(ticket)s
                FROM eligible
                ON CONFLICT DO NOTHING
                RETURNING id,review_id,reviewer,action,decided_at,expires_at
            """),
                {
                    **self._params(),
                    "id": uuid4(),
                    "reviewer": self.settings.approval_reviewer,
                    "action": action,
                    "ticket": Jsonb(ticket.model_dump(mode="json")),
                },
            ).fetchone()
            if row is None:
                raise Blocked("decision_conflict")
            return Receipt.model_validate(row)

    def consume(self, receipt_id: UUID) -> None:
        """One-time internal check for an isolated experiment. No Kubernetes write follows."""
        review = self.inspect()
        receipt = review.decision
        if (
            not receipt
            or receipt.id != receipt_id
            or receipt.action != "approve-experiment"
            or receipt.reviewer != self.settings.approval_reviewer
            or receipt.expires_at != self.ticket.expires_at
        ):
            raise Blocked("not_approved")
        if review.status != "approved":
            raise Blocked("expired_or_consumed")
        self.gate.recheck(self.ticket)
        with self._connect() as db:
            consumed = db.execute(
                ELIGIBILITY
                + sql.SQL("""
                INSERT INTO safety.consumed(id)
                SELECT id FROM safety.decisions
                WHERE id=%(id)s AND review_id=%(review)s AND action='approve-experiment'
                  AND expires_at>clock_timestamp() AND EXISTS (SELECT 1 FROM eligible)
                ON CONFLICT DO NOTHING
            """),
                {**self._params(), "id": receipt_id},
            )
            if not consumed.rowcount:
                raise Blocked("expired_or_consumed")


def review_app(session: ReviewSession) -> FastAPI:
    """Mount only on the separate loopback reviewer, never the inventory API."""
    bearer = HTTPBearer(auto_error=False)

    def authenticate(
        candidate_id: Digest,
        response: Response,
        auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> None:
        response.headers["Cache-Control"] = "no-store"
        if (
            auth is None
            or not auth.credentials.isascii()
            or not secrets.compare_digest(
                auth.credentials, session.settings.approval_token.get_secret_value()
            )
        ):
            raise HTTPException(
                401,
                "Authentication required",
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
            )
        if candidate_id != session.ticket.candidate_id:
            raise HTTPException(
                404, "Unknown recommendation", headers={"Cache-Control": "no-store"}
            )

    app = FastAPI(title="CloudShift local experiment review", dependencies=[Depends(authenticate)])
    path = "/api/recommendations/{candidate_id}"

    @app.exception_handler(RequestValidationError)
    def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            {"detail": "Invalid review request"}, 422, headers={"Cache-Control": "no-store"}
        )

    @app.exception_handler(Blocked)
    def blocked(request: Request, exc: Blocked) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, 409, headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    def unavailable(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            {"detail": "Review unavailable"}, 503, headers={"Cache-Control": "no-store"}
        )

    @app.get(path)
    def inspect() -> Recommendation:
        return session.inspect()

    @app.post(path + "/approve-experiment")
    def approve(body: Confirmation) -> Receipt:
        return session.decide(body, "approve-experiment")

    @app.post(path + "/reject")
    def reject(body: Confirmation) -> Receipt:
        return session.decide(body, "reject")

    return app

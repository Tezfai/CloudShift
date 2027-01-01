"""The isolated review API has no deployment or patch-export endpoint."""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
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
from pydantic import AwareDatetime, ValidationError

from cloudshift.config import ReviewSettings
from cloudshift.inventory import Digest, Record
from cloudshift.safety import Blocked, Gate, Ticket

Action = Literal["approve-experiment", "reject"]
ReviewStatus = Literal[
    "pending", "approved", "rejected", "consumed", "expired", "superseded", "cancelled"
]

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


class ReviewHistory(Record):
    """The review ledger as of one database snapshot. Never an execution credential."""

    review_id: Digest
    candidate_id: Digest
    reviewer: str
    status: ReviewStatus
    issued_at: AwareDatetime
    opened_at: AwareDatetime
    expires_at: AwareDatetime
    expired: bool
    decision: Receipt | None
    cancelled_at: AwareDatetime | None
    consumed_at: AwareDatetime | None


class Recommendation(Record):
    review_id: Digest
    ticket: Ticket
    decision: Receipt | None
    expired: bool
    # Historical offline records have no live status.
    status: ReviewStatus | None = None


def _connect(settings: ReviewSettings) -> psycopg.Connection[DictRow]:
    db = psycopg.connect(
        settings.approval_database_url.get_secret_value(),
        connect_timeout=3,
        options="-c statement_timeout=4000",
        row_factory=dict_row,
    )
    # After a lock wait the following statement must see the winner's commit.
    db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    return db


def load_ticket(settings: ReviewSettings, review_id: Digest) -> Ticket:
    """Load only a checkpoint belonging to this reviewer. Never trust a local JSON grant."""
    with _connect(settings) as db:
        row = db.execute(
            "SELECT ticket FROM safety.review_checkpoints WHERE review_id=%s AND reviewer=%s",
            (review_id, settings.approval_reviewer),
        ).fetchone()
    if not row:
        raise Blocked("checkpoint_unavailable")
    try:
        ticket = Ticket.model_validate(row["ticket"])
    except ValidationError:
        raise Blocked("checkpoint_invalid") from None
    if ticket.review_id != review_id:
        raise Blocked("checkpoint_invalid")
    return ticket


class ReviewSession:
    """Bind a single preview to an authenticated reviewer. Never renew an expired review."""

    def __init__(
        self, settings: ReviewSettings, gate: Gate, *, resume: Digest | None = None
    ) -> None:
        self.settings = settings
        self.gate = gate
        if resume is None:
            self.ticket = gate.prepare()
            self._open()
        else:
            self.ticket = load_ticket(settings, resume)
            if self.history().status not in ("pending", "approved"):
                raise Blocked("review_not_resumable")
            gate.recheck(self.ticket)
            # Cancellation or a superseding scan can arrive during the live checks.
            if self.history().status not in ("pending", "approved"):
                raise Blocked("review_not_resumable")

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
            "reviewer": self.settings.approval_reviewer,
            "ticket": Jsonb(ticket.model_dump(mode="json")),
        }

    def _open(self) -> None:
        with _connect(self.settings) as db:
            saved = db.execute(
                ELIGIBILITY
                + sql.SQL("""
                INSERT INTO safety.review_checkpoints
                    (review_id,candidate_id,reviewer,scan_id,workload_id,ticket)
                SELECT %(review)s,%(candidate)s,%(reviewer)s,%(scan)s,%(workload)s,%(ticket)s
                FROM eligible
                WHERE NOT EXISTS (
                    SELECT 1 FROM safety.decisions WHERE candidate_id=%(candidate)s
                )
                ON CONFLICT DO NOTHING
            """),
                self._params(),
            )
            if saved.rowcount != 1:
                raise Blocked("checkpoint_conflict")

    def _history(self, db: psycopg.Connection[DictRow]) -> ReviewHistory:
        row = db.execute(
            ELIGIBILITY
            + sql.SQL("""
            SELECT EXISTS (SELECT 1 FROM eligible) AS eligible,
                   clock_timestamp()>=%(expires)s AS expired,
                   p.opened_at, x.cancelled_at, c.consumed_at,
                   d.id,d.review_id,d.reviewer,d.action,d.decided_at,d.expires_at,
                   d.ticket=p.ticket AS same_ticket
            FROM safety.review_checkpoints p
            LEFT JOIN safety.review_cancellations x USING (review_id)
            LEFT JOIN safety.decisions d USING (candidate_id)
            LEFT JOIN safety.consumed c ON c.id=d.id
            WHERE p.review_id=%(review)s AND p.candidate_id=%(candidate)s
              AND p.reviewer=%(reviewer)s AND p.ticket=%(ticket)s
        """),
            self._params(),
        ).fetchone()
        if row is None:
            raise Blocked("review_unavailable")
        ticket = self.ticket
        eligible, expired = row.pop("eligible"), row.pop("expired")
        opened, cancelled = row.pop("opened_at"), row.pop("cancelled_at")
        consumed, same_ticket = row.pop("consumed_at"), row.pop("same_ticket")
        receipt = Receipt.model_validate(row) if row["id"] else None
        if receipt and (
            not same_ticket
            or receipt.review_id != ticket.review_id
            or receipt.reviewer != self.settings.approval_reviewer
            or receipt.expires_at != ticket.expires_at
            or not opened <= receipt.decided_at < ticket.expires_at
        ):
            raise Blocked("different_review")
        if (
            not ticket.issued_at <= opened < ticket.expires_at
            or (consumed and cancelled)
            or ((consumed or cancelled) and receipt and receipt.action != "approve-experiment")
            or (consumed and not receipt)
        ):
            raise Blocked("inconsistent_history")
        status: ReviewStatus
        if consumed:
            status = "consumed"
        elif cancelled:
            status = "cancelled"
        elif receipt and receipt.action == "reject":
            status = "rejected"
        elif expired:
            status = "expired"
        elif not eligible:
            status = "superseded"
        else:
            status = "approved" if receipt else "pending"
        return ReviewHistory(
            review_id=ticket.review_id,
            candidate_id=ticket.candidate_id,
            reviewer=self.settings.approval_reviewer,
            status=status,
            issued_at=ticket.issued_at,
            opened_at=opened,
            expires_at=ticket.expires_at,
            expired=expired,
            decision=receipt,
            cancelled_at=cancelled,
            consumed_at=consumed,
        )

    def history(self) -> ReviewHistory:
        with _connect(self.settings) as db:
            return self._history(db)

    def inspect(self) -> Recommendation:
        history = self.history()
        return Recommendation(
            review_id=history.review_id,
            ticket=self.ticket,
            decision=history.decision,
            expired=history.expired,
            status=history.status,
        )

    @contextmanager
    def _transition(self) -> Iterator[tuple[psycopg.Connection[DictRow], ReviewHistory]]:
        # Serialize all writers for a review across processes. A prefix collision
        # only adds contention. The full identifiers are checked on every read.
        key = int(self.ticket.review_id[:15], 16)
        with _connect(self.settings) as db:
            db.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (key,))
            yield db, self._history(db)

    def cancel(self, confirmation: Confirmation) -> ReviewHistory:
        """Withdraw a pending or unused approved review. Never revoke a running job."""
        if confirmation.review_id != self.ticket.review_id:
            raise Blocked("review_mismatch")
        with self._transition() as (db, history):
            if history.status not in ("pending", "approved"):
                raise Blocked("review_not_cancellable")
            result = db.execute(
                ELIGIBILITY
                + sql.SQL("""
                INSERT INTO safety.review_cancellations(review_id)
                SELECT %(review)s FROM eligible ON CONFLICT DO NOTHING
            """),
                self._params(),
            )
            if result.rowcount != 1:
                raise Blocked("review_not_cancellable")
            return self._history(db)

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
        with self._transition() as (db, history):
            if history.status != "pending":
                raise Blocked("decision_conflict")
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
                {**self._params(), "id": uuid4(), "action": action},
            ).fetchone()
            if row is None:
                raise Blocked("decision_conflict")
            return Receipt.model_validate(row)

    def consume(self, receipt_id: UUID) -> None:
        """Consume a fresh decision once, without starting an experiment."""
        with self.claim(receipt_id):
            pass

    @contextmanager
    def claim(self, receipt_id: UUID) -> Iterator[psycopg.Connection[DictRow]]:
        """Bind one-time consumption and schedule registration in a single transaction."""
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
        with self._transition() as (db, history):
            if history.status != "approved" or history.decision != receipt:
                raise Blocked("expired_or_consumed")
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
            yield db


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

    @app.get(path + "/history")
    def history() -> ReviewHistory:
        return session.history()

    @app.post(path + "/cancel")
    def cancel(body: Confirmation) -> ReviewHistory:
        return session.cancel(body)

    @app.post(path + "/approve-experiment")
    def approve(body: Confirmation) -> Receipt:
        return session.decide(body, "approve-experiment")

    @app.post(path + "/reject")
    def reject(body: Confirmation) -> Receipt:
        return session.decide(body, "reject")

    return app

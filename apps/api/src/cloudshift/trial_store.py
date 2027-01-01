"""Append-only trial leases for one approved schedule. Never resume ambiguous writes."""

from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from cloudshift import study
from cloudshift.approval import ReviewSession
from cloudshift.experiments import (
    Setup,
    Trial,
    Verdict,
    evaluate,
    failures,
    sequence_issue,
    summarize,
)
from cloudshift.safety import Blocked


class Ledger:
    def __init__(self, url: SecretStr, setup: Setup) -> None:
        self._url = url
        self.setup = setup

    def _connect(self) -> psycopg.Connection[tuple[object, ...]]:
        return psycopg.connect(
            self._url.get_secret_value(), connect_timeout=4, options="-c statement_timeout=5000"
        )

    def begin(self, session: ReviewSession, receipt_id: UUID) -> None:
        s, t = self.setup, session.ticket
        if (
            s.protocol.mode != "controlled"
            or not s.protocol.v6
            or not s.protocol.design
            or session.settings.approval_database_url != self._url
            or s.review_id != t.review_id
            or s.candidate_id != t.candidate_id
            or t.experiment_digest != s.protocol.fingerprint
            or t.source_digest != s.source_digest
            or not t.basis
            or t.basis.profile != "bursty"
            or session.gate.snapshot.evidence.traffic.profile != study.PROFILE
            or t.basis.proposed != s.proposed
            or t.basis.current != s.current
            or s.cluster_id != t.cluster.id
            or s.cluster != t.cluster.name
            or s.namespace_uid != t.sandbox.uid
            or s.namespace != t.sandbox.namespace
        ):
            raise Blocked("wrong_experiment")
        # No grant is stranded if schedule registration rolls back. A committed
        # claim is still single-use, even if the caller lost the acknowledgement.
        with session.claim(receipt_id) as db:
            started = db.execute(
                """
                INSERT INTO safety.experiments(run_id,approval_id,protocol_digest,setup)
                SELECT %s,d.id,%s,%s FROM safety.decisions d
                JOIN safety.consumed c USING(id)
                WHERE d.id=%s AND d.action='approve-experiment' AND d.review_id=%s
                  AND d.ticket->>'experiment_digest'=%s AND d.expires_at>clock_timestamp()
                ON CONFLICT DO NOTHING
            """,
                (
                    s.run_id,
                    s.protocol.fingerprint,
                    Jsonb(s.model_dump(mode="json")),
                    receipt_id,
                    t.review_id,
                    s.protocol.fingerprint,
                ),
            )
            if started.rowcount != 1:
                raise Blocked("grant_expired_or_already_used")

    def _measurements(self, db: psycopg.Connection[tuple[object, ...]]) -> list[Trial]:
        stored = db.execute(
            "SELECT measurements FROM safety.trial_results WHERE run_id=%s ORDER BY ordinal",
            (self.setup.run_id,),
        ).fetchall()
        return [Trial.model_validate(record[0]) for record in stored]

    def claim(self, index: int) -> None:
        """Claim the next arm immediately before CREATE, once, with no network work in SQL."""
        s = self.setup
        if not s.protocol.v6 or not s.protocol.design or not 0 <= index < len(s.protocol.order):
            raise Blocked("invalid_trial")
        with self._connect() as db:
            if index:
                # Results are append-only. A stored failure is valuable for
                # audit but must never authorize another deployment.
                try:
                    rows = self._measurements(db)
                    if len(rows) != index:
                        raise Blocked("trial_not_authorized")
                    if sequence_issue(s, rows):
                        raise Blocked("previous_trial_failed")
                    row = rows[-1]
                    summary = summarize(s, row)
                except ValueError:
                    raise Blocked("previous_trial_failed") from None
                if failures(s.protocol, row, summary):
                    raise Blocked("previous_trial_failed")
            result = db.execute(
                """
                INSERT INTO safety.trials(run_id,ordinal,arm)
                SELECT e.run_id,%(index)s,%(arm)s FROM safety.experiments e
                JOIN safety.decisions d ON d.id=e.approval_id
                JOIN safety.consumed c ON c.id=e.approval_id
                JOIN inventory.workload_versions v USING(scan_id,workload_id)
                WHERE e.run_id=%(run)s AND e.protocol_digest=%(protocol)s
                  AND e.setup=%(setup)s AND d.review_id=%(review)s
                  AND clock_timestamp()<c.consumed_at+make_interval(mins => %(minutes)s)
                  AND (%(index)s>0 OR clock_timestamp()<d.expires_at)
                  AND v.scan_id=(SELECT id FROM inventory.scans
                      WHERE cluster_id=v.cluster_id AND namespace=v.namespace
                      ORDER BY collected_at DESC,id DESC LIMIT 1)
                  AND NOT EXISTS(SELECT 1 FROM safety.outcomes WHERE run_id=e.run_id)
                  AND (SELECT count(*) FROM safety.trial_results WHERE run_id=e.run_id)=%(index)s
                ON CONFLICT DO NOTHING
            """,
                {
                    "index": index,
                    "minutes": s.protocol.lease_minutes,
                    "arm": s.protocol.order[index],
                    "run": s.run_id,
                    "protocol": s.protocol.fingerprint,
                    "setup": Jsonb(s.model_dump(mode="json")),
                    "review": s.review_id,
                },
            )
            if result.rowcount != 1:
                raise Blocked("trial_not_authorized")

    def record(self, row: Trial) -> None:
        if (
            row.run_id != self.setup.run_id
            or row.protocol_digest != self.setup.protocol.fingerprint
            or row.index >= len(self.setup.protocol.order)
            or self.setup.protocol.order[row.index] != row.arm
        ):
            raise Blocked("wrong_trial")
        with self._connect() as db:
            result = db.execute(
                """
                INSERT INTO safety.trial_results(run_id,ordinal,measurements)
                SELECT t.run_id,t.ordinal,%s FROM safety.trials t
                WHERE t.run_id=%s AND t.ordinal=%s AND t.arm=%s
                  AND NOT EXISTS (SELECT 1 FROM safety.outcomes WHERE run_id=t.run_id)
                ON CONFLICT DO NOTHING
                """,
                (Jsonb(row.model_dump(mode="json")), row.run_id, row.index, row.arm),
            )
            if result.rowcount != 1:
                raise Blocked("trial_not_recordable")

    def finish(self, verdict: Verdict) -> None:
        with self._connect() as db:
            # Infrastructure aborts and attributed pod faults may have no
            # measurements. A positive or statistical result always needs proof.
            if verdict.status not in ("invalid", "rejected") or verdict.summaries:
                try:
                    reproduced = evaluate(self.setup, self._measurements(db))
                except ValueError:
                    raise Blocked("unverified_outcome") from None
                if reproduced != verdict:
                    raise Blocked("unverified_outcome")
            db.execute(
                "INSERT INTO safety.outcomes(run_id,result) VALUES (%s,%s)",
                (self.setup.run_id, Jsonb(verdict.model_dump(mode="json"))),
            )

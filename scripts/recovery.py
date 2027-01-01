"""Live negative check on a private loopback port. Never submit a positive decision."""

import os
import socket
import threading
import time
from typing import Literal

import httpx2
import psycopg
import uvicorn

from cloudshift.approval import Recommendation, ReviewHistory, ReviewSession, review_app
from cloudshift.safety import Blocked

Stage = Literal["interrupt", "cancel"]
INTERRUPTED = 75


def pending(session: ReviewSession) -> ReviewHistory:
    ticket = session.ticket
    if (
        ticket.experiment_digest is not None
        or session.settings.approval_reviewer != "recovery-check"
    ):
        raise Blocked("not_recovery_preview")
    history = session.history()
    if (
        history.status != "pending"
        or history.decision
        or history.consumed_at
        or history.cancelled_at
    ):
        raise Blocked("expected_pending_review")
    return history


def probe(session: ReviewSession, stage: Stage) -> None:
    """Run only inside the dedicated disposable preview worker."""
    history = pending(session)
    path = f"/api/recommendations/{history.candidate_id}"
    config = uvicorn.Config(
        review_app(session), access_log=False, proxy_headers=False, log_level="error"
    )
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise Blocked("preview_start_failed")
                time.sleep(0.05)
            with httpx2.Client(
                base_url=f"http://127.0.0.1:{port}",
                trust_env=False,
                follow_redirects=False,
                timeout=6,
            ) as client:
                if client.get(path + "/history").status_code != 401:
                    raise Blocked("unprotected_history")
                client.headers["Authorization"] = (
                    "Bearer " + session.settings.approval_token.get_secret_value()
                )
                shown = client.get(path)
                audit = client.get(path + "/history")
                if (
                    shown.status_code != 200
                    or audit.status_code != 200
                    or Recommendation.model_validate_json(shown.content) != session.inspect()
                    or ReviewHistory.model_validate_json(audit.content) != history
                ):
                    raise Blocked("checkpoint_mismatch")
                print(
                    f"Worker {os.getpid()} verified pending review {history.review_id} "
                    f"with deadline {history.expires_at.isoformat()}.",
                    flush=True,
                )
                if stage == "interrupt":
                    # Simulate abrupt process loss while serving. The supervisor owns
                    # the temporary directory, database and cluster and checks this code.
                    os._exit(INTERRUPTED)
                if stage != "cancel":
                    raise Blocked("unknown_probe_stage")
                body = {"review_id": history.review_id}
                cancelled = client.post(path + "/cancel", json=body)
                if cancelled.status_code != 200:
                    raise Blocked("withdrawal_failed")
                if client.post(path + "/cancel", json=body).status_code != 409:
                    raise Blocked("duplicate_withdrawal")
                final = client.get(path + "/history")
                if final.status_code != 200 or ReviewHistory.model_validate_json(
                    final.content
                ) != ReviewHistory.model_validate_json(cancelled.content):
                    raise Blocked("withdrawal_mismatch")
        finally:
            server.should_exit = True
            thread.join(10)
            if thread.is_alive():
                raise Blocked("preview_stop_failed")


def verify_withdrawal(session: ReviewSession, original: ReviewHistory) -> None:
    final = session.history()
    if (
        final.cancelled_at is None
        or not original.opened_at <= final.cancelled_at < original.expires_at
        or final
        != original.model_copy(update={"status": "cancelled", "cancelled_at": final.cancelled_at})
    ):
        raise Blocked("unexpected_review_transition")
    with psycopg.connect(
        session.settings.approval_database_url.get_secret_value(),
        connect_timeout=3,
        options="-c statement_timeout=4000",
    ) as db:
        counts = db.execute(
            """
            SELECT (SELECT count(*) FROM safety.review_checkpoints WHERE candidate_id=%s),
                   (SELECT count(*) FROM safety.review_cancellations WHERE review_id=%s),
                   (SELECT count(*) FROM safety.decisions WHERE candidate_id=%s)
            """,
            (original.candidate_id, original.review_id, original.candidate_id),
        ).fetchone()
    # Every claim, schedule and trial has a foreign key chain back to a decision.
    if counts != (1, 1, 0):
        raise Blocked("unexpected_review_counts")
    print(
        "Verified one checkpoint, one cancellation and zero decisions. No grant issued.", flush=True
    )

"""Disposable PostgreSQL with synthetic reviewers, policy, inventory and admission."""

import multiprocessing
import secrets
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from scripts import recovery, safety
from tests.integration.test_approval_postgres import confirm, make_session
from tests.integration.test_approval_postgres import session as session
from tests.trial_data import protocol_v6, setup_for

from cloudshift.approval import ReviewHistory, ReviewSession, review_app
from cloudshift.config import InventorySettings, ReviewSettings
from cloudshift.inventory import Object
from cloudshift.inventory_store import save
from cloudshift.planner import Review
from cloudshift.safety import Blocked, Gate, Live, Snapshot, Ticket
from cloudshift.trial_store import Ledger

pytestmark = pytest.mark.integration


def _resume_in_child(
    snapshot: Snapshot,
    live: Live,
    baseline: Object,
    review_id: str,
    expected: str,
    stage: recovery.Stage | None,
) -> None:
    # Only the disposable review connection comes from the helper's environment.
    # The new process receives neither the parent session nor a stored decision.
    settings = ReviewSettings(
        approval_reviewer="recovery-check" if stage else "integration-fixture",
        approval_token=SecretStr(secrets.token_urlsafe(32)),
    )
    gate = Gate(
        snapshot, live.scope, baseline, lambda: live, lambda _: True, lambda: "1" * 64, deepcopy
    )
    restored = ReviewSession(settings, gate, resume=review_id)
    assert restored.inspect().status == expected and restored.ticket.review_id == review_id
    if stage:
        recovery.probe(restored, stage)


def run_worker(session: ReviewSession, expected: str, stage: recovery.Stage | None = None) -> None:
    gate = session.gate
    child = multiprocessing.get_context("spawn").Process(
        target=_resume_in_child,
        args=(
            gate.snapshot,
            gate.read_live(),
            gate.baseline,
            session.ticket.review_id,
            expected,
            stage,
        ),
    )
    child.start()
    child.join(30)
    if child.is_alive():
        child.terminate()
        child.join()
        pytest.fail("Reviewer process did not return")
    assert child.exitcode == (recovery.INTERRUPTED if stage == "interrupt" else 0)


def test_live_loopback_worker_loss_and_cancellation() -> None:
    """Real HTTP, worker processes and database. Synthetic Kubernetes responses."""
    session = make_session(reviewer="recovery-check")
    original = recovery.pending(session)
    run_worker(session, "pending", "interrupt")
    assert session.history() == original
    run_worker(session, "pending", "cancel")
    recovery.verify_withdrawal(session, original)
    with pytest.raises(Blocked, match="expected_pending_review"):
        recovery.pending(session)


def test_pending_and_approved_reviews_survive_a_new_process(session: ReviewSession) -> None:
    gate, ticket = session.gate, session.ticket
    for expected in ("pending", "approved"):
        before = session.history()
        run_worker(session, expected)
        assert session.history() == before
        if expected == "pending":
            session.decide(confirm(session), "approve-experiment")
    restored = ReviewSession(session.settings, gate, resume=ticket.review_id)
    assert restored.ticket == ticket
    receipt = restored.inspect().decision
    assert receipt is not None
    restored.consume(receipt.id)
    with pytest.raises(Blocked, match="review_not_resumable"):
        ReviewSession(session.settings, gate, resume=ticket.review_id)
    with pytest.raises(Blocked, match="expired_or_consumed"):
        session.consume(receipt.id)
    history = session.history()
    assert history.status == "consumed" and history.consumed_at
    assert history.opened_at <= receipt.decided_at <= history.consumed_at < ticket.expires_at


def test_checkpoint_cannot_be_reissued_or_rebound(session: ReviewSession) -> None:
    ticket, gate = session.ticket, session.gate
    other = session.settings.model_copy(update={"approval_reviewer": "unrelated"})
    with pytest.raises(Blocked, match="checkpoint_conflict"):
        ReviewSession(session.settings, gate)
    with patch.object(gate, "recheck") as live:
        with pytest.raises(Blocked, match="checkpoint_unavailable"):
            ReviewSession(other, gate, resume=ticket.review_id)
        with pytest.raises(Blocked, match="checkpoint_unavailable"):
            ReviewSession(session.settings, gate, resume="0" * 64)
        live.assert_not_called()
    gate.policy_digest = lambda: "2" * 64
    with pytest.raises(Blocked, match="review_changed"):
        ReviewSession(session.settings, gate, resume=ticket.review_id)
    assert session.history().decision is None


@pytest.mark.parametrize("approved", [False, True])
def test_authenticated_cancellation_is_final(session: ReviewSession, approved: bool) -> None:
    path = "/api/recommendations/" + session.ticket.candidate_id
    body = confirm(session).model_dump()
    token = session.settings.approval_token.get_secret_value()
    grant = session.decide(confirm(session), "approve-experiment") if approved else None
    with TestClient(review_app(session)) as api:
        assert api.get(path + "/history").status_code == 401
        assert api.post(path + "/cancel", json=body).status_code == 401
        api.headers["Authorization"] = "Bearer " + token
        assert api.post(path + "/cancel", json={"review_id": "0" * 64}).status_code == 409
        bad = api.post(path + "/cancel", json={**body, "extra": token})
        assert bad.status_code == 422 and token not in bad.text
        response = api.post(path + "/cancel", json=body)
        assert response.status_code == 200
        history = api.get(path + "/history")
        assert history.json() == response.json()
        assert history.headers["cache-control"] == "no-store"
        assert token not in history.text and "ticket" not in history.json()
        audit = ReviewHistory.model_validate_json(history.content)
        assert audit.status == "cancelled" and audit.cancelled_at
        assert audit.decision == grant and audit.consumed_at is None
        assert api.get(path).json()["status"] == "cancelled"
        for action in ("cancel", "approve-experiment", "reject"):
            assert api.post(path + "/" + action, json=body).status_code == 409
    with pytest.raises(Blocked):
        session.consume(grant.id if grant else uuid4())
    with pytest.raises(Blocked, match="review_not_resumable"):
        ReviewSession(session.settings, session.gate, resume=session.ticket.review_id)


def test_expiry_is_enforced_by_postgres_after_restart() -> None:
    with patch("cloudshift.safety.REVIEW_LIFETIME", timedelta(seconds=3)):
        review = make_session()
        grant = review.decide(confirm(review), "approve-experiment")
    # Wait only for the synthetic deadline. The normal three-minute policy is unchanged.
    with psycopg.connect(review.settings.approval_database_url.get_secret_value()) as db:
        db.execute(
            "SELECT pg_sleep(GREATEST(0,EXTRACT(epoch FROM %s - clock_timestamp())))",
            (grant.expires_at,),
        )
    with patch.object(review.gate, "recheck") as recheck:
        with pytest.raises(Blocked, match="review_not_resumable"):
            ReviewSession(review.settings, review.gate, resume=grant.review_id)
        with pytest.raises(Blocked, match="expired_or_consumed"):
            review.consume(grant.id)
        with pytest.raises(Blocked, match="review_not_cancellable"):
            review.cancel(confirm(review))
        recheck.assert_not_called()
    audit = review.history()
    assert audit.status == "expired" and audit.expired
    assert audit.decision == grant and audit.consumed_at is None


@pytest.mark.parametrize("event", ["cancel", "supersede"])
def test_invalidation_during_restore(session: ReviewSession, event: str) -> None:
    def change(ticket: Ticket) -> None:
        if event == "cancel":
            session.cancel(confirm(session))
        else:
            scan = session.gate.read_live().inventory
            newer = scan.model_copy(
                update={"id": uuid4(), "collected_at": scan.collected_at + timedelta(seconds=1)}
            )
            save(InventorySettings().inventory_database_url, newer)

    with (
        patch.object(session.gate, "recheck", side_effect=change),
        pytest.raises(Blocked, match="review_not_resumable"),
    ):
        ReviewSession(session.settings, session.gate, resume=session.ticket.review_id)
    assert session.history().status == ("cancelled" if event == "cancel" else "superseded")


def test_cancellation_during_policy_check_wins(session: ReviewSession) -> None:
    with (
        patch.object(
            session.gate, "recheck", side_effect=lambda _: session.cancel(confirm(session))
        ),
        pytest.raises(Blocked, match="decision_conflict"),
    ):
        session.decide(confirm(session), "approve-experiment")
    assert session.history().status == "cancelled" and not session.history().decision


def test_cancellation_and_consumption_cannot_both_win(session: ReviewSession) -> None:
    grant = session.decide(confirm(session), "approve-experiment")
    other = ReviewSession(session.settings, session.gate, resume=grant.review_id)
    ready = Barrier(2, timeout=10)

    def compete(cancel: bool) -> str:
        ready.wait()
        try:
            if cancel:
                other.cancel(confirm(other))
                return "cancelled"
            session.consume(grant.id)
            return "consumed"
        except Blocked as exc:
            assert str(exc) in ("review_not_cancellable", "expired_or_consumed")
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, (False, True)))
    history = other.history()
    assert set(results) == {"blocked", history.status}
    assert bool(history.consumed_at) != bool(history.cancelled_at)
    assert history == session.history()


def test_registration_failure_rolls_back_the_claim() -> None:
    protocol = protocol_v6()
    run = make_session(experiment_digest=protocol.fingerprint)
    grant = run.decide(confirm(run), "approve-experiment")
    setup = setup_for(run.ticket).model_copy(update={"protocol": protocol})
    ledger = Ledger(run.settings.approval_database_url, setup)
    with (
        patch("cloudshift.trial_store.Jsonb", side_effect=RuntimeError("interrupted")),
        pytest.raises(RuntimeError, match="interrupted"),
    ):
        ledger.begin(run, grant.id)
    assert run.history().status == "approved" and not run.history().consumed_at
    resumed = ReviewSession(run.settings, run.gate, resume=grant.review_id)
    ledger.begin(resumed, grant.id)
    assert run.history().status == "consumed"
    with pytest.raises(Blocked):
        ledger.begin(run, grant.id)
    with psycopg.connect(run.settings.approval_database_url.get_secret_value()) as db:
        row = db.execute(
            """SELECT (SELECT count(*) FROM safety.experiments WHERE run_id=%s),
                      (SELECT count(*) FROM safety.trials WHERE run_id=%s)""",
            (setup.run_id, setup.run_id),
        ).fetchone()
        assert row == (1, 0)


def test_preview_recovery_uses_original_plan_and_only_preview_access(
    session: ReviewSession, tmp_path: Path
) -> None:
    ticket, gate = session.ticket, session.gate
    report = Review(reviewed_at=ticket.issued_at, **gate.snapshot.model_dump())
    path = tmp_path / "sample.plan.json"
    path.write_text(report.model_dump_json(), encoding="utf8")
    with (
        patch("scripts.safety.cluster.ROOT", tmp_path),
        patch("scripts.safety.cluster.active_cluster", return_value=ticket.cluster.name),
        patch("scripts.safety.cluster.require_local_docker"),
        patch("scripts.safety.cluster.run") as command,
        patch("scripts.safety.plan.report_path", return_value=path),
        patch("scripts.safety.sandbox.scope_for", return_value=ticket.sandbox),
        patch("scripts.safety.inventory.scoped_client") as access,
        patch("scripts.safety.sandbox.template", return_value=gate.baseline),
        patch("scripts.safety.sandbox.make_gate", return_value=gate),
        patch("scripts.safety.sandbox.empty"),
        patch("scripts.safety.serve") as serve,
    ):
        safety.resume(session.settings, ticket.review_id)
        command.assert_called_once_with(
            "kind", "export", "kubeconfig", "--name", ticket.cluster.name
        )
        access.assert_called_once_with(ticket.cluster.name, ticket.sandbox.namespace, "preview")
        assert serve.call_args.args[0].ticket == ticket
        safety.archive(session)
    (archived,) = (tmp_path / ".local" / "safety").glob("*.workflow.json")
    assert ReviewHistory.model_validate_json(archived.read_bytes()) == session.history()
    assert session.settings.approval_token.get_secret_value() not in archived.read_text()

"""Real PostgreSQL and synthetic approval, inventory and benchmark fixtures."""

from datetime import timedelta
from uuid import uuid4

import pytest
from tests.integration.test_approval_postgres import session as session
from tests.trial_data import protocol_v6, setup_for, trials

from cloudshift.approval import Confirmation, ReviewSession
from cloudshift.config import InventorySettings
from cloudshift.experiments import evaluate
from cloudshift.inventory_store import save
from cloudshift.safety import Blocked
from cloudshift.trial_store import Ledger

pytestmark = pytest.mark.integration


def test_no_preview_only_or_unapproved_trial(session: ReviewSession) -> None:
    setup = setup_for(session.ticket)
    ledger = Ledger(session.settings.approval_database_url, setup)
    with pytest.raises(Blocked, match="wrong_experiment"):
        ledger.begin(session, uuid4())
    with pytest.raises(Blocked):
        ledger.claim(0)


@pytest.mark.parametrize(
    ("windows", "pairs"),
    [(False, 12), (True, 5)],
)
@pytest.mark.parametrize("session", ["batch"], indirect=True)
@pytest.mark.parametrize("superseded", [False, True])
def test_single_use_controlled_schedule(
    session: ReviewSession,
    superseded: bool,
    windows: bool,
    pairs: int,
) -> None:
    protocol = protocol_v6(windows=windows, pairs=pairs)
    session.gate.experiment_digest = protocol.fingerprint
    run = ReviewSession(session.settings, session.gate)
    setup = setup_for(run.ticket).model_copy(update={"protocol": protocol})
    _, rows = trials(setup)
    ledger = Ledger(run.settings.approval_database_url, setup)
    grant = run.decide(Confirmation(review_id=run.ticket.review_id), "approve-experiment")
    other = "invoice-paired-v6-linux" if windows else "invoice-paired-v6-windows"
    switched = setup.model_copy(update={"protocol": protocol.model_copy(update={"version": other})})
    with pytest.raises(Blocked, match="wrong_experiment"):
        Ledger(run.settings.approval_database_url, switched).begin(run, grant.id)
    ledger.begin(run, grant.id)
    with pytest.raises(Blocked):
        ledger.begin(run, grant.id)
    with pytest.raises(Blocked, match="unverified_outcome"):
        ledger.finish(evaluate(setup, rows))
    ledger.claim(0)
    with pytest.raises(Blocked):
        ledger.claim(0)
    with pytest.raises(Blocked):
        ledger.claim(1)
    ledger.record(rows[0])
    if superseded:
        scan = run.gate.read_live().inventory
        save(
            InventorySettings().inventory_database_url,
            scan.model_copy(
                update={"id": uuid4(), "collected_at": scan.collected_at + timedelta(seconds=1)}
            ),
        )
        with pytest.raises(Blocked):
            ledger.claim(1)
        return
    for row in rows[1:]:
        ledger.claim(row.index)
        ledger.record(row)
    result = evaluate(setup, rows)
    assert result.status == "accepted"
    with pytest.raises(Blocked, match="unverified_outcome"):
        ledger.finish(result.model_copy(update={"allocation_reduction_pct": None}))
    ledger.finish(result)
    with pytest.raises(Blocked):
        ledger.claim(len(rows))


@pytest.mark.parametrize("session", ["batch"], indirect=True)
@pytest.mark.parametrize("case", ["scheduling", "missing_samples", "reused_deployment"])
def test_no_next_claim_after_recording_a_failed_measurement(
    session: ReviewSession, case: str
) -> None:
    protocol = protocol_v6()
    session.gate.experiment_digest = protocol.fingerprint
    run = ReviewSession(session.settings, session.gate)
    setup = setup_for(run.ticket).model_copy(update={"protocol": protocol})
    _, rows = trials(setup)
    ledger = Ledger(run.settings.approval_database_url, setup)
    grant = run.decide(Confirmation(review_id=run.ticket.review_id), "approve-experiment")
    ledger.begin(run, grant.id)
    ledger.claim(0)
    if case == "reused_deployment":
        ledger.record(rows[0])
        ledger.claim(1)
        ledger.record(rows[1])
        ledger.claim(2)
        rows[2].observation.workload.workload_uid = rows[0].observation.workload.workload_uid
        attempted = rows[:3]
    else:
        attempted = [
            rows[0].model_copy(
                update={"unschedulable": True} if case == "scheduling" else {"linux_samples": ()}
            )
        ]
    ledger.record(attempted[-1])
    with pytest.raises(Blocked, match="previous_trial_failed"):
        ledger.claim(len(attempted))
    result = evaluate(setup, attempted)
    assert result.status == ("rejected" if case == "scheduling" else "invalid")
    ledger.finish(result)

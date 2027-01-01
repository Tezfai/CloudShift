"""Live PostgreSQL, synthetic reviewer, inventory and Kubernetes responses."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr
from tests.safety_data import fixture_gate

from cloudshift.approval import Confirmation, Receipt, ReviewSession, review_app
from cloudshift.config import InventorySettings, ReviewSettings
from cloudshift.inventory_store import save
from cloudshift.planning_api import save_evidence
from cloudshift.safety import Blocked, Ticket

pytestmark = pytest.mark.integration


@pytest.fixture
def session() -> ReviewSession:
    return make_session()


def make_session(
    *, experiment_digest: str | None = None, reviewer: str = "integration-fixture"
) -> ReviewSession:
    writer = InventorySettings()
    settings = ReviewSettings(
        approval_reviewer=reviewer, approval_token=SecretStr(secrets.token_urlsafe(32))
    )
    assert writer.database_url is not None
    for url, role in (
        (settings.approval_database_url, "cloudshift_reviewer"),
        (writer.inventory_database_url, "cloudshift_inventory"),
        (writer.database_url, "cloudshift_api"),
    ):
        config = conninfo_to_dict(url.get_secret_value())
        if (config["host"], config["dbname"], config["user"]) != ("127.0.0.1", "cloudshift", role):
            pytest.fail("Use the disposable PostgreSQL helper")
    gate = fixture_gate(batch=experiment_digest is not None)
    gate.experiment_digest = experiment_digest
    save(writer.inventory_database_url, gate.read_live().inventory)
    save_evidence(writer.inventory_database_url, gate.snapshot.evidence)
    return ReviewSession(settings, gate)


def confirm(session: ReviewSession) -> Confirmation:
    return Confirmation(review_id=session.ticket.review_id)


def test_approval_tables_are_separate_and_append_only(session: ReviewSession) -> None:
    inventory = InventorySettings()
    assert inventory.database_url
    for url in (inventory.database_url, inventory.inventory_database_url):
        with psycopg.connect(url.get_secret_value()) as db:
            assert db.execute("SELECT has_schema_privilege('safety','USAGE')").fetchone() == (
                False,
            )
    with psycopg.connect(session.settings.approval_database_url.get_secret_value()) as db:
        for name in [
            "safety.decisions",
            "safety.consumed",
            "safety.review_checkpoints",
            "safety.review_cancellations",
        ]:
            rights = db.execute(
                """SELECT has_table_privilege(%s,'SELECT'),has_table_privilege(%s,'INSERT'),
                   has_table_privilege(%s,'UPDATE,DELETE,TRUNCATE'),
                   has_table_privilege('inventory.scans','INSERT,UPDATE,DELETE'),
                   has_schema_privilege('safety','CREATE')""",
                (name, name, name),
            ).fetchone()
            assert rights == (True, True, False, False, False)


def test_reviewer_api_requires_credentials_and_exact_review(session: ReviewSession) -> None:
    path = f"/api/recommendations/{session.ticket.candidate_id}"
    approve = path + "/approve-experiment"
    body = confirm(session).model_dump()
    token = session.settings.approval_token.get_secret_value()
    with TestClient(review_app(session)) as api:
        assert api.get(path).status_code == 401
        assert api.post(approve, json=body).status_code == 401
        api.headers["Authorization"] = "Bearer " + secrets.token_urlsafe(32)
        assert api.post(approve, json=body).status_code == 401
        api.headers["Authorization"] = "Bearer " + token
        shown = api.get(path)
        assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
        assert shown.json()["ticket"]["diff"] == session.ticket.diff
        assert shown.json()["review_id"] == session.ticket.review_id
        assert shown.json()["status"] == "pending"
        basis = shown.json()["ticket"]["basis"]
        assert basis["candidate_tested"] is False
        assert basis["current"]["cpu_millicores"] == 500
        assert basis["latency_p95_seconds"] == 0.002
        assert basis["estimate"]["actual_billed_cost"] is None
        assert basis["estimate"]["feasible_node_cost"] is None
        assert "queries" not in shown.text and token not in shown.text
        assert api.get("/api/recommendations/" + "0" * 64).status_code == 404
        assert api.post(path + "/approve-patch", json=body).status_code == 404
        assert api.post(approve, json={"review_id": "0" * 64}).status_code == 409
        extra = api.post(approve, json={**body, "reviewer": token, "expires_at": "2099-01-01"})
        assert extra.status_code == 422 and token not in extra.text
        assert session.inspect().decision is None
        granted = api.post(approve, json=body)
        assert granted.status_code == 200 and token not in granted.text
        receipt = Receipt.model_validate_json(granted.content)
        assert receipt.action == "approve-experiment" and receipt.reviewer == "integration-fixture"
        assert session.inspect().decision == receipt
        assert api.get(path).json()["status"] == "approved"
        with patch.object(session.gate, "recheck") as recheck:
            assert api.post(approve, json=body).status_code == 409
            recheck.assert_not_called()
        assert api.post(path + "/reject", json=body).status_code == 409
    with pytest.raises(Blocked, match="not_approved"):
        session.consume(uuid4())
    session.consume(receipt.id)
    assert session.inspect().status == "consumed"
    with pytest.raises(Blocked, match="expired_or_consumed"):
        session.consume(receipt.id)


def test_human_rejection_is_final(session: ReviewSession) -> None:
    path = f"/api/recommendations/{session.ticket.candidate_id}"
    with TestClient(review_app(session)) as api:
        api.headers["Authorization"] = (
            "Bearer " + session.settings.approval_token.get_secret_value()
        )
        rejected = api.post(path + "/reject", json=confirm(session).model_dump())
        receipt = Receipt.model_validate_json(rejected.content)
        assert receipt.action == "reject"
        assert api.get(path).json()["status"] == "rejected"
        assert (
            api.post(path + "/approve-experiment", json=confirm(session).model_dump()).status_code
            == 409
        )
    with pytest.raises(Blocked, match="not_approved"):
        session.consume(receipt.id)


@pytest.mark.parametrize("after_approval", [False, True])
@pytest.mark.parametrize("case", ["expired", "changed", "superseded", "policy"])
def test_changing_conditions_invalidate_approvals(
    session: ReviewSession, after_approval: bool, case: str
) -> None:
    gate = session.gate
    receipt = session.decide(confirm(session), "approve-experiment") if after_approval else None
    if case == "expired":
        gate.clock = lambda: session.ticket.expires_at
    elif case == "changed":
        live = gate.read_live()
        live.pod.pod_uid = str(uuid4())
        gate.read_live = lambda: live
    elif case == "policy":
        gate.policy = lambda _: False
    else:
        scan = gate.read_live().inventory
        latest = scan.model_copy(
            update={"id": uuid4(), "collected_at": scan.collected_at + timedelta(seconds=1)}
        )
        save(InventorySettings().inventory_database_url, latest)
    with pytest.raises(Blocked):
        if receipt:
            session.consume(receipt.id)
        else:
            session.decide(confirm(session), "approve-experiment")
    assert session.inspect().decision == receipt


@pytest.mark.parametrize("after_approval", [False, True])
def test_new_scan_during_live_recheck_blocks_write(
    session: ReviewSession, after_approval: bool
) -> None:
    gate = session.gate
    receipt = session.decide(confirm(session), "approve-experiment") if after_approval else None
    scan = gate.read_live().inventory
    later = scan.model_copy(
        update={"id": uuid4(), "collected_at": scan.collected_at + timedelta(seconds=1)}
    )
    original = gate.recheck

    def supersede(ticket: Ticket) -> None:
        original(ticket)
        save(InventorySettings().inventory_database_url, later)

    with patch.object(gate, "recheck", side_effect=supersede) as recheck, pytest.raises(Blocked):
        if receipt:
            session.consume(receipt.id)
        else:
            session.decide(confirm(session), "approve-experiment")
    recheck.assert_called_once()
    review = session.inspect()
    assert review.status == "superseded" and review.decision == receipt


def test_only_one_claim_can_win(session: ReviewSession) -> None:
    receipt = session.decide(confirm(session), "approve-experiment")

    def claim() -> bool:
        try:
            session.consume(receipt.id)
            return True
        except Blocked as exc:
            assert str(exc) == "expired_or_consumed"
            return False

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(claim) for _ in range(2)]
        assert sorted(result.result() for result in results) == [False, True]

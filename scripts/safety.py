"""Review an isolated invoice preview. No approval or deployment is automated."""

import argparse
import secrets
import tempfile
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import httpx2
import psycopg
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from scripts import cluster, cost, inventory, observe, plan, policy, sandbox

from cloudshift.approval import Recommendation, ReviewSession, review_app
from cloudshift.config import InventorySettings, ReviewSettings
from cloudshift.inventory_store import InventoryConflict
from cloudshift.safety import Blocked, Snapshot, allowed_pair, policy_input, proposed_manifest
from cloudshift.services import QueryError
from cloudshift.sizing import MIB


def verify(session: ReviewSession) -> None:
    """Test real negative decisions. Never issue even a demonstration approval here."""
    gate = session.gate
    candidate = gate.snapshot.decision.candidate
    if not candidate:
        raise Blocked("no_candidate")
    before = deepcopy(gate.baseline)
    forbidden = proposed_manifest(before, candidate, gate.scope)
    forbidden["spec"]["replicas"] = 2
    try:
        allowed_pair(before, forbidden, candidate, gate.scope)
    except Blocked as exc:
        if str(exc) != "forbidden_field":
            raise
    else:
        raise RuntimeError("Field allowlist failed")
    if policy.evaluate(policy_input(before, forbidden, candidate, gate.scope)):
        raise RuntimeError("Policy allowed a replica change")
    gate.recheck(session.ticket)
    try:
        session.consume(uuid4())
    except Blocked as exc:
        if str(exc) != "not_approved":
            raise
    else:
        raise RuntimeError("Missing approval was accepted")
    path = f"/api/recommendations/{candidate.id}"
    with TestClient(review_app(session)) as api:
        if api.post(path + "/approve-experiment", json={}).status_code != 401:
            raise RuntimeError("Anonymous review request was accepted")
        api.headers["Authorization"] = (
            "Bearer " + session.settings.approval_token.get_secret_value()
        )
        response = api.get(path)
        if response.status_code != 200:
            raise RuntimeError("Reviewer could not retrieve the proposal")
        shown = Recommendation.model_validate_json(response.content)
        if (
            shown.status != "pending"
            or shown.ticket != session.ticket
            or shown.review_id != session.ticket.review_id
            or shown.ticket.basis is None
        ):
            raise RuntimeError("Reviewer received an inconsistent proposal")
        bad = api.post(path + "/approve-experiment", json={"review_id": "0" * 64})
        if bad.status_code != 409 or session.inspect().decision is not None:
            raise RuntimeError("Review was not bound to the preview")
    print("Verified OPA denial, admission, unchanged state and missing approval. No grant issued.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["smoke", "serve"])
    smoke = parser.parse_args().action == "smoke"
    policy.binary()
    settings = InventorySettings()
    reviewer = (
        ReviewSettings(
            approval_token=SecretStr(secrets.token_urlsafe(32)), approval_reviewer="smoke"
        )
        if smoke
        else ReviewSettings()
    )
    if not settings.database_url:
        raise SystemExit("The read-only database URL is required")
    with tempfile.TemporaryDirectory(prefix="cloudshift-safety-") as tmp:
        cluster.configure_tools(tmp)
        with observe.managed_cluster(disposable=True) as name:
            scope = sandbox.bootstrap(name)
            source = sandbox.template(name, scope)
            cost.install(name, Path(tmp))
            report = plan.measure(name, settings)
            plan.save_review(report)
            if not report.decision.candidate:
                raise SystemExit("Planner abstained: " + ", ".join(report.decision.reasons))
            snapshot = Snapshot(
                workload=report.workload, evidence=report.evidence, decision=report.decision
            )
            with inventory.scoped_client(name, scope.namespace, "preview") as client:
                preview = sandbox.Preview(client, scope)
                gate = sandbox.make_gate(name, snapshot, preview, source)
                session = ReviewSession(reviewer, gate)
                ticket = session.ticket
                basis = ticket.basis
                if basis is None:
                    raise Blocked("incomplete_review")
                estimate, usage = basis.estimate, basis.derivation
                print(f"Recommendation {ticket.candidate_id} in {scope.namespace}")
                print(
                    f"Baseline peaks {usage.cpu_peak_m:.1f}m CPU and "
                    f"{usage.memory_peak_bytes / MIB:.1f} MiB memory, "
                    f"p95 latency {basis.latency_p95_seconds * 1000:.2f} ms"
                )
                print(
                    f"Modeled requests at {estimate.replicas} replica(s), USD/hour "
                    f"{estimate.baseline_hourly_usd.total} -> "
                    f"{estimate.candidate_hourly_usd.total} "
                    f"({estimate.potential_reduction_pct:.1f}% reduction). "
                    "Candidate untested. Billed savings unknown."
                )
                print(ticket.diff)
                print(f"Review expires {ticket.expires_at.isoformat()}", flush=True)
                if smoke:
                    verify(session)
                else:
                    # After Ctrl+C, verify the empty sandbox and save the last review.
                    with suppress(KeyboardInterrupt):
                        uvicorn.run(
                            review_app(session),
                            host="127.0.0.1",
                            port=8001,
                            access_log=False,
                            proxy_headers=False,
                        )
                if observe.identity(name) != snapshot.evidence.observation.workload:
                    raise Blocked("source_changed")
                sandbox.empty(name, scope)
                directory = cluster.ROOT / ".local" / "safety"
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / f"{ticket.scan_id}.review.json"
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(session.inspect().model_dump_json(indent=2) + "\n")
                print(f"Empty sandbox verified. Local record: {path.relative_to(cluster.ROOT)}")


if __name__ == "__main__":
    try:
        main()
    except Blocked as exc:
        raise SystemExit(f"Blocked: {exc}") from None
    except (
        OSError,
        ValidationError,
        psycopg.Error,
        InventoryConflict,
        QueryError,
        httpx2.HTTPError,
    ) as exc:
        raise SystemExit(
            f"Safety check unavailable ({type(exc).__name__}). Check local setup."
        ) from None

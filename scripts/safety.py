"""Review an isolated invoice preview. No approval or deployment is automated."""

import argparse
import re
import secrets
import subprocess
import sys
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
from scripts import cluster, cost, inventory, observe, plan, policy, recovery, sandbox

from cloudshift.approval import Recommendation, ReviewSession, load_ticket, review_app
from cloudshift.config import InventorySettings, ReviewSettings
from cloudshift.inventory_store import InventoryConflict
from cloudshift.safety import (
    Blocked,
    Snapshot,
    allowed_pair,
    policy_input,
    proposed_manifest,
    utcnow,
)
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


def serve(session: ReviewSession) -> None:
    print(f"Review {session.ticket.review_id}", flush=True)
    with suppress(KeyboardInterrupt):
        uvicorn.run(
            review_app(session),
            host="127.0.0.1",
            port=8001,
            access_log=False,
            proxy_headers=False,
        )


def supervise(session: ReviewSession, *, check_recovery: bool = False) -> None:
    """Own the temporary fixtures while a separate preview-only reviewer is running."""
    ticket = session.ticket
    if ticket.experiment_digest is not None:
        raise Blocked("preview_only")
    env = cluster.tool_environment()
    env.pop("KUBECONFIG", None)
    env.update(
        APPROVAL_REVIEWER=session.settings.approval_reviewer,
        APPROVAL_DATABASE_URL=session.settings.approval_database_url.get_secret_value(),
        APPROVAL_TOKEN=session.settings.approval_token.get_secret_value(),
    )
    command = [sys.executable, "-m", "scripts.safety", "resume", ticket.review_id]
    original = recovery.pending(session) if check_recovery else None
    for attempt in range(2):
        args = list(command)
        if original is not None:
            args.extend(["--probe", "cancel" if attempt else "interrupt"])
        try:
            # Own the worker's private temporary kubeconfig even if it crashes.
            with tempfile.TemporaryDirectory(prefix="cloudshift-worker-") as tmp:
                env.update(TEMP=tmp, TMP=tmp, TMPDIR=tmp)
                code = subprocess.run(args, cwd=cluster.ROOT, env=env, check=False).returncode
        except KeyboardInterrupt:
            if check_recovery:
                raise
            return
        if original is not None:
            if not attempt and (code != recovery.INTERRUPTED or session.history() != original):
                raise Blocked("interruption_not_verified")
            if attempt and code == 0:
                recovery.verify_withdrawal(session, original)
        if code == 0:
            return
        # Do not retry explicit refusals, interrupts or terminal decisions.
        if code in (2, 130, -2, -1073741510, 3221225786) or attempt:
            raise Blocked("review_worker_stopped")
        if session.history().status not in ("pending", "approved"):
            raise Blocked("review_not_resumable")
        print("Reviewer stopped unexpectedly. Rechecking the original review once.", flush=True)


def archive(session: ReviewSession) -> None:
    directory = cluster.ROOT / ".local" / "safety"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session.ticket.scan_id}.review.json"
    with path.open("x", encoding="utf-8") as stream:
        stream.write(session.inspect().model_dump_json(indent=2) + "\n")
    with path.with_suffix(".workflow.json").open("x", encoding="utf-8") as stream:
        stream.write(session.history().model_dump_json(indent=2) + "\n")
    print(f"Empty sandbox verified. Local record: {path.relative_to(cluster.ROOT)}")


def resume(
    settings: ReviewSettings, review_id: str, *, probe: recovery.Stage | None = None
) -> None:
    """Reattach only to the original preview service. Never recreate or own its fixtures."""
    ticket = load_ticket(settings, review_id)
    if ticket.experiment_digest is not None:
        raise Blocked("preview_only")
    if not ticket.issued_at <= utcnow() < ticket.expires_at:
        raise Blocked("review_expired")
    name = cluster.active_cluster()
    if name != ticket.cluster.name:
        raise Blocked("wrong_cluster")
    report = plan.Review.model_validate_json(plan.report_path(ticket.scan_id).read_bytes())
    try:
        report.verify(ticket.scan_id)
    except RuntimeError:
        raise Blocked("invalid_plan") from None
    snapshot = Snapshot(
        workload=report.workload, evidence=report.evidence, decision=report.decision
    )
    cluster.require_local_docker()
    cluster.run("kind", "export", "kubeconfig", "--name", name)
    scope = sandbox.scope_for(name, ticket.sandbox.namespace)
    if scope != ticket.sandbox or snapshot.evidence.cluster != ticket.cluster:
        raise Blocked("review_changed")
    with inventory.scoped_client(name, scope.namespace, "preview") as client:
        gate = sandbox.make_gate(
            name, snapshot, sandbox.Preview(client, scope), sandbox.template(name, scope)
        )
        session = ReviewSession(settings, gate, resume=review_id)
        print(f"Recommendation {ticket.candidate_id} in {scope.namespace}")
        print(f"Review expires {ticket.expires_at.isoformat()}")
        if probe is None:
            serve(session)
        else:
            recovery.probe(session, probe)
        sandbox.empty(name, scope)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["smoke", "serve", "resume", "recovery"])
    parser.add_argument("review_id", nargs="?")
    parser.add_argument("--probe", choices=["interrupt", "cancel"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.action == "resume":
        if not args.review_id or not re.fullmatch("[0-9a-f]{64}", args.review_id):
            parser.error("Resume requires the original review ID")
        policy.binary()
        with tempfile.TemporaryDirectory(prefix="cloudshift-review-") as tmp:
            cluster.configure_tools(tmp)
            resume(ReviewSettings(), args.review_id, probe=args.probe)
        return
    if args.review_id is not None or args.probe is not None:
        parser.error("Only resume accepts worker arguments")
    smoke = args.action == "smoke"
    policy.binary()
    settings = InventorySettings()
    reviewer = (
        ReviewSettings(
            approval_token=SecretStr(secrets.token_urlsafe(32)),
            approval_reviewer="smoke" if smoke else "recovery-check",
        )
        if smoke or args.action == "recovery"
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
                try:
                    if smoke:
                        verify(session)
                    else:
                        supervise(session, check_recovery=args.action == "recovery")
                finally:
                    if observe.identity(name) != snapshot.evidence.observation.workload:
                        raise Blocked("source_changed")
                    sandbox.empty(name, scope)
                    archive(session)


if __name__ == "__main__":
    try:
        main()
    except Blocked as exc:
        print(f"Blocked: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except (
        OSError,
        ValidationError,
        psycopg.Error,
        InventoryConflict,
        QueryError,
        httpx2.HTTPError,
    ) as exc:
        print(
            f"Safety check unavailable ({type(exc).__name__}). Check local setup.", file=sys.stderr
        )
        raise SystemExit(2) from None

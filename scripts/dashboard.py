"""Serve a local read-only snapshot of independently replayed experiments."""

import argparse
import re
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Response
from fastapi.staticfiles import StaticFiles
from scripts import experiment
from starlette.middleware.trustedhost import TrustedHostMiddleware

from cloudshift import agent_evidence, agents
from cloudshift.dashboard import Archive, Audit, Report, project, rejection, trace
from cloudshift.inventory import digest
from cloudshift.planner import Review
from cloudshift.safety import Blocked

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web" / "out"
SAMPLE = ROOT / "benchmarks" / "results" / "phase-9-invoice.json"


def analyses(plan: Review) -> list[agents.AnalysisView]:
    """Show the newest consistent advice per variant without changing the verdict."""
    latest: dict[str, agents.AnalysisView] = {}
    directory = ROOT / ".local" / "analysis"
    if not directory.is_dir() or directory.is_symlink():
        return []
    for path in directory.glob("*.analysis.json"):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 128_000:
                continue
            saved = agents.Report.model_validate_json(path.read_bytes())
            if path.name != f"{saved.run_id}.analysis.json":
                continue
            view = agents.linked(saved, plan)
            if view.variant not in latest or view.at > latest[view.variant].at:
                latest[view.variant] = view
        except (OSError, ValueError, ArithmeticError, RuntimeError):
            continue
    return sorted(latest.values(), key=lambda v: v.at, reverse=True)


def report(run_id: str) -> Report:
    setup, rows, verdict, review = experiment.verified_records(run_id)
    if not review:
        return project(setup, rows, verdict)
    ticket, receipt, plan = review.ticket, review.receipt, review.plan
    details = plan.workload.details
    allocation = plan.evidence.cost
    if not allocation or not ticket.basis:
        raise ValueError("missing_review_context")
    facts = agent_evidence.project(plan)
    return project(
        setup,
        rows,
        verdict,
        audit=Audit(
            reviewed=plan.reviewed_at,
            issued=ticket.issued_at,
            approved=receipt.decided_at,
            expires=receipt.expires_at,
            reviewer_alias=digest(receipt.reviewer)[:8],
            evidence=ticket.evidence_id,
            policy=ticket.policy_digest,
            preview=ticket.admitted_digest,
            review=ticket.review_id,
            resource_version=ticket.resource_version,
            planning_facts=facts.facts if facts else (),
            analyses=analyses(plan),
        ),
        source=trace(plan.evidence.observation, allocation.workload_allocation_cost.total),
        profile=plan.decision.profile,
        policy=plan.decision.policy,
        replicas=details.replicas,
        hpas=len(details.autoscalers),
        pdbs=len(details.disruption_budgets),
    )


def snapshot(*, sample: bool = False) -> Archive:
    """Load a fixed archive at startup. Requests cannot start a replay or select a file."""
    reports: list[Report] = []
    incomplete = unverifiable = 0
    if not sample:
        for entry in experiment.ROOT.glob("*"):
            if not re.fullmatch("[0-9a-f]{64}", entry.name) or not entry.is_dir():
                continue
            if entry.is_symlink() or any(f.is_symlink() for f in entry.glob("*.json")):
                unverifiable += 1
                continue
            if not (entry / "verdict.json").is_file():
                incomplete += 1
                continue
            try:
                reports.append(report(entry.name))
            except (
                ValueError,
                OSError,
                KeyError,
                ArithmeticError,
                IndexError,
                RuntimeError,
                Blocked,
            ):
                # An inconsistent archive cannot provide evidence for this view.
                unverifiable += 1
        reports.sort(key=lambda item: item.end, reverse=True)
    if sample or not (reports or incomplete or unverifiable):
        example = Report.model_validate_json(SAMPLE.read_bytes())
        if example.id != "example" or example.cluster is not None:
            raise ValueError("invalid_example")
        reports = [example]
        sample = True
    return Archive(
        reports=reports,
        incomplete=incomplete,
        unverifiable=unverifiable,
        sample=sample,
        rejected_example=rejection(),
    )


def create_app(data: Archive, web: Path = WEB) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    payload = data.model_dump_json()

    @app.get("/api/dashboard")
    def archive() -> Response:
        return Response(
            payload,
            media_type="application/json",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    app.mount("/", StaticFiles(directory=web, html=True))
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--sample", action="store_true", help="Use the public example only")
    args = parser.parse_args()
    if not (WEB / "index.html").is_file():
        parser.error("Build the dashboard with npm --prefix apps/web run build first")
    data = snapshot(sample=args.sample)
    print(
        f"Read-only dashboard with {len(data.reports)} reports, {data.incomplete} incomplete, "
        f"{data.unverifiable} unverifiable.",
        flush=True,
    )
    uvicorn.run(create_app(data), host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()

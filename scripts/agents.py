"""Review a saved planner decision. Without --live, never contact an external service."""

import argparse
import re
from pathlib import Path
from uuid import UUID

import httpx2
from pydantic import ValidationError

from cloudshift import consistent
from cloudshift.agent_provider import AgentSettings, TraceSettings
from cloudshift.agents import Report, Variant, export_trace, investigate, sequence
from cloudshift.planner import Review

LOCAL = Path(__file__).resolve().parents[1] / ".local"


def check(variant: Variant, trace: bool) -> int:
    """Validate local configuration only. Never echo submitted values or open a client."""
    missing: set[str] = set()
    required = len(sequence(variant))
    try:
        settings = AgentSettings()
    except ValidationError as error:
        missing.update(str(e["loc"][0]).upper() for e in error.errors(include_input=False))
    else:
        if settings.llm_max_calls_per_run < required:
            missing.add("LLM_MAX_CALLS_PER_RUN")
        if settings.agent_max_iterations_per_run < required:
            missing.add("AGENT_MAX_ITERATIONS_PER_RUN")
    if trace:
        try:
            TraceSettings()
        except ValidationError as error:
            missing.update(str(e["loc"][0]).upper() for e in error.errors(include_input=False))
    print("Local settings only. No requests sent. Service access and pricing are unverified.")
    if missing:
        print("Missing, disabled or invalid settings", ", ".join(sorted(missing)))
        return 1
    print(f"Configured for {variant} analysis with a minimum of {required} generation(s).")
    return 0


def comparison(run_id: str) -> Review:
    """Select by experiment, then discard all post-decision observations."""
    from scripts import dashboard, experiment

    if run_id == "latest":
        archive = dashboard.snapshot()
        run_id = next(
            (r.id for r in archive.reports if r.mode == "controlled" and r.p95_interval), ""
        )
    if not re.fullmatch("[0-9a-f]{64}", run_id):
        raise ValueError("invalid_run")
    _, _, _, review = experiment.verified_records(run_id)
    if review is None:
        raise ValueError("no_candidate")
    return review.plan


def load_plan(scan: UUID | None) -> Review:
    plans = LOCAL / "plans"
    if scan is None:
        paths = list(plans.glob("*.plan.json"))
        if not paths:
            raise ValueError("no_saved_plans")
        latest = max(paths, key=lambda p: (p.stat().st_mtime_ns, p.name))
        scan = UUID(latest.name.removesuffix(".plan.json"))
    path = plans / f"{scan}.plan.json"
    if path.is_symlink() or path.resolve().parent != plans.resolve():
        raise ValueError("invalid_plan_path")
    plan = Review.model_validate_json(path.read_bytes())
    plan.verify(scan)
    return plan


def run(plan: Review, variant: Variant, *, live: bool, trace: bool) -> Report:
    if trace and not live:
        raise ValueError("trace_requires_live")
    if not live or not plan.decision.candidate:
        return investigate(plan, variant)
    settings = AgentSettings()
    destination = TraceSettings() if trace else None
    with httpx2.Client(trust_env=False) as api:
        report: Report = consistent.investigate(plan, variant, consistent.Session(settings, api))
    if destination:
        with httpx2.Client(trust_env=False) as writer:
            report = export_trace(report, destination, writer)
    return report


def describe(report: Report) -> None:
    print(f"Historical planner decision {report.planner} / {report.scan_id}")
    if report.reasons:
        print("Withheld because", ", ".join(report.reasons))
    if report.source:
        for fact in report.source.facts:
            print(f"[{fact.ref}] {fact.observation}")
    print("Advisory analysis", report.status, report.failure or "")
    if report.advisory:
        a = report.advisory
        print(
            "Headroom assessment",
            a.evidence.classification,
            "focus",
            a.evidence.recommended_focus,
            a.evidence.evidence_refs,
        )
        print("Uncertainties", a.evidence.uncertainties)
        print("Risk", a.risk.risk_level, a.risk.risk_factors, "blockers", a.risk.blockers)
        print("Checks", a.risk.required_checks)
        print("Review", a.review.support, a.review.evidence_refs, "concerns", a.review.concerns)
        print("Validation", a.review.required_validation)
    u = report.usage
    print(
        f"{u.calls} generations, {u.counts} input counts, {u.input_tokens} input and "
        f"{u.output_tokens} output tokens. "
        f"{'Reserved' if u.uncertain else 'Estimated'} USD {report.estimated_usd:f}. "
        f"LangSmith {report.tracing}."
    )
    print("Historical evidence only. No approval, validation or deployment.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--check", action="store_true", help="Validate local settings only")
    source.add_argument("--scan", type=UUID, help="Saved planning scan UUID")
    source.add_argument("--comparison", help="Saved comparison ID or latest")
    source.add_argument("--latest", action="store_true", help="Most recently written local plan")
    parser.add_argument("--variant", choices=("single", "multi"), default="multi")
    parser.add_argument("--live", action="store_true", help="Allow configured paid model requests")
    parser.add_argument("--trace", action="store_true", help="Export usage to LangSmith")
    args = parser.parse_args()
    if args.check:
        if args.live:
            parser.error("--check cannot be combined with --live")
        try:
            return check(args.variant, args.trace)
        except (OSError, ValueError):
            parser.error("Unable to read the local settings.")
    if args.trace and not args.live:
        parser.error("--trace requires --live")
    try:
        plan = comparison(args.comparison) if args.comparison is not None else load_plan(args.scan)
    except (RuntimeError, OSError, ValueError, ArithmeticError, IndexError, KeyError):
        parser.error("No verified plan found. Check the saved planning scan.")
    folder = LOCAL / "analysis"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if folder.is_symlink() or folder.resolve().parent != LOCAL.resolve():
            raise ValueError("invalid_analysis_path")
        report = run(plan, args.variant, live=args.live, trace=args.trace)
    except ValidationError:
        parser.error("Check the provider, model, credentials, spending limits and trace settings.")
    except (OSError, RuntimeError, ValueError):
        parser.error("Analysis unavailable. Check the local workspace and configuration.")
    describe(report)
    path = folder / f"{report.run_id}.analysis.json"
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(report.model_dump_json(indent=2) + "\n")
    except OSError:
        parser.error("Unable to save the local report. Check storage before retrying.")
    print("Local report", path.relative_to(LOCAL.parent))
    return 1 if report.failure or report.tracing == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())

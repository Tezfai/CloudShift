"""Read-only evidence tools and the constrained vocabulary available to analysts."""

from typing import Annotated, Literal

from pydantic import Field

from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review
from cloudshift.sizing import MIB

Ref = Literal["cpu", "memory", "load", "health", "window", "replicas", "cost", "change"]
Role = Literal["evidence", "risk", "review", "single"]
Check = Literal[
    "repeat_windows",
    "peak_memory",
    "cpu_throttling",
    "tail_latency",
    "error_rate",
    "throughput",
    "restarts_oom",
    "cost_reconciliation",
    "load_shape",
    "autoscaling",
]
Citations = Annotated[list[Ref], Field(min_length=1, max_length=8)]
Checks = Annotated[list[Check], Field(min_length=1, max_length=10)]


class Fact(Record):
    ref: Ref
    observation: str


class Evidence(Record):
    """No names, raw queries, IDs, annotations, previous verdicts or review text."""

    facts: tuple[Fact, ...]

    @property
    def proposal_ref(self) -> str:
        return digest(self.model_dump(mode="json"))[:16]

    def read(self, ref: Ref) -> str:
        for fact in self.facts:
            if fact.ref == ref:
                return fact.observation
        raise ValueError("missing_fact")


def resources(plan: Review) -> tuple[Fact, Fact]:
    decision = plan.decision
    stats, policy, candidate = decision.derivation, decision.policy, decision.candidate
    if not stats or not policy or not candidate:
        raise ValueError("missing_resources")
    current = candidate.current
    return (
        Fact(
            ref="cpu",
            observation=(
                f"Request {current.cpu_millicores}m. p{policy.cpu_percentile} "
                f"{stats.cpu_percentile_m:.3f}m and peak {stats.cpu_peak_m:.3f}m across "
                f"{stats.cpu_sample_count} rates. Binding constraint {stats.cpu_binding}."
            ),
        ),
        Fact(
            ref="memory",
            observation=(
                f"Request {current.memory_bytes // MIB} MiB. p{policy.memory_percentile} "
                f"{stats.memory_percentile_bytes / MIB:.3f} MiB and peak "
                f"{stats.memory_peak_bytes / MIB:.3f} MiB "
                f"across {stats.memory_sample_count} samples. "
                f"Peak margin {policy.peak_memory_margin_pct}%. "
                f"Binding constraint {stats.memory_binding}."
            ),
        ),
    )


def reliability(plan: Review) -> tuple[Fact, ...]:
    obs = plan.evidence.observation

    def value(key: str) -> float:
        reading = obs.measurements[key].value
        if reading is None:
            raise ValueError("missing_reading")
        return reading

    details = plan.workload.details
    cadence = (
        "distinct source updates"
        if "cpu_source" in obs.coverage
        else "legacy scrapes, repeated CPU counters possible"
    )
    return (
        Fact(
            ref="load",
            observation=(
                f"{plan.decision.profile} profile, {value('throughput'):.2f} req/s. "
                f"Baseline server p95 {1000 * value('latency_p95'):.2f} ms, "
                f"p99 {1000 * value('latency_p99'):.2f} ms."
            ),
        ),
        Fact(
            ref="health",
            observation=(
                f"{value('error_rate'):.3%} errors, {value('throttle_fraction'):.3%} throttled, "
                f"{value('restarts'):g} restarts and {value('oom_events'):g} OOM events."
            ),
        ),
        Fact(
            ref="window",
            observation=(
                f"One window of {(obs.window_end - obs.window_start).total_seconds():g}s "
                f"with {cadence}. Demand outside the window is unknown."
            ),
        ),
        Fact(
            ref="replicas",
            observation=(
                f"{details.replicas} replica, {len(details.autoscalers)} autoscalers, "
                f"{len(details.disruption_budgets)} disruption budgets."
            ),
        ),
    )


def pricing(plan: Review) -> tuple[Fact, Fact]:
    c = plan.decision.candidate
    if not c:
        raise ValueError("missing_candidate")
    estimate = c.estimate
    return (
        Fact(
            ref="cost",
            observation=(
                f"Synthetic rates, USD {estimate.rates.per_core_hour:f}/core-hour and "
                f"{estimate.rates.per_gib_hour:f}/GiB-hour. Modeled hourly requests "
                f"USD {estimate.baseline_hourly_usd.total:f} to "
                f"{estimate.candidate_hourly_usd.total:f}. No node or billing evidence."
            ),
        ),
        Fact(
            ref="change",
            observation=(
                f"Proposal only. CPU {c.current.cpu_millicores}m to {c.proposed.cpu_millicores}m, "
                f"memory {c.current.memory_bytes // MIB} to {c.proposed.memory_bytes // MIB} MiB. "
                "Candidate performance remains untested in this evidence."
            ),
        ),
    )


def project(plan: Review) -> Evidence | None:
    plan.verify(plan.workload.scan_id)
    if not plan.decision.candidate:
        return None
    return Evidence(facts=(*resources(plan), *reliability(plan), *pricing(plan)))


class Analyst(Record):
    classification: Literal["headroom", "limited_headroom", "uncertain"]
    evidence_refs: Citations
    recommended_focus: Literal["cpu", "memory", "both", "observe"]
    uncertainties: Citations
    confidence: float = Field(ge=0, le=1)


class Risk(Record):
    risk_level: Literal["low", "medium", "high"]
    risk_factors: Citations
    required_checks: Checks
    blockers: list[Ref] = Field(max_length=8)


class Reviewer(Record):
    proposal_ref: str
    support: Literal["conditional", "oppose", "insufficient"]
    evidence_refs: Citations
    concerns: Citations
    required_validation: Checks


class Assessment(Record):
    evidence: Analyst
    risk: Risk
    review: Reviewer


class Advisory(Assessment):
    """Local binding. The model receives only the anonymous proposal reference."""

    candidate_id: Digest
    evidence_id: Digest


def validate_citations(output: Record, source: Evidence) -> None:
    """Check semantic requirements as well as the existence of each cited fact."""
    if isinstance(output, Assessment):
        for part in (output.evidence, output.risk, output.review):
            validate_citations(part, source)
        if output.risk.blockers and output.review.support == "conditional":
            raise ValueError("unresolved_blockers")
        return
    for name, items in output.model_dump().items():
        if not isinstance(items, list):
            continue
        if len(set(items)) != len(items):
            raise ValueError("duplicate_reference")
        if name not in {"required_checks", "required_validation"}:
            for ref in items:
                source.read(ref)
    if isinstance(output, Analyst):
        focus = output.recommended_focus
        required = {"cpu", "memory"} if focus == "both" else {focus}
        if focus != "observe" and not required.issubset(output.evidence_refs):
            raise ValueError("unsupported_focus")
        if not {"cpu", "memory"}.intersection(output.evidence_refs):
            raise ValueError("no_resource_evidence")
    if isinstance(output, Risk) and not set(output.blockers).issubset(output.risk_factors):
        raise ValueError("unsupported_blocker")
    if isinstance(output, Reviewer) and (
        output.proposal_ref != source.proposal_ref
        or "change" not in output.evidence_refs
        or not {"cpu", "memory", "cost"}.intersection(output.evidence_refs)
    ):
        raise ValueError("unsupported_review")

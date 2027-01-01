"""Advisory analysis only. The planner, review gate and executor never consume this output."""

from datetime import UTC, datetime
from decimal import Decimal
from time import perf_counter
from typing import Literal, Protocol, TypedDict
from uuid import UUID, uuid4

import httpx2
from pydantic import AwareDatetime

from cloudshift.agent_evidence import (
    Advisory,
    Assessment,
    Evidence,
    Role,
    project,
    validate_citations,
)
from cloudshift.agent_provider import (
    Failure,
    Model,
    Session,
    TraceSettings,
    Usage,
    parse,
    request_body,
)
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review

Variant = Literal["single", "multi"]


class Step(Record):
    role: Role
    attempt: int
    elapsed_ms: int
    input_digest: Digest
    output_digest: Digest | None
    input_tokens: int
    output_tokens: int
    status: str


class Report(Record):
    run_id: UUID
    started: AwareDatetime
    ended: AwareDatetime
    scan_id: UUID
    evidence_id: Digest
    candidate_id: Digest | None
    planner: Literal["proposed", "abstained"]
    reasons: list[str]
    source: Evidence | None
    variant: Variant
    model: Model | None
    status: Literal["abstained", "disabled", "unavailable", "advisory"]
    failure: str | None
    usage: Usage
    estimated_usd: Decimal
    steps: list[Step]
    advisory: Advisory | None
    tracing: Literal["off", "sent", "failed"] = "off"


class State(TypedDict):
    completed: dict[str, object]


def sequence(variant: Variant) -> tuple[Role, ...]:
    return ("single",) if variant == "single" else ("evidence", "risk", "review")


class AnalysisView(Record):
    """Displayable, internally consistent advice. Never a source of policy decisions."""

    at: AwareDatetime
    variant: Variant
    model: Model
    findings: Assessment
    facts: Evidence
    steps: list[Step]
    estimated_usd: Decimal


def linked(report: Report, plan: Review) -> AnalysisView:
    a, u = report.advisory, report.usage
    c = plan.decision.candidate
    if (
        not a
        or not c
        or report.status != "advisory"
        or report.planner != "proposed"
        or report.failure
        or not report.model
        or report.reasons
        or report.started > report.ended
        or report.scan_id != plan.workload.scan_id
        or report.evidence_id != plan.evidence.evidence_id
        or report.candidate_id != c.id
        or a.candidate_id != c.id
        or a.evidence_id != report.evidence_id
    ):
        raise ValueError("unmatched_analysis")
    source = project(plan)
    if not source or source != report.source:
        raise ValueError("unmatched_observations")
    validate_citations(a, source)
    if (
        u.uncertain
        or u.calls != len(report.steps)
        or u.counts != u.calls
        or u.input_tokens != sum(s.input_tokens for s in report.steps)
        or u.output_tokens != sum(s.output_tokens for s in report.steps)
        or not 0 <= u.cached_tokens <= u.input_tokens
        or report.estimated_usd != u.usd
    ):
        raise ValueError("invalid_usage")
    assessment = Assessment(evidence=a.evidence, risk=a.risk, review=a.review)
    values = assessment.model_dump(mode="json")
    pending = iter(report.steps)
    for role in sequence(report.variant):
        prior = {k: values[k] for k in ("evidence", "risk")} if role == "review" else {}
        body = request_body(report.model, role, source, prior)
        expected = digest(values if role == "single" else values[role])
        for attempt in (1, 2):
            step = next(pending, None)
            if (
                not step
                or step.role != role
                or step.attempt != attempt
                or step.elapsed_ms < 0
                or step.input_digest != digest(body)
                or step.input_tokens <= 0
                or step.output_tokens <= 0
            ):
                raise ValueError("invalid_step")
            if step.status == "validated" and step.output_digest == expected:
                break
            if step.status != "invalid_output" or step.output_digest or attempt == 2:
                raise ValueError("invalid_output_digest")
    if next(pending, None) is not None:
        raise ValueError("extra_steps")
    return AnalysisView(
        at=report.ended,
        variant=report.variant,
        model=report.model,
        findings=assessment,
        facts=source,
        steps=report.steps,
        estimated_usd=report.estimated_usd,
    )


class Node(Protocol):
    def __call__(self, state: State) -> State: ...


def run_role(
    role: Role,
    remaining: int,
    previous: dict[str, object],
    source: Evidence,
    session: Session,
    steps: list[Step],
) -> dict[str, object]:
    # The risk analyst sees the original evidence independently. Only the
    # reviewer receives the other roles' validated, closed-vocabulary conclusions.
    body = request_body(
        session.config.llm_model, role, source, previous if role == "review" else {}
    )
    for attempt in (1, 2):
        started = perf_counter()
        before = session.usage
        outcome = "invalid_output"
        result_digest = None
        try:
            reply = session.generate(body, remaining)
            output = parse(role, reply)
            validate_citations(output, source)
            values = output.model_dump(mode="json")
            current = values if role == "single" else {**previous, role: values}
            if role == "review":
                validate_citations(Assessment.model_validate(current, strict=True), source)
            result_digest = digest(values)
            outcome = "validated"
            return current
        except Failure as exc:
            outcome = exc.code
            raise
        except (ValueError, RecursionError):
            # Retry bad structured content at most once. Do not reflect it back.
            if attempt == 2:
                raise Failure("invalid_output") from None
        finally:
            steps.append(
                Step(
                    role=role,
                    attempt=attempt,
                    elapsed_ms=round((perf_counter() - started) * 1000),
                    input_digest=digest(body),
                    output_digest=result_digest,
                    input_tokens=session.usage.input_tokens - before.input_tokens,
                    output_tokens=session.usage.output_tokens - before.output_tokens,
                    status=outcome,
                )
            )
    raise Failure("invalid_output")


def assess(source: Evidence, variant: Variant, session: Session, steps: list[Step]) -> Assessment:
    # Keep disabled and abstained replay free of graph startup or environment tracing.
    from langsmith import tracing_context

    with tracing_context(enabled=False):
        from langgraph.graph import END, START, StateGraph

        graph = StateGraph(State)

        def node(role: Role, remaining: int) -> Node:
            def complete(state: State) -> State:
                completed = run_role(role, remaining, state["completed"], source, session, steps)
                return {"completed": completed}

            return complete

        previous: str = START
        roles = sequence(variant)
        for index, role in enumerate(roles):
            graph.add_node(role, node(role, len(roles) - index))
            graph.add_edge(previous, role)
            previous = role
        graph.add_edge(previous, END)
        state = graph.compile().invoke({"completed": {}}, config={"recursion_limit": 6})
    return Assessment.model_validate(state["completed"], strict=True)


def investigate(plan: Review, variant: Variant, session: Session | None = None) -> Report:
    started = datetime.now(UTC)
    source = project(plan)
    steps: list[Step] = []
    candidate = plan.decision.candidate
    error = None
    advisory = None
    if session and session.usage != Usage():
        raise ValueError("one_session_per_run")
    if source and candidate and session:
        try:
            findings = assess(source, variant, session, steps)
            advisory = Advisory(
                candidate_id=candidate.id,
                evidence_id=plan.evidence.evidence_id,
                **findings.model_dump(),
            )
        except Failure as exc:
            error = exc.code
    usage = session.usage if session else Usage()
    return Report(
        run_id=uuid4(),
        started=started,
        ended=datetime.now(UTC),
        scan_id=plan.workload.scan_id,
        evidence_id=plan.evidence.evidence_id,
        candidate_id=candidate.id if candidate else None,
        planner=plan.decision.status,
        reasons=plan.decision.reasons,
        source=source,
        variant=variant,
        model=session.config.llm_model if session else None,
        status=(
            "abstained"
            if not source
            else "disabled"
            if not session
            else "unavailable"
            if error
            else "advisory"
        ),
        failure=error,
        usage=usage,
        estimated_usd=usage.usd,
        steps=steps,
        advisory=advisory,
    )


def export_trace(report: Report, settings: TraceSettings, client: httpx2.Client) -> Report:
    """Send a completed LangSmith run containing only allowlisted operational metadata."""
    if not report.steps or report.tracing != "off":
        return report
    headers = {"x-api-key": settings.langsmith_api_key.get_secret_value()}
    if settings.langsmith_workspace_id:
        headers["x-tenant-id"] = str(settings.langsmith_workspace_id)
    payload = {
        "id": str(report.run_id),
        "name": "cloudshift.analysis",
        "run_type": "chain",
        "session_name": settings.langsmith_project,
        "start_time": report.started.isoformat(),
        "end_time": report.ended.isoformat(),
        "inputs": {"variant": report.variant, "model": report.model},
        "outputs": {
            "status": report.status,
            "usage": report.usage.model_dump(),
            "estimated_usd": str(report.estimated_usd),
            "steps": [
                step.model_dump(
                    include={
                        "role",
                        "attempt",
                        "elapsed_ms",
                        "status",
                        "input_tokens",
                        "output_tokens",
                    }
                )
                for step in report.steps
            ],
        },
    }
    try:
        res = client.post(
            "https://api.smith.langchain.com/runs",
            headers=headers,
            json=payload,
            timeout=10,
            follow_redirects=False,
        )
        ok = res.status_code in {200, 201, 202}
    except (httpx2.HTTPError, ValueError, UnicodeError):
        ok = False
    return report.model_copy(update={"tracing": "sent" if ok else "failed"})

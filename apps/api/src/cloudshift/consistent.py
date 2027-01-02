"""Versioned structured outputs for new reviews. Keep the v1 graph and its receipts replayable."""

import json
from typing import Literal

import httpx2
from pydantic import Field

from cloudshift import agent_evidence as ae
from cloudshift import agent_provider as provider
from cloudshift import agents
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review
from cloudshift.services import unique_fields

VERSION = "consistent-v2"


class ClearRisk(ae.Risk):
    blockers: list[ae.Ref] = Field(max_length=0)


class BlockedRisk(ae.Risk):
    blockers: list[ae.Ref] = Field(min_length=1, max_length=8)


class Withheld(ae.Reviewer):
    support: Literal["oppose", "insufficient"]


class Clear(Record):
    clear_risk: ClearRisk
    review: ae.Reviewer


class Blocked(Record):
    blocking_risk: BlockedRisk
    review: Withheld


class Single(Record):
    evidence: ae.Analyst
    decision: Clear | Blocked


RULE = (
    " A blocker is an unresolved reason to withhold the current proposal. "
    "Keep every blocker even if the reduction looks attractive. "
    "If any blocker exists, choose insufficient for missing evidence or oppose for "
    "evidence against the change. Required future validation alone is not a blocker. "
    "Do not treat simulated history as independent measurements."
)


def contract(body: dict[str, object]) -> tuple[dict[str, object], type[Record] | None]:
    """Derive the exact wire schema from the role and the validated preceding risk step."""
    text = body["text"]
    if not isinstance(text, dict) or not isinstance(text.get("format"), dict):
        raise ValueError("Invalid structured request")
    fmt = text["format"]
    name = fmt["name"]
    schema: type[Record] | None = None
    if name == "cloudshift_single":
        schema = Single
    elif name == "cloudshift_review":
        prior = json.loads(str(body["input"]), object_pairs_hook=unique_fields)[
            "preceding_assessments"
        ]
        if "risk" in prior and ae.Risk.model_validate(prior["risk"], strict=True).blockers:
            schema = Withheld
    elif name == "cloudshift_evidence":
        return body, None
    elif name != "cloudshift_risk":
        raise ValueError("Unknown role")
    wire = {**body, "instructions": str(body["instructions"]) + RULE}
    if schema:
        wire["text"] = {"format": {**fmt, "schema": schema.model_json_schema()}}
    return wire, schema


def normalize(raw: str, schema: type[Record] | None) -> str:
    """Translate only valid provider output. Never rewrite a vote or remove a blocker."""
    if schema is None:
        return raw
    value = schema.model_validate(json.loads(raw, object_pairs_hook=unique_fields), strict=True)
    if isinstance(value, Single):
        risk = (
            value.decision.clear_risk
            if isinstance(value.decision, Clear)
            else value.decision.blocking_risk
        )
        return ae.Assessment(
            evidence=value.evidence, risk=risk, review=value.decision.review
        ).model_dump_json()
    return value.model_dump_json()


class Session(provider.Session):
    """Existing role/iteration/token caps also cover the actual, constrained requests."""

    def __init__(self, config: provider.AgentSettings, client: httpx2.Client) -> None:
        super().__init__(config, client)
        self.wire: list[str] = []

    def generate(self, body: dict[str, object], remaining: int) -> str:
        wire, schema = contract(body)
        self.wire.append(digest(wire))
        raw = super().generate(wire, remaining)
        try:
            return normalize(raw, schema)
        except (ValueError, RecursionError):
            # The graph handles malformed content with its sole bounded repair.
            return ""


class Report(agents.Report):
    protocol: Literal["consistent-v2"]
    wire: list[Digest]


def investigate(plan: Review, variant: agents.Variant, session: Session) -> Report:
    logical = agents.investigate(plan, variant, session)
    return Report(**logical.model_dump(), protocol=VERSION, wire=session.wire)


def read(raw: bytes, plan: Review) -> tuple[agents.Report, agents.AnalysisView]:
    data = json.loads(raw, object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError("Expected analysis")
    if "protocol" not in data:
        legacy = agents.Report.model_validate_json(raw)
        return legacy, agents.linked(legacy, plan)
    report = Report.model_validate_json(raw)
    view = agents.linked(report, plan)
    prior = view.findings.model_dump(mode="json", exclude={"review"})
    expected = []
    for step in report.steps:
        body = provider.request_body(
            view.model, step.role, view.facts, prior if step.role == "review" else {}
        )
        expected.append(digest(contract(body)[0]))
    if expected != report.wire:
        raise ValueError("Mismatched provider requests")
    return report, view

"""Predeclared paired review order, validation and one-use local spending ledger."""

import json
import os
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Literal

import httpx2
from benchmarks import corpus, scoring
from pydantic import Field

from cloudshift import agent_evidence, agent_provider, agents
from cloudshift.agent_provider import AgentSettings, Session
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review
from cloudshift.services import unique_fields

ARMS: tuple[agents.Variant, ...] = ("single", "multi")
MAX_TOTAL = Decimal("0.50")
# Same maximum per eligible case for both arms. Never relax the operator's settings.
REVIEW_CAP = Decimal("0.05")


class Batch(Record):
    protocol: Literal["paired-development-v1"] = "paired-development-v1"
    fingerprint: Digest
    authorized_usd: Decimal = Field(gt=0, le=MAX_TOTAL, allow_inf_nan=False)
    model: agent_provider.Model
    limits: dict[str, int]
    review_limit_usd: Decimal = Field(gt=0, le=REVIEW_CAP)


def schedule(plans: dict[str, Review]) -> Iterator[tuple[str, agents.Variant]]:
    eligible = sorted(
        (key for key, plan in plans.items() if plan.decision.candidate),
        key=lambda key: digest([corpus.SEED, key]),
    )
    for index, key in enumerate(eligible):
        for arm in ARMS if index % 2 == 0 else ARMS[::-1]:
            yield key, arm


def fingerprint(plans: dict[str, Review]) -> str:
    return digest(
        {
            "version": corpus.VERSION,
            "seed": corpus.SEED,
            "inputs": corpus.OBSERVATIONS_SHA256,
            "reference": scoring.REFERENCE_SHA256,
            "plans": {key: digest(plan.model_dump(mode="json")) for key, plan in plans.items()},
            "order": list(schedule(plans)),
            "sources": [
                digest(Path(file).read_text("utf-8"))
                for file in (
                    agents.__file__,
                    agent_evidence.__file__,
                    agent_provider.__file__,
                    __file__,
                )
            ],
        }
    )


def register(plans: dict[str, Review], settings: AgentSettings, budget: Decimal) -> Batch:
    if settings.llm_max_calls_per_run < 3 or settings.agent_max_iterations_per_run < 3:
        raise ValueError("Both variants need room for the full workflow")
    return Batch(
        fingerprint=fingerprint(plans),
        authorized_usd=budget,
        model=settings.llm_model,
        limits={
            "calls": settings.llm_max_calls_per_run,
            "iterations": settings.agent_max_iterations_per_run,
            "tokens": settings.llm_max_tokens_per_run,
            "input": settings.llm_max_input_tokens_per_run,
            "output": settings.llm_max_output_tokens_per_run,
        },
        review_limit_usd=min(REVIEW_CAP, settings.llm_max_usd_per_run),
    )


def write_once(path: Path, data: Record) -> None:
    if path.resolve() != path:
        raise ValueError("Redirected ledger")
    with path.open("xb") as stream:
        stream.write(data.model_dump_json().encode() + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def read[T: Record](path: Path, cls: type[T]) -> T:
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 128_000:
        raise ValueError("Missing batch record")
    raw = path.read_bytes()
    json.loads(raw, object_pairs_hook=unique_fields)
    return cls.model_validate_json(raw, strict=True)


class Claim(Record):
    batch: Digest
    case: str
    arm: agents.Variant
    reserved_usd: Decimal


def validate(report: agents.Report, plan: Review, arm: agents.Variant, batch: Batch) -> None:
    if report.variant != arm or report.model != batch.model or report.tracing != "off":
        raise ValueError("Mismatched review")
    usage = report.usage
    # An exhausted repair is a measured failure, never a deliberate hold.
    # Transport errors and ambiguous billing instead stop the entire batch.
    if report.status == "unavailable" and report.failure == "invalid_output":
        candidate = plan.decision.candidate
        if (
            not candidate
            or report.advisory is not None
            or report.planner != "proposed"
            or report.scan_id != plan.workload.scan_id
            or report.evidence_id != plan.evidence.evidence_id
            or report.candidate_id != candidate.id
            or report.source != agent_evidence.project(plan)
            or report.ended < report.started
            or usage.uncertain
            or usage.calls != len(report.steps)
            or usage.counts != usage.calls
            or usage.input_tokens != sum(s.input_tokens for s in report.steps)
            or usage.output_tokens != sum(s.output_tokens for s in report.steps)
            or not 0 <= usage.cached_tokens <= usage.input_tokens
            or report.estimated_usd != usage.usd
            or len(report.steps) < 2
            or any(s.input_tokens <= 0 or s.output_tokens <= 0 for s in report.steps)
            or [s.attempt for s in report.steps[-2:]] != [1, 2]
            or report.steps[-1].input_digest != report.steps[-2].input_digest
            or any(s.status != "invalid_output" for s in report.steps[-2:])
        ):
            raise ValueError("Invalid failure evidence")
    else:
        agents.linked(report, plan)
    if (
        usage.calls > batch.limits["calls"]
        or usage.counts > batch.limits["iterations"]
        or usage.input_tokens > batch.limits["input"]
        or usage.output_tokens > batch.limits["output"]
        or usage.input_tokens + usage.output_tokens > batch.limits["tokens"]
        or usage.usd > batch.review_limit_usd
    ):
        raise ValueError("Review exceeded limits")


def execute(
    directory: Path,
    plans: dict[str, Review],
    batch: Batch,
    client: httpx2.Client,
    settings: AgentSettings,
    *,
    resume: bool = False,
) -> None:
    """Reserve a whole review before dispatch. Never retry an unresolved claim."""
    if directory.resolve() != directory or batch != register(plans, settings, batch.authorized_usd):
        raise ValueError("Batch changed")
    header = directory / "batch.benchmark.json"
    if resume:
        if read(header, Batch) != batch:
            raise ValueError("Different batch")
    else:
        directory.mkdir(parents=True, exist_ok=False)
        write_once(header, batch)
    bound = settings.model_copy(update={"llm_max_usd_per_run": batch.review_limit_usd})
    total = Decimal(0)
    order = list(schedule(plans))
    for index, (key, arm) in enumerate(order, 1):
        claim = Claim(
            batch=digest(batch.model_dump(mode="json")),
            case=key,
            arm=arm,
            reserved_usd=batch.review_limit_usd,
        )
        slot = directory / f"{index:03}.benchmark.json"
        target = directory / f"{index:03}.analysis.json"
        if slot.exists() or target.exists():
            if not resume or read(slot, Claim) != claim:
                raise ValueError("Already reserved")
            report = read(target, agents.Report)
        else:
            if total + batch.review_limit_usd > batch.authorized_usd:
                raise ValueError("Insufficient remaining authorization")
            write_once(slot, claim)
            report = agents.investigate(plans[key], arm, Session(bound, client))
            write_once(target, report)
            if report.failure:
                # Failure codes originate in the local adapter, never the provider response.
                print(f"Review unavailable for {key} {arm}, {report.failure}", flush=True)
        validate(report, plans[key], arm, batch)
        total += report.estimated_usd
        if index == 1 or index % 5 == 0 or index == len(order):
            print(f"Verified {index}/{len(order)} reviews, USD {total:f} estimated", flush=True)


def replay(
    directory: Path, plans: dict[str, Review]
) -> tuple[Batch, dict[tuple[str, agents.Variant], agents.Report]]:
    batch = read(directory / "batch.benchmark.json", Batch)
    if fingerprint(plans) != batch.fingerprint:
        raise ValueError("Workflow or inputs changed")
    expected = {"batch.benchmark.json"}
    reports: dict[tuple[str, agents.Variant], agents.Report] = {}
    seen = set()
    total = Decimal(0)
    for index, (key, arm) in enumerate(schedule(plans), 1):
        slot = directory / f"{index:03}.benchmark.json"
        target = directory / f"{index:03}.analysis.json"
        expected.update([slot.name, target.name])
        if read(slot, Claim) != Claim(
            batch=digest(batch.model_dump(mode="json")),
            case=key,
            arm=arm,
            reserved_usd=batch.review_limit_usd,
        ):
            raise ValueError("Changed reservation")
        report = read(target, agents.Report)
        validate(report, plans[key], arm, batch)
        if report.run_id in seen or total + batch.review_limit_usd > batch.authorized_usd:
            raise ValueError("Duplicate or unfunded review")
        seen.add(report.run_id)
        total += report.estimated_usd
        reports[key, arm] = report
    if expected != {p.name for p in directory.iterdir()}:
        raise ValueError("Unexpected batch contents")
    return batch, reports

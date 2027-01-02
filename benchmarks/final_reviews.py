"""One prepaid ceiling for the three distinct held-out review workflows."""

from decimal import Decimal
from pathlib import Path
from typing import Literal

import httpx2
from benchmarks import advisory, history
from benchmarks import history_review as hr
from pydantic import Field

from cloudshift import agent_provider, consistent
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review

COST_CAP = Decimal("0.35")
MODEL: Literal["gpt-5.4-mini-2026-03-17"] = "gpt-5.4-mini-2026-03-17"
LIMITS = {"calls": 6, "iterations": 6, "input": 24000, "output": 4800, "tokens": 28800}


class Recorder(hr.Recorder, consistent.Session):
    """The original recorder checks the graph input. Session constrains the wire schema."""


class Outcome(Record):
    claim: Digest
    wire: tuple[Digest, ...] = Field(max_length=6)
    receipt: hr.Receipt | None
    interruption: Literal["provider_failure"] | None


class Batch(Record):
    version: Literal["consistent-v2"] = "consistent-v2"
    frozen: Digest
    settings: advisory.Batch


class Result(Record):
    vote: hr.Vote
    outcome: Outcome


type Results = dict[tuple[str, hr.Arm], Result]


def check(result: Outcome, claim: hr.Claim, ctx: history.Context, batch: Batch) -> hr.Vote:
    if result.claim != digest(claim.model_dump(mode="json")):
        raise ValueError("Changed claim")
    receipt = result.receipt
    if receipt is None:
        if not result.interruption or result.wire:
            raise ValueError("Unexplained missing review")
        return "unavailable"
    if result.interruption:
        raise ValueError("Conflicting review status")
    vote = hr.verify(receipt, claim, ctx.evidence, batch.settings)
    prior: dict[str, object] = {}
    hashes = []
    for step in receipt.attempts:
        body = agent_provider.request_body(
            batch.settings.model, step.role, ctx.evidence, prior if step.role == "review" else {}
        )
        wire, _ = consistent.contract(body)
        hashes.append(digest(wire))
        if step.finding:
            prior[step.role] = step.finding.model_dump(mode="json")
    if tuple(hashes) != result.wire:
        raise ValueError("Wrong structured request")
    return vote


def collect(
    claim: hr.Claim,
    ctx: history.Context,
    settings: agent_provider.AgentSettings,
    client: httpx2.Client,
) -> Outcome:
    key = digest(claim.model_dump(mode="json"))
    session = Recorder(settings, client, claim.arm, ctx.evidence)
    try:
        receipt = hr.collect(session, claim)
    except agent_provider.Failure:
        # Never reflect provider messages, mix partial evidence or repeat an uncertain request.
        return Outcome(claim=key, receipt=None, wire=(), interruption="provider_failure")
    return Outcome(claim=key, wire=tuple(session.wire), receipt=receipt, interruption=None)


def run(
    folder: Path,
    frozen: Digest,
    plans: dict[str, Review],
    contexts: dict[str, history.Context],
    *,
    live: tuple[agent_provider.AgentSettings, httpx2.Client, Decimal] | None = None,
    resume: bool = False,
) -> tuple[Batch, Results]:
    order = list(hr.schedule(plans))
    if (
        not order
        or folder.resolve() != folder
        or contexts.keys() != {key for key, _ in order}
        or (resume and not live)
    ):
        raise ValueError("Invalid review registration")
    header = folder / "batch.benchmark.json"
    if live:
        settings, _client, budget = live
        if not 0 < budget <= COST_CAP:
            raise ValueError("Invalid total budget")
        proposed = Batch(frozen=frozen, settings=advisory.register(plans, settings, budget))
        if (
            proposed.settings.limits != LIMITS
            or proposed.settings.review_limit_usd != advisory.REVIEW_CAP
        ):
            raise ValueError("Changed review limits")
        if not resume:
            folder.mkdir(exist_ok=False)
            advisory.write_once(header, proposed)
        elif advisory.read(header, Batch) != proposed:
            raise ValueError("Cannot change authorization on resume")
    batch = advisory.read(header, Batch)
    cfg = batch.settings
    if (
        batch.frozen != frozen
        or cfg.authorized_usd > COST_CAP
        or cfg.model != MODEL
        or cfg.fingerprint != advisory.fingerprint(plans)
        or cfg.limits != LIMITS
        or cfg.review_limit_usd != advisory.REVIEW_CAP
    ):
        raise ValueError("Changed frozen protocol")
    protocol = digest(batch.model_dump(mode="json"))
    previous = protocol
    spent = Decimal(0)
    expected = {header.name}
    runs = set()
    results: Results = {}
    for i, (key, arm) in enumerate(order, 1):
        claim = hr.Claim(
            protocol=protocol,
            case=key,
            arm=arm,
            previous=previous,
            reserved_usd=cfg.review_limit_usd,
        )
        slot = folder / f"{i:03}.benchmark.json"
        path = folder / f"{i:03}.analysis.json"
        if spent + claim.reserved_usd > cfg.authorized_usd:
            raise ValueError("Aggregate ceiling reached")
        new = live is not None and not slot.exists() and not path.exists()
        if live and new:
            if expected != {f.name for f in folder.iterdir()}:
                raise ValueError("Unexpected records before dispatch")
            advisory.write_once(slot, claim)
            advisory.write_once(path, collect(claim, contexts[key], live[0], live[1]))
        if advisory.read(slot, hr.Claim) != claim:
            raise ValueError("Invalid reservation")
        outcome = advisory.read(path, Outcome)
        vote = check(outcome, claim, contexts[key], batch)
        if receipt := outcome.receipt:
            if receipt.run_id in runs:
                raise ValueError("Duplicate receipt")
            runs.add(receipt.run_id)
            spent += receipt.usage.usd
        else:
            spent += claim.reserved_usd
        results[key, arm] = Result(vote=vote, outcome=outcome)
        previous = digest(outcome.model_dump(mode="json"))
        expected.update((slot.name, path.name))
        if new and (i % 5 == 0 or i == len(order) or i == 1 or outcome.interruption):
            print(f"Accounted for {i}/{len(order)} slots, up to USD {spent:f}", flush=True)
        if new and outcome.interruption:
            raise ValueError("Provider interruption. Slot retired at full reservation")
    if expected != {f.name for f in folder.iterdir()}:
        raise ValueError("Unexpected records")
    return batch, results

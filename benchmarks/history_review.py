"""Advisory-only evaluation on a common synthetic history, with an isolated budget."""

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

import httpx2
from benchmarks import advisory, history
from pydantic import Field, NonNegativeInt, PositiveInt, ValidationError

from cloudshift import agent_evidence as ae
from cloudshift import agent_provider as provider
from cloudshift import agents
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review

Arm = Literal["single", "multi", "multi_without_risk"]
ARMS: tuple[Arm, ...] = ("single", "multi", "multi_without_risk")
Vote = Literal["conditional", "oppose", "insufficient", "unavailable"]
Error = Literal["format", "citation", "proposal", "blockers", "schema"]
Finding = ae.Analyst | ae.Risk | ae.Reviewer | ae.Assessment


def roles(arm: Arm) -> tuple[ae.Role, ...]:
    return ("evidence", "review") if arm == "multi_without_risk" else agents.sequence(arm)


def schedule(plans: dict[str, Review]) -> Iterator[tuple[str, Arm]]:
    # Same seeded case order as the original comparison. Balance position within each triple.
    keys = dict.fromkeys(key for key, _ in advisory.schedule(plans))
    for i, key in enumerate(keys):
        offset = i % len(ARMS)
        for arm in ARMS[offset:] + ARMS[:offset]:
            yield key, arm


class Protocol(Record):
    version: Literal["history-review-v1"] = "history-review-v1"
    preparation: Digest
    settings: advisory.Batch


class Claim(Record):
    protocol: Digest
    case: str
    arm: Arm
    previous: Digest
    reserved_usd: Decimal


class Interruption(Record):
    """A permanent non-response. Its entire reservation remains charged to the cap."""

    slot: PositiveInt = Field(le=75)
    claim: Digest
    reserved_usd: Decimal = Field(gt=0, le=advisory.REVIEW_CAP)
    original_archive: str = Field(pattern=r"^[0-9a-f]{32}$")
    continuation: Digest
    reason: Literal["unknown_usage"] = "unknown_usage"


INTERRUPTION = "interrupted.benchmark.json"


class Attempt(Record):
    role: ae.Role
    input_digest: Digest
    input_tokens: PositiveInt
    cached_tokens: NonNegativeInt
    output_tokens: PositiveInt
    finding: Finding | None
    error: Error | None


class Receipt(Record):
    run_id: UUID
    claim: Digest
    elapsed_ms: NonNegativeInt
    attempts: tuple[Attempt, ...] = Field(min_length=1, max_length=6)

    @property
    def usage(self) -> provider.Usage:
        return provider.Usage(
            counts=len(self.attempts),
            calls=len(self.attempts),
            input_tokens=sum(s.input_tokens for s in self.attempts),
            output_tokens=sum(s.output_tokens for s in self.attempts),
            cached_tokens=sum(s.cached_tokens for s in self.attempts),
        )


def _validate(value: Finding, source: ae.Evidence, prior: dict[str, object]) -> None:
    ae.validate_citations(value, source)
    if isinstance(value, ae.Reviewer) and "risk" in prior:
        ae.validate_citations(
            ae.Assessment.model_validate({**prior, "review": value}, strict=True), source
        )


def inspect_reply(
    role: ae.Role, text: str, source: ae.Evidence, prior: dict[str, object]
) -> tuple[Finding | None, Error | None]:
    """Keep validated closed-vocabulary findings or a fixed code. Never save invalid text."""
    try:
        parsed = provider.parse(role, text)
    except ValidationError:
        return None, "schema"
    except (ValueError, RecursionError):
        return None, "format"
    if not isinstance(parsed, (ae.Analyst, ae.Risk, ae.Reviewer, ae.Assessment)):
        return None, "schema"
    try:
        _validate(parsed, source, prior)
    except ValueError as err:
        if str(err) == "unresolved_blockers":
            return None, "blockers"
        if str(err) == "unsupported_review":
            return None, "proposal"
        return None, "citation"
    return parsed, None


class Recorder(provider.Session):
    """Check outbound content against the registered, redacted evidence before dispatch."""

    def __init__(
        self, settings: provider.AgentSettings, client: httpx2.Client, arm: Arm, source: ae.Evidence
    ) -> None:
        super().__init__(settings, client)
        self.source = source
        self.roles = roles(arm)
        self.attempts: list[Attempt] = []
        self.prior: dict[str, object] = {}

    def generate(self, body: dict[str, object], remaining: int) -> str:
        role = self.roles[len(self.prior)]
        previous = self.prior if role == "review" else {}
        if remaining != len(self.roles) - len(self.prior) or body != provider.request_body(
            self.config.llm_model, role, self.source, previous
        ):
            raise ValueError("Unregistered review request")
        before = self.usage
        raw = super().generate(body, remaining)
        finding, error = inspect_reply(role, raw, self.source, previous)
        self.attempts.append(
            Attempt(
                role=role,
                input_digest=digest(body),
                input_tokens=self.usage.input_tokens - before.input_tokens,
                output_tokens=self.usage.output_tokens - before.output_tokens,
                cached_tokens=self.usage.cached_tokens - before.cached_tokens,
                finding=finding,
                error=error,
            )
        )
        if finding:
            self.prior[role] = finding.model_dump(mode="json")
        return raw


def _without_risk(session: Recorder) -> None:
    # The original final node requires a real risk output. Omit that input entirely.
    prior = agents.run_role("evidence", 2, {}, session.source, session, [])
    body = provider.request_body(session.config.llm_model, "review", session.source, prior)
    for _ in range(2):
        session.generate(body, 1)
        if session.attempts[-1].finding:
            return
    raise provider.Failure("invalid_output")


def collect(session: Recorder, claim: Claim) -> Receipt:
    start = perf_counter()
    try:
        if claim.arm == "multi_without_risk":
            _without_risk(session)
        else:
            agents.assess(session.source, claim.arm, session, [])
    except provider.Failure as exc:
        if exc.code != "invalid_output":
            raise
    receipt = Receipt(
        run_id=uuid4(),
        claim=digest(claim.model_dump(mode="json")),
        attempts=tuple(session.attempts),
        elapsed_ms=round((perf_counter() - start) * 1000),
    )
    if session.usage != receipt.usage:
        raise ValueError("Unreconciled provider usage")
    return receipt


def verify(receipt: Receipt, claim: Claim, source: ae.Evidence, settings: advisory.Batch) -> Vote:
    """Replay the request sequence and validate every citation without provider access."""
    usage = receipt.usage
    limits = settings.limits
    if (
        receipt.claim != digest(claim.model_dump(mode="json"))
        or usage.calls > min(limits["calls"], limits["iterations"])
        or usage.input_tokens > limits["input"]
        or usage.output_tokens > limits["output"]
        or usage.input_tokens + usage.output_tokens > limits["tokens"]
        or usage.usd > settings.review_limit_usd
    ):
        raise ValueError("Invalid review binding or usage")
    prior: dict[str, object] = {}
    remaining = iter(receipt.attempts)
    for role in roles(claim.arm):
        previous = prior if role == "review" else {}
        body = provider.request_body(settings.model, role, source, previous)
        for attempt in (1, 2):
            item = next(remaining, None)
            if (
                not item
                or item.role != role
                or item.input_digest != digest(body)
                or item.cached_tokens > item.input_tokens
                or item.output_tokens > provider.MAX_REPLY
                or (item.finding is None) == (item.error is None)
            ):
                raise ValueError("Inconsistent review attempt")
            value = item.finding
            if value is None:
                if attempt == 2:
                    if next(remaining, None):
                        raise ValueError("Extra failed attempts")
                    return "unavailable"
                continue
            if not isinstance(value, provider.SCHEMAS[role]):
                raise ValueError("Wrong role schema")
            _validate(value, source, previous)
            if isinstance(value, (ae.Assessment, ae.Reviewer)):
                if next(remaining, None):
                    raise ValueError("Extra reviews")
                return value.review.support if isinstance(value, ae.Assessment) else value.support
            prior[role] = value.model_dump(mode="json")
            break
    raise ValueError("Missing review")


def run(
    directory: Path,
    plans: dict[str, Review],
    contexts: dict[str, history.Context],
    preparation: Digest,
    *,
    live: tuple[provider.AgentSettings, httpx2.Client, Decimal] | None = None,
    resume: bool = False,
    abandon: Interruption | None = None,
) -> tuple[Protocol, dict[tuple[str, Arm], tuple[Receipt | Interruption, Vote]]]:
    if directory.resolve() != directory or contexts.keys() != {k for k, _ in schedule(plans)}:
        raise ValueError("Unexpected review directory or evidence")
    marker = directory / INTERRUPTION
    if abandon and (live or resume or marker.exists()):
        raise ValueError("Only an offline operation can retire one pending claim")
    gap = abandon or (advisory.read(marker, Interruption) if marker.exists() else None)
    header = directory / "history.benchmark.json"
    if live:
        settings, _client, cap = live
        protocol = Protocol(
            preparation=preparation, settings=advisory.register(plans, settings, cap)
        )
        if not resume:
            directory.mkdir(parents=True, exist_ok=False)
            advisory.write_once(header, protocol)
        elif advisory.read(header, Protocol) != protocol:
            raise ValueError("Cannot change registered batch")
    else:
        protocol = advisory.read(header, Protocol)
        if (
            protocol.preparation != preparation
            or protocol.settings.fingerprint != advisory.fingerprint(plans)
        ):
            raise ValueError("History protocol changed")
    cfg = protocol.settings
    protocol_id = digest(protocol.model_dump(mode="json"))
    previous = protocol_id
    spent = Decimal(0)
    seen = set()
    expected = {header.name}
    outcomes: dict[tuple[str, Arm], tuple[Receipt | Interruption, Vote]] = {}
    order = list(schedule(plans))
    if gap and gap.slot > len(order):
        raise ValueError("Unknown interrupted slot")
    for i, (key, arm) in enumerate(order, 1):
        slot = directory / f"{i:03}.benchmark.json"
        record = directory / f"{i:03}.analysis.json"
        expected.add(slot.name)
        claim = Claim(
            protocol=protocol_id,
            case=key,
            arm=arm,
            previous=previous,
            reserved_usd=cfg.review_limit_usd,
        )
        if spent + claim.reserved_usd > cfg.authorized_usd:
            raise ValueError("Batch budget exhausted")
        if gap and i == gap.slot:
            if (
                advisory.read(slot, Claim) != claim
                or gap.claim != digest(claim.model_dump(mode="json"))
                or gap.reserved_usd != claim.reserved_usd
                or record.exists()
            ):
                raise ValueError("Interrupted claim mismatch")
            if abandon:
                if expected != {p.name for p in directory.iterdir()}:
                    raise ValueError("Only the pending tail claim can be retired")
                advisory.write_once(marker, gap)
                return protocol, outcomes
            expected.add(marker.name)
            spent += claim.reserved_usd
            previous = digest(gap.model_dump(mode="json"))
            outcomes[key, arm] = (gap, "unavailable")
            continue
        source = contexts[key].evidence
        if live and not slot.exists() and not record.exists():
            if expected - {slot.name} != {p.name for p in directory.iterdir()}:
                raise ValueError("Unexpected records before dispatch")
            advisory.write_once(slot, claim)
            bounded = live[0].model_copy(update={"llm_max_usd_per_run": cfg.review_limit_usd})
            session = Recorder(bounded, live[1], arm, source)
            try:
                receipt = collect(session, claim)
            except provider.Failure as exc:
                print(f"Stopped at slot {i}, {exc.code}, {len(session.attempts)} recorded steps")
                raise
            advisory.write_once(record, receipt)
        else:
            if advisory.read(slot, Claim) != claim:
                raise ValueError("Changed reservation")
            receipt = advisory.read(record, Receipt)
        expected.add(record.name)
        if receipt.run_id in seen:
            raise ValueError("Duplicate receipt")
        seen.add(receipt.run_id)
        vote = verify(receipt, claim, source, cfg)
        previous = digest(receipt.model_dump(mode="json"))
        spent += receipt.usage.usd
        outcomes[key, arm] = (receipt, vote)
        if live and (i == 1 or i % 5 == 0 or i == len(order)):
            print(
                f"Accounted for {i}/{len(order)} slots, budget used up to USD {spent:f}", flush=True
            )
    if expected != {p.name for p in directory.iterdir()}:
        raise ValueError("Unexpected batch records")
    return protocol, outcomes

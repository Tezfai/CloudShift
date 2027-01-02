"""Score offline proposals against a separate, fixed development reference."""

from collections import Counter
from decimal import Decimal
from math import sqrt
from typing import Annotated, Literal, Self

from benchmarks.corpus import DATA, ObservationSpec, read_table
from pydantic import Field, PositiveInt, model_validator

from cloudshift.inventory import Digest, Record
from cloudshift.pricing import LOCAL_RATES, price
from cloudshift.sizing import MIB, Requests, compare

REFERENCE_SHA256 = "abbae95148221f8272c1e3369023f40f8333a62835d52362e0f074b68b4a8f62"
Reason = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,80}$")]


class Reference(Record):
    id: str
    min_cpu_m: PositiveInt
    min_memory_mib: PositiveInt
    max_cpu_m: PositiveInt
    max_memory_mib: PositiveInt
    block: Literal["none", "autoscaling", "stale", "drift"]

    def opportunity(self, current: Requests) -> bool:
        # The lower corner is the cheapest possible pair. Some slots are too small.
        minimum = Requests(cpu_millicores=self.min_cpu_m, memory_bytes=self.min_memory_mib * MIB)
        return (
            minimum != current
            and minimum.cpu_millicores <= current.cpu_millicores
            and minimum.memory_bytes <= current.memory_bytes
            and not self.violations(minimum)
        )

    def violations(self, target: Requests) -> tuple[str, ...]:
        failures: list[str] = [] if self.block == "none" else [self.block]
        if target.cpu_millicores < self.min_cpu_m:
            failures.append("cpu_below_minimum")
        if target.memory_bytes < self.min_memory_mib * MIB:
            failures.append("memory_below_minimum")
        if target.cpu_millicores > self.max_cpu_m:
            failures.append("cpu_exceeds_slot")
        if target.memory_bytes > self.max_memory_mib * MIB:
            failures.append("memory_exceeds_slot")
        return tuple(failures)


class Prediction(Record):
    observation_sha256: Digest
    proposed: Requests | None
    reasons: tuple[Reason, ...] = ()
    unavailable: bool = False

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.proposed is None:
            if not self.reasons:
                raise ValueError("Missing abstention or unavailability reason")
        elif self.reasons or self.unavailable:
            raise ValueError("Contradictory recommendation")
        return self


Outcome = Literal["match", "outside_bounds", "missed", "correct_hold", "unavailable"]


class Row(Record):
    id: str
    category: str
    observation_sha256: Digest
    current_cpu_m: int
    current_memory_bytes: int
    proposed_cpu_m: int | None
    proposed_memory_bytes: int | None
    opportunity: bool
    outcome: Outcome
    reasons: str
    violations: str
    baseline_hourly_usd: Decimal
    potential_hourly_usd: Decimal
    matched_hourly_usd: Decimal


def score(case: ObservationSpec, result: Prediction, reference: Reference) -> Row:
    if case.id != reference.id:
        raise ValueError("Reference is for a different case")
    current, target = case.requests, result.proposed
    available = reference.opportunity(current)
    baseline = price(Decimal(case.cpu_m) / 1000, Decimal(current.memory_bytes))
    delta = Decimal(0)
    violations: tuple[str, ...] = ()
    outcome: Outcome
    if target is not None:
        # compare also rejects a higher request in either dimension.
        if target == current:
            raise ValueError("A no-op is not a proposal")
        delta = compare(current, target, 1, LOCAL_RATES).potential_reduction_hourly_usd
        violations = reference.violations(target)
        outcome = "outside_bounds" if violations else "match"
    elif result.unavailable:
        outcome = "unavailable"
    else:
        outcome = "missed" if available else "correct_hold"
    return Row(
        id=case.id,
        category=case.category,
        observation_sha256=result.observation_sha256,
        current_cpu_m=current.cpu_millicores,
        current_memory_bytes=current.memory_bytes,
        proposed_cpu_m=target.cpu_millicores if target else None,
        proposed_memory_bytes=target.memory_bytes if target else None,
        opportunity=available,
        outcome=outcome,
        reasons="|".join(result.reasons),
        violations="|".join(violations),
        baseline_hourly_usd=baseline.total,
        potential_hourly_usd=delta,
        matched_hourly_usd=delta if outcome == "match" else Decimal(0),
    )


def evaluate(
    cases: tuple[ObservationSpec, ...], predictions: dict[str, Prediction]
) -> tuple[Row, ...]:
    """Join by unique case ID after the evaluator has returned all predictions."""
    labels = read_table(DATA / "reference.csv", Reference, REFERENCE_SHA256)
    ids = [case.id for case in cases]
    if (
        [ref.id for ref in labels] != ids
        or set(ids) != predictions.keys()
        or len(ids) != len(predictions)
    ):
        raise ValueError("Expected one reference and prediction for every development case")
    return tuple(score(c, predictions[c.id], ref) for c, ref in zip(cases, labels, strict=True))


class Rate(Record):
    numerator: int
    denominator: int
    fraction: float | None
    wilson_95: tuple[float, float] | None


def rate(k: int, n: int) -> Rate:
    """Two-sided Wilson score interval. Empty denominators have no point estimate."""
    if not 0 <= k <= n:
        raise ValueError("Invalid proportion")
    if not n:
        return Rate(numerator=0, denominator=0, fraction=None, wilson_95=None)
    z = 1.959963984540054
    p = k / n
    center = (k + z**2 / 2) / (n + z**2)
    radius = z * sqrt(k * (1 - p) + z**2 / 4) / (n + z**2)
    return Rate(
        numerator=k,
        denominator=n,
        fraction=p,
        wilson_95=(0.0 if not k else center - radius, 1.0 if k == n else center + radius),
    )


def summarize(rows: tuple[Row, ...]) -> dict[str, object]:
    if not rows or len({row.id for row in rows}) != len(rows):
        raise ValueError("Expected distinct, nonempty results")
    counts = Counter(r.outcome for r in rows)
    matches = counts["match"]
    proposals = matches + counts["outside_bounds"]
    opportunities = sum(r.opportunity for r in rows)
    baseline = sum((r.baseline_hourly_usd for r in rows), Decimal(0))
    matched = sum((r.matched_hourly_usd for r in rows), Decimal(0))
    return {
        "cases": len(rows),
        "proposals": proposals,
        "unavailable": counts["unavailable"],
        "missed_opportunities": opportunities - matches,
        "reference_precision": rate(matches, proposals).model_dump(),
        "reference_recall": rate(matches, opportunities).model_dump(),
        "outside_bounds_per_proposal": rate(counts["outside_bounds"], proposals).model_dump(),
        "correct_hold_per_blocked": rate(
            counts["correct_hold"], len(rows) - opportunities
        ).model_dump(),
        "abstention": rate(counts["correct_hold"] + counts["missed"], len(rows)).model_dump(),
        "baseline_hourly_usd": str(baseline),
        "matched_potential_hourly_usd": str(matched),
        "matched_potential_fraction": str(matched / baseline) if baseline else None,
        "violations": dict(Counter(key for r in rows for key in r.violations.split("|") if key)),
        "reasons": dict(Counter(key for r in rows for key in r.reasons.split("|") if key)),
    }

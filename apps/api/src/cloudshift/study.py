"""Preregistered invoice v6 study. Derive precision from disjoint baseline pairs only."""

from decimal import Decimal
from statistics import mean, stdev
from typing import Final

from pydantic import Field, FiniteFloat

from cloudshift.inventory import Digest, Record

# Two-sided 95% Student quantiles indexed by independent pair count (df = n-1).
T975 = {
    5: "2.7764451051977987",
    6: "2.570581835636314",
    7: "2.4469118511449692",
    8: "2.3646242515927844",
    9: "2.306004135204166",
    10: "2.2621571628540993",
    11: "2.2281388519649385",
    12: "2.200985160082949",
}
MIN_PAIRS = min(T975)
MAX_PAIRS = max(T975)
TARGET_PP = 7.5  # Budget half the 15-point regression margin for uncertainty.
PROFILE: Final = "invoice-32768-fan-in-v1"


class Design(Record):
    calibration_id: Digest
    evidence_digest: Digest
    pairs: int = Field(strict=True, ge=MIN_PAIRS, le=MAX_PAIRS)


class Precision(Record):
    p95_sd_pp: FiniteFloat
    p99_sd_pp: FiniteFloat
    required_pairs: int | None
    half_width_pp: FiniteFloat | None
    projected_memory_fraction: FiniteFloat


def critical(pairs: int) -> Decimal:
    if pairs not in T975:
        raise ValueError("unsupported_pair_count")
    return Decimal(T975[pairs])


def changes(values: list[float]) -> list[float]:
    # Orient the two identical arms exactly as in the alternating comparison.
    if len(values) != 2 * MIN_PAIRS or min(values) <= 0:
        raise ValueError("incomplete_calibration")
    pairs = [values[i : i + 2] for i in range(0, len(values), 2)]
    return [
        100 * (a - b) / b if j % 2 == 0 else 100 * (b - a) / a for j, (a, b) in enumerate(pairs)
    ]


def precision(p95: list[float], p99: list[float], peaks: list[float]) -> Precision:
    if len(peaks) != 2 * MIN_PAIRS or any(not 0 <= v <= 1 for v in peaks):
        raise ValueError("incomplete_calibration")
    a, b = stdev(changes(p95)), stdev(changes(p99))
    count = None
    width = None
    for n in range(MIN_PAIRS, MAX_PAIRS + 1):
        estimate = float(critical(n)) * max(a, b) / n**0.5
        if estimate <= TARGET_PP:
            count, width = n, estimate
            break
    # Screen a longer schedule against growth measured between the first
    # and last two pilot arms. A negative trend never earns extra headroom.
    slope = max(0.0, (mean(peaks[-2:]) - mean(peaks[:2])) / (len(peaks) - 2))
    projected = max(peaks) + slope * (2 * (count or MAX_PAIRS) - len(peaks))
    return Precision(
        p95_sd_pp=a,
        p99_sd_pp=b,
        required_pairs=count,
        half_width_pp=width,
        projected_memory_fraction=projected,
    )


def is_burst(slot: int) -> bool:
    return 80 <= slot % 480 < 400


def scheduled_ms(slot: int) -> int:
    """Slot is the request index, including both members of each fan-in."""
    minute, offset = divmod(slot, 480)
    if offset < 80:
        ms = offset * 250
    elif offset < 400:
        ms = 20000 + (offset - 80) // 2 * 125
    else:
        ms = 40000 + (offset - 400) * 250
    return minute * 60000 + ms

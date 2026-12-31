"""Separate container refreshes from transport scrapes on the busy invoice fixture."""

import math
from itertools import groupby, pairwise
from typing import Annotated

from pydantic import Field, StrictInt

from cloudshift.inventory import Record

# An observed refresh takes about 15 seconds. Require both edges, a minimum
# count and bounded gaps instead of inventing intermediate counter samples.
MAX_SOURCE_GAP = 25
Trace = tuple[tuple[StrictInt, Annotated[float, Field(strict=True, allow_inf_nan=False)]], ...]


def trace(points: list[tuple[float, float]], start: float) -> Trace:
    return tuple((round((at - start) * 1000), value) for at, value in points)


def valid_counter(points: Trace, seconds: int, *, source: bool = False) -> bool:
    gap = MAX_SOURCE_GAP * 1000 if source else 7500
    if (
        len(points) < 2
        or (source and not max(2, seconds // 20) <= len(points) <= seconds // 5 + 1)
        or (not source and len(points) != seconds // 5)
        or not 0 < points[0][0] <= gap
        or not 0 <= seconds * 1000 - points[-1][0] <= gap
        or points[0][1] < 0
    ):
        return False
    return all(2500 <= t1 - t0 <= gap and b >= a for (t0, a), (t1, b) in pairwise(points))


class CpuEvidence(Record):
    # Each point is (offset from window start in ms, total CPU seconds).
    source: Trace
    scrapes: Trace
    process: Trace

    def rates(self, seconds: int) -> list[float]:
        if (
            not valid_counter(self.source, seconds, source=True)
            or not valid_counter(self.scrapes, seconds)
            or not valid_counter(self.process, seconds)
        ):
            raise ValueError("invalid_cpu_counter")
        # Each interval of this continuously busy service must advance.
        # A target without native timestamps can repeat a stale counter with
        # a new scrape timestamp. Do not turn that into an apparent idle period.
        if any(
            b <= a for points in (self.source, self.process) for (_, a), (_, b) in pairwise(points)
        ):
            raise ValueError("stalled_cpu_source")
        # Two independent scrape jobs can observe different edges. Compare
        # only overlapping spans. Inner process samples are a lower bound,
        # outer samples an upper bound, allowing small accounting differences.
        begin, finish = self.source[0][0], self.source[-1][0]
        inner = [(t, v) for t, v in self.process if begin <= t <= finish]
        if len(inner) < 2:
            raise ValueError("short_cpu_overlap")
        proc = inner[-1][1] - inner[0][1]
        lo = next(v for t, v in self.source if t >= inner[0][0])
        hi = next(v for t, v in reversed(self.source) if t <= inner[-1][0])
        total = self.source[-1][1] - self.source[0][1]
        if not (hi > lo and (hi - lo) * 0.85 <= proc <= total * 1.15):
            raise ValueError("process_cpu_disagreement")
        # A plateau lasting longer than a complete scrape gap must also
        # appear in the timestamped stream. Fast updates need not line up.
        overlap = [v for t, v in self.scrapes if begin <= t <= finish]
        if len(overlap) < 2 or overlap[-1] <= overlap[0]:
            raise ValueError("stalled_cpu_scrapes")
        source_values = {v for _, v in self.source}
        shared = ((t, v) for t, v in self.scrapes if begin <= t <= finish)
        for value, group in groupby(shared, key=lambda pt: pt[1]):
            times = [t for t, _ in group]
            if times[-1] - times[0] > 7500 and value not in source_values:
                raise ValueError("cpu_counter_disagreement")
        for t, value in self.scrapes:
            # A scrape may still observe a value from the previous update.
            if t < begin or t > finish:
                continue
            lower = [v for ts, v in self.source if ts <= t - 5000]
            upper = [v for ts, v in self.source if ts >= t + 5000]
            if (lower and value < lower[-1]) or (upper and value > upper[0]):
                raise ValueError("cpu_counter_disagreement")
        rates = [(b - a) * 1_000_000 / (t1 - t0) for (t0, a), (t1, b) in pairwise(self.source)]
        if any(not math.isfinite(v) or v <= 0 for v in rates):
            raise ValueError("invalid_cpu_rate")
        return rates

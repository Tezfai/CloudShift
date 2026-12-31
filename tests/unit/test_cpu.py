"""Counter refresh, scrape coverage and process time are distinct signals."""

from datetime import timedelta

import pytest
from tests.planning_data import example

from cloudshift import study
from cloudshift.cpu import CpuEvidence
from cloudshift.planner import analyze


def sample(seconds: int = 120) -> CpuEvidence:
    return CpuEvidence(
        source=tuple((3000 + 15000 * j, 1.0 + 1.5 * j) for j in range(seconds // 15)),
        scrapes=tuple((4000 + 5000 * j, 1.0 + 1.5 * (j // 3)) for j in range(seconds // 5)),
        process=tuple((1000 + 5000 * j, 2.0 + 0.5 * j) for j in range(seconds // 5)),
    )


@pytest.mark.parametrize("seconds", [120, 300])
def test_rates_follow_source_refreshes_and_actual_elapsed_time(seconds: int) -> None:
    series = sample(seconds)
    assert series.rates(seconds) == [100.0] * (seconds // 15 - 1)
    changed = (series.source[0], (19000, 2.5), *series.source[2:])
    rates = series.model_copy(update={"source": changed}).rates(seconds)
    assert rates[0] == pytest.approx(1500 / 16)
    assert rates[1] == pytest.approx(1500 / 14)


def test_stable_counter_plateaus_must_match_but_fast_updates_can_interleave() -> None:
    series = sample()
    shifted = series.model_copy(
        update={"scrapes": tuple((t, v + 0.125) for t, v in series.scrapes)}
    )
    with pytest.raises(ValueError, match="cpu_counter_disagreement"):
        shifted.rates(120)
    fast = series.model_copy(
        update={
            "source": tuple((3000 + 5000 * j, 1.0 + 0.5 * j) for j in range(24)),
            "scrapes": tuple((4000 + 5000 * j, 1.1 + 0.5 * j) for j in range(24)),
        }
    )
    assert fast.rates(120) == [100.0] * 23


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("stale", "invalid_cpu_counter"),
        ("thin", "invalid_cpu_counter"),
        ("missing", "invalid_cpu_counter"),
        ("reset", "invalid_cpu_counter"),
        ("duplicate", "invalid_cpu_counter"),
        ("missed_scrape", "invalid_cpu_counter"),
        ("frozen", "stalled_cpu_source"),
        ("zero_process", "stalled_cpu_source"),
        ("too_high", "process_cpu_disagreement"),
        ("too_low", "process_cpu_disagreement"),
        ("flat", "stalled_cpu_scrapes"),
        ("skew", "cpu_counter_disagreement"),
    ],
)
def test_bad_cpu_streams_never_get_resampled(case: str, reason: str) -> None:
    series = sample()
    src = series.source
    if case == "stale":
        series = series.model_copy(update={"source": src[:-1]})
    elif case == "thin":
        series = series.model_copy(update={"source": src[::2]})
    elif case == "missing":
        series = series.model_copy(update={"source": src[:3] + src[4:]})
    elif case == "reset":
        series = series.model_copy(update={"source": (*src[:-1], (src[-1][0], 0.0))})
    elif case == "duplicate":
        series = series.model_copy(update={"source": (*src, src[-1])})
    elif case == "missed_scrape":
        series = series.model_copy(update={"scrapes": series.scrapes[1:]})
    elif case == "frozen":
        series = series.model_copy(update={"source": tuple((t, 1.0) for t, _ in src)})
    elif case in ("too_high", "too_low", "zero_process"):
        scale = {"too_high": 2.0, "too_low": 0.5, "zero_process": 0.0}[case]
        series = series.model_copy(
            update={"process": tuple((t, v * scale) for t, v in series.process)}
        )
    else:
        series = series.model_copy(
            update={
                "scrapes": tuple(
                    (t, 1.0 if case == "flat" else v + 50.0) for t, v in series.scrapes
                )
            }
        )
    with pytest.raises(ValueError, match=reason):
        series.rates(120)


@pytest.mark.parametrize(
    "case", ["complete", "offset", "count", "rate", "removed", "changed", "reset"]
)
def test_real_collector_with_mock_prometheus_records_and_rechecks_sources(case: str) -> None:
    scan, item, data = example(source_cpu=True, reset=case == "reset")
    data.traffic.profile = study.PROFILE
    obs = data.observation
    if case == "reset":
        assert "cpu:counter_reset" in obs.issues and obs.usage is None
    else:
        assert obs.usable and obs.usage and obs.usage.cpu_evidence
        assert obs.coverage["cpu_source"].sample_count == 8
        assert obs.coverage["cpu"].sample_count == 24
        assert obs.usage.cpu_millicores == [100.0] * 7
        assert "cloudshift_source_cpu_seconds_total" in obs.measurements["cpu_usage"].query
        if case == "offset":
            last = obs.coverage["process_cpu"].last_sample_at
            assert last
            obs.coverage["process_cpu"].last_sample_at = last + timedelta(milliseconds=1)
        if case == "count":
            obs.coverage["cpu_source"].sample_count += 1
        if case == "rate":
            obs.usage.cpu_millicores[-1] = 300.0
        if case == "removed":
            obs.usage.cpu_evidence = None
        if case == "changed":
            obs.usage.cpu_evidence = sample()
    verdict = analyze(item, data, "bursty", scan.collected_at)
    if case == "complete":
        assert verdict.status == "proposed" and verdict.candidate
        assert verdict.candidate.proposed.cpu_millicores >= 350
    else:
        assert verdict.candidate is None

"""Replay validation and request pacing tests. No cluster or network required."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from scripts import experiment, k6
from tests.trial_data import PROTOCOL, protocol_v6, trials

from cloudshift import study
from cloudshift.experiments import Protocol, Trial, evaluate, paired


@pytest.mark.parametrize(
    ("candidate", "expected"),
    [(3.449999, "accepted"), (3.45, "accepted"), (3.450001, "rejected")],
)
def test_inclusive_latency_ceiling(candidate: float, expected: str) -> None:
    setup, rows = trials()
    for i, t in enumerate(rows):
        latency = candidate if t.arm == "candidate" else 3.0
        rows[i] = t.model_copy(
            update={"load": t.load.model_copy(update={"latencies_ms": (latency,) * 2400})}
        )
    result = evaluate(setup, rows)
    assert result.status == expected
    if candidate == 3.45:
        for ci in (result.p95_regression, result.p99_regression):
            assert ci and ci.lower95_pct == ci.upper95_pct == 15
        assert paired([3, 6, 9, 12, 15], [3.45, 6.9, 10.35, 13.8, 17.25]).sd_pct == 0


@pytest.mark.parametrize("version", ["invoice-paired-v4", "invoice-paired-v5-windows"])
@pytest.mark.parametrize("case", ["low", "high", "blank_uid", "bad_uid", "nil_uid", "version"])
def test_missing_identity_or_contradictory_cpu_is_invalid(version: str, case: str) -> None:
    setup, _ = trials()
    protocol = PROTOCOL.model_copy(update={"version": version})
    setup, rows = trials(setup.model_copy(update={"protocol": protocol}))
    assert evaluate(setup, rows).status == "accepted"
    obs = rows[0].observation
    assert obs.usage
    if case == "low":
        obs.measurements["cpu_usage"].value = 0.001
    if case == "high":
        obs.usage.cpu_millicores = [0.0] * 56 + [100.0] * 3
    if case == "blank_uid":
        obs.workload.workload_uid = ""
    if case == "bad_uid":
        obs.workload.workload_uid = "not-a-uid"
    if case == "nil_uid":
        obs.workload.workload_uid = "00000000-0000-0000-0000-000000000000"
    if case == "version":
        obs.workload.manifest_resource_version = "  "
    assert evaluate(setup, rows).status == "invalid"


@pytest.mark.parametrize("case", ["missing", "edge", "gap", "short", "mean", "wrong_end", "jitter"])
def test_cpu_scrape_timing_is_checked_on_replay(case: str) -> None:
    setup, rows = trials()
    obs = rows[0].observation
    assert obs.usage and obs.usage.cpu_scrape_offsets_ms
    offsets = obs.usage.cpu_scrape_offsets_ms
    if case == "edge":
        offsets[0] = 0
    if case == "gap":
        offsets[1] = offsets[0] + 2499
    if case == "short":
        offsets.pop(3)
    if case == "mean":
        # Plausible without timestamps, impossible over this measured span.
        obs.measurements["cpu_usage"].value = 0.075
    if case == "missing":
        obs.usage.cpu_scrape_offsets_ms = None
    if case == "wrong_end":
        obs.coverage["cpu"].last_sample_at = obs.window_end - timedelta(seconds=3)
    if case == "jitter":
        offsets[1] += 2000
        obs.usage.cpu_millicores[:2] = [110.0, 90.0]
    replay = [Trial.model_validate_json(t.model_dump_json()) for t in rows]
    result = evaluate(setup, replay)
    if case == "jitter":
        assert result.status == "accepted"
    else:
        assert result.reasons == ("invalid_telemetry",)


@pytest.mark.parametrize(
    "case",
    ["missing", "warmup", "burst", "shift", "phase", "before", "late", "boundary", "end", "valid"],
)
def test_slot_order_and_both_phase_boundaries_survive_replay(case: str) -> None:
    setup, rows = trials()
    t = rows[0]
    starts = list(t.load.start_offsets_ms)
    finishes = list(t.load.finish_offsets_ms)
    if case == "missing":
        starts.pop()
    if case == "warmup":
        starts[:960] = [0] * 960
    if case == "burst":
        starts[960:968] = [120500] * 8
        finishes[960:968] = [120510] * 8
    if case == "shift":
        starts = [s + 650 for s in starts]
        finishes = [s + 650 for s in finishes]
    if case == "phase":
        finishes[959] = 120000
    if case == "before":
        starts[960] -= 1
    if case == "late":
        starts[960] += 63
        finishes[960] += 63
    if case == "boundary":
        finishes[4] = starts[4] - 1
    if case == "end":
        finishes[-1] = 420000
    if case == "valid":
        starts[2] += 62
        finishes[2] += 62
        finishes[4] += 200  # completion order is independent of arrival order
    data = t.model_dump()
    data["load"].update(start_offsets_ms=starts, finish_offsets_ms=finishes)
    rows[0] = Trial.model_validate(data)
    result = evaluate(setup, rows)
    if case == "valid":
        assert result.status == "accepted"
    else:
        assert result.reasons == (
            {
                "missing": "incomplete_load_timing",
                "warmup": "early_load_slot",
                "burst": "late_load_slot",
                "shift": "late_load_slot",
                "phase": "load_phase_overrun",
                "before": "early_load_slot",
                "late": "late_load_slot",
                "boundary": "reversed_load_timing",
                "end": "load_phase_overrun",
            }[case],
        )


def test_recorded_numbers_and_flags_are_not_interchangeable() -> None:
    setup, _ = trials()
    _, rows = trials(setup.model_copy(update={"protocol": protocol_v6()}))
    record = rows[0].model_dump(mode="json")
    assert Trial.model_validate(record) == rows[0]
    cpu = record["observation"]["usage"]["cpu_evidence"]
    source = cpu["source"]
    for section, field, value in (
        (record["load"], "errors", False),
        (record["load"], "dropped", "0"),
        (record["load"], "latencies_ms", [True] * 2400),
        (record["host"], "healthy", "yes"),
        (record["host"], "cpu_fraction", False),
        (record["linux_samples"][0], "memory_fraction", False),
        (record["observation"]["measurements"]["oom_events"], "value", False),
        (cpu, "source", [[source[0][0], True], *source[1:]]),
        (record, "unschedulable", 0),
    ):
        original = section[field]
        section[field] = value
        with pytest.raises(ValidationError):
            Trial.model_validate(record)
        with pytest.raises(ValidationError):
            Trial.model_validate_json(json.dumps(record))
        section[field] = original


def test_v6_parser_checks_raw_warmup_and_measured_durations(tmp_path: Path) -> None:
    p = protocol_v6().model_copy(update={"mode": "smoke", "design": None})
    base = 1_800_000_000
    origin = datetime.fromtimestamp(base, UTC)
    path = tmp_path / "points.k6.ndjson"

    def point(slot: int, duration: object = 2.5) -> str:
        t = study.scheduled_ms(slot)
        return json.dumps(
            {
                "type": "Point",
                "metric": "invoice_client_ms",
                "data": {
                    "metadata": {"slot": str(slot), "start_ms": str(t)},
                    "tags": {
                        "phase": "warmup" if slot < p.warmup * p.rate else "measure",
                        "ok": "yes",
                    },
                    "time": (origin + timedelta(milliseconds=t + 3)).isoformat(),
                    "value": duration,
                },
            }
        )

    records = [point(i) for i in range((p.warmup + p.seconds) * p.rate)]
    path.write_text("\n".join(reversed(records)))
    load = k6.parse(path, base, p)
    assert len(load.latencies_ms) == 960 and load.finish_offsets_ms[560:562] == (80003, 80003)
    for index, value in ((13, 15), (100, True), (133, None), (480, 0), (560, -2), (560, 9)):
        bad = records.copy()
        bad[index] = point(index, value)
        path.write_text("\n".join(bad))
        with pytest.raises(k6.LoadFailure, match="load_duration"):
            k6.parse(path, base, p)
    for count in (-1, True, 0.1):
        bad_drop = json.dumps(
            {"type": "Point", "metric": "dropped_iterations", "data": {"value": count}}
        )
        path.write_text(bad_drop)
        with pytest.raises(k6.LoadFailure, match="invalid_drop_count"):
            k6.parse(path, base, p)
    path.write_text('{"type":"Point","type":"Metric"}')
    with pytest.raises(k6.LoadFailure, match="invalid_load_record"):
        k6.parse(path, base, p)


def test_parser_checks_actual_launch_metadata_even_when_completion_counts_match(
    tmp_path: Path,
) -> None:
    p = Protocol(mode="smoke", script_sha256=PROTOCOL.script_sha256)
    path = tmp_path / "samples.ndjson"

    def point(slot: int, offset: int, phase: str, *, metadata: bool = True) -> str:
        return json.dumps(
            {
                "type": "Point",
                "metric": "invoice_client_ms",
                "data": {
                    "time": datetime.fromtimestamp(60 + (offset + 6) / 1000, UTC).isoformat(),
                    "tags": {"phase": phase, "ok": "yes"},
                    "value": 3.0 if slot == 240 else 2.0,
                    "metadata": {"slot": str(slot), "start_ms": str(offset)} if metadata else {},
                },
            }
        )

    samples = [point(i, i * 125 + 2, "warmup" if i < 240 else "measure") for i in range(1200)]
    path.write_text("\n".join(reversed(samples)), encoding="utf-8")
    loaded = k6.parse(path, 60, p)
    path.write_text("\n".join(samples[:-1]), encoding="utf-8")
    with pytest.raises(k6.TimingFailure) as error:
        k6.parse(path, 60, p)
    result = experiment.aborted(tmp_path, 0, error.value)
    assert result.reasons == ("missing_load_slot",) and result.status == "invalid"
    diagnostic = json.loads((tmp_path / "00.fault.json").read_bytes())
    assert diagnostic["start_offsets_ms"][-1] is None
    assert set(diagnostic) == {"start_offsets_ms", "finish_offsets_ms", "dropped"}
    assert loaded.latencies_ms[:2] == (3, 2)
    assert loaded.start_offsets_ms[240] == 30002
    for bad in (
        samples[0],
        point(1, 0, "warmup"),
        point(1, 125, "warmup", metadata=False),
        point(1, 125, "measure"),
        point(1, 775, "warmup"),
        point(1200, 150000, "measure"),
    ):
        path.write_text("\n".join([samples[0], bad, *samples[2:]]), encoding="utf-8")
        with pytest.raises(k6.LoadFailure):
            k6.parse(path, 60, p)

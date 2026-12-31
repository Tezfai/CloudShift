"""Offline v6 qualification. No Kubernetes, k6, prompts or credentials."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from benchmarks.workloads.invoice.batch_traffic import EXPECTED, arrivals
from benchmarks.workloads.invoice.invoice import calculate_invoice
from scripts import experiment, k6, observe, workstation
from scripts.trial_audit import diagnostics
from tests.trial_data import protocol_v6, trials

from cloudshift import study
from cloudshift.experiments import Protocol, Setup, Trial, evaluate, paired
from cloudshift.safety import Blocked


def fixture(
    *, pilot: bool = False, windows: bool = False, pairs: int = 5
) -> tuple[Setup, list[Trial]]:
    setup, _ = trials()
    protocol = protocol_v6(windows=windows, pairs=pairs)
    if pilot:
        protocol = protocol.model_copy(update={"mode": "calibration", "design": None})
        setup = setup.model_copy(
            update={
                "proposed": None,
                "candidate_id": None,
                "review_id": None,
                "prepared_at": datetime.now(UTC),
            }
        )
    return trials(setup.model_copy(update={"protocol": protocol}))


def test_linux_sensor_and_vm_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    with (
        patch("platform.release", return_value="native"),
        patch("platform.node", return_value="workstation"),
    ):
        assert workstation.system() == "linux"
        assert len(workstation.identity()) == 64 and "workstation" not in workstation.identity()
        with patch.object(
            Path,
            "read_text",
            side_effect=[
                "cpu  20 0 4 72 1 1 1 1 11 4\ncpu0  18 0",
                "MemTotal:  4000 kB\nMemAvailable:  1000 kB\nMemFree:  30 kB",
            ],
        ):
            sample = workstation.read()
            assert (sample.total_ticks, sample.idle_ticks, sample.memory_fraction) == (
                100,
                72,
                0.75,
            )
        with pytest.raises(Blocked, match="linux_counters_unavailable"):
            workstation.linux_reading("cpu 10 2", "MemTotal: 0 kB")
    with (
        patch("platform.release", return_value="5.15-microsoft-standard-WSL2"),
        pytest.raises(Blocked, match="use_windows_host"),
    ):
        workstation.system()


def test_same_planning_and_comparison_arrivals() -> None:
    assert calculate_invoice(32768) == EXPECTED
    assert sum(arrivals(i) for i in range(-80, 1040)) == 1120
    schedule = [i * 125 for i in range(960) for _ in range(arrivals(i))]
    assert schedule == [study.scheduled_ms(i) for i in range(960)]
    assert [schedule.count(t) for t in (0, 125, 20000, 39875, 40000, 60000)] == [1, 0, 2, 2, 1, 1]
    assert f"PROFILE={study.PROFILE}" in k6.arguments(30080, 60, protocol_v6(), "json")


def test_batch_job_uses_the_priced_start_and_allows_the_kubernetes_wait_to_finish() -> None:
    manifest: dict[str, object] = {"spec": {"template": {"spec": {"containers": [{}]}}}}
    proof = {"completed": 1120, "elapsed": 139.9, "end": 730, "profile": study.PROFILE}
    with patch.object(
        observe, "kubectl", side_effect=[json.dumps(manifest), "job/fixture", "", json.dumps(proof)]
    ) as client:
        result = observe.drive("fixture", extended=True, batch_start=600)
    assert result.profile == study.PROFILE
    created = json.loads(client.call_args_list[1].kwargs["stdin"])
    assert created["spec"]["template"]["spec"]["containers"][0]["command"] == [
        "python",
        "-IBu",
        "/app/batch_traffic.py",
        "600",
    ]
    wait = client.call_args_list[2]
    deadline = created["spec"]["activeDeadlineSeconds"]
    assert f"--timeout={deadline}s" in wait.args and wait.kwargs["timeout"] > deadline


def test_precision_uses_worst_tail_and_independent_pairs() -> None:
    quiet = [10.0] * 10
    # Five disjoint changes +10,-10,+10,-10,0 pp. Sample SD is 10 pp.
    variable = [11.0, 10.0, 10.0, 9.0, 11.0, 10.0, 10.0, 9.0, 10.0, 10.0]
    assert study.changes(variable) == [10, -10, 10, -10, 0]
    peaks = [0.70 + i * 0.015 for i in range(10)]
    plan = study.precision(quiet, variable, peaks)
    assert plan.p95_sd_pp == 0 and plan.p99_sd_pp == 10 and plan.required_pairs == 10
    assert plan.half_width_pp == pytest.approx(7.15357, abs=0.0001)
    assert plan.projected_memory_fraction == pytest.approx(0.985)
    assert study.precision(quiet, quiet, peaks[::-1]).projected_memory_fraction == max(peaks)
    noisy = study.precision(
        [12.0, 10.0, 10.0, 8.0, 12.0, 10.0, 10.0, 8.0, 10.0, 10.0], quiet, peaks
    )
    assert noisy.required_pairs is None and noisy.half_width_pp is None
    with pytest.raises(ValueError, match="incomplete_calibration"):
        study.precision(quiet[:-1], quiet, peaks)
    with pytest.raises(ValueError, match="unsupported_pair_count"):
        study.critical(13)


@pytest.mark.parametrize("pairs", [5, 6, 7, 8, 9, 10, 11, 12])
def test_pair_specific_df_and_order(pairs: int) -> None:
    protocol = protocol_v6(pairs=pairs)
    assert protocol.lease_minutes == 24 * pairs
    assert len(protocol.order) == 2 * pairs
    for i in range(pairs):
        assert protocol.order[2 * i : 2 * i + 2] == (
            ("baseline", "candidate") if i % 2 else ("candidate", "baseline")
        )
    assert paired([3.0] * pairs, [3.45] * pairs).upper95_pct == 15
    result = paired([10.0] * pairs, [11.0, 9.0] + [10.0] * (pairs - 2))
    assert result.pairs == pairs
    assert result.upper95_pct == pytest.approx(
        float(study.critical(pairs)) * (200 / (pairs * (pairs - 1))) ** 0.5
    )


@pytest.mark.parametrize(("windows", "pairs"), [(True, 5), (False, 12)])
def test_no_missing_windows_or_unreviewed_extensions(windows: bool, pairs: int) -> None:
    setup, rows = fixture(windows=windows, pairs=pairs)
    result = evaluate(setup, rows)
    assert (
        result.status == "accepted"
        and result.p95_regression
        and result.p95_regression.pairs == pairs
    )
    assert result.candidate_slo_fraction == 1
    assert evaluate(setup, rows[:-1]).status == "invalid"
    assert evaluate(setup, [*rows, rows[0]]).status == "invalid"
    assert result.summaries[0].linux is None if windows else result.summaries[0].windows is None
    assert "distinct CPU intervals" in diagnostics(rows, result)
    assert "Burst p95/p99" in diagnostics(rows, result)
    key = "windows" if windows else "linux"
    wrong = rows[0].model_copy(update={f"{key}_samples": ()})
    assert evaluate(setup, [wrong]).reasons == (f"incomplete_{key}_samples",)
    assert setup.protocol.design
    changed = setup.protocol.design.model_copy(update={"evidence_digest": "f" * 64})
    different = setup.model_copy(
        update={"protocol": setup.protocol.model_copy(update={"design": changed})}
    )
    assert evaluate(different, rows).reasons == ("wrong_experiment",)
    with pytest.raises(ValueError, match="wrong_study_binding"):
        Protocol.model_validate({**setup.protocol.model_dump(), "design": None})
    with pytest.raises(ValueError):
        protocol_v6(pairs=13)


@pytest.mark.parametrize("case", ["burst_zero", "shorter_than_latency", "rounding", "http_failure"])
def test_v6_checks_request_duration_against_the_matching_dispatch(case: str) -> None:
    setup, rows = fixture()
    load = rows[0].load
    finishes = list(load.finish_offsets_ms)
    values = list(load.latencies_ms)
    i = setup.protocol.warmup * setup.protocol.rate + 80
    if case == "burst_zero":
        values = [0.0 if study.is_burst(j) else v for j, v in enumerate(values)]
    elif case == "http_failure":
        values[80] = 0.0
    else:
        finishes[i] -= 1 if case == "rounding" else 2
    rows[0] = rows[0].model_copy(
        update={
            "load": load.model_copy(
                update={
                    "errors": int(case == "http_failure"),
                    "finish_offsets_ms": tuple(finishes),
                    "latencies_ms": tuple(values),
                }
            )
        }
    )
    result = evaluate(setup, rows)
    if case == "rounding":
        assert result.status == "accepted"
    elif case == "http_failure":
        assert result.status == "rejected" and "errors" in result.reasons
    else:
        assert result.status == "invalid" and result.reasons == ("inconsistent_load_duration",)


def test_mixed_timing_and_per_phase_slo() -> None:
    setup, rows = fixture()
    p = setup.protocol
    load = rows[0].load
    times = list(load.start_offsets_ms)
    times[81] += 1
    assert (
        load.model_copy(update={"start_offsets_ms": tuple(times)}).timing_issue(p)
        == "split_load_batch"
    )
    times[81] = times[80] - 1
    times[80] -= 1
    assert (
        load.model_copy(update={"start_offsets_ms": tuple(times)}).timing_issue(p)
        == "early_load_slot"
    )
    # 41 slow steady requests violate that segment's p95 but not its p99 or the pooled p95.
    latencies = (55.0,) * 41 + load.latencies_ms[41:]
    finishes = list(load.finish_offsets_ms)
    for i in range(p.warmup * p.rate, p.warmup * p.rate + 41):
        finishes[i] += 45
    first = rows[0].model_copy(
        update={
            "load": load.model_copy(
                update={"latencies_ms": latencies, "finish_offsets_ms": tuple(finishes)}
            )
        }
    )
    result = evaluate(setup, [first])
    assert result.status == "rejected" and result.reasons == ("steady_p95",)
    first_summary = result.summaries[0]
    assert first_summary.p95_ms == 10
    assert first_summary.steady and first_summary.steady.requests == 800
    assert first_summary.burst and first_summary.burst.requests == 1600


@pytest.mark.parametrize("case", ["memory", "growth", "noisy", "missing", "healthy"])
def test_pilot_cannot_qualify_a_noisy_or_growing_system(case: str) -> None:
    setup, rows = fixture(pilot=True)
    assert setup.protocol.order == ("baseline",) * 10
    if case == "missing":
        assert evaluate(setup, rows[:-1]).status == "invalid"
        return
    if case in ("growth", "noisy"):
        factor = 2 if case == "noisy" else 1
        for i, delta in enumerate([1, 0, 0, -1, 1, 0, 0, -1, 0, 0]):
            load = rows[i].load
            rows[i] = rows[i].model_copy(
                update={
                    "load": load.model_copy(
                        update={
                            "latencies_ms": (10.0 + delta * factor,) * 2400,
                            "finish_offsets_ms": tuple(t + 12 for t in load.start_offsets_ms),
                        }
                    )
                }
            )
    for i, row in enumerate(rows):
        fraction = 0.90 if case == "memory" else 0.70 + i * 0.015
        rows[i] = row.model_copy(
            update={
                "linux_samples": tuple(
                    r.model_copy(update={"memory_fraction": fraction}) for r in row.linux_samples
                )
            }
        )
    result = evaluate(setup, rows)
    if case == "memory":
        assert experiment.stop_after(setup, rows[:1])
        first = evaluate(setup, rows[:1])
        assert first.status == "inconclusive" and first.reasons == ("insufficient_host_reserve",)
        assert first.precision is None
        experiment.display(first)
        return
    assert result.precision and result.allocation_reduction_pct is None
    if case == "healthy":
        assert result.status == "calibrated" and result.precision.required_pairs == 5
    elif case == "noisy":
        assert result.status == "inconclusive" and "insufficient_precision" in result.reasons
    else:
        assert result.status == "inconclusive" and "insufficient_host_reserve" in result.reasons


@pytest.mark.parametrize("pilot", [True, False])
@pytest.mark.parametrize("fault", ["pod", "deployment", "overlap", "order"])
def test_stop_on_the_first_broken_sequence(pilot: bool, fault: str) -> None:
    setup, rows = fixture(pilot=pilot)
    assert not experiment.stop_after(setup, rows[:3])
    if fault == "deployment":
        rows[2].observation.workload.workload_uid = rows[0].observation.workload.workload_uid
    elif fault == "pod":
        rows[2].cost.pod_uid = rows[0].cost.pod_uid
        rows[2].observation.workload.pod_uid = rows[0].observation.workload.pod_uid
    elif fault == "overlap":
        rows[1].observation.window_end = rows[2].load.started - timedelta(seconds=59)
    else:
        rows[2] = rows[2].model_copy(update={"index": 1})
    assert experiment.stop_after(setup, rows[:3])
    result = evaluate(setup, rows[:3])
    assert result.status == "invalid"
    assert result.reasons == (
        {
            "deployment": "reused_deployment",
            "pod": "overlap_or_reused_pod",
            "overlap": "overlap_or_reused_pod",
            "order": "incomplete_or_out_of_order",
        }[fault],
    )


def test_link_to_newest_separate_matching_pilot(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path_factory.mktemp("pilot")
    monkeypatch.setattr(experiment, "ROOT", root)
    pilot, rows = fixture(pilot=True)
    p = pilot.protocol
    assert p.host_digest
    folder = root / pilot.run_id
    folder.mkdir()
    experiment.save(folder / "setup.json", pilot)
    experiment.save(folder / "verdict.json", evaluate(pilot, rows))
    for row in rows:
        experiment.save(folder / f"{row.index:02d}.trial.json", row)
    at = rows[-1].cost.collected_at + timedelta(minutes=1)
    with patch.object(experiment, "datetime") as clock:
        clock.now.return_value = at
        design = experiment.latest_design(p.host_digest, p.script_sha256)
        with pytest.raises(Blocked, match="baseline_calibration_required"):
            experiment.latest_design("9" * 64, p.script_sha256)
        with pytest.raises(Blocked, match="calibration_script_changed"):
            experiment.latest_design(p.host_digest, "f" * 64)
    target = pilot.model_copy(
        update={
            "cluster_id": uuid4(),
            "protocol": p.model_copy(update={"mode": "controlled", "design": design}),
        }
    )
    experiment.verify_design(target, at)
    experiment.verify_design(
        target.model_copy(update={"host_memory_bytes": pilot.host_memory_bytes + 16 * 1024}), at
    )
    for update in (
        {"host_memory_bytes": pilot.host_memory_bytes + 1024**2},
        {"cluster_id": pilot.cluster_id},
        {"image_id": "other"},
        {"host_cpus": 1},
        {"source_digest": "0" * 64},
        {
            "protocol": target.protocol.model_copy(
                update={"design": design.model_copy(update={"pairs": 6})}
            )
        },
    ):
        with pytest.raises(Blocked, match="calibration_environment_changed"):
            experiment.verify_design(target.model_copy(update=update), at)
    for invalid in (datetime.now(UTC), at + timedelta(hours=24)):
        with pytest.raises(Blocked, match="stale_calibration"):
            experiment.verify_design(target, invalid)
    later = pilot.model_copy(update={"prepared_at": at, "cluster_id": uuid4()})
    broken = root / later.run_id
    broken.mkdir()
    experiment.save(broken / "setup.json", later)
    # Simulate a restoration that touches the older, successful pilot last.
    os.utime(broken / "setup.json", (1000000, 1000000))
    with pytest.raises(Blocked, match="incomplete_calibration"):
        experiment.latest_design(p.host_digest, p.script_sha256)
    duplicate = later.model_copy(update={"cluster_id": uuid4()})
    tied = root / duplicate.run_id
    tied.mkdir()
    experiment.save(tied / "setup.json", duplicate)
    with pytest.raises(Blocked, match="ambiguous_calibration_order"):
        experiment.latest_design(p.host_digest, p.script_sha256)
    # Historical replay is bound to the reviewed pilot, even after later attempts.
    experiment.verify_design(target, at)
    (folder / "00.fault.json").touch()
    with pytest.raises(ValueError, match="did not reproduce"):
        experiment.verify_design(target, at)

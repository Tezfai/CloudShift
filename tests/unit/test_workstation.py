"""The Windows host and the Docker VM have separate, replayable evidence."""

import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest
from pydantic import TypeAdapter
from scripts import (
    cluster,
    cost,
    experiment,
    inventory,
    k6_bridge,
    observe,
    plan,
    trial,
    workstation,
)
from tests.trial_data import PROTOCOL, protocol_v6, trials

from cloudshift import evidence, opencost
from cloudshift.experiments import Setup, Trial, evaluate
from cloudshift.safety import Blocked
from cloudshift.workstation import Reading, Usage, usage


@pytest.fixture
def monitored() -> tuple[Setup, list[Trial]]:
    setup, _ = trials()
    protocol = PROTOCOL.model_copy(update={"version": "invoice-paired-v4"})
    return trials(setup.model_copy(update={"protocol": protocol}))


def test_monitored_run_has_its_own_review_and_checks_both_hosts(
    monitored: tuple[Setup, list[Trial]],
) -> None:
    setup, rows = monitored
    v4 = setup.protocol
    v3 = v4.model_copy(update={"version": "invoice-paired-v3"})
    assert v4.fingerprint != v3.fingerprint and v4.order == v3.order
    assert v4.bridge and v4.monitor_windows and not v3.monitor_windows
    assert v4.max_regression_pct == v4.max_baseline_cv_pct == 15
    assert all(len(t.windows_samples) == 61 for t in rows)
    assert not experiment.stop_after(setup, rows[:1])
    result = evaluate(setup, [Trial.model_validate_json(r.model_dump_json()) for r in rows])
    assert result.status == "accepted"
    host = result.summaries[0].windows
    assert host and host.mean_cpu_fraction == host.peak_cpu_fraction == 0.1
    assert host.peak_memory_fraction == 0.4
    rows[0] = rows[0].model_copy(
        update={"host": rows[0].host.model_copy(update={"cpu_fraction": 0.91})}
    )
    assert evaluate(setup, rows).reasons == ("host_pressure",)


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("absent", "incomplete_windows_samples"),
        ("gap", "incomplete_windows_samples"),
        ("late", "incomplete_windows_samples"),
        ("reset", "invalid_windows_counters"),
        ("cpu", "windows_host_pressure"),
        ("ram", "windows_host_pressure"),
    ],
)
def test_unusable_windows_evidence_invalidates_whole_run(
    monitored: tuple[Setup, list[Trial]], case: str, reason: str
) -> None:
    setup, rows = monitored
    readings = list(rows[8].windows_samples)
    if case == "absent":
        readings.clear()
    elif case == "gap":
        readings.pop(20)
    elif case == "late":
        readings[30] = readings[30].model_copy(
            update={"at": readings[30].at + timedelta(seconds=2)}
        )
    elif case == "reset":
        readings[20] = readings[20].model_copy(update={"total_ticks": 0})
    elif case == "cpu":
        # A single 90% interval in an otherwise quiet window.
        for i in range(20, len(readings)):
            readings[i] = readings[i].model_copy(
                update={"idle_ticks": readings[i].idle_ticks - 400}
            )
    else:
        readings[30] = readings[30].model_copy(update={"memory_fraction": 0.95})
    rows[8] = rows[8].model_copy(update={"windows_samples": tuple(readings)})
    assert experiment.stop_after(setup, rows[:9])
    for data in (rows[:9], rows):
        result = evaluate(setup, data)
        assert result.status == "invalid" and result.reasons == (reason,)
        assert result.allocation_reduction_pct is None


def test_legacy_run_cannot_be_relabelled_with_host_samples(
    monitored: tuple[Setup, list[Trial]],
) -> None:
    _, instrumented = monitored
    setup, legacy = trials()
    legacy[0] = legacy[0].model_copy(update={"windows_samples": instrumented[0].windows_samples})
    assert evaluate(setup, legacy).reasons == ("unexpected_windows_samples",)


def test_collection_uses_absolute_times_and_cancels_on_load_error() -> None:
    stop = Mock(spec=Event)
    stop.wait.return_value = False
    with (
        patch.object(time, "time", side_effect=[95, 100.1, 105.2]),
        patch.object(workstation, "read") as read,
    ):
        assert len(workstation.collect(100, 10, stop)) == 3
        assert read.call_count == 3
        assert [c.args[0] for c in stop.wait.call_args_list] == pytest.approx([5, 4.9, 4.8])
    with patch.object(workstation, "read") as read:
        with (
            pytest.raises(RuntimeError, match="load stopped"),
            workstation.monitor(True, int(time.time()) + 600, 300),
        ):
            raise RuntimeError("load stopped")
        with workstation.monitor(False, 0, 300) as samples:
            pass
        assert samples == []
        read.assert_not_called()


def test_monitor_transfers_completed_samples_and_propagates_sensor_failure() -> None:
    sample = Reading(at=datetime.now(UTC), total_ticks=100, idle_ticks=90, memory_fraction=0.25)
    with patch.object(workstation, "collect", return_value=(sample,)):
        with workstation.monitor(True, 0, 300) as samples:
            pass
        assert samples == [sample]
    with (
        patch.object(workstation, "collect", side_effect=Blocked("windows_counters_unavailable")),
        pytest.raises(Blocked, match="windows_counters_unavailable"),
        workstation.monitor(True, 0, 300),
    ):
        pass


@pytest.mark.parametrize("busy", [True, False])
def test_windows_preflight(busy: bool, capsys: pytest.CaptureFixture[str]) -> None:
    samples = tuple(
        Reading(
            at=datetime.fromtimestamp(100 + s, UTC),
            total_ticks=100 * s,
            idle_ticks=70 * s,
            memory_fraction=0.96 if busy else 0.50,
        )
        for s in range(0, 21, 5)
    )
    with (
        patch.object(workstation, "system", return_value="windows"),
        patch.object(time, "time", return_value=100),
        patch.object(workstation, "collect", return_value=samples),
    ):
        if busy:
            with pytest.raises(Blocked, match="windows_host_pressure"):
                workstation.preflight()
        else:
            assert workstation.preflight() == usage(samples, samples[0].at, 20)
            assert "elevated" in capsys.readouterr().out


def test_busy_machine_stops_before_fixture_creation() -> None:
    with (
        patch.object(sys, "argv", ["experiment", "calibrate"]),
        patch.object(sys, "platform", "win32"),
        patch.object(workstation, "preflight", side_effect=Blocked("windows_host_pressure")),
        patch.object(k6_bridge, "build") as build,
        patch.object(observe, "managed_cluster") as create,
        pytest.raises(Blocked, match="windows_host_pressure"),
    ):
        experiment.main()
    build.assert_not_called()
    create.assert_not_called()


@pytest.mark.parametrize("action", ["calibrate", "run", "replay"])
def test_diagnostics_never_select_a_longer_schedule(action: str) -> None:
    with (
        patch.object(sys, "argv", ["experiment", action, "--diagnostic"]),
        patch.object(workstation, "preflight") as check,
        patch.object(observe, "managed_cluster") as create,
        pytest.raises(SystemExit) as exc,
    ):
        experiment.main()
    assert exc.value.code == 2
    check.assert_not_called()
    create.assert_not_called()


@pytest.mark.parametrize(("cpu", "ram"), [(0.3, 0.95), (0.9, 0.5), (0.3, 0.949)])
def test_diagnostic_smoke_keeps_hard_stops(cpu: float, ram: float) -> None:
    sample = Usage(mean_cpu_fraction=0.1, peak_cpu_fraction=cpu, peak_memory_fraction=ram)
    with (
        patch.object(workstation, "system", return_value="windows"),
        patch.object(workstation, "_sample_host", return_value=sample),
    ):
        for after in (False, True):
            with pytest.raises(Blocked):
                workstation.preflight(after_setup=after)
            if ram < 0.95 and cpu < 0.90:
                assert workstation.preflight(after_setup=after, diagnostic_smoke=True) == sample
            else:
                with pytest.raises(Blocked, match="windows_host_pressure"):
                    workstation.preflight(after_setup=after, diagnostic_smoke=True)


@pytest.mark.parametrize(
    ("initial", "loaded", "expected"),
    [
        (0.8, 0.899, "smoke"),
        (0.9, 0.8, "inconclusive"),
        (0.8, 0.94, "inconclusive"),
        (0.8, 0.95, "invalid"),
    ],
)
def test_smoke_readiness_survives_replay(initial: float, loaded: float, expected: str) -> None:
    base, _ = trials()
    protocol = protocol_v6(windows=True).model_copy(update={"mode": "smoke", "design": None})
    checks = tuple(
        Usage(mean_cpu_fraction=0.1, peak_cpu_fraction=0.2, peak_memory_fraction=peak)
        for peak in (initial, loaded)
    )
    setup = base.model_copy(
        update={
            "protocol": protocol,
            "smoke_checks": checks,
            "candidate_id": None,
            "proposed": None,
            "review_id": None,
        }
    )
    recovered = Setup.model_validate_json(setup.model_dump_json())
    assert recovered.run_id != setup.model_copy(update={"smoke_checks": None}).run_id
    _, rows = trials(recovered)
    assert len(rows) == 1 and rows[0].arm == "baseline"
    result = evaluate(recovered, rows)
    assert result.status == expected
    if expected == "inconclusive":
        assert result.reasons == ("insufficient_host_reserve",) and result.summaries
    mixed = recovered.model_copy(update={"protocol": protocol_v6()})
    with pytest.raises(ValueError, match="unexpected_smoke_checks"):
        Setup.model_validate_json(mixed.model_dump_json())
    assert evaluate(mixed, rows).status == "invalid"


@pytest.mark.parametrize("case", ["healthy", "midpoint", "missing"])
def test_planning_window_keeps_each_reading_before_review(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workstation, "system", lambda: "windows")
    start = 12000
    recorded = tuple(
        Reading(
            at=datetime.fromtimestamp(start + s, UTC),
            total_ticks=s * 100,
            idle_ticks=s * 90,
            memory_fraction=0.95 if case == "midpoint" and s == 60 else 0.8,
        )
        for s in range(0, 121, 5)
        if case != "missing" or s != 60
    )
    path = tmp_path / "plans" / "scan.host.json"
    if case == "healthy":
        workstation.check_planning_window(recorded, start, 120, path)
    elif case == "midpoint":
        with pytest.raises(Blocked, match="windows_host_pressure"):
            workstation.check_planning_window(recorded, start, 120, path)
    else:
        with pytest.raises(ValueError, match="incomplete_windows_samples"):
            workstation.check_planning_window(recorded, start, 120, path)
    assert TypeAdapter(tuple[Reading, ...]).validate_json(path.read_bytes()) == recorded
    with pytest.raises(FileExistsError):
        workstation.check_planning_window(recorded, start, 120, path)


def test_busy_planning_workload_never_opens_review() -> None:
    p = protocol_v6(windows=True)
    with (
        patch.object(experiment, "ReviewSettings"),
        patch.object(experiment, "InventorySettings"),
        patch.object(plan, "measure", side_effect=Blocked("windows_host_pressure")) as read,
        patch.object(experiment, "ReviewSession") as review,
        patch.object(trial, "deployed") as deploy,
        pytest.raises(Blocked, match="windows_host_pressure"),
    ):
        experiment.controlled("fixture", Mock(), Path("unused"), p)
    assert read.call_args.kwargs["monitor_host"] is True
    assert read.call_args.kwargs["batch"] is True
    review.assert_not_called()
    deploy.assert_not_called()


def test_planning_host_samples_cover_the_exact_priced_window(tmp_path: Path) -> None:
    before = Mock(id="initial")
    after = Mock(id="final")
    samples = [Mock()]
    with (
        patch.object(cluster, "ROOT", tmp_path),
        patch.object(time, "time", return_value=601),
        patch.object(time, "sleep"),
        patch.object(cost, "wait_for_prices"),
        patch.object(inventory, "collect", side_effect=[before, after]),
        patch.object(plan, "invoice"),
        patch.object(observe, "identity"),
        patch.object(plan, "worker"),
        patch.object(workstation, "monitor") as monitor,
        patch.object(observe, "drive"),
        patch.object(evidence, "collect") as observe_window,
        patch.object(cost, "api_snapshot"),
        patch.object(
            workstation, "check_planning_window", side_effect=Blocked("windows_host_pressure")
        ) as check,
        pytest.raises(Blocked, match="windows_host_pressure"),
    ):
        monitor.return_value.__enter__.return_value = samples
        plan.collect("fixture", Mock(), Mock(), monitor_host=True)
    monitor.assert_called_once_with(True, 660, opencost.SECONDS)
    assert observe_window.call_args.args[2] == 660 + opencost.SECONDS
    check.assert_called_once_with(
        tuple(samples), 660, opencost.SECONDS, tmp_path / ".local" / "plans" / "final.host.json"
    )


@pytest.mark.parametrize(("last", "calls"), [(0.89, 2), (0.92, 9), (0.95, 9)])
def test_windows_post_setup_wait_is_bounded_and_keeps_original_limit(
    last: float, calls: int
) -> None:
    hot = Usage(mean_cpu_fraction=0.1, peak_cpu_fraction=0.2, peak_memory_fraction=0.97)
    steady = hot.model_copy(update={"peak_memory_fraction": last})
    with (
        patch.object(workstation, "system", return_value="windows"),
        patch.object(workstation, "_sample_host", side_effect=[hot, *([steady] * 8)]) as sample,
    ):
        if last >= 0.90:
            with pytest.raises(
                Blocked,
                match="windows_host_pressure" if last >= 0.95 else "insufficient_host_reserve",
            ):
                workstation.preflight(after_setup=True)
        else:
            assert workstation.preflight(after_setup=True) == steady
        assert sample.call_count == calls

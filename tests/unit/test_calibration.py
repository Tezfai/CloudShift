"""Synthetic stability checks and mocked local Docker controls."""

import subprocess
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import patch

import pytest
from scripts import cluster, experiment, k6, k6_bridge, policy
from tests.trial_data import PROTOCOL, protocol_v6, trials

from cloudshift.experiments import Protocol, Setup, Trial, baseline_cv, evaluate
from cloudshift.safety import Blocked

NAME = "cloudshift-0123456789ab"
ADDRESS = "172.18.0.3"
BRIDGE = Protocol(
    version="invoice-paired-v5-bridge", mode="calibration", script_sha256=policy.sha(k6.SCRIPT)
)


@pytest.fixture
def calibration() -> tuple[Setup, list[Trial]]:
    setup, _ = trials()
    setup = setup.model_copy(
        update={"protocol": BRIDGE, "proposed": None, "candidate_id": None, "review_id": None}
    )
    return trials(setup)


def test_calibration_replays_only_as_baseline(
    calibration: tuple[Setup, list[Trial]],
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup, rows = calibration
    assert BRIDGE.order == ("baseline",) * 5
    assert (BRIDGE.warmup, BRIDGE.seconds, BRIDGE.cooldown) == (120, 300, 60)
    controlled = BRIDGE.model_copy(update={"mode": "controlled"})
    assert controlled.order == PROTOCOL.order
    assert controlled.fingerprint != BRIDGE.fingerprint
    assert (
        controlled.fingerprint
        != controlled.model_copy(update={"version": "invoice-paired-v2"}).fingerprint
    )
    verdict = evaluate(setup, rows)
    assert verdict.status == "calibrated"
    assert baseline_cv(list(verdict.summaries)) == {"p95": 0.0, "p99": 0.0}
    assert verdict.candidate_slo_fraction is None and verdict.allocation_reduction_pct is None
    assert verdict.p95_regression is None and verdict.p99_regression is None
    assert verdict.billed_savings is None and verdict.feasible_node_reduction is None
    root = tmp_path_factory.mktemp("cal")
    monkeypatch.setattr(experiment, "ROOT", root)
    folder = root / setup.run_id
    folder.mkdir()
    experiment.save(folder / "setup.json", setup)
    experiment.save(folder / "verdict.json", verdict)
    for row in rows:
        experiment.save(folder / f"{row.index:02d}.trial.json", row)
    assert experiment.replay(setup.run_id) == verdict


def test_noisy_tail_blocks_calibration_and_the_same_controlled_schedule(
    calibration: tuple[Setup, list[Trial]],
) -> None:
    setup, rows = calibration
    tail = (10.0,) * 2300 + (20.0,) * 100
    rows[0] = rows[0].model_copy(
        update={"load": rows[0].load.model_copy(update={"latencies_ms": tail})}
    )
    result = evaluate(setup, rows)
    assert result.status == "inconclusive" and result.reasons == ("p99_noisy_baseline",)
    assert baseline_cv(list(result.summaries))["p99"] == pytest.approx(37.2678, abs=0.0001)
    full, _ = trials()
    full, pairs = trials(
        full.model_copy(update={"protocol": BRIDGE.model_copy(update={"mode": "controlled"})})
    )
    pairs[1] = pairs[1].model_copy(
        update={"load": pairs[1].load.model_copy(update={"latencies_ms": tail})}
    )
    verdict = evaluate(full, pairs)
    assert verdict.status == "inconclusive" and "p99_noisy_baseline" in verdict.reasons


@pytest.mark.parametrize(
    "case", ["proposal", "candidate", "partial", "reused", "deployment", "failed", "v2"]
)
def test_invalid_calibration(calibration: tuple[Setup, list[Trial]], case: str) -> None:
    setup, rows = calibration
    if case == "proposal":
        setup = setup.model_copy(update={"review_id": "f" * 64})
    if case == "candidate":
        rows[0] = rows[0].model_copy(update={"arm": "candidate"})
    if case == "partial":
        rows.pop()
    if case == "reused":
        rows[-1].cost.pod_uid = rows[0].cost.pod_uid
    if case == "deployment":
        rows[-1].observation.workload.workload_uid = rows[0].observation.workload.workload_uid
    if case == "failed":
        rows[0] = rows[0].model_copy(update={"load": rows[0].load.model_copy(update={"errors": 1})})
    if case == "v2":
        setup = setup.model_copy(
            update={"protocol": BRIDGE.model_copy(update={"version": "invoice-paired-v2"})}
        )
    assert evaluate(setup, rows).status == "invalid"


def test_display_keeps_json_separate_and_ignores_incomplete_schedules(
    calibration: tuple[Setup, list[Trial]], capsys: pytest.CaptureFixture[str]
) -> None:
    setup, rows = calibration
    verdict = evaluate(setup, rows)
    experiment.display(verdict)
    output = capsys.readouterr()
    assert output.out.strip() == verdict.model_dump_json(indent=2)
    assert "p95 0.00%, p99 0.00%" in output.err
    setup, rows = trials()
    rows[0] = rows[0].model_copy(
        update={"load": rows[0].load.model_copy(update={"latencies_ms": (11.0,) * 2400})}
    )
    experiment.display(evaluate(setup, rows))
    assert "p95 0.00%, p99 0.00%" in capsys.readouterr().err
    experiment.display(evaluate(setup, rows[:5]))
    assert not capsys.readouterr().err


@pytest.mark.parametrize("address", [ADDRESS, "127.0.0.1", "192.0.2.1", "172.18.0.2"])
def test_only_active_kind_worker_is_addressable(address: str) -> None:
    with (
        patch.object(cluster, "active_cluster", return_value=NAME),
        patch.object(cluster, "run", return_value=address) as inspect,
        patch.object(
            cluster, "kubectl", return_value=ADDRESS if address.endswith(".2") else address
        ),
    ):
        with pytest.raises(Blocked, match="wrong_target"):
            k6_bridge.worker_address(NAME + "a")
        inspect.assert_not_called()
        if address == ADDRESS:
            assert k6_bridge.worker_address(NAME) == IPv4Address(ADDRESS)
        else:
            with pytest.raises(Blocked, match="invalid_trial_worker"):
                k6_bridge.worker_address(NAME)
        assert inspect.call_args.args[-1] == NAME + "-worker"


@pytest.mark.parametrize("case", ["late", "error", "moved", "timeout"])
def test_restricted_runner_is_removed_even_on_failure(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".local").mkdir()
    monkeypatch.setattr(cluster, "ROOT", tmp_path)
    p = protocol_v6().model_copy(update={"script_sha256": BRIDGE.script_sha256})
    runner = k6_bridge.Runner("sha256:" + "a" * 64, p.script_sha256)
    identifier = "b" * 64
    with (
        patch.object(cluster, "run", return_value=identifier) as docker,
        patch.object(
            k6_bridge,
            "worker_address",
            side_effect=[IPv4Address(ADDRESS), IPv4Address("172.18.0.8")],
        ),
        patch("scripts.k6_bridge.time.time", return_value=100 if case == "late" else 99),
        patch("scripts.k6_bridge.subprocess.run") as start,
    ):
        start.return_value = subprocess.CompletedProcess([], 0 if case == "moved" else 1)
        if case == "timeout":
            start.side_effect = subprocess.TimeoutExpired(["docker"], 500)
        with pytest.raises((k6.LoadFailure, subprocess.TimeoutExpired)):
            k6_bridge.run(runner, NAME, 100, p)
        create, remove = docker.call_args_list
        assert create.args[:2] == ("docker", "create")
        assert {
            "--read-only",
            "--cap-drop=ALL",
            "--network=kind",
            "PROFILE=invoice-32768-fan-in-v1",
            "--no-usage-report",
            "--summary-mode=disabled",
            f"invoice-worker:{ADDRESS}",
            runner.image,
        } <= set(create.args)
        assert not {"--mount", "--privileged", "-v", "-p"} & set(create.args)
        assert start.call_count == int(case != "late")
        assert remove.args == ("docker", "rm", "--force", identifier)
        assert not list((tmp_path / ".local").iterdir())


def test_runner_cannot_switch_to_a_different_path_or_script(tmp_path: Path) -> None:
    with patch.object(cluster, "run") as docker:
        with pytest.raises(k6.LoadFailure, match="wrong_load_path"):
            k6.run(tmp_path / "host", 30080, 100, BRIDGE)
        runner = k6_bridge.Runner("sha256:" + "a" * 64, "f" * 64)
        with pytest.raises(k6.LoadFailure, match="load_inputs_changed"):
            k6_bridge.run(runner, NAME, 100, BRIDGE)
        docker.assert_not_called()

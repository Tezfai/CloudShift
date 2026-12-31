"""Injected startup and workload failures. No real infrastructure or grants."""

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from scripts import cluster, experiment, observe, trial
from tests.safety_data import fixture_gate
from tests.trial_data import PROTOCOL, trials

from cloudshift.opencost import AllocationIssue, IncompleteAllocation
from cloudshift.safety import Blocked, Scope
from cloudshift.services import QueryError


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (IncompleteAllocation("private input"), "incomplete_allocation"),
        (IncompleteAllocation("private input", AllocationIssue.PRICING), "allocation_pricing"),
        (QueryError("private input"), "monitoring_query_failed"),
        (subprocess.TimeoutExpired(["kubectl", "private input"], 20), "kubectl_timeout"),
        (subprocess.CalledProcessError(1, ["docker", "private input"]), "docker_failed"),
        (subprocess.CalledProcessError(2, ["private input"]), "command_failed"),
        (KeyError("private input"), "missing_field"),
        (ValueError("private input"), "invalid_data"),
        (OSError("private input"), "io_error"),
        (KeyboardInterrupt(), "interrupted"),
        (RuntimeError("private input"), "trial_failed"),
    ],
)
def test_abort_records_only_the_failure_category(
    tmp_path: Path, exc: BaseException, reason: str
) -> None:
    outcome = experiment.aborted(tmp_path, 0, exc)
    assert outcome.status == "invalid" and outcome.reasons == (reason,)
    assert "private input" not in (tmp_path / "aborted.json").read_text()


@pytest.mark.parametrize("metric", ["cpu_request", "private input", None])
def test_cost_failure_keeps_counters_without_inventing_a_completed_arm(
    tmp_path: Path, metric: str | None
) -> None:
    _, rows = trials()
    row = rows[0]
    problem = IncompleteAllocation(
        "private input", AllocationIssue.COVERAGE, metric=metric, sample_count=59
    )
    with (
        patch("cloudshift.opencost.priced_window", side_effect=problem),
        pytest.raises(trial.CostFailure) as error,
    ):
        trial.trial_cost(Mock(), Mock(), row.cost.target, 300, row.observation, row.load, [])
    outcome = experiment.aborted(tmp_path, 0, error.value)
    assert outcome.reasons == ("allocation_metric_coverage",)
    assert outcome.status == "invalid" and outcome.allocation_reduction_pct is None
    fault = (tmp_path / "00.fault.json").read_bytes()
    assert b"private input" not in fault
    saved = trial.CostFault.model_validate_json(fault)
    assert saved.metric == ("cpu_request" if metric == "cpu_request" else None)
    assert saved.sample_count == 59 and saved.expected_samples == 60
    assert saved.measured == 2400 and saved.errors == saved.dropped == 0
    assert saved.window_end == row.observation.window_end
    assert not list(tmp_path.glob("*.trial.json"))


@pytest.mark.parametrize("case", ["report", "print", "remove", "replaced", "ok"])
def test_cluster_startup_owns_teardown_until_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    marker = tmp_path / "active"
    name = "cloudshift-aaaaaaaaaaaa"
    other = "cloudshift-bbbbbbbbbbbb"
    monkeypatch.setattr(cluster, "STATE", tmp_path)
    monkeypatch.setattr(cluster, "OWNER", marker)
    for fn in ("preflight", "create", "deploy", "check", "run"):
        monkeypatch.setattr(cluster, fn, Mock(return_value="" if fn == "run" else {}))
    monkeypatch.setattr("scripts.cluster.secrets.token_hex", lambda _: "a" * 12)
    remove = Mock(side_effect=RuntimeError("cleanup failed") if case == "remove" else None)
    monkeypatch.setattr(cluster, "remove", remove)

    def write_failure(*args: object, **kwargs: object) -> None:
        assert marker.read_text() == name
        if case == "replaced":
            with marker.open("w", encoding="utf8") as f:
                f.write(other)
        raise OSError("disk full")

    if case == "ok":
        with observe.managed_cluster(disposable=True) as active:
            assert active == name and marker.read_text() == name
            remove.assert_not_called()
    else:
        with (
            patch("builtins.print", side_effect=BrokenPipeError())
            if case == "print"
            else patch.object(Path, "write_text", side_effect=write_failure),
            pytest.raises(RuntimeError if case == "remove" else OSError),
            observe.managed_cluster(disposable=True),
        ):
            pytest.fail("startup should not hand off a failed cluster")
    remove.assert_called_once_with(name)
    if case in ("remove", "replaced"):
        assert marker.read_text() == (other if case == "replaced" else name)
    else:
        assert not marker.exists()


def objects(scope: Scope, deployment: UUID, pod: UUID, case: str) -> str:
    replica = uuid4()

    def metadata(uid: UUID, parent: str, owner: UUID) -> dict[str, object]:
        return {
            "namespace": scope.namespace,
            "uid": str(uid),
            "ownerReferences": [{"controller": True, "kind": parent, "uid": str(owner)}],
        }

    status: dict[str, object] = {
        "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}]
    }
    if case in ("restarted", "oom", "replaced"):
        status = {
            "containerStatuses": [
                {
                    "name": "invoice",
                    "restartCount": 1,
                    "lastState": {
                        "terminated": {"reason": "OOMKilled" if case == "oom" else "Error"}
                    },
                }
            ]
        }
    if case == "unknown":
        status = {}
    return json.dumps(
        {
            "items": [
                {"kind": "ReplicaSet", "metadata": metadata(replica, "Deployment", deployment)},
                {
                    "kind": "Pod",
                    "metadata": metadata(
                        pod, "ReplicaSet", uuid4() if case == "foreign" else replica
                    ),
                    "status": status,
                },
            ]
        }
    )


@pytest.mark.parametrize(
    "case", ["unschedulable", "restarted", "oom", "foreign", "unknown", "replaced", "unavailable"]
)
def test_rollout_and_restart_attribution(tmp_path: Path, case: str) -> None:
    gate = fixture_gate()
    scope = gate.scope
    identity = gate.read_live().pod
    uid = UUID(identity.workload_uid)
    late = case in ("restarted", "oom", "replaced")
    rollout = "" if late else subprocess.CalledProcessError(1, ["kubectl"])
    pod = uuid4() if case == "replaced" else UUID(identity.pod_uid)
    diagnostic = OSError() if case == "unavailable" else objects(scope, uid, pod, case)
    after = identity.model_copy(update={"restarts": 1})
    with (
        patch.object(trial, "check_scope"),
        patch.object(cluster, "kubectl", side_effect=[rollout, diagnostic]),
        patch.object(observe, "identity", side_effect=[identity, after]),
        pytest.raises(Blocked) as error,
        trial.running("fixture", scope, uid),
    ):
        assert late
    if case in ("foreign", "unknown", "unavailable", "replaced"):
        assert not isinstance(error.value, trial.PodFailure)
        assert str(error.value) == ("trial_workload_changed" if late else "rollout_failed")
        return
    assert isinstance(error.value, trial.PodFailure)
    fault = error.value.fault
    assert fault.pod_uid == pod and fault.deployment_uid == uid
    for index in [0, 1]:
        directory = tmp_path / str(index)
        directory.mkdir()
        result = experiment.failed_arm(directory, PROTOCOL, index, fault)
        assert result.status == ("rejected" if index == 0 else "invalid")
        assert ("unschedulable" if not late else "restarts") in result.reasons
        assert ("oom" in result.reasons) == (case == "oom")
        assert result.allocation_reduction_pct is None and not result.summaries
        assert (
            trial.PodFault.model_validate_json((directory / f"0{index}.fault.json").read_bytes())
            == fault
        )
        assert json.loads((directory / "aborted.json").read_bytes())["status"] == result.status
        assert not list(directory.glob("*.trial.json"))

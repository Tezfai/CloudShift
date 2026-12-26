import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from benchmarks.workloads.invoice.invoice import calculate_invoice
from scripts import cluster


def test_invoice_is_deterministic_and_discounts_only_bulk_lines() -> None:
    assert calculate_invoice(5)["discount_cents"] == 0
    assert calculate_invoice(6)["discount_cents"] == 170
    assert calculate_invoice() == cluster.EXPECTED


def test_refuse_remote_docker_before_creating_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "ssh://remote.example")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    with patch.object(cluster, "run") as run, pytest.raises(SystemExit, match="local Docker"):
        cluster.preflight()
    run.assert_not_called()


def test_kubectl_always_names_the_isolated_config_and_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KUBECONFIG", "temporary-file")
    with patch.object(cluster, "run") as run:
        cluster.kubectl("cloudshift-fixture", "get", "nodes")
    assert run.call_args.args == (
        "kubectl",
        "--kubeconfig",
        "temporary-file",
        "--context",
        "kind-cloudshift-fixture",
        "get",
        "nodes",
    )


def test_reject_foreign_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "active"
    marker.write_text("unrelated-cluster")
    monkeypatch.setattr(cluster, "OWNER", marker)
    with pytest.raises(SystemExit, match="Refusing"):
        cluster.active_cluster()


def test_cleanup_after_failed_rollout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cluster, "STATE", tmp_path)
    with (
        patch.object(cluster, "preflight", return_value={}),
        patch.object(cluster, "run", return_value=""),
        patch.object(cluster, "create") as create,
        patch.object(cluster, "deploy", side_effect=subprocess.CalledProcessError(1, "kubectl")),
        patch.object(cluster, "remove") as remove,
        pytest.raises(subprocess.CalledProcessError),
    ):
        cluster.execute("smoke")
    remove.assert_called_once_with(create.call_args.args[0])
    assert not list(tmp_path.iterdir())


def test_probe_rejects_incorrect_http_payload() -> None:
    with (
        patch.object(cluster, "kubectl", side_effect=["job.batch/probe", "", "pod/probe", "{}"]),
        pytest.raises(RuntimeError, match="incorrect invoice"),
    ):
        cluster.probe("fixture")


def test_stats_are_scoped_to_pod_uid_and_container_name() -> None:
    observed = {
        "name": "invoice",
        "cpu": {"time": "a", "usageNanoCores": 0},
        "memory": {"time": "b", "workingSetBytes": 4096},
    }
    unrelated = {**observed, "cpu": {"time": "a", "usageNanoCores": 1000}}
    stats = {
        "pods": [
            {"podRef": {"uid": "old"}, "containers": [unrelated]},
            {
                "podRef": {"uid": "current"},
                "containers": [
                    {**unrelated, "name": "other"},
                    observed,
                ],
            },
        ]
    }
    with patch.object(cluster, "kubectl", return_value=json.dumps(stats)):
        assert cluster.sample("fixture", "current") == {
            "cpu_time": "a",
            "cpu_nanocores": 0,
            "memory_time": "b",
            "working_set_bytes": 4096,
        }

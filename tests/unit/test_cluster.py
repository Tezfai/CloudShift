import json
import secrets
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from benchmarks.workloads.invoice.invoice import calculate_invoice
from scripts import cluster, with_postgres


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


def test_remote_docker_context_blocks_even_disposable_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "remote")
    with (
        patch.object(cluster, "run", return_value="ssh://remote.example"),
        patch.object(subprocess, "run") as run,
        pytest.raises(SystemExit, match="local Docker"),
    ):
        with_postgres.main(["pytest"])
    run.assert_not_called()


@pytest.mark.parametrize(
    ("module", "action", "writer", "reviewer", "interactive"),
    [
        ("uvicorn", "app", False, False, False),
        ("scripts.plan", "smoke", True, False, False),
        ("scripts.safety", "smoke", True, True, False),
        ("scripts.safety", "serve", True, True, True),
        ("scripts.experiment", "smoke", False, False, False),
        ("scripts.experiment", "smoke --bridge", False, False, False),
        ("scripts.experiment", "calibrate", False, False, False),
        ("scripts.experiment", "calibrate --window", False, False, False),
        ("scripts.experiment", "run", True, True, True),
        ("scripts.experiment", "run --window", True, True, True),
        ("scripts.experiment", "run --bridge", True, True, True),
        ("scripts.experiment", "run --bridge --window", True, True, True),
        ("scripts.experiment", "run --window --bridge", True, True, True),
        ("scripts.experiment", "run --bridge --other", False, False, False),
        ("scripts.experiment", "smoke --window", False, False, False),
    ],
)
def test_disposable_process_credentials_are_scoped(
    monkeypatch: pytest.MonkeyPatch,
    module: str,
    action: str,
    writer: bool,
    reviewer: bool,
    interactive: bool,
) -> None:
    marker = secrets.token_urlsafe(32)
    for key in (
        "DATABASE_URL",
        "INVENTORY_DATABASE_URL",
        "APPROVAL_DATABASE_URL",
        "APPROVAL_TOKEN",
        "APPROVAL_REVIEWER",
        "OPENAI_API_KEY",
        "LANGSMITH_API_KEY",
        "KUBECONFIG",
        "COMPOSE_ENV_FILES",
        "PGPASSWORD",
        "CLOUDSHIFT_PG_ADMIN_PASSWORD",
    ):
        monkeypatch.setenv(key, marker)
    with (
        patch.object(cluster, "require_local_docker"),
        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
        patch.object(subprocess, "Popen") as launch,
        patch.object(subprocess, "check_output", return_value="127.0.0.1:5432"),
    ):
        child = launch.return_value.__enter__.return_value
        child.wait.side_effect = [KeyboardInterrupt(), 0] if interactive else [0]
        assert with_postgres.main([module, *action.split()]) == 0
    child.kill.assert_not_called()
    if interactive:
        child.wait.assert_called_with(timeout=150)
    up, down = (call.kwargs["env"] for call in run.call_args_list)
    process = launch.call_args.kwargs["env"]
    assert up == down and up["COMPOSE_DISABLE_ENV_FILE"] == "1"
    assert marker not in up.values()
    assert process["DATABASE_URL"].startswith("postgresql://cloudshift_api:")
    assert ("INVENTORY_DATABASE_URL" in process) is writer
    assert ("APPROVAL_DATABASE_URL" in process) is reviewer
    assert not any(key.startswith("CLOUDSHIFT_PG_") for key in process)
    forwarded = {key for key, value in process.items() if value == marker}
    assert forwarded == ({"APPROVAL_REVIEWER", "APPROVAL_TOKEN"} if interactive else set())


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

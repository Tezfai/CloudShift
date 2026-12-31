"""Create, check and remove CloudShift's isolated local kind fixture."""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".local" / "kind"
OWNER = STATE / "active"
IMAGE = "cloudshift.local/invoice:v3"
NAMESPACE = "finops-bench"
EXPECTED = {
    "lines": 4096,
    "subtotal_cents": 91753626,
    "discount_cents": 5352541,
    "total_cents": 86401085,
}


def tool_environment() -> dict[str, str]:
    """Keep project credentials out of infrastructure tools and their children."""
    private = {
        "DATABASE_URL",
        "INVENTORY_DATABASE_URL",
        "PGPASSWORD",
        "PGPASSFILE",
        "OPENAI_API_KEY",
        "LLM_API_KEY",
        "LANGSMITH_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "COMPOSE_ENV_FILES",
        "KUBECONFIG_PATH",
    }
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in private
        and not key.upper().startswith(("APPROVAL_", "CLOUDSHIFT_PG_", "OTEL_EXPORTER_"))
    }


def run(*args: str, timeout: int = 120, stdin: str | None = None) -> str:
    result = subprocess.run(
        args,
        cwd=ROOT,
        env=tool_environment(),
        check=True,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        timeout=timeout,
        input=stdin,
    )
    return result.stdout.strip()


def require_local_docker() -> None:
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        endpoint = run("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith(("unix:///", "npipe:////./pipe/")):
        raise SystemExit("Use a local Docker socket or Docker Desktop Linux engine.")


def preflight() -> dict[str, str | int]:
    require_local_docker()
    platform, version, cores, memory = run(
        "docker", "info", "--format", "{{.OSType}} {{.ServerVersion}} {{.NCPU}} {{.MemTotal}}"
    ).split()
    if platform != "linux":
        raise SystemExit("Linux containers are required.")
    kind = run("kind", "version").split()[1]
    if kind != "v0.33.0":
        raise SystemExit("This fixture requires kind v0.33.0. See README.md.")
    client = json.loads(run("kubectl", "version", "--client", "-o", "json"))["clientVersion"]
    return {
        "kind": kind,
        "kubectl": client["gitVersion"],
        "docker": version,
        "docker_cpus": int(cores),
        "docker_memory_bytes": int(memory),
        "workspace_free_bytes": shutil.disk_usage(ROOT).free,
    }


def kubectl_command(name: str, *args: str) -> list[str]:
    return [
        "kubectl",
        "--kubeconfig",
        os.environ["KUBECONFIG"],
        "--context",
        f"kind-{name}",
        *args,
    ]


def kubectl(name: str, *args: str, stdin: str | None = None, timeout: int = 160) -> str:
    return run(*kubectl_command(name, *args), timeout=timeout, stdin=stdin)


def create(name: str, *, experiment: bool = False) -> None:
    run(
        "docker",
        "build",
        "--load",
        "--provenance=false",
        "-t",
        IMAGE,
        "benchmarks/workloads/invoice",
        timeout=300,
    )
    run(
        "kind",
        "create",
        "cluster",
        "--name",
        name,
        "--config",
        "infra/kind/experiments.yaml" if experiment else "infra/kind/cluster.yaml",
        "--wait",
        "120s",
        timeout=480,
    )


def deploy(name: str) -> None:
    kubectl(name, "wait", "--for=condition=Ready", "nodes", "--all", "--timeout=120s")
    run("kind", "load", "docker-image", IMAGE, "--name", name, "--nodes", f"{name}-worker")
    kubectl(name, "apply", "--validate=strict", "-f", "infra/workloads/invoice.yaml")
    kubectl(name, "-n", NAMESPACE, "rollout", "status", "deployment/invoice", "--timeout=120s")


def probe(name: str) -> dict[str, int]:
    job = kubectl(name, "create", "-f", "infra/workloads/probe.yaml", "-o", "name")
    kubectl(name, "-n", NAMESPACE, "wait", "--for=condition=complete", job, "--timeout=60s")
    # Select the successful attempt explicitly if DNS was still starting during an earlier one.
    succeeded = kubectl(
        name,
        "-n",
        NAMESPACE,
        "get",
        "pods",
        "-l",
        f"batch.kubernetes.io/job-name={job.split('/')[-1]}",
        "--field-selector=status.phase=Succeeded",
        "-o",
        "name",
    )
    result: dict[str, int] = json.loads(kubectl(name, "-n", NAMESPACE, "logs", succeeded))
    if result != EXPECTED:
        raise RuntimeError("The Service returned an incorrect invoice")
    return result


def sample(name: str, uid: str) -> dict[str, int | str]:
    """Take one local kubelet sample. Never retain stats for unrelated containers."""
    path = f"/api/v1/nodes/{name}-worker/proxy/stats/summary"
    for _ in range(20):
        stats = json.loads(kubectl(name, "get", "--raw", path, "--request-timeout=5s"))
        for pod in stats["pods"]:
            if pod["podRef"]["uid"] != uid:
                continue
            for container in pod["containers"]:
                if container["name"] != "invoice":
                    continue
                cpu = container.get("cpu", {})
                memory = container.get("memory", {})
                if "usageNanoCores" in cpu and "workingSetBytes" in memory:
                    return {
                        "cpu_time": cpu["time"],
                        "cpu_nanocores": cpu["usageNanoCores"],
                        "memory_time": memory["time"],
                        "working_set_bytes": memory["workingSetBytes"],
                    }
        time.sleep(2)
    raise RuntimeError("No complete kubelet sample for the invoice container")


def check(name: str) -> dict[str, Any]:
    nodes = json.loads(kubectl(name, "get", "nodes", "-o", "json"))["items"]
    expected = {f"{name}-control-plane", f"{name}-worker"}
    ready = {
        node["metadata"]["name"]
        for node in nodes
        if any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
    }
    if ready != expected or len(nodes) != 2:
        raise RuntimeError("Expected exactly one ready control plane and one ready worker")
    result = probe(name)
    pods = json.loads(
        kubectl(
            name,
            "-n",
            NAMESPACE,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/name=invoice",
            "-o",
            "json",
        )
    )["items"]
    (pod,) = pods
    (status,) = pod["status"]["containerStatuses"]
    if not status["ready"] or status["restartCount"] or pod["spec"]["nodeName"] != f"{name}-worker":
        raise RuntimeError("Expected a ready invoice container on the worker with zero restarts")
    resources = pod["spec"]["containers"][0]["resources"]
    if resources["requests"] != {"cpu": "500m", "memory": "256Mi"}:
        raise RuntimeError("The live resource requests differ from the initial baseline")
    return {
        "cluster": name,
        "kubernetes": json.loads(kubectl(name, "get", "--raw", "/version"))["gitVersion"],
        "ready_nodes": sorted(ready),
        "namespace": NAMESPACE,
        "pod_uid": pod["metadata"]["uid"],
        "image_id": status["imageID"],
        "restarts": status["restartCount"],
        "resources": resources,
        "invoice": result,
        "kubelet_sample": sample(name, pod["metadata"]["uid"]),
    }


def remove(name: str) -> None:
    run("kind", "delete", "cluster", "--name", name)
    if name in run("kind", "get", "clusters").splitlines():
        raise RuntimeError("Cluster still exists after teardown")


def active_cluster() -> str:
    if not OWNER.is_file():
        raise SystemExit("No CloudShift cluster is registered. Run 'up' first.")
    name = OWNER.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"cloudshift-[a-f0-9]{12}", name):
        raise SystemExit("Unrecognized CloudShift cluster marker. Refusing to proceed.")
    return name


def release(name: str) -> None:
    """Leave a recovery marker if teardown fails. Never clear another owner's marker."""
    remove(name)
    if OWNER.is_file() and OWNER.read_text(encoding="utf-8").strip() == name:
        OWNER.unlink()


def publish(name: str, action: str, host: dict[str, str | int], report: dict[str, Any]) -> None:
    report.update(host=host, checked_at=datetime.now(UTC).isoformat(), removed=action == "smoke")
    output = json.dumps(report, indent=2)
    (STATE / f"{name}-{action}.json").write_text(output + "\n", encoding="utf-8")
    print(output, flush=True)


def execute(action: str, *, experiment: bool = False) -> str:
    if experiment and action != "up":
        raise ValueError("Only a new disposable experiment can map the invoice port")
    host = preflight()
    STATE.mkdir(parents=True, exist_ok=True)
    if action == "down":
        name = active_cluster()
        release(name)
        return name
    if action == "check":
        name = active_cluster()
        run("kind", "export", "kubeconfig", "--name", name)
        report = check(name)
    else:
        if action == "up" and OWNER.exists():
            raise SystemExit("CloudShift already has an active cluster. Use 'check' or 'down'.")
        name = f"cloudshift-{secrets.token_hex(6)}"
        if name in run("kind", "get", "clusters").splitlines():
            raise SystemExit("Refusing to reuse an existing cluster.")
        try:
            create(name, experiment=experiment)
            deploy(name)
            report = check(name)
            if action == "up":
                with OWNER.open("x", encoding="utf-8") as marker:
                    marker.write(name)
                # The caller does not yet have a name with which to tear down.
                publish(name, action, host, report)
                return name
        except BaseException:
            release(name)
            raise
        remove(name)
    publish(name, action, host, report)
    return name


def configure_tools(temp: str) -> None:
    os.environ["PATH"] = str(ROOT / ".local" / "bin") + os.pathsep + os.environ["PATH"]
    os.environ["KIND_EXPERIMENTAL_PROVIDER"] = "docker"
    os.environ["KUBECONFIG"] = str(Path(temp) / "kubeconfig")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("smoke", "up", "check", "down"))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cloudshift-") as temp:
        configure_tools(temp)
        execute(args.action)


if __name__ == "__main__":
    main()

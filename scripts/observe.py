"""Install and verify the local observability stack on a CloudShift kind cluster."""

import argparse
import ipaddress
import json
import re
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from threading import Thread

import httpx2
from pydantic import HttpUrl
from scripts import cluster
from scripts.cluster import kubectl, kubectl_command, run

from cloudshift.evidence import Identity, Traffic, check_namespace, collect
from cloudshift.prometheus import PrometheusSettings, query

NAMESPACE = "finops-observe"


def identity(name: str, namespace: str = cluster.NAMESPACE) -> Identity:
    check_namespace(namespace)
    deployment = json.loads(
        kubectl(name, "-n", namespace, "get", "deployment/invoice", "-o", "json")
    )
    pods = json.loads(
        kubectl(
            name,
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/name=invoice",
            "-o",
            "json",
        )
    )["items"]
    if len(pods) != 1 or deployment["spec"]["replicas"] != 1:
        raise RuntimeError("Observation requires exactly one invoice replica")
    pod = pods[0]
    (status,) = pod["status"]["containerStatuses"]
    if not status["ready"] or pod["metadata"].get("deletionTimestamp"):
        raise RuntimeError("Invoice pod is unavailable")
    return Identity(
        workload_uid=deployment["metadata"]["uid"],
        manifest_resource_version=deployment["metadata"]["resourceVersion"],
        pod=pod["metadata"]["name"],
        pod_uid=pod["metadata"]["uid"],
        image_id=status["imageID"],
        restarts=status["restartCount"],
    )


def drive(name: str, *, extended: bool = False, batch_start: int | None = None) -> Traffic:
    path = "infra/workloads/traffic.yaml"
    if extended:
        manifest = json.loads(kubectl(name, "create", "--dry-run=client", "-f", path, "-o", "json"))
        manifest["spec"]["activeDeadlineSeconds"] = 175
        traffic = manifest["spec"]["template"]["spec"]["containers"][0]
        traffic["env"] = [{"name": "INVOICE_REQUESTS", "value": "1120"}]
        if batch_start is not None:
            traffic["command"] = ["python", "-IBu", "/app/batch_traffic.py", str(batch_start)]
        job = kubectl(name, "create", "-f", "-", "-o", "name", stdin=json.dumps(manifest))
    else:
        job = kubectl(name, "create", "-f", path, "-o", "name")
    kubectl(
        name,
        "-n",
        cluster.NAMESPACE,
        "wait",
        "--for=condition=complete",
        job,
        "--timeout=175s" if extended else "--timeout=110s",
        timeout=185 if extended else 160,
    )
    return Traffic.model_validate_json(kubectl(name, "-n", cluster.NAMESPACE, "logs", job))


def observe(name: str, client: httpx2.Client) -> None:
    for _ in range(20):
        targets = query(client, 'up{job=~"invoice|kubelet|kube-state-metrics"}', time.time())
        if len(targets) == 3 and all(t.value and t.value[1] == 1 for t in targets):
            break
        time.sleep(2)
    else:
        raise RuntimeError("Expected three healthy Prometheus targets")

    before = identity(name)
    print("Collecting one minute of invoice traffic...", flush=True)
    load = drive(name)
    report = collect(client, before, load.end)
    if identity(name) != before:
        report.issues.append("workload_changed")
    if load.completed != 480 or not 59 <= load.elapsed <= 62:
        report.issues.append("unexpected_load")

    directory = cluster.ROOT / ".local" / "observations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-{int(load.end)}.json"
    data = {
        "cluster": name,
        "traffic": load.model_dump(),
        "usable": report.usable,
        **report.model_dump(mode="json"),
    }
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(f"Evidence: {path.relative_to(cluster.ROOT)}")
    if not report.usable:
        raise SystemExit(f"Unusable observation: {', '.join(report.issues)}")
    for key, measurement in report.measurements.items():
        print(f"{key:24} {measurement.value!s:24} {measurement.unit}")


def install(name: str, temp: Path, *, cost: bool = False, trial_namespace: str = "") -> None:
    if trial_namespace:
        check_namespace(trial_namespace)
    worker = f"{name}-worker"
    address = ipaddress.IPv4Address(
        kubectl(
            name,
            "get",
            "node",
            worker,
            "-o",
            'jsonpath={.status.addresses[?(@.type=="InternalIP")].address}',
        )
    )
    # Trust only this fresh worker's public certificate. Never copy its private key.
    cert = run("docker", "exec", worker, "cat", "/var/lib/kubelet/pki/kubelet.crt")
    if not cert.startswith("-----BEGIN CERTIFICATE-----") or "PRIVATE KEY" in cert:
        raise RuntimeError("Expected a public kubelet certificate")
    certificate = temp / "worker.crt"
    certificate.write_text(cert + "\n", encoding="ascii", newline="\n")
    manifests = run(
        "helm",
        "template",
        "cloudshift",
        "infra/helm/observability",
        "--set",
        f"openCost={str(cost).lower()}",
        "--set-string",
        f"trialNamespace={trial_namespace}",
        "--set-string",
        f"worker={worker}",
        "--set-string",
        f"address={address}",
        "--set-file",
        f"certificate={certificate.as_posix()}",
    )
    kubectl(name, "apply", "--validate=strict", "-f", "-", stdin=manifests)
    for component in ("prometheus", "kube-state-metrics"):
        kubectl(
            name, "-n", NAMESPACE, "rollout", "status", f"deployment/{component}", "--timeout=120s"
        )


@contextmanager
def forward(name: str, service: str = "prometheus", port: int = 9090) -> Iterator[str]:
    cmd = kubectl_command(
        name,
        "-n",
        NAMESPACE,
        "port-forward",
        "--address=127.0.0.1",
        "--pod-running-timeout=30s",
        f"service/{service}",
        f":{port}",
    )
    with subprocess.Popen(
        cmd, stdout=subprocess.PIPE, encoding="utf-8", env=cluster.tool_environment()
    ) as process:
        try:
            assert process.stdout is not None
            match = re.fullmatch(
                rf"Forwarding from 127\.0\.0\.1:(\d+) -> {port}",
                process.stdout.readline().strip(),
            )
            if not match:
                raise RuntimeError(f"{service} loopback port forwarding failed")
            # kubectl writes one diagnostic per connection. Keep draining its
            # pipe throughout the test or HTTP traffic stalls as the pipe fills.
            output = process.stdout

            def drain() -> None:
                for _ in output:
                    pass

            reader = Thread(target=drain, daemon=True)
            reader.start()
            yield f"http://127.0.0.1:{match[1]}"
        finally:
            process.terminate()
            process.wait(timeout=10)


@contextmanager
def managed_cluster(disposable: bool, *, experiment: bool = False) -> Iterator[str]:
    """A smoke run may tear down only the cluster it successfully created."""
    if not disposable:
        if experiment:
            raise ValueError("Experiments require a new disposable cluster")
        cluster.preflight()
        name = cluster.active_cluster()
        run("kind", "export", "kubeconfig", "--name", name)
        yield name
        return
    name = cluster.execute("up", experiment=experiment)
    try:
        yield name
    finally:
        cluster.release(name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "forward", "collect", "smoke"])
    parser.add_argument(
        "--configured", action="store_true", help="Use PROMETHEUS_URL for collection"
    )
    args = parser.parse_args()
    if args.configured and args.action != "collect":
        parser.error("--configured is only supported with collect")
    with tempfile.TemporaryDirectory(prefix="cloudshift-observe-") as temp:
        cluster.configure_tools(temp)
        with managed_cluster(args.action == "smoke") as name:
            if args.action in ("install", "smoke"):
                install(name, Path(temp))
            if args.action == "forward":
                subprocess.run(
                    kubectl_command(
                        name,
                        "-n",
                        NAMESPACE,
                        "port-forward",
                        "--address=127.0.0.1",
                        "service/prometheus",
                        "9090:9090",
                    ),
                    env=cluster.tool_environment(),
                    check=True,
                )
            if args.action in ("collect", "smoke"):
                endpoint = (
                    nullcontext(str(PrometheusSettings().prometheus_url))
                    if args.configured
                    else forward(name)
                )
                with (
                    endpoint as url,
                    httpx2.Client(
                        base_url=str(HttpUrl(url)), trust_env=False, timeout=6.0
                    ) as client,
                ):
                    observe(name, client)


if __name__ == "__main__":
    main()

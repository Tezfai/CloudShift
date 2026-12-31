"""Run pinned Linux k6 directly on the disposable kind worker's Docker bridge."""

import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from scripts import cluster, k6
from scripts.policy import sha

from cloudshift.experiments import Load, Protocol
from cloudshift.safety import Blocked

DOCKERFILE = """FROM scratch
COPY --chmod=0555 k6 /k6
COPY --chmod=0444 invoice.js /invoice.js
USER 65532:65532
ENTRYPOINT ["/k6"]
"""
RESTRICT = (
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--pids-limit=128",
    "--memory=512m",
    "--log-driver=none",
    "--tmpfs=/tmp:rw,nosuid,noexec,size=16m",
    "--env=HOME=/tmp",
)


@dataclass(frozen=True)
class Runner:
    image: str
    script_sha256: str


def build(binary: Path) -> Runner:
    """Send only the verified binary, fixed script and Dockerfile to the local engine."""
    cluster.require_local_docker()
    with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
        context = Path(tmp)
        shutil.copyfile(binary, context / "k6")
        shutil.copyfile(k6.SCRIPT, context / "invoice.js")
        script = sha(context / "invoice.js")
        (context / "Dockerfile").write_text(DOCKERFILE, encoding="ascii", newline="\n")
        image = cluster.run(
            "docker",
            "build",
            "--quiet",
            "--load",
            "--provenance=false",
            "--network=none",
            "-t",
            "cloudshift.local/load:v6",
            tmp,
        )
    if not re.fullmatch("sha256:[0-9a-f]{64}", image):
        raise k6.LoadFailure("missing_runner_image")
    version = cluster.run("docker", "run", "--rm", "--network=none", *RESTRICT, image, "version")
    if f"v{k6.VERSION}" not in version:
        raise k6.LoadFailure("wrong_k6_version")
    return Runner(image, script)


def worker_address(name: str) -> IPv4Address:
    if name != cluster.active_cluster():
        raise Blocked("wrong_target")
    worker = name + "-worker"
    address = cluster.run(
        "docker",
        "inspect",
        "--type=container",
        "--format",
        "{{.NetworkSettings.Networks.kind.IPAddress}}",
        worker,
    )
    internal = cluster.kubectl(
        name,
        "get",
        "node",
        worker,
        "-o",
        'jsonpath={.status.addresses[?(@.type=="InternalIP")].address}',
    )
    ip = IPv4Address(address)
    if internal != address or not any(
        ip in IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise Blocked("invalid_trial_worker")
    return ip


def run(runner: Runner, name: str, start: int, p: Protocol) -> Load:
    if (
        not p.v6
        or runner.script_sha256 != p.script_sha256
        or sha(k6.SCRIPT) != p.script_sha256
        or not re.fullmatch("sha256:[0-9a-f]{64}", runner.image)
    ):
        raise k6.LoadFailure("load_inputs_changed")
    ip = worker_address(name)
    container = cluster.run(
        "docker",
        "create",
        "--network=kind",
        "--name",
        name + "-k6",
        "--add-host",
        f"invoice-worker:{ip}",
        *RESTRICT,
        "--env=NO_PROXY=*",
        "--env=no_proxy=*",
        "--env=K6_NO_COLOR=true",
        "--env=K6_NO_SUMMARY=true",
        runner.image,
        *k6.arguments(30080, start, p, "json"),
        "-e",
        "BRIDGE=1",
        "/invoice.js",
    )
    if not re.fullmatch("[0-9a-f]{64}", container):
        raise k6.LoadFailure("missing_runner_container")
    try:
        time.sleep(max(0, start - 15 - time.time()))
        if time.time() >= start:
            raise k6.LoadFailure("missed_launch_window")
        with tempfile.TemporaryDirectory(dir=cluster.ROOT / ".local") as tmp:
            path = Path(tmp) / "samples.k6.ndjson"
            with path.open("xb") as output:
                result = subprocess.run(
                    ["docker", "start", "--attach", container],
                    env=cluster.tool_environment(),
                    stdout=output,
                    stderr=subprocess.PIPE,
                    timeout=p.warmup + p.seconds + 36,
                )
            if result.returncode:
                raise k6.LoadFailure(f"k6_exit_{result.returncode}")
            if worker_address(name) != ip or sha(k6.SCRIPT) != p.script_sha256:
                raise k6.LoadFailure("load_inputs_changed")
            return k6.parse(path, start, p)
    finally:
        cluster.run("docker", "rm", "--force", container)

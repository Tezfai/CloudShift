"""Install and verify OpenCost on the isolated CloudShift kind cluster."""

import argparse
import hashlib
import json
import tempfile
import time
import urllib.request
from pathlib import Path

import httpx2
import uvicorn
from fastapi.testclient import TestClient
from pydantic import HttpUrl
from scripts import cluster, observe
from scripts.cluster import kubectl, run

from cloudshift.config import Settings
from cloudshift.main import create_app
from cloudshift.opencost import (
    RESOLUTION,
    SECONDS,
    AllocationIssue,
    CostSnapshot,
    IncompleteAllocation,
)
from cloudshift.pricing import LOCAL_RATES
from cloudshift.prometheus import query

CHART_VERSION = "2.5.37"
CHART_SHA256 = "b11f5e0cb3c394fd1e2b9a56f4ffa72ab1dedde2cdf8672b12c6ef8430a1f35d"
CHART_URL = (
    "https://github.com/opencost/opencost-helm-chart/releases/download/"
    f"opencost-{CHART_VERSION}/opencost-{CHART_VERSION}.tgz"
)


def fetch_chart() -> Path:
    cache = cluster.ROOT / ".local" / "opencost"
    cache.mkdir(exist_ok=True, parents=True)
    path = cache / f"opencost-{CHART_VERSION}.tgz"
    if path.is_file():
        payload = path.read_bytes()
    else:
        with urllib.request.urlopen(CHART_URL, timeout=45) as response:
            payload = response.read(4_194_304)
    if hashlib.sha256(payload).hexdigest() != CHART_SHA256:
        raise RuntimeError("OpenCost chart checksum mismatch")
    if not path.exists():
        path.write_bytes(payload)
    return path


def install(name: str, temp: Path, *, trial_namespace: str = "") -> None:
    chart = fetch_chart()
    observe.install(name, temp, cost=True, trial_namespace=trial_namespace)
    prices = {
        "description": LOCAL_RATES.version,
        "CPU": LOCAL_RATES.per_core_hour,
        "RAM": LOCAL_RATES.per_gib_hour,
        "spotCPU": LOCAL_RATES.per_core_hour,
        "spotRAM": LOCAL_RATES.per_gib_hour,
    }
    overrides = [f"opencost.customPricing.costModel.{k}={v}" for k, v in prices.items()]
    manifests = run(
        "helm",
        "template",
        "opencost",
        str(chart),
        "-n",
        observe.NAMESPACE,
        "-f",
        "infra/opencost/local-values.yaml",
        "--set-string",
        f"opencost.exporter.defaultClusterId={name}",
        "--set-string",
        ",".join(overrides),
    )
    kubectl(name, "apply", "--validate=strict", "-f", "-", stdin=manifests)
    kubectl(
        name, "-n", observe.NAMESPACE, "rollout", "status", "deployment/opencost", "--timeout=140s"
    )


def wait_for_prices(name: str, client: httpx2.Client) -> None:
    for _ in range(30):
        rates = query(
            client,
            f'{{__name__=~"node_(cpu|ram)_hourly_cost",job="opencost",node="{name}-worker"}}',
            time.time(),
        )
        if {row.metric["__name__"]: row.value[1] for row in rates if row.value} == {
            "node_cpu_hourly_cost": float(LOCAL_RATES.per_core_hour),
            "node_ram_hourly_cost": float(LOCAL_RATES.per_gib_hour),
        }:
            break
        time.sleep(3)
    else:
        raise RuntimeError("OpenCost has not published worker prices")


def warm_up(name: str, client: httpx2.Client) -> None:
    """Wait for actual prices, then fill an aligned window with the invoice traffic."""
    wait_for_prices(name, client)
    start = (int(time.time()) // RESOLUTION + 1) * RESOLUTION
    print("Waiting for two complete minutes of priced data...", flush=True)
    time.sleep(max(0, start + 5 - time.time()))
    observe.observe(name, client)
    time.sleep(max(0, start + SECONDS + 12 - time.time()))


def api_snapshot(settings: Settings) -> CostSnapshot:
    """Use the same public contract for live cost checks and the planner."""
    with TestClient(create_app(settings)) as client:
        response = client.get("/v1/costs/invoice")
    if response.status_code == 503:
        try:
            issue = AllocationIssue(response.json().get("detail"))
        except (ValueError, TypeError, AttributeError):
            issue = AllocationIssue.UNKNOWN
        raise IncompleteAllocation(issue.value, issue)
    response.raise_for_status()
    return CostSnapshot.model_validate_json(response.content)


def collect(name: str, settings: Settings) -> None:
    before = observe.identity(name)
    try:
        report = api_snapshot(settings)
    except IncompleteAllocation as exc:
        raise SystemExit(str(exc)) from None
    if (
        before != observe.identity(name)
        or report.target.cluster != name
        or report.target.pod != before.pod
        or str(report.pod_uid) != before.pod_uid
        or before.restarts
    ):
        raise RuntimeError("The workload changed during cost collection")
    directory = cluster.ROOT / ".local" / "allocations"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}-{time.time_ns()}.allocation.json"
    evidence = {"workload": before.model_dump(), **report.model_dump(mode="json")}
    with path.open("x", encoding="utf-8") as stream:
        json.dump(evidence, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(f"Evidence: {path.relative_to(cluster.ROOT)}")
    print(f"Modeled request cost: USD {report.hourly_request_estimate.total:f}/hour")
    print(f"OpenCost allocation: USD {report.workload_allocation_cost.total:f} over {SECONDS}s")
    print(f"Allocation minus requests: USD {report.allocation_minus_request_usd:f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "collect", "serve", "smoke"])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cloudshift-cost-") as temp:
        cluster.configure_tools(temp)
        with observe.managed_cluster(args.action == "smoke") as name:
            if args.action in ("install", "smoke"):
                install(name, Path(temp))
            if args.action == "install":
                return
            with (
                observe.forward(name) as prom,
                observe.forward(name, "opencost", 9003) as oc,
            ):
                settings = Settings(prometheus_url=HttpUrl(prom), opencost_url=HttpUrl(oc))
                if args.action == "serve":
                    uvicorn.run(create_app(settings), host="127.0.0.1", port=8000)
                    return
                if args.action == "smoke":
                    with httpx2.Client(base_url=prom, trust_env=False, timeout=6) as client:
                        warm_up(name, client)
                collect(name, settings)


if __name__ == "__main__":
    main()

"""Collect a priced invoice window and evaluate the stable fixture with AI disabled."""

import argparse
import json
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx2
import psycopg
from fastapi.testclient import TestClient
from pydantic import AwareDatetime, HttpUrl, ValidationError
from scripts import cluster, cost, inventory, observe, workstation

from cloudshift import evidence, opencost
from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Record, Scan, Workload
from cloudshift.inventory_store import InventoryConflict, StoredWorkload, save
from cloudshift.main import create_app
from cloudshift.planner import Decision, Host, PlanningEvidence, analyze
from cloudshift.planning_api import save_evidence
from cloudshift.services import QueryError


@dataclass(frozen=True)
class Worker:
    ticks: int
    idle: int
    memory_fraction: float
    healthy: bool


def worker(name: str) -> Worker:
    """Read VM CPU counters and available RAM, plus worker health at each endpoint."""
    node = f"{name}-worker"
    lines = cluster.run("docker", "exec", node, "cat", "/proc/stat", "/proc/meminfo").splitlines()
    ticks = [int(field) for field in lines[0].split()[1:9]]
    memory = {
        line.split(":")[0]: int(line.split()[1])
        for line in lines
        if line.startswith(("MemTotal:", "MemAvailable:"))
    }
    status = json.loads(cluster.kubectl(name, "get", "node", node, "-o", "json"))["status"]
    conditions = {entry["type"]: entry["status"] for entry in status["conditions"]}
    healthy = conditions.get("Ready") == "True" and all(
        conditions.get(k) == "False" for k in ("MemoryPressure", "DiskPressure", "PIDPressure")
    )
    return Worker(sum(ticks), ticks[3], 1 - memory["MemAvailable"] / memory["MemTotal"], healthy)


def capacity(before: Worker, after: Worker) -> Host:
    elapsed = after.ticks - before.ticks
    idle = after.idle - before.idle
    if elapsed <= 0 or not 0 <= idle <= elapsed:
        raise RuntimeError("Invalid worker counters")
    return Host(
        cpu_fraction=1 - idle / elapsed,
        memory_fraction=max(before.memory_fraction, after.memory_fraction),
        healthy=before.healthy and after.healthy,
    )


def invoice(scan: Scan) -> Workload:
    matches = [item for item in scan.workloads if item.name == "invoice"]
    if len(matches) != 1:
        raise RuntimeError("Expected a single invoice Deployment")
    return matches[0]


def collect(
    name: str,
    prom: httpx2.Client,
    endpoints: Settings,
    *,
    monitor_host: bool = False,
    batch: bool = False,
) -> tuple[Scan, PlanningEvidence]:
    cost.wait_for_prices(name, prom)
    before = inventory.collect(name)
    source = invoice(before)
    identity = observe.identity(name)
    # Cover both edges of one complete OpenCost window, including Job startup time.
    start = (
        (int(time.time()) + (30 if batch else 15)) // opencost.RESOLUTION + 1
    ) * opencost.RESOLUTION
    end = start + opencost.SECONDS
    print("Waiting for two aligned minutes of priced invoice traffic...", flush=True)
    time.sleep(max(0, start - (24 if batch else 11) - time.time()))
    first = worker(name)
    with workstation.monitor(monitor_host, start, opencost.SECONDS) as samples:
        traffic = observe.drive(name, extended=True, batch_start=start if batch else None)
        if batch and not traffic.profile:
            raise RuntimeError("Unexpected planning traffic")
        time.sleep(max(0, end + 11 - time.time()))
    obs = evidence.collect(prom, identity, end, seconds=opencost.SECONDS, source_cpu=True)
    last = worker(name)
    cost_issue = None
    try:
        prices = cost.api_snapshot(endpoints)
    except opencost.IncompleteAllocation as exc:
        prices = None
        cost_issue = exc.issue
    after = inventory.collect(name, bootstrap=False)
    if monitor_host:
        workstation.check_planning_window(
            tuple(samples),
            start,
            opencost.SECONDS,
            cluster.ROOT / ".local" / "plans" / f"{after.id}.host.json",
        )
    target = invoice(after)
    if before.cluster != after.cluster or before.namespace != after.namespace:
        raise RuntimeError("Inventory scope changed during measurement")
    changed = source != target or identity != observe.identity(name)
    return after, PlanningEvidence(
        scan_id=after.id,
        workload_id=target.id,
        cluster=before.cluster,
        source_manifest_digest=source.manifest_digest,
        workload_changed=changed,
        observation=obs,
        cost=prices,
        cost_issue=cost_issue,
        traffic=traffic,
        host=capacity(first, last),
    )


class Review(Record):
    """All normalized inputs for reproducing a historical decision offline."""

    reviewed_at: AwareDatetime
    workload: StoredWorkload
    evidence: PlanningEvidence
    decision: Decision

    def verify(self, scan_id: UUID) -> None:
        if (
            self.workload.scan_id != scan_id
            or self.evidence.scan_id != scan_id
            or self.decision
            != analyze(self.workload, self.evidence, self.decision.profile, self.reviewed_at)
        ):
            raise RuntimeError("Historical review does not reproduce")


def report_path(scan_id: UUID) -> Path:
    return cluster.ROOT / ".local" / "plans" / f"{scan_id}.plan.json"


def replay(scan_id: UUID) -> None:
    report = Review.model_validate_json(report_path(scan_id).read_bytes())
    report.verify(scan_id)
    print(f"Reproduced historical decision from {report.reviewed_at}: {report.decision.status}")


def save_review(report: Review) -> None:
    """Keep the inputs even when the cluster and temporary PostgreSQL stop."""
    path = report_path(report.evidence.scan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(report.model_dump_json(indent=2) + "\n")
    print(f"Local review: {path.relative_to(cluster.ROOT)}")
    replay(report.evidence.scan_id)


def review(bundle: PlanningEvidence) -> Review:
    path = f"/api/workloads/{bundle.workload_id}"
    with TestClient(create_app(Settings())) as api:
        inventory_row = api.get(path)
        inventory_row.raise_for_status()
        workload = StoredWorkload.model_validate_json(inventory_row.content)
        stored = api.get(path + "/evidence")
        stored.raise_for_status()
        if PlanningEvidence.model_validate_json(stored.content) != bundle:
            raise RuntimeError("Stored evidence differs from observation")
        unknown = api.post(path + "/analyze", json={})
        unknown.raise_for_status()
        if Decision.model_validate_json(unknown.content).status != "abstained":
            raise RuntimeError("Expected abstention without an assigned profile")
        results = []
        reviewed_at = datetime.now(UTC)
        for _ in range(2):
            response = api.post(
                path + "/analyze",
                json={"profile": "bursty" if bundle.traffic.profile else "stable"},
            )
            response.raise_for_status()
            results.append(Decision.model_validate_json(response.content))
    if results[0] != results[1] or results[0].evidence_id != bundle.evidence_id:
        raise RuntimeError("Analysis did not reproduce from stored evidence")
    return Review(reviewed_at=reviewed_at, workload=workload, evidence=bundle, decision=results[0])


def measure(
    name: str, settings: InventorySettings, *, monitor_host: bool = False, batch: bool = False
) -> Review:
    with (
        observe.forward(name) as prom,
        observe.forward(name, "opencost", 9003) as oc,
        httpx2.Client(base_url=prom, timeout=6, trust_env=False) as metrics,
    ):
        endpoints = Settings(prometheus_url=HttpUrl(prom), opencost_url=HttpUrl(oc))
        scan, bundle = collect(name, metrics, endpoints, monitor_host=monitor_host, batch=batch)
    save(settings.inventory_database_url, scan)
    save_evidence(settings.inventory_database_url, bundle)
    report = review(bundle)
    if observe.identity(name) != bundle.observation.workload:
        raise RuntimeError("Workload identity changed during analysis")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect", "serve", "smoke", "replay"])
    parser.add_argument("scan_id", type=UUID, nargs="?", help="Saved scan ID for replay only")
    args = parser.parse_args()
    action = args.action
    if action == "replay":
        if args.scan_id is None:
            parser.error("replay requires a scan ID")
        replay(args.scan_id)
        return
    if args.scan_id is not None:
        parser.error("Only replay accepts a scan ID")
    settings = InventorySettings()
    if settings.database_url is None:
        raise SystemExit("Planning requires a read-only DATABASE_URL")
    smoke = action == "smoke"
    with tempfile.TemporaryDirectory(prefix="cloudshift-plan-") as temp:
        cluster.configure_tools(temp)
        with observe.managed_cluster(smoke) as name:
            if smoke:
                cost.install(name, Path(temp))
            report = measure(name, settings)
            bundle = report.evidence
            result = report.decision
            save_review(report)
            if result.candidate:
                estimate = result.candidate.estimate
                print(result.candidate.diff)
                print(
                    f"Modeled requests: USD {estimate.baseline_hourly_usd.total:f} to "
                    f"{estimate.candidate_hourly_usd.total:f}/hour at fixed replicas."
                )
            else:
                print("Abstained:", ", ".join(result.reasons + bundle.observation.issues))
                if smoke:
                    raise SystemExit("Expected a reviewable proposal on the isolated fixture")
    if action == "serve":
        inventory.serve()


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValidationError,
        psycopg.Error,
        InventoryConflict,
        QueryError,
        httpx2.HTTPError,
    ) as exc:
        raise SystemExit(
            f"Planning unavailable ({type(exc).__name__}). Check local setup."
        ) from None

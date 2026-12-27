"""Capture Deployment inventory from CloudShift's registered local kind fixture."""

import argparse
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
from uuid import UUID

import httpx2
import psycopg
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scripts import cluster, observe
from scripts.cluster import kubectl

from cloudshift.config import InventorySettings, Settings
from cloudshift.inventory import Cluster, Scan
from cloudshift.inventory_store import InventoryConflict, StoredWorkload, save
from cloudshift.kubernetes import NAMESPACE, capture
from cloudshift.main import create_app
from cloudshift.services import QueryError

READER = "inventory-reader"


def collect(name: str, *, bootstrap: bool = True) -> Scan:
    """Use admin access only for local setup, cluster identity and a scoped token."""
    if bootstrap:
        kubectl(name, "apply", "--validate=strict", "-f", "infra/inventory/reader.yaml")
    uid = kubectl(name, "get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}")
    with scoped_client(name, NAMESPACE, READER) as client:
        return capture(client, Cluster(id=UUID(uid), name=name))


def namespace_ca(name: str, namespace: str) -> str:
    """Read only the namespace's public CA. Never retry credential issuance."""
    # A fresh namespace can be visible before the root CA publisher catches up.
    for delay in (0, 0.5, 1.0):
        if delay:
            time.sleep(delay)
        try:
            ca = kubectl(
                name,
                "-n",
                namespace,
                "get",
                "configmap",
                "kube-root-ca.crt",
                "--ignore-not-found",
                "--request-timeout=5s",
                "-o",
                r"jsonpath={.data.ca\.crt}",
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        if ca:
            if not ca.startswith("-----BEGIN CERTIFICATE-----") or "PRIVATE KEY" in ca:
                raise QueryError("Invalid namespace CA")
            return ca
    raise QueryError("Namespace CA unavailable")


def scoped_client(name: str, namespace: str, account: str) -> httpx2.Client:
    """Issue a short-lived credential to one local service account."""
    server = kubectl(
        name, "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"
    )
    if not re.fullmatch(r"https://127\.0\.0\.1:\d+", server):
        raise RuntimeError("Expected a loopback kind API server")
    try:
        context = ssl.create_default_context(cadata=namespace_ca(name, namespace))
    except ssl.SSLError:
        raise QueryError("Invalid namespace CA") from None
    token = kubectl(name, "-n", namespace, "create", "token", account, "--duration=10m")
    return httpx2.Client(
        base_url=server,
        headers={"Authorization": f"Bearer {token}"},
        verify=context,
        trust_env=False,
        follow_redirects=False,
        timeout=6,
    )


def verify_access(name: str) -> None:
    """Check negative permissions without attempting to read Secrets or mutate a workload."""
    for verb, resource, namespace in (
        ("get", "secrets", NAMESPACE),
        ("list", "secrets", NAMESPACE),
        ("patch", "deployments.apps", NAMESPACE),
        ("create", "pods", NAMESPACE),
        ("list", "deployments.apps", "default"),
    ):
        cmd = cluster.kubectl_command(
            name,
            "auth",
            "can-i",
            verb,
            resource,
            "-n",
            namespace,
            "--as",
            f"system:serviceaccount:{NAMESPACE}:{READER}",
        )
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=15, env=cluster.tool_environment()
        )
        if result.returncode != 1 or result.stdout.strip() != "no":
            raise RuntimeError("Could not confirm inventory RBAC restrictions")


def verify_saved(scan: Scan, settings: Settings) -> None:
    if len(scan.workloads) != 1 or scan.workloads[0].name != "invoice":
        raise RuntimeError("Expected a single invoice Deployment")
    item = scan.workloads[0]
    with TestClient(create_app(settings)) as client:
        for path in (
            f"/api/clusters/{scan.cluster.id}/workloads",
            f"/api/workloads/{item.id}",
            f"/api/workloads/{item.id}/versions",
        ):
            response = client.get(path)
            response.raise_for_status()
            body = response.json()
            stored = StoredWorkload.model_validate(body[0] if isinstance(body, list) else body)
            if (
                stored.scan_id != scan.id
                or stored.details != item.details
                or stored.deployment_uid != item.deployment_uid
                or stored.manifest_digest != item.manifest_digest
                or stored.resource_version != item.resource_version
            ):
                raise RuntimeError("Stored version differs from Kubernetes")
    details = item.details
    if (
        len(details.autoscalers) != 1
        or len(details.autoscalers[0].resource_targets) != 1
        or details.autoscalers[0].resource_targets[0].resource != "cpu"
        or details.autoscalers[0].resource_targets[0].utilization_percent != 60
        or len(details.disruption_budgets) != 1
        or details.disruption_budgets[0].min_available != 1
        or details.containers[0].requests.cpu_millicores != 500
        or details.containers[0].limits.memory_bytes != 512 * 1024**2
    ):
        raise RuntimeError("Expected resource and safety context is missing")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect", "serve", "smoke"])
    args = parser.parse_args()
    smoke = args.action == "smoke"
    settings = InventorySettings()
    if args.action != "collect" and settings.database_url is None:
        raise SystemExit("The inventory API also requires DATABASE_URL")
    with tempfile.TemporaryDirectory(prefix="cloudshift-inventory-") as temp:
        cluster.configure_tools(temp)
        with observe.managed_cluster(smoke) as name:
            if smoke:
                kubectl(name, "apply", "--validate=strict", "-f", "infra/inventory/smoke.yaml")
            scan = collect(name)
            if smoke:
                verify_access(name)
            save(settings.inventory_database_url, scan)
            print(
                f"Stored scan {scan.id} for {scan.cluster.name} "
                f"with {len(scan.workloads)} Deployment(s)"
            )
            if smoke:
                if save(settings.inventory_database_url, scan):
                    raise RuntimeError("Replaying a scan added another record")
                verify_saved(scan, Settings())
                print("Verified scoped reads, CPU, memory, HPA, PDB, replay and API history.")
    if args.action == "serve":
        serve()


def serve() -> None:
    # The API reads PostgreSQL after the temporary operator kubeconfig has been removed.
    env = cluster.tool_environment()
    env.pop("KUBECONFIG", None)
    if "DATABASE_URL" in os.environ:
        env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    subprocess.run(
        [sys.executable, "-m", "uvicorn", "cloudshift.main:create_app", "--factory"],
        env=env,
        check=True,
    )


if __name__ == "__main__":
    try:
        main()
    except (ValidationError, psycopg.Error, InventoryConflict, QueryError, httpx2.HTTPError) as exc:
        raise SystemExit(
            f"Inventory unavailable ({type(exc).__name__}). Check the local setup."
        ) from None

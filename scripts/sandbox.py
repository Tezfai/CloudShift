"""Operator-only bootstrap and admission previews on a disposable local kind cluster."""

import json
import secrets
import subprocess
import time
from copy import deepcopy
from typing import Literal

import httpx2
from scripts import cluster, inventory, observe, policy

from cloudshift.inventory import Object
from cloudshift.safety import Blocked, Gate, Live, Scope, Snapshot, admitted

POLICY_MESSAGE = "CloudShift only permits invoice dry runs"


def verify_denied(
    name: str,
    scope: Scope,
    account: Literal["preview", "trial-runner"],
    verb: str,
    resource: str,
    namespace: str,
) -> None:
    """Retry only a timed-out permission query. Require an explicit denial."""
    cmd = cluster.kubectl_command(
        name,
        "auth",
        "can-i",
        verb,
        resource,
        "-n",
        namespace,
        "--as",
        f"system:serviceaccount:{scope.namespace}:{account}",
    )
    for timeout in (15, 30):
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, env=cluster.tool_environment()
            )
        except subprocess.TimeoutExpired:
            continue
        if result.returncode != 1 or result.stdout.strip() != "no":
            raise Blocked("excessive_rbac")
        return
    raise Blocked("permission_check_timeout")


def scope_for(name: str, namespace: str) -> Scope:
    meta = json.loads(cluster.kubectl(name, "get", "namespace", namespace, "-o", "json"))[
        "metadata"
    ]
    if meta.get("deletionTimestamp") or meta["name"] != namespace:
        raise Blocked("sandbox_unavailable")
    return Scope(namespace=namespace, uid=meta["uid"])


def bootstrap(name: str, *, trials: bool = False) -> Scope:
    """Create an empty, randomly named preview namespace within this smoke cluster only."""
    namespace = "finops-test-" + secrets.token_hex(8)
    manifest = (cluster.ROOT / "infra" / "safety" / "preview.yaml").read_text(encoding="utf-8")
    if trials:
        # The preview identity always requires dryRun. The separate runner is
        # installed with its own admission policy and namespace-scoped role.
        manifest = manifest.replace(
            "request.dryRun == true &&",
            "(request.dryRun == true || request.userInfo.username == "
            "'system:serviceaccount:SANDBOX:trial-runner') &&",
        )
    cluster.kubectl(
        name, "create", "--validate=strict", "-f", "-", stdin=manifest.replace("SANDBOX", namespace)
    )
    scope = scope_for(name, namespace)
    for verb, resource, ns in (
        ("get", "secrets", namespace),
        ("list", "secrets", namespace),
        ("create", "pods", namespace),
        ("patch", "deployments.apps", namespace),
        ("delete", "deployments.apps", namespace),
        ("create", "roles", namespace),
        ("create", "deployments.apps", cluster.NAMESPACE),
        ("create", "deployments.apps", "kube-system"),
    ):
        verify_denied(name, scope, "preview", verb, resource, ns)
    return scope


def template(name: str, scope: Scope) -> Object:
    """Use only the local fixture. Never replay workload annotations into another namespace."""
    stream = cluster.kubectl(
        name, "create", "--dry-run=client", "-f", "infra/workloads/invoice.yaml", "-o", "json"
    )
    # kubectl create prints a stream of JSON documents for a multi-object YAML file.
    decoder = json.JSONDecoder()
    deployments = []
    while stream:
        row, end = decoder.raw_decode(stream)
        if row["kind"] == "Deployment":
            deployments.append(row)
        stream = stream[end:].lstrip()
    if len(deployments) != 1:
        raise Blocked("ambiguous_fixture")
    obj = deployments[0]
    obj["metadata"]["namespace"] = scope.namespace
    return admitted(obj, scope)


class Preview:
    """No API parameter or code path can disable server-side dry run."""

    def __init__(self, client: httpx2.Client, scope: Scope) -> None:
        self.client = client
        self.scope = scope

    def _post(self, obj: Object) -> httpx2.Response:
        return self.client.post(
            f"/apis/apps/v1/namespaces/{self.scope.namespace}/deployments",
            params={"dryRun": "All", "fieldValidation": "Strict"},
            json=obj,
            follow_redirects=False,
        )

    def verify_admission(self, source: Object) -> None:
        # A dry-run denial of a different name proves that the binding has propagated.
        invalid = deepcopy(source)
        invalid["metadata"]["name"] = "denial-probe"
        for _ in range(12):
            response = self._post(invalid)
            if (
                response.status_code in {400, 403, 422}
                and POLICY_MESSAGE in response.text
                and self.scope.namespace in response.text
            ):
                return
            time.sleep(1)
        raise Blocked("admission_guard_unavailable")

    def dry_run(self, obj: Object) -> Object:
        admitted(obj, self.scope)
        response = self._post(obj)
        if response.status_code != 201:
            raise Blocked("dry_run_denied")
        body = response.json()
        if not isinstance(body, dict):
            raise Blocked("invalid_admission_response")
        return body


def empty(name: str, scope: Scope) -> None:
    if cluster.kubectl(name, "-n", scope.namespace, "get", "deployments,pods", "-o", "name"):
        raise Blocked("sandbox_not_empty")


def make_gate(name: str, snapshot: Snapshot, preview: Preview, source: Object) -> Gate:
    def read_live() -> Live:
        scope = scope_for(name, preview.scope.namespace)
        empty(name, scope)
        return Live(
            inventory=inventory.collect(name, bootstrap=False),
            pod=observe.identity(name),
            scope=scope,
        )

    def checked_policy(payload: Object) -> bool:
        if not policy.evaluate(payload):
            return False
        # Repeat the negative control on every recheck. Positive dry runs alone
        # also succeed if the admission policy has disappeared.
        preview.verify_admission(source)
        return True

    return Gate(
        snapshot,
        preview.scope,
        source,
        read_live,
        checked_policy,
        lambda: policy.sha(policy.RULES),
        preview.dry_run,
    )

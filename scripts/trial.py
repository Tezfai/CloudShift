"""Isolated, single-use invoice deployment and teardown. No manifest input from HTTP."""

import json
import re
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final
from uuid import UUID

import httpx2
from pydantic import AwareDatetime
from scripts import (
    cluster,
    cost,
    inventory,
    k6,
    k6_bridge,
    observe,
    plan,
    policy,
    sandbox,
    workstation,
)

from cloudshift import evidence, opencost, study
from cloudshift.experiments import Load, Setup, Trial
from cloudshift.inventory import Object, Record, digest
from cloudshift.safety import (
    Blocked,
    Scope,
    Snapshot,
    Ticket,
    admitted,
    allowed_pair,
    check_source,
    policy_input,
    proposed_manifest,
)
from cloudshift.sizing import MIB, Requests
from cloudshift.trial_store import Ledger
from cloudshift.workstation import Reading

ACCOUNT: Final = "trial-runner"


class CostFault(Record):
    """An incomplete arm has diagnostic counters only. It can never enter a comparison."""

    issue: opencost.AllocationIssue
    metric: str | None
    sample_count: int | None
    expected_samples: int
    window_end: AwareDatetime
    failed_at: AwareDatetime
    measured: int
    errors: int
    dropped: int
    observation_issues: int
    host_samples: tuple[Reading, ...]


class CostFailure(opencost.IncompleteAllocation):
    def __init__(self, fault: CostFault):
        super().__init__("Trial allocation unavailable", fault.issue)
        self.fault = fault


def trial_cost(
    prices: httpx2.Client,
    metrics: httpx2.Client,
    target: opencost.Target,
    seconds: int,
    obs: evidence.Observation,
    load: Load,
    samples: list[Reading],
) -> opencost.CostSnapshot:
    try:
        return opencost.priced_window(
            prices,
            metrics,
            target.namespace,
            int(obs.window_end.timestamp()),
            seconds,
            trial_target=target,
        )
    except opencost.IncompleteAllocation as exc:
        # Only fixed check names may be retained, never selectors, labels or error text.
        keys = opencost.metric_checks(target.node, Decimal(0), Decimal(0), target.namespace)
        raise CostFailure(
            CostFault(
                issue=exc.issue,
                metric=exc.metric if exc.metric in keys else None,
                sample_count=exc.sample_count,
                expected_samples=seconds // evidence.INTERVAL,
                window_end=obs.window_end,
                failed_at=datetime.now(UTC),
                measured=len(load.latencies_ms),
                errors=load.errors,
                dropped=load.dropped,
                observation_issues=len(obs.issues),
                host_samples=tuple(samples),
            )
        ) from None


class PodFault(Record):
    """Sanitized evidence from a pod that could not produce a complete trial."""

    deployment_uid: UUID
    replica_set_uid: UUID
    pod_uid: UUID
    unschedulable: bool
    restarts: int
    oom: bool

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(
            key
            for key, failed in (
                ("unschedulable", self.unschedulable),
                ("oom", self.oom),
                ("restarts", self.restarts > 0),
            )
            if failed
        )


class PodFailure(Blocked):
    def __init__(self, fault: PodFault) -> None:
        super().__init__(fault.reasons[0])
        self.fault = fault


def pod_fault(name: str, scope: Scope, uid: UUID, pod_uid: str | None) -> PodFault | None:
    """Attribute a hard failure only through the owned Deployment → ReplicaSet → Pod chain."""
    check_scope(name, scope)
    data = json.loads(
        cluster.kubectl(name, "-n", scope.namespace, "get", "replicasets,pods", "-o", "json")
    )
    items: list[Object] = data["items"]

    def child(kind: str, parent: str, owner: UUID) -> Object:
        matches = [
            item
            for item in items
            if item["kind"] == kind
            and item["metadata"]["namespace"] == scope.namespace
            and any(
                ref.get("controller") is True and ref["kind"] == parent and ref["uid"] == str(owner)
                for ref in item["metadata"].get("ownerReferences", [])
            )
        ]
        (match,) = matches
        return match

    replica = UUID(child("ReplicaSet", "Deployment", uid)["metadata"]["uid"])
    pod = child("Pod", "ReplicaSet", replica)
    if pod_uid is not None and pod["metadata"]["uid"] != pod_uid:
        return None
    status = pod["status"]
    unschedulable = any(
        c["type"] == "PodScheduled"
        and c["status"] == "False"
        and c.get("reason") == "Unschedulable"
        for c in status.get("conditions", [])
    )
    statuses = status.get("containerStatuses", [])
    if statuses and (len(statuses) != 1 or statuses[0]["name"] != "invoice"):
        return None
    container = statuses[0] if statuses else {}
    fault = PodFault(
        deployment_uid=uid,
        replica_set_uid=replica,
        pod_uid=UUID(pod["metadata"]["uid"]),
        unschedulable=unschedulable,
        restarts=container.get("restartCount", 0),
        oom=any(
            container.get(key, {}).get("terminated", {}).get("reason") == "OOMKilled"
            for key in ("state", "lastState")
        ),
    )
    return fault if fault.reasons else None


@contextmanager
def running(name: str, scope: Scope, uid: UUID) -> Iterator[None]:
    ready = None
    try:
        cluster.kubectl(
            name, "-n", scope.namespace, "rollout", "status", "deployment/invoice", "--timeout=90s"
        )
        ready = observe.identity(name, scope.namespace)
        if ready.workload_uid != str(uid):
            raise Blocked("deployment_replaced")
        if ready.restarts:
            raise Blocked("trial_restarted")
        yield
        if ready != observe.identity(name, scope.namespace):
            raise Blocked("trial_workload_changed")
    except (
        subprocess.SubprocessError,
        RuntimeError,
        KeyError,
        ValueError,
        httpx2.HTTPError,
    ) as exc:
        # Inspect before rollback. An opaque timeout alone is not proof of a regression.
        try:
            fault = pod_fault(name, scope, uid, ready.pod_uid if ready else None)
        except (
            subprocess.SubprocessError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
        ):
            fault = None
        if fault:
            raise PodFailure(fault) from exc
        if ready is None and isinstance(exc, subprocess.SubprocessError):
            raise Blocked("rollout_failed") from exc
        raise


def install(name: str, scope: Scope, requests: Requests) -> None:
    # Only the fixed request pair and one reviewed alternative pass admission.
    if requests.memory_bytes % MIB:
        raise Blocked("invalid_units")
    template = (cluster.ROOT / "infra/experiments/runner.yaml").read_text(encoding="utf-8")
    rendered = (
        template.replace("SANDBOX", scope.namespace)
        .replace("REVIEWED_CPU", f"{requests.cpu_millicores}m")
        .replace("REVIEWED_MEMORY", f"{requests.memory_bytes // MIB}Mi")
    )
    cluster.kubectl(name, "create", "--validate=strict", "-f", "-", stdin=rendered)
    for verb, kind, ns in (
        ("get", "secrets", scope.namespace),
        ("list", "secrets", scope.namespace),
        ("create", "pods", scope.namespace),
        ("update", "deployments.apps", scope.namespace),
        ("patch", "deployments.apps", scope.namespace),
        ("create", "deployments.apps", cluster.NAMESPACE),
        ("create", "deployments.apps", "kube-system"),
    ):
        sandbox.verify_denied(name, scope, ACCOUNT, verb, kind, ns)


def base_path(scope: Scope) -> str:
    return f"/apis/apps/v1/namespaces/{scope.namespace}/deployments"


def strict_preview(client: httpx2.Client, scope: Scope, obj: Object) -> Object:
    preview = sandbox.Preview(client, scope)
    bad = deepcopy(obj)
    bad["spec"]["replicas"] = 2
    for _ in range(10):
        res = client.post(
            base_path(scope), params={"dryRun": "All", "fieldValidation": "Strict"}, json=bad
        )
        if (
            res.status_code in (400, 403, 422)
            and "Only the bounded local invoice trial" in res.text
        ):
            return admitted(preview.dry_run(obj), scope)
        time.sleep(1)
    raise Blocked("runner_policy_unavailable")


def rollback(client: httpx2.Client, scope: Scope, uid: UUID) -> None:
    path = base_path(scope) + "/invoice"
    current = client.get(path)
    if current.status_code == 404:
        return
    if current.status_code != 200 or current.json()["metadata"]["uid"] != str(uid):
        raise Blocked("rollback_identity_changed")
    version = current.json()["metadata"]["resourceVersion"]
    response = client.request(
        "DELETE",
        path,
        json={
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": str(uid), "resourceVersion": version},
            # Foreground deletion needs a controller UPDATE to clear the
            # finalizer. Admission intentionally forbids Deployment updates.
            # Wait separately for the Deployment AND its pods to disappear.
            "propagationPolicy": "Background",
        },
    )
    if response.status_code not in (200, 202, 404):
        raise Blocked("rollback_conflict")


def check_scope(name: str, scope: Scope) -> None:
    if cluster.active_cluster() != name or sandbox.scope_for(name, scope.namespace) != scope:
        raise Blocked("sandbox_identity_changed")


def authorize(
    ledger: Ledger, index: int, ticket: Ticket, snapshot: Snapshot, source: Object, expected: Object
) -> None:
    """Revalidate live identity, OPA, both dry runs and the one active schedule."""
    setup = ledger.setup
    name, scope = setup.cluster, ticket.sandbox
    candidate = snapshot.decision.candidate
    if (
        not candidate
        or candidate.id != ticket.candidate_id
        or setup.review_id != ticket.review_id
        or ticket.experiment_digest != setup.protocol.fingerprint
        or setup.protocol.mode != "controlled"
        or not setup.protocol.v6
        or not setup.protocol.design
        or snapshot.decision.profile != "bursty"
        or snapshot.evidence.traffic.profile != study.PROFILE
        or setup.protocol.script_sha256 != policy.sha(k6.SCRIPT)
        or ticket.policy_digest != policy.sha(policy.RULES)
        or snapshot.evidence.evidence_id != ticket.evidence_id
        or snapshot.workload.manifest_digest != ticket.source_digest
        or candidate.diff != ticket.diff
        or candidate.proposed != setup.proposed
        or candidate.current != setup.current
        or not 0 <= index < len(setup.protocol.order)
    ):
        raise Blocked("experiment_drift")
    changed = proposed_manifest(source, candidate, scope)
    allowed_pair(source, changed, candidate, scope)
    if not policy.evaluate(policy_input(source, changed, candidate, scope)):
        raise Blocked("trial_policy_denied")
    with inventory.scoped_client(name, scope.namespace, "preview") as client:
        preview = sandbox.Preview(client, scope)
        preview.verify_admission(source)
        original = admitted(preview.dry_run(source), scope)
        reviewed = admitted(preview.dry_run(changed), scope)
        allowed_pair(original, reviewed, candidate, scope)
        if digest(reviewed) != ticket.admitted_digest or expected != (
            reviewed if setup.protocol.order[index] == "candidate" else original
        ):
            raise Blocked("trial_dry_run_changed")
        gate = sandbox.make_gate(name, snapshot, preview, source)
        check_source(snapshot, gate.read_live(), scope)
    if policy.sha(policy.RULES) != ticket.policy_digest:
        raise Blocked("policy_changed")
    ledger.claim(index)


@contextmanager
def deployed(
    name: str,
    scope: Scope,
    *,
    grant: tuple[Ledger, int, Ticket, Snapshot] | None = None,
    baseline_digest: str,
) -> Iterator[None]:
    """Create once. Unknown write outcome aborts the run and triggers whole-cluster teardown."""
    check_scope(name, scope)
    sandbox.empty(name, scope)
    source = sandbox.template(name, scope)
    obj = source
    if grant is not None:
        ledger, index, ticket, snapshot = grant
        if (
            ledger.setup.cluster != name
            or scope != ticket.sandbox
            or not snapshot.decision.candidate
        ):
            raise Blocked("wrong_target")
        if ledger.setup.protocol.order[index] == "candidate":
            obj = proposed_manifest(source, snapshot.decision.candidate, scope)
    uid = None
    try:
        with inventory.scoped_client(name, scope.namespace, ACCOUNT) as client:
            expected = strict_preview(client, scope, obj)
            if grant is not None:
                authorize(*grant, source, expected)
            else:
                # The unattended path accepts only a byte-equivalent copy of
                # the original fixture after reversing namespace relocation.
                live = plan.invoice(inventory.collect(name, bootstrap=False))
                original = {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": "invoice",
                    "namespace": cluster.NAMESPACE,
                    "labels": expected["metadata"].get("labels", {}),
                    "spec": expected["spec"],
                }
                if digest(original) != baseline_digest or live.manifest_digest != baseline_digest:
                    raise Blocked("unreviewed_change")
            response = client.post(base_path(scope), params={"fieldValidation": "Strict"}, json=obj)
            if response.status_code != 201:
                raise Blocked("trial_create_denied")
            body = response.json()
            uid = UUID(body["metadata"]["uid"])
            if admitted(body, scope) != expected:
                raise Blocked("persisted_spec_drift")
        with running(name, scope, uid):
            yield
    finally:
        if uid is not None:
            check_scope(name, scope)
            with inventory.scoped_client(name, scope.namespace, ACCOUNT) as cleanup:
                rollback(cleanup, scope, uid)
            for _ in range(45):
                if not cluster.kubectl(
                    name, "-n", scope.namespace, "get", "deployments,pods", "-o", "name"
                ):
                    break
                time.sleep(1)
            sandbox.empty(name, scope)


def invoice_port(name: str) -> int:
    """Accept one loopback-only host mapping on the registered kind worker."""
    if name != cluster.active_cluster():
        raise Blocked("wrong_target")
    address = cluster.run("docker", "port", f"{name}-worker", "30080/tcp")
    match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{3,4})", address)
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise Blocked("invalid_trial_port")
    return int(match[1])


def measure(setup: Setup, index: int, runner: Path | k6_bridge.Runner) -> Trial:
    name, ns, p = setup.cluster, setup.namespace, setup.protocol
    if not p.v6 or not isinstance(runner, k6_bridge.Runner) or not 0 <= index < len(p.order):
        raise Blocked("wrong_protocol")
    identity = observe.identity(name, ns)
    if identity.image_id != setup.image_id or identity.restarts:
        raise Blocked("trial_image_or_restart")
    with (
        observe.forward(name) as prom,
        observe.forward(name, "opencost", 9003) as oc,
        httpx2.Client(base_url=prom, timeout=6, trust_env=False) as metrics,
        httpx2.Client(base_url=oc, timeout=10, trust_env=False) as prices,
    ):
        cost.wait_for_prices(name, metrics)
        # The measured phase begins and ends on the OpenCost minute grid.
        # Docker and kubectl can take seconds to report host state on a busy
        # machine. Finish those calls before choosing the immutable start time.
        first = plan.worker(name)
        measure_start = ((int(time.time()) + p.warmup + 18) // 60 + 1) * 60
        start = measure_start - p.warmup
        end = measure_start + p.seconds
        print(
            f"Trial {index + 1}/{len(p.order)} {p.order[index]}, mean {p.rate} requests/s",
            flush=True,
        )
        with workstation.monitor(True, measure_start, p.seconds) as samples:
            load = k6_bridge.run(runner, name, start, p)
            time.sleep(max(0, end + 11 - time.time()))
        obs = evidence.collect(
            metrics, identity, end, seconds=p.seconds, namespace=ns, source_cpu=p.v6
        )
        target = opencost.Target(
            cluster=name, node=setup.worker, namespace=ns, pod=identity.pod, container="invoice"
        )
        allocation = trial_cost(prices, metrics, target, p.seconds, obs, load, samples)
        last = plan.worker(name)
    if observe.identity(name, ns) != identity:
        raise Blocked("trial_identity_changed")
    events = json.loads(
        cluster.kubectl(
            name,
            "-n",
            ns,
            "get",
            "events",
            "--field-selector=reason=FailedScheduling",
            "-o",
            "json",
        )
    )
    unschedulable = any(i["involvedObject"].get("uid") == identity.pod_uid for i in events["items"])
    return Trial(
        index=index,
        arm=p.order[index],
        run_id=setup.run_id,
        protocol_digest=p.fingerprint,
        load=load,
        observation=obs,
        host=plan.capacity(first, last),
        windows_samples=tuple(samples) if p.monitor_windows else (),
        linux_samples=tuple(samples) if p.version == "invoice-paired-v6-linux" else (),
        cost=allocation,
        unschedulable=unschedulable,
    )

"""Synthetic inputs only. No live Kubernetes access or valid human approvals."""

from copy import deepcopy
from uuid import uuid4

from tests.planning_data import example, fixture_spec

from cloudshift import study
from cloudshift.inventory import Object
from cloudshift.planner import analyze
from cloudshift.safety import Gate, Live, Scope, Snapshot


def fixture_gate(*, batch: bool = False) -> Gate:
    scan, item, data = example(source_cpu=batch)
    if batch:
        data.traffic.profile = study.PROFILE
    scope = Scope(namespace="finops-test-0123456789abcdef", uid=uuid4())
    snapshot = Snapshot(
        workload=item,
        evidence=data,
        decision=analyze(item, data, "bursty" if batch else "stable", scan.collected_at),
    )
    before: Object = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "invoice", "namespace": scope.namespace},
        "spec": fixture_spec(),
    }
    live = Live(inventory=scan, pod=data.observation.workload, scope=scope)
    return Gate(
        snapshot,
        scope,
        before,
        lambda: live.model_copy(deep=True),
        lambda _: True,
        lambda: "1" * 64,
        deepcopy,
    )

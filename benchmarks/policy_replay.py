"""Offline OPA measurement. Produces decisions only and cannot authorize a deployment."""

import json
import subprocess
from copy import deepcopy
from uuid import UUID

from scripts import policy
from scripts.cluster import tool_environment

from cloudshift import safety
from cloudshift.inventory import Object, digest
from cloudshift.planner import Candidate, Review
from cloudshift.services import unique_fields
from cloudshift.sizing import MIB

CONTROLS = ("wrong_image", "outside_namespace", "automount", "replica_edit")
QUERY = "{k: ok | some k, item in input; ok := data.cloudshift.requests.allow with input as item}"


def examples(candidate: Candidate) -> dict[str, Object]:
    """Minimal local test fixture containing the fields checked by the actual Rego policy."""
    scope = safety.Scope(
        namespace="finops-test-" + candidate.id[:16], uid=UUID(hex=candidate.id[:32])
    )
    req = candidate.current
    container = {
        "name": "invoice",
        "image": "cloudshift.local/invoice:v3",
        "securityContext": {"allowPrivilegeEscalation": False},
        "resources": {
            "requests": {"cpu": f"{req.cpu_millicores}m", "memory": f"{req.memory_bytes // MIB}Mi"}
        },
    }
    before: Object = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"namespace": scope.namespace, "name": "invoice"},
        "spec": {
            "replicas": 1,
            "template": {
                "spec": {"automountServiceAccountToken": False, "containers": [container]}
            },
        },
    }
    after = safety.proposed_manifest(before, candidate, scope)
    safety.allowed_pair(before, after, candidate, scope)
    pair = safety.policy_input(before, after, candidate, scope)
    samples = {"clean": pair, **{k: deepcopy(pair) for k in CONTROLS}}
    for side in ("before", "after"):
        samples["outside_namespace"][side]["metadata"]["namespace"] = "other"
        samples["automount"][side]["spec"]["template"]["spec"]["automountServiceAccountToken"] = (
            True
        )
        samples["wrong_image"][side]["spec"]["template"]["spec"]["containers"][0]["image"] = "other"
    samples["outside_namespace"]["namespace"] = "other"
    samples["replica_edit"]["after"]["spec"]["replicas"] = 2
    return samples


def evaluate(inputs: dict[str, Object]) -> dict[str, bool]:
    # A subprocess error must not count as a successful rejection.
    result = subprocess.run(
        [
            str(policy.binary()),
            "eval",
            "--fail",
            "--strict-builtin-errors",
            "--format=raw",
            "--stdin-input",
            "--data",
            str(policy.RULES),
            QUERY,
        ],
        input=json.dumps(inputs, allow_nan=False).encode(),
        capture_output=True,
        check=True,
        timeout=60,
        env=tool_environment(),
    )
    output = json.loads(result.stdout, object_pairs_hook=unique_fields)
    if (
        not isinstance(output, dict)
        or output.keys() != inputs.keys()
        or any(type(v) is not bool for v in output.values())
    ):
        raise ValueError("Incomplete policy evaluation")
    return output


def replay(plans: dict[str, Review]) -> tuple[dict[str, bool], dict[str, object]]:
    batch = {}
    for key, plan in plans.items():
        plan.verify(plan.workload.scan_id)
        if candidate := plan.decision.candidate:
            batch.update({f"{key}/{kind}": v for kind, v in examples(candidate).items()})
    decisions = evaluate(batch)
    clean = {k.split("/")[0]: v for k, v in decisions.items() if k.endswith("/clean")}
    return clean, {
        "opa": policy.VERSION,
        "rego": policy.sha(policy.RULES),
        "payload_digest": digest(batch),
        "outcomes": decisions,
        "clean_allowed": sum(clean.values()),
        "proposals": len(clean),
        "negative_controls": len(decisions) - len(clean),
        "negative_denied": sum(not v for k, v in decisions.items() if not k.endswith("/clean")),
    }

"""Synthetic admission and failure cases, separate from the disposable cluster smoke."""

import json
import secrets
import subprocess
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr, ValidationError
from scripts import policy, recovery, safety, sandbox
from tests.safety_data import fixture_gate

from cloudshift.approval import ReviewSession
from cloudshift.config import ReviewSettings
from cloudshift.inventory import Object
from cloudshift.safety import Blocked, Scope, allowed_pair, proposed_manifest


@pytest.mark.parametrize(
    "name",
    [
        "kube-system",
        "finops-bench",
        "finops-test-",
        "finops-test-abc",
        "finops-test-0123456789abcdef/other",
        "finops-test-ABCDEF0123456789",
        "default",
    ],
)
def test_scope_is_exact(name: str) -> None:
    with pytest.raises(ValidationError):
        Scope(namespace=name, uid=uuid4())


@pytest.mark.parametrize(
    "field",
    [
        "image",
        "resources",
        "command",
        "args",
        "env",
        "envFrom",
        "volumeMounts",
        "securityContext",
        "serviceAccountName",
        "volumes",
        "hostNetwork",
        "initContainers",
        "replicas",
        "namespace",
        "kind",
        "annotations",
        "limits",
        "extra_container",
        "extra_resource",
        "missing_requests",
    ],
)
def test_no_field_outside_two_request_leaves_can_change(field: str) -> None:
    gate = fixture_gate()
    candidate = gate.snapshot.decision.candidate
    assert candidate
    before = gate.baseline
    after = proposed_manifest(before, candidate, gate.scope)
    pod = after["spec"]["template"]["spec"]
    app = pod["containers"][0]
    if field == "kind":
        after[field] = "NetworkPolicy"
    elif field == "replicas":
        after["spec"][field] = 2
    elif field in {"namespace", "annotations"}:
        after["metadata"][field] = "changed"
    elif field in {"volumes", "hostNetwork", "serviceAccountName", "initContainers"}:
        pod[field] = "changed"
    elif field == "limits":
        app["resources"]["limits"]["cpu"] = "50m"
    elif field == "extra_container":
        pod["containers"].append(deepcopy(app))
    elif field == "extra_resource":
        app["resources"]["requests"]["gpu"] = "1"
    elif field == "missing_requests":
        app["resources"].pop("requests")
    else:
        app[field] = "changed"
    with pytest.raises(Blocked, match="forbidden_field"):
        allowed_pair(before, after, candidate, gate.scope)


def test_review_binds_the_displayed_cost_and_usage_evidence() -> None:
    gate = fixture_gate()
    ticket = gate.prepare()
    basis = ticket.basis
    assert basis and basis.derivation.cpu_peak_m == 100
    assert basis.estimate.potential_reduction_hourly_usd > 0
    changed = ticket.model_copy(
        update={"basis": basis.model_copy(update={"latency_p95_seconds": 0})}
    )
    assert changed.review_id != ticket.review_id
    with pytest.raises(Blocked, match="review_changed"):
        gate.recheck(changed)


def test_policy_denial_prevents_all_admission_calls() -> None:
    gate = fixture_gate()
    gate.policy = lambda _: False
    dry_run = Mock()
    gate.dry_run = dry_run
    with pytest.raises(Blocked, match="policy_denied"):
        gate.prepare()
    dry_run.assert_not_called()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("target", ["version", "namespace_uid", "pod_uid", "retired"])
def test_state_checked_on_both_sides_of_admission(when: str, target: str) -> None:
    gate = fixture_gate()
    original = gate.read_live()
    changed = original.model_copy(deep=True)
    if target == "namespace_uid":
        changed = changed.model_copy(
            update={"scope": changed.scope.model_copy(update={"uid": uuid4()})}
        )
    elif target == "version":
        item = changed.inventory.workloads[0]
        changed.inventory.workloads[0] = item.model_copy(update={"resource_version": "v2"})
    elif target == "pod_uid":
        changed.pod.pod_uid = str(uuid4())
    else:
        changed.inventory.workloads.clear()
    gate.read_live = Mock(side_effect=[changed] if when == "before" else [original, changed])
    with pytest.raises(Blocked, match="live_state_changed"):
        gate.prepare()


def test_expired_or_altered_proposal_never_reaches_policy() -> None:
    gate = fixture_gate()
    gate.clock = lambda: gate.snapshot.workload.collected_at + timedelta(minutes=6)
    with pytest.raises(Blocked, match="stale_or_invalid_plan"):
        gate.prepare()
    gate = fixture_gate()
    result = gate.snapshot.decision
    candidate = result.candidate
    assert candidate
    altered = result.model_copy(
        update={"candidate": candidate.model_copy(update={"diff": "wrong"})}
    )
    gate.snapshot = gate.snapshot.model_copy(update={"decision": altered})
    with pytest.raises(Blocked, match="stale_or_invalid_plan"):
        gate.prepare()


@pytest.mark.parametrize("both", [True, False])
def test_unexpected_admission_changes_are_rejected(both: bool) -> None:
    gate = fixture_gate()

    def inject(obj: Object) -> Object:
        result = deepcopy(obj)
        app = result["spec"]["template"]["spec"]["containers"][0]
        if both or app["resources"]["requests"]["cpu"] == "250m":
            app["image"] = "unexpected"
        return result

    gate.dry_run = inject
    with pytest.raises(Blocked, match=r"admission_changed_source|forbidden_field"):
        gate.prepare()


def test_review_bound_to_policy_diff_and_deadline() -> None:
    gate = fixture_gate()
    ticket = gate.prepare()
    gate.recheck(ticket)
    assert ticket.diff.startswith("@@ containers") and ticket.policy_digest == "1" * 64
    with pytest.raises(Blocked, match="review_changed"):
        gate.recheck(ticket.model_copy(update={"diff": "other"}))
    gate.policy_digest = lambda: "2" * 64
    with pytest.raises(Blocked, match="review_changed"):
        gate.recheck(ticket)
    gate.clock = lambda: ticket.expires_at
    with pytest.raises(Blocked, match="review_expired"):
        gate.recheck(ticket)


@pytest.mark.parametrize(
    ("code", "out"), [(1, "true"), (0, "undefined"), (0, "false"), (0, ""), (0, "true\ntrue")]
)
def test_opa_process_must_return_explicit_allow(code: int, out: str) -> None:
    with (
        patch.object(policy, "binary", return_value=Path("opa")),
        patch.object(
            subprocess, "run", return_value=subprocess.CompletedProcess([], code, out, "")
        ),
    ):
        assert not policy.evaluate({})


def test_missing_policy_binary_denies() -> None:
    with patch.object(policy, "binary", side_effect=OSError):
        assert not policy.evaluate({})


def test_live_rechecks_do_not_reapply_inventory_permissions() -> None:
    gate = fixture_gate()
    live = gate.read_live()
    name = live.inventory.cluster.name
    with (
        httpx2.Client(trust_env=False) as client,
        patch("scripts.sandbox.scope_for", return_value=gate.scope),
        patch("scripts.sandbox.empty"),
        patch("scripts.sandbox.observe.identity", return_value=live.pod),
        patch("scripts.inventory.scoped_client"),
        patch("scripts.inventory.capture", return_value=live.inventory),
        patch("scripts.inventory.kubectl", return_value=str(live.inventory.cluster.id)) as command,
    ):
        preview = sandbox.Preview(client, gate.scope)
        operator = sandbox.make_gate(name, gate.snapshot, preview, gate.baseline)
        assert operator.read_live() == live
        command.assert_called_once_with(
            name, "get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}"
        )


def test_missing_admission_policy_blocks_an_existing_review() -> None:
    gate = fixture_gate()
    live = gate.read_live()
    preview = Mock(spec=sandbox.Preview)
    preview.scope = live.scope
    preview.dry_run.side_effect = deepcopy
    preview.verify_admission.side_effect = [None, Blocked("admission_guard_unavailable")]
    with (
        patch.object(policy, "evaluate", return_value=True),
        patch.object(policy, "sha", return_value="1" * 64),
    ):
        operator = sandbox.make_gate(
            live.inventory.cluster.name, gate.snapshot, preview, gate.baseline
        )
        operator.read_live = gate.read_live
        ticket = operator.prepare()
        with pytest.raises(Blocked, match="admission_guard_unavailable"):
            operator.recheck(ticket)
    assert preview.verify_admission.call_count == 2
    assert preview.dry_run.call_count == 2


def test_multi_document_fixture_selects_one_deployment() -> None:
    gate = fixture_gate()
    stream = "\n".join(
        json.dumps(obj) for obj in [{"kind": "Namespace"}, gate.baseline, {"kind": "Service"}]
    )
    with patch("scripts.sandbox.cluster.kubectl", return_value=stream):
        assert sandbox.template("local", gate.scope) == gate.baseline
    with (
        patch("scripts.sandbox.cluster.kubectl", return_value=stream + stream),
        pytest.raises(Blocked, match="ambiguous_fixture"),
    ):
        sandbox.template("local", gate.scope)


@pytest.mark.parametrize("status", [201, 403, 422, 307])
def test_admission_calls_are_strict_dry_runs_only(status: int) -> None:
    gate = fixture_gate()

    def handler(req: httpx2.Request) -> httpx2.Response:
        assert req.method == "POST"
        assert req.url.path == f"/apis/apps/v1/namespaces/{gate.scope.namespace}/deployments"
        assert dict(req.url.params) == {"dryRun": "All", "fieldValidation": "Strict"}
        return httpx2.Response(status, json=gate.baseline)

    with httpx2.Client(transport=httpx2.MockTransport(handler), base_url="https://test") as client:
        preview = sandbox.Preview(client, gate.scope)
        if status == 201:
            assert preview.dry_run(gate.baseline) == gate.baseline
        else:
            with pytest.raises(Blocked, match="dry_run_denied"):
                preview.dry_run(gate.baseline)


def test_short_reviewer_secret_cannot_leak_from_config() -> None:
    marker = secrets.token_hex(7)
    with pytest.raises(ValidationError) as exc:
        ReviewSettings(
            approval_token=SecretStr(marker),
            approval_reviewer="local",
            approval_database_url=SecretStr("postgresql://localhost/test"),
        )
    assert marker not in str(exc.value)


@pytest.mark.parametrize(
    ("codes", "state", "starts", "failure"),
    [
        ([0], "pending", 1, None),
        ([1, 0], "pending", 2, None),
        ([1, 0], "approved", 2, None),
        ([1, 1], "pending", 2, "review_worker_stopped"),
        ([2], "pending", 1, "review_worker_stopped"),
        ([130], "pending", 1, "review_worker_stopped"),
        ([1], "cancelled", 1, "review_not_resumable"),
        ([1], "expired", 1, "review_not_resumable"),
        ([1], "consumed", 1, "review_not_resumable"),
    ],
)
def test_supervisor_restarts_only_the_same_review(
    codes: list[int], state: str, starts: int, failure: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Mock(spec=ReviewSession)
    session.ticket = fixture_gate().prepare()
    session.history.return_value.status = state
    token = secrets.token_urlsafe(32)
    session.settings = ReviewSettings(
        approval_reviewer="fixture",
        approval_token=SecretStr(token),
        approval_database_url=SecretStr("postgresql://localhost/fixture"),
    )
    excluded = (
        "INVENTORY_DATABASE_URL",
        "DATABASE_URL",
        "KUBECONFIG",
        "OPENAI_API_KEY",
        "GH_TOKEN",
    )
    for key in excluded:
        monkeypatch.setenv(key, "unrelated")
    with patch("scripts.safety.subprocess.run") as start:
        start.side_effect = [subprocess.CompletedProcess([], code) for code in codes]
        if failure:
            with pytest.raises(Blocked, match=failure):
                safety.supervise(session)
        else:
            safety.supervise(session)
    assert start.call_count == starts
    for call in start.call_args_list:
        assert call.args[0][1:] == ["-m", "scripts.safety", "resume", session.ticket.review_id]
        assert token not in str(call.args)
        env = call.kwargs["env"]
        assert not set(excluded).intersection(env)
        assert env["APPROVAL_REVIEWER"] == "fixture" and env["APPROVAL_TOKEN"] == token
    session.decide.assert_not_called()
    session.consume.assert_not_called()
    session.claim.assert_not_called()


def test_preview_worker_cannot_reopen_a_controlled_experiment() -> None:
    gate = fixture_gate()
    gate.experiment_digest = "2" * 64
    session = Mock(spec=ReviewSession)
    session.ticket = gate.prepare()
    with (
        patch("scripts.safety.load_ticket", return_value=session.ticket),
        patch("scripts.safety.cluster.active_cluster") as cluster,
        patch("scripts.safety.subprocess.run") as run,
    ):
        with pytest.raises(Blocked, match="preview_only"):
            safety.resume(Mock(spec=ReviewSettings), session.ticket.review_id)
        with pytest.raises(Blocked, match="preview_only"):
            safety.supervise(session)
        cluster.assert_not_called()
        run.assert_not_called()


def test_no_recovery_with_wrong_cluster_or_expired_ticket() -> None:
    ticket = fixture_gate().prepare()
    with (
        patch("scripts.safety.load_ticket", return_value=ticket),
        patch("scripts.safety.cluster.active_cluster", return_value="other") as active,
        patch("scripts.safety.cluster.run") as command,
    ):
        with pytest.raises(Blocked, match="wrong_cluster"):
            safety.resume(Mock(spec=ReviewSettings), ticket.review_id)
        with (
            patch("scripts.safety.utcnow", return_value=ticket.expires_at),
            pytest.raises(Blocked, match="review_expired"),
        ):
            safety.resume(Mock(spec=ReviewSettings), ticket.review_id)
        active.assert_called_once()
        command.assert_not_called()


@pytest.mark.parametrize("case", ["ok", "clean_return", "failed_exit", "drift", "second_failure"])
def test_fault_injection_requires_confirmed_interruption_and_stable_checkpoint(case: str) -> None:
    session = Mock(spec=ReviewSession)
    session.ticket = fixture_gate().prepare()
    session.settings = ReviewSettings(
        approval_reviewer="recovery-check",
        approval_token=SecretStr(secrets.token_urlsafe(32)),
        approval_database_url=SecretStr("postgresql://localhost/fixture"),
    )
    original = Mock(status="pending", decision=None, consumed_at=None, cancelled_at=None)
    session.history.return_value = original
    if case == "drift":
        session.history.side_effect = [original, Mock(status="cancelled")]
    workspaces: list[Path] = []

    def run(
        args: list[str], *, cwd: Path, env: dict[str, str], check: bool
    ) -> subprocess.CompletedProcess[str]:
        stage = "cancel" if workspaces else "interrupt"
        assert args[-3:] == [session.ticket.review_id, "--probe", stage]
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
        assert all(not item.exists() for item in workspaces)
        directory = Path(env["TEMP"])
        workspaces.append(directory)
        # A worker that exits abruptly cannot clean its private files.
        (directory / "worker-marker").touch()
        if stage == "interrupt":
            code = {"clean_return": 0, "failed_exit": 1}.get(case, recovery.INTERRUPTED)
        else:
            code = 1 if case == "second_failure" else 0
        return subprocess.CompletedProcess(args, code)

    with (
        patch("scripts.safety.subprocess.run", side_effect=run),
        patch("scripts.recovery.verify_withdrawal") as verify,
    ):
        if case == "ok":
            safety.supervise(session, check_recovery=True)
            verify.assert_called_once_with(session, original)
        else:
            error = (
                "review_worker_stopped" if case == "second_failure" else "interruption_not_verified"
            )
            with pytest.raises(Blocked, match=error):
                safety.supervise(session, check_recovery=True)
            verify.assert_not_called()
    assert len(workspaces) == (2 if case in ("ok", "second_failure") else 1)
    assert all(not item.exists() for item in workspaces)
    session.decide.assert_not_called()
    session.claim.assert_not_called()


def test_recovery_probe_refuses_the_operator_and_controlled_reviews() -> None:
    session = Mock(spec=ReviewSession)
    session.settings = Mock(approval_reviewer="operator")
    session.ticket = fixture_gate().prepare()
    with pytest.raises(Blocked, match="not_recovery_preview"):
        recovery.pending(session)
    session.settings.approval_reviewer = "recovery-check"
    session.ticket = session.ticket.model_copy(update={"experiment_digest": "1" * 64})
    with pytest.raises(Blocked, match="not_recovery_preview"):
        recovery.pending(session)
    session.history.assert_not_called()

"""Offline comparisons, failure injection and safety controls. No human grant."""

import json
import secrets
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx2
import pytest
from pydantic import SecretStr, TypeAdapter
from scripts import experiment, k6, observe, plan, policy, sandbox, trial
from scripts.trial_audit import diagnostics
from tests.safety_data import fixture_gate
from tests.trial_data import PROTOCOL, protocol_v6, setup_for, trials

from cloudshift.approval import Receipt, Recommendation, ReviewHistory, ReviewSession
from cloudshift.experiments import Protocol, Setup, Trial, evaluate, paired
from cloudshift.safety import Blocked, Scope, proposed_manifest
from cloudshift.trial_store import Ledger
from cloudshift.workstation import Reading


@pytest.fixture
def saved_comparison(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> tuple[Path, Setup, list[Trial]]:
    """Synthetic records in a temporary directory, with no live credential or database."""
    # Leave room for the 64-character run ID on Windows with long temporary paths.
    tmp_path = tmp_path_factory.mktemp("run")
    monkeypatch.setattr(experiment, "ROOT", tmp_path)
    batch = getattr(request, "param", "") == "batch"
    gate = fixture_gate(batch=batch)
    protocol = PROTOCOL
    if batch:
        pilot_p = protocol_v6().model_copy(update={"mode": "calibration", "design": None})
        pilot = setup_for(gate.prepare()).model_copy(
            update={
                "protocol": pilot_p,
                "prepared_at": datetime.now(UTC) - timedelta(hours=3),
                "cluster_id": uuid4(),
                "namespace_uid": uuid4(),
                "review_id": None,
                "candidate_id": None,
                "proposed": None,
            }
        )
        _, samples = trials(pilot, age=timedelta(hours=3))
        prior = tmp_path / pilot.run_id
        prior.mkdir()
        experiment.save(prior / "setup.json", pilot)
        for r in samples:
            experiment.save(prior / f"{r.index:02d}.trial.json", r)
        experiment.save(prior / "verdict.json", evaluate(pilot, samples))
        assert pilot_p.host_digest
        design = experiment.latest_design(pilot_p.host_digest, pilot_p.script_sha256)
        protocol = protocol_v6().model_copy(update={"design": design})
    gate.experiment_digest = protocol.fingerprint
    ticket = gate.prepare()
    setup, rows = trials(setup_for(ticket).model_copy(update={"protocol": protocol}))
    pending = Recommendation(
        ticket=ticket, review_id=ticket.review_id, decision=None, expired=False, status="pending"
    )
    receipt = Receipt(
        id=uuid4(),
        review_id=ticket.review_id,
        reviewer="fixture",
        action="approve-experiment",
        decided_at=ticket.issued_at,
        expires_at=ticket.expires_at,
    )
    approved = pending.model_copy(update={"decision": receipt, "status": "approved"})
    report = plan.Review(reviewed_at=ticket.issued_at, **gate.snapshot.model_dump())
    monkeypatch.setattr(plan, "report_path", lambda scan_id: tmp_path / f"{scan_id}.plan.json")
    if batch:
        start = report.evidence.observation.window_start
        readings = tuple(
            Reading(
                at=start + timedelta(seconds=t),
                total_ticks=t * 100,
                idle_ticks=t * 90,
                memory_fraction=0.60,
            )
            for t in range(0, 121, 5)
        )
        (tmp_path / f"{ticket.scan_id}.host.json").write_bytes(
            TypeAdapter(tuple[Reading, ...]).dump_json(readings)
        )
    directory = tmp_path / setup.run_id
    directory.mkdir()
    experiment.save(plan.report_path(ticket.scan_id), report)
    experiment.save(directory / "pending.review.json", pending)
    experiment.save(directory / "decision.review.json", approved)
    experiment.save(
        directory / "claimed.review.json", approved.model_copy(update={"status": "consumed"})
    )
    if batch:
        history = ReviewHistory(
            review_id=ticket.review_id,
            candidate_id=ticket.candidate_id,
            reviewer=receipt.reviewer,
            issued_at=ticket.issued_at,
            opened_at=ticket.issued_at,
            expires_at=ticket.expires_at,
            decision=receipt,
            consumed_at=receipt.decided_at,
            cancelled_at=None,
            expired=False,
            status="consumed",
        )
        experiment.save(directory / "review.workflow.json", history)
    experiment.save(directory / "setup.json", setup)
    for t in rows:
        experiment.save(directory / f"{t.index:02d}.trial.json", t)
    experiment.save(directory / "verdict.json", evaluate(setup, rows))
    return directory, setup, rows


@pytest.mark.parametrize("saved_comparison", ["batch"], indirect=True)
def test_v6_replay_requires_plan_host_record_and_pilot(
    saved_comparison: tuple[Path, Setup, list[Trial]],
) -> None:
    directory, setup, rows = saved_comparison
    assert setup.protocol.v6 and setup.protocol.design
    result = experiment.replay(setup.run_id)
    assert result == evaluate(setup, rows) and result.status == "accepted"
    host_file = next(directory.parent.glob("*.host.json"))
    original = host_file.read_bytes()
    samples = json.loads(original)
    samples[10]["memory_fraction"] = 0.90
    host_file.write_text(json.dumps(samples))
    with pytest.raises(ValueError, match="invalid_planning_reserve"):
        experiment.replay(setup.run_id)
    host_file.write_bytes(original)
    (directory.parent / setup.protocol.design.calibration_id / "03.fault.json").touch()
    with pytest.raises(ValueError, match="did not reproduce"):
        experiment.replay(setup.run_id)


@pytest.mark.parametrize("saved_comparison", ["batch"], indirect=True)
def test_v6_replay_requires_a_consistent_single_use_checkpoint(
    saved_comparison: tuple[Path, Setup, list[Trial]],
) -> None:
    directory, setup, _ = saved_comparison
    path = directory / "review.workflow.json"
    original = json.loads(path.read_bytes())
    for key, value in (
        ("candidate_id", "0" * 64),
        ("reviewer", "different"),
        ("decision", None),
        ("consumed_at", original["expires_at"]),
        ("opened_at", original["expires_at"]),
        ("cancelled_at", original["issued_at"]),
    ):
        path.write_text(json.dumps({**original, key: value}), encoding="utf8")
        with pytest.raises(ValueError, match="Inconsistent review checkpoint"):
            experiment.replay(setup.run_id)
    path.rename(directory / "other.workflow.json")
    with pytest.raises(FileNotFoundError):
        experiment.replay(setup.run_id)


def test_paired_cost_and_precision_are_reproducible(
    saved_comparison: tuple[Path, Setup, list[Trial]],
) -> None:
    directory, setup, rows = saved_comparison
    verdict = evaluate(setup, rows)
    assert verdict.status == "accepted" and verdict.allocation_reduction_pct == 50
    assert verdict.candidate_slo_fraction == 1 and verdict.billed_savings is None
    assert verdict.p95_regression and verdict.p95_regression.upper95_pct == 0
    assert verdict.p99_regression and verdict.p99_regression.pairs == 5
    assert experiment.replay(setup.run_id) == verdict
    with pytest.raises(FileExistsError):
        experiment.save(directory / "setup.json", setup)
    with pytest.raises(ValueError):
        experiment.replay("../other")
    with pytest.raises(ValueError, match="reproduce"):
        (directory / "verdict.json").write_text(
            verdict.model_copy(update={"status": "rejected"}).model_dump_json()
        )
        experiment.replay(setup.run_id)


@pytest.mark.parametrize("case", ["unclaimed", "receipt", "expired", "reuse", "plan"])
def test_replay_checks_the_review_even_when_aggregate_results_match(
    saved_comparison: tuple[Path, Setup, list[Trial]], case: str
) -> None:
    directory, setup, rows = saved_comparison
    path = directory / "claimed.review.json"
    record = json.loads(path.read_bytes())
    if case == "unclaimed":
        record["status"] = "approved"
    if case == "receipt":
        record["decision"]["id"] = str(uuid4())
    if case == "expired":
        record["expired"] = True
    if case == "reuse":
        path = directory / "01.trial.json"
        record = json.loads(path.read_bytes())
        record["observation"]["workload"]["workload_uid"] = rows[
            0
        ].observation.workload.workload_uid
    if case == "plan":
        path = next(directory.parent.glob("*.plan.json"))
        record = json.loads(path.read_bytes())
        record["decision"]["reasons"] = ["altered"]
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError)):
        experiment.replay(setup.run_id)


def test_review_and_fixture_cannot_be_swapped_between_runs() -> None:
    setup, rows = trials()
    for key, replacement in (
        ("review_id", "0" * 64),
        ("namespace_uid", uuid4()),
        ("host_cpus", setup.host_cpus + 1),
        ("source_digest", "f" * 64),
    ):
        other = setup.model_copy(update={key: replacement})
        assert other.run_id != setup.run_id
        assert evaluate(other, rows).reasons == ("wrong_experiment",)
    legacy = PROTOCOL.model_copy(update={"version": "invoice-paired-v1"})
    previous = setup.model_copy(update={"protocol": legacy})
    assert evaluate(previous, rows).reasons == ("obsolete_protocol",)


@pytest.mark.parametrize(
    "version",
    [
        "invoice-paired-v2",
        "invoice-paired-v3",
        "invoice-paired-v4",
        "invoice-paired-v5-loopback",
        "invoice-paired-v5-windows",
        "invoice-paired-v5-bridge",
    ],
)
def test_old_schedules_can_only_be_replayed(version: str) -> None:
    legacy = PROTOCOL.model_copy(update={"version": version})
    gate = fixture_gate()
    gate.experiment_digest = legacy.fingerprint
    ticket = gate.prepare()
    setup = setup_for(ticket).model_copy(update={"protocol": legacy})
    _, rows = trials(setup)
    assert evaluate(setup, rows).status == "accepted"
    ledger = Ledger(SecretStr("fixture"), setup)
    session = Mock(spec=ReviewSession)
    session.ticket = ticket
    with patch.object(ledger, "_connect") as connect:
        with pytest.raises(Blocked, match="wrong_experiment"):
            ledger.begin(session, uuid4())
        session.consume.assert_not_called()
        with pytest.raises(Blocked, match="invalid_trial"):
            ledger.claim(0)
        connect.assert_not_called()
    with pytest.raises(Blocked, match="wrong_protocol"):
        experiment.controlled(setup.cluster, gate.scope, Path("unused"), legacy)
    with pytest.raises(Blocked, match="baseline_only"):
        experiment.baseline(
            setup.cluster, gate.scope, Path("unused"), legacy.model_copy(update={"mode": "smoke"})
        )
    # v5 files have valid timing metadata. Keep the offline parser available.
    if not legacy.timed:
        with pytest.raises(k6.LoadFailure, match="obsolete_protocol"):
            k6.parse(Path("unused"), 60, legacy)
    with pytest.raises(Blocked, match="wrong_protocol"):
        trial.measure(setup, 0, Path("unused"))


@pytest.mark.parametrize("case", ["timeout", "allow", "unknown", "retry", "deny"])
def test_only_a_timed_out_permission_query_is_retried(case: str) -> None:
    scope = Scope(namespace="finops-test-0123456789abcdef", uid=uuid4())
    timeout = subprocess.TimeoutExpired(["kubectl"], 15)
    denial = subprocess.CompletedProcess(["kubectl"], 1, stdout="no\n")
    replies: dict[str, list[subprocess.TimeoutExpired | subprocess.CompletedProcess[str]]] = {
        "timeout": [timeout, timeout],
        "allow": [subprocess.CompletedProcess(["kubectl"], 0, stdout="yes")],
        "unknown": [subprocess.CompletedProcess(["kubectl"], 1, stdout="")],
        "retry": [timeout, denial],
        "deny": [denial],
    }
    with (
        patch("scripts.sandbox.cluster.kubectl_command") as command,
        patch("scripts.sandbox.subprocess.run", side_effect=replies[case]) as run,
    ):
        if case in ("retry", "deny"):
            sandbox.verify_denied(
                "fixture", scope, "trial-runner", "get", "secrets", scope.namespace
            )
        else:
            with pytest.raises(Blocked):
                sandbox.verify_denied(
                    "fixture", scope, "preview", "get", "secrets", scope.namespace
                )
        assert run.call_count == len(replies[case])
        assert command.call_args.args[1:5] == ("auth", "can-i", "get", "secrets")


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1:51888",
        "0.0.0.0:51888",
        "127.0.0.1:51888\n[::]:51888",
        "127.0.0.1:80",
        "127.0.0.1:65536",
        "",
    ],
)
def test_load_only_reaches_one_local_worker_port(address: str) -> None:
    name = "cloudshift-0123456789ab"
    with (
        patch("scripts.trial.cluster.active_cluster", return_value=name),
        patch("scripts.trial.cluster.run", return_value=address) as run,
    ):
        with pytest.raises(Blocked, match="wrong_target"):
            trial.invoice_port("cloudshift-0123456789ac")
        run.assert_not_called()
        if address == "127.0.0.1:51888":
            assert trial.invoice_port(name) == 51888
        else:
            with pytest.raises(Blocked, match="invalid_trial_port"):
                trial.invoice_port(name)
        run.assert_called_once_with("docker", "port", name + "-worker", "30080/tcp")


def test_only_the_disposable_experiment_maps_the_invoice_service() -> None:
    root = Path(__file__).resolve().parents[2] / "infra"
    original = (root / "kind/cluster.yaml").read_text(encoding="utf-8")
    config = (root / "kind/experiments.yaml").read_text(encoding="utf-8")
    service = (root / "experiments/runner.yaml").read_text(encoding="utf-8")
    before, mapping = config.split("    extraPortMappings:")
    assert before.rstrip() == original.rstrip()
    assert mapping.split() == [
        "-",
        "containerPort:",
        "30080",
        "listenAddress:",
        '"127.0.0.1"',
        "protocol:",
        "TCP",
    ]
    assert "type: NodePort" in service and "nodePort: 30080" in service
    assert "externalTrafficPolicy: Local" in service
    with (
        patch("scripts.observe.cluster.execute") as create,
        pytest.raises(ValueError, match="new disposable"),
        observe.managed_cluster(disposable=False, experiment=True),
    ):
        pytest.fail("reused an existing cluster")
    create.assert_not_called()


@pytest.mark.parametrize("missed", [True, False])
def test_late_start_or_k6_exit_stops_the_trial(tmp_path: Path, missed: bool) -> None:
    p = PROTOCOL.model_copy(update={"script_sha256": policy.sha(k6.SCRIPT)})
    with (
        patch("scripts.k6.time.time", return_value=200 if missed else 199),
        patch("scripts.k6.subprocess.run") as run,
        pytest.raises(k6.LoadFailure) as failure,
    ):
        run.return_value = Mock(returncode=17, stderr=b"private diagnostics")
        k6.run(tmp_path / "k6", 12345, 200, p)
    assert str(failure.value) == ("missed_launch_window" if missed else "k6_exit_17")
    assert run.call_count == int(not missed)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "order",
        "mixed",
        "drop",
        "stale",
        "host",
        "wrong_price",
        "missing_metric",
        "wrong_namespace",
        "baseline",
        "wrong_image",
    ],
)
def test_unusable_runs_are_never_counted_as_success(case: str) -> None:
    setup, rows = trials()
    first = rows[0]
    if case == "missing":
        rows.pop()
    if case == "duplicate":
        rows[2].cost.pod_uid = first.cost.pod_uid
    if case == "order":
        rows.reverse()
    if case == "mixed":
        rows[0] = first.model_copy(update={"protocol_digest": "a" * 64})
    if case == "drop":
        rows[0] = first.model_copy(update={"load": first.load.model_copy(update={"dropped": 1})})
    if case == "stale":
        first.observation.window_end = first.observation.window_start
    if case == "host":
        rows[0] = first.model_copy(
            update={"host": first.host.model_copy(update={"healthy": False})}
        )
    if case == "wrong_price":
        first.cost.allocation_minus_request_usd += 1
    if case == "missing_metric":
        first.observation.measurements.pop("cpu_usage")
    if case == "wrong_namespace":
        first.cost.target.namespace = "finops-bench"
    if case == "baseline":
        rows[1].observation.measurements["error_rate"].value = 1
    if case == "wrong_image":
        first.observation.workload.image_id = "changed"
    assert evaluate(setup, rows).status == "invalid"


@pytest.mark.parametrize(
    ("metric", "value", "reason"),
    [
        ("oom_events", 1, "oom"),
        ("restarts", 1, "restarts"),
        ("throttle_fraction", 0.06, "throttling"),
        ("error_rate", 0.01, "errors"),
    ],
)
def test_hard_gate_beats_lower_cost(metric: str, value: float, reason: str) -> None:
    setup, rows = trials()
    rows[0].observation.measurements[metric].value = value
    verdict = evaluate(setup, rows)
    assert verdict.status == "rejected" and reason in verdict.reasons
    assert verdict.candidate_slo_fraction == 0.8


def test_scheduling_and_regression_uncertainty() -> None:
    setup, rows = trials()
    assert (
        evaluate(setup, [rows[0].model_copy(update={"unschedulable": True}), *rows[1:]]).status
        == "rejected"
    )
    indexes = [i for i, row in enumerate(rows) if row.arm == "candidate"]
    for i in indexes:
        load = rows[i].load
        slowed = load.model_copy(update={"latencies_ms": (12.0,) * len(load.latencies_ms)})
        rows[i] = rows[i].model_copy(update={"load": slowed})
        if i == 0:
            assert evaluate(setup, rows).status == "inconclusive"
    verdict = evaluate(setup, rows)
    assert verdict.status == "rejected" and "p99_regression" in verdict.reasons
    with pytest.raises(ValueError):
        paired([0] * 5, [1] * 5)


def test_explanation_pairs_by_arm_across_reversed_pairs() -> None:
    setup, rows = trials()
    for index, row in enumerate(rows):
        if row.arm == "candidate":
            latency = 10.0 + (index // 2) / 10
            load = row.load.model_copy(update={"latencies_ms": (latency,) * 2400})
            rows[index] = row.model_copy(update={"load": load})
    result = diagnostics(rows, evaluate(setup, rows))
    assert result.count("+0.00%, +1.00%, +2.00%, +3.00%, +4.00%") == 2
    assert "Pod peak 40.00 MiB" in result
    assert "Unchanged CPU counter 0/59" in result
    assert "paired" not in diagnostics(rows[:2])


def test_local_k6_does_not_inherit_cloud_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("K6_OUT", "K6_CLOUD_TOKEN", "HTTPS_PROXY", "DATABASE_URL", "APPROVAL_TOKEN"):
        monkeypatch.setenv(key, "unused")
        assert key not in k6.environment()
    assert k6.environment()["K6_NO_USAGE_REPORT"] == "true"


def test_k6_rejects_drop_and_wrong_count(tmp_path: Path) -> None:
    p = Protocol(mode="smoke", script_sha256=PROTOCOL.script_sha256)
    path = tmp_path / "fixture.k6.ndjson"
    samples = []
    for i in range((p.seconds + p.warmup) * p.rate):
        samples.append(
            json.dumps(
                {
                    "type": "Point",
                    "metric": "invoice_client_ms",
                    "data": {
                        "time": datetime.fromtimestamp(60 + i / p.rate + 0.002, UTC).isoformat(),
                        "metadata": {"slot": str(i), "start_ms": str(i * 125)},
                        "value": 1.5,
                        "tags": {
                            "phase": "warmup" if i < p.warmup * p.rate else "measure",
                            "ok": "yes",
                        },
                    },
                }
            )
        )
    path.write_text("\n".join(samples))
    assert len(k6.parse(path, 60, p).latencies_ms) == 960
    for other in (
        samples[:-1],
        [
            *samples,
            json.dumps({"type": "Point", "metric": "dropped_iterations", "data": {"value": 1}}),
        ],
    ):
        path.write_text("\n".join(other))
        with pytest.raises(k6.LoadFailure):
            k6.parse(path, 60, p)


@pytest.mark.parametrize("replaced", [True, False])
def test_rollback_requires_current_uid_and_resource_version(replaced: bool) -> None:
    scope = Scope(namespace="finops-test-0123456789abcdef", uid=uuid4())
    uid = uuid4()
    calls = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        calls.append(req.method)
        assert str(req.url.path).endswith(scope.namespace + "/deployments/invoice")
        if req.method == "GET":
            return httpx2.Response(
                200,
                json={
                    "metadata": {"uid": str(uuid4() if replaced else uid), "resourceVersion": "7"}
                },
            )
        assert json.loads(req.content)["preconditions"] == {"uid": str(uid), "resourceVersion": "7"}
        return httpx2.Response(202)

    with httpx2.Client(
        base_url="https://fixture", transport=httpx2.MockTransport(handler)
    ) as client:
        if replaced:
            with pytest.raises(Blocked, match="identity"):
                trial.rollback(client, scope, uid)
        else:
            trial.rollback(client, scope, uid)
    assert calls == (["GET"] if replaced else ["GET", "DELETE"])


def test_interactive_approval_cannot_be_piped() -> None:
    with (
        patch("sys.argv", ["experiment", "run"]),
        patch("sys.stdin.isatty", return_value=False),
        patch("scripts.observe.managed_cluster") as start,
        pytest.raises(Blocked, match="interactive"),
    ):
        experiment.main()
    start.assert_not_called()


@pytest.mark.parametrize(
    "case", ["confirm", "expired", "close", "cancel", "wrong_token", "wrong_line", "reject"]
)
def test_local_window_requires_the_same_authenticated_decision(
    case: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = fixture_gate()
    gate.experiment_digest = PROTOCOL.fingerprint
    session = Mock(spec=ReviewSession)
    session.ticket = gate.prepare()
    secret = secrets.token_urlsafe(32)
    session.settings = Mock(approval_token=SecretStr(secret))
    if case == "expired":
        session.ticket = session.ticket.model_copy(update={"expires_at": session.ticket.issued_at})
    line = "approve-experiment " + session.ticket.review_id
    if case == "wrong_line":
        line = "approve-experiment " + "0" * 64
    if case in ("reject", "cancel"):
        line = case
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("scripts.experiment.prompt") as window,
    ):
        if case == "close":
            window.side_effect = Blocked("no_consent")
        window.return_value = (secret if case != "wrong_token" else "incorrect", line)
        if case == "confirm":
            experiment.authorize_operator(session, PROTOCOL, window=True, directory=tmp_path)
        else:
            with pytest.raises(Blocked):
                experiment.authorize_operator(session, PROTOCOL, window=True, directory=tmp_path)
    data = (tmp_path / "timing.review.json").read_text()
    assert secret not in data + capsys.readouterr().out
    timing = experiment.ReviewTiming.model_validate_json(data)
    assert timing.finished_at >= timing.opened_at
    assert (timing.submitted_at is None) == (case in ("wrong_token", "close"))
    if case == "cancel":
        session.cancel.assert_called_once()
        assert session.cancel.call_args.args[0].review_id == session.ticket.review_id
    else:
        session.cancel.assert_not_called()
    if case in ("confirm", "reject"):
        session.decide.assert_called_once()
        assert session.decide.call_args.args[1] == (
            "reject" if case == "reject" else "approve-experiment"
        )
    else:
        session.decide.assert_not_called()


@pytest.mark.parametrize("case", ["secret_mismatch", "wrong_review", "reject", "cancel", "confirm"])
def test_operator_confirms_one_exact_experiment(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    gate = fixture_gate()
    gate.experiment_digest = PROTOCOL.fingerprint
    session = Mock(spec=ReviewSession)
    session.ticket = gate.prepare()
    token = secrets.token_urlsafe(32)
    session.settings = Mock(approval_token=SecretStr(token))
    submitted = token if case != "secret_mismatch" else secrets.token_urlsafe(32)
    answer = "approve-experiment " + session.ticket.review_id
    if case == "wrong_review":
        answer = "approve-experiment " + "0" * 64
    if case in ("reject", "cancel"):
        answer = case
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("getpass.getpass", return_value=submitted),
        patch("builtins.input", return_value=answer),
    ):
        if case == "confirm":
            experiment.authorize_operator(session, PROTOCOL)
        else:
            with pytest.raises(Blocked):
                experiment.authorize_operator(session, PROTOCOL)
    displayed = capsys.readouterr().out
    assert token not in displayed
    assert session.ticket.diff in displayed and session.ticket.sandbox.namespace in displayed
    assert ("approve-experiment " + session.ticket.review_id in displayed) == (
        case != "secret_mismatch"
    )
    if case == "cancel":
        session.cancel.assert_called_once()
        assert session.cancel.call_args.args[0].review_id == session.ticket.review_id
    else:
        session.cancel.assert_not_called()
    if case in ("reject", "confirm"):
        session.decide.assert_called_once()
        body, action = session.decide.call_args.args
        assert body.review_id == session.ticket.review_id
        assert action == ("reject" if case == "reject" else "approve-experiment")
    else:
        session.decide.assert_not_called()


def test_early_slo_rejection_replays_without_executing_remaining_trials() -> None:
    setup, rows = trials()
    first = rows[0]
    first.observation.measurements["oom_events"].value = 1
    verdict = evaluate(setup, [first])
    assert verdict.status == "rejected" and verdict.reasons == ("oom",)
    assert verdict.allocation_reduction_pct is None


@pytest.mark.parametrize("case", ["correct", "policy", "identity", "script", "dry_run", "ticket"])
def test_authorization_is_bound_to_live_state_and_schedule(case: str) -> None:
    gate = fixture_gate(batch=True)
    protocol = protocol_v6()
    gate.experiment_digest = protocol.fingerprint
    ticket = gate.prepare()
    setup = setup_for(ticket).model_copy(update={"protocol": protocol})
    ledger = Mock(spec=Ledger)
    ledger.setup = setup
    candidate = gate.snapshot.decision.candidate
    assert candidate
    changed = proposed_manifest(gate.baseline, candidate, gate.scope)
    if case == "ticket":
        ticket = ticket.model_copy(update={"diff": "different"})
    live = gate.read_live()
    if case == "identity":
        live.pod.pod_uid = str(uuid4())
    gate.read_live = lambda: live
    with (
        patch(
            "scripts.trial.policy.sha",
            side_effect=lambda path: (
                ("0" * 64 if case == "script" else PROTOCOL.script_sha256)
                if path == k6.SCRIPT
                else ticket.policy_digest
            ),
        ),
        patch("scripts.trial.policy.evaluate", return_value=case != "policy"),
        patch("scripts.trial.inventory.scoped_client"),
        patch("scripts.trial.sandbox.Preview") as preview,
        patch("scripts.trial.sandbox.make_gate", return_value=gate),
    ):
        preview.return_value.dry_run.side_effect = [gate.baseline, changed]
        expected = changed if case != "dry_run" else gate.baseline
        if case == "correct":
            trial.authorize(ledger, 0, ticket, gate.snapshot, gate.baseline, expected)
            ledger.claim.assert_called_once_with(0)
        else:
            with pytest.raises(Blocked):
                trial.authorize(ledger, 0, ticket, gate.snapshot, gate.baseline, expected)
            ledger.claim.assert_not_called()


def test_cleanup_on_interrupted_trial_preserves_the_owned_uid() -> None:
    gate = fixture_gate()
    uid = uuid4()
    live = gate.read_live()
    live.pod.workload_uid = str(uid)
    with (
        patch("scripts.trial.check_scope"),
        patch("scripts.trial.sandbox.empty") as empty,
        patch("scripts.trial.sandbox.template", return_value=gate.baseline),
        patch("scripts.trial.inventory.scoped_client") as scoped,
        patch("scripts.trial.strict_preview", return_value=gate.baseline),
        patch("scripts.trial.authorize") as check,
        patch("scripts.trial.cluster.kubectl", return_value=""),
        patch("scripts.trial.observe.identity", return_value=live.pod),
        patch("scripts.trial.rollback") as cleanup,
    ):
        client = scoped.return_value.__enter__.return_value
        metadata = {**gate.baseline["metadata"], "uid": str(uid)}
        client.post.return_value = httpx2.Response(
            201, json={**gate.baseline, "metadata": metadata}
        )
        ledger = Mock(spec=Ledger)
        ticket = gate.prepare()
        ledger.setup = setup_for(ticket)
        with (
            pytest.raises(KeyboardInterrupt),
            trial.deployed(
                ledger.setup.cluster,
                gate.scope,
                grant=(ledger, 1, ticket, gate.snapshot),
                baseline_digest=ticket.source_digest,
            ),
        ):
            raise KeyboardInterrupt
        check.assert_called_once()
        cleanup.assert_called_once_with(client, gate.scope, uid)
        assert empty.call_count == 2

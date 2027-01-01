"""Managed local invoice experiments. Smoke and calibration use only the baseline."""

import argparse
import getpass
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import psycopg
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
    trial,
    workstation,
)
from scripts.review_window import prompt
from scripts.trial_audit import VerifiedReview, check_review, diagnostics

from cloudshift import study
from cloudshift.approval import Confirmation, ReviewSession
from cloudshift.config import InventorySettings, ReviewSettings
from cloudshift.experiments import (
    ORDER,
    Protocol,
    Setup,
    Trial,
    Verdict,
    baseline_cv,
    evaluate,
    failures,
    insufficient_reserve,
    sequence_issue,
    summarize,
)
from cloudshift.inventory import Record, digest
from cloudshift.opencost import IncompleteAllocation
from cloudshift.safety import Blocked, Scope, Snapshot, admitted
from cloudshift.services import QueryError
from cloudshift.sizing import MIB, Requests
from cloudshift.trial_store import Ledger
from cloudshift.workstation import Usage

ROOT = cluster.ROOT / ".local" / "experiments"
# Docker may report a few reserved pages differently between engine starts.
MAX_CAPACITY_DELTA_BYTES = 64 * 1024


class ReviewTiming(Record):
    opened_at: AwareDatetime
    submitted_at: AwareDatetime | None
    finished_at: AwareDatetime


def save(path: Path, record: Record) -> None:
    with path.open("x", encoding="utf-8") as stream:
        stream.write(record.model_dump_json(indent=2) + "\n")


def _records(run_id: str) -> tuple[Setup, list[Trial], Verdict]:
    if not re.fullmatch("[0-9a-f]{64}", run_id):
        raise ValueError("invalid run ID")
    directory = ROOT / run_id
    setup = Setup.model_validate_json((directory / "setup.json").read_bytes())
    rows = [
        Trial.model_validate_json(path.read_bytes())
        for path in sorted(directory.glob("*.trial.json"))
    ]
    verdict = Verdict.model_validate_json((directory / "verdict.json").read_bytes())
    if (
        setup.run_id != run_id
        or evaluate(setup, rows) != verdict
        or (directory / "aborted.json").exists()
        or any(directory.glob("*.fault.json"))
    ):
        raise ValueError("experiment did not reproduce")
    return setup, rows, verdict


def calibration(run_id: str, at: datetime) -> tuple[Setup, study.Design]:
    base, rows, result = _records(run_id)
    if (
        not base.protocol.v6
        or base.protocol.mode != "calibration"
        or result.status != "calibrated"
        or not result.precision
        or not result.precision.required_pairs
        or len(rows) != 2 * study.MIN_PAIRS
    ):
        raise Blocked("unqualified_calibration")
    if not timedelta(0) <= at - rows[-1].cost.collected_at <= timedelta(hours=24):
        raise Blocked("stale_calibration")
    return base, study.Design(
        calibration_id=run_id,
        pairs=result.precision.required_pairs,
        evidence_digest=digest([r.model_dump(mode="json") for r in rows]),
    )


def latest_pilot(host: str, script: str) -> str:
    # File sync, restoration and copies can reorder filesystem timestamps.
    # Rank attempts before testing success, using the time bound into the run ID.
    attempts: list[tuple[datetime, str, str]] = []
    for file in ROOT.glob("*/setup.json"):
        setup = Setup.model_validate_json(file.read_bytes())
        p = setup.protocol
        if p.mode == "calibration" and p.v6 and p.host_digest == host:
            if not setup.prepared_at or setup.run_id != file.parent.name:
                raise Blocked("invalid_calibration_setup")
            attempts.append((setup.prepared_at, setup.run_id, p.script_sha256))
    if not attempts:
        raise Blocked("baseline_calibration_required")
    attempts.sort(reverse=True)
    started, run_id, recorded_script = attempts[0]
    if len(attempts) > 1 and started == attempts[1][0]:
        raise Blocked("ambiguous_calibration_order")
    if recorded_script != script:
        raise Blocked("calibration_script_changed")
    if not (ROOT / run_id / "verdict.json").is_file():
        raise Blocked("incomplete_calibration")
    return run_id


def latest_design(host: str, script: str) -> study.Design:
    return calibration(latest_pilot(host, script), datetime.now(UTC))[1]


def verify_design(setup: Setup, at: datetime) -> None:
    p = setup.protocol
    if not p.v6 or not p.design:
        raise Blocked("missing_study_design")
    base, design = calibration(p.design.calibration_id, at)
    if (
        p.design != design
        or base.protocol != p.model_copy(update={"mode": "calibration", "design": None})
        or base.current != setup.current
        or base.source_digest != setup.source_digest
        or base.image_id.split("@")[-1] != setup.image_id.split("@")[-1]
        or base.host_cpus != setup.host_cpus
        or abs(base.host_memory_bytes - setup.host_memory_bytes) > MAX_CAPACITY_DELTA_BYTES
        or base.kubernetes != setup.kubernetes
        or base.cluster_id == setup.cluster_id
    ):
        raise Blocked("calibration_environment_changed")


def verified_records(run_id: str) -> tuple[Setup, list[Trial], Verdict, VerifiedReview | None]:
    """Return the same in-memory evidence that passed replay, without reopening any files."""
    setup, rows, verdict = _records(run_id)
    directory = ROOT / run_id
    review = None
    if setup.protocol.mode == "controlled":
        review = check_review(directory, setup, rows)
        if setup.protocol.v6:
            verify_design(setup, review.ticket.issued_at)
    return setup, rows, verdict, review


def replay(run_id: str, *, explain: bool = False) -> Verdict:
    setup, rows, verdict, _ = verified_records(run_id)
    if explain:
        if setup.smoke_checks:
            before, loaded = setup.smoke_checks
            print(
                f"Preflight RAM peak before setup {before.peak_memory_fraction:.2%}, "
                f"after setup {loaded.peak_memory_fraction:.2%}",
                file=sys.stderr,
            )
        print(diagnostics(rows, verdict), file=sys.stderr)
    return verdict


def describe(name: str, scope: Scope, p: Protocol) -> Setup:
    scan = inventory.collect(name, bootstrap=p.mode != "controlled")
    item = plan.invoice(scan)
    pod = observe.identity(name)
    info = json.loads((cluster.STATE / f"{name}-up.json").read_bytes())
    if (
        info["pod_uid"] != pod.pod_uid
        or info["image_id"] != pod.image_id
        or item.resource_version != pod.manifest_resource_version
        or item.details.autoscalers
    ):
        raise Blocked("fixture_changed")
    return Setup(
        protocol=p,
        prepared_at=datetime.now(UTC),
        cluster_id=scan.cluster.id,
        cluster=name,
        namespace=scope.namespace,
        namespace_uid=scope.uid,
        kubernetes=info["kubernetes"],
        worker=f"{name}-worker",
        host_cpus=info["host"]["docker_cpus"],
        host_memory_bytes=info["host"]["docker_memory_bytes"],
        image_id=pod.image_id,
        source_digest=item.manifest_digest,
        current=Requests(cpu_millicores=500, memory_bytes=256 * MIB),
        proposed=None,
        candidate_id=None,
        review_id=None,
    )


def stop_after(setup: Setup, rows: list[Trial]) -> bool:
    """Stop on invalid evidence or hard failures. Evaluation records the exact reason."""
    if issue := sequence_issue(setup, rows):
        print(issue, file=sys.stderr)
        return True
    row = rows[-1]
    try:
        summary = summarize(setup, row)
    except ValueError:
        print(diagnostics([row]), file=sys.stderr)
        return True
    print(f"p95 {summary.p95_ms:.3f} ms, p99 {summary.p99_ms:.3f} ms", flush=True)
    if host := summary.windows or summary.linux:
        print(
            f"Host CPU peak {host.peak_cpu_fraction:.1%}, RAM peak {host.peak_memory_fraction:.1%}",
            flush=True,
        )
    return bool(failures(setup.protocol, row, summary)) or insufficient_reserve(
        setup.protocol, summary
    )


def failed_arm(directory: Path, p: Protocol, index: int, fault: trial.PodFault) -> Verdict:
    """Keep failure evidence separate from completed measurements and their replay."""
    save(directory / f"{index:02d}.fault.json", fault)
    candidate = p.order[index] == "candidate"
    result = Verdict(
        status="rejected" if candidate else "invalid",
        reasons=fault.reasons if candidate else ("unhealthy_baseline", *fault.reasons),
    )
    save(directory / "aborted.json", result)
    return result


def abort_reason(exc: BaseException) -> str:
    """Retain the failure category without command arguments, URLs or response bodies."""
    if isinstance(exc, IncompleteAllocation):
        return exc.issue.value
    if isinstance(exc, (Blocked, k6.LoadFailure)) and re.fullmatch(
        r"[a-z_]+|k6_exit_-?[0-9]{1,10}", str(exc)
    ):
        return str(exc)
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        command = exc.cmd
        name = command[0] if isinstance(command, (list, tuple)) and command else None
        tool = name if name in ("kubectl", "docker", "kind", "helm") else "command"
        suffix = "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "failed"
        return f"{tool}_{suffix}"
    for kind, code in (
        (KeyboardInterrupt, "interrupted"),
        (QueryError, "monitoring_query_failed"),
        (psycopg.Error, "database_error"),
        (httpx2.HTTPError, "http_error"),
        (json.JSONDecodeError, "invalid_json"),
        (KeyError, "missing_field"),
        (ValueError, "invalid_data"),
        (OSError, "io_error"),
    ):
        if isinstance(exc, kind):
            return code
    return "trial_failed"


def aborted(directory: Path, index: int, exc: BaseException) -> Verdict:
    reason = abort_reason(exc)
    if isinstance(exc, (k6.TimingFailure, trial.CostFailure)):
        save(directory / f"{index:02d}.fault.json", exc.fault)
    result = Verdict(status="invalid", reasons=(reason,))
    save(directory / "aborted.json", result)
    return result


def baseline(
    name: str,
    scope: Scope,
    runner: Path | k6_bridge.Runner,
    p: Protocol,
    *,
    smoke_checks: tuple[Usage, Usage] | None = None,
) -> Verdict:
    if not p.v6 or p.mode not in ("smoke", "calibration") or set(p.order) != {"baseline"}:
        raise Blocked("baseline_only")
    if (p.mode == "smoke") != (smoke_checks is not None):
        raise Blocked("wrong_smoke_scope")
    if smoke_checks and any(sample.saturated for sample in smoke_checks):
        raise Blocked("saturated_smoke_preflight")
    setup = describe(name, scope, p)
    if smoke_checks:
        setup = setup.model_copy(update={"smoke_checks": smoke_checks})
    directory = ROOT / setup.run_id
    directory.mkdir(parents=True, exist_ok=False)
    save(directory / "setup.json", setup)
    print(f"Baseline {p.mode} {setup.run_id}", flush=True)
    source = sandbox.template(name, scope)
    trial.install(name, scope, setup.current)
    with inventory.scoped_client(name, scope.namespace, "preview") as client:
        preview = sandbox.Preview(client, scope)
        preview.verify_admission(source)
        expected = admitted(preview.dry_run(source), scope)
    identity = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "name": "invoice",
        "namespace": cluster.NAMESPACE,
        "labels": expected["metadata"].get("labels", {}),
        "spec": expected["spec"],
    }
    if digest(identity) != setup.source_digest:
        raise Blocked("baseline_drift")
    before = observe.identity(name)
    rows = []
    for index in range(len(p.order)):
        try:
            with trial.deployed(name, scope, baseline_digest=setup.source_digest):
                row = trial.measure(setup, index, runner)
        except trial.PodFailure as exc:
            return failed_arm(directory, p, index, exc.fault)
        except BaseException as exc:
            aborted(directory, index, exc)
            raise
        if observe.identity(name) != before:
            raise Blocked("source_changed")
        save(directory / f"{index:02d}.trial.json", row)
        rows.append(row)
        if stop_after(setup, rows):
            break
        time.sleep(p.cooldown)
    result = evaluate(setup, rows)
    save(directory / "verdict.json", result)
    return replay(setup.run_id)


def authorize_operator(
    session: ReviewSession, p: Protocol, *, window: bool = False, directory: Path | None = None
) -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Blocked("interactive_review_required")
    ticket = session.ticket
    print(ticket.model_dump_json(indent=2))
    print(p.model_dump_json(indent=2))
    print(f"Load path  {p.client_path}")
    print(
        f"Order {p.order}. Warm-up, measurement and cooldown in seconds "
        f"{p.warmup}, {p.seconds}, {p.cooldown}."
    )
    print(
        "One approval starts this entire isolated schedule. No export. "
        f"Trial starts authorized for at most {p.lease_minutes} minutes after consumption. "
        "Ctrl+C aborts and tears it down."
    )
    if p.v6:
        print(
            f"{len(p.order)} arms, {p.pairs} pairs. 32,768 lines per request. "
            "Each minute includes 20s at 4/s, 20s at 16/s in concurrent pairs and 20s at 4/s."
        )
    print(f"Target {ticket.cluster.name} / {ticket.sandbox.namespace} / invoice")
    print(ticket.diff)
    print(f"Review {ticket.review_id}")
    deadline = ticket.expires_at.astimezone().strftime("%H:%M:%S %Z")
    print(
        f"First trial must be authorized by {deadline}. Allow time for policy checks.", flush=True
    )
    opened = datetime.now(UTC)
    submitted = None
    try:
        if window:
            token, answer = prompt(ticket, p)
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Private reviewer token (hidden) ")
        if not token.isascii() or not secrets.compare_digest(
            token, session.settings.approval_token.get_secret_value()
        ):
            raise Blocked("unauthorized")
        if not window:
            print("To authorize the displayed schedule, enter the full line below.")
            print(f"approve-experiment {ticket.review_id}")
            answer = input("Enter your decision, reject to decline, or cancel to withdraw. ")
        submitted = datetime.now(UTC)
        if not ticket.issued_at <= submitted < ticket.expires_at:
            raise Blocked("review_expired")
        body = Confirmation(review_id=ticket.review_id)
        if answer == "cancel":
            session.cancel(body)
            raise Blocked("review_cancelled")
        if answer == "reject":
            session.decide(body, "reject")
            raise Blocked("review_rejected")
        if answer != f"approve-experiment {ticket.review_id}":
            raise Blocked("no_consent")
        print("Confirmation received. Rechecking policy and live state...", flush=True)
        session.decide(body, "approve-experiment")
    finally:
        if directory is not None:
            save(
                directory / "timing.review.json",
                ReviewTiming(
                    opened_at=opened, submitted_at=submitted, finished_at=datetime.now(UTC)
                ),
            )


def controlled(
    name: str, scope: Scope, runner: Path | k6_bridge.Runner, p: Protocol, *, window: bool = False
) -> Verdict:
    if p.mode != "controlled" or not p.v6 or not p.design:
        raise Blocked("wrong_protocol")
    settings = ReviewSettings()
    report = plan.measure(name, InventorySettings(), monitor_host=True, batch=True)
    plan.save_review(report)
    if report.evidence.cost_issue:
        raise Blocked(report.evidence.cost_issue.value)
    if (
        not report.decision.candidate
        or report.decision.profile != "bursty"
        or report.evidence.traffic.profile != study.PROFILE
    ):
        raise Blocked("no_proposal")
    snapshot = Snapshot(
        workload=report.workload, evidence=report.evidence, decision=report.decision
    )
    setup = describe(name, scope, p)
    if not p.host_digest or latest_pilot(p.host_digest, p.script_sha256) != p.design.calibration_id:
        raise Blocked("calibration_superseded")
    with inventory.scoped_client(name, scope.namespace, "preview") as client:
        gate = sandbox.make_gate(
            name, snapshot, sandbox.Preview(client, scope), sandbox.template(name, scope)
        )
        gate.experiment_digest = p.fingerprint
        session = ReviewSession(settings, gate)
        ticket = session.ticket
        verify_design(setup, ticket.issued_at)
        setup = setup.model_copy(
            update={
                "review_id": ticket.review_id,
                "candidate_id": ticket.candidate_id,
                "proposed": report.decision.candidate.proposed,
            }
        )
        directory = ROOT / setup.run_id
        directory.mkdir(parents=True, exist_ok=False)
        save(directory / "setup.json", setup)
        save(directory / "pending.review.json", session.inspect())
        print(f"Experiment {setup.run_id}")
        try:
            try:
                authorize_operator(session, p, window=window, directory=directory)
            finally:
                save(directory / "decision.review.json", session.inspect())
            receipt = session.inspect().decision
            if not receipt:
                raise Blocked("missing_decision")
            ledger = Ledger(settings.approval_database_url, setup)
            ledger.begin(session, receipt.id)
            save(directory / "claimed.review.json", session.inspect())
        finally:
            save(directory / "review.workflow.json", session.history())
    rows = []
    try:
        trial.install(name, scope, report.decision.candidate.proposed)
        for index in range(len(p.order)):
            with trial.deployed(
                name,
                scope,
                baseline_digest=setup.source_digest,
                grant=(ledger, index, ticket, snapshot),
            ):
                row = trial.measure(setup, index, runner)
            if observe.identity(name) != snapshot.evidence.observation.workload:
                raise Blocked("source_changed")
            rows.append(row)
            save(directory / f"{index:02d}.trial.json", row)
            ledger.record(row)
            if stop_after(setup, rows):
                break
            time.sleep(p.cooldown)
        result = evaluate(setup, rows)
    except trial.PodFailure as exc:
        result = failed_arm(directory, p, len(rows), exc.fault)
        ledger.finish(result)
        return result
    except BaseException as exc:
        result = aborted(directory, len(rows), exc)
        ledger.finish(result)
        raise
    try:
        ledger.finish(result)
    except BaseException as exc:
        # Never publish acceptance if the durable rows cannot substantiate
        # it, and never retry a database write of unknown outcome.
        aborted(directory, len(rows), exc)
        raise
    save(directory / "verdict.json", result)
    return result


def display(result: Verdict) -> None:
    """Keep the recorded verdict on stdout and show baseline variability alongside it."""
    print(result.model_dump_json(indent=2))
    if result.p95_regression is not None:
        samples = [s for i, s in enumerate(result.summaries) if ORDER[i % 4] == "baseline"]
    elif result.status in ("calibrated", "inconclusive") and len(result.summaries) in study.T975:
        samples = list(result.summaries)
    else:
        return
    cv = baseline_cv(samples)
    print(f"Baseline variation  p95 {cv['p95']:.2f}%, p99 {cv['p99']:.2f}%", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["smoke", "calibrate", "run", "replay"])
    parser.add_argument("run_id", nargs="?")
    parser.add_argument("--window", action="store_true", help="Show the interactive review in Tk")
    parser.add_argument(
        "--diagnostic",
        action="store_true",
        help="Smoke only. Collect evidence below saturation even if RAM reserve prevents a pass.",
    )
    parser.add_argument(
        "--bridge",
        action="store_true",
        help="Compatibility flag. Linux k6 on the kind network is the default.",
    )
    parser.add_argument(
        "--explain", action="store_true", help="Show host and pair details on replay"
    )
    args = parser.parse_args()
    if args.diagnostic and args.action != "smoke":
        parser.error("--diagnostic is available only for a single baseline smoke")
    if args.explain and args.action != "replay":
        parser.error("Explanations are offline only")
    if args.bridge and args.action == "replay":
        parser.error("Replay reads the recorded protocol")
    if args.window and args.action != "run":
        parser.error("Only a controlled run can open a review window")
    if args.action == "replay":
        if not args.run_id:
            parser.error("replay requires a run ID")
        display(replay(args.run_id, explain=args.explain))
        return
    if args.run_id:
        parser.error("Only replay accepts a run ID")
    if args.action == "run":
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise Blocked("interactive_review_required")
        ReviewSettings()
        InventorySettings()
        policy.binary()
    before = workstation.preflight(diagnostic_smoke=args.diagnostic)
    host = workstation.identity()
    script = policy.sha(k6.SCRIPT)
    design = latest_design(host, script) if args.action == "run" else None
    p = Protocol(
        mode="calibration"
        if args.action == "calibrate"
        else "smoke"
        if args.action == "smoke"
        else "controlled",
        version="invoice-paired-v6-windows"
        if sys.platform == "win32"
        else "invoice-paired-v6-linux",
        script_sha256=script,
        host_digest=host,
        design=design,
    )
    cluster.require_local_docker()
    if (
        sys.platform == "linux"
        and "docker desktop"
        in cluster.run("docker", "info", "--format", "{{.OperatingSystem}}").lower()
    ):
        raise Blocked("native_docker_required")
    with (
        k6.executable(linux=True) as binary,
        tempfile.TemporaryDirectory(prefix="cloudshift-trial-") as tmp,
    ):
        cluster.configure_tools(tmp)
        runner = k6_bridge.build(binary)
        if runner.script_sha256 != p.script_sha256:
            raise Blocked("script_changed")
        with observe.managed_cluster(disposable=True) as name:
            print("Verifying sandbox permissions", flush=True)
            scope = sandbox.bootstrap(name, trials=True)
            print("Installing local telemetry and pricing", flush=True)
            cost.install(name, Path(tmp), trial_namespace=scope.namespace)
            loaded = workstation.preflight(after_setup=True, diagnostic_smoke=args.diagnostic)
            print("Checking invoice identity and resources", flush=True)
            result = (
                controlled(name, scope, runner, p, window=args.window)
                if args.action == "run"
                else baseline(
                    name,
                    scope,
                    runner,
                    p,
                    smoke_checks=(before, loaded) if args.action == "smoke" else None,
                )
            )
            display(result)
            if args.action == "smoke" and result.status != "smoke":
                raise SystemExit(f"Baseline smoke {result.status} ({', '.join(result.reasons)})")
            if result.status not in ("smoke", "accepted", "calibrated"):
                raise SystemExit("No validated change")


if __name__ == "__main__":
    try:
        main()
    except (Blocked, k6.LoadFailure) as exc:
        raise SystemExit(f"Stopped ({exc})") from None
    except (
        ValueError,
        KeyError,
        OSError,
        QueryError,
        psycopg.Error,
        httpx2.HTTPError,
        subprocess.SubprocessError,
        getpass.GetPassWarning,
        EOFError,
    ) as exc:
        raise SystemExit(f"Experiment unavailable ({type(exc).__name__})") from None

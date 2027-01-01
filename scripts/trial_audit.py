"""Offline cross-checks for a controlled run. No database, cluster or approval authority."""

from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from statistics import median

from pydantic import TypeAdapter
from scripts import plan

from cloudshift.approval import Receipt, Recommendation, ReviewHistory
from cloudshift.experiments import Setup, Trial, Verdict
from cloudshift.safety import ReviewBasis, Snapshot, Ticket
from cloudshift.workstation import MEMORY_LIMIT, READY_MEMORY_LIMIT, Reading
from cloudshift.workstation import usage as host_usage


def diagnostics(rows: list[Trial], verdict: Verdict | None = None) -> str:
    """Separate host, workload and statistical evidence even for a stopped comparison."""
    lines = []
    for row in rows:
        line = (
            f"Trial {row.index + 1} {row.arm} | VM endpoint RAM peak {row.host.memory_fraction:.2%}"
        )
        samples = row.windows_samples or row.linux_samples
        if samples:
            os_label = "Windows" if row.windows_samples else "Linux"
            high = sum(s.memory_fraction >= MEMORY_LIMIT for s in samples)
            peak = max(s.memory_fraction for s in samples)
            line += (
                f" | {os_label} peak {peak:.2%}, "
                f"{high}/{len(samples)} at or above {MEMORY_LIMIT:.0%}"
            )
        if usage := row.observation.usage:
            if usage.memory_bytes:
                line += f" | Pod peak {max(usage.memory_bytes) / 2**20:.2f} MiB"
            rates = usage.cpu_millicores
            if usage.cpu_evidence:
                stamps = [offset for offset, _ in usage.cpu_evidence.source]
                gaps = [(b - a) / 1000 for a, b in pairwise(stamps)]
                line += (
                    f" | {len(rates)} distinct CPU intervals, "
                    f"{len(usage.cpu_evidence.scrapes)} scrapes"
                )
                if gaps:
                    line += f", median refresh {median(gaps):.2f}s, longest {max(gaps):.2f}s"
            else:
                line += f" | Unchanged CPU counter {rates.count(0)}/{len(rates)} intervals"
        if verdict and row.index < len(verdict.summaries):
            summary = verdict.summaries[row.index]
            if summary.burst and summary.steady:
                line += (
                    f" | Steady p95/p99 {summary.steady.p95_ms:.2f}/{summary.steady.p99_ms:.2f} ms"
                    f" | Burst p95/p99 {summary.burst.p95_ms:.2f}/{summary.burst.p99_ms:.2f} ms"
                )
        lines.append(line)
    if verdict is None:
        return "\n".join(lines)
    if pilot := verdict.precision:
        lines.append(
            f"Baseline paired SD (points) p95 {pilot.p95_sd_pp:.2f}, "
            f"p99 {pilot.p99_sd_pp:.2f} | Required pairs {pilot.required_pairs or 'over budget'} "
            f"| Projected RAM {pilot.projected_memory_fraction:.2%}"
        )
    for label, interval in (("p95", verdict.p95_regression), ("p99", verdict.p99_regression)):
        if interval is None:
            continue
        pairs = []
        for i in range(0, len(rows), 2):
            by_arm = {rows[j].arm: verdict.summaries[j] for j in (i, i + 1)}
            b, c = by_arm["baseline"], by_arm["candidate"]
            base, candidate = (b.p95_ms, c.p95_ms) if label == "p95" else (b.p99_ms, c.p99_ms)
            pairs.append(f"{100 * (candidate - base) / base:+.2f}%")
        lines.append(
            f"{label} paired changes  {', '.join(pairs)} | "
            f"95% interval {interval.lower95_pct:+.2f}% to {interval.upper95_pct:+.2f}%"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class VerifiedReview:
    plan: plan.Review
    ticket: Ticket
    receipt: Receipt


def check_review(directory: Path, setup: Setup, rows: list[Trial]) -> VerifiedReview:
    """Match the saved plan, review, one-time receipt and measured resources."""
    pending, decision, claimed = (
        Recommendation.model_validate_json((directory / f"{stage}.review.json").read_bytes())
        for stage in ("pending", "decision", "claimed")
    )
    ticket = pending.ticket
    receipt = decision.decision
    if (
        setup.protocol.mode != "controlled"
        or setup.review_id != ticket.review_id
        or ticket.experiment_digest != setup.protocol.fingerprint
        or (pending.status, decision.status, claimed.status) != ("pending", "approved", "consumed")
        or pending.decision is not None
        or any(
            r.ticket != ticket or r.review_id != setup.review_id or r.expired
            for r in (pending, decision, claimed)
        )
        or not receipt
        or receipt != claimed.decision
        or receipt.action != "approve-experiment"
        or receipt.review_id != setup.review_id
        or receipt.expires_at != ticket.expires_at
        or not ticket.issued_at <= receipt.decided_at < ticket.expires_at
        or not rows
        or rows[0].load.started < receipt.decided_at
    ):
        raise ValueError("Inconsistent review history")
    # Legacy schedules predate the independent database timeline.
    path = directory / "review.workflow.json"
    if setup.protocol.v6 or path.exists():
        history = ReviewHistory.model_validate_json(path.read_bytes())
        if (
            history.status != "consumed"
            or history.cancelled_at is not None
            or history.expired
            or history.review_id != ticket.review_id
            or history.candidate_id != ticket.candidate_id
            or history.reviewer != receipt.reviewer
            or history.decision != receipt
            or history.issued_at != ticket.issued_at
            or history.expires_at != ticket.expires_at
            or not ticket.issued_at <= history.opened_at <= receipt.decided_at
            or history.consumed_at is None
            or not receipt.decided_at <= history.consumed_at < ticket.expires_at
            or rows[0].load.started < history.consumed_at
        ):
            raise ValueError("Inconsistent review checkpoint")

    report = plan.Review.model_validate_json(plan.report_path(ticket.scan_id).read_bytes())
    report.verify(ticket.scan_id)
    snapshot = Snapshot(
        workload=report.workload, evidence=report.evidence, decision=report.decision
    )
    candidate = report.decision.candidate
    if (
        not candidate
        or (
            setup.protocol.v6
            and (report.evidence.traffic.profile is None or report.decision.profile != "bursty")
        )
        or candidate.id != ticket.candidate_id
        or candidate.id != setup.candidate_id
        or candidate.current != setup.current
        or candidate.proposed != setup.proposed
        or candidate.diff != ticket.diff
        or ReviewBasis.from_snapshot(snapshot, candidate) != ticket.basis
        or report.evidence.evidence_id != ticket.evidence_id
        or report.evidence.cluster != ticket.cluster
        or report.workload.id != ticket.workload_id
        or report.workload.resource_version != ticket.resource_version
        or report.workload.deployment_uid != ticket.deployment_uid
        or report.workload.manifest_digest != ticket.source_digest
        or setup.source_digest != ticket.source_digest
        or (setup.cluster_id, setup.cluster) != (ticket.cluster.id, ticket.cluster.name)
        or (setup.namespace_uid, setup.namespace) != (ticket.sandbox.uid, ticket.sandbox.namespace)
    ):
        raise ValueError("Review does not match the historical proposal")

    if setup.protocol.v6:
        path = plan.report_path(ticket.scan_id).with_suffix("").with_suffix(".host.json")
        readings = TypeAdapter(tuple[Reading, ...]).validate_json(path.read_bytes())
        observation = report.evidence.observation
        usage = host_usage(
            readings,
            observation.window_start,
            int((observation.window_end - observation.window_start).total_seconds()),
            system="windows" if setup.protocol.monitor_windows else "linux",
        )
        if usage.saturated or usage.peak_memory_fraction >= READY_MEMORY_LIMIT:
            raise ValueError("invalid_planning_reserve")
    source = report.evidence.observation.workload
    deployments = {r.observation.workload.workload_uid for r in rows}
    if (
        setup.image_id != source.image_id
        or source.workload_uid in deployments
        or len(deployments) != len(rows)
        or any(r.observation.workload.pod_uid == source.pod_uid for r in rows)
    ):
        raise ValueError("Expected distinct isolated workloads")
    return VerifiedReview(report, ticket, receipt)

"""Offline, paired view of the original and synthetic-week advisory studies."""

import csv
import json
from collections import Counter
from html import escape
from io import StringIO

from benchmarks import advisory, corpus, history
from benchmarks import history_review as review
from scripts import benchmark, compare
from scripts import history as runner
from scripts.benchmark_report import OUTCOMES, STYLE, table

from cloudshift.agent_evidence import Assessment, Risk
from cloudshift.inventory import digest

NAMES = {
    "single": "Single agent",
    "multi": "Multi-agent",
    "multi_without_risk": "Without Risk Analyst",
}
VOTES = {
    "conditional": ("Conditional", "match"),
    "insufficient": ("Insufficient", "missed"),
    "oppose": ("Opposed", "outside_bounds"),
    "unavailable": ("Unavailable", "unavailable"),
}


def band(name: str, votes: list[str]) -> str:
    counts = Counter(votes)
    if len(votes) != 25 or counts.keys() - VOTES.keys():
        raise ValueError("Incomplete or unknown votes")
    slices = "".join(
        f'<span class="{style}" title="{label}" style="width:{counts[k] * 4}%">{counts[k]}</span>'
        for k, (label, style) in VOTES.items()
        if counts[k]
    )
    return f'<div class="band"><b>{escape(name)}</b><div class="track">{slices}</div></div>'


type Audit = dict[tuple[str, review.Arm], tuple[review.Receipt | review.Interruption, review.Vote]]


def blockers(record: review.Receipt | review.Interruption) -> str:
    if isinstance(record, review.Interruption):
        return "Interrupted"
    for attempt in record.attempts:
        finding = attempt.finding
        if isinstance(finding, Assessment):
            finding = finding.risk
        if isinstance(finding, Risk):
            return ", ".join(finding.blockers) or "None"
    return "Omitted" if record.attempts[-1].role == "review" else "No valid finding"


def render(
    baseline: bytes,
    original: dict[tuple[str, str], str],
    contexts: dict[str, history.Context],
    results: dict[str, bytes],
    audit: Audit,
) -> str:
    summary = json.loads(results["summary.benchmark.json"])
    proposals = {
        row["id"]: row
        for row in csv.DictReader(StringIO(baseline.decode()))
        if row["variant"] == "deterministic" and row["proposed_cpu_m"]
    }
    rows = list(csv.DictReader(StringIO(results["rows.benchmark.csv"].decode())))
    votes = {(row["id"], row["variant"]): row for row in rows if row["review"] != "planner_hold"}
    receipts = {
        (r["id"], r["variant"]): r["receipt"] for r in json.loads(results["reviews.benchmark.json"])
    }
    if (
        len(rows) != 120
        or len(audit) != 75
        or receipts
        != {key: digest(item.model_dump(mode="json")) for key, (item, _) in audit.items()}
        or len(votes) != 75
        or len(original) != 50
        or len(contexts) != 25
        or proposals.keys() != contexts.keys()
        or summary["paired"] != compare.paired(rows)
    ):
        raise ValueError("Incomplete comparison")
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>CloudShift | Review evidence</title><style>{STYLE}",
        ".band{grid-template-columns:15em 1fr}.track span{font-size:.8rem}"
        "@media(max-width:740px){.band{grid-template-columns:1fr}}</style><body>",
        "<header><small>CLOUDSHIFT / REVIEW EVIDENCE</small>",
        "<h1>How did a synthetic week change the reviews?</h1>",
        "<p>25 proposed cuts · 15 unchanged holds · 40 development cases. "
        "Each week projects the same two-minute baseline through daily cycles and bursts. "
        "These histories cannot establish workload safety or billed savings.</p></header>",
        '<h2>Votes on the same 25 proposals</h2><div class="chart"><div class="legend">',
        *(f'<span><i class="{style}"></i>{label}</span>' for label, style in VOTES.values()),
        "</div>",
    ]
    arm: review.Arm
    for arm in advisory.ARMS:
        parts.append(band(NAMES[arm] + " · 2 min", [original[k, arm] for k in proposals]))
    metrics = []
    conflicts = []
    for arm in review.ARMS:
        name = NAMES[arm]
        week = [votes[k, arm]["review"] for k in proposals]
        parts.append(band(name + " · 7 days", week))
        data = summary["variants"][arm]
        counts = Counter(votes[k, arm]["outcome"] for k in proposals)
        if Counter(week) != data["opinions"]:
            raise ValueError("Inconsistent review totals")
        conflicts.append(
            [
                name,
                str(data["invalid_attempts"].get("blockers", 0)),
                str(counts["unavailable"] - data["unknown_usage"]),
                str(data["unknown_usage"]),
            ]
        )
        metrics.append(
            [
                name,
                str(counts["match"]),
                str(counts["outside_bounds"]),
                str(data["recorded_reviews"]),
                str(data["generations"]),
                f"{data['median_review_ms'] / 1000:.2f} s",
                f"${float(data['estimated_usd']):.5f}",
            ]
        )
    parts.extend(
        [
            "</div><p>Only conditional support retains the original cut for scoring. "
            "An unavailable review earns no credit. The short study tested two workflows.</p>",
            "<h2>Results with generated history</h2>",
            table(
                [
                    "Workflow",
                    "Within bounds",
                    "Outside bounds",
                    "Receipts",
                    "Calls",
                    "Median time",
                    "Est. cost",
                ],
                metrics,
            ),
            f"<p>Recorded usage totals ${float(summary['recorded_usd']):.5f}. "
            f"${float(summary['reserved_unknown_usd']):.2f} is reserved for unknown usage. "
            "Calls, timing and costs use saved reviews only. Changes require human approval.</p>",
            "<h2>Why reviews were unavailable</h2>",
            table(
                ["Workflow", "Conflicting attempts", "Failed after retry", "Interrupted"], conflicts
            ),
            "<p>A conditional vote conflicts with any unresolved blocker. Only one repair "
            "is allowed per role. An interrupted review is never retried.</p>",
        ]
    )
    breakdown = Counter(
        (bool(ctx.cpu.minutes_above or ctx.memory.minutes_above), proposals[k]["outcome"])
        for k, ctx in contexts.items()
    )
    parts.extend(
        [
            "<h2>Did demand exceed the proposed request?</h2>",
            table(
                ["Synthetic demand", "Within bounds", "Outside bounds"],
                [
                    [label, str(breakdown[flag, "match"]), str(breakdown[flag, "outside_bounds"])]
                    for flag, label in [
                        (True, "Exceeded CPU or memory"),
                        (False, "Stayed within both"),
                    ]
                ],
            ),
            "<p>Bounds come from a separate reference for the original proposals. "
            "Simulated demand above a request does not establish a service failure.</p>",
            "<h2>Inspect a proposal</h2>",
        ]
    )
    for k, proposal in proposals.items():
        ctx = contexts[k]
        exposure = []
        for title, request, samples in [
            ("CPU (m)", proposal["proposed_cpu_m"], ctx.cpu),
            ("Memory (MiB)", str(int(proposal["proposed_memory_bytes"]) // 2**20), ctx.memory),
        ]:
            exposure.append([title, request, *(str(v) for v in samples.model_dump().values())])
        decisions = []
        for arm in review.ARMS:
            name = NAMES[arm]
            row = votes[k, arm]
            record, vote = audit[k, arm]
            if (
                row["observation_sha256"] != proposal["observation_sha256"]
                or row["history_id"] != ctx.history_id
                or row["review"] != vote
            ):
                raise ValueError("Mismatched history or proposal")
            short = VOTES[original[k, arm]][0] if arm in advisory.ARMS else "—"
            decisions.append(
                [name, short, VOTES[vote][0], OUTCOMES[row["outcome"]], blockers(record)]
            )
        parts.extend(
            [
                f"<details><summary>{escape(k)} · "
                f"{escape(proposal['category'].replace('_', ' '))} · "
                f"{OUTCOMES[proposal['outcome']]}</summary>",
                table(
                    [
                        "Resource",
                        "Proposed",
                        "p95",
                        "p99",
                        "Peak",
                        "Min above",
                        "Days above",
                        "Longest run (min)",
                    ],
                    exposure,
                ),
                f"<p>{escape(ctx.evidence.read('load'))}</p>",
                table(["Workflow", "2 min", "With 7 days", "7-day score", "Blockers"], decisions),
                f"<p>{escape(ctx.evidence.read('health'))}</p></details>",
            ]
        )
    return "\n".join([*parts, "</body></html>"])


def main() -> None:
    frames = {case.id: corpus.build(case) for case in corpus.observations()}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts, inputs = runner.prepare(plans)
    benchmark.archive(inputs, verify=True)
    marker = runner.LEDGER / review.INTERRUPTION
    gap = advisory.read(marker, review.Interruption) if marker.exists() else None
    study = runner.registered_study(inputs, gap)
    results = runner.score(frames, plans, contexts, study, runner.LEDGER)
    folder = benchmark.archive(results, verify=True)
    _, audit = review.run(runner.LEDGER, plans, contexts, study)
    _, reports = advisory.replay(compare.LEDGER, plans)
    earlier: dict[tuple[str, str], str] = {
        (key, arm): report.advisory.review.support if report.advisory else "unavailable"
        for (key, arm), report in reports.items()
    }
    content = render(benchmark.generate()["rows.benchmark.csv"], earlier, contexts, results, audit)
    path = benchmark.OUTPUT / f"{folder.name}-{digest(content)[:8]}.benchmark.html"
    if path.resolve() != path:
        raise ValueError("Redirected report")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(content.encode())
    if path.read_bytes() != content.encode():
        raise ValueError("Report differs from the verified studies")
    print("Verified local report", path.relative_to(benchmark.ROOT))


if __name__ == "__main__":
    main()

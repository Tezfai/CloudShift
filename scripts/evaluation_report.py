"""Inspect one complete held-out comparison offline, including its policy counterfactual."""

import csv
import json
from collections import Counter
from html import escape
from io import StringIO

from benchmarks import corpus, final_reviews, history, scoring
from pydantic import TypeAdapter
from scripts import benchmark, compare
from scripts import evaluation as ev
from scripts.benchmark_report import OUTCOMES, STYLE, table

from cloudshift.inventory import digest
from cloudshift.sizing import MIB

NAMES = {
    "deterministic": "Planner",
    "vpa_off": "VPA Off",
    "single": "Single agent",
    "multi": "Multi-agent",
    "multi_without_risk": "Without Risk Analyst",
    "without_policy_offline": "Without OPA",
}


def rate(raw: object) -> str:
    stat = scoring.Rate.model_validate(raw)
    if not stat.wilson_95:
        return "Undefined"
    low, high = stat.wilson_95
    return f"{stat.numerator}/{stat.denominator} ({low:.0%} to {high:.0%})"


def render(files: dict[str, bytes], labels: tuple[scoring.Reference, ...]) -> str:
    rows = list(csv.DictReader(StringIO(files["rows.benchmark.csv"].decode())))
    summary = json.loads(files["summary.benchmark.json"])
    answers = json.loads(files["reviews.benchmark.json"])
    votes = {(a["id"], a["variant"]): a["vote"] for a in answers}
    if (
        len(rows) != 120
        or len(labels) != 20
        or compare.paired(rows) != summary["paired"]
        or Counter(r["variant"] for r in rows) != {k: 20 for k in NAMES}
        or {r["id"] for r in rows} != {label.id for label in labels}
    ):
        raise ValueError("Incomplete held-out results")
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>CloudShift | Held-out evaluation</title><style>{STYLE}",
        ".band{grid-template-columns:12em 1fr}.track span{font-size:.8rem}"
        "@media(max-width:720px){.band{grid-template-columns:1fr}}</style><body>",
        "<header><small>CLOUDSHIFT / HELD-OUT EVALUATION</small>",
        "<h1>Which cuts held up?</h1>",
        "<p>20 synthetic workloads · 9 classes · 6 methods. Each decision is scored against "
        "a separately generated demand floor and placement limit. Workload performance and "
        "actual savings remain unmeasured.</p></header>",
        '<h2>Outcomes on the same 20 cases</h2><div class="chart"><div class="legend">',
        *(f'<span><i class="{k}"></i>{name}</span>' for k, name in OUTCOMES.items()),
        "</div>",
    ]
    scores = []
    for arm, title in NAMES.items():
        counts = Counter(r["outcome"] for r in rows if r["variant"] == arm)
        stats = summary["variants"][arm]
        parts.append(f'<div class="band"><b>{title}</b><div class="track">')
        for kind, description in OUTCOMES.items():
            n = counts[kind]
            if n:
                parts.append(
                    f'<span class="{kind}" title="{description}" style="width:{n * 5}%">{n}</span>'
                )
        parts.append("</div></div>")
        scores.append(
            [
                title,
                rate(stats["reference_precision"]),
                rate(stats["reference_recall"]),
                str(counts["outside_bounds"]),
                f"{float(stats['matched_potential_fraction']):.2%}",
            ]
        )
    parts.extend(
        [
            "</div><p>Missed means withholding a feasible cut. An out-of-bounds proposal "
            "can also miss an opportunity. An unavailable review receives no credit.</p>",
            table(
                ["Workflow", "Precision (95% CI)", "Recall (95% CI)", "Outside", "Potential"],
                scores,
            ),
            "<p>Descriptive Wilson intervals cover the share of proposals matching the reference "
            "and the share of reference opportunities found. Potential divides only matched "
            "request reductions by the modeled cost of all baselines.</p>",
            "<h2>Live model reviews</h2>",
        ]
    )
    costs = []
    for arm, data in summary["usage"].items():
        costs.append(
            [
                NAMES[arm],
                *(
                    str(data["votes"].get(k, 0))
                    for k in ("conditional", "insufficient", "oppose", "unavailable")
                ),
                str(data["generations"]),
                f"${float(data['recorded_usd']):.5f}",
            ]
        )
    control = summary["policy"]
    parts.extend(
        [
            table(
                [
                    "Workflow",
                    "Conditional",
                    "Insufficient",
                    "Opposed",
                    "Unavailable",
                    "Calls",
                    "Est. cost",
                ],
                costs,
            ),
            f"<p>Recorded usage ${float(summary['recorded_usd']):.5f}. Outstanding reservation "
            f"${float(summary['reserved_usd']):.2f}. All reviewers saw the same generated week "
            "based on each two-minute anchor. Only conditional support retained a proposal.</p>",
            "<h2>What did OPA block?</h2>",
            f"<p>OPA allowed {control['clean_allowed']} of {control['proposals']} clean previews. "
            f"It denied {control['negative_denied']} of {control['negative_controls']} "
            "altered controls. Controls are excluded from the 20 cases. The offline comparison "
            "reuses each full multi-agent decision and ignores only the OPA result. No gate "
            "was disabled on a live system.</p>",
            "<h2>Inspect each decision</h2>",
        ]
    )
    for ref in labels:
        group = {r["variant"]: r for r in rows if r["id"] == ref.id}
        plan = group["deterministic"]
        group_name = escape(plan["category"].replace("_", " "))
        parts.append(
            f"<details><summary>{escape(ref.id)} · {group_name} · Planner "
            f"{OUTCOMES[plan['outcome']].lower()}</summary>"
        )
        parts.append(
            f"<p>Current {int(plan['current_cpu_m'])}m and "
            f"{int(plan['current_memory_bytes']) // MIB} MiB. "
            f"Reference minimum {ref.min_cpu_m}m and {ref.min_memory_mib} MiB. "
            f"Placement limit {ref.max_cpu_m}m and {ref.max_memory_mib} MiB. "
            f"Reference block · {ref.block}.</p>"
        )
        decisions = []
        for arm, title in NAMES.items():
            row = group[arm]
            vote = votes.get((ref.id, "multi" if arm == "without_policy_offline" else arm), "—")
            memory = row["proposed_memory_bytes"]
            decisions.append(
                [
                    title,
                    vote,
                    OUTCOMES[row["outcome"]],
                    row["proposed_cpu_m"] or "—",
                    f"{int(memory) / MIB:.2f}" if memory else "—",
                    (row["violations"] or row["reasons"] or "—")
                    .replace("_", " ")
                    .replace("|", ", "),
                ]
            )
        parts.extend(
            [
                table(["Workflow", "Vote", "Outcome", "CPU (m)", "MiB", "Reason"], decisions),
                "</details>",
            ]
        )
    return "\n".join([*parts, "</body></html>"])


def main() -> None:
    split, cases = ev.inputs()
    frames = {c.id: corpus.build(c) for c in cases}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts = {
        k: history.contextualize(p, history.generate(p))
        for k, p in plans.items()
        if p.decision.candidate
    }
    offline = ev.prepare(split, frames, plans, contexts, fresh=False)
    batch, results = final_reviews.run(
        ev.LEDGER, digest(offline.model_dump(mode="json")), plans, contexts
    )
    predictions = ev.predict(plans, frames, offline, results)
    labels = TypeAdapter(tuple[scoring.Reference, ...]).validate_json(
        ev.checked("reference.heldout.json", split.references), strict=True
    )
    files = ev.score(cases, labels, frames, predictions, batch, results, offline)
    archive = benchmark.archive(files, verify=True)
    content = render(files, labels)
    path = benchmark.OUTPUT / f"{archive.name}-{digest(content)[:8]}.benchmark.html"
    if path.resolve() != path:
        raise ValueError("Redirected output")
    if not path.exists():
        with path.open("xb") as out:
            out.write(content.encode())
    if path.read_bytes() != content.encode():
        raise ValueError("Report does not match the verified archive")
    print("Verified report", path.relative_to(benchmark.ROOT))


if __name__ == "__main__":
    main()

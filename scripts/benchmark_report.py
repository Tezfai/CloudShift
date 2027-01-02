"""Render a read-only, self-contained report from a verified four-way comparison."""

import csv
import json
from collections import Counter
from html import escape
from io import StringIO
from pathlib import Path

from benchmarks import scoring
from benchmarks.corpus import DATA, read_table
from scripts import benchmark, compare, vpa

from cloudshift.inventory import digest

NAMES = {
    "deterministic": "Planner",
    "vpa_off": "VPA Off",
    "single": "Single agent",
    "multi": "Multi-agent",
}
OUTCOMES = {
    "match": "Within bounds",
    "outside_bounds": "Outside bounds",
    "correct_hold": "Correct hold",
    "missed": "Missed",
    "unavailable": "Unavailable",
}

STYLE = """
*{box-sizing:border-box}body{margin:auto;max-width:1100px;padding:3vw 4vw 5rem;
font:16px/1.55 system-ui,sans-serif;color:#152a43;background:#f8fafc}
header{border-top:5px solid #126164;padding-top:1.3rem}
h1{font-size:clamp(2rem,5vw,3.2rem);line-height:1.1;letter-spacing:-.04em;margin:.6rem 0}
h2{font-size:1.4rem;margin:2rem 0 .4rem;letter-spacing:-.02em}
p{color:#455569;max-width:84ch;margin:.5rem 0 1rem}
small{color:#126164;letter-spacing:.09em;font-weight:700}
.chart{background:white;padding:1.2rem;border:1px solid #dde4ea;border-radius:12px}
.band{display:grid;grid-template-columns:8em 1fr;align-items:center;gap:.7em;margin:.6rem 0}
.track{display:flex;overflow:hidden;border-radius:4px;min-height:2em}
.track span{text-align:center;line-height:2em;font-weight:650;font-size:.85em}
.match{background:#12695e;color:white}.outside_bounds{background:#ad421a;color:white}
.correct_hold{background:#bbd3e9}.missed{background:#f3d587}.unavailable{background:#55566e;color:white}
.legend{display:flex;gap:1rem;flex-wrap:wrap;font-size:.85rem;margin-bottom:1.2rem}
i{display:inline-block;height:.8em;width:.8em;border-radius:2px;margin-right:.35rem}
.scroll{overflow:auto}table{border-collapse:collapse;white-space:nowrap;width:100%;
font-variant-numeric:tabular-nums;background:white;font-size:.9rem}
td,th{padding:.55rem .7rem;border-bottom:1px solid #dde4ea;text-align:right}
th{background:#eef3f9}th:first-child,td:first-child{text-align:left}
summary{cursor:pointer;font-weight:650;padding:.9em 0}
details{border-top:1px solid #cfd9e2}
@media(max-width:650px){.band{grid-template-columns:1fr;gap:.2em}.chart{padding:.7rem}}
@media print{*{print-color-adjust:exact}details{break-inside:avoid}}
"""


def table(headings: list[str], rows: list[list[str]]) -> str:
    header = "".join(f'<th scope="col">{escape(h)}</th>' for h in headings)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        f'<div class="scroll"><table><thead><tr>{header}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def render(files: dict[str, bytes]) -> str:
    summary = json.loads(files["summary.benchmark.json"])
    rows = list(csv.DictReader(StringIO(files["rows.benchmark.csv"].decode())))
    if Counter(r["variant"] for r in rows) != {arm: 40 for arm in NAMES}:
        raise ValueError("Incomplete development comparison")
    if compare.paired(rows) != summary["paired"]:
        raise ValueError("Mismatched comparison")
    parts = [
        '<!doctype html><html lang="en"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta http-equiv="Content-Security-Policy" '
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>CloudShift | Development comparison</title><style>{STYLE}</style><body>",
        "<header><small>CLOUDSHIFT / DEVELOPMENT BENCHMARK</small>",
        "<h1>Which cuts met the reference?</h1>",
        "<p>40 synthetic workloads · 9 classes · 24 reference opportunities. "
        "Each row uses the same inputs. These bounds do not establish production safety "
        "or actual savings.</p></header>",
        '<h2>Decisions across all 40 cases</h2><div class="chart"><div class="legend">',
        *(f'<span><i class="{k}"></i>{v}</span>' for k, v in OUTCOMES.items()),
        "</div>",
    ]
    metrics = []
    reviews = []
    for arm, name in NAMES.items():
        counts = Counter(r["outcome"] for r in rows if r["variant"] == arm)
        variant = summary["variants"][arm]
        overall = variant["overall"]
        parts.append(f'<div class="band"><b>{name}</b><div class="track">')
        for k, title in OUTCOMES.items():
            if counts[k]:
                parts.append(
                    f'<span class="{k}" style="width:{counts[k] * 2.5}%" '
                    f'title="{title}">{counts[k]}</span>'
                )
        parts.append("</div></div>")
        precision = overall["reference_precision"]["fraction"]
        metrics.append(
            [
                name,
                str(overall["proposals"]),
                str(counts["match"]),
                "Undefined" if precision is None else f"{precision:.1%}",
                f"{overall['reference_recall']['fraction']:.1%}",
                f"{float(overall['matched_potential_fraction']):.2%}",
            ]
        )
        if arm in ("single", "multi"):
            u = variant["usage"]
            reviews.append(
                [
                    name,
                    *(
                        str(u["support"].get(k, 0))
                        for k in ("conditional", "insufficient", "oppose", "unavailable")
                    ),
                    str(u["responses"]),
                    f"{u['median_review_ms'] / 1000:.2f} s",
                    f"${float(u['estimated_usd']):.5f}",
                ]
            )
    parts.extend(
        [
            "</div>",
            "<p>Missed means a hold on an opportunity. An outside-bounds "
            "proposal can also miss an opportunity. Unavailable reviews receive no credit.</p>",
            table(
                ["Method", "Reductions", "Matches", "Precision", "Recall", "Modeled potential"],
                metrics,
            ),
            "<p>Precision uses retained reductions. Recall uses all 24 opportunities. "
            "Potential uses matched reductions divided by all 40 baseline costs. "
            "A VPA target that raises either resource counts as a hold for this task.</p>",
            "<h2>Review of the 25 planner proposals</h2>",
            table(
                [
                    "Reviewer",
                    "Conditional",
                    "Insufficient",
                    "Opposed",
                    "Unavailable",
                    "Model calls",
                    "Median time",
                    "Est. cost",
                ],
                reviews,
            ),
            "<p>Only conditional support retains a cut. Neither reviewer can change the quantities "
            "or reverse the other 15 holds. No workload trials ran.</p>",
            "<h2>Inspect individual cases</h2>",
        ]
    )
    labels = read_table(DATA / "reference.csv", scoring.Reference, scoring.REFERENCE_SHA256)
    if {r["id"] for r in rows} != {label.id for label in labels}:
        raise ValueError("Unexpected cases")
    for label in labels:
        key = label.id
        group = {r["variant"]: r for r in rows if r["id"] == key}
        base = group["deterministic"]
        category = escape(base["category"].replace("_", " "))
        opportunity = "Opportunity" if base["opportunity"] == "True" else "No feasible cut"
        parts.append(f"<details><summary>{escape(key)} · {category} · {opportunity}</summary>")
        parts.append(
            f"<p>Current requests {int(base['current_cpu_m'])}m and "
            f"{int(base['current_memory_bytes']) // 2**20} MiB. "
            f"Reference minimum {label.min_cpu_m}m and {label.min_memory_mib} MiB. "
            f"Slot capacity {label.max_cpu_m}m and {label.max_memory_mib} MiB. "
            f"Reference block &middot; {label.block}.</p>"
        )
        details = []
        for arm, name in NAMES.items():
            row = group[arm]
            memory = row["proposed_memory_bytes"]
            details.append(
                [
                    name,
                    OUTCOMES[row["outcome"]],
                    row["proposed_cpu_m"] or "—",
                    f"{int(memory) / 2**20:.2f}" if memory else "—",
                    (row["violations"] or row["reasons"] or "—")
                    .replace("_", " ")
                    .replace("|", ", "),
                ]
            )
        parts.extend(
            [
                table(["Method", "Decision", "CPU (m)", "Memory (MiB)", "Reason"], details),
                "</details>",
            ]
        )
    parts.append("</body></html>")
    return "\n".join(parts)


def main() -> None:
    frames = vpa.observations()
    plans = {k: f.plan() for k, f in frames.items()}
    base = benchmark.generate(vpa.load())
    benchmark.archive(base, verify=True)
    files = compare.compare(base, frames, plans, compare.LEDGER)
    archive = benchmark.archive(files, verify=True)
    content = render(files)
    path: Path = benchmark.OUTPUT / f"{archive.name}-{digest(content)[:8]}.benchmark.html"
    if path.resolve() != path:
        raise ValueError("Redirected report")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(content.encode())
    if path.read_bytes() != content.encode():
        raise ValueError("Report differs from the verified comparison")
    print("Verified local report", path.relative_to(benchmark.ROOT))


if __name__ == "__main__":
    main()

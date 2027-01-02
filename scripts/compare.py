"""Paired AI advisory comparison. Only the live action can open a model client."""

import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from io import StringIO
from itertools import combinations
from pathlib import Path
from statistics import median

import httpx2
from benchmarks import advisory, corpus, scoring
from scripts import benchmark, vpa

from cloudshift import agents
from cloudshift.agent_provider import AgentSettings
from cloudshift.inventory import digest
from cloudshift.planner import Review

LEDGER = benchmark.OUTPUT / "reviews-v1"


def prediction(
    frame: corpus.Inputs, plan: Review, report: agents.Report | None
) -> scoring.Prediction:
    """Only conditional support retains the unchanged planner candidate for scoring."""
    candidate = plan.decision.candidate
    if candidate is None:
        if report is not None:
            raise ValueError("Analysis cannot override a hold")
        return scoring.Prediction(
            observation_sha256=frame.fingerprint,
            proposed=None,
            reasons=tuple(plan.decision.reasons),
        )
    if not report:
        raise ValueError("Missing analysis")
    if not report.advisory:
        return scoring.Prediction(
            observation_sha256=frame.fingerprint,
            proposed=None,
            reasons=("invalid_output",),
            unavailable=True,
        )
    support = report.advisory.review.support
    keep = support == "conditional"
    return scoring.Prediction(
        observation_sha256=frame.fingerprint,
        proposed=candidate.proposed if keep else None,
        reasons=() if keep else (support,),
    )


def usage(reports: list[agents.Report]) -> dict[str, object]:
    return {
        "reviews": len(reports),
        "responses": sum(r.usage.calls for r in reports),
        "input_tokens": sum(r.usage.input_tokens for r in reports),
        "cached_tokens": sum(r.usage.cached_tokens for r in reports),
        "output_tokens": sum(r.usage.output_tokens for r in reports),
        "median_review_ms": median(
            round((r.ended - r.started).total_seconds() * 1000) for r in reports
        ),
        "estimated_usd": str(sum(r.estimated_usd for r in reports)),
        "support": dict(
            Counter(r.advisory.review.support if r.advisory else "unavailable" for r in reports)
        ),
    }


def paired(rows: list[dict[str, str]]) -> dict[str, object]:
    """Paired counts preserve tradeoffs that marginal percentages hide."""
    groups: dict[str, dict[str, dict[str, str]]] = {}
    for row in rows:
        group = groups.setdefault(row["variant"], {})
        if row["id"] in group:
            raise ValueError("Repeated observation")
        group[row["id"]] = row
    results: dict[str, object] = {}
    for (left, a), (right, b) in combinations(groups.items(), 2):
        if a.keys() != b.keys() or any(
            a[k]["observation_sha256"] != b[k]["observation_sha256"] for k in a
        ):
            raise ValueError("Incomparable variants")
        available = [k for k in a if "unavailable" not in (a[k]["outcome"], b[k]["outcome"])]
        metrics = {}
        for outcome in ("match", "outside_bounds"):
            flags = Counter(
                (a[k]["outcome"] == outcome, b[k]["outcome"] == outcome) for k in available
            )
            metrics[outcome] = {
                "both": flags[True, True],
                "left_only": flags[True, False],
                "right_only": flags[False, True],
                "neither": flags[False, False],
            }
        results[f"{left}_vs_{right}"] = {
            "left": left,
            "right": right,
            "paired": len(available),
            "unavailable": len(a) - len(available),
            **metrics,
        }
    return results


def compare(
    base: dict[str, bytes], frames: dict[str, corpus.Inputs], plans: dict[str, Review], ledger: Path
) -> dict[str, bytes]:
    batch, reports = advisory.replay(ledger, plans)
    summary = json.loads(base["summary.benchmark.json"])
    source = StringIO(base["rows.benchmark.csv"].decode())
    existing = list(csv.DictReader(source))
    stream = StringIO(newline="")
    writer = csv.DictWriter(
        stream, ["variant", "source", *scoring.Row.model_fields], lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(existing)
    records = []
    for arm in advisory.ARMS:
        answers = {
            k: prediction(frame, plans[k], reports.get((k, arm))) for k, frame in frames.items()
        }
        results = scoring.evaluate(corpus.observations(), answers)
        arm_reports = [r for (_, name), r in reports.items() if name == arm]
        summary["variants"][arm] = {
            "status": "recorded_advisory",
            "model": batch.model,
            "overall": scoring.summarize(results),
            "by_category": {
                group: scoring.summarize(tuple(r for r in results if r.category == group))
                for group in corpus.SPLIT
            },
            "usage": usage(arm_reports),
        }
        for row in results:
            if row.observation_sha256 != frames[row.id].fingerprint:
                raise ValueError("Wrong observation")
            writer.writerow({"variant": arm, "source": "recorded_advisory", **row.model_dump()})
            record = reports.get((row.id, arm))
            if record:
                records.append(
                    {
                        "id": row.id,
                        "variant": arm,
                        "observation_sha256": row.observation_sha256,
                        "support": record.advisory.review.support if record.advisory else None,
                        "usage": record.usage.model_dump(),
                        "estimated_usd": str(record.estimated_usd),
                        "record_digest": digest(record.model_dump(mode="json")),
                    }
                )
    summary["paired"] = paired(list(csv.DictReader(StringIO(stream.getvalue()))))
    summary["estimated_usd"] = str(sum(r.estimated_usd for r in reports.values()))
    protocol = json.loads(base["protocol.benchmark.json"])
    protocol["batch"] = batch.model_dump(mode="json")
    protocol["review_rule"] = "conditional_support_only"
    protocol["comparison_source_digest"] = digest(Path(__file__).read_text("utf-8"))
    summary["protocol_sha256"] = digest(protocol)
    return {
        **base,
        "protocol.benchmark.json": benchmark._json(protocol),
        "summary.benchmark.json": benchmark._json(summary),
        "rows.benchmark.csv": stream.getvalue().encode(),
        "reviews.benchmark.json": benchmark._json(records),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "live", "verify"))
    parser.add_argument("--budget-usd", help="Total approved USD for this batch, up to 0.50")
    parser.add_argument(
        "--resume", action="store_true", help="Continue known completed reviews only"
    )
    args = parser.parse_args(argv)
    if (args.action == "live") != (args.budget_usd is not None) or (
        args.resume and args.action != "live"
    ):
        parser.error("Pass --budget-usd only with live. Resume also requires live.")
    step = "checking both offline baselines"
    try:
        frames = vpa.observations()
        plans = {key: frame.plan() for key, frame in frames.items()}
        base = benchmark.generate(vpa.load())
        benchmark.archive(base, verify=True)
        schedule = list(advisory.schedule(plans))
        if len(schedule) != 50:
            raise ValueError("Unexpected candidate count")
        print(
            f"{len(plans)} development cases, {len(schedule) // 2} eligible per AI variant",
            flush=True,
        )
        if args.action == "prepare":
            print("Offline preparation only. No model requests.")
            return 0
        if args.action == "live":
            step = "checking provider settings and authorization"
            settings = AgentSettings()
            batch = advisory.register(plans, settings, Decimal(args.budget_usd))
            step = "checking or collecting the one-use review batch"
            with httpx2.Client(trust_env=False) as client:
                advisory.execute(LEDGER, plans, batch, client, settings, resume=args.resume)
        step = "verifying paired results"
        files = compare(base, frames, plans, LEDGER)
        folder = benchmark.archive(files, verify=args.action == "verify")
    except (
        OSError,
        ArithmeticError,
        ValueError,
        RuntimeError,
        KeyError,
        RecursionError,
        csv.Error,
    ):
        parser.exit(
            1, f"Comparison stopped while {step}. Inspect the local records before retrying.\n"
        )
    print(f"Verified comparison in .local/benchmarks/{folder.name}")
    print("Total estimated USD", json.loads(files["summary.benchmark.json"])["estimated_usd"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Prepare or verify a synthetic history study. Only explicit live runs may spend."""

import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from io import StringIO
from pathlib import Path
from statistics import median

import httpx2
from benchmarks import advisory, corpus, history, history_review, scoring
from scripts import benchmark, compare

from cloudshift.agent_provider import AgentSettings, Failure
from cloudshift.inventory import Digest, digest
from cloudshift.planner import Review

LEDGER = benchmark.OUTPUT / "history-reviews-v1"


def prepare(plans: dict[str, Review]) -> tuple[dict[str, history.Context], dict[str, bytes]]:
    contexts = {}
    weeks = {}
    table = StringIO(newline="")
    writer = csv.writer(table, lineterminator="\n")
    writer.writerow(
        [
            "id",
            "observation_id",
            "history_id",
            "proposal_ref",
            "cpu_p95_m",
            "cpu_p99_m",
            "cpu_peak_m",
            "cpu_minutes_over",
            "cpu_days_over",
            "cpu_longest_run_min",
            "memory_p95_mib",
            "memory_p99_mib",
            "memory_peak_mib",
            "memory_minutes_over",
            "memory_days_over",
            "memory_longest_run_min",
        ]
    )
    for key, plan in plans.items():
        if not plan.decision.candidate:
            continue
        week = history.generate(plan)
        ctx = history.contextualize(plan, week)
        contexts[key] = ctx
        weeks[key] = week.model_dump(mode="json")
        writer.writerow(
            [
                key,
                plan.evidence.evidence_id,
                ctx.history_id,
                ctx.evidence.proposal_ref,
                *ctx.cpu.model_dump().values(),
                *ctx.memory.model_dump().values(),
            ]
        )
    if len(contexts) != 25 or len(plans) != 40:
        raise ValueError("Unexpected development population")
    spec = {
        "study": history.VERSION,
        "source": "synthetic_sensitivity_only",
        "short_protocol": advisory.fingerprint(plans),
        "order": list(history_review.schedule(plans)),
        "sources": {
            "benchmarks/history.py": digest(Path(history.__file__).read_text("utf-8")),
            "history_review.py": digest(Path(history_review.__file__).read_text("utf-8")),
            "history.py": digest(Path(__file__).read_text("utf-8")),
        },
        "planner_inputs": benchmark._sources(),
        "hours": history.HOURS,
        "minutes_per_hour": 60,
        "seed": corpus.SEED,
        "rule": "conditional_support_only",
        "workload_execution": False,
    }
    files = {
        "study.benchmark.json": benchmark._json(spec),
        "windows.benchmark.json": benchmark._json(weeks),
        "facts.benchmark.json": benchmark._json(
            {k: v.model_dump(mode="json") for k, v in contexts.items()}
        ),
        "exposure.benchmark.csv": table.getvalue().encode(),
    }
    return contexts, files


def fingerprint(files: dict[str, bytes]) -> Digest:
    return digest({name: digest(value.decode()) for name, value in files.items()})


def registered_study(files: dict[str, bytes], gap: history_review.Interruption | None) -> Digest:
    """Check both archives. Recovery can only change the recorder and CLI code."""
    current = fingerprint(files)
    if gap is None:
        return current
    if current != gap.continuation:
        raise ValueError("Changed continuation")
    folder = benchmark.OUTPUT / gap.original_archive
    name = "study.benchmark.json"
    path = folder / name
    if path.resolve() != path or path.stat().st_size > 128_000:
        raise ValueError("Invalid original study")
    original = path.read_bytes()
    previous = {**files, name: original}
    if benchmark.archive(previous, verify=True) != folder:
        raise ValueError("Changed original study")
    spec = json.loads(files[name])
    before = json.loads(original)
    # The first archive used the basename for both history modules. Their generated
    # windows, facts and exposure table must still match the original byte for byte.
    if "benchmarks/history.py" not in before["sources"]:
        del spec["sources"]["benchmarks/history.py"]
    for source in ("history_review.py", "history.py"):
        spec["sources"][source] = before["sources"][source]
    if benchmark._json(spec) != original:
        raise ValueError("Cannot change the registered experiment")
    return fingerprint(previous)


def score(
    frames: dict[str, corpus.Inputs],
    plans: dict[str, Review],
    contexts: dict[str, history.Context],
    study_id: str,
    ledger: Path,
) -> dict[str, bytes]:
    protocol, results = history_review.run(ledger, plans, contexts, study_id)
    output = StringIO(newline="")
    writer = csv.DictWriter(
        output, ["variant", "history_id", "review", *scoring.Row.model_fields], lineterminator="\n"
    )
    writer.writeheader()
    variants = {}
    records = []
    measured = Decimal(0)
    reserved = Decimal(0)
    for arm in history_review.ARMS:
        predictions = {}
        receipts = []
        opinions = {}
        for key, plan in plans.items():
            candidate = plan.decision.candidate
            vote = None
            if candidate:
                receipt, vote = results[key, arm]
                opinions[key] = vote
                costs = None
                usage = None
                elapsed = None
                missing = Decimal(0)
                if isinstance(receipt, history_review.Receipt):
                    receipts.append(receipt)
                    costs = str(receipt.usage.usd)
                    usage = receipt.usage.model_dump()
                    elapsed = receipt.elapsed_ms
                    measured += receipt.usage.usd
                else:
                    missing = receipt.reserved_usd
                    reserved += missing
                records.append(
                    {
                        "id": key,
                        "variant": arm,
                        "vote": vote,
                        "history_id": contexts[key].history_id,
                        "receipt": digest(receipt.model_dump(mode="json")),
                        "elapsed_ms": elapsed,
                        "usage": usage,
                        "estimated_usd": costs,
                        "reserved_unknown_usd": str(missing),
                    }
                )
            proposal = candidate.proposed if candidate and vote == "conditional" else None
            reasons = tuple(plan.decision.reasons)
            if vote:
                reasons = () if proposal else (vote,)
            predictions[key] = scoring.Prediction(
                observation_sha256=frames[key].fingerprint,
                proposed=proposal,
                reasons=reasons,
                unavailable=vote == "unavailable",
            )
        rows = scoring.evaluate(corpus.observations(), predictions)
        for row in rows:
            writer.writerow(
                {
                    "variant": arm,
                    "history_id": contexts[row.id].history_id if row.id in contexts else "",
                    "review": opinions.get(row.id, "planner_hold"),
                    **row.model_dump(),
                }
            )
        variants[arm] = {
            "overall": scoring.summarize(rows),
            "by_category": {
                group: scoring.summarize(tuple(row for row in rows if row.category == group))
                for group in corpus.SPLIT
            },
            "opinions": dict(Counter(opinions.values())),
            "recorded_reviews": len(receipts),
            "unknown_usage": len(opinions) - len(receipts),
            "median_review_ms": median(r.elapsed_ms for r in receipts),
            "generations": sum(r.usage.calls for r in receipts),
            "input_tokens": sum(r.usage.input_tokens for r in receipts),
            "cached_tokens": sum(r.usage.cached_tokens for r in receipts),
            "output_tokens": sum(r.usage.output_tokens for r in receipts),
            "estimated_usd": str(sum(r.usage.usd for r in receipts)),
            "invalid_attempts": dict(
                Counter(s.error for r in receipts for s in r.attempts if s.error)
            ),
        }
    rows_text = output.getvalue()
    summary = {
        "protocol": protocol.model_dump(mode="json"),
        "variants": variants,
        "paired": compare.paired(list(csv.DictReader(StringIO(rows_text)))),
        "estimated_usd": str(measured) if not reserved else None,
        "recorded_usd": str(measured),
        "reserved_unknown_usd": str(reserved),
        "upper_estimate_usd": str(measured + reserved),
        "slo_pass_rate": None,
        "validated_reduction": None,
        "feasible_node_reduction": None,
        "actual_billed_savings": None,
    }
    return {
        "summary.benchmark.json": benchmark._json(summary),
        "reviews.benchmark.json": benchmark._json(records),
        "rows.benchmark.csv": rows_text.encode(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "live", "verify", "abandon"))
    parser.add_argument("--slot", type=int, choices=range(1, 76), metavar="N")
    parser.add_argument("--original", help="Original preparation archive ID")
    parser.add_argument("--budget-usd", help="New total authorization in USD, at most 0.50")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    if (args.action == "live") != (args.budget_usd is not None) or (
        args.resume and args.action != "live"
    ):
        parser.error("Only live takes a mandatory budget and optional resume flag")
    if (args.action == "abandon") != (args.slot is not None) or (args.action == "abandon") != (
        args.original is not None
    ):
        parser.error("Only abandon takes a mandatory slot and original archive")
    step = "checking development inputs"
    try:
        frames = {case.id: corpus.build(case) for case in corpus.observations()}
        plans = {k: f.plan() for k, f in frames.items()}
        contexts, files = prepare(plans)
        step = "checking the prepared archive"
        folder = benchmark.archive(files, verify=args.action != "prepare")
        print(
            f"Synthetic history for {len(contexts)} candidates, 15 planner holds. "
            f"Inputs in .local/benchmarks/{folder.name}",
            flush=True,
        )
        if args.action == "prepare":
            print("75 scheduled reviews. Offline preparation only.")
            return 0
        marker = LEDGER / history_review.INTERRUPTION
        gap: history_review.Interruption | None
        if args.action == "abandon":
            step = "retiring the pending claim offline"
            claim = advisory.read(LEDGER / f"{args.slot:03}.benchmark.json", history_review.Claim)
            gap = history_review.Interruption(
                slot=args.slot,
                claim=digest(claim.model_dump(mode="json")),
                original_archive=args.original,
                continuation=fingerprint(files),
                reserved_usd=claim.reserved_usd,
            )
            history_review.run(LEDGER, plans, contexts, registered_study(files, gap), abandon=gap)
            print(f"Retired slot {gap.slot} as unavailable. USD {gap.reserved_usd} stays reserved.")
            return 0
        gap = advisory.read(marker, history_review.Interruption) if marker.exists() else None
        study_id = registered_study(files, gap)
        if args.action == "live":
            step = "checking new authorization and collecting reviews"
            settings = AgentSettings()
            with httpx2.Client(trust_env=False) as client:
                history_review.run(
                    LEDGER,
                    plans,
                    contexts,
                    study_id,
                    live=(settings, client, Decimal(args.budget_usd)),
                    resume=args.resume,
                )
        step = "checking recorded evidence"
        result = score(frames, plans, contexts, study_id, LEDGER)
        archive = benchmark.archive(result, verify=args.action == "verify")
    except (
        ValueError,
        ArithmeticError,
        OSError,
        RuntimeError,
        Failure,
        KeyError,
        RecursionError,
        csv.Error,
    ):
        parser.exit(1, f"Stopped while {step}. Inspect the local records before continuing.\n")
    print(f"Verified history comparison in .local/benchmarks/{archive.name}")
    print("Upper estimate USD", json.loads(result["summary.benchmark.json"])["upper_estimate_usd"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

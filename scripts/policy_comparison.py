"""Measure the isolated OPA filter against saved multi-agent decisions, entirely offline."""

import argparse
import csv
from io import StringIO

from benchmarks import advisory, corpus, history_review, policy_replay
from scripts import benchmark, history


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    frames = {c.id: corpus.build(c) for c in corpus.observations()}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts, inputs = history.prepare(plans)
    benchmark.archive(inputs, verify=True)
    marker = history.LEDGER / history_review.INTERRUPTION
    gap = advisory.read(marker, history_review.Interruption) if marker.exists() else None
    study = history.registered_study(inputs, gap)
    results = history.score(frames, plans, contexts, study, history.LEDGER)
    base = benchmark.archive(results, verify=True)
    allowed, controls = policy_replay.replay(plans)
    output = StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", "observation_sha256", "review", "opa", "with_policy", "without_policy"])
    retained = filtered = 0
    for row in csv.DictReader(StringIO(results["rows.benchmark.csv"].decode())):
        if row["variant"] != "multi":
            continue
        k = row["id"]
        if (row["review"] != "planner_hold") != (k in allowed):
            raise ValueError("Mismatched policy inputs")
        without = row["review"] == "conditional"
        with_policy = without and allowed[k]
        retained += int(without)
        filtered += int(without and not with_policy)
        writer.writerow(
            [k, frames[k].fingerprint, row["review"], allowed.get(k), with_policy, without]
        )
    summary = {
        "base": base.name,
        "execution": False,
        "policy": controls,
        "without_policy": retained,
        "with_policy": retained - filtered,
        "changed": filtered,
    }
    archive = benchmark.archive(
        {
            "summary.benchmark.json": benchmark._json(summary),
            "rows.benchmark.csv": output.getvalue().encode(),
        },
        verify=args.verify,
    )
    print(
        "Verified",
        archive.name,
        "clean allowed",
        controls["clean_allowed"],
        "negative denied",
        controls["negative_denied"],
        "of",
        controls["negative_controls"],
        "changed",
        filtered,
    )


if __name__ == "__main__":
    main()

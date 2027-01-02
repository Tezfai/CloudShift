"""Freeze, collect and replay the held-out comparison. Only live can contact a model."""

import argparse
import csv
import json
from collections import Counter
from decimal import Decimal
from io import StringIO
from pathlib import Path
from statistics import median

import httpx2
from benchmarks import advisory, corpus, final_reviews, heldout, history, policy_replay, scoring
from benchmarks import history_review as hr
from benchmarks import vpa as projection
from pydantic import TypeAdapter
from scripts import benchmark, compare, policy, vpa

from cloudshift import agent_evidence, agent_provider, agents, consistent, safety
from cloudshift.inventory import Digest, Record, digest
from cloudshift.planner import Review
from cloudshift.services import unique_fields

ROOT = benchmark.OUTPUT / heldout.VERSION
SPLIT = ROOT / "split.benchmark.json"
BASE = ROOT / "offline.benchmark.json"
LEDGER = ROOT / "reviews"
COST_CAP = final_reviews.COST_CAP
METHODS: tuple[tuple[str, hr.Arm], ...] = (
    ("single", "single"),
    ("multi", "multi"),
    ("multi_without_risk", "multi_without_risk"),
    ("without_policy_offline", "multi"),
)


class Registration(Record):
    design: Digest
    anchors: Digest
    references: Digest


class Offline(Record):
    frozen: Digest
    capture: projection.Capture
    vpa_series: Digest
    allowed: dict[str, bool]
    controls: dict[str, object]
    proposals: dict[str, Digest]
    histories: dict[str, Digest]


def image() -> str:
    # Bind to the already verified upstream adapter instead of pulling a mutable tag.
    vpa.load()
    return str(
        json.loads((benchmark.OUTPUT / vpa.RECEIPT).read_bytes(), object_pairs_hook=unique_fields)[
            "image"
        ]
    )


def design() -> dict[str, object]:
    paths = [
        Path(f)
        for f in (
            heldout.__file__,
            final_reviews.__file__,
            history.__file__,
            hr.__file__,
            consistent.__file__,
            policy_replay.__file__,
            policy.__file__,
            safety.__file__,
            vpa.__file__,
            compare.__file__,
            __file__,
            advisory.__file__,
            agent_provider.__file__,
            agents.__file__,
            agent_evidence.__file__,
        )
    ]
    return {
        "version": heldout.VERSION,
        "seed": heldout.SEED,
        "classes": corpus.SPLIT,
        "variants": benchmark.VARIANTS,
        "model": final_reviews.MODEL,
        "contract": consistent.VERSION,
        "limits": final_reviews.LIMITS,
        "total_ceiling": str(COST_CAP),
        "per_review": str(advisory.REVIEW_CAP),
        "rule": "conditional_only",
        "vpa_image": image(),
        "vpa_repetitions": 2,
        "opa": policy.VERSION,
        "rego": policy.sha(policy.RULES),
        "planner": benchmark._sources(),
        "evaluation": {
            p.resolve().relative_to(benchmark.ROOT).as_posix(): digest(p.read_text("utf-8"))
            for p in paths
        },
        "execution": False,
    }


def freeze() -> None:
    if ROOT.resolve() != ROOT or ROOT.exists():
        raise ValueError("An evaluation is already registered or redirected")
    cases = heldout.observations()
    anchors = benchmark._json([c.model_dump(mode="json") for c in cases])
    refs = benchmark._json([heldout.reference(c).model_dump(mode="json") for c in cases])
    manifest = design()
    split = Registration(
        design=digest(manifest), anchors=digest(anchors.decode()), references=digest(refs.decode())
    )
    ROOT.mkdir()
    for file, data in [
        ("design.benchmark.json", benchmark._json(manifest)),
        ("anchors.heldout.json", anchors),
        ("reference.heldout.json", refs),
    ]:
        with (ROOT / file).open("xb") as stream:
            stream.write(data)
    advisory.write_once(SPLIT, split)
    print("Sealed 20 synthetic scenarios before prediction", digest(split.model_dump(mode="json")))


def checked(name: str, expected: Digest) -> bytes:
    path = ROOT / name
    if path.resolve() != path or path.stat().st_size > 128000:
        raise ValueError("Invalid evaluation artifact")
    data = path.read_bytes()
    if digest(data.decode()) != expected:
        raise ValueError("Changed evaluation artifact")
    return data


def inputs() -> tuple[Registration, tuple[heldout.Observation, ...]]:
    split = advisory.read(SPLIT, Registration)
    manifest = design()
    if split.design != digest(manifest) or (
        ROOT / "design.benchmark.json"
    ).read_bytes() != benchmark._json(manifest):
        raise ValueError("Frozen implementation changed")
    cases = TypeAdapter(tuple[heldout.Observation, ...]).validate_json(
        checked("anchors.heldout.json", split.anchors), strict=True
    )
    if cases != heldout.observations():
        raise ValueError("Changed held-out inputs")
    # Keep the reference opaque until all predictions have been sealed.
    checked("reference.heldout.json", split.references)
    return split, cases


def targets(
    capture: projection.Capture, frames: dict[str, corpus.Inputs]
) -> dict[str, scoring.Prediction]:
    samples = capture.samples
    if (
        capture.source != "supplied_capture"
        or capture.recommender_version != "1.8.1"
        or len(frames) != 20
        or samples[:20] != samples[20:]
        or [s.id for s in samples[:20]] != list(frames)
    ):
        raise ValueError("VPA requires two identical projections for each of 20 cases")
    return {s.id: s.predict(frames[s.id]) for s in samples[:20]}


def prepare(
    split: Registration,
    frames: dict[str, corpus.Inputs],
    plans: dict[str, Review],
    contexts: dict[str, history.Context],
    *,
    fresh: bool,
) -> Offline:
    # The existing pinned adapter accepts batches of 40 isolated windows.
    copies = json.loads(vpa.series(frames)) * 2
    data = json.dumps(copies, separators=(",", ":")).encode()
    if fresh:
        local = image()
        capture = vpa.run(local, data)
        targets(capture, frames)
        if capture != vpa.run(local, data):
            raise ValueError("Inconsistent repeated VPA projections")
        allowed, controls = policy_replay.replay(plans)
        if controls["negative_denied"] != controls["negative_controls"]:
            raise ValueError("Unexpected policy control result")
    else:
        saved = advisory.read(BASE, Offline)
        allowed, controls, capture = saved.allowed, saved.controls, saved.capture
        targets(capture, frames)
    if allowed.keys() != contexts.keys():
        raise ValueError("Incomplete OPA coverage")
    record = Offline(
        frozen=digest(split.model_dump(mode="json")),
        capture=capture,
        vpa_series=digest(copies),
        allowed=allowed,
        controls=controls,
        proposals={k: digest(p.model_dump(mode="json")) for k, p in plans.items()},
        histories={k: digest(v.model_dump(mode="json")) for k, v in contexts.items()},
    )
    if fresh and not BASE.exists():
        advisory.write_once(BASE, record)
    if advisory.read(BASE, Offline) != record:
        raise ValueError("Changed offline predictions")
    print(
        f"20 VPA projections, {len(contexts)} proposals, {len(contexts) * 3} review slots",
        flush=True,
    )
    return record


def predict(
    plans: dict[str, Review],
    frames: dict[str, corpus.Inputs],
    offline: Offline,
    results: final_reviews.Results,
) -> dict[str, dict[str, scoring.Prediction]]:
    if set(results) != set(hr.schedule(plans)):
        raise ValueError("Missing or unexpected advisory decisions")
    predictions: dict[str, dict[str, scoring.Prediction]] = {arm: {} for arm in benchmark.VARIANTS}
    predictions["vpa_off"] = targets(offline.capture, frames)
    for key, plan in plans.items():
        candidate = plan.decision.candidate
        stamp = frames[key].fingerprint
        deterministic = scoring.Prediction(
            observation_sha256=stamp,
            proposed=candidate.proposed if candidate else None,
            reasons=tuple(plan.decision.reasons),
        )
        predictions["deterministic"][key] = deterministic
        for method, arm in METHODS:
            result = deterministic
            if candidate:
                vote = results[key, arm].vote
                if vote != "conditional":
                    result = scoring.Prediction(
                        observation_sha256=stamp,
                        proposed=None,
                        reasons=(vote,),
                        unavailable=vote == "unavailable",
                    )
                elif method != "without_policy_offline" and not offline.allowed[key]:
                    result = scoring.Prediction(
                        observation_sha256=stamp, proposed=None, reasons=("policy_denied",)
                    )
            predictions[method][key] = result
    return predictions


def usage(results: final_reviews.Results, arm: hr.Arm) -> dict[str, object]:
    selected = [v for (_, name), v in results.items() if name == arm]
    receipts = [v.outcome.receipt for v in selected if v.outcome.receipt]
    return {
        "votes": dict(Counter(v.vote for v in selected)),
        "known": len(receipts),
        "unknown": len(selected) - len(receipts),
        "generations": sum(r.usage.calls for r in receipts),
        "input_tokens": sum(r.usage.input_tokens for r in receipts),
        "cached_tokens": sum(r.usage.cached_tokens for r in receipts),
        "output_tokens": sum(r.usage.output_tokens for r in receipts),
        "median_review_ms": median(r.elapsed_ms for r in receipts) if receipts else None,
        "recorded_usd": str(sum(r.usage.usd for r in receipts)),
        "invalid_attempts": dict(Counter(a.error for r in receipts for a in r.attempts if a.error)),
    }


def score(
    cases: tuple[heldout.Observation, ...],
    labels: tuple[scoring.Reference, ...],
    frames: dict[str, corpus.Inputs],
    predictions: dict[str, dict[str, scoring.Prediction]],
    batch: final_reviews.Batch,
    results: final_reviews.Results,
    offline: Offline,
) -> dict[str, bytes]:
    ids = [c.id for c in cases]
    if (
        len(set(ids)) != 20
        or [r.id for r in labels] != ids
        or set(ids) != frames.keys()
        or set(predictions) != set(benchmark.VARIANTS)
    ):
        raise ValueError("Incomplete or reordered evaluation")
    table = StringIO(newline="")
    writer = csv.DictWriter(table, ["variant", *scoring.Row.model_fields], lineterminator="\n")
    writer.writeheader()
    variants = {}
    for arm, decisions in predictions.items():
        if decisions.keys() != frames.keys() or any(
            row.observation_sha256 != frames[k].fingerprint for k, row in decisions.items()
        ):
            raise ValueError("Inconsistent observation binding")
        rows = tuple(
            scoring.score(c, decisions[c.id], label) for c, label in zip(cases, labels, strict=True)
        )
        for r in rows:
            writer.writerow({"variant": arm, **r.model_dump()})
        variants[arm] = scoring.summarize(rows)
    recorded = sum(
        (r.outcome.receipt.usage.usd for r in results.values() if r.outcome.receipt), Decimal(0)
    )
    reserved = (
        sum(r.outcome.interruption is not None for r in results.values())
        * batch.settings.review_limit_usd
    )
    summary = {
        "protocol": batch.model_dump(mode="json"),
        "variants": variants,
        "usage": {arm: usage(results, arm) for arm in hr.ARMS},
        "paired": compare.paired(list(csv.DictReader(StringIO(table.getvalue())))),
        "recorded_usd": str(recorded),
        "reserved_usd": str(reserved),
        "upper_usd": str(recorded + reserved),
        "policy": offline.controls,
        "policy_vote_reused": True,
        "slo_pass_rate": None,
        "validated_reduction": None,
        "feasible_node_reduction": None,
        "actual_billed_savings": None,
    }
    return {
        "summary.benchmark.json": benchmark._json(summary),
        "rows.benchmark.csv": table.getvalue().encode(),
        "reviews.benchmark.json": benchmark._json(
            [
                {
                    "id": k,
                    "variant": arm,
                    "vote": r.vote,
                    "outcome": digest(r.outcome.model_dump(mode="json")),
                }
                for (k, arm), r in results.items()
            ]
        ),
    }


def execute(action: str, budget: Decimal | None, resume: bool) -> None:
    if action == "freeze":
        freeze()
        return
    split, cases = inputs()
    frames = {c.id: corpus.build(c) for c in cases}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts = {
        k: history.contextualize(p, history.generate(p))
        for k, p in plans.items()
        if p.decision.candidate
    }
    offline = prepare(split, frames, plans, contexts, fresh=action == "prepare")
    if action == "prepare":
        return
    frozen = digest(offline.model_dump(mode="json"))
    if action == "live":
        if budget is None or not 0 < budget <= COST_CAP:
            raise ValueError("Invalid total authorization")
        settings = agent_provider.AgentSettings()
        with httpx2.Client(trust_env=False) as client:
            final_reviews.run(
                LEDGER, frozen, plans, contexts, live=(settings, client, budget), resume=resume
            )
    batch, results = final_reviews.run(LEDGER, frozen, plans, contexts)
    prediction = predict(plans, frames, offline, results)
    payload = {
        arm: {key: p.model_dump(mode="json") for key, p in preds.items()}
        for arm, preds in prediction.items()
    }
    benchmark.archive(
        {"predictions.benchmark.json": benchmark._json(payload)}, verify=action == "verify"
    )
    labels = TypeAdapter(tuple[scoring.Reference, ...]).validate_json(
        checked("reference.heldout.json", split.references), strict=True
    )
    output = score(cases, labels, frames, prediction, batch, results, offline)
    archive = benchmark.archive(output, verify=action == "verify")
    print(
        "Verified held-out archive",
        archive.name,
        "upper USD",
        json.loads(output["summary.benchmark.json"])["upper_usd"],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["freeze", "prepare", "live", "verify"])
    parser.add_argument("--budget-usd", type=Decimal)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if (args.action == "live") != (args.budget_usd is not None) or (
        args.resume and args.action != "live"
    ):
        parser.error("Only live requires a fresh budget and accepts resume")
    try:
        execute(args.action, args.budget_usd, args.resume)
    except (
        OSError,
        ArithmeticError,
        ValueError,
        RuntimeError,
        KeyError,
        agent_provider.Failure,
    ) as exc:
        parser.exit(
            1,
            f"Stopped during {args.action} ({type(exc).__name__}). Check the local ledger.\n",
        )


if __name__ == "__main__":
    main()

"""Reproduce the offline development benchmark. Never executes a workload or model."""

import argparse
import csv
import json
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from benchmarks import corpus, scoring, vpa

from cloudshift import planner
from cloudshift.inventory import digest
from cloudshift.pricing import LOCAL_RATES
from cloudshift.sizing import POLICIES

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / ".local" / "benchmarks"
VARIANTS = (
    "deterministic",
    "vpa_off",
    "single",
    "multi",
    "multi_without_risk",
    "without_policy_offline",
)


def _json(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _sources() -> dict[str, str]:
    api = Path(planner.__file__).parent
    paths = [
        ROOT / "uv.lock",
        Path(__file__),
        Path(corpus.__file__),
        Path(scoring.__file__),
        Path(vpa.__file__),
        *(
            api / f"{module}.py"
            for module in (
                "cpu",
                "inventory",
                "inventory_store",
                "evidence",
                "opencost",
                "planner",
                "pricing",
                "sizing",
            )
        ),
    ]
    return {p.name: sha256(p.read_text(encoding="utf-8").encode()).hexdigest() for p in paths}


def _rows(results: dict[str, tuple[scoring.Row, ...]], capture: vpa.Capture | None) -> bytes:
    stream = StringIO(newline="")
    writer = csv.DictWriter(
        stream, ["variant", "source", *scoring.Row.model_fields], lineterminator="\n"
    )
    writer.writeheader()
    for variant, rows in results.items():
        source = capture.source if variant == "vpa_off" and capture else "synthetic_planner"
        for row in rows:
            writer.writerow({"variant": variant, "source": source, **row.model_dump()})
    return stream.getvalue().encode()


def generate(capture: vpa.Capture | None = None) -> dict[str, bytes]:
    cases = corpus.observations()
    frames = {c.id: corpus.build(c) for c in cases}
    fingerprints = {key: frame.fingerprint for key, frame in frames.items()}
    inputs = {
        k: {"observation_sha256": fingerprints[k], "inputs": f.model_dump(mode="json")}
        for k, f in frames.items()
    }
    predictions: dict[str, dict[str, scoring.Prediction]] = {"deterministic": {}}
    decisions = {}
    for key, frame in frames.items():
        review = frame.plan()
        review.verify(frame.workload.scan_id)
        decision = review.decision
        decisions[key] = decision.model_dump(mode="json")
        predictions["deterministic"][key] = scoring.Prediction(
            observation_sha256=frame.fingerprint,
            proposed=decision.candidate.proposed if decision.candidate else None,
            reasons=tuple(decision.reasons),
        )
    if capture:
        predictions["vpa_off"] = capture.predictions(frames)
    # Complete every arm before reading the separate reference file.
    for arm in predictions.values():
        if {k: p.observation_sha256 for k, p in arm.items()} != fingerprints:
            raise ValueError("Predictions must cover identical observations")
    results = {name: scoring.evaluate(cases, arm) for name, arm in predictions.items()}
    protocol = {
        "version": corpus.VERSION,
        "split": "development",
        "seed": corpus.SEED,
        "classes": {k: {"development": d, "reserved": r} for k, (d, r) in corpus.SPLIT.items()},
        "observations_sha256": corpus.OBSERVATIONS_SHA256,
        "reference_sha256": scoring.REFERENCE_SHA256,
        "sources_sha256": _sources(),
        "rates": LOCAL_RATES.model_dump(mode="json"),
        "policies": {p: rule.model_dump(mode="json") for p, rule in POLICIES.items()},
        "variants": VARIANTS,
        "vpa": {
            "source": capture.source,
            "version": capture.recommender_version,
            "projection_sha256": digest(capture.model_dump(mode="json")),
            "provenance_verified": False,
        }
        if capture
        else None,
    }
    variants: dict[str, object] = {v: {"status": "not_run"} for v in VARIANTS}
    for name, rows in results.items():
        variants[name] = {
            "status": "offline_replay" if name == "vpa_off" else "offline_planner",
            "source": capture.source if name == "vpa_off" and capture else "synthetic_planner",
            "overall": scoring.summarize(rows),
            "by_category": {
                group: scoring.summarize(tuple(r for r in rows if r.category == group))
                for group in corpus.SPLIT
            },
        }
    summary = {
        "protocol_sha256": digest(protocol),
        "source": "synthetic_development",
        "variants": variants,
        "slo_pass_rate": None,
        "validated_reduction": None,
        "feasible_node_reduction": None,
        "actual_billed_savings": None,
    }
    return {
        "protocol.benchmark.json": _json(protocol),
        "inputs.benchmark.json": _json(inputs),
        "decisions.benchmark.json": _json(decisions),
        "rows.benchmark.csv": _rows(results, capture),
        "summary.benchmark.json": _json(summary),
    }


def archive(files: dict[str, bytes], *, verify: bool) -> Path:
    """Address by the complete contents. A rerun cannot repair or overwrite evidence."""
    if not files or any(
        name != Path(name).name or not name.endswith((".benchmark.json", ".benchmark.csv"))
        for name in files
    ):
        raise ValueError("Unexpected benchmark filename")
    run_id = digest({name: sha256(content).hexdigest() for name, content in files.items()})
    # Keep paths short on Windows. Verify every byte even when the prefix matches.
    directory = OUTPUT / run_id[:32]
    if OUTPUT.resolve() != OUTPUT or directory.resolve() != directory:
        raise ValueError("Redirected benchmark directory")
    if not verify and not directory.exists():
        OUTPUT.mkdir(exist_ok=True, parents=True)
        with TemporaryDirectory(dir=OUTPUT) as temporary:
            for name, content in files.items():
                (Path(temporary) / name).write_bytes(content)
            Path(temporary).rename(directory)
    if not directory.is_dir() or {p.name for p in directory.iterdir()} != files.keys():
        raise ValueError("Missing or unexpected benchmark artifacts")
    for name, content in files.items():
        path = directory / name
        if (
            not path.is_file()
            or path.is_symlink()
            or path.stat().st_size != len(content)
            or path.read_bytes() != content
        ):
            raise ValueError("Benchmark archive did not reproduce")
    return directory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "verify"))
    parser.add_argument(
        "--vpa",
        metavar="NAME.vpa.json",
        help="Local Off-mode projection filename in .local/benchmarks",
    )
    args = parser.parse_args(argv)
    step = "read the local VPA projection"
    try:
        capture = vpa.load_capture(OUTPUT, args.vpa) if args.vpa is not None else None
        step = "evaluate the pinned inputs and match any projection"
        files = generate(capture)
        step = "reproduce the archive for this version, check for missing or changed files"
        directory = archive(files, verify=args.action == "verify")
    except (OSError, ArithmeticError, ValueError, RuntimeError, csv.Error):
        parser.exit(1, f"Could not {step}.\n")
    print(f"Verified synthetic development results in .local/benchmarks/{directory.name}")
    for name, result in json.loads(files["summary.benchmark.json"])["variants"].items():
        if "overall" in result:
            overall = result["overall"]
            matches = overall["reference_precision"]["numerator"]
            print(
                f"{name} ({result['source']}), "
                f"{overall['cases']} cases, {overall['proposals']} proposals, "
                f"{matches} reference matches, {overall['unavailable']} unavailable"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

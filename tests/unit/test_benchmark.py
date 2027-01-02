"""Synthetic development fixtures only. No live workloads, VPA or model calls."""

import csv
import json
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest
from benchmarks import corpus, scoring, vpa
from pydantic import ValidationError
from scripts import benchmark

from cloudshift.agents import investigate
from cloudshift.inventory import digest
from cloudshift.sizing import MIB, Requests


@pytest.fixture(scope="module")
def files() -> dict[str, bytes]:
    return benchmark.generate()


def rows(files: dict[str, bytes]) -> list[dict[str, str]]:
    return list(csv.DictReader(StringIO(files["rows.benchmark.csv"].decode())))


def test_split_and_reference_separation(files: dict[str, bytes]) -> None:
    registered = json.loads(files["protocol.benchmark.json"])
    assert registered["split"] == "development"
    assert registered["seed"] == 20261231
    assert sum(d for d, _ in corpus.SPLIT.values()) == 40
    assert sum(h for _, h in corpus.SPLIT.values()) == 20
    assert [d + h for d, h in corpus.SPLIT.values()] == [10, 8, 8, 8, 8, 6, 5, 4, 3]
    assert len(registered["variants"]) == 6
    inputs = json.loads(files["inputs.benchmark.json"])
    assert list(inputs) == [f"dev-{i:02d}" for i in range(1, 41)]
    assert not any(
        key in files["inputs.benchmark.json"]
        for key in (
            b'"category"',
            b'"min_cpu_m"',
            b'"max_memory_mib"',
            b'"block"',
            b'"opportunity"',
        )
    )
    decisions = json.loads(files["decisions.benchmark.json"])
    for entry in rows(files):
        key = entry["id"]
        frame = corpus.Inputs.model_validate(inputs[key]["inputs"])
        assert frame.fingerprint == inputs[key]["observation_sha256"] == entry["observation_sha256"]
        assert frame.plan().decision.model_dump(mode="json") == decisions[key]
    assert {r["id"] for r in rows(files) if r["reasons"] == "autoscaler_present"} == {
        "dev-32",
        "dev-33",
        "dev-34",
        "dev-35",
    }
    assert decisions["dev-39"]["reasons"] == ["stale_or_misaligned_window"]
    assert decisions["dev-40"]["reasons"] == ["workload_changed"]


def test_agent_previews_receive_the_same_facts_without_labels(files: dict[str, bytes]) -> None:
    inputs = json.loads(files["inputs.benchmark.json"])
    eligible = 0
    for key, entry in inputs.items():
        plan = corpus.Inputs.model_validate(entry["inputs"]).plan()
        single = investigate(plan, "single")
        multi = investigate(plan, "multi")
        assert single.source == multi.source
        assert single.evidence_id == multi.evidence_id == plan.evidence.evidence_id
        assert single.candidate_id == multi.candidate_id
        for preview in (single, multi):
            assert preview.usage.calls == preview.usage.counts == 0
            assert preview.estimated_usd == 0 and not preview.steps
            assert preview.advisory is None and preview.tracing == "off"
        if plan.decision.candidate is None:
            assert single.status == multi.status == "abstained"
            assert single.source is None
            continue
        eligible += 1
        assert single.status == multi.status == "disabled"
        assert single.source is not None and len(single.source.facts) == 8
        facts = single.source.model_dump_json()
        for hidden in (key, "category", "min_cpu_m", "min_memory_mib", "opportunity", "block"):
            assert hidden not in facts
    assert eligible == 25


def test_cost_and_denominators(files: dict[str, bytes]) -> None:
    summary = json.loads(files["summary.benchmark.json"])
    assert summary["protocol_sha256"] == digest(json.loads(files["protocol.benchmark.json"]))
    for field in (
        "slo_pass_rate",
        "validated_reduction",
        "feasible_node_reduction",
        "actual_billed_savings",
    ):
        assert summary[field] is None
    arms = summary["variants"]
    for variant in benchmark.VARIANTS[1:]:
        assert arms[variant] == {"status": "not_run"}
    result = arms["deterministic"]["overall"]
    assert result["cases"] == 40
    assert result["proposals"] == 25
    assert result["reference_precision"]["fraction"] == 12 / 25
    assert result["outside_bounds_per_proposal"]["fraction"] == 13 / 25
    assert result["reference_recall"]["fraction"] == 12 / 24
    assert result["missed_opportunities"] == 12
    assert result["correct_hold_per_blocked"]["fraction"] == 14 / 16
    assert result["abstention"]["fraction"] == 15 / 40
    baseline = sum(
        Decimal(c.cpu_m) * Decimal("0.000031") + Decimal(c.memory_mib) / 1024 * Decimal("0.004")
        for c in corpus.observations()
    )
    assert Decimal(result["baseline_hourly_usd"]) == baseline == Decimal("0.7444")
    matched = sum(
        Decimal(r["potential_hourly_usd"]) for r in rows(files) if r["outcome"] == "match"
    )
    assert Decimal(result["matched_potential_hourly_usd"]) == matched == Decimal("0.0876525")
    assert Decimal(result["matched_potential_fraction"]) == matched / baseline
    for r in rows(files):
        if r["outcome"] != "match":
            assert Decimal(r["matched_hourly_usd"]) == 0


def test_out_of_bounds_and_unavailable_are_distinct() -> None:
    case = corpus.observations()[0]
    ref = scoring.Reference(
        id=case.id,
        min_cpu_m=200,
        min_memory_mib=128,
        max_cpu_m=260,
        max_memory_mib=160,
        block="none",
    )
    fingerprint = corpus.build(case).fingerprint

    def predict(cpu: int, mib: int) -> scoring.Row:
        return scoring.score(
            case,
            scoring.Prediction(
                observation_sha256=fingerprint,
                proposed=Requests(cpu_millicores=cpu, memory_bytes=mib * MIB),
            ),
            ref,
        )

    assert predict(200, 128).outcome == predict(260, 160).outcome == "match"
    assert predict(199, 129).violations == "cpu_below_minimum"
    assert predict(260, 161).violations == "memory_exceeds_slot"
    assert predict(261, 127).violations == "memory_below_minimum|cpu_exceeds_slot"
    assert not ref.model_copy(update={"min_cpu_m": 270}).opportunity(case.requests)
    assert not ref.model_copy(update={"block": "stale"}).opportunity(case.requests)
    missing = scoring.Prediction(
        observation_sha256=fingerprint,
        proposed=None,
        reasons=("no_recommendation",),
        unavailable=True,
    )
    item = scoring.score(case, missing, ref.model_copy(update={"block": "drift"}))
    assert item.outcome == "unavailable"
    assert scoring.summarize((item,))["correct_hold_per_blocked"] == scoring.rate(0, 1).model_dump()
    with pytest.raises(ValueError, match="different case"):
        scoring.score(case, missing, ref.model_copy(update={"id": "dev-02"}))
    with pytest.raises(ValueError, match="non-increasing"):
        predict(case.cpu_m + 1, 128)
    with pytest.raises(ValueError, match="no-op"):
        predict(case.cpu_m, case.memory_mib)
    with pytest.raises(ValueError, match="every development case"):
        scoring.evaluate((case,), {case.id: missing})


def test_wilson_and_empty_denominators() -> None:
    empty = scoring.rate(0, 0)
    assert empty.fraction is None and empty.wilson_95 is None
    assert scoring.rate(0, 10).wilson_95 == pytest.approx((0, 0.2775328))
    assert scoring.rate(10, 10).wilson_95 == pytest.approx((0.7224672, 1))
    assert scoring.rate(5, 10).wilson_95 == pytest.approx((0.2365931, 0.7634069))
    with pytest.raises(ValueError):
        scoring.rate(2, 1)


def test_pinned_tables(tmp_path: Path) -> None:
    path = tmp_path / "changed.csv"
    original = (corpus.DATA / "reference.csv").read_text(encoding="utf-8")
    path.write_text(original, encoding="utf-8", newline="\r\n")
    assert len(corpus.read_table(path, scoring.Reference, scoring.REFERENCE_SHA256)) == 40
    path.write_text(original.replace("dev-01", "dev-02"), encoding="utf-8")
    with pytest.raises(ValueError, match="Corpus changed"):
        corpus.read_table(path, scoring.Reference, scoring.REFERENCE_SHA256)


def test_archive_reproduces_and_refuses_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> None:
    monkeypatch.setattr(benchmark, "OUTPUT", tmp_path.resolve() / "benchmarks")
    with pytest.raises(ValueError, match="Missing"):
        benchmark.archive(files, verify=True)
    assert not benchmark.OUTPUT.exists()
    path = benchmark.archive(files, verify=False)
    assert path == benchmark.archive(benchmark.generate(), verify=True)
    assert path == benchmark.archive(files, verify=False)
    target = path / "rows.benchmark.csv"
    target.write_bytes(b"x" + target.read_bytes()[1:])
    for verify in (True, False):
        with pytest.raises(ValueError, match="did not reproduce"):
            benchmark.archive(files, verify=verify)
        assert target.read_bytes().startswith(b"x")
    (path / "unexpected").touch()
    with pytest.raises(ValueError, match="unexpected"):
        benchmark.archive(files, verify=True)


@pytest.fixture
def capture(files: dict[str, bytes]) -> vpa.Capture:
    inputs = json.loads(files["inputs.benchmark.json"])
    samples = [
        vpa.Sample(
            id=key,
            observation_sha256=entry["observation_sha256"],
            namespace="finops-bench",
            target_api_version="apps/v1",
            target_kind="Deployment",
            target_name="invoice",
            update_mode="Off",
            container_name="invoice",
            recommendation_provided=True,
            target=vpa.Target(cpu="0.25", memory="128Mi"),
        )
        for key, entry in inputs.items()
    ]
    return vpa.Capture(
        schema_version="vpa-off-v1",
        source="synthetic_fixture",
        recommender_version="0.0.0",
        samples=samples,
    )


def test_offline_projection_is_separate_and_bound_to_inputs(
    tmp_path: Path, capture: vpa.Capture, files: dict[str, bytes]
) -> None:
    sample = capture.samples[0]
    capture.samples[1] = capture.samples[1].model_copy(
        update={"target": None, "recommendation_provided": False}
    )
    path = tmp_path / "fixture.vpa.json"
    path.write_text(capture.model_dump_json(), encoding="utf-8")
    restored = vpa.load_capture(tmp_path.resolve(), path.name)
    artifacts = benchmark.generate(restored)
    assert artifacts["inputs.benchmark.json"] == files["inputs.benchmark.json"]
    data = rows(artifacts)
    assert data[:40] == rows(files)
    assert data[40]["variant"] == "vpa_off"
    assert data[40]["source"] == "synthetic_fixture"
    assert data[40]["proposed_cpu_m"] == "250"
    assert data[40]["proposed_memory_bytes"] == str(128 * MIB)
    assert data[41]["outcome"] == "unavailable"
    summary = json.loads(artifacts["summary.benchmark.json"])
    assert summary["variants"]["vpa_off"]["source"] == "synthetic_fixture"
    frame = corpus.build(corpus.observations()[0])
    larger = sample.model_copy(update={"target": vpa.Target(cpu="600m", memory="64Mi")})
    assert larger.predict(frame).reasons == ("non_reducing_target",)
    with pytest.raises(ValueError, match="mismatch"):
        sample.predict(corpus.build(corpus.observations()[1]))
    with pytest.raises(ValueError, match="Inconsistent"):
        sample.model_copy(update={"target": None}).predict(frame)
    with pytest.raises(ValueError, match="precision"):
        vpa.Target(cpu="0.1m", memory="64Mi").requests()
    capture.samples[1] = sample
    with pytest.raises(ValueError, match="duplicate"):
        capture.predictions({c.id: corpus.build(c) for c in corpus.observations()})


@pytest.mark.parametrize(
    "field",
    [
        "namespace",
        "update_mode",
        "target_api_version",
        "target_name",
        "target_kind",
        "container_name",
        "extra",
    ],
)
def test_offline_projection_rejects_other_targets(field: str, capture: vpa.Capture) -> None:
    with pytest.raises(ValidationError):
        vpa.Sample.model_validate({**capture.samples[0].model_dump(), field: "unexpected"})


def test_capture_command_rejects_private_or_ambiguous_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(benchmark, "OUTPUT", tmp_path.resolve())
    path = tmp_path / "fixture.vpa.json"
    path.write_text('{"source":"private-print-canary","source":"other"}', encoding="utf-8")
    for name in [path.name, "../fixture.vpa.json", ".env"]:
        with pytest.raises(SystemExit) as exc:
            benchmark.main(["run", "--vpa", name])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert "private-print-canary" not in captured.out + captured.err
        assert "VPA projection" in captured.err
    assert list(tmp_path.iterdir()) == [path]

"""Offline fixtures for the real comparison adapters. All network calls are mocked."""

import csv
import json
import subprocess
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from benchmarks import advisory
from benchmarks import vpa as projection
from scripts import benchmark, benchmark_report, compare, vpa
from tests.unit.test_agents import MockAPI, config

from cloudshift.agents import Report
from cloudshift.inventory import digest


def test_recommender_input_and_isolation() -> None:
    frames = vpa.observations()
    data = vpa.series(frames)
    rows = json.loads(data)
    assert len(rows) == 40
    for row in rows:
        frame = frames[row["ID"]]
        usage = frame.evidence.observation.usage
        assert usage
        assert row["Digest"] == frame.fingerprint
        assert row["CPU"] == pytest.approx(usage.cpu_millicores)
        assert row["Memory"] == usage.memory_bytes
        assert row["Offsets"] == usage.cpu_scrape_offsets_ms
        assert "category" not in row and "reference" not in row
    with patch.object(subprocess, "run") as run:
        with pytest.raises(ValueError):
            vpa.run("unstable", data)
        run.assert_not_called()
        run.return_value.stdout = b"[]"
        with pytest.raises(ValueError):
            vpa.run("sha256:" + "a" * 64, data)
        assert "--network=none" in run.call_args.args[0]
        assert "--read-only" in run.call_args.args[0]
        assert "--mount" not in run.call_args.args[0]
        assert run.call_args.kwargs["input"] == data


def test_paired_comparison_replays_all_mock_reviews(tmp_path: Path) -> None:
    frames = vpa.observations()
    plans = {key: frame.plan() for key, frame in frames.items()}
    settings = config()
    api = MockAPI()
    batch = advisory.register(plans, settings, Decimal("0.25"))
    ledger = tmp_path.resolve() / "batch"
    order = list(advisory.schedule(plans))
    assert len(order) == 50 and len(set(order)) == 50
    assert [name for _, name in order[:4]] == ["single", "multi", "multi", "single"]
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        advisory.execute(ledger, plans, batch, client, settings)
        assert len(api.calls) == len(api.counts) == 100
        advisory.execute(ledger, plans, batch, client, settings, resume=True)
        assert len(api.calls) == 100
        with pytest.raises(FileExistsError):
            advisory.execute(ledger, plans, batch, client, settings)
    capture = projection.Capture(
        schema_version="vpa-off-v1",
        source="synthetic_fixture",
        recommender_version="0.0.0",
        samples=[
            projection.Sample(
                id=key,
                observation_sha256=frame.fingerprint,
                namespace="finops-bench",
                target_api_version="apps/v1",
                target_kind="Deployment",
                target_name="invoice",
                update_mode="Off",
                container_name="invoice",
                recommendation_provided=True,
                target=projection.Target(cpu="250m", memory="128Mi"),
            )
            for key, frame in frames.items()
        ],
    )
    base = benchmark.generate(capture)
    files = compare.compare(base, frames, plans, ledger)
    assert files == compare.compare(base, frames, plans, ledger)
    summary = json.loads(files["summary.benchmark.json"])
    assert Decimal(summary["estimated_usd"]) == Decimal("0.1065")
    assert summary["variants"]["single"]["usage"]["responses"] == 25
    assert summary["variants"]["multi"]["usage"]["responses"] == 75
    assert summary["paired"]["single_vs_multi"]["match"]["both"] == 12
    assert summary["paired"]["deterministic_vs_multi"]["outside_bounds"]["both"] == 13
    assert summary["protocol_sha256"] == digest(json.loads(files["protocol.benchmark.json"]))
    assert len(json.loads(files["reviews.benchmark.json"])) == 50
    rows = list(csv.DictReader(StringIO(files["rows.benchmark.csv"].decode())))
    assert len(rows) == 160
    assert len(summary["paired"]) == 6
    page = benchmark_report.render(files)
    assert page.count("<details>") == 40 and page.count('class="band"') == 4
    assert "dev-01" in page and "dev-40" in page and "default-src 'none'" in page
    assert "<script" not in page and "https://" not in page
    assert "<img" not in benchmark_report.table(["name"], [["<img src=x>"]])
    with pytest.raises(ValueError, match="Incomplete"):
        benchmark_report.render(base)
    rows[-1]["observation_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="Incomparable"):
        compare.paired(rows)
    for item in ledger.iterdir():
        assert settings.openai_api_key.get_secret_value() not in item.read_text(encoding="utf-8")
    first = ledger / "001.analysis.json"
    first.write_bytes((ledger / "002.analysis.json").read_bytes())
    with pytest.raises(ValueError, match="Mismatched"):
        advisory.replay(ledger, plans)


def test_review_budget_reservation_and_interruption(tmp_path: Path) -> None:
    plans = {"dev-01": vpa.observations()["dev-01"].plan()}
    settings = config()
    with pytest.raises(ValueError):
        advisory.register(plans, settings, Decimal("0.51"))
    api = MockAPI()
    batch = advisory.register(plans, settings, Decimal("0.05"))
    ledger = tmp_path.resolve() / "batch"
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        with pytest.raises(ValueError, match="authorization"):
            advisory.execute(ledger, plans, batch, client, settings)
        assert len(api.calls) == 1
        with pytest.raises(ValueError, match="Different"):
            advisory.execute(
                ledger,
                plans,
                advisory.register(plans, settings, Decimal("0.25")),
                client,
                settings,
                resume=True,
            )
        (ledger / "001.analysis.json").rename(ledger / "lost.analysis.json")
        with pytest.raises(ValueError, match="Missing"):
            advisory.execute(ledger, plans, batch, client, settings, resume=True)
        assert len(api.calls) == 1


@pytest.mark.parametrize("fault", ["timeout", "foreign"])
def test_ambiguous_call_blocks_retry_or_invalid_output_is_unavailable(
    tmp_path: Path, fault: str
) -> None:
    frames = vpa.observations()
    plans = {"dev-01": frames["dev-01"].plan()}
    settings = config()
    batch = advisory.register(plans, settings, Decimal("0.25"))
    ledger = tmp_path.resolve() / "batch"
    api = MockAPI(fault)
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        if fault == "timeout":
            with pytest.raises(ValueError):
                advisory.execute(ledger, plans, batch, client, settings)
            with pytest.raises(ValueError):
                advisory.execute(ledger, plans, batch, client, settings, resume=True)
            assert len(api.calls) == 1
            return
        advisory.execute(ledger, plans, batch, client, settings)
    _, reports = advisory.replay(ledger, plans)
    for report in reports.values():
        result = compare.prediction(frames["dev-01"], plans["dev-01"], report)
        assert result.unavailable and result.proposed is None
        assert report.failure == "invalid_output" and report.estimated_usd > 0


def test_insufficient_and_opposed_do_not_retain_candidate() -> None:
    frame = vpa.observations()["dev-01"]
    plan = frame.plan()
    from tests.unit.test_agents import simulated

    original = simulated(plan, "single", MockAPI())
    assert compare.prediction(frame, plan, original).proposed is not None
    for vote in ("insufficient", "oppose"):
        data = original.model_dump()
        data["advisory"]["review"]["support"] = vote
        answer = compare.prediction(frame, plan, Report.model_validate(data))
        assert answer.proposed is None and answer.reasons == (vote,) and not answer.unavailable


def test_no_implicit_paid_path() -> None:
    with patch.object(httpx2.Client, "post", side_effect=AssertionError):
        for args in (["live"], ["verify", "--budget-usd", "0.50"], ["prepare", "--resume"]):
            with pytest.raises(SystemExit):
                compare.main(args)

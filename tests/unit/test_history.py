"""End-to-end history review checks. No workload or live model access."""

import csv
import json
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from benchmarks import corpus, history
from benchmarks import history_review as review
from scripts import benchmark, history_report
from scripts import history as runner
from tests.unit.test_agents import MockAPI, config

from cloudshift.agent_provider import Failure
from cloudshift.inventory import digest


def test_history_is_bound_complete_and_independent_of_labels() -> None:
    first, second, *_ = corpus.observations()
    plan = corpus.build(first).plan()
    with patch("benchmarks.scoring.read_table", side_effect=AssertionError):
        week = history.generate(plan)
        assert history.generate(plan) == week
        ctx = history.contextualize(plan, week)
    assert len(week.hours) == 168 and len({h.start for h in week.hours}) == 168
    assert len({h.cpu_m for h in week.hours}) > 150
    assert len(ctx.evidence.facts) == 8
    assert "Synthetic" in ctx.evidence.read("window")
    assert "10080/10080" in ctx.evidence.read("window")
    assert "untested" in ctx.evidence.read("change")
    for forbidden in [
        first.id,
        first.category,
        plan.evidence.evidence_id,
        plan.workload.namespace,
        "opportunity",
        "min_cpu_m",
        "reference.csv",
        "max_memory_mib",
    ]:
        assert forbidden not in ctx.evidence.model_dump_json()
    with pytest.raises(ValueError, match="Wrong workload"):
        history.contextualize(corpus.build(second).plan(), week)
    wrong = week.model_copy(update={"hours": (*week.hours[1:], week.hours[-1])})
    with pytest.raises(ValueError, match="overlapping"):
        history.contextualize(plan, wrong)
    with pytest.raises(ValueError):
        week.hours[0].model_validate({**week.hours[0].model_dump(), "cpu_m": (1,) * 59})
    with pytest.raises(ValueError, match="held"):
        history.generate(corpus.build(corpus.observations()[-1]).plan())


def test_minute_thresholds_and_contiguous_runs() -> None:
    values = [50] * history.MINUTES
    values[1438:1443] = [51] * 5
    values[5555] = 300
    stats = history.exposure(values, 50)
    assert (stats.minutes_above, stats.days_above, stats.longest_run) == (6, 3, 5)
    assert stats.p95 == stats.p99 == 50 and stats.peak == 300
    with pytest.raises(ValueError):
        history.exposure(values[1:], 50)


def test_all_review_paths_get_same_history_and_replay(tmp_path: Path) -> None:
    frames = {c.id: corpus.build(c) for c in corpus.observations()}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts, files = runner.prepare(plans)
    assert len(contexts) == 25 and len(json.loads(files["windows.benchmark.json"])) == 25
    order = list(review.schedule(plans))
    assert len(order) == len(set(order)) == 75
    assert len({arm for _, arm in order[:9:3]}) == 3
    settings = config()
    ledger = tmp_path.resolve() / "ledger"
    api = MockAPI(allow_without_risk=True)
    stamp = digest("fixture")
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        live = (settings, client, Decimal("0.50"))
        review.run(ledger, plans, contexts, stamp, live=live)
        assert len(api.calls) == len(api.counts) == 150
        review.run(ledger, plans, contexts, stamp, live=live, resume=True)
        assert len(api.calls) == 150
        with pytest.raises(FileExistsError):
            review.run(ledger, plans, contexts, stamp, live=live)
    cursor = iter(api.calls)
    for key, arm in order:
        for role in review.roles(arm):
            call = next(cursor)
            assert call["text"]["format"]["name"] == "cloudshift_" + role
            data = json.loads(call["input"])
            assert data["facts"] == contexts[key].evidence.model_dump(mode="json")["facts"]
            assert data["proposal_ref"] == contexts[key].evidence.proposal_ref
            prior = set(data["preceding_assessments"])
            if role != "review":
                assert not prior
            elif arm == "multi":
                assert prior == {"risk", "evidence"}
            else:
                assert prior == {"evidence"}
    assert next(cursor, None) is None
    output = runner.score(frames, plans, contexts, stamp, ledger)
    assert runner.score(frames, plans, contexts, stamp, ledger) == output
    rows = list(csv.DictReader(StringIO(output["rows.benchmark.csv"].decode())))
    assert len(rows) == 120 and sum(row["review"] == "planner_hold" for row in rows) == 45
    summary = json.loads(output["summary.benchmark.json"])
    assert len(summary["paired"]) == 3
    base = benchmark.generate()["rows.benchmark.csv"]
    earlier = {(k, arm): "insufficient" for k in contexts for arm in ("single", "multi")}
    _, audit = review.run(ledger, plans, contexts, stamp)
    html = history_report.render(base, earlier, contexts, output, audit)
    assert "Conflicting attempts" in html and "Omitted" in html
    assert html.count("<details>") == 25 and html.count('class="band"') == 5
    assert "<script" not in html and "default-src" in html
    tampered = output["rows.benchmark.csv"].replace(contexts["dev-01"].history_id.encode(), b"x", 1)
    with pytest.raises(ValueError, match="Mismatched history"):
        history_report.render(
            base, earlier, contexts, {**output, "rows.benchmark.csv": tampered}, audit
        )
    assert Decimal(summary["estimated_usd"]) == Decimal("0.15975")
    for arm in review.ARMS:
        assert summary["variants"][arm]["overall"]["proposals"] == 25
    with pytest.raises(ValueError, match="protocol changed"):
        review.run(ledger, plans, contexts, digest("foreign"))
    path = ledger / "002.analysis.json"
    changed = json.loads(path.read_bytes())
    changed["attempts"][0]["input_digest"] = "f" * 64
    path.write_text(json.dumps(changed), encoding="utf8")
    with pytest.raises(ValueError, match="Inconsistent"):
        review.run(ledger, plans, contexts, stamp)


@pytest.mark.parametrize("fault", ["timeout", "foreign", "duplicate", "blocker"])
def test_unavailable_or_interrupted_review(tmp_path: Path, fault: str) -> None:
    plan = corpus.build(corpus.observations()[0]).plan()
    plans = {"dev-01": plan}
    contexts = {"dev-01": history.contextualize(plan, history.generate(plan))}
    ledger = tmp_path.resolve() / "ledger"
    api = MockAPI(fault, allow_without_risk=True)
    stamp = digest("fixture")
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        live = (config(), client, Decimal(".50"))
        if fault == "timeout":
            with pytest.raises(Failure):
                review.run(ledger, plans, contexts, stamp, live=live)
            with pytest.raises(ValueError, match="Missing"):
                review.run(ledger, plans, contexts, stamp, live=live, resume=True)
            assert len(api.calls) == 1
            return
        _, reports = review.run(ledger, plans, contexts, stamp, live=live)
    received, vote = reports["dev-01", "single"]
    assert isinstance(received, review.Receipt)
    assert vote == "unavailable" and received.usage.calls == 2
    code = {"foreign": "proposal", "duplicate": "format", "blocker": "blockers"}[fault]
    assert all(a.error == code and a.finding is None for a in received.attempts)
    assert "different" not in received.model_dump_json()
    if fault == "blocker":
        assert reports["dev-01", "multi"][1] == "unavailable"
        assert reports["dev-01", "multi_without_risk"][1] == "conditional"


def test_history_budget_is_not_an_implicit_extension(tmp_path: Path) -> None:
    plan = corpus.build(corpus.observations()[0]).plan()
    plans = {"dev-01": plan}
    contexts = {"dev-01": history.contextualize(plan, history.generate(plan))}
    api = MockAPI()
    ledger = tmp_path.resolve() / "ledger"
    settings = config()
    key = digest("fixture")
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        with pytest.raises(ValueError, match="budget exhausted"):
            review.run(ledger, plans, contexts, key, live=(settings, client, Decimal(".05")))
        with pytest.raises(ValueError, match="Cannot change"):
            review.run(
                ledger, plans, contexts, key, live=(settings, client, Decimal(".50")), resume=True
            )
        assert len(api.calls) == 1
    for args in [["live"], ["prepare", "--budget-usd", "0.50"], ["verify", "--resume"]]:
        with pytest.raises(SystemExit):
            runner.main(args)


def test_interruption_charges_full_cap_and_never_repeats(tmp_path: Path) -> None:
    plan = corpus.build(corpus.observations()[0]).plan()
    plans = {"dev-01": plan}
    contexts = {"dev-01": history.contextualize(plan, history.generate(plan))}
    ledger = tmp_path.resolve() / "ledger"
    api = MockAPI("timeout", allow_without_risk=True)
    key = digest("fixture")
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        live = (config(), client, Decimal(".10"))
        with pytest.raises(Failure):
            review.run(ledger, plans, contexts, key, live=live)
        gap = review.Interruption(
            slot=1,
            claim=digest(json.loads((ledger / "001.benchmark.json").read_bytes())),
            reserved_usd=Decimal(".05"),
            original_archive="a" * 32,
            continuation=digest("new"),
        )
        with pytest.raises(ValueError, match="offline"):
            review.run(ledger, plans, contexts, key, live=live, abandon=gap)
        with pytest.raises(ValueError, match="mismatch"):
            review.run(
                ledger,
                plans,
                contexts,
                key,
                abandon=gap.model_copy(update={"reserved_usd": Decimal(".01")}),
            )
        review.run(ledger, plans, contexts, key, abandon=gap)
        assert len(api.calls) == 1
        api.fault = ""
        with pytest.raises(ValueError, match="budget exhausted"):
            review.run(ledger, plans, contexts, key, live=live, resume=True)
        assert len(api.calls) == 4
        assert not (ledger / "001.analysis.json").exists()
        assert (ledger / "002.analysis.json").exists()
        assert not (ledger / "003.benchmark.json").exists()
        (ledger / "001.analysis.json").write_bytes(b"{}")
        with pytest.raises(ValueError, match="mismatch"):
            review.run(ledger, plans, contexts, key)


def test_continuation_rejects_changed_inputs(tmp_path: Path) -> None:
    first = {"sources": {"history.py": "old", "history_review.py": "old"}, "seed": 1}
    before = {"study.benchmark.json": benchmark._json(first), "facts.benchmark.json": b"{}"}
    with patch.object(benchmark, "OUTPUT", tmp_path.resolve()):
        original = benchmark.archive(before, verify=False)
        second = {
            "sources": {
                "history.py": "new",
                "history_review.py": "new",
                "benchmarks/history.py": "pinned",
            },
            "seed": 1,
        }
        after = {**before, "study.benchmark.json": benchmark._json(second)}
        gap = review.Interruption(
            slot=1,
            claim=digest("first"),
            reserved_usd=Decimal(".05"),
            original_archive=original.name,
            continuation=runner.fingerprint(after),
        )
        assert runner.registered_study(after, gap) == runner.fingerprint(before)
        for name, value in [
            ("facts.benchmark.json", b"[]"),
            ("study.benchmark.json", benchmark._json({**second, "seed": 2})),
        ]:
            altered = {**after, name: value}
            with pytest.raises(ValueError):
                runner.registered_study(
                    altered, gap.model_copy(update={"continuation": runner.fingerprint(altered)})
                )

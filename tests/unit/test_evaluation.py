"""Offline rehearsals on development cases only. No held-out inputs, Docker or network."""

import csv
import json
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
from benchmarks import corpus, final_reviews, heldout, history, policy_replay, vpa
from scripts import evaluation as ev
from scripts import evaluation_report
from tests.unit.test_agents import MockAPI, config

from cloudshift.inventory import digest


def fixtures() -> tuple[heldout.Observation, ...]:
    return tuple(
        heldout.Observation.model_validate({**case.model_dump(), "id": f"eval-{i:02}"})
        for i, case in enumerate(corpus.observations()[:20], 1)
    )


def test_sealed_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve() / "split"
    monkeypatch.setattr(ev, "ROOT", root)
    monkeypatch.setattr(ev, "SPLIT", root / "split.benchmark.json")
    cases = fixtures()
    with (
        patch.object(heldout, "observations", return_value=cases),
        patch.object(ev, "image", return_value="offline"),
    ):
        ev.freeze()
        with pytest.raises(ValueError):
            ev.freeze()
        with patch.object(heldout, "reference", side_effect=AssertionError):
            assert ev.inputs()[1] == cases
            with (
                patch.object(final_reviews, "LIMITS", {}),
                pytest.raises(ValueError, match="implementation"),
            ):
                ev.inputs()
            (root / "reference.heldout.json").write_bytes(b"[]")
            with pytest.raises(ValueError, match="artifact"):
                ev.inputs()


def test_full_mock_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = fixtures()
    labels = tuple(heldout.reference(c) for c in cases)
    frames = {c.id: corpus.build(c) for c in cases}
    plans = {k: f.plan() for k, f in frames.items()}
    contexts = {
        k: history.contextualize(p, history.generate(p))
        for k, p in plans.items()
        if p.decision.candidate
    }
    samples = [
        vpa.Sample(
            id=key,
            observation_sha256=frame.fingerprint,
            namespace="finops-bench",
            target_api_version="apps/v1",
            target_kind="Deployment",
            target_name="invoice",
            update_mode="Off",
            container_name="invoice",
            recommendation_provided=True,
            target=vpa.Target(cpu="250m", memory="128Mi"),
        )
        for key, frame in frames.items()
    ]
    capture = vpa.Capture(
        schema_version="vpa-off-v1",
        source="supplied_capture",
        recommender_version="1.8.1",
        samples=samples * 2,
    )
    with pytest.raises(ValueError):
        ev.targets(capture.model_copy(update={"samples": samples + samples[::-1]}), frames)
    ledger = tmp_path.resolve() / "ledger"
    monkeypatch.setattr(ev, "BASE", tmp_path.resolve() / "offline.benchmark.json")
    allowed = {k: k != "eval-01" for k in contexts}
    stamp = digest("fixture")
    split = ev.Registration(design=stamp, anchors=stamp, references=stamp)
    with (
        patch.object(ev, "image", return_value="pinned"),
        patch("scripts.vpa.run", return_value=capture) as run,
        patch.object(
            policy_replay,
            "replay",
            return_value=(
                allowed,
                {
                    "negative_denied": 1,
                    "negative_controls": 1,
                    "clean_allowed": sum(allowed.values()),
                    "proposals": len(allowed),
                },
            ),
        ),
    ):
        offline = ev.prepare(split, frames, plans, contexts, fresh=True)
        assert run.call_count == 2
    assert ev.prepare(split, frames, plans, contexts, fresh=False) == offline
    api = MockAPI(allow_without_risk=True)
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        live = (config(), client, Decimal("0.35"))
        batch, results = final_reviews.run(ledger, stamp, plans, contexts, live=live)
        assert len(api.calls) == 6 * len(contexts)
        assert final_reviews.run(ledger, stamp, plans, contexts, live=live, resume=True) == (
            batch,
            results,
        )
        assert len(api.calls) == 6 * len(contexts)
    assert final_reviews.run(ledger, stamp, plans, contexts) == (batch, results)
    predictions = ev.predict(plans, frames, offline, results)
    assert predictions["multi"]["eval-01"].reasons == ("policy_denied",)
    assert (
        predictions["without_policy_offline"]["eval-01"] == predictions["deterministic"]["eval-01"]
    )
    output = ev.score(cases, labels, frames, predictions, batch, results, offline)
    assert len(list(csv.DictReader(StringIO(output["rows.benchmark.csv"].decode())))) == 120
    summary = json.loads(output["summary.benchmark.json"])
    html = evaluation_report.render(output, labels)
    assert html.count("<details>") == 20 and html.count('class="band"') == 6
    assert "<script" not in html and "Without OPA" in html and "policy denied" in html
    assert len(summary["paired"]) == 15
    assert summary["actual_billed_savings"] is None
    assert Decimal(summary["upper_usd"]) == Decimal(".001065") * len(api.calls)
    assert summary["usage"]["single"]["votes"] == {"conditional": len(contexts)}
    with pytest.raises(ValueError, match="reordered"):
        ev.score(cases, labels[::-1], frames, predictions, batch, results, offline)
    path = ledger / "001.analysis.json"
    changed = json.loads(path.read_bytes())
    changed["wire"][0] = "f" * 64
    path.write_text(json.dumps(changed), encoding="utf8")
    with pytest.raises(ValueError, match="structured request"):
        final_reviews.run(ledger, stamp, plans, contexts)


def test_full_reservation_after_interrupt(tmp_path: Path) -> None:
    c = corpus.observations()[0]
    p = corpus.build(c).plan()
    plans = {c.id: p}
    contexts = {c.id: history.contextualize(p, history.generate(p))}
    directory = tmp_path.resolve() / "reviews"
    stamp = digest("test")
    api = MockAPI("timeout", allow_without_risk=True)
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        with pytest.raises(ValueError, match="total budget"):
            final_reviews.run(
                directory, stamp, plans, contexts, live=(config(), client, Decimal(".36"))
            )
        assert not api.calls
        live = (config(), client, Decimal(".10"))
        with pytest.raises(ValueError, match="interruption"):
            final_reviews.run(directory, stamp, plans, contexts, live=live)
        api.fault = ""
        with pytest.raises(ValueError, match="ceiling"):
            final_reviews.run(directory, stamp, plans, contexts, live=live, resume=True)
        assert len(api.calls) == 4
        assert not (directory / "003.benchmark.json").exists()


def test_policy_projection_uses_only_clean_request_pair() -> None:
    p = corpus.build(corpus.observations()[0]).plan()
    candidate = p.decision.candidate
    assert candidate
    probes = policy_replay.examples(candidate)
    assert len(probes) == 5 and probes["clean"]["operation"] == "preview"
    assert probes["clean"]["before"]["spec"]["replicas"] == 1
    assert probes["replica_edit"]["after"]["spec"]["replicas"] == 2
    with patch("scripts.policy.binary", return_value="opa"), patch("subprocess.run") as call:
        call.return_value.stdout = b"{}"
        with pytest.raises(ValueError, match="Incomplete"):
            policy_replay.evaluate(probes)

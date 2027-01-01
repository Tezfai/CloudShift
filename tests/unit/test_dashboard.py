"""Local dashboard contract. No Kubernetes, approval, or load runner is invoked."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from scripts import dashboard, experiment
from tests.unit.test_experiments import saved_comparison as saved_comparison

from cloudshift.dashboard import rejection
from cloudshift.experiments import Setup, Trial


@pytest.mark.parametrize("saved_comparison", ["batch", "regular"], indirect=True)
def test_projection_uses_verified_evidence(
    saved_comparison: tuple[Path, Setup, list[Trial]],
) -> None:
    _, setup, rows = saved_comparison
    data = dashboard.snapshot()
    assert not data.sample and data.incomplete == data.unverifiable == 0
    current = next(r for r in data.reports if r.id == setup.run_id)
    assert current.audit and current.audit.review == setup.review_id
    assert len(current.audit.planning_facts) == 8
    assert not current.audit.analyses
    assert current.audit.reviewer_alias and "fixture" not in data.model_dump_json()
    assert current.status == "accepted" and current.trace and current.policy
    assert current.proposed == setup.proposed
    assert current.p95_interval and current.p95_interval.pairs == 5
    assert current.candidate and current.baseline
    assert current.candidate.count == current.baseline.count == 5
    assert current.candidate.requests == 12000
    assert current.host_memory_limit == 0.95
    assert [e.arm for e in current.measurements] == [row.arm for row in rows]
    assert current.measurements[0].p95 == 10
    if setup.protocol.v6:
        pilot = next(r for r in data.reports if r.mode == "calibration")
        assert pilot.audit is None and pilot.diff is None
        assert pilot.proposed is None and pilot.candidate is None
        assert pilot.reduction is pilot.proposed_hourly is None
        assert pilot.trace and pilot.trace.source_updates == 60
        assert pilot.host_memory_limit == 0.90


@pytest.mark.parametrize("file", ["verdict.json", "claimed.review.json", "03.trial.json"])
def test_inconsistent_archive_is_not_replaced_with_example(
    saved_comparison: tuple[Path, Setup, list[Trial]], file: str
) -> None:
    folder, _, _ = saved_comparison
    path = folder / file
    doc = json.loads(path.read_bytes())
    if file == "verdict.json":
        doc["allocation_reduction_pct"] = "99"
    elif file == "claimed.review.json":
        doc["status"] = "pending"
    else:
        doc["load"]["latencies_ms"] = [0] * 2400
    path.write_text(json.dumps(doc))
    (folder.parent / ("b" * 64)).mkdir()
    data = dashboard.snapshot()
    assert data.unverifiable == data.incomplete == 1 and not data.reports and not data.sample


def test_public_example_preserves_measured_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(experiment, "ROOT", tmp_path)
    data = dashboard.snapshot()
    assert data.sample and len(data.reports) == 1
    sample = data.reports[0]
    assert sample.id == "example" and not sample.cluster and sample.audit
    assert not sample.audit.planning_facts and not sample.audit.analyses
    assert sample.audit.reviewer_alias is sample.audit.review is None
    assert sample.audit.evidence is sample.audit.policy is sample.audit.preview is None
    assert sample.status == "inconclusive" and sample.reasons == ("p95_uncertain",)
    assert sample.baseline and sample.candidate
    assert sample.reduction == 50
    assert sample.baseline.allocation == Decimal("0.00690")
    assert sample.candidate.allocation == Decimal("0.00345")
    assert sample.p95_interval and round(sample.p95_interval.upper95_pct, 2) == 15.81
    assert sample.p99_interval and round(sample.p99_interval.upper95_pct, 2) == 12.71


def test_unsafe_simulation_uses_actual_peak_guard() -> None:
    demo = rejection()
    assert demo.rejected and demo.binding == "peak"
    assert demo.minimum_mib == 960 and demo.proposed_mib == 320
    assert max(demo.samples) == 870 and demo.reduction_pct == Decimal("68.75")


def test_local_http_surface_is_read_only(tmp_path: Path) -> None:
    web = tmp_path / "out"
    web.mkdir()
    (web / "index.html").write_text("dashboard")
    (tmp_path / "private").write_text("outside")
    with patch.object(experiment, "verified_records", side_effect=AssertionError):
        data = dashboard.snapshot(sample=True)
        with TestClient(
            dashboard.create_app(data, web), base_url="http://127.0.0.1:3000"
        ) as client:
            assert client.get("/").text == "dashboard"
            response = client.get("/api/dashboard")
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.json() == data.model_dump(mode="json")
            assert client.get("/api/dashboard", headers={"host": "other.test"}).status_code == 400
            assert "access-control-allow-origin" not in response.headers
            assert client.post("/api/dashboard").status_code == 405
            for path in (
                "/api/experiments",
                "/api/dashboard/../../private",
                "/.env",
                "/.local/plans",
                "/openapi.json",
            ):
                assert client.get(path).status_code == 404

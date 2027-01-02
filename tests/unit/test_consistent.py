"""No provider requests. Exercise constrained structured outputs through the real graph."""

import json

import httpx2
import pytest
from benchmarks import corpus
from tests.unit.test_agents import MockAPI, config

from cloudshift import agents, consistent


@pytest.mark.parametrize("variant", ["single", "multi"])
@pytest.mark.parametrize("fault", ["", "withhold", "blocker", "duplicate", "foreign", "retry"])
def test_constrained_reviews(variant: agents.Variant, fault: str) -> None:
    plan = corpus.build(corpus.observations()[0]).plan()
    api = MockAPI(fault)
    with httpx2.Client(transport=httpx2.MockTransport(api), trust_env=False) as client:
        session = consistent.Session(config(), client)
        report = consistent.investigate(plan, variant, session)
    assert len(api.calls) == len(report.wire) == len(report.steps)
    assert report.protocol == "consistent-v2"
    schema = api.calls[-1]["text"]["format"]["schema"]
    if variant == "single":
        assert len(schema["properties"]["decision"]["anyOf"]) == 2
        defs = schema["$defs"]
        assert defs["ClearRisk"]["properties"]["blockers"]["maxItems"] == 0
        assert defs["BlockedRisk"]["properties"]["blockers"]["minItems"] == 1
        assert "conditional" not in defs["Withheld"]["properties"]["support"]["enum"]
    elif fault in {"blocker", "withhold"}:
        assert schema["properties"]["support"]["enum"] == ["oppose", "insufficient"]
    if fault in {"blocker", "duplicate", "foreign"}:
        assert report.status == "unavailable" and report.failure == "invalid_output"
        assert not report.advisory and report.steps[-1].attempt == 2
        return
    assert report.advisory
    if fault == "withhold":
        assert report.advisory.risk.blockers == ["load"]
        assert report.advisory.review.support == "insufficient"
    else:
        assert not report.advisory.risk.blockers
        assert report.advisory.review.support == "conditional"
    assert consistent.read(report.model_dump_json().encode(), plan)[0] == report
    changed = report.model_dump(mode="json")
    changed["wire"][0] = "0" * 64
    with pytest.raises(ValueError, match="provider requests"):
        consistent.read(json.dumps(changed).encode(), plan)


def test_previously_saved_reviews_still_bind_to_their_logical_requests() -> None:
    plan = corpus.build(corpus.observations()[0]).plan()
    with httpx2.Client(transport=httpx2.MockTransport(MockAPI()), trust_env=False) as client:
        from cloudshift.agent_provider import Session

        original = agents.investigate(plan, "single", Session(config(), client))
    assert consistent.read(original.model_dump_json().encode(), plan)[0] == original

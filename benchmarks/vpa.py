"""Read only the required fields projected from VPA Off-mode status, offline."""

import json
import re
from pathlib import Path
from typing import Literal

from benchmarks.corpus import Inputs
from benchmarks.scoring import Prediction
from pydantic import Field

from cloudshift.inventory import Digest, Record, quantity
from cloudshift.sizing import Requests


class Target(Record):
    cpu: str
    memory: str

    def requests(self) -> Requests:
        return Requests(
            cpu_millicores=quantity(self.cpu, cpu=True),
            memory_bytes=quantity(self.memory, cpu=False),
        )


class Sample(Record):
    """One projection per observation. Bind the exact observation, not just its case ID."""

    id: str
    observation_sha256: Digest
    namespace: Literal["finops-bench"]
    target_api_version: Literal["apps/v1"]
    target_kind: Literal["Deployment"]
    target_name: Literal["invoice"]
    update_mode: Literal["Off"]
    container_name: Literal["invoice"]
    recommendation_provided: bool
    target: Target | None

    def predict(self, inputs: Inputs) -> Prediction:
        if self.observation_sha256 != inputs.fingerprint:
            raise ValueError("VPA input mismatch")
        if self.recommendation_provided != (self.target is not None):
            raise ValueError("Inconsistent VPA recommendation condition")
        if self.target is None:
            return Prediction(
                observation_sha256=inputs.fingerprint,
                proposed=None,
                reasons=("no_recommendation",),
                unavailable=True,
            )
        target = self.target.requests()
        current = inputs.workload.details.containers[0].requests
        # Never clip an increase in one dimension to manufacture a cheaper pair.
        if (
            target.cpu_millicores > (current.cpu_millicores or 0)
            or target.memory_bytes > (current.memory_bytes or 0)
            or (
                target.cpu_millicores == current.cpu_millicores
                and target.memory_bytes == current.memory_bytes
            )
        ):
            return Prediction(
                observation_sha256=inputs.fingerprint,
                proposed=None,
                reasons=("non_reducing_target",),
            )
        return Prediction(observation_sha256=inputs.fingerprint, proposed=target)


class Capture(Record):
    schema_version: Literal["vpa-off-v1"]
    source: Literal["synthetic_fixture", "supplied_capture"]
    recommender_version: str = Field(pattern=r"^v?[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")
    samples: list[Sample] = Field(min_length=40, max_length=40)

    def predictions(self, inputs: dict[str, Inputs]) -> dict[str, Prediction]:
        if len(inputs) != len(self.samples) or {s.id for s in self.samples} != inputs.keys():
            raise ValueError("Incomplete or duplicate VPA coverage")
        return {s.id: s.predict(inputs[s.id]) for s in self.samples}


def _unique(fields: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(fields)
    if len(data) != len(fields):
        raise ValueError("Ambiguous VPA projection")
    return data


def load_capture(root: Path, name: str) -> Capture:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}\.vpa\.json", name):
        raise ValueError("Expected a local VPA projection filename")
    path = root / name
    if (
        root.resolve() != root
        or path.is_symlink()
        or path.resolve().parent != root.resolve()
        or not path.is_file()
        or path.stat().st_size > 256_000
    ):
        raise ValueError("Expected a small local VPA projection")
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
    return Capture.model_validate(raw, strict=True)

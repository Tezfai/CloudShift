"""Replay only synthetic development samples through the official VPA module."""

import json
import re
import subprocess

from benchmarks import corpus, vpa
from scripts import benchmark

from cloudshift.inventory import digest
from cloudshift.services import unique_fields

CONTEXT = benchmark.ROOT / "benchmarks" / "recommender"
CAPTURE = "upstream-1-8-1.vpa.json"
RECEIPT = "upstream-1-8-1.benchmark.json"


def observations() -> dict[str, corpus.Inputs]:
    return {c.id: corpus.build(c) for c in corpus.observations()}


def series(inputs: dict[str, corpus.Inputs]) -> bytes:
    rows = []
    for key, frame in inputs.items():
        obs = frame.evidence.observation
        requests = frame.workload.details.containers[0].requests
        if (
            not obs.usage
            or len(obs.usage.cpu_millicores) != 23
            or len(obs.usage.memory_bytes) != 24
        ):
            raise ValueError("Incomplete replay")
        # Upstream model.ResourceAmount uses integer millicores and bytes.
        cpu = [round(v) for v in obs.usage.cpu_millicores]
        if any(abs(v - n) > 1e-6 for v, n in zip(obs.usage.cpu_millicores, cpu, strict=True)):
            raise ValueError("Expected whole millicores")
        rows.append(
            {
                "ID": key,
                "Digest": frame.fingerprint,
                "Start": obs.window_start.isoformat(),
                "CPUMillis": requests.cpu_millicores,
                "MemoryBytes": requests.memory_bytes,
                "CPU": cpu,
                "Memory": [int(v) for v in obs.usage.memory_bytes],
                "Offsets": obs.usage.cpu_scrape_offsets_ms,
            }
        )
    return json.dumps(rows, allow_nan=False, separators=(",", ":")).encode()


def run(image: str, data: bytes) -> vpa.Capture:
    if not re.fullmatch("sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a local image digest")
    output = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "-i",
            "--read-only",
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=384m",
            "--cpus=1",
            "--pids-limit=64",
            image,
        ],
        input=data,
        capture_output=True,
        timeout=90,
        check=True,
    ).stdout
    samples = json.loads(output, object_pairs_hook=unique_fields)
    return vpa.Capture.model_validate(
        {
            "schema_version": "vpa-off-v1",
            "source": "supplied_capture",
            "recommender_version": "1.8.1",
            "samples": samples,
        },
        strict=True,
    )


def receipt(image: str, data: bytes, capture: vpa.Capture) -> dict[str, object]:
    return {
        "mode": "upstream_recommender_off",
        "input": "synthetic_development",
        "image": image,
        "sources": {
            name: digest((CONTEXT / name).read_text("utf-8"))
            for name in ["Dockerfile", "go.mod", "go.sum", "main.go"]
        },
        "series_digest": digest(json.loads(data)),
        "capture_digest": digest(capture.model_dump(mode="json")),
        "identical_replays": 2,
    }


def load() -> vpa.Capture:
    capture = vpa.load_capture(benchmark.OUTPUT, CAPTURE)
    path = benchmark.OUTPUT / RECEIPT
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Missing VPA receipt")
    saved = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
    if (
        not isinstance(saved, dict)
        or not isinstance(saved.get("image"), str)
        or not re.fullmatch("sha256:[a-f0-9]{64}", saved["image"])
        or saved != receipt(saved["image"], series(observations()), capture)
        or capture.source != "supplied_capture"
        or capture.recommender_version != "1.8.1"
    ):
        raise ValueError("Mismatched VPA receipt")
    return capture


def main() -> int:
    inputs = observations()
    data = series(inputs)
    image = (
        subprocess.run(
            ["docker", "build", "--quiet", str(CONTEXT)],
            check=True,
            stdout=subprocess.PIPE,
            timeout=1200,
        )
        .stdout.decode("ascii")
        .strip()
    )
    capture = run(image, data)
    capture.predictions(inputs)
    if capture != run(image, data):
        raise ValueError("Non-reproducible upstream targets")
    folder = benchmark.OUTPUT
    if folder.resolve() != folder:
        raise ValueError("Redirected output")
    folder.mkdir(exist_ok=True, parents=True)
    # BuildKit can rotate image identifiers even for identical inputs. Keep the
    # original receipt when the sources, series and fresh recommendations agree.
    if (folder / RECEIPT).exists():
        if load() != capture:
            raise ValueError("Earlier VPA evidence differs")
        print("Both fresh VPA replays match the recorded targets")
        return benchmark.main(["verify", "--vpa", CAPTURE])
    for name, content in (
        (CAPTURE, capture.model_dump(mode="json")),
        (RECEIPT, receipt(image, data, capture)),
    ):
        path = folder / name
        if path.is_symlink():
            raise ValueError("Redirected artifact")
        raw = benchmark._json(content)
        if path.exists():
            if path.read_bytes() != raw:
                raise ValueError("Earlier VPA evidence differs")
        else:
            with path.open("xb") as out:
                out.write(raw)
    if load() != capture:
        raise ValueError("Incomplete upstream capture")
    print(
        f"Upstream VPA {capture.recommender_version}, two identical replays, "
        f"{sum(s.recommendation_provided for s in capture.samples)} of 40 targets available"
    )
    return benchmark.main(["run", "--vpa", CAPTURE])


if __name__ == "__main__":
    raise SystemExit(main())

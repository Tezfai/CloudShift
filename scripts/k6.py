"""Pinned, local-only k6 runner. No configurable test script, URL, cloud or telemetry."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.cluster import ROOT
from scripts.policy import sha

from cloudshift.experiments import Load, Protocol
from cloudshift.inventory import Record
from cloudshift.services import unique_fields
from cloudshift.study import PROFILE

VERSION = "2.4.0"
SCRIPT = ROOT / "benchmarks/load/invoice.js"
BUILDS = {
    "Windows": (
        "windows-amd64.zip",
        "aaa90b3afc336faf90172c7addf45c4f41305f6f188e3d564f79466e80ac68e3",
    ),
    "Linux": (
        "linux-amd64.tar.gz",
        "5a5ecf23529ccf93135bc7e5b0c1cd5126ecf5f2672e22eed1556a0ab74abb87",
    ),
}


class LoadFailure(RuntimeError):
    """Only fixed codes can be stored in an experiment."""


class TimingFault(Record):
    """Offsets by scheduled slot. Missing points have no invented duration."""

    start_offsets_ms: tuple[int | None, ...]
    finish_offsets_ms: tuple[int | None, ...]
    dropped: int


class TimingFailure(LoadFailure):
    def __init__(self, reason: str, load: Load) -> None:
        super().__init__(reason)
        self.fault = TimingFault(
            start_offsets_ms=tuple(x if x >= 0 else None for x in load.start_offsets_ms),
            finish_offsets_ms=tuple(x if x >= 0 else None for x in load.finish_offsets_ms),
            dropped=load.dropped,
        )


def archive(*, install: bool = False, linux: bool = False) -> Path:
    system = "Linux" if linux else platform.system()
    if system not in BUILDS or platform.machine().lower() not in ("amd64", "x86_64"):
        raise LoadFailure("unsupported_platform")
    suffix, expected = BUILDS[system]
    path = ROOT / ".local" / "bin" / f"k6-v{VERSION}-{suffix}"
    if install and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            staged = Path(tmp) / path.name
            url = f"https://github.com/grafana/k6/releases/download/v{VERSION}/{path.name}"
            with urllib.request.urlopen(url, timeout=120) as response:
                staged.write_bytes(response.read(120 * 1024**2))
            if sha(staged) != expected:
                raise LoadFailure("unverified_k6_archive")
            staged.rename(path)
    if not path.is_file() or sha(path) != expected:
        raise LoadFailure("missing_or_unverified_k6")
    return path


def environment() -> dict[str, str]:
    # Do not inherit cloud exports, proxies, kubeconfig, k6 options or API credentials.
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TMPDIR",
            "PATHEXT",
            "COMSPEC",
            "SYSTEMDRIVE",
        }
    } | {"K6_NO_USAGE_REPORT": "true", "K6_NO_COLOR": "true", "K6_NO_SUMMARY": "true"}


@contextmanager
def executable(*, linux: bool = False) -> Iterator[Path]:
    path = archive(linux=linux)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        binary = Path(tmp) / ("k6.exe" if path.suffix == ".zip" else "k6")
        member = f"{path.name.removesuffix('.zip').removesuffix('.tar.gz')}/{binary.name}"
        with binary.open("xb") as dest:
            if path.suffix == ".zip":
                with zipfile.ZipFile(path) as z, z.open(member) as src:
                    shutil.copyfileobj(src, dest)
            else:
                with tarfile.open(path) as tar:
                    data = tar.extractfile(member)
                    if data is None:
                        raise LoadFailure("missing_k6_binary")
                    with data:
                        shutil.copyfileobj(data, dest)
        binary.chmod(0o700)
        yield binary


def parse(path: Path, start: int, p: Protocol) -> Load:
    if not p.timed:
        raise LoadFailure("obsolete_protocol")
    warmup = p.rate * p.warmup
    count = warmup + p.rate * p.seconds
    rows = [0.0] * (count - warmup)
    starts = [-1] * count
    finishes = [-1] * count
    errors = dropped = 0
    origin = datetime.fromtimestamp(start, UTC)
    millisecond = timedelta(milliseconds=1)
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                item = json.loads(line, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                raise LoadFailure("invalid_load_record") from None
            if item["type"] != "Point":
                continue
            data = item["data"]
            if item["metric"] == "dropped_iterations":
                drops = data.get("value")
                if (
                    type(drops) not in (int, float)
                    or not 0 <= drops <= count
                    or drops != int(drops)
                ):
                    raise LoadFailure("invalid_drop_count")
                dropped += int(drops)
            if item["metric"] != "invoice_client_ms":
                continue
            try:
                meta = data["metadata"]
                slot = int(meta["slot"])
                offset = int(meta["start_ms"])
                stamp = datetime.fromisoformat(data["time"])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise LoadFailure("missing_load_timing") from None
            if (
                str(slot) != meta["slot"]
                or str(offset) != meta["start_ms"]
                or not 0 <= slot < count
                or starts[slot] != -1
                or offset < 0
                or stamp.tzinfo is None
            ):
                raise LoadFailure("invalid_load_slot")
            starts[slot] = offset
            # Subtract the origin before taking whole milliseconds. A float
            # epoch timestamp can round a point across a phase boundary.
            finishes[slot] = (stamp - origin) // millisecond
            tags = data["tags"]
            if tags["phase"] != ("warmup" if slot < warmup else "measure"):
                raise LoadFailure("unexpected_phase")
            value = data.get("value")
            if type(value) not in (int, float) or not 0 <= value <= 60000:
                raise LoadFailure("invalid_load_duration")
            if p.v6 and tags["ok"] == "yes" and value == 0:
                raise LoadFailure("inconsistent_load_duration")
            if slot < warmup:
                if tags["ok"] != "yes":
                    raise LoadFailure("warmup_failure")
                if p.v6 and value > finishes[slot] - offset + 1:
                    raise LoadFailure("inconsistent_load_duration")
            else:
                errors += int(tags["ok"] != "yes")
                rows[slot - warmup] = float(value)
    load = Load(
        started=datetime.fromtimestamp(start, UTC),
        latencies_ms=tuple(rows),
        warmup_completed=warmup,
        errors=errors,
        dropped=dropped,
        start_offsets_ms=tuple(starts),
        finish_offsets_ms=tuple(finishes),
    )
    if issue := load.timing_issue(p):
        raise TimingFailure(issue, load)
    return load


def arguments(port: int, start: int, p: Protocol, output: str) -> list[str]:
    args = [
        "run",
        "--quiet",
        "--no-usage-report",
        "--address=",
        "--out",
        output,
        "--include-system-env-vars=false",
        "--summary-mode=disabled",
    ]
    for k, v in {
        "PORT": port,
        "RATE": p.rate,
        "WARMUP": p.warmup,
        "MEASURE": p.seconds,
        "START": start,
    }.items():
        args.extend(["-e", f"{k}={v}"])
    if p.v6:
        args.extend(["-e", f"PROFILE={PROFILE}"])
    return args


def run(binary: Path, port: int, start: int, p: Protocol) -> Load:
    if p.version != "invoice-paired-v5-loopback":
        raise LoadFailure("wrong_load_path")
    if sha(SCRIPT) != p.script_sha256 or not 1 <= port <= 65535:
        raise LoadFailure("load_inputs_changed")
    with tempfile.TemporaryDirectory(dir=binary.parent) as work:
        path = Path(work) / "samples.k6.ndjson"
        args = [str(binary), *arguments(port, start, p, "json=" + path.name), str(SCRIPT)]
        time.sleep(max(0, start - 15 - time.time()))
        if time.time() >= start:
            raise LoadFailure("missed_launch_window")
        result = subprocess.run(
            args,
            cwd=work,
            env=environment(),
            capture_output=True,
            timeout=p.warmup + p.seconds + 36,
        )
        if result.returncode:
            if b"Invalid start time" in result.stderr:
                raise LoadFailure("missed_launch_window")
            raise LoadFailure(f"k6_exit_{result.returncode}")
        if sha(SCRIPT) != p.script_sha256:
            raise LoadFailure("script_changed")
        return parse(path, start, p)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "check"])
    parser.add_argument("--bridge", action="store_true", help="Verify the Linux runner archive")
    args = parser.parse_args()
    archive(install=args.action == "install", linux=args.bridge)
    if args.bridge:
        print(f"Verified Linux k6 v{VERSION} archive for the Docker bridge")
        return
    with executable() as binary:
        version = subprocess.check_output(
            [str(binary), "version"], timeout=20, env=environment(), text=True
        )
        if f"v{VERSION}" not in version:
            raise LoadFailure("wrong_k6_version")
        print(f"Verified k6 v{VERSION} for {platform.system()}")


if __name__ == "__main__":
    main()

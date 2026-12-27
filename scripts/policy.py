"""Install and run a pinned OPA CLI without exposing a policy server."""

import argparse
import hashlib
import json
import platform
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from scripts.cluster import ROOT, tool_environment

VERSION = "1.23.3"
BUILDS = {
    "Linux": (
        "opa_linux_amd64_static",
        "eb9f15fa31dcef64b0becae753dbd3e27ec6fe7641748614d4ea7903af50bd1c",
    ),
    "Windows": (
        "opa_windows_amd64.exe",
        "1e437b6baad831479e3a87a269095cfd2886c1e0c2fe50b017137e25beee650e",
    ),
}
RULES = ROOT / "infra" / "policy" / "requests.rego"


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def binary(*, install: bool = False) -> Path:
    system = platform.system()
    if system not in BUILDS or platform.machine().lower() not in ("amd64", "x86_64"):
        raise RuntimeError("This fixture supports x86-64 Linux and Windows")
    name, expected = BUILDS[system]
    target = ROOT / ".local" / "bin" / name
    if install and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/open-policy-agent/opa/releases/download/v{VERSION}/{name}"
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            staging = Path(temp) / name
            with urllib.request.urlopen(url, timeout=90) as response:
                staging.write_bytes(response.read(90 * 1024**2))
            if sha(staging) != expected:
                raise RuntimeError("OPA download failed integrity verification")
            staging.chmod(0o755)
            staging.rename(target)
    if not target.is_file() or sha(target) != expected:
        raise RuntimeError(
            "Missing or unverified OPA executable. Run python -m scripts.policy install"
        )
    return target


def evaluate(payload: dict[str, object]) -> bool:
    """Only an explicit, successful boolean true authorizes the next check."""
    try:
        result = subprocess.run(
            [
                str(binary()),
                "eval",
                "--fail",
                "--strict-builtin-errors",
                "--format=raw",
                "--stdin-input",
                "--data",
                str(RULES),
                "data.cloudshift.requests.allow",
            ],
            input=json.dumps(payload, allow_nan=False),
            env=tool_environment(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0 and result.stdout.strip() == "true"
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "test", "fmt"])
    action = parser.parse_args().action
    opa = binary(install=action == "install")
    if action == "install":
        subprocess.run([str(opa), "version"], check=True, env=tool_environment())
    elif action == "fmt":
        subprocess.run(
            [str(opa), "fmt", "-w", str(RULES.parent)], check=True, env=tool_environment()
        )
    else:
        for args in (
            ["fmt", "--fail", "--list"],
            ["check", "--strict"],
            ["test", "--fail-on-empty", "-v"],
        ):
            subprocess.run([str(opa), *args, str(RULES.parent)], check=True, env=tool_environment())


if __name__ == "__main__":
    main()

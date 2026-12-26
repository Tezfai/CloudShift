"""Run a Python module with a fresh loopback-only PostgreSQL database."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(args: list[str]) -> int:
    if not args:
        raise SystemExit("Usage: python scripts/with_postgres.py MODULE [ARGS ...]")

    project = f"cloudshift-{secrets.token_hex(6)}"
    compose = ["docker", "compose", "-f", str(ROOT / "compose.yaml"), "-p", project]
    api_password = secrets.token_urlsafe(32)
    inventory_password = secrets.token_urlsafe(32)
    compose_env = {
        **os.environ,
        "CLOUDSHIFT_PG_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "CLOUDSHIFT_PG_API_PASSWORD": api_password,
        "CLOUDSHIFT_PG_INVENTORY_PASSWORD": inventory_password,
    }

    # Scope both startup and cleanup to this invocation, including partial startups.
    try:
        subprocess.run(
            [*compose, "up", "--wait", "--wait-timeout", "60"],
            env=compose_env,
            check=True,
        )
        endpoint = subprocess.check_output(
            [*compose, "port", "postgres", "5432"], env=compose_env, text=True
        ).strip()
        host, _, port = endpoint.rpartition(":")
        if host != "127.0.0.1" or not port.isdecimal():
            raise RuntimeError("Expected one loopback-only PostgreSQL endpoint")
        url = f"postgresql://cloudshift_api:{api_password}@{host}:{port}/cloudshift"
        child = {**os.environ, "DATABASE_URL": url}
        child.pop("INVENTORY_DATABASE_URL", None)
        if args[0] in ("scripts.inventory", "scripts.plan", "pytest"):
            child["INVENTORY_DATABASE_URL"] = (
                f"postgresql://cloudshift_inventory:{inventory_password}@{host}:{port}/cloudshift"
            )
        result = subprocess.run(
            [sys.executable, "-m", *args],
            env=child,
            cwd=ROOT,
            check=False,
        )
        return result.returncode
    finally:
        subprocess.run([*compose, "down"], env=compose_env, check=True)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)

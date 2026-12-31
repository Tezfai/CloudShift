"""Run a Python module with a fresh loopback-only PostgreSQL database."""

import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts import cluster
else:  # Direct entry point: python scripts/with_postgres.py ...
    import cluster

ROOT = Path(__file__).resolve().parents[1]


def main(args: list[str]) -> int:
    if not args:
        raise SystemExit("Usage: python scripts/with_postgres.py MODULE [ARGS ...]")

    cluster.require_local_docker()
    project = f"cloudshift-{secrets.token_hex(6)}"
    compose = ["docker", "compose", "-f", str(ROOT / "compose.yaml"), "-p", project]
    api_password = secrets.token_urlsafe(32)
    inventory_password = secrets.token_urlsafe(32)
    reviewer_password = secrets.token_urlsafe(32)
    base = cluster.tool_environment()
    base.pop("KUBECONFIG", None)
    compose_env = {
        **base,
        "COMPOSE_DISABLE_ENV_FILE": "1",
        "CLOUDSHIFT_PG_ADMIN_PASSWORD": secrets.token_urlsafe(32),
        "CLOUDSHIFT_PG_API_PASSWORD": api_password,
        "CLOUDSHIFT_PG_INVENTORY_PASSWORD": inventory_password,
        "CLOUDSHIFT_PG_REVIEWER_PASSWORD": reviewer_password,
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
        child = {**base, "DATABASE_URL": url}
        controlled = args in (
            ["scripts.experiment", "run"],
            ["scripts.experiment", "run", "--window"],
            ["scripts.experiment", "run", "--bridge"],
            ["scripts.experiment", "run", "--bridge", "--window"],
            ["scripts.experiment", "run", "--window", "--bridge"],
        )
        if args[:2] == ["scripts.safety", "serve"] or controlled:
            for key in ("APPROVAL_TOKEN", "APPROVAL_REVIEWER"):
                if key in os.environ:
                    child[key] = os.environ[key]
        if args[0] in ("scripts.safety", "pytest") or controlled:
            child["APPROVAL_DATABASE_URL"] = (
                f"postgresql://cloudshift_reviewer:{reviewer_password}@{host}:{port}/cloudshift"
            )
        if (
            args[0] in ("scripts.inventory", "scripts.plan", "scripts.safety", "pytest")
            or controlled
        ):
            child["INVENTORY_DATABASE_URL"] = (
                f"postgresql://cloudshift_inventory:{inventory_password}@{host}:{port}/cloudshift"
            )
        # Ctrl+C reaches both processes. Keep PostgreSQL alive while the child
        # records the last review and tears down its own Kubernetes fixture.
        with subprocess.Popen(
            [sys.executable, "-m", *args],
            env=child,
            cwd=ROOT,
        ) as module:
            try:
                return module.wait()
            except KeyboardInterrupt:
                try:
                    return module.wait(timeout=150)
                except (KeyboardInterrupt, subprocess.TimeoutExpired):
                    module.kill()
                    raise
    finally:
        subprocess.run([*compose, "down"], env=compose_env, check=True)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)

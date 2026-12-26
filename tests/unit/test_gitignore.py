"""Check representative local and publishable paths without creating private files."""

import subprocess
from pathlib import Path


def test_repository_exclusions() -> None:
    private = {
        ".env",
        ".env.local",
        "apps/web/.env.production",
        ".local/bin/kind.exe",
        ".local/kind/active",
        ".local/metrics/window.json",
        ".kube/config",
        "infra/kind/ci.kubeconfig.yaml",
        "infra/dev_kubeconfig",
        "infra/prometheus/values.local.yaml",
        "infra/cluster.secret.yaml",
        "compose.override.yaml",
        "prometheus-data/wal/00000001",
        "benchmarks/results/unreviewed.json",
        "benchmarks/results/trial/metrics.csv",
        "benchmarks/raw/requests.json",
        "artifacts/run.json",
        "dist/api.whl",
        ".venv/pyvenv.cfg",
        "coverage.xml",
        "test-results/junit.xml",
        "infra/cloud.tfplan",
    }
    public = {
        ".env.example",
        ".gitignore",
        "uv.lock",
        ".github/workflows/ci.yml",
        "benchmarks/workloads/invoice/.dockerignore",
        "benchmarks/results/phase-2-smoke.json",
        "infra/workloads/invoice.yaml",
        "infra/kind/cluster.yaml",
        "infra/prometheus/values.yaml",
        "infra/.terraform.lock.hcl",
    }
    paths = subprocess.check_output(
        ["git", "check-ignore", "--no-index", "--", *sorted(private | public)],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
    )
    assert set(paths.splitlines()) == private

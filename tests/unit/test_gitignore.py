"""Check representative local and publishable paths without creating private files."""

import subprocess
from pathlib import Path


def test_repository_exclusions() -> None:
    private = {
        "ARCHITECTURE_GUIDE.md",
        "TECH_STACK.md",
        "PROJECT_INITIALIZATION.md",
        "AGENTS.md",
        "JOURNAL.md",
        "ROADMAP.md",
        "DECISIONS.md",
        "INTEGRATIONS.md",
        "notes.md",
        "docs/TECH_STACK.md",
        "docs/AGENTS.md",
        "docs/JOURNAL.md",
        "docs/DECISIONS.md",
        "docs/INTEGRATIONS.md",
        "docs/ROADMAP.md",
        "docs/BENCHMARK_PLAN.md",
        "docs/notes.private.md",
        ".local/allocations/invoice.json",
        "benchmarks/allocations/live.json",
        "infra/opencost/data/config.json",
        "opencost-data/cache.db",
        "dev.local-pricing.json",
        "invoice.allocation.json",
        "invoice.opencost-snapshot.json",
        ".local/inventory/scan.json",
        "benchmarks/inventory/raw.json",
        "infra/inventory/data/credentials",
        "invoice.inventory.json",
        "invoice.inventory-snapshot.json",
        "prod.k8s-export.yaml",
        ".pgpass",
        "pgpass.conf",
        "inventory.pgdump",
        "inventory.backup",
        ".env",
        ".env.local",
        "apps/web/.env.production",
        ".local/bin/kind.exe",
        ".local/kind/active",
        ".local/metrics/window.json",
        ".local/observations/run.json",
        "benchmarks/observations/run.json",
        "infra/prometheus/data/wal/000001",
        "worker.prometheus-snapshot.json",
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
        "README.md",
        "ARCHITECTURE.md",
        "BENCHMARK.md",
        ".env.example",
        ".gitignore",
        "uv.lock",
        ".github/workflows/ci.yml",
        "benchmarks/workloads/invoice/.dockerignore",
        "benchmarks/results/phase-2-smoke.json",
        "infra/workloads/invoice.yaml",
        "infra/kind/cluster.yaml",
        "infra/prometheus/values.yaml",
        "infra/helm/observability/values.yaml",
        "infra/opencost/local-values.yaml",
        "infra/inventory/reader.yaml",
        "infra/postgres/migrations/001_inventory.sql",
        "benchmarks/workloads/invoice/requirements.txt",
        "infra/.terraform.lock.hcl",
    }
    paths = subprocess.check_output(
        ["git", "check-ignore", "--no-index", "--", *sorted(private | public)],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
    )
    assert set(paths.splitlines()) == private


def test_no_ignored_files_in_index() -> None:
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--ignored", "--exclude-from=.gitignore"],
        cwd=Path(__file__).resolve().parents[2],
        text=True,
    )
    assert not tracked, f"Files tracked despite repository exclusions: {tracked}"

# CloudShift

[![Foundation CI](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml)

CloudShift is an AI FinOps Change Planner for Kubernetes. Its goal is to help teams decide whether they can lower a Deployment's CPU and memory requests while meeting service-level objectives (SLOs). Each proposal will include a minimal manifest diff, the observations behind it and a repeatable comparison under load.

**CloudShift now runs a local Kubernetes workload alongside the FastAPI and PostgreSQL foundation.** Recreate the workload, test its Service from inside the cluster and inspect a real resource sample. Continuous metrics, recommendations, experiments, AI and the dashboard are future work.

## Reproduce the Kubernetes smoke test

Start Docker with Linux containers. Use Python 3.12 or 3.13, [kind v0.33.0](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0) and [kubectl](https://kubernetes.io/docs/tasks/tools/) compatible with Kubernetes v1.36.4. The script looks in `.local/bin` first, then on PATH. On this development machine kind is already in `.local/bin` and Docker Desktop supplies kubectl. No account, API key, existing cluster or kubeconfig is needed.

```sh
python scripts/cluster.py smoke
```

This command builds the [invoice service](benchmarks/workloads/invoice), creates a control plane and one worker, loads the image locally, and deploys it in `finops-bench`. A short-lived client calls the Service by DNS and checks the 4,096-line invoice total. The script checks both nodes, pod placement, restarts, requests and one kubelet sample. It tears down its cluster on success or failure. A successful run prints JSON and saves it in `.local/kind/`. See [what the numbers mean](BENCHMARK.md#phase-2-development-fixture).

For a cluster that stays up between commands, run these separately from the same checkout.

```sh
python scripts/cluster.py up
python scripts/cluster.py check
python scripts/cluster.py down
```

`up` records the generated cluster name in `.local/kind/active`. A second `up` refuses to replace it. Each `check` launches a fresh client Job. `down` removes the registered cluster. The script uses a temporary kubeconfig and an explicit kind context. It leaves the default Kubernetes context alone. After a hard interruption, compare the exact generated name in the command output with `kind get clusters` before recovering any orphaned test resources. Docker caches the images for subsequent runs.

<details>
<summary>Set up kind on a fresh Windows x64 checkout</summary>

With Docker Desktop and kubectl installed, use PowerShell from the repository root. The checksum is for the official Windows x64 binary.

```powershell
New-Item -ItemType Directory -Force .local/bin | Out-Null
$url = 'https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-windows-amd64'
$path = '.local/bin/kind.exe'
Invoke-WebRequest -Uri $url -OutFile $path
if ((Get-FileHash $path -Algorithm SHA256).Hash -ne '4b22adaa135368c5a465d56bbd8e520cbea87272a06ca00b6078e7b81515c9fc') {
    throw 'Unexpected kind checksum. Do not run this binary.'
}
& $path version
kubectl version --client
```

</details>

## Run the API locally

Use Python 3.12 or 3.13, [uv](https://docs.astral.sh/uv/getting-started/installation/) (tested with 0.14.0) and Docker with Compose running Linux containers. Run commands from the repository root. The disposable setup needs no API keys, cloud account or `.env` file.

```sh
uv sync --locked
uv run --locked python scripts/with_postgres.py uvicorn cloudshift.main:create_app --factory
```

Open [interactive API docs](http://127.0.0.1:8000/docs) or visit the health endpoints.

| Request | Expected response |
| --- | --- |
| [GET /health/live](http://127.0.0.1:8000/health/live) | HTTP 200 with `{"status":"alive"}` while the process is responsive |
| [GET /health/ready](http://127.0.0.1:8000/health/ready) | HTTP 200 with `{"status":"ready","database":"ok"}` after a successful `SELECT 1`. HTTP 503 if the database is unconfigured or unavailable. |

The [helper](scripts/with_postgres.py) starts a fresh PostgreSQL 17 container on a random loopback port. It generates separate temporary credentials and gives the API only the limited login. **Press Ctrl+C to stop.** The helper tears down its Compose project on exit. Data lives in memory and is discarded. After a forced termination, inspect `docker compose ls --all` for the specific `cloudshift-<id>` project before cleaning it up.

### Other local setups

- **Windows without uv on PATH.** The following PowerShell commands install a repository-local copy. If `.local\tools\Scripts\uv.exe` already exists, only run the last line in a new shell.

  ```powershell
  python -m venv --without-pip .local/tools
  python -m pip --python .local/tools install uv==0.14.0
  $env:Path = (Join-Path $PWD '.local\tools\Scripts') + ';' + $env:Path
  ```

- **Existing development PostgreSQL.** Set `DATABASE_URL` privately in the process environment or an ignored root `.env` and run `uv run --locked uvicorn cloudshift.main:create_app --factory`. Provide a PostgreSQL URL including a host and database. The process environment takes precedence. Leave it unset to exercise liveness and the unconfigured readiness response without Docker.

## Reproduce the checks

```sh
uv sync --locked
uv build --wheel
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked pytest
uv run --locked python scripts/with_postgres.py pytest -m integration
```

The default suite uses local fixtures and mocks. The last command runs the separate live PostgreSQL suite, including real loopback HTTP, an authentication failure and privilege checks. It overrides any existing database URL for the test process. [GitHub Actions](.github/workflows/ci.yml) defines both suites on Linux with Python 3.12 and 3.13 plus a separate kind smoke job.

[Architecture overview](ARCHITECTURE.md)

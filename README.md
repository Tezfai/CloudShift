# CloudShift

[![Foundation CI](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml)

CloudShift is an AI FinOps Change Planner for Kubernetes. Its goal is to help teams decide whether they can lower a Deployment's CPU and memory requests while meeting service-level objectives (SLOs). Each proposal will include a minimal manifest diff, the observations behind it and a repeatable comparison under load.

**Phase 1 delivers a working FastAPI service and PostgreSQL connectivity.** You can run it locally, inspect its OpenAPI contract and exercise the same database tests as CI. Kubernetes collection, recommendations, experiments, AI and the dashboard are future work.

## Run locally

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

The default suite uses local fixtures and mocks. The last command runs the separate live PostgreSQL suite, including real loopback HTTP, an authentication failure and privilege checks. It overrides any existing database URL for the test process. [GitHub Actions](.github/workflows/ci.yml) runs both suites on Linux with Python 3.12 and 3.13.

[Architecture overview](ARCHITECTURE.md)

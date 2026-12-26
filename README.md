# CloudShift

[![CI](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml)

CloudShift is a Kubernetes FinOps project. It measures how much CPU and memory a workload uses relative to what it requests, alongside throughput, errors and latency. The goal is to help teams evaluate resource changes before rollout.

Today you can run a synthetic invoice service on a local Kubernetes cluster, generate traffic and collect a validated Prometheus report. The API also supports PostgreSQL health checks. Cost estimates, recommendations and change execution are still in development.

[Architecture overview](ARCHITECTURE.md) · [Sample results](BENCHMARK.md) · [CI workflow](.github/workflows/ci.yml)

## Measure a workload

Use Docker with Linux containers, Python 3.12 or 3.13, [uv](https://docs.astral.sh/uv/getting-started/installation/), [kind v0.33.0](https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0), [kubectl](https://kubernetes.io/docs/tasks/tools/) compatible with Kubernetes 1.36 and [Helm](https://helm.sh/docs/intro/install/) 4.3.3. Put kind, kubectl and Helm on PATH or in `.local/bin`. The initial run downloads public packages and images. No cloud account, existing cluster or API key is required.

From the repository root, run

```sh
uv sync --locked
uv run --locked python -m scripts.observe smoke
```

The command creates a disposable two-node kind cluster, verifies the invoice Service, starts Prometheus and sends 480 requests over one minute. It prints measurements, writes a JSON report under `.local/observations/` and removes the cluster. If the report fails validation, the command exits with an error. See [how to read the results](BENCHMARK.md).

### Inspect a running cluster

For an interactive session, run these commands individually.

```sh
python scripts/cluster.py up
uv run --locked python -m scripts.observe install
uv run --locked python -m scripts.observe collect
uv run --locked python -m scripts.observe forward
```

Open [Prometheus](http://127.0.0.1:9090) and query `up` to inspect the three targets. While forwarding, another terminal can use `collect --configured` with `PROMETHEUS_URL=http://127.0.0.1:9090` in an ignored root `.env`. Ordinary collection opens a temporary loopback port automatically.

Stop forwarding with Ctrl+C, then run `python scripts/cluster.py down`. The scripts use a temporary kubeconfig. They record the cluster name in `.local/kind/active` and refuse to replace an active cluster. After a hard interruption, check the recorded name against `kind get clusters` before cleanup.

## Reproduce the Kubernetes smoke test

For a shorter connectivity check without Prometheus or Helm, run `python scripts/cluster.py smoke`. It verifies scheduling, internal DNS, the invoice response and a single kubelet resource sample. On an existing CloudShift cluster, use `python scripts/cluster.py check` to repeat the check.

## Run the API locally

With uv and Docker Compose installed, start the API and its disposable PostgreSQL database.

```sh
uv run --locked python scripts/with_postgres.py uvicorn cloudshift.main:create_app --factory
```

Open [the API docs](http://127.0.0.1:8000/docs). [Liveness](http://127.0.0.1:8000/health/live) returns 200 while the API is responsive. [Readiness](http://127.0.0.1:8000/health/ready) returns 200 after a successful database query and 503 if the database is unavailable or unconfigured.

Ctrl+C stops the server and removes the temporary database. To use a development database, set `DATABASE_URL` privately and run `uv run --locked uvicorn cloudshift.main:create_app --factory`. See the [environment template](.env.example).

## Reproduce the checks

```sh
uv build --wheel
uv run --locked ruff format --check .
uv run --locked ruff check .
uv run --locked mypy
uv run --locked pytest
uv run --locked python scripts/with_postgres.py pytest -m integration
```

The default suite uses fixtures, mocks and local HTTP tests. The final command exercises real PostgreSQL authentication, permissions and API responses. CI runs these checks on Python 3.12 and 3.13 and the Kubernetes observation separately.

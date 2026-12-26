# CloudShift

[![CI](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml)

CloudShift is a Kubernetes FinOps project. It measures how much CPU and memory a workload uses relative to what it requests, alongside throughput, errors and latency. The goal is to help teams evaluate resource changes before rollout.

The [local planner](#review-a-request-change) runs a synthetic invoice service, measures demand and estimates how a request change would affect hourly cost at a fixed replica count. It returns a reviewable diff or explains why it withheld a proposal. It never applies a change.

[Architecture overview](ARCHITECTURE.md) · [Sample results](BENCHMARK.md) · [CI workflow](.github/workflows/ci.yml)

## Review a request change

With Docker Compose, the [Kubernetes prerequisites](#measure-a-workload) and no active CloudShift cluster, run

```sh
uv sync --locked
uv run --locked python scripts/with_postgres.py scripts.plan smoke
```

Allow several minutes. The check creates a disposable kind cluster and PostgreSQL database, sends 1,120 invoice requests and aligns two minutes of Prometheus data with an OpenCost allocation. It evaluates the same evidence twice, checks that an unknown profile produces no proposal and verifies that the workload identity is unchanged. The terminal shows the request diff and modeled cost. The evidence and decision remain in an ignored `.local/plans/*.plan.json` file after teardown.

After teardown, run `uv run --locked python -m scripts.plan replay <scan_id>` using the UUID from the report filename. Replay checks the saved decision against the recorded workload, evidence and review time. This historical check neither refreshes evidence nor authorizes a deployment.

To explore the API, run the following commands in a fresh session.

```sh
python scripts/cluster.py up
uv run --locked python -m scripts.cost install
uv run --locked python scripts/with_postgres.py scripts.plan serve
```

Open the [interactive API](http://127.0.0.1:8000/docs) and use the workload ID from the review file or [inventory routes](#inspect-deployment-inventory).

| Request | What to inspect |
| --- | --- |
| `GET /api/workloads/{workload_id}/evidence` | The latest scan's queries, coverage, usage samples, prices and traffic |
| `POST /api/workloads/{workload_id}/analyze` with `{"profile":"stable"}` | The evidence ID, sizing inputs, proposed requests, diff and cost estimate |
| The same POST with `{}` | An abstention with reason codes |

The planner reads stored evidence for the single invoice replica. It accepts `stable`, `bursty`, `latency-critical`, `batch` and `unknown`. It withholds proposals for stale or incomplete inputs, workload changes, unhealthy baselines and autoscalers. After five minutes from the window end, collect again by restarting the serve command. Stop it with Ctrl+C, then run `python scripts/cluster.py down`.

For a persistent [development database](#inspect-deployment-inventory), apply the [evidence migration](infra/postgres/migrations/002_planning_evidence.sql) after the inventory migration. With both database URLs set privately, use `uv run --locked python -m scripts.plan collect` on the registered cluster after installing OpenCost. The API needs only the reader URL.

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

## Check workload cost

With the [same prerequisites](#measure-a-workload) and no active CloudShift cluster, run

```sh
uv run --locked python -m scripts.cost smoke
```

This creates a fresh cluster, installs Prometheus and a checksum-verified [OpenCost chart](https://github.com/opencost/opencost-helm-chart/releases/tag/opencost-2.5.37), then runs the traffic and measurement checks. Allow several minutes for startup and two complete minutes of price samples. It calls the FastAPI cost route in process, saves a local JSON report under `.local/allocations/` and tears down the cluster.

To inspect the API directly, use a separate interactive session.

```sh
python scripts/cluster.py up
uv run --locked python -m scripts.cost install
uv run --locked python -m scripts.cost serve
```

Open [GET /v1/costs/invoice](http://127.0.0.1:8000/v1/costs/invoice). The response includes the time window, synthetic rates, request estimate, observed allocation and coverage checks. A 503 means a service is unavailable, the data is incomplete or the inputs disagree. During startup, wait for the first full window. The cost route works independently of database readiness.

Stop the server with Ctrl+C. Run `uv run --locked python -m scripts.cost collect` to save a snapshot, then `python scripts/cluster.py down` to remove the cluster. For a separately launched API, configure both `OPENCOST_URL` and `PROMETHEUS_URL` to reach the same local fixture. The built-in commands handle forwarding automatically.

## Inspect Deployment inventory

With Docker Compose and the [local Kubernetes prerequisites](#measure-a-workload), run the inventory check from a checkout with no active CloudShift cluster.

```sh
uv run --locked python scripts/with_postgres.py scripts.inventory smoke
```

The check creates a disposable cluster and database, adds a fixed-size autoscaler and disruption budget to the invoice example, then verifies collection, persistence and API reads. It also checks that the collector cannot read Secrets or modify workloads. Both fixtures are removed on exit.

For a session you can explore, start the invoice cluster and a temporary database-backed API.

```sh
python scripts/cluster.py up
uv run --locked python scripts/with_postgres.py scripts.inventory serve
```

Open [the cluster list](http://127.0.0.1:8000/api/clusters) or use [the interactive API docs](http://127.0.0.1:8000/docs). This session takes one snapshot of the standard invoice workload. The autoscaler and disruption budget are specific to the smoke test.

| Read-only route | Result |
| --- | --- |
| `GET /api/clusters` | Cluster IDs and names |
| `GET /api/clusters/{cluster_id}/workloads` | Deployments in the latest complete scan |
| `GET /api/workloads/{workload_id}` | Current resource settings, replica counts, autoscaling and disruption constraints |
| `GET /api/workloads/{workload_id}/versions?limit=20` | Observed versions, newest first, including retired workloads |

Stop the API with Ctrl+C and remove the cluster with `python scripts/cluster.py down`. The temporary database is discarded when the helper exits.

To retain history between sessions, use a dedicated development PostgreSQL database. Create the login roles `cloudshift_inventory` and `cloudshift_api` with connection access and run the [initial migration](infra/postgres/migrations/001_inventory.sql) once as the schema owner. Configure the writer's `INVENTORY_DATABASE_URL` privately for `uv run --locked python -m scripts.inventory collect`. Run this command for each new scan of the registered local cluster. Give the API only the reader's `DATABASE_URL`.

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

The default suite uses fixtures, mocks and local HTTP tests. The final command exercises real PostgreSQL authentication, permissions, inventory transactions, evidence storage and API responses. CI defines these checks on Python 3.12 and 3.13 and separate cluster checks for costs, inventory and planning.

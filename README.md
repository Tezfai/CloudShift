# CloudShift

[![CI](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Tezfai/CloudShift/actions/workflows/ci.yml)

CloudShift is a Kubernetes FinOps project. It measures how much CPU and memory a workload uses relative to what it requests, alongside throughput, errors and latency. The goal is to help teams evaluate resource changes before rollout.

The [local planner](#review-a-request-change) runs a synthetic invoice service, measures demand and estimates how a request change would affect hourly cost at a fixed replica count. It returns a reviewable diff or explains why it withheld a proposal. A separate [experiment command](#test-the-experiment-harness) can compare both settings in an isolated namespace after explicit human approval.

[Architecture overview](ARCHITECTURE.md) · [Sample results](BENCHMARK.md) · [CI workflow](.github/workflows/ci.yml)

In the [latest ten-trial invoice comparison](BENCHMARK.md#controlled-comparison), halving CPU and memory requests reduced modeled allocation by 50%. All 24,000 measured requests succeeded. The host, baseline and p99 checks passed. The p95 confidence interval reached +15.81%, above the 15% limit, so the verdict remains **inconclusive**.

## Review saved experiments

Open the read-only dashboard with Python, uv and Node.js 22.13 or newer. From the repository root, run

```sh
uv sync --locked
npm --prefix apps/web ci --ignore-scripts
npm --prefix apps/web run build
uv run --locked python -m scripts.dashboard --port 3002
```

Visit [CloudShift on localhost](http://127.0.0.1:3002). No Docker, API key or running cluster is needed. The server replays saved results once at startup. It opens the newest complete comparison by default. **Run history** also lists baseline checks and calibrations. Restart the server to pick up new records.

With no local archive, the dashboard shows a [de-identified example](benchmarks/results/phase-9-invoice.json) from the recorded comparison. Append `--sample` to the last command to use it explicitly. Unfinished or inconsistent local evidence is counted separately and cannot supply a verdict.

Use **View criteria** to compare both settings and inspect the confidence intervals. **Workloads** shows the observation samples, **View diff** shows the exact request edits and **Activity** connects review events to trials. Filter the trial table before exporting a CSV. The **Safety demo** uses synthetic samples to show why a brief memory spike can rule out a cut. None of these actions approves or deploys a change.

## Benchmark the planner offline

Run the deterministic planner on 40 synthetic development cases. From the repository root with Python and uv installed, run

```sh
uv run --locked python -m scripts.benchmark run
uv run --locked python -m scripts.benchmark verify
```

Open `rows.benchmark.csv` and `summary.benchmark.json` in the printed directory under `.local/benchmarks/`. Each row shows the current requests, proposal, reason for holding, and any [reference violations](BENCHMARK.md#synthetic-development-cases). Verification regenerates all five artifacts and compares their contents without replacing existing files. Neither command needs a cluster, a database or an API key.

An optional [VPA Off-mode projection](benchmarks/vpa.py) can be replayed with `--vpa NAME.vpa.json` on both commands. Put the file directly in `.local/benchmarks/`. Match every case ID and observation hash from `inputs.benchmark.json`. Record missing recommendations explicitly. This checks the projection against the inputs and cannot authenticate its origin.

### Compare VPA and advisory reviews

With Docker running, build the [upstream VPA adapter](benchmarks/recommender/main.go) and replay the same 40 windows. The first build downloads the pinned Go image and dependencies. The two recommendation runs have no network access or Kubernetes credentials.

```sh
uv run --locked python -m scripts.vpa
uv run --locked python -m scripts.compare prepare
```

Open the [VPA comparison](BENCHMARK.md#vpa-replay) or verify the saved targets offline with `uv run --locked python -m scripts.benchmark verify --vpa upstream-1-8-1.vpa.json`. Preparation checks the planner decisions, VPA receipt, observations and saved baselines. It sends no model requests.

**Paid opt-in.** After authorizing an aggregate budget and configuring [OpenAI](#inspect-a-plan-with-ai), run `uv run --locked python -m scripts.compare live --budget-usd <approved-amount>`. The ceiling for this version is $0.50 total. Each of 25 eligible proposals receives a single-agent and a multi-agent review with identical input facts. The other 15 remain withheld. Conditional support retains the original candidate for scoring only.

The runner saves each reservation and review under `.local/benchmarks/reviews-v1/`. An interruption between completed reviews can be resumed with the same command and `--resume`. An unresolved reservation stops the run to prevent duplicate charges. After completion use `uv run --locked python -m scripts.compare verify` to check the records and reproduce the report offline. None of these commands deploys a workload or grants approval.

To inspect a completed [development comparison](BENCHMARK.md#live-ai-reviews), run `uv run --locked python -m scripts.benchmark_report` and open the printed HTML file. This offline command checks the archive and review records before rendering all 40 cases. Expand a case to compare its current requests, reference range and decisions. The local records are required.

### Test a longer review window

Use `uv run --locked python -m scripts.history prepare` offline to generate a week of synthetic data for each of the same 25 proposals. The planner and VPA still use their original windows. The [history study](BENCHMARK.md#seven-day-sensitivity-study) changes only the evidence available to reviewers. It compares a single agent, the full workflow and a workflow without the Risk Analyst.

Live reviews require **separate spending approval** and the same [OpenAI settings](#inspect-a-plan-with-ai). The command is `uv run --locked python -m scripts.history live --budget-usd <approved-amount>` with a $0.50 batch ceiling. The 75 slots have their own ledger in `.local/benchmarks/history-reviews-v1/`. Use `--resume` only within the original authorization. The runner refuses to resend an unresolved reservation.

If collection stops with one pending slot, first confirm that the process has exited and inspect the ledger. To permanently count that slot as unavailable, run `uv run --locked python -m scripts.history abandon --slot <number> --original <preparation-id>` offline. This requires an intact prefix and matching evidence. It reserves the full slot budget and sends no request. A later resume skips that slot.

After collection, `uv run --locked python -m scripts.history verify` replays the study offline. With both local review ledgers present, run `uv run --locked python -m scripts.history_report` and open the printed file to compare votes, blockers and resource peaks for each proposal.

### Reproduce the policy and held-out comparisons

The [held-out evaluation](BENCHMARK.md#held-out-evaluation) covers 20 new synthetic scenarios. The original development studies retain their earlier response formats for replay. The held-out comparison and new interactive reviews use the constrained format described below.

With the pinned OPA executable and the original seven-day receipts, run `uv run --locked python -m scripts.policy_comparison` locally. Add `--verify` to check an existing archive. There is no live policy switch. The offline comparison applies the same full multi-agent vote twice, once with the Rego result and once ignoring it. Separate malformed previews test enforcement.

For a completed evaluation, both commands below are offline. They require the original local VPA capture, frozen inputs and receipts. Open the printed HTML file to compare the six methods by case.

```sh
uv run --locked python -m scripts.evaluation verify
uv run --locked python -m scripts.evaluation_report
```

For an independent reproduction in a fresh workspace, first run the [VPA adapter](#compare-vpa-and-advisory-reviews) and install the [local OPA binary](scripts/policy.py) with `uv run --locked python -m scripts.policy install`. Then run the following once.

```sh
uv run --locked python -m scripts.evaluation freeze
uv run --locked python -m scripts.evaluation prepare
```

Freezing records the generated observations, separate references and code hashes under `.local/benchmarks/invoice-heldout-v1/`. Preparation requires the recorded local Docker image and OPA. It sends no model requests. Each of two adapter runs receives the same 20 isolated windows twice to fill the fixed 40-window batch. Both halves and both runs must agree. Scoring counts each case once.

**Paid opt-in.** Only after separate authorization and [OpenAI setup](#inspect-a-plan-with-ai), run `uv run --locked python -m scripts.evaluation live --budget-usd <approved-amount>`. The total ceiling is $0.35. Each eligible proposal receives three distinct reviews. A provider interruption stops collection and leaves the full review allowance reserved. After inspecting the records, `--resume` within the same authorization skips completed or retired slots. An orphaned reservation blocks continuation. Reproduction on this known split cannot supply another independent held-out test.

## Inspect a plan with AI

Start with a saved local planning scan. For the same comparison the dashboard selects, run

```sh
uv run --locked python -m scripts.agents --comparison latest
```

This offline command verifies the original decision and displays the observations that an analyst would see. It never sends a model request. Use `--comparison <run_id>` for a specific experiment, `--scan <scan_uuid>` for one planning scan or `--latest` for the most recently saved plan. The public dashboard example lacks private replay inputs.

For a local comparison, open **Activity → Planning evidence** to inspect all eight facts that would go to the model. This preview works with AI disabled.

To opt into paid analysis, set the agent variables from [.env.example](.env.example) in the process environment or an ignored root `.env`. Use the process environment if your workspace syncs to cloud storage. Set `LLM_PROVIDER=openai` and supply a [project API key](https://platform.openai.com/api-keys) in `OPENAI_API_KEY`. Allow the configured model and POST requests to `/v1/responses/input_tokens` and `/v1/responses`.

Use `uv run --locked python -m scripts.agents --check` to validate settings without sending a request. Add `--trace` to check the optional tracing settings as well. Check the [model rates](https://developers.openai.com/api/docs/models/gpt-5.4-mini) and your budget before using `--live`.

```sh
uv run --locked python -m scripts.agents --comparison latest --variant multi --live
```

The three roles assess resource headroom, identify risks and review the proposed tradeoff. Use `--variant single` for one combined assessment. Each invocation has its own limits. Both variants see the same measured facts, with no later trial results. Generated conclusions must cite those facts. An abstention stops before the model. An unavailable model leaves the original decision intact.

New live reviews use a [structured response contract](apps/api/src/cloudshift/consistent.py). A single agent with blockers can only oppose the proposal or report insufficient evidence. The multi-agent reviewer gets the same restriction whenever the Risk Analyst lists blockers. Both paths validate the result again before display. Conditional support has no deployment authority.

Reports stay in `.local/analysis/`. Restart the dashboard to see matching reviews under **Activity**. Select a citation to inspect the measurement. Expand a generation to see timing, token counts and digests. Cost estimates use the model rate card and are separate from workload allocations. A timeout may leave a reserved amount with unknown actual usage.

Remote traces are optional. To send only operational metadata to LangSmith's US endpoint, supply a [workspace key](https://docs.langchain.com/langsmith/create-account-api-key) with permission to create runs in the target project, set `LANGSMITH_PROJECT`, `LANGSMITH_API_KEY` and `LANGSMITH_TRACING=true`, then add `--trace` to a live request. Set `LANGSMITH_WORKSPACE_ID` for a key spanning workspaces. Review plan costs and data handling first. Prompts, model content and identifiers from the cluster are excluded.

## Test the experiment harness

The [v6 baseline diagnostic](BENCHMARK.md#baseline-smoke-results) completed 960 measured requests with zero errors or drops. Windows memory use exceeded the reserve for a longer run. The comparison above used an earlier version. Prefer a quiet, dedicated x86-64 Linux machine with a local Docker Engine. Windows with Docker Desktop and host monitoring is also supported. Run from Windows directly when using Docker Desktop. WSL cannot monitor the outer Windows host.

With the [local Kubernetes prerequisites](#measure-a-workload) and no active CloudShift cluster, check the workstation before starting a disposable baseline.

```sh
uv sync --locked
uv run --locked python -m scripts.workstation
uv run --locked python -m scripts.k6 install --bridge
uv run --locked python -m scripts.experiment smoke
```

The first check samples aggregate CPU and available memory for 20 seconds without creating a cluster. The installer verifies the [Linux k6 archive](https://github.com/grafana/k6/releases/tag/v2.4.0). The smoke command uses the isolated, unchanged baseline. It warms up for one minute, measures two minutes of steady and burst traffic, then removes its copy and cluster. The client runs on the local kind network and checks the worker address against both Kubernetes and Docker. Keep this network private.

Inspect the report in `.local/experiments/<run_id>/`. Use `uv run --locked python -m scripts.experiment replay <run_id> --explain` to check saved evidence offline. The explanation includes host and pod memory, CPU refresh timing, latency by traffic level and any paired intervals available. Earlier protocols are replay-only.

If setup stops with `insufficient_host_reserve`, use `uv run --locked python -m scripts.experiment smoke --diagnostic` to investigate one unchanged baseline. This option can collect evidence when peak RAM is between 90% and 95%. A peak of 90% or more in either readiness check or the measurement prevents a pass, even if usage later falls. CPU at 90% or RAM at 95% still blocks a start or invalidates the measurement. The option is unavailable for calibration and comparisons.

### Check baseline stability

After checking the smoke evidence, allow roughly 100 minutes on the same quiet machine. Calibration uses ten fresh baseline pods and never deploys a candidate.

```sh
uv run --locked python -m scripts.experiment calibrate
```

The runner checks headroom before cluster creation and allows up to three minutes for startup load to settle. Peak RAM must stay below 90% during readiness checks, baseline qualification and the two-minute planning workload. Host CPU intervals at or above 90% and RAM at or above 95% invalidate a measurement. The runner leaves applications running.

A `calibrated` result selects a fixed [number of pairs](BENCHMARK.md#protocol) from measured variation and checks projected memory use. A noisy or incomplete calibration blocks the comparison. Keep the calibration directories. The runner selects the latest attempt on this host by its recorded preparation time. Ties block qualification. The runner checks its evidence, age (at most 24 hours), host, cluster capacity, workload image and client script. Calibration samples stay separate from comparison data.

### Controlled invoice comparison

Use Docker Compose, the verified [policy tools](#check-a-proposal-before-approval) and [private reviewer settings](#review-interactively). Run the command from an interactive terminal on the calibrated host when ready to review a fresh proposal.

```sh
uv run --locked python scripts/with_postgres.py scripts.experiment run
```

Read the target, evidence, request diff, schedule and time limit. A review lasts at most three minutes, including the final live checks. Enter the private token at the hidden prompt, then type `reject` to decline, `cancel` to withdraw the review or the displayed `approve-experiment` line with its exact review ID. On a desktop with Tk, add `--window` for masked token entry and a **Copy review line** button. Paste the review line into the confirmation field and approve the displayed count only if you agree. Use **Cancel review** to record a withdrawal. Closing the form or letting the review expire stops preparation without issuing an approval.

One approval covers only that schedule of 5–12 pairs (10–24 trials). Budget about 20 minutes per pair. Each pair tests both settings on fresh Deployments, with order reversed on alternate pairs. Trial starts are limited to 24 minutes per approved pair from consumption of the grant. The maximum is 288 minutes. A failed gate stops the run. Ctrl+C requests teardown. After a hard interruption, inspect the recorded [cluster name](#inspect-a-running-cluster) before cleanup. A new schedule needs fresh approval.

Keep both experiment directories and the matching plan and host records under `.local/plans/`. Offline replay checks the calibration, planning evidence, review, receipt, consumption record, trial identities and verdict. Keep `review.workflow.json` with each v6 comparison. Replay checks its approval and consumption times against the original deadline and the first measurement. This checks local consistency. It cannot authenticate files from an untrusted source or authorize a deployment.

The [comparison rules](BENCHMARK.md#controlled-comparison) apply only to this synthetic invoice workload. The runner exits with a nonzero status for inconclusive, rejected and invalid outcomes. Check `verdict.json` for completed measurements and `aborted.json` for interrupted schedules. A successful verdict grants no patch export or production access.

A numbered `.fault.json` file records slot offsets for a failed pacing check or pod evidence for a confirmed scheduling failure, restart or out-of-memory termination. A confirmed candidate failure rejects the proposal. A failed baseline, generator fault or unconfirmed timeout invalidates the run.

If OpenCost has no invoice row yet or the row lacks only the final minute, the runner can repeat the same read up to three times at five-second intervals. The pod, window and 90-second freshness limit stay fixed. Conflicting identities, prices or telemetry invalidate the evidence. An allocation validation failure records a category in `aborted.json` and a numbered fault file with timing, request counts, workstation samples and any affected metric and sample count. No service response is saved.

## Check a proposal before approval

On x86-64 Linux or Windows, use Docker Compose and the [local Kubernetes tools](#measure-a-workload). Run from a checkout with no active CloudShift cluster.

```sh
uv sync --locked
uv run --locked python -m scripts.policy install
uv run --locked python -m scripts.policy test
uv run --locked python scripts/with_postgres.py scripts.safety smoke
```

The installer verifies a pinned Open Policy Agent binary under `.local/bin`. The smoke test measures a fresh workload, checks the proposed fields and runs strict Kubernetes admission previews for the baseline and candidate. The preview service account is confined to an empty, disposable namespace. An admission policy requires dry runs there.

The check deliberately tries a forbidden replica edit, an anonymous decision and a mismatched review. It saves the replayable plan under `.local/plans/` and the review under `.local/safety/` with the same scan ID. Both directories are ignored. It verifies that the sandbox is empty and tears down the cluster and database. **It grants no approval and deploys no candidate.**

### Review interactively

For a local review, set `APPROVAL_REVIEWER` to a short reviewer ID and `APPROVAL_TOKEN` to a fresh, private random value of at least 32 ASCII characters from a password manager. Use the process environment or the ignored root `.env`. The database helper supplies the three application connections.

```sh
uv run --locked python scripts/with_postgres.py scripts.safety serve
```

Open the separate [review API](http://127.0.0.1:8001/docs) and authenticate with the bearer token. Read `GET /api/recommendations/{candidate_id}` using the candidate ID from the terminal.

| Review field | What to check |
| --- | --- |
| `ticket.basis` | Baseline throughput, errors, throttling and p95 latency, plus the measurement window and request counts |
| `ticket.basis.derivation` | CPU and memory peaks and which bound determined each target before rounding |
| `ticket.basis.estimate` | Hourly request costs at fixed replicas and synthetic rates. Observed allocation covers the baseline window only. Candidate performance, feasible node reductions and billed savings are unknown. |
| `ticket.diff`, `ticket.sandbox`, `ticket.expires_at` | Exact request changes, temporary target and deadline |
| `status` | Only a pending review accepts a decision. A newer scan supersedes the review. |

To decide, post the returned `review_id` as the only JSON field to the same path with `/approve-experiment` or `/reject` appended. Use `/cancel` to withdraw a pending review or an unused approval. Read `GET /api/recommendations/{candidate_id}/history` to check the original deadline, decision and any withdrawal or consumption. Cancellation never stops an already claimed schedule.

Approval is limited to one isolated experiment. The review expires after at most three minutes and cannot outlive its evidence. The service rechecks the live state and policy before accepting approval. There is no execution or export route. Stop the server with Ctrl+C to remove the temporary fixtures. The ordinary workload API retains read-only access.

### Recover an interrupted review

The local launcher saves a checkpoint in PostgreSQL before showing the review. If the preview server crashes, the launcher can restart it once while the same database and sandbox are available. Refresh the review page and read the history before deciding. The original ID and deadline still apply. The worker checks the saved plan, live workload, policy and admission previews again.

Stopping the launcher removes its disposable database and cluster. The local review and workflow files under `.local/safety/` are for inspection only. After teardown, collect fresh evidence for a new review. Controlled experiments never restart automatically.

To exercise recovery against live Kubernetes admission, use the [same local tools](#check-a-proposal-before-approval) with Docker and no active CloudShift cluster.

```sh
uv run --locked python scripts/with_postgres.py scripts.safety recovery
```

This command creates a disposable kind cluster, collects one planning window from the unchanged invoice service and opens a preview with a temporary reviewer identity. The first HTTP worker exits abruptly after reading the pending review. A replacement must recover the same ID and deadline, cancel the review and reject a duplicate cancellation. The check requires one checkpoint, one cancellation, zero approval decisions and an empty sandbox. It never runs a comparison or deploys the candidate.

For a faster check with real PostgreSQL and synthetic Kubernetes inputs, run

```sh
uv run --locked python scripts/with_postgres.py pytest -m integration tests/integration/test_workflow_postgres.py
```

The database tests use no cluster or external credentials.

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

The planner reads stored evidence for the single invoice replica. It accepts `stable`, `bursty`, `latency-critical`, `batch` and `unknown`. Evidence from the fixed v6 workload requires `bursty` sizing. A conflicting choice returns `traffic_profile_mismatch`. It withholds proposals for stale or incomplete inputs, workload changes, unhealthy baselines and autoscalers. After five minutes from the window end, collect again by restarting the serve command. Stop it with Ctrl+C, then run `python scripts/cluster.py down`.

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

Open [GET /v1/costs/invoice](http://127.0.0.1:8000/v1/costs/invoice). The response includes the time window, synthetic rates, request estimate, observed allocation and coverage checks. A 503 means a service is unavailable, the data is incomplete or the inputs disagree. Allocation failures return a short code in `detail`. For instance, `allocation_service_unavailable` identifies an OpenCost read failure and `allocation_metric_unavailable` identifies a supporting Prometheus read failure. The plan retains the code in `cost_issue`. During startup, wait for the first full window. The cost route works independently of database readiness.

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

The default suite uses fixtures, mocks and local HTTP tests. The final command exercises real PostgreSQL authentication, permissions, inventory transactions, evidence storage and single-use decisions with synthetic reviewers. The disposable database helper requires a local Docker socket or Docker Desktop Linux engine.

CI defines these checks on Python 3.12 and 3.13. The Kubernetes job runs the policy tests and uses two disposable clusters. One checks the autoscaler and disruption budget. The other uses one measurement window for the cost API, reproducible planning and isolated admission previews.

After the [dashboard build](#review-saved-experiments), run the browser checks from the repository root. Playwright uses installed Chrome on Windows. On Linux or macOS, install Chromium first with `npx playwright install chromium` from `apps/web`. The test server uses only the bundled example on port 3179.

```sh
npm --prefix apps/web run typecheck
npm --prefix apps/web run lint
npm --prefix apps/web test
```

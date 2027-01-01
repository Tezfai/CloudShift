# Architecture overview

CloudShift collects evidence for Kubernetes resource planning. The local cluster hosts a sample invoice service.

```mermaid
flowchart LR
    subgraph Local Kubernetes
        T[Traffic generator] --> W[Invoice service]
        W -->|Request metrics| P[Prometheus]
        K[Kubernetes] -->|Resource settings and usage| P
        P -->|Time series| O[OpenCost]
    end
    P --> C[Observation CLI]
    K -->|Workload identity| C
    K -->|Deployment and policy reads| I[Inventory collector]
    I -->|Append snapshots| D[(PostgreSQL)]
    C --> R[Local JSON report]
    O -->|Allocation| A[FastAPI]
    P -->|Requests and unit prices| A
    C -->|Planning evidence| D
    A -->|Priced window| C
    D -->|Workload history and evidence| A
    A --> S[Deterministic planner]
    S --> V[Request diff or abstention]
    V -->|Verified proposal| F[Selected evidence]
    F -->|Optional| M[Advisory analysis]
    M -->|Cited findings| UI
    V -->|Proposal| G[Field and policy checks]
    G --> P2[Kubernetes dry run]
    P2 --> H[Local human review]
    H -->|Checkpoint and decision history| D
    D -->|Single approved schedule| E[Isolated experiment runner]
    E --> L[k6 client load]
    L --> X[Temporary invoice replica]
    X --> P
    E -->|Trials and outcome| D
    E -->|Saved experiment files| R2[Offline replay]
    R2 -->|Read-only snapshot| UI[Evidence dashboard]
```

The observation CLI checks workload identity and sample coverage before reporting resource usage and application performance. Raw observations stay on the developer's machine. The [sample results](BENCHMARK.md) explain what the measurements show.

The [dashboard](README.md#review-saved-experiments) runs separately on localhost. FastAPI serves a static Next.js interface and one read-only snapshot of replayed reports. It checks the saved decisions against their inputs at startup. The browser receives selected measurements and review metadata. It has no path to the executor or approval service.

The optional [analysis command](README.md#inspect-a-plan-with-ai) replays a historical plan and selects eight facts about resource demand, reliability, cost and the proposed change. LangGraph runs either a single assessment or separate evidence, risk and review steps. The model receives no credentials, manifests or later outcomes. Local code checks structured responses against the source and enforces per-run budgets. Matching advice appears separately from the experimental verdict. The approval and deployment services never consume model output.

The inventory collector stores resource requests, limits, replica counts and related autoscaling and disruption constraints. The API reads current and historical snapshots from PostgreSQL without direct Kubernetes access. Full manifests and environment values stay out of the database.

The cost endpoint compares OpenCost's invoice workload allocation with a request-based estimate for the same period. It uses synthetic unit prices and reports no billed savings.

The planner matches a workload version to its usage and cost window. For new plans it distinguishes container CPU updates from Prometheus scrape times and checks the result against application CPU time. It checks telemetry against the underlying samples and reconciles CPU and memory costs independently. The result explains which constraints determined the proposed requests or why the planner withheld a change. Autoscaled workloads receive risk projections only when the evidence supports them.

The separate [review service](README.md#check-a-proposal-before-approval) checks the proposal with Open Policy Agent, confirms the admission guard rejects an invalid request and compares two server-side previews in a temporary namespace. The time-limited decision covers the measurements, modeled cost, exact diff and workload version. PostgreSQL stores the original review before the operator sees it. A restarted preview service rechecks that same review without extending its deadline. A reviewer can withdraw an approval until the runner claims it. One transaction records both the claim and the schedule. The review service cannot deploy a candidate or export a patch.

The [experiment runner](README.md#test-the-experiment-harness) uses a separate, namespaced identity. It checks the live source, policy, previews and one-time database claim before each controlled trial. Only the disposable copy changes. The runner checks identity again before deletion and keeps trial samples and outcomes for offline replay.

The unattended smoke and stability checks measure only the unchanged baseline. A separate baseline calibration determines whether host headroom and variability support a comparison. The review binds the calibration, workload, client path and exact pair count to one schedule. Before the next trial, the runner checks for reused pods or Deployments, overlapping windows and missing cooldowns. The database layer independently checks that sequence and the last measurement before each subsequent claim. It recomputes acceptance from the saved results.

[Run the local example](README.md#review-a-request-change)

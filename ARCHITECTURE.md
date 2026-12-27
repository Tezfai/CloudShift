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
    V -->|Proposal| G[Field and policy checks]
    G --> P2[Kubernetes dry run]
    P2 --> H[Local human review]
    H -->|Decision| D
```

The observation CLI checks workload identity and sample coverage before reporting resource usage and application performance. Raw observations stay on the developer's machine. The [sample results](BENCHMARK.md) explain what the measurements show.

The inventory collector stores resource requests, limits, replica counts and related autoscaling and disruption constraints. The API reads current and historical snapshots from PostgreSQL without direct Kubernetes access. Full manifests and environment values stay out of the database.

The cost endpoint compares OpenCost's invoice workload allocation with a request-based estimate for the same period. It uses synthetic unit prices and reports no billed savings.

The planner matches a workload version to its usage and cost window. It checks telemetry against the underlying samples and reconciles CPU and memory costs independently. The result explains which constraints determined the proposed requests or why the planner withheld a change. Autoscaled workloads receive risk projections only when the evidence supports them.

The separate [review service](README.md#check-a-proposal-before-approval) checks the proposal with Open Policy Agent, confirms the admission guard rejects an invalid request and compares two server-side previews in a temporary namespace. The time-limited decision covers the measurements, modeled cost, exact diff and workload version. The service checks for newer scans before recording or consuming a decision. It cannot deploy a candidate or export a patch.

[Run the local example](README.md#review-a-request-change)

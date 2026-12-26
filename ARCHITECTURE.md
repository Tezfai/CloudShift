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
    O -->|Priced window| C
    D -->|Workload history and evidence| A
    A --> S[Deterministic planner]
    S --> V[Request diff or abstention]
```

The observation CLI checks workload identity and sample coverage before reporting resource usage and application performance. Raw observations stay on the developer's machine. The [sample results](BENCHMARK.md) explain what the measurements show.

The inventory collector stores resource requests, limits, replica counts and related autoscaling and disruption constraints. The API reads current and historical snapshots from PostgreSQL without direct Kubernetes access. Full manifests and environment values stay out of the database.

The cost endpoint compares OpenCost's invoice workload allocation with a request-based estimate for the same period. It uses synthetic unit prices and reports no billed savings.

The planner matches a workload version to its usage and cost window. It evaluates the selected profile, checks for autoscaling risk and returns a CPU and memory request diff or an explanation for withholding it. The review path has no Kubernetes write access.

[Run the local example](README.md#review-a-request-change)

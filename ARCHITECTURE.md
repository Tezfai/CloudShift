# Architecture overview

CloudShift collects evidence for Kubernetes resource planning. The current release measures a single workload in a disposable local cluster.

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
    C --> R[Local JSON report]
    O -->|Allocation| A[FastAPI]
    P -->|Requests and unit prices| A
    A -->|Readiness check| D[(PostgreSQL)]
```

The observation CLI checks workload identity and sample coverage before reporting resource usage and application performance. Raw observations stay on the developer's machine. The [sample results](BENCHMARK.md) explain what the measurements show.

The API compares OpenCost's allocation with a request-based estimate for the same workload and time period. It uses synthetic unit prices and reports no billed savings. The API has no direct Kubernetes access and checks database connectivity separately.

[Run the local example](README.md#measure-a-workload)

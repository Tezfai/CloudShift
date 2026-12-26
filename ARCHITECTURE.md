# Architecture overview

CloudShift collects evidence for Kubernetes resource planning. The current release measures a single workload in a disposable local cluster.

```mermaid
flowchart LR
    subgraph Local Kubernetes
        T[Traffic generator] --> W[Invoice service]
        W -->|Request metrics| P[Prometheus]
        K[Kubernetes] -->|Resource settings and usage| P
    end
    P --> C[Observation CLI]
    K -->|Workload identity| C
    C --> R[Local JSON report]
    A[FastAPI] -->|Readiness check| D[(PostgreSQL)]
```

The observation CLI checks workload identity and sample coverage before reporting resource usage and application performance. Raw observations stay on the developer's machine. The [sample results](BENCHMARK.md) explain what the measurements show.

The API runs independently and checks database connectivity. It has no Kubernetes access. The current workflow makes no changes to production workloads.

The next goal is to connect these measurements to cost estimates and human review. A reduction in requested resources alone cannot establish a reduction in a cloud bill.

[Run the local example](README.md#measure-a-workload)

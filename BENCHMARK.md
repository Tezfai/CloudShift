# Workload measurements

## Prometheus smoke test

Run `uv run --locked python -m scripts.observe smoke` with the [local prerequisites](README.md#measure-a-workload). A Kubernetes Job sends 480 requests over one minute to a single [invoice replica](infra/workloads/invoice.yaml). Each response must total 86,401,085 synthetic cents for 4,096 invoice lines.

The following local Docker and kind run ended at 01:37:32 UTC on 26 December 2026. Prometheus scraped every five seconds. The report uses the last 40 seconds of traffic.

| Metric | Observed | Request | Limit |
| --- | ---: | ---: | ---: |
| Mean CPU | 13.42 millicores | 500 millicores | 1 core |
| Mean working set | 14.03 MiB | 256 MiB | 512 MiB |

| Application metric | Observed |
| --- | ---: |
| Throughput | 8.00 requests/s |
| Handler latency p50 / p95 / p99 | 0.75 / 2.71 / 4.38 ms |
| Handler error rate | 0% |
| Throttled CPU periods | 0% |
| Container restarts / out-of-memory events | 0 / 0 |

Latency quantiles estimate processing and serialization time from histogram buckets. They exclude client and network time. Health and metrics requests are excluded from the application counters.

Each local report includes the observation window, workload identifiers, PromQL expressions, units, coverage and any validation issues. The collector rejects stale or incomplete samples and changes in workload identity. Reports are stored under `.local/observations/`.

The generator shares the worker with the service. A short, steady load cannot establish peak demand, safe resource reductions or savings. No candidate change or billing comparison was tested.

## Phase 2 development fixture

The [earlier connectivity checks](benchmarks/results/phase-2-smoke.json) used the original uninstrumented image and captured individual kubelet samples. These exercise the Service and cluster lifecycle. They are unsuitable for comparing performance with the measurement window above.

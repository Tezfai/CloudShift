# Workload measurements

## Request planning on the invoice fixture

The [planning check](README.md#review-a-request-change) completed 1,120 synthetic requests. The measured window ran from 20:34 to 20:36 UTC on 26 December 2026. One local invoice replica handled 8.00 requests/s with 1.49 ms p95 handler latency, zero errors and no restarts. The planner used 23 CPU intervals and 24 memory samples.

| Resource | Observed peak | Current request | Proposed request |
| --- | ---: | ---: | ---: |
| CPU | 44.97m | 500m | 250m |
| Memory working set | 14.37 MiB | 256 MiB | 128 MiB |

The stable profile capped each reduction at 50%. At one replica and the synthetic rates below, the hourly request estimate fell from $0.01650 to $0.00825 in the model. Both analyses returned the same proposal. Only the existing workload ran. The test provides no candidate performance, node consolidation or billing result.

A separate [admission check](README.md#check-a-proposal-before-approval) used a fresh baseline from 01:54 to 01:56 UTC on 27 December 2026. Peaks were 38.94m CPU and 14.67 MiB of memory. Throughput was 8.00 requests/s with 0.98 ms p95 handler latency and zero errors. The same reduction cap determined both requests. Replay reproduced the proposal, and both Kubernetes dry runs passed. No approval was issued.

## Modeled allocation

The [cost check](README.md#check-workload-cost) uses one invoice replica on kind. The local rate card `kind-usd-v1` prices one requested CPU core at $0.031 per hour and one GiB of requested memory at $0.004 per hour. Both prices are synthetic.

| Resource | Request | Hourly estimate | OpenCost over two minutes |
| --- | ---: | ---: | ---: |
| CPU | 0.5 core | $0.01550 | $0.00052 |
| Memory | 256 MiB | $0.00100 | $0.00003 |
| Total | | $0.01650 | $0.00055 |

In a fresh local cluster from 09:45 to 09:47 UTC on 26 December 2026, OpenCost's reported total matched the independent two-minute request estimate. Each of the eight validation queries had 24 samples. Individual components are rounded. The comparison excludes idle costs. [Allocation can exceed the request estimate](https://opencost.io/docs/specification/) when usage rises above requests. Neither node capacity reductions nor changes in an actual bill were tested.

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

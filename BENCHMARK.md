# Workload measurements

## Phase 2 development fixture

The [invoice service](benchmarks/workloads/invoice/invoice.py) calculates a fixed batch of 4,096 synthetic lines per `GET /invoice`. It applies a 10% discount to lines with at least six units, rounding down to whole cents per line. The expected total is 86,401,085 cents. The [baseline Deployment](infra/workloads/invoice.yaml) deliberately requests 500m CPU and 256 MiB of memory for one replica, with limits of one core and 512 MiB.

Run `python scripts/cluster.py smoke` from the repository root. [The recorded observations](benchmarks/results/phase-2-smoke.json) include timestamps, input digests, cluster and pod identifiers, resource settings, the HTTP result and one kubelet reading per check.

| Check | CPU in millicores | Working set in MiB | Container restarts |
| --- | ---: | ---: | ---: |
| Initial successful deployment | 0.112 | 11.00 | 0 |
| Independent check of the same pod | 0.390 | 10.50 | 0 |
| Fresh cluster after teardown | 0.097 | 11.01 | 0 |

Each reading is a snapshot of the invoice container during a light smoke check. CPU is reported in nanocores divided by 1,000,000, and memory in bytes divided by 1,048,576. The values cannot establish peak consumption, safe headroom, SLO compliance or savings. The first two reports predate explicit teardown, so their `removed` flags are false. The final report was written after automatic teardown.

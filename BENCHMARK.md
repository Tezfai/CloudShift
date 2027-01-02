# Workload measurements

## Synthetic development cases

The [offline benchmark](README.md#benchmark-the-planner-offline) runs the planner on [40 synthetic observations](benchmarks/development/observations.csv) across nine workload classes. After predictions, the scorer reads a [separate reference](benchmarks/development/reference.csv) fixed before scoring. A match must reduce a request without increasing the other, meet both next-window demand floors, fit a hypothetical placement slot and respect any explicit hold.

| Development measure | Deterministic planner | 95% interval |
| --- | ---: | ---: |
| Proposals meeting the reference | 12 of 25 (48%) | 30.0–66.5% |
| Reference opportunities found | 12 of 24 (50%) | 31.4–68.6% |
| Correct holds when no reduction fit | 14 of 16 (87.5%) | 64.0–96.5% |

Thirteen proposals fell below a reference minimum. Ten missed CPU, six missed memory and three missed both. The 12 matches account for $0.0876525 per hour of potential reduction across a $0.7444 per hour modeled baseline for all 40 cases (11.77%). Holds and misses earn zero credit. These figures describe hand-built scenarios. The [Wilson intervals](https://www.itl.nist.gov/div898/handbook/prc/section2/prc241.htm) are descriptive and cannot establish performance on a wider population.

There were no deployments, candidate SLO measurements, node reductions or bill comparisons in this exercise. The [held-out evaluation](#held-out-evaluation) is reported separately.

### VPA replay

The [replay command](README.md#compare-vpa-and-advisory-reviews) used the [upstream VPA 1.8.1 recommender](https://pkg.go.dev/k8s.io/autoscaler/vertical-pod-autoscaler@v1.8.1/pkg/recommender/logic) with its defaults and update mode Off. Four local passes returned identical CPU and memory targets for all 40 inputs. Each separate in-memory workload had two minutes of synthetic history, with 23 CPU intervals and 24 memory readings. No cluster controller ran.

| Method | Reductions | Within reference | Opportunities found | Matched modeled potential |
| --- | ---: | ---: | ---: | ---: |
| Deterministic planner | 25 | 12/25 | 12/24 | 11.77% |
| VPA Off | 27 | 1/27 | 1/24 | 0.06% |

VPA recommended higher memory on 13 cases. Each was excluded from reductions without altering its target. Of the 27 remaining pairs, 25 fell below the CPU minimum. The one match was a case the planner withheld. VPA and the planner proposed reductions together on 20 cases. Nine planner proposals and zero VPA targets met the reference in that subset.

These hand-built bounds include identity, freshness and autoscaling checks unavailable to the utilization estimator. Short, independent histories also limit what VPA can learn. The scores describe this reduction task only.

### Live AI reviews

On 2 January 2027 UTC, the [paired comparison](README.md#compare-vpa-and-advisory-reviews) sent eight anonymized facts for each of 25 planner proposals to `gpt-5.4-mini-2026-03-17`. The workflows alternated which ran first. Both preserved the other 15 holds and could only retain a proposal with conditional support.

| Workflow | Valid reviews | Insufficient evidence | Unavailable | Model calls | Median time per review | Estimated cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Single agent | 19/25 | 19 | 6 | 35 | 1.74 s | $0.05916 |
| Multi-agent | 25/25 | 25 | 0 | 75 | 3.50 s | $0.06396 |

**Neither workflow retained a reduction.** Both missed all 24 reference opportunities, so recall was 0% and precision was undefined. All 44 valid reviews flagged the two-minute window and requested repeated measurements. Six single-agent reviews failed output validation twice. They count as unavailable and earn no credit for withholding a change.

The multi-agent workflow returned six more valid reviews but took about twice as long per review at the median. The two workflows agreed on all 19 proposals with valid results from both. This sample shows better completion for the multi-agent workflow and no improvement in finding cuts. The total estimated model cost was $0.12312. No candidate workload ran.

### Seven-day sensitivity study

On 2 January 2027 UTC the [follow-up study](README.md#test-a-longer-review-window) added 10,080 simulated minutes per proposal. The same model received summaries of daily cycles, bursts, time above each proposed request and simulated latency. The original two-minute observation supplied the parameters. These histories provide no independent measurements. All 15 planner holds stayed in place.

| Workflow | Conditional | Insufficient | Opposed | Unavailable | Within reference |
| --- | ---: | ---: | ---: | ---: | ---: |
| Single agent | 0 | 10 | 0 | 15 | 0 of 0 |
| Multi-agent | 0 | 19 | 5 | 1 | 0 of 0 |
| Without Risk Analyst | 9 | 11 | 5 | 0 | 2 of 9 |

**The full workflow still retained no reductions.** The Risk Analyst identified blockers in all 24 completed reviews. The single agent offered conditional support despite reporting blockers on 33 attempts. Fifteen reviews failed this check twice. For both workflows precision remains undefined and recall was 0 of 24.

Omitting the Risk Analyst retained seven cuts outside the reference and two matches. Precision was 22.2% (95% Wilson interval 6.3–54.7%) and recall was 8.3% (2.3–25.8%). The two matches represent 1.80% of modeled baseline cost. Six of the 15 proposals that stayed within both requests throughout the simulated week still missed the reference. Synthetic headroom alone is a poor reason to accept a change.

The 74 saved receipts cover 167 model calls at an estimated $0.18721. One multi-agent review stopped before its usage was recorded. The runner skipped that slot permanently and retained its $0.05 reservation, bringing the upper estimate to $0.23721. No candidate ran. The findings support keeping the planner deterministic and AI advice optional.

## Held-out evaluation

On 2 January 2027 UTC the [evaluation runner](README.md#reproduce-the-policy-and-held-out-comparisons) scored 20 separately generated cases across nine classes. It froze the observations, prospective demand and placement bounds, budgets and implementation before prediction. Ten cases had a feasible reduction. The reference measures agreement with a synthetic scenario. It cannot establish service safety.

| Method | Reductions | Within bounds | Outside bounds | Opportunities found | Modeled potential |
| --- | ---: | ---: | ---: | ---: | ---: |
| Planner | 15 | 8 | 7 | 8/10 | 9.71% |
| VPA Off | 12 | 0 | 12 | 0/10 | 0% |
| Single agent | 15 | 8 | 7 | 8/10 | 9.71% |
| Multi-agent | 0 | 0 | 0 | 0/10 | 0% |
| Without Risk Analyst | 0 | 0 | 0 | 0/10 | 0% |
| Without OPA, offline | 0 | 0 | 0 | 0/10 | 0% |

**The planner and single agent tied.** Both reached 53.3% precision (95% Wilson interval 30.1–75.2%) and 80% recall (49.0–94.3%). Five proposals missed the CPU floor and four missed memory, including two that missed both. The eight matches account for $0.0383425/hour of modeled potential across a $0.394775/hour baseline. Every proposed VPA reduction missed the CPU floor. Eight other VPA targets increased memory, including one that also increased CPU.

The planner and VPA used two-minute observations. The AI workflows also saw the same week of simulated history derived from each anchor. All five planner holds were preserved. All 45 live reviews with the constrained response schema validated on the first attempt. None paired a blocker with conditional support. The single agent conditionally supported all 15 proposals. Both multi-agent variants found the evidence insufficient on all 15. Zero proposals leave precision undefined. This split gives no reason to require AI review to select reductions.

The 90 generations used 90,720 input and 9,011 output tokens at an estimated $0.10859. Median review times were 1.59 seconds for single, 3.43 for full multi-agent and 2.36 without the Risk Analyst. The policy comparison reused the full votes. No candidate ran. Service performance, feasible infrastructure reductions and billed savings remain unmeasured.

### Offline policy comparison

OPA allowed all 25 development and 15 held-out clean request previews. It denied all 160 deliberately altered controls covering image, namespace, service-account and replica changes. Controls were separate from the 60 scenarios. Omitting OPA offline changed zero full multi-agent decisions because that workflow had already withheld every candidate. This result cannot demonstrate that policy enforcement is unnecessary. The live gate remains mandatory.

## Controlled comparison

Optional AI reviews use the planning window available before an experiment. They cannot change the historical verdict. The synthetic held-out cases contributed no workload measurements.

Explore these ten trials in the [read-only dashboard](README.md#review-saved-experiments) or inspect the [de-identified summary](benchmarks/results/phase-9-invoice.json). The public summary omits the private records needed for a full replay. The dashboard’s synthetic memory spike is a separate policy example and contributes no measurements here.

**Inconclusive. Keep the current requests.** In the latest completed comparison, Linux k6 ran on the local kind network from 10:48 to 12:23 UTC on 28 December 2026. Both baseline stability checks and the p99 regression check passed. The upper bound for p95 exceeded the 15% limit by 0.81 percentage points.

| Five trials per setting | Baseline | Candidate |
| --- | ---: | ---: |
| CPU and memory requests | 500m, 256 MiB | 250m, 128 MiB |
| Correct measured responses | 12,000 | 12,000 |
| Median trial p95 | 2.86 ms | 3.16 ms |
| Median trial p99 | 4.36 ms | 4.45 ms |
| Modeled allocation over 25 measured minutes | $0.00690 | $0.00345 |

| Client latency | Baseline variation | Mean paired change | 95% interval for the mean change |
| --- | ---: | ---: | ---: |
| p95 | 5.59% | +3.32% | −9.18% to +15.81% |
| p99 | 4.89% | +2.05% | −8.61% to +12.71% |

All five candidate trials met the absolute service limits. Paired p95 changes ranged from −11.43% to +13.93%. The interval reflects uncertainty about the mean across five pairs. It includes both zero and changes above the permitted regression.

All 610 Windows readings were present. Peak five-second CPU utilization was 25.13% and peak physical memory use was 92.23%. A separate baseline smoke test earlier that day completed 960 measured responses but reached 96.33% RAM and was invalidated. No smoke samples entered the comparison.

There were no errors, drops, restarts, OOM events, scheduling failures or observed throttling. The 50% allocation difference uses synthetic rates and includes OpenCost rounding. Node consolidation and billed savings remain unmeasured.

Three subsequent v5 attempts stopped early on request timing, Windows memory pressure and incomplete allocation evidence, respectively. None yielded five valid pairs. Their samples are excluded from the completed comparisons.

### Earlier comparisons

From 04:32 to 06:07 UTC on 28 December 2026 the first Linux bridge comparison recorded median baseline and candidate p95 of 1.84 and 1.97 ms, and p99 of 2.46 and 2.45 ms. Baseline variation was 9.11% and 9.74% respectively. Mean paired changes were +7.25% for p95 (−14.04% to +28.55%) and +13.66% for p99 (−32.18% to +59.51%). The fifth pair recorded candidate p99 of 3.73 ms against 2.08 ms. The result was inconclusive.

On 27–28 December 2026 UTC, the original ten trials used a host loopback port on the kind worker. Median baseline and candidate p95 were 6.19 and 6.52 ms. Their median p99 values were 10.90 and 12.12 ms. The paired 95% intervals spanned −40.17% to +75.00% for p95 and −48.01% to +154.36% for p99. Baseline p99 variation reached 41.32%. The first pair measured 55.87 ms on the candidate versus 19.01 ms on the baseline. That comparison remains inconclusive. All three comparisons were analyzed separately.

### Protocol

**Version 6 has one [baseline diagnostic](#baseline-smoke-results).** The completed comparisons used five adjacent pairs and a lighter, steady workload. Their results remain separate. In the last completed comparison, 390 of 590 CPU counter differences were zero under sustained traffic. The reduction cap determined both request values. The latency intervals came from independent client measurements.

The [invoice harness](README.md#test-the-experiment-harness) now uses the same Linux k6 client path on both host types. Each minute contains 20 seconds at 4 requests/s, 20 seconds at 16/s and another 20 seconds at 4/s. Burst requests arrive in pairs that compete for one handler. Each request processes 32,768 lines. This exercises application queueing. It does not establish performance under node-wide CPU contention or representative production demand.

Each comparison arm uses a fresh pod, two minutes of warm-up, five minutes of measurement and one minute of cooldown. The runner validates every payload and dispatch offset, including both requests in a burst pair. Dispatch must occur in the first 62.5 ms of its scheduled tick. Warm-up and measured requests must finish in their own windows. A successful request needs a positive duration consistent with the recorded dispatch and completion, allowing one millisecond for timestamp precision. The absolute latency limits apply to steady and burst requests separately and to all requests together. Regression intervals use whole-arm client percentiles.

Prometheus usage and OpenCost allocation must cover the same pod and window. CPU rates use elapsed time between distinct cAdvisor updates, checked against five-second scrapes and invoice process CPU time. Missing or inconsistent data blocks sizing. Windows and native Linux hosts record CPU and RAM every five seconds, including both endpoints. Missing readings, CPU at or above 90%, RAM at or above 95%, dropped iterations or changed workload identity invalidate a comparison.

[Calibration](README.md#check-baseline-stability) pairs ten fresh baseline pods without reuse. Using the larger sample standard deviation of the paired p95 and p99 percentage changes, the runner picks the smallest count from 5 to 12 pairs with estimated 95% interval half-width at most 7.5 percentage points. If no count fits, memory reserve is insufficient or either baseline coefficient of variation exceeds 15%, comparison is blocked. The count is fixed before approval. This planning estimate cannot guarantee precision on fresh pods.

The following limits are provisional for the local invoice example. They are independent of any production SLO.

| Check | Requirement |
| --- | --- |
| Measured traffic | 2,400 correct responses per trial, zero errors |
| Client latency | p95 at most 50 ms and p99 at most 100 ms |
| Workload health | At most 5% throttled periods, zero OOMs, restarts or scheduling failures |
| Modeled allocation | Lower total CPU and memory allocation across equal measured durations |
| Regression | Upper end of each paired 95% interval at most 15% for p95 and p99 |

For each pair the harness computes the percentage change from its baseline quantile. It reports the mean, median, sample standard deviation and a [two-sided Student t interval](https://www.itl.nist.gov/div898/handbook/eda/section3/eda352.htm) with one degree of freedom fewer than the number of pairs. This small-sample estimate assumes independent, approximately normal paired changes. It cannot establish fleet-wide behavior. A noisy baseline (coefficient of variation above 15%) or an interval straddling the tolerance prevents acceptance. A clear regression or hard candidate violation rejects the proposal. Missing or incomparable data is invalid. A baseline smoke run alone produces no savings verdict.

### Baseline stability on the kind network

In a [separate calibration](README.md#check-baseline-stability) on 28 December 2026 UTC, Linux k6 sent requests directly to the kind worker over Docker's bridge. Five fresh baseline pods used the same requests, rate, timings and health checks as the comparison. All 12,000 measured invoices were correct with no drops.

| Client metric | Five baseline percentiles, in order (ms) | Coefficient of variation | Limit |
| --- | --- | ---: | ---: |
| p95 | 1.733, 1.603, 1.518, 1.645, 1.584 | 4.92% | 15% |
| p99 | 2.314, 2.225, 2.130, 2.307, 2.049 | 5.19% | 15% |

**The baseline passed the stability check.** This calibration preceded the controlled comparison on the same path. Its samples were kept separate. The results cannot isolate the cause of the earlier variation.

### Baseline smoke results

**29 December 2026, 23:39–23:41 UTC.** The v6 Windows diagnostic measured one unchanged invoice pod at 500m CPU and 256 MiB. All 480 warm-up and 960 measured requests completed. No drops, errors, restarts or throttling were observed.

| Traffic | Measured requests | Client p95 | Client p99 |
| --- | ---: | ---: | ---: |
| Steady | 320 | 7.04 ms | 10.27 ms |
| Burst | 640 | 12.02 ms | 14.95 ms |
| Overall | 960 | 11.27 ms | 14.52 ms |

The service averaged 48.18m CPU and peaked at 15.39 MiB of working memory. There were seven distinct counter updates across 24 scrapes. OpenCost matched the pod and window at a modeled $0.00055. **Inconclusive for readiness.** All 25 Windows samples exceeded the 90% RAM reserve, with a peak of 93.66%. None reached the 95% invalidation threshold. Offline replay reproduced the result. This single baseline establishes neither long-run stability nor savings.

#### Earlier smoke tests

On 27 December 2026, k6 v2.4.0 measured the unchanged invoice workload on two fresh kind clusters. Each run made 240 warm-up requests and 960 measured requests at 8/s, with zero drops or errors. Both two-minute OpenCost allocations were $0.00055 at the synthetic rates below.

| UTC window | Client path | p95 | p99 | Baseline verdict |
| --- | --- | ---: | ---: | --- |
| 07:31–07:33 | kubectl port forward | 66.34 ms | 143.35 ms | Failed both latency limits |
| 21:54–21:56 | Worker loopback mapping | 8.95 ms | 35.98 ms | Passed |

Both verdicts reproduced offline. These separate runs used different network paths and cannot establish a workload speedup or support a savings estimate.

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

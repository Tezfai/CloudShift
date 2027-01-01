export type Arm = "baseline" | "candidate";
export type Screen = "Experiments" | "Overview" | "Workloads" | "Activity";
export type View =
  | "history"
  | "diff"
  | "cost"
  | "help"
  | "rules"
  | "demo"
  | "samples"
  | "trial"
  | "replay";
export type Metric = "p95" | "p99";
export interface Interval {
  lower95_pct: number;
  upper95_pct: number;
  mean_pct: number;
  sd_pct: number;
  pairs: number;
}
interface Requests {
  cpu_millicores: number;
  memory_bytes: number;
}
interface ArmStats {
  count: number;
  p95: number;
  p99: number;
  cpu_m: number | null;
  memory_mib: number | null;
  rps: number;
  errors: number;
  requests: number;
  allocation: string;
  restarts: number;
}
export interface Trial {
  ordinal: number;
  arm: Arm;
  start: string;
  end: string;
  requests: number;
  errors: number;
  dropped: number;
  restarts: number;
  oom: number | null;
  throttle: number | null;
  allocation: string;
  cpu_m: number | null;
  memory_mib: number | null;
  p50: number;
  p95: number;
  p99: number;
  rps: number;
  host_peak: number | null;
  host_cpu: number | null;
  vm_peak: number;
  steady_p95: number | null;
  steady_p99: number | null;
  burst_p95: number | null;
  burst_p99: number | null;
  issues: string[];
}
export interface Trace {
  start: string;
  end: string;
  cpu_m: number[];
  memory_mib: number[];
  cpu_p95: number;
  cpu_p99: number;
  memory_p99: number;
  memory_peak: number;
  scrapes: number;
  source_updates: number | null;
  allocation: string;
  cpu_limit_m: number;
  memory_limit_mib: number;
  restarts: number;
  oom: number;
  coverage: number;
}
interface PlanningFact {
  ref: string;
  observation: string;
}
export interface AgentAnalysis {
  at: string;
  variant: "single" | "multi";
  model: string;
  estimated_usd: string;
  steps: {
    role: string;
    attempt: number;
    elapsed_ms: number;
    input_tokens: number;
    output_tokens: number;
    input_digest: string;
    output_digest: string | null;
    status: string;
  }[];
  facts: { facts: PlanningFact[] };
  findings: {
    evidence: {
      classification: string;
      evidence_refs: string[];
      recommended_focus: string;
      uncertainties: string[];
      confidence: number;
    };
    risk: {
      risk_level: string;
      risk_factors: string[];
      required_checks: string[];
      blockers: string[];
    };
    review: {
      support: string;
      concerns: string[];
      required_validation: string[];
      evidence_refs: string[];
    };
  };
}
interface Audit {
  planning_facts?: PlanningFact[];
  analyses?: AgentAnalysis[];
  reviewed: string;
  issued: string;
  approved: string;
  expires: string;
  reviewer_alias: string | null;
  evidence: string | null;
  policy: string | null;
  preview: string | null;
  review: string | null;
  resource_version: string | null;
}
export interface Report {
  id: string;
  cluster: string | null;
  protocol: string;
  version: string;
  mode: "controlled" | "smoke" | "calibration";
  status:
    | "accepted"
    | "rejected"
    | "invalid"
    | "inconclusive"
    | "calibrated"
    | "smoke";
  reasons: string[];
  start: string;
  end: string;
  client: string;
  warmup: number;
  duration: number;
  cooldown: number;
  target_rps: number;
  p95_limit: number;
  p99_limit: number;
  throttle_limit: number;
  host_memory_limit: number;
  tolerance: number;
  cv_limit: number;
  current: Requests;
  proposed: Requests | null;
  diff: string | null;
  profile: string | null;
  policy: {
    version: string;
    cpu_percentile: number;
    cpu_headroom_pct: number;
    memory_percentile: number;
    memory_headroom_pct: number;
    peak_memory_margin_pct: number;
    max_reduction_pct: number;
  } | null;
  replicas: number;
  hpas: number | null;
  pdbs: number | null;
  trace: Trace | null;
  audit: Audit | null;
  rates: { version: string; per_core_hour: string; per_gib_hour: string };
  hourly: string;
  proposed_hourly: string | null;
  reduction: string | null;
  p95_interval: Interval | null;
  p99_interval: Interval | null;
  variability: Partial<Record<Metric, number>>;
  baseline: ArmStats | null;
  candidate: ArmStats | null;
  measurements: Trial[];
  readiness:
    [{ peak_memory_fraction: number }, { peak_memory_fraction: number }] | null;
}
export interface Archive {
  reports: Report[];
  sample: boolean;
  incomplete: number;
  unverifiable: number;
  rejected_example: {
    samples: number[];
    current_mib: number;
    proposed_mib: number;
    minimum_mib: number;
    peak_margin: number;
    reduction_pct: string;
    binding: string;
    rejected: boolean;
  };
}
export type Open = (view: View, trial?: Trial) => void;
export const mib = (value: number) => value / 1048576;
export const n = (value: number | null | undefined, digits = 2, suffix = "") =>
  value == null ? "—" : value.toFixed(digits) + suffix;
export const pct = (value: number | null) =>
  value == null ? "—" : n(100 * value, 2, "%");
export const signed = (v: number) => (v > 0 ? "+" : "") + n(v, 2, "%");
export const qty = (x: number) => x.toLocaleString("en-US");
export const date = (value: string) =>
  new Date(value).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
export const time = (value: string, seconds = false) =>
  new Date(value).toISOString().slice(11, seconds ? 19 : 16);
export const text = (s: string) => s.replaceAll("_", " ");
export const mode = {
  controlled: "Comparison",
  smoke: "Baseline smoke",
  calibration: "Calibration",
};
export const status = {
  inconclusive: "Inconclusive",
  accepted: "Validated",
  invalid: "Invalid",
  rejected: "Rejected",
  smoke: "Smoke passed",
  calibrated: "Calibrated",
};
export const armName = { baseline: "Baseline", candidate: "Candidate" };
export function reason(r: Report) {
  const map: Record<string, string> = {
    insufficient_host_reserve:
      "Host memory left too little room for a longer run.",
    windows_host_pressure:
      "Windows CPU or memory reached the saturation limit.",
    linux_host_pressure: "Linux CPU or memory reached the saturation limit.",
    unhealthy_baseline:
      "The baseline failed a required health or performance check.",
    baseline_only: "Only the unchanged workload was measured.",
    p95_noisy_baseline: "Baseline p95 varied too much across trials.",
    p99_noisy_baseline: "Baseline p99 varied too much across trials.",
    all_gates_passed:
      "The comparison passed. Export still requires separate approval.",
  };
  for (const key of ["p95", "p99"] as const) {
    const interval = r[key === "p95" ? "p95_interval" : "p99_interval"];
    if (interval) {
      map[key + "_uncertain"] =
        key +
        " regression could reach " +
        signed(interval.upper95_pct) +
        ", above the " +
        r.tolerance +
        "% limit.";
      map[key + "_regression"] =
        key + " regression exceeded the " + r.tolerance + "% limit.";
    }
  }
  return r.reasons.map((code) => map[code] ?? text(code)).join(" ");
}
export function defaultReport(data: Archive) {
  return (
    data.reports.find((r) => r.mode === "controlled" && r.p95_interval) ??
    data.reports[0]
  );
}
export const requests = (r: Report) =>
  r.measurements.reduce((sum, t) => sum + t.requests, 0);
export const errors = (r: Report) =>
  r.measurements.reduce((sum, t) => sum + t.errors, 0);
export const dropped = (r: Report) =>
  r.measurements.reduce((sum, t) => sum + t.dropped, 0);
export function exportResults(report: Report, rows: Trial[]) {
  const cols = [
    "ordinal",
    "arm",
    "start",
    "end",
    "requests",
    "errors",
    "dropped",
    "p50",
    "p95",
    "p99",
    "rps",
    "cpu_m",
    "memory_mib",
    "restarts",
    "oom",
    "throttle",
    "allocation",
    "host_peak",
  ] as const;
  const header =
    "trial,arm,start_utc,end_utc,requests,errors,dropped,p50_ms,p95_ms,p99_ms,requests_per_second,cpu_mean_m,memory_peak_mib,restarts,oom,throttle_fraction,modeled_allocation_usd,host_memory_peak_fraction";
  const csv = [
    header,
    ...rows.map((row) => cols.map((k) => row[k] ?? "").join(",")),
  ].join("\r\n");
  const link = document.createElement("a");
  link.href = URL.createObjectURL(
    new Blob([csv], { type: "text/csv;charset=utf-8" }),
  );
  link.download = "invoice-" + report.id.slice(0, 10) + ".dashboard.csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
}

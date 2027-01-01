import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  ArrowRight,
  Check,
  ChevronRight,
  Copy,
  FileCheck2,
  FlaskConical,
  Info,
  LockKeyhole,
  Search,
  ShieldAlert,
  X,
} from "lucide-react";
import { Plot } from "./chart";
import { List } from "./evidence";
import {
  armName,
  date,
  mib,
  mode,
  n,
  pct,
  qty,
  reason,
  signed,
  text,
  time,
  type Archive,
  type Open,
  type Report,
  type Screen,
  type Trial,
  type View,
} from "./model";
import { Badge, Outcome } from "./validation";

type Props = {
  view: View;
  close: () => void;
  open: Open;
  trial?: Trial;
  data: Archive;
  r?: Report;
  choose: (r: Report) => void;
  go: (s: Screen) => void;
};
const titles: Record<View, string> = {
  history: "Run history",
  diff: "Manifest diff",
  cost: "Modeled allocation",
  help: "About this workspace",
  rules: "Validation criteria",
  demo: "Safety demo",
  samples: "Observation samples",
  trial: "Trial details",
  replay: "Run details",
};
export function Drawer(props: Props) {
  const { view, r, data, open, trial, close } = props;
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      ref={ref}
      onCancel={close}
      aria-labelledby="drawer-name"
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div className="drawer">
        <div className="drawer-head">
          <h2 id="drawer-name">{titles[view]}</h2>
          <button
            aria-label="Close panel"
            className="icon-button"
            onClick={close}
          >
            <X />
          </button>
        </div>
        <div className="drawer-body">
          {view === "history" && <HistoryPanel {...props} />}
          {view === "help" && (
            <>
              <div className="info-box">
                <LockKeyhole />
                Read-only · {data.sample ? "Public example" : "Local archive"}
              </div>
              <p>
                CloudShift tests changes to Kubernetes resource requests. This
                viewer cannot approve, deploy or export a patch.
              </p>
              <h3>What you’re seeing</h3>
              <p>
                {data.sample
                  ? "This is a de-identified example from a recorded comparison. It contains no local review IDs."
                  : "The server checks each saved verdict against the measurements when it starts. Replay checks consistency. It cannot authenticate the original records. Restart the server to load new results."}
              </p>
              <List
                items={[
                  [
                    data.sample ? "Public reports" : "Replayed verdicts",
                    data.reports.length,
                  ],
                  ["No final verdict", data.incomplete],
                  ["Verification failed", data.unverifiable],
                ]}
              />
              <p>
                CPU is in millicores. Latency percentiles come from the client.
                Modeled cost uses local synthetic rates. Real savings require
                separate billing evidence.
              </p>
              <button className="button" onClick={() => open("demo")}>
                <ShieldAlert />
                Explore the safety demo
                <ArrowRight />
              </button>
            </>
          )}
          {view === "demo" && <Demo data={data} />}
          {r && (
            <>
              {view === "diff" && r.diff && (
                <>
                  <p>
                    Deployment <b>invoice</b> · CPU and memory requests only
                  </p>
                  <div className="codeframe">
                    <div className="code-cap">
                      containers[name=invoice].resources.requests
                    </div>
                    <pre>
                      {r.diff
                        .split("\n")
                        .slice(1)
                        .map((line) => (
                          <span
                            key={line}
                            className={
                              line.startsWith("+") ? "added" : "removed"
                            }
                          >
                            {line}
                          </span>
                        ))}
                    </pre>
                  </div>
                  <p>
                    Container limits, replica count and image stay unchanged.
                  </p>
                  <h3>Review record</h3>
                  {r.audit && (
                    <List
                      items={[
                        ["Experiment approval", "Consumed once"],
                        [
                          "Reviewer",
                          r.audit.reviewer_alias
                            ? "Alias " + r.audit.reviewer_alias
                            : "Identity withheld",
                        ],
                        [
                          "Approved",
                          date(r.audit.approved) +
                            " · " +
                            time(r.audit.approved, true) +
                            " UTC",
                        ],
                        ["Patch export", "No permission recorded"],
                      ]}
                    />
                  )}
                  <Outcome r={r} />
                  <button
                    className="button"
                    onClick={() => props.go("Activity")}
                  >
                    View activity
                    <ArrowRight />
                  </button>
                </>
              )}
              {view === "rules" && <Rules r={r} />}
              {view === "cost" && <Costs r={r} />}
              {view === "samples" && r.trace && (
                <>
                  <p>
                    {time(r.trace.start, true)} – {time(r.trace.end, true)} UTC
                    · {r.trace.scrapes} scrapes
                  </p>
                  <List
                    items={[
                      [
                        "CPU p95 / p99",
                        n(r.trace.cpu_p95, 2, "m") +
                          " / " +
                          n(r.trace.cpu_p99, 2, "m"),
                      ],
                      [
                        "Memory p99 / peak",
                        n(r.trace.memory_p99, 2, " MiB") +
                          " / " +
                          n(r.trace.memory_peak, 2, " MiB"),
                      ],
                      [
                        "Restarts / OOM",
                        r.trace.restarts + " / " + r.trace.oom,
                      ],
                      ["Observation groups", r.trace.coverage],
                      ["Modeled allocation", "$" + r.trace.allocation],
                    ]}
                  />
                  <p>
                    {r.trace.source_updates
                      ? r.trace.source_updates +
                        " distinct CPU updates. Rates use elapsed time between updates."
                      : "Legacy CPU rates use successive scrape differences. A zero can reflect a repeated counter."}{" "}
                    Each column has its own sample index.
                  </p>
                  <table>
                    <thead>
                      <tr>
                        <th>Index</th>
                        <th>CPU rate</th>
                        <th>Working set</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Array.from(
                        {
                          length: Math.max(
                            r.trace.cpu_m.length,
                            r.trace.memory_mib.length,
                          ),
                        },
                        (_, i) => (
                          <tr key={i}>
                            <td>{i + 1}</td>
                            <td>{n(r.trace!.cpu_m[i], 3, "m")}</td>
                            <td>{n(r.trace!.memory_mib[i], 3, " MiB")}</td>
                          </tr>
                        ),
                      )}
                    </tbody>
                  </table>
                </>
              )}
              {view === "trial" && trial && <TrialPanel r={r} t={trial} />}
              {view === "replay" && <Replay r={r} />}
            </>
          )}
        </div>
      </div>
    </dialog>
  );
}

function HistoryPanel({ data, r, choose, open }: Props) {
  const [filter, setFilter] = useState("");
  const [kind, setKind] = useState("all");
  const shown = data.reports.filter(
    (x) =>
      (kind === "all" || x.mode === kind) &&
      [x.id, x.protocol, x.status, x.cluster, date(x.start), mode[x.mode]]
        .join(" ")
        .toLowerCase()
        .includes(filter.toLowerCase().trim()),
  );
  return (
    <>
      <div className="history-tools">
        <label className="search">
          <Search />
          <input
            aria-label="Search runs"
            placeholder="Find a run, date or status"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </label>
        <select
          className="filter"
          aria-label="Run type"
          value={kind}
          onChange={(e) => setKind(e.target.value)}
        >
          <option value="all">All types</option>
          <option value="controlled">Comparison</option>
          <option value="smoke">Smoke</option>
          <option value="calibration">Calibration</option>
        </select>
      </div>
      <p className="minor">
        {data.sample
          ? "Public example"
          : data.reports.length +
            " replayed · " +
            data.incomplete +
            " unfinished · " +
            data.unverifiable +
            " unverifiable"}
      </p>
      <div className="history-list">
        {shown.map((x) => (
          <button
            key={x.id}
            className="run-option"
            aria-current={x.id === r?.id ? "true" : undefined}
            onClick={() => choose(x)}
          >
            <span>
              <b>
                {mode[x.mode]} · {x.protocol.split("-").slice(2).join(" ")}
              </b>
              <Badge status={x.status} />
            </span>
            <span>
              {date(x.start)} · {time(x.start)} UTC{" "}
              <code>{x.id.slice(0, 8)}</code>
            </span>
          </button>
        ))}
        {shown.length === 0 && (
          <p>No results match. Try another date or run type.</p>
        )}
      </div>
      <button className="button" onClick={() => open("demo")}>
        <ShieldAlert />
        Unsafe change demo
        <ChevronRight />
      </button>
    </>
  );
}
function Demo({ data }: { data: Archive }) {
  const d = data.rejected_example;
  return (
    <>
      <div className="info-box">
        <FlaskConical />
        Simulated workload · No cluster activity
      </div>
      <h3>Memory spike</h3>
      <p>
        A proposed cut from {d.current_mib} to {d.proposed_mib} MiB reduces the
        memory request by {Number(d.reduction_pct).toFixed(1)}%. A short spike
        changes the decision.
      </p>
      <div className="mini-plot">
        <Plot
          lines={[{ label: "RAM", values: d.samples, color: "var(--purple)" }]}
          unit=" MiB"
          prefix=""
          sampling
        />
      </div>
      <List
        items={[
          ["Peak working set", Math.max(...d.samples) + " MiB"],
          ["Peak margin", d.peak_margin + "%"],
          ["Minimum safe request under policy", d.minimum_mib + " MiB"],
          ["Proposed request", d.proposed_mib + " MiB"],
          ["Validated reduction", "None"],
        ]}
      />
      <div className="outcome red">
        <ShieldAlert size={20} />
        <div>
          <b>{d.rejected ? "Candidate rejected" : "Check the sizing policy"}</b>
          <p>
            The proposed request falls below the {text(d.binding)} guard. No
            deployment was attempted.
          </p>
        </div>
      </div>
      <p>
        The deterministic sizing function evaluated synthetic samples. This
        example contributes no measured trials, failures or savings.
      </p>
    </>
  );
}
function Comparison({ r }: { r: Report }) {
  const { baseline: b, candidate: c, current, proposed } = r;
  if (!b || !c || !proposed) return null;
  function oom(arm: Trial["arm"]) {
    const rows = r.measurements.filter((t) => t.arm === arm);
    return rows.some((t) => t.oom === null)
      ? null
      : rows.reduce((sum, t) => sum + (t.oom ?? 0), 0);
  }
  const rows: [string, number | null, number | null, number][] = [
    ["CPU request (m)", current.cpu_millicores, proposed.cpu_millicores, 0],
    [
      "RAM request (MiB)",
      mib(current.memory_bytes),
      mib(proposed.memory_bytes),
      0,
    ],
    ["Median p95 (ms)", b.p95, c.p95, 2],
    ["Median p99 (ms)", b.p99, c.p99, 2],
    ["Median req/s", b.rps, c.rps, 2],
    ["Peak RAM (MiB)", b.memory_mib, c.memory_mib, 2],
    ["Errors", b.errors, c.errors, 0],
    ["Restarts", b.restarts, c.restarts, 0],
    ["OOM events", oom("baseline"), oom("candidate"), 0],
    ["Modeled USD", Number(b.allocation), Number(c.allocation), 5],
  ];
  return (
    <>
      <h3>Baseline and candidate</h3>
      <div className="scroll-x comparison">
        <table aria-label="Trial comparison">
          <thead>
            <tr>
              <th>Metric</th>
              <th>Baseline</th>
              <th>Candidate</th>
              <th>Change</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([name, before, after, digits]) => {
              const delta =
                before === null || after === null
                  ? null
                  : Number((after - before).toFixed(digits));
              return (
                <tr key={name}>
                  <td>{name}</td>
                  <td>{n(before, digits)}</td>
                  <td>{n(after, digits)}</td>
                  <td>
                    {delta !== null && delta > 0 && "+"}
                    {n(delta, digits)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p>
        Change is candidate minus baseline. Counts and modeled cost cover{" "}
        {b.count} baseline and {c.count} candidate trials. The latency decision
        uses paired percentage changes.
      </p>
    </>
  );
}
function Rules({ r }: { r: Report }) {
  return (
    <>
      <Outcome r={r} />
      <Comparison r={r} />
      {r.p95_interval && r.p99_interval && (
        <>
          <h3>Paired latency change</h3>
          <p>
            Both upper bounds of the 95% confidence intervals must stay at or
            below +{r.tolerance}%. The chart uses adjacent baseline and
            candidate measurements in each pair.
          </p>
          {[r.p95_interval, r.p99_interval].map((interval, i) => (
            <div className="rule" key={i}>
              <b>
                {i === 0 ? "p95" : "p99"} · {interval.pairs} pairs
              </b>
              <List
                items={[
                  ["Paired mean", signed(interval.mean_pct)],
                  [
                    "95% interval",
                    signed(interval.lower95_pct) +
                      " to " +
                      signed(interval.upper95_pct),
                  ],
                  [
                    "Baseline variation",
                    n(i === 0 ? r.variability.p95 : r.variability.p99, 2, "%"),
                  ],
                ]}
              />
            </div>
          ))}
          <p>
            Baseline variation must stay at or below {r.cv_limit}%. A confidence
            interval crossing the limit leaves the change unproven.
          </p>
        </>
      )}
      <h3>Per-trial limits</h3>
      <List
        items={[
          ["p95 / p99", r.p95_limit + " ms / " + r.p99_limit + " ms"],
          ["Minimum throughput", r.target_rps + " req/s"],
          ["Errors / drops", "0 / 0"],
          ["OOM / restarts", "0 / 0"],
          ["Max throttled periods", r.throttle_limit + "%"],
          ...(r.measurements.some((row) => row.host_peak !== null)
            ? [
                ["Host RAM peak", "Below " + pct(r.host_memory_limit)] as [
                  string,
                  string,
                ],
              ]
            : []),
        ]}
      />
      {r.readiness && (
        <>
          <h3>Readiness</h3>
          <List
            items={[
              ["Before setup", pct(r.readiness[0].peak_memory_fraction)],
              ["After setup", pct(r.readiness[1].peak_memory_fraction)],
              ["Required peak RAM", "Below " + pct(r.host_memory_limit)],
            ]}
          />
        </>
      )}
      <p>
        Resource changes also require lower modeled allocation. A separate human
        decision is required to export any validated patch.
      </p>
    </>
  );
}
function Costs({ r }: { r: Report }) {
  const rows: [string, ReactNode][] = [
    ["Current request", "$" + r.hourly + "/h"],
  ];
  if (r.proposed_hourly)
    rows.push(["Proposed request", "$" + r.proposed_hourly + "/h"]);
  if (r.baseline) rows.push(["Baseline windows", "$" + r.baseline.allocation]);
  if (r.candidate)
    rows.push(["Candidate windows", "$" + r.candidate.allocation]);
  if (r.reduction !== null)
    rows.push(["Observed allocation reduction", r.reduction + "%"]);
  return (
    <>
      <div className="info-box">
        <Info />
        Modeled CPU and memory only
      </div>
      <p>
        Hourly estimates use requests at {r.replicas} replica
        {r.replicas === 1 ? "" : "s"}. OpenCost allocations sum the measured{" "}
        {r.duration}-second windows for each variant.
      </p>
      <List items={rows} />
      <h3>Synthetic price assumptions</h3>
      <List
        items={[
          ["Rate card", r.rates.version],
          ["CPU", "$" + r.rates.per_core_hour + " / core-hour"],
          ["Memory", "$" + r.rates.per_gib_hour + " / GiB-hour"],
        ]}
      />
      <h3>Infrastructure and billing</h3>
      <p>
        No node consolidation was measured. No billing data was collected. Idle
        and shared costs are excluded.
      </p>
      <Outcome r={r} />
    </>
  );
}
function TrialPanel({ r, t }: { r: Report; t: Trial }) {
  const req = t.arm === "baseline" ? r.current : r.proposed!;
  return (
    <>
      <h3>
        #{t.ordinal} · {armName[t.arm]}
      </h3>
      <p>
        {date(t.start)} · {time(t.start, true)} – {time(t.end, true)} UTC
      </p>
      {t.issues.length > 0 && (
        <div className="info-box">{t.issues.map(text).join(" · ")}</div>
      )}
      <List
        items={[
          ["Requests", qty(t.requests)],
          ["Errors / drops", t.errors + " / " + t.dropped],
          ["Throughput", n(t.rps, 2, " req/s")],
          [
            "p50 / p95 / p99",
            [t.p50, t.p95, t.p99].map((x) => n(x, 2)).join(" / ") + " ms",
          ],
        ]}
      />
      {t.burst_p95 !== null && (
        <List
          items={[
            [
              "Steady p95 / p99",
              n(t.steady_p95) + " / " + n(t.steady_p99) + " ms",
            ],
            [
              "Burst p95 / p99",
              n(t.burst_p95) + " / " + n(t.burst_p99) + " ms",
            ],
          ]}
        />
      )}
      <h3>Resource evidence</h3>
      <List
        items={[
          [
            "CPU / memory requests",
            req.cpu_millicores + "m / " + mib(req.memory_bytes) + " MiB",
          ],
          ["CPU mean", n(t.cpu_m, 2, "m")],
          ["Memory peak", n(t.memory_mib, 2, " MiB")],
          ["Throttling", pct(t.throttle)],
          ["Restarts / OOM", t.restarts + " / " + (t.oom ?? "—")],
          ["Modeled allocation", "$" + t.allocation],
          ["Host CPU peak", pct(t.host_cpu)],
          ["Host RAM peak", pct(t.host_peak)],
          ["VM endpoint RAM", pct(t.vm_peak)],
        ]}
      />
    </>
  );
}
function Replay({ r }: { r: Report }) {
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState(false);
  const cmd =
    "uv run --locked python -m scripts.experiment replay " +
    r.id +
    " --explain";
  return (
    <>
      <div className="info-box">
        <FileCheck2 />
        {r.id === "example"
          ? "De-identified historical example"
          : "Offline replay verified"}
      </div>
      <List
        items={[
          ["Protocol", r.protocol],
          ["Workload", "invoice"],
          ["Engine", "k6 " + r.version],
          ["Client", r.client],
          ["Warm-up", r.warmup + "s"],
          ["Measured", r.duration + "s per trial"],
          ["Cooldown", r.cooldown + "s"],
          ["Verdict", r.status],
        ]}
      />
      <p>{reason(r)}</p>
      {r.id !== "example" ? (
        <>
          <h3>Reproduce locally</h3>
          <p>
            This command reads the saved records without starting a cluster or
            sending traffic.
          </p>
          <code className="command">{cmd}</code>
          <button
            className="button"
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(cmd);
                setCopied(true);
                setError(false);
              } catch {
                setError(true);
              }
            }}
          >
            {copied ? <Check /> : <Copy />}
            {copied ? "Command copied" : "Copy command"}
          </button>
          {error && (
            <p role="alert">
              Clipboard access is off. Select the command above to copy it.
            </p>
          )}
          {r.audit?.evidence && (
            <>
              <h3>Original planning evidence</h3>
              <p>
                Inspect the exact pre-trial facts locally. This command makes no
                model calls. Saved advisory reviews appear in Activity after
                restarting the dashboard.
              </p>
              <code className="command">
                uv run --locked python -m scripts.agents --comparison {r.id}
              </code>
            </>
          )}
        </>
      ) : (
        <p>
          The public snapshot excludes identifiers and the original replay
          files.
        </p>
      )}
    </>
  );
}

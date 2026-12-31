import { useState } from "react";
import {
  ArrowRight,
  ArrowUpRight,
  Boxes,
  Check,
  CircleAlert,
  Cpu,
  Database,
  FileCode2,
  FlaskConical,
  GitBranch,
  History,
  MemoryStick,
  ShieldCheck,
  type LucideIcon,
} from "lucide-react";
import { Plot } from "./chart";
import { MetricTile, Badge, Outcome } from "./validation";
import {
  armName,
  date,
  mib,
  n,
  pct,
  qty,
  time,
  type Open,
  type Report,
  type Screen,
} from "./model";

export function List({ items }: { items: [string, React.ReactNode][] }) {
  return (
    <dl className="kv">
      {items.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}

type Props = { r: Report; open: Open; go: (s: Screen) => void };
function WorkloadRow({ r, go }: { r: Report; go: () => void }) {
  return (
    <section className="panel trials">
      <div className="panel-head">
        <h2>
          Workload inventory <span className="count">1</span>
        </h2>
        <span className="minor">Recorded scope</span>
      </div>
      <div className="scroll-x">
        <table>
          <thead>
            <tr>
              {[
                "Workload",
                "CPU request",
                "CPU p95",
                "Memory request",
                "Memory p99",
                "Status",
                "",
              ].map((k) => (
                <th key={k}>{k}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            <tr onClick={go}>
              <td>
                <button className="text-btn accent" onClick={go}>
                  <Boxes size={16} />
                  invoice
                </button>
              </td>
              <td>{r.current.cpu_millicores}m</td>
              <td>{n(r.trace?.cpu_p95, 2, "m")}</td>
              <td>{mib(r.current.memory_bytes)} MiB</td>
              <td>{n(r.trace?.memory_p99, 2, " MiB")}</td>
              <td>
                <Badge status={r.status} />
              </td>
              <td>
                <ArrowUpRight size={17} />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  );
}
export function Overview({ r, open, go }: Props) {
  const t = r.trace;
  return (
    <>
      <div className="tiles">
        <MetricTile
          title="Observed workloads"
          icon={Boxes}
          value="1"
          sub={
            r.replicas +
            " replica" +
            (r.replicas === 1 ? "" : "s") +
            " in finops-bench"
          }
        />
        <MetricTile
          title="CPU request"
          icon={Cpu}
          tone="blue"
          value={r.current.cpu_millicores * r.replicas + "m"}
          sub={"Observed p95 " + n(t?.cpu_p95, 2, "m")}
        />
        <MetricTile
          title="Memory request"
          icon={MemoryStick}
          tone="orange"
          value={mib(r.current.memory_bytes) * r.replicas + " MiB"}
          sub={"Observed p99 " + n(t?.memory_p99, 2, " MiB")}
        />
        <MetricTile
          title="Modeled hourly cost"
          icon={Database}
          tone="mint"
          action={() => open("cost")}
          value={"$" + r.hourly}
          sub="At the current request"
        />
      </div>
      <div className="both">
        <section className="panel pad">
          <div className="panel-head">
            <h2>Request costs</h2>
            <button className="text-btn accent" onClick={() => open("cost")}>
              Cost details
              <ArrowUpRight />
            </button>
          </div>
          <div className="cost-bars">
            {[r.hourly, r.proposed_hourly].map(
              (v, i) =>
                v && (
                  <div key={i}>
                    <div>
                      <b>{i === 0 ? "Baseline" : "Candidate"}</b>
                      <strong>${v}/h</strong>
                    </div>
                    <div className="meter">
                      <span
                        style={{
                          width:
                            Math.min(
                              100,
                              (100 * Number(v)) / Number(r.hourly),
                            ) + "%",
                          background: i === 0 ? "var(--cyan)" : "var(--purple)",
                        }}
                      />
                    </div>
                  </div>
                ),
            )}
          </div>
          <List
            items={[
              ["Node reduction", "Not assessed"],
              ["Billed savings", "No billing evidence"],
              ["Idle allocation", "Excluded from OpenCost query"],
            ]}
          />
        </section>
        <section className="panel pad">
          <h2>Opportunities</h2>
          <List
            items={[
              [
                "Validated",
                r.status === "accepted"
                  ? n(Number(r.reduction), 2, "%")
                  : "None",
              ],
              [
                "Unvalidated",
                r.status === "inconclusive" && r.reduction
                  ? Number(r.reduction) + "% modeled"
                  : "None",
              ],
              ["Rejected", r.status === "rejected" ? "1" : "0"],
              ["Active experiments", "0 in this snapshot"],
            ]}
          />
          <p className="minor">
            This snapshot covers the selected run. Other experiments use
            separate disposable clusters.
          </p>
          <button className="text-btn accent" onClick={() => open("demo")}>
            <ShieldCheck />
            Explore the safety demo
            <ArrowRight />
          </button>
        </section>
      </div>
      <WorkloadRow r={r} go={() => go("Workloads")} />
    </>
  );
}
export function Workloads({ r, open, go }: Props) {
  const t = r.trace;
  const [cpu, setCpu] = useState(true);
  return (
    <>
      <WorkloadRow r={r} go={() => go("Experiments")} />
      <div className="both">
        <section className="panel chart-panel">
          <div className="panel-head">
            <h2>
              {r.audit ? "Planning evidence" : "First baseline observation"}
            </h2>
            {t && (
              <div className="seg">
                <button aria-pressed={cpu} onClick={() => setCpu(true)}>
                  CPU
                </button>
                <button aria-pressed={!cpu} onClick={() => setCpu(false)}>
                  Memory
                </button>
              </div>
            )}
          </div>
          {t ? (
            <>
              <div className="legend">
                <span>
                  <i
                    style={{
                      background: cpu ? "var(--purple)" : "var(--cyan)",
                    }}
                  />
                  {cpu ? "CPU usage" : "Working set"}
                </span>
                <span>
                  {time(t.start, true)} – {time(t.end, true)} UTC
                </span>
              </div>
              <Plot
                key={String(cpu)}
                sampling
                lines={[
                  {
                    label: cpu ? "CPU" : "RAM",
                    color: cpu ? "var(--purple)" : "var(--cyan)",
                    values: cpu ? t.cpu_m : t.memory_mib,
                  },
                ]}
                unit={cpu ? "m" : " MiB"}
                prefix=""
              />
              <div className="chart-note">
                <span>
                  {t.scrapes} scrapes ·{" "}
                  {cpu ? t.cpu_m.length : t.memory_mib.length} samples
                </span>
                <button
                  className="text-btn accent"
                  onClick={() => open("samples")}
                >
                  View samples
                  <ArrowUpRight />
                </button>
              </div>
            </>
          ) : (
            <p className="minor">
              No verified resource observations are available.
            </p>
          )}
        </section>
        <section className="panel pad">
          <h2>Workload identity</h2>
          <List
            items={[
              ["Deployment", "invoice"],
              ["Namespace", "finops-bench"],
              ["Resource version", r.audit?.resource_version ?? "Unavailable"],
              ["Replicas", r.replicas],
              ["Horizontal autoscalers", r.hpas ?? "Unrecorded"],
              ["Disruption budgets", r.pdbs ?? "Unrecorded"],
              ["CPU limit", n(t?.cpu_limit_m, 0, "m")],
              ["Memory limit", n(t?.memory_limit_mib, 0, " MiB")],
            ]}
          />
        </section>
      </div>
      {r.policy && (
        <section className="panel pad">
          <div className="panel-head">
            <h2>How the proposal was sized</h2>
            <button className="text-btn accent" onClick={() => open("diff")}>
              View diff
              <ArrowUpRight />
            </button>
          </div>
          <p className="body-copy">
            The {r.profile} policy adds {r.policy.cpu_headroom_pct}% to CPU p
            {r.policy.cpu_percentile} and {r.policy.memory_headroom_pct}% to
            memory p{r.policy.memory_percentile}. Peak memory gets a separate{" "}
            {r.policy.peak_memory_margin_pct}% margin. Neither request can drop
            by more than {r.policy.max_reduction_pct}%.
          </p>
          <Outcome r={r} />
        </section>
      )}
    </>
  );
}
type Event = {
  at: string;
  label: string;
  detail: string;
  icon: LucideIcon;
  input?: string | null;
  output?: string | null;
  action?: () => void;
};
export function Timeline({ r, open }: { r: Report; open: Open }) {
  const a = r.audit;
  const events: Event[] = [];
  if (a && r.trace) {
    events.push(
      {
        at: r.trace.end,
        label: "Observation window closed",
        icon: Database,
        detail:
          "Prometheus and OpenCost · " +
          r.trace.scrapes +
          " scrapes, " +
          r.trace.coverage +
          " observation groups, $" +
          r.trace.allocation +
          " modeled allocation.",
        output: a.evidence,
        action: () => open("samples"),
      },
      {
        at: a.reviewed,
        label: "Request change proposed",
        icon: GitBranch,
        detail:
          "Deterministic planner · " +
          r.profile +
          " policy · " +
          r.policy?.version +
          ". No model calls.",
        input: a.evidence,
        action: () => open("diff"),
      },
      {
        at: a.issued,
        label: "Policy and admission checks passed",
        icon: ShieldCheck,
        detail:
          "OPA and Kubernetes dry run · Isolated request changes only. Review expires at " +
          time(a.expires, true) +
          " UTC.",
        input: a.policy,
        output: a.preview,
      },
      {
        at: a.approved,
        label: "Experiment approved",
        icon: Check,
        detail:
          (a.reviewer_alias
            ? "Reviewer " + a.reviewer_alias
            : "Reviewer identity withheld") +
          " · Single-use approval consumed. No export permission.",
        input: a.review,
        action: () => open("diff"),
      },
    );
  }
  for (const row of r.measurements)
    events.push({
      at: row.start,
      label: "Trial " + row.ordinal + " · " + armName[row.arm],
      icon: FlaskConical,
      detail:
        "k6 · " +
        r.duration +
        " seconds measured · " +
        qty(row.requests) +
        " requests · " +
        n(row.p95, 2, " ms p95") +
        (row.host_peak !== null
          ? " · " + pct(row.host_peak) + " host RAM peak"
          : ""),
      action: () => open("trial", row),
    });
  events.push({
    at: r.end,
    label: "Measurement window closed",
    icon: r.status === "accepted" ? Check : CircleAlert,
    detail:
      "Deterministic verdict · " +
      r.status +
      ". The timestamp marks the last observation.",
    output: r.id === "example" ? null : r.id,
    action: () => open("rules"),
  });
  return (
    <section className="panel pad activity">
      <div className="panel-head">
        <h2>Experiment timeline</h2>
        <span className="minor">{date(r.start)} · UTC</span>
      </div>
      <p className="minor">
        Recorded events for this run. Expand any event to inspect its evidence.
      </p>
      {events.map((ev, i) => (
        <details key={i} open={i === 0}>
          <summary>
            <time title={date(ev.at)}>{time(ev.at, true)}</time>
            <span className="swatch purple">
              <ev.icon />
            </span>
            <b>{ev.label}</b>
            <span className="end-icon">+</span>
          </summary>
          <div className="event-body">
            <p>{ev.detail}</p>
            {ev.input && (
              <p>
                Input <code>{ev.input}</code>
              </p>
            )}
            {ev.output && (
              <p>
                Record <code>{ev.output}</code>
              </p>
            )}
            {ev.action && (
              <button className="text-btn accent" onClick={ev.action}>
                <FileCode2 />
                Inspect evidence
                <ArrowRight />
              </button>
            )}
          </div>
        </details>
      ))}
      <button className="button" onClick={() => open("replay")}>
        <History />
        Run details
      </button>
    </section>
  );
}

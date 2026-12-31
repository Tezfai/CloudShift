import { useState, type ReactNode } from "react";
import {
  ArrowDownRight,
  ArrowRight,
  ArrowUpRight,
  ChartNoAxesCombined,
  Check,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Clock3,
  Cpu,
  Download,
  HardDrive,
  Hourglass,
  Info,
  Layers,
  MemoryStick,
  ShieldCheck,
  TriangleAlert,
  X,
  type LucideIcon,
} from "lucide-react";
import { Latency } from "./chart";
import {
  armName,
  dropped,
  errors,
  exportResults,
  mib,
  n,
  pct,
  qty,
  reason,
  requests,
  signed,
  status,
  text,
  time,
  type Arm,
  type Open,
  type Report,
} from "./model";

export function Badge({ status: state }: { status: Report["status"] }) {
  const inconclusive = state === "inconclusive";
  const bad = state === "invalid" || state === "rejected";
  const Icon = inconclusive ? Hourglass : bad ? CircleAlert : Check;
  return (
    <span
      className={"badge " + (bad ? "red" : inconclusive ? "amber" : "green")}
    >
      <Icon />
      {status[state]}
    </span>
  );
}

export function MetricTile({
  icon: Icon,
  title,
  tone = "purple",
  value,
  sub,
  action,
}: {
  icon: LucideIcon;
  title: string;
  tone?: string;
  value: ReactNode;
  sub: ReactNode;
  action?: () => void;
}) {
  const body = (
    <>
      <span className="tile-cap">
        <span className={"swatch " + tone}>
          <Icon />
        </span>
        {title}
        {action && <ArrowUpRight className="tile-go" />}
      </span>
      <span className="tile-value">{value}</span>
      <span className="tile-sub">{sub}</span>
    </>
  );
  return action ? (
    <button className="tile panel" onClick={action}>
      {body}
    </button>
  ) : (
    <div className="tile panel">{body}</div>
  );
}

function requestChange(current: number, next?: number) {
  if (next === undefined) return "Unchanged baseline";
  if (next === current) return "Unchanged per replica";
  const lower = next < current;
  const percent = Math.abs((1 - next / current) * 100);
  return (
    <>
      <span className={lower ? "positive" : ""}>
        {Number(percent.toFixed(2))}% {lower ? "lower" : "higher"}
      </span>{" "}
      per replica
    </>
  );
}

function Metrics({ r, open }: { r: Report; open: Open }) {
  const b = r.baseline,
    c = r.candidate,
    proposed = r.proposed;
  const reduction = r.reduction !== null && b && c;
  const valid = r.status !== "invalid";
  return (
    <div className="tiles">
      <MetricTile
        title={reduction ? "Modeled reduction" : "Modeled allocation"}
        icon={ChartNoAxesCombined}
        tone="mint"
        action={() => open("cost")}
        value={
          reduction ? (
            <span className="positive inline-flex items-center gap-1">
              <ArrowDownRight size={29} />
              {+r.reduction!}%
            </span>
          ) : b && valid ? (
            "$" + b.allocation
          ) : (
            "—"
          )
        }
        sub={
          reduction ? (
            <>
              <span>${b.allocation}</span>
              <ArrowRight />
              <span>${c.allocation}</span>
            </>
          ) : (
            "Baseline measurement window"
          )
        }
      />
      <MetricTile
        title="CPU request"
        icon={Cpu}
        value={
          <>
            {r.current.cpu_millicores}
            <small>m</small>
            {proposed && (
              <>
                <ArrowRight />
                {proposed.cpu_millicores}
                <small>m</small>
              </>
            )}
          </>
        }
        sub={requestChange(r.current.cpu_millicores, proposed?.cpu_millicores)}
      />
      <MetricTile
        title="Memory request"
        icon={MemoryStick}
        tone="blue"
        value={
          <>
            {mib(r.current.memory_bytes)}
            <small>MiB</small>
            {proposed && (
              <>
                <ArrowRight />
                {mib(proposed.memory_bytes)}
                <small>MiB</small>
              </>
            )}
          </>
        }
        sub={requestChange(r.current.memory_bytes, proposed?.memory_bytes)}
      />
      <MetricTile
        title="Measured requests"
        icon={Layers}
        tone="orange"
        value={qty(requests(r))}
        sub={
          <>
            {qty(errors(r))} errors <span className="dot-separator">·</span>{" "}
            {qty(dropped(r))} dropped
          </>
        }
      />
    </div>
  );
}

type Gate = [string, string, boolean | null];
export function checks(r: Report) {
  const t = r.measurements;
  const a = r.p95_interval,
    b = r.p99_interval;
  const host = t
    .map((row) => row.host_peak)
    .filter((v): v is number => v !== null);
  const cv = Object.values(r.variability);
  const items: Gate[] = [];
  const valid =
    r.status !== "invalid" || r.reasons.includes("unhealthy_baseline");
  const full = (check: boolean) => (valid ? check : null);
  const issue = (key: string) => t.some((x) => x.issues.includes(key));
  if (a && b) {
    items.push(
      [
        "p95 regression bound",
        signed(a.upper95_pct),
        a.upper95_pct <= r.tolerance,
      ],
      [
        "p99 regression bound",
        signed(b.upper95_pct),
        b.upper95_pct <= r.tolerance,
      ],
    );
  }
  if (cv.length)
    items.push([
      "Baseline variability",
      n(Math.max(...cv), 2, "%"),
      Math.max(...cv) <= r.cv_limit,
    ]);
  if (host.length && !a)
    items.push([
      "Host RAM peak",
      pct(Math.max(...host)),
      Math.max(...host) < r.host_memory_limit,
    ]);
  if (!a)
    items.push(
      [
        "p95 latency",
        n(
          Math.max(
            ...t.flatMap((x) => [x.p95, x.burst_p95 ?? 0, x.steady_p95 ?? 0]),
          ),
          2,
          " ms",
        ),
        full(!issue("p95") && !issue("burst_p95") && !issue("steady_p95")),
      ],
      [
        "p99 latency",
        n(
          Math.max(
            ...t.flatMap((x) => [x.p99, x.burst_p99 ?? 0, x.steady_p99 ?? 0]),
          ),
          2,
          " ms",
        ),
        full(!issue("p99") && !issue("burst_p99") && !issue("steady_p99")),
      ],
    );
  items.push(
    [
      "Request errors",
      pct(errors(r) / requests(r)),
      full(!errors(r) && !dropped(r) && !issue("errors")),
    ],
    [
      "Throughput",
      n(Math.min(...t.map((x) => x.rps)), 2, " req/s"),
      full(!issue("throughput")),
    ],
    [
      "Restarts / OOM",
      t.some((x) => x.oom === null)
        ? "—"
        : t.reduce((s, x) => s + x.restarts, 0) +
          " / " +
          t.reduce((s, x) => s + (x.oom ?? 0), 0),
      full(!issue("oom") && !issue("restarts")),
    ],
  );
  return items;
}

export function Outcome({ r }: { r: Report }) {
  const bad = r.status === "rejected" || r.status === "invalid";
  const warn = r.status === "inconclusive";
  const Icon = bad ? CircleAlert : warn ? TriangleAlert : ShieldCheck;
  return (
    <div className={"outcome " + (bad ? "red" : warn ? "amber" : "green")}>
      <Icon size={19} />
      <div>
        <b>
          {r.status === "accepted"
            ? "Ready for patch review"
            : r.status === "calibrated"
              ? "Calibration complete"
              : r.status === "smoke"
                ? "Baseline checks passed"
                : r.mode === "controlled"
                  ? "Keep current requests"
                  : "Baseline did not qualify"}
        </b>
        <p>{reason(r)}</p>
      </div>
    </div>
  );
}
function Gates({ r, open }: { r: Report; open: Open }) {
  return (
    <section className="panel gate-panel">
      <div className="panel-head">
        <h2>Validation checks</h2>
        <button className="text-btn accent" onClick={() => open("rules")}>
          View criteria
          <ChevronRight />
        </button>
      </div>
      <Outcome r={r} />
      <div className="checks">
        {checks(r).map(([label, value, pass]) => {
          const Icon =
            pass === true
              ? Check
              : pass === null
                ? Info
                : r.status === "inconclusive"
                  ? Clock3
                  : X;
          return (
            <div className="check" key={label}>
              <span
                className={
                  "check-mark " +
                  (pass === true
                    ? "green"
                    : pass === null
                      ? "neutral"
                      : r.status === "inconclusive"
                        ? "amber"
                        : "red")
                }
              >
                <Icon />
              </span>
              {label}
              <strong className={pass === false ? "negative" : ""}>
                {value}
              </strong>
            </div>
          );
        })}
      </div>
    </section>
  );
}

function Trials({ r, open }: { r: Report; open: Open }) {
  const [filter, setFilter] = useState<Arm | "all">("all");
  const [sort, setSort] = useState<"ordinal" | "p95" | "p99">("ordinal");
  const [desc, setDesc] = useState(false);
  const rows = r.measurements
    .filter((t) => filter === "all" || t.arm === filter)
    .sort((a, b) => (a[sort] - b[sort]) * (desc ? -1 : 1));
  function heading(k: typeof sort, label: string) {
    return (
      <th aria-sort={sort === k ? (desc ? "descending" : "ascending") : "none"}>
        <button
          onClick={() => {
            setDesc(sort === k ? !desc : false);
            setSort(k);
          }}
        >
          {label}
          {sort === k ? (
            <ChevronDown className={desc ? "" : "rotate-180"} />
          ) : null}
        </button>
      </th>
    );
  }
  return (
    <section className="panel trials">
      <div className="panel-head">
        <h2>
          Trial results <span className="count">{rows.length}</span>
        </h2>
        <div className="actions">
          {r.candidate && r.baseline && (
            <label className="select">
              <select
                aria-label="Filter trials"
                value={filter}
                onChange={(e) => setFilter(e.target.value as Arm | "all")}
              >
                <option value="all">All trials</option>
                <option value="baseline">Baseline</option>
                <option value="candidate">Candidate</option>
              </select>
              <ChevronDown />
            </label>
          )}
          <button
            title="Download filtered trial results"
            aria-label="Export CSV"
            className="button compact"
            onClick={() => exportResults(r, rows)}
          >
            <Download />
            <span>Export CSV</span>
          </button>
        </div>
      </div>
      <div className="scroll-x">
        <table>
          <thead>
            <tr>
              {heading("ordinal", "Trial")}
              <th>Variant</th>
              <th>Start (UTC)</th>
              {heading("p95", "p95 latency")}
              {heading("p99", "p99 latency")}
              <th>Throughput</th>
              <th>Errors</th>
              <th>
                Allocation <span className="sr-only">modeled in USD</span>
              </th>
              <th aria-label="Details" />
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.ordinal} onClick={() => open("trial", row)}>
                <td>
                  <button
                    aria-label={"Inspect trial " + row.ordinal}
                    className="row-link"
                    onClick={(e) => {
                      e.stopPropagation();
                      open("trial", row);
                    }}
                  >
                    #{String(row.ordinal).padStart(2, "0")}
                  </button>
                </td>
                <td>
                  <span className={"variant " + row.arm}>
                    <i />
                    {armName[row.arm]}
                  </span>
                </td>
                <td>{time(row.start, true)}</td>
                <td>{n(row.p95, 2, " ms")}</td>
                <td>{n(row.p99, 2, " ms")}</td>
                <td>{n(row.rps, 2, " req/s")}</td>
                <td>{row.errors}</td>
                <td>${row.allocation}</td>
                <td>
                  <ChevronRight size={16} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="caption">
        <Info size={14} />
        Allocation uses synthetic rates for each measured window. Select a row
        for evidence.
      </div>
    </section>
  );
}

export function Experiment({ r, open }: { r: Report; open: Open }) {
  return (
    <>
      <Metrics r={r} open={open} />
      <div className="both">
        <Latency r={r} open={open} />
        <Gates r={r} open={open} />
      </div>
      <Trials r={r} open={open} />
      <div className="panel source-row">
        <HardDrive size={19} />
        <span>
          {r.protocol} <span className="dot-separator">·</span> k6 {r.version}{" "}
          <span className="dot-separator">·</span> {text(r.mode)}
        </span>
        <button className="text-btn accent" onClick={() => open("replay")}>
          Run details
          <ChevronRight />
        </button>
      </div>
    </>
  );
}

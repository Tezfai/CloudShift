import { useId, useState } from "react";
import { ArrowUpRight } from "lucide-react";
import { n, signed, type Metric, type Open, type Report } from "./model";

type Series = { label: string; color: string; values: number[] };
export function Plot({
  lines,
  unit,
  prefix,
  sampling = false,
}: {
  lines: Series[];
  unit: string;
  prefix: string;
  sampling?: boolean;
}) {
  const id = useId().replaceAll(":", "");
  const [hover, setHover] = useState<number | null>(null);
  const values = lines.flatMap((line) => line.values);
  const length = Math.max(...lines.map((l) => l.values.length));
  const min = Math.min(...values),
    max = Math.max(...values);
  const padding = Math.max((max - min) * 0.18, max * 0.025, 0.005);
  const low = Math.max(0, min - padding);
  const base = (max + padding - low) / 4;
  const magnitude = 10 ** Math.floor(Math.log10(base));
  const step =
    [1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]
      .map((s) => s * magnitude)
      .find((s) => s >= base) ?? base;
  const bottom = Math.max(0, Math.floor(low / step) * step);
  const top =
    bottom + Math.max(4, Math.ceil((max + padding - bottom) / step)) * step;
  const ticks = Math.round((top - bottom) / step);
  const precision =
    step >= 1 && Number.isInteger(step)
      ? 0
      : Math.min(
          3,
          Math.max(1, String(+step.toPrecision(3)).split(".")[1]?.length ?? 1),
        );
  const x = (i: number) => (length < 2 ? 50 : (100 * i) / (length - 1));
  const y = (v: number) => (100 * (top - v)) / (top - bottom);
  const selected = hover === null ? null : Math.min(hover, length - 1);
  const labels = Array.from({ length: Math.min(6, length) }, (_, i) =>
    Math.round((i * (length - 1)) / Math.max(1, Math.min(6, length) - 1)),
  );
  return (
    <div className={"plot" + (sampling ? " sampling" : "")}>
      <div
        className="plot-area"
        tabIndex={0}
        role="slider"
        aria-label={prefix + " values. Use left and right arrow keys"}
        aria-valuemin={1}
        aria-valuemax={length}
        aria-valuenow={(selected ?? 0) + 1}
        aria-valuetext={lines
          .map((l) => l.label + " " + n(l.values[selected ?? 0], 2, unit))
          .join(", ")}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
            e.preventDefault();
            setHover(
              Math.max(
                0,
                Math.min(
                  length - 1,
                  (hover ?? 0) + (e.key === "ArrowLeft" ? -1 : 1),
                ),
              ),
            );
          }
          if (e.key === "Escape") setHover(null);
        }}
        onPointerMove={(e) => {
          const rect = e.currentTarget.getBoundingClientRect();
          setHover(
            Math.max(
              0,
              Math.min(
                length - 1,
                Math.round(
                  ((e.clientX - rect.left) / rect.width) * (length - 1),
                ),
              ),
            ),
          );
        }}
        onPointerLeave={() => setHover(null)}
        onFocus={() => setHover(0)}
        onBlur={() => setHover(null)}
      >
        {Array.from({ length: ticks + 1 }, (_, i) => (
          <div
            className="horizontal"
            key={i}
            style={{ top: (100 * i) / ticks + "%" }}
          >
            <span>
              {n(Math.abs(top - i * step), precision)}
              {unit}
            </span>
          </div>
        ))}
        {labels.map((i) => (
          <span className="xlabel" key={i} style={{ left: x(i) + "%" }}>
            {prefix} {i + 1}
          </span>
        ))}
        <svg
          viewBox="0 0 800 220"
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          {lines.map((line, j) => {
            const d = line.values
              .map((v, i) => (i ? "L" : "M") + x(i) * 8 + " " + y(v) * 2.2)
              .join(" ");
            return (
              <g key={line.label}>
                <defs>
                  <linearGradient id={id + j} x1="0" y1="0" x2="0" y2="1">
                    <stop
                      offset="0%"
                      stopColor={line.color}
                      stopOpacity=".15"
                    />
                    <stop
                      offset="100%"
                      stopColor={line.color}
                      stopOpacity=".005"
                    />
                  </linearGradient>
                </defs>
                {line.values.length > 1 && (
                  <path
                    d={
                      d + " L" + x(line.values.length - 1) * 8 + " 220 L0 220 Z"
                    }
                    fill={"url(#" + id + j + ")"}
                  />
                )}
                <path
                  d={d}
                  stroke={line.color}
                  fill="none"
                  strokeWidth={sampling ? 2 : 2.7}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                  vectorEffect="non-scaling-stroke"
                />
              </g>
            );
          })}
        </svg>
        {selected !== null && (
          <div className="cursorline" style={{ left: x(selected) + "%" }} />
        )}
        {lines.map((line) =>
          line.values.map(
            (v, i) =>
              (length < 15 || selected === i) && (
                <span
                  key={line.label + i}
                  className={"point" + (selected === i ? " emphasis" : "")}
                  style={{
                    left: x(i) + "%",
                    top: y(v) + "%",
                    backgroundColor: line.color,
                  }}
                />
              ),
          ),
        )}
        {selected !== null && (
          <div
            className="chart-tip"
            style={{
              left: x(selected) + "%",
              transform:
                x(selected) > 55
                  ? "translateX(calc(-100% - 12px))"
                  : "translateX(12px)",
            }}
          >
            <strong>
              {prefix || "Sample"} {selected + 1}
            </strong>
            {lines.map((l) => (
              <div key={l.label}>
                <i style={{ background: l.color }} />
                {l.label}
                <b>{n(l.values[selected], 2, unit)}</b>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

export function Latency({ r, open }: { r: Report; open: Open }) {
  const [metric, setMetric] = useState<Metric>("p95");
  const interval = metric === "p95" ? r.p95_interval : r.p99_interval;
  const pairs = Boolean(interval);
  const rows = r.measurements;
  const series = pairs
    ? [
        {
          label: "Baseline",
          color: "var(--cyan)",
          values: rows
            .filter((t) => t.arm === "baseline")
            .map((t) => t[metric]),
        },
        {
          label: "Candidate",
          color: "var(--purple)",
          values: rows
            .filter((t) => t.arm === "candidate")
            .map((t) => t[metric]),
        },
      ]
    : rows.length === 1
      ? [
          {
            label: "Client latency",
            color: "var(--purple)",
            values: [rows[0].p50, rows[0].p95, rows[0].p99],
          },
        ]
      : [
          {
            label: "Trial latency",
            color: "var(--purple)",
            values: rows.map((t) => t[metric]),
          },
        ];
  return (
    <section className="panel chart-panel">
      <div className="panel-head">
        <h2>{pairs ? "Latency by trial pair" : "Client latency"}</h2>
        {rows.length > 1 && (
          <div className="seg" aria-label="Latency percentile">
            {(["p95", "p99"] as const).map((m) => (
              <button
                key={m}
                aria-pressed={metric === m}
                onClick={() => setMetric(m)}
              >
                {m}
              </button>
            ))}
          </div>
        )}
      </div>
      {rows.length === 1 ? (
        <div className="single-bars">
          {(["p50", "p95", "p99"] as const).map((m) => (
            <div key={m}>
              <strong>{m}</strong>
              <div>
                <span
                  style={{
                    width:
                      (100 * rows[0][m]) / Math.max(rows[0].p99, 0.001) + "%",
                  }}
                />
              </div>
              <b>{n(rows[0][m], 2, " ms")}</b>
            </div>
          ))}
        </div>
      ) : (
        <>
          <div className="legend">
            {series.map((s) => (
              <span key={s.label}>
                <i style={{ background: s.color }} />
                {s.label}
              </span>
            ))}
          </div>
          <Plot
            key={metric}
            lines={series}
            unit=" ms"
            prefix={pairs ? "Pair" : "Trial"}
          />
        </>
      )}
      <div className="chart-note">
        {interval ? (
          <>
            <span>
              Mean change <b>{signed(interval.mean_pct)}</b>
            </span>
            <span>
              95% CI{" "}
              <b>
                {signed(interval.lower95_pct)} to {signed(interval.upper95_pct)}
              </b>
            </span>
          </>
        ) : (
          <span>Measured for {r.duration}s per trial</span>
        )}
        <button className="text-btn accent" onClick={() => open("rules")}>
          Details
          <ArrowUpRight />
        </button>
      </div>
    </section>
  );
}

"use client";

import { useState, useEffect } from "react";
import {
  Activity,
  ArrowRight,
  Box,
  Boxes,
  CalendarDays,
  ChevronDown,
  CircleHelp,
  Database,
  FlaskConical,
  GitCompareArrows,
  History,
  Layers,
  LayoutGrid,
  Moon,
  ShieldAlert,
  Sun,
} from "lucide-react";
import {
  defaultReport,
  date,
  mode,
  status,
  time,
  type Archive,
  type Report,
  type Screen,
  type Trial,
  type View,
} from "./model";
import { Experiment, Badge } from "./validation";
import { Overview, Workloads, Timeline } from "./evidence";
import { Drawer } from "./drawer";

const nav = [
  { label: "Overview", Icon: LayoutGrid },
  { label: "Workloads", Icon: Boxes },
  { label: "Experiments", Icon: FlaskConical },
  { label: "Activity", Icon: Activity },
] as const;

export default function Page() {
  const [data, setData] = useState<Archive>();
  const [failed, setFailed] = useState(false);
  const [theme, setTheme] = useState("light");
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/dashboard", { cache: "no-store", signal: controller.signal })
      .then((res) => {
        if (!res.ok) throw Error();
        return res.json();
      })
      .then((doc: Archive) => {
        if (!Array.isArray(doc?.reports) || !doc.rejected_example)
          throw Error();
        setData(doc);
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, []);
  return (
    <div className="viewport" data-theme={theme}>
      {data ? (
        <Workspace
          data={data}
          dark={theme === "dark"}
          toggle={() => setTheme(theme === "light" ? "dark" : "light")}
        />
      ) : (
        <div className="loading" role="status">
          <Brand />
          {failed ? (
            <>
              <h1>Archive unavailable</h1>
              <p>Start the local dashboard server, then reload this page.</p>
              <button
                className="button primary"
                onClick={() => location.reload()}
              >
                Retry
              </button>
            </>
          ) : (
            <p>Opening the evidence archive…</p>
          )}
        </div>
      )}
    </div>
  );
}
function Brand() {
  return (
    <div className="brand">
      <svg
        width="36"
        height="36"
        viewBox="0 0 40 40"
        fill="none"
        aria-hidden="true"
      >
        <path fill="#a08cff" d="M2 13 12 3h25L27 13z" />
        <path fill="#7854fa" d="M2 13h25l10 14H12z" />
        <path fill="#5130df" d="M2 37l10-10h25L27 37z" />
      </svg>
      CloudShift
    </div>
  );
}

function Workspace({
  data,
  dark,
  toggle,
}: {
  data: Archive;
  dark: boolean;
  toggle: () => void;
}) {
  const [screen, setScreen] = useState<Screen>("Experiments");
  const [run, setRun] = useState<Report | undefined>(() => defaultReport(data));
  const [popup, setPopup] = useState<{ view: View; trial?: Trial }>();
  function open(view: View, trial?: Trial) {
    setPopup({ view, trial });
  }
  function go(next: Screen) {
    setScreen(next);
    setPopup(undefined);
    window.scrollTo(0, 0);
  }
  function choose(next: Report) {
    setRun(next);
    go("Experiments");
  }
  return (
    <>
      <header className="top">
        <div className="container-x navbar">
          <button
            className="brand-home"
            aria-label="CloudShift overview"
            onClick={() => go("Overview")}
          >
            <Brand />
          </button>
          <nav aria-label="Workspace">
            {nav.map(({ label, Icon }) => (
              <button
                key={label}
                aria-current={screen === label ? "page" : undefined}
                onClick={() => go(label)}
              >
                <Icon size={17} />
                {label}
              </button>
            ))}
          </nav>
          <div className="tools">
            <button className="archive-status" onClick={() => open("help")}>
              <span className="status-dot" />
              {data.sample ? "Public example" : "Local archive"}
            </button>
            <button
              className="icon-button"
              aria-label={dark ? "Use light theme" : "Use dark theme"}
              title="Switch theme"
              onClick={toggle}
            >
              {dark ? <Sun /> : <Moon />}
            </button>
            <button
              className="icon-button"
              aria-label="Dashboard help"
              onClick={() => open("help")}
            >
              <CircleHelp />
            </button>
          </div>
        </div>
      </header>
      <main className="container-x" key={screen + run?.id}>
        {run ? (
          <>
            <div className="page-heading">
              <div>
                <div className="hgroup">
                  <h1>
                    {screen === "Experiments"
                      ? "invoice"
                      : screen === "Overview"
                        ? "Cluster overview"
                        : screen === "Activity"
                          ? "Activity log"
                          : "Workloads"}
                  </h1>
                  {screen === "Experiments" && <Badge status={run.status} />}
                </div>
                <div className="meta">
                  {screen === "Experiments" ? (
                    <>
                      <span>
                        <Box />
                        Deployment
                      </span>
                      <span>
                        <Layers />
                        finops-bench
                      </span>
                    </>
                  ) : (
                    <span>
                      <Database />
                      {run.cluster ?? "kind · example"}
                    </span>
                  )}
                  <span>
                    <CalendarDays />
                    {date(run.start)} · {time(run.start)} UTC
                  </span>
                </div>
              </div>
              <div className="actions">
                <button className="button" onClick={() => open("history")}>
                  <History />
                  Run history
                  <ChevronDown size={15} />
                </button>
                {run.diff ? (
                  <button
                    className="button primary"
                    onClick={() => open("diff")}
                  >
                    <GitCompareArrows />
                    View diff
                  </button>
                ) : (
                  <button
                    className="button primary"
                    onClick={() => open("replay")}
                  >
                    <Activity />
                    Run details
                  </button>
                )}
              </div>
            </div>
            {(run.mode !== "controlled" || data.sample) && (
              <div className="notice">
                <FlaskConical />
                {data.sample
                  ? "Public example · Recorded comparison with identifying details removed"
                  : mode[run.mode] +
                    " · Baseline only. No candidate was tested."}
              </div>
            )}
            {screen === "Experiments" ? (
              <Experiment r={run} open={open} />
            ) : screen === "Overview" ? (
              <Overview r={run} open={open} go={go} />
            ) : screen === "Workloads" ? (
              <Workloads r={run} open={open} go={go} />
            ) : (
              <Timeline r={run} open={open} />
            )}
          </>
        ) : (
          <div className="panel empty">
            <ShieldAlert />
            <h1>No verified results</h1>
            <p>
              {data.incomplete} unfinished · {data.unverifiable} could not be
              verified. No measurements are shown.
            </p>
            <button className="button" onClick={() => open("demo")}>
              Explore the safety demo
              <ArrowRight />
            </button>
          </div>
        )}
        <footer>
          <div className="flex flex-wrap items-center gap-2">
            {run && (
              <button className="text-btn" onClick={() => open("replay")}>
                {mode[run.mode]} · {run.id.slice(0, 8)} · {status[run.status]}
              </button>
            )}
          </div>
          <button className="text-btn" onClick={() => open("demo")}>
            <ShieldAlert />
            Safety demo
            <ArrowRight />
          </button>
        </footer>
      </main>
      {popup && (
        <Drawer
          key={popup.view}
          view={popup.view}
          trial={popup.trial}
          close={() => setPopup(undefined)}
          open={open}
          r={run}
          data={data}
          choose={choose}
          go={go}
        />
      )}
    </>
  );
}

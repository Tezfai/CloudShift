// The runner verifies either the kind worker itself or its loopback mapping.
import http from "k6/http";
import exec from "k6/execution";
import { sleep } from "k6";
import { Trend } from "k6/metrics";

const elapsed = new Trend("invoice_client_ms", true);
const rate = Number(__ENV.RATE);
const warmup = Number(__ENV.WARMUP);
const seconds = Number(__ENV.MEASURE);
const origin = Number(__ENV.START) * 1000;
const port = Number(__ENV.PORT);
const mixed = __ENV.PROFILE === "invoice-32768-fan-in-v1";
if (__ENV.PROFILE && !mixed) throw new Error("Unknown invoice profile");
const target = __ENV.BRIDGE === "1"
  ? "http://invoice-worker:30080/invoice"
  : "http://127.0.0.1:" + port + "/invoice";
if (!Number.isInteger(port) || port < 1 || port > 65535 || rate !== 8) {
  throw new Error("Invalid local fixture");
}

export const options = {
  scenarios: {
    invoice: {
      executor: "constant-arrival-rate",
      rate,
      timeUnit: "1s",
      duration: (warmup + seconds) + "s",
      preAllocatedVUs: 8,
      maxVUs: 8,
      gracefulStop: "3s",
    },
  },
  maxRedirects: 0,
  setupTimeout: "25s",
};

export function setup() {
  const remaining = (origin - Date.now()) / 1000;
  if (!(remaining > 0 && remaining <= 20)) throw new Error("Invalid start time");
  sleep(remaining);
}

export default function () {
  const tick = exec.scenario.iterationInTest;
  // Exclude the right endpoint even when the scheduler wakes on the exact boundary.
  if (tick >= rate * (warmup + seconds)) return;
  // Each minute has 20s at 4/s, 20s with two arrivals per tick, then 20s at 4/s.
  // Empty ticks occupy the k6 scheduler only. The parser requires all 480 requests.
  const phase = tick % 480;
  const burst = mixed && phase >= 160 && phase < 320;
  if (mixed && !burst && phase % 2) return;
  const slot = !mixed ? tick : tick - phase +
    (phase < 160 ? phase / 2 : burst ? 80 + 2 * (phase - 160) : 400 + (phase - 320) / 2);
  const trial = tick >= rate * warmup;
  // A sleep can return before the wall-clock deadline. Check the same timestamp we record.
  const scheduled = tick * (1000 / rate);
  let started = Date.now() - origin;
  for (let attempt = 0; started < scheduled && attempt < 8; attempt++) {
    const remaining = scheduled - started;
    if (remaining > 1000 / rate) break;
    sleep(remaining / 1000);
    started = Date.now() - origin;
  }
  // An unreliable clock leaves a missing slot, which invalidates the run.
  if (started < scheduled) return;
  const url = mixed ? target + "/batch" : target;
  if (burst) {
    const requests = [["GET", url, null, { timeout: "2s" }], ["GET", url, null, { timeout: "2s" }]];
    const pair = http.batch(requests);
    record(pair[0], slot, started, trial);
    record(pair[1], slot + 1, started, trial);
  } else {
    record(http.get(url, { timeout: "2s" }), slot, started, trial);
  }
}

function record(response, slot, started, trial) {
  let valid = false;
  if (response.status === 200) {
    try {
      const v = response.json();
      valid = mixed
        ? v.lines === 32768 && v.total_cents === 699672896 &&
          v.subtotal_cents === 743014962 && v.discount_cents === 43342066
        : v.lines === 4096 && v.total_cents === 86401085 &&
          v.subtotal_cents === 91753626 && v.discount_cents === 5352541;
    } catch (_) { /* Count malformed bodies as failures. */ }
  }
  // Attach high-cardinality timing only to the custom point. VUs persist across iterations.
  const meta = exec.vu.metrics.metadata;
  meta.slot = String(slot);
  meta.start_ms = String(started);
  elapsed.add(response.timings.duration, { phase: trial ? "measure" : "warmup", ok: valid ? "yes" : "no" });
  delete meta.slot;
  delete meta.start_ms;
}

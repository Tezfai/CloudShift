// Run the production iteration with simulated k6 APIs and a controllable clock.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

const runner = readFileSync(new URL("../../benchmarks/load/invoice.js", import.meta.url), "utf8")
  .replace(/^import .*;$/gm, "")
  .replace("export default function ()", "function iteration()")
  .replace(/^export /gm, "");

function simulate(slot, wakeups, mixed = false) {
  const due = 100000 + slot * 125;
  const samples = [];
  const requests = [];
  const waits = [];
  const metadata = {};
  let now = due + wakeups[0];
  const context = {
    __ENV: { PROFILE: mixed ? "invoice-32768-fan-in-v1" : "", RATE: "8", WARMUP: "120", MEASURE: "300", PORT: "8080", START: "100" },
    exec: { scenario: { iterationInTest: slot }, vu: { metrics: { metadata } } },
    Date: { now: () => now },
    sleep(seconds) {
      waits.push(seconds * 1000);
      now = due + (wakeups[waits.length] ?? wakeups.at(-1));
    },
    http: {
      batch(entries) {
        assert.equal(entries.length, 2);
        assert.ok(mixed);
        return entries.map(([method, url, body, params]) => {
          assert.equal(method, "GET");
          assert.equal(body, null);
          return this.get(url, params);
        });
      },
      get(url, params) {
        assert.equal(url, "http://127.0.0.1:8080/invoice" + (mixed ? "/batch" : ""));
        assert.equal(params.timeout, "2s");
        requests.push(now - due);
        if (mixed) return { status: 200, json: () => ({
          lines: 32768, total_cents: 699672896, subtotal_cents: 743014962, discount_cents: 43342066,
        }), timings: { duration: 10 } };
        return { status: 200, json: () => ({
          lines: 4096, total_cents: 86401085, subtotal_cents: 91753626, discount_cents: 5352541,
        }), timings: { duration: 2 } };
      },
    },
    Trend: class {
      add(duration, tags) {
        assert.equal(tags.ok, "yes");
        assert.equal(tags.phase, slot < 960 ? "warmup" : "measure");
        assert.equal(duration, mixed ? 10 : 2);
        samples.push({ ...metadata });
      }
    },
  };
  runInNewContext(runner + "\niteration();", context, { timeout: 1000 });
  assert.deepEqual(metadata, {});
  return { requests, samples, waits };
}

test("recheck the clock if the first sleep returns before the slot", () => {
  for (const slot of [0, 959, 960, 1525, 1765, 2005, 2245, 2485, 2725, 2965, 3205, 3359]) {
    const result = simulate(slot, [-4, -2, -1, 1]);
    assert.deepEqual(result.requests, [1]);
    assert.deepEqual(result.waits, [4, 2, 1]);
    assert.deepEqual(result.samples, [{ slot: String(slot), start_ms: String(slot * 125 + 1) }]);
  }
});

test("keep real starts, including late arrivals, for the parser to judge", () => {
  for (const delay of [0, 2, 62, 63, 140]) {
    const result = simulate(1, [delay]);
    assert.deepEqual(result.requests, [delay]);
    assert.deepEqual(result.waits, []);
    assert.equal(result.samples[0].start_ms, String(125 + delay));
  }
});

test("a stalled or severely displaced clock leaves a missing slot and never sends early", () => {
  for (const delay of [-1, -126]) {
    const result = simulate(10, [delay]);
    assert.deepEqual(result.requests, []);
    assert.deepEqual(result.samples, []);
    assert.ok(result.waits.length <= 8);
  }
});

test("v6 dispatches one steady request or a concurrent pair at the measured burst ticks", () => {
  const points = [];
  for (let tick = 960; tick < 1440; tick++) {
    const { samples, requests } = simulate(tick, [-1, 0], true);
    const count = tick >= 1120 && tick < 1280 ? 2 : tick % 2 === 0 ? 1 : 0;
    assert.equal(samples.length, count);
    assert.equal(requests.length, count);
    assert.ok(requests.every((delay) => delay === 0));
    for (const sample of samples) {
      assert.equal(Number(sample.start_ms), tick * 125);
      assert.equal(Number(sample.slot), 960 + points.length);
      points.push(sample);
    }
  }
  assert.equal(points.length, 480);
  assert.equal(simulate(3359, [0], true).requests.length, 0);
  assert.equal(simulate(3360, [0], true).requests.length, 0);
});

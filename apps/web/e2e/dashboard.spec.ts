import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";

const button = (page: Page, name: string) =>
  page.getByRole("button", { name, exact: true });

test.beforeEach(async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "invoice" })).toBeVisible();
  await expect(page.locator(".notice")).toContainText("Public example");
});

test("review the recorded decision, uncertainty, diff and approval", async ({
  page,
}) => {
  await expect(page.locator(".gate-panel")).toContainText(
    "Keep current requests",
  );
  await expect(page.locator(".chart-note")).toContainText("+15.81%");
  await button(page, "p99").click();
  await expect(page.locator(".chart-note")).toContainText("+12.71%");
  const plot = page.getByRole("slider");
  await plot.focus();
  await plot.press("ArrowRight");
  await expect(plot).toHaveAttribute("aria-valuenow", "2");
  await expect(plot).toHaveAttribute("aria-valuetext", /Baseline .*Candidate /);
  await button(page, "View criteria").click();
  const table = page.getByRole("table", { name: "Trial comparison" });
  await expect(table).toContainText("-0.00345");
  await expect(table).toContainText("+0.30");
  await page.keyboard.press("Escape");
  await button(page, "View diff").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("+ cpu: 250m");
  await expect(dialog).toContainText("+ memory: 128Mi");
  await expect(dialog).toContainText("Identity withheld");
  await button(page, "View activity").click();
  await page.getByText("Experiment approved", { exact: true }).click();
  await expect(page.getByText(/Single-use approval consumed/)).toBeVisible();
  const external = await page.evaluate(() =>
    performance
      .getEntriesByType("resource")
      .map((entry) => new URL(entry.name).origin)
      .filter((origin) => origin !== location.origin),
  );
  expect(external).toEqual([]);
});

test("filter, sort, inspect and export the selected trials", async ({
  page,
}) => {
  const rows = page.locator(".trials tbody tr");
  await expect(rows).toHaveCount(10);
  await page.getByLabel("Filter trials").selectOption("candidate");
  await expect(rows).toHaveCount(5);
  await button(page, "p95 latency").click();
  const ms = (await rows.locator("td:nth-child(4)").allTextContents()).map(
    parseFloat,
  );
  expect(ms).toEqual([...ms].sort((a, b) => a - b));
  await rows.first().getByRole("button").click();
  await expect(page.getByRole("dialog")).toContainText("Resource evidence");
  await button(page, "Close panel").click();
  const downloaded = page.waitForEvent("download");
  await button(page, "Export CSV").click();
  const file = await downloaded;
  expect(file.suggestedFilename()).toBe("invoice-example.dashboard.csv");
  const [head, ...records] = (await readFile(await file.path(), "utf8"))
    .trim()
    .split(/\r?\n/);
  expect(head).toContain("modeled_allocation_usd");
  expect(records).toHaveLength(5);
  for (const record of records) {
    const cols = record.split(",");
    expect(cols.length).toBe(head.split(",").length);
    expect(cols[1]).toBe("candidate");
  }
});

test("search history and distinguish a synthetic rejection from evidence", async ({
  page,
}) => {
  await button(page, "Run history").click();
  await page.getByLabel("Run type").selectOption("smoke");
  await expect(page.getByRole("dialog")).toContainText("No results match");
  await page.getByLabel("Run type").selectOption("all");
  await page.getByLabel("Search runs").fill("inconclusive");
  await page.getByRole("button", { name: /Comparison · v4/ }).click();
  await button(page, "Use dark theme").click();
  await button(page, "Safety demo").click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("Simulated workload");
  await expect(dialog).toContainText("Candidate rejected");
  await expect(dialog).toContainText("960 MiB");
  await page.keyboard.press("Escape");
  await expect(page.locator(".trials tbody tr")).toHaveCount(10);
  await expect(page.locator(".hgroup")).toContainText("Inconclusive");
});

test("wide tables scroll inside their panels on narrow screens", async ({
  page,
}) => {
  await page.evaluate(() => document.fonts.ready);
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 800 });
    for (const name of ["Overview", "Workloads", "Activity", "Experiments"]) {
      await button(page, name).click();
      expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
        name,
      ).toBe(width);
    }
    await button(page, "View criteria").click();
    const dialog = page.getByRole("dialog");
    expect(
      await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth),
    ).toBe(true);
    await button(page, "Close panel").click();
  }
});

test("a simulated advisory links to its facts without replacing the decision", async ({
  page,
}) => {
  await page.route("**/api/dashboard", async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    data.reports[0].audit.analyses = [
      {
        at: data.reports[0].end,
        variant: "multi",
        model: "test fixture",
        estimated_usd: "0.001",
        steps: [
          {
            role: "evidence",
            attempt: 1,
            elapsed_ms: 32,
            input_tokens: 132,
            output_tokens: 42,
            input_digest: "simulation",
            output_digest: "simulation",
            status: "validated",
          },
        ],
        facts: {
          facts: [
            { ref: "cpu", observation: "Simulated CPU observation" },
            { ref: "window", observation: "Simulated short window" },
          ],
        },
        findings: {
          evidence: {
            classification: "uncertain",
            recommended_focus: "observe",
            evidence_refs: ["cpu"],
            uncertainties: ["window"],
            confidence: 0.5,
          },
          risk: {
            risk_level: "medium",
            risk_factors: ["window"],
            blockers: [],
            required_checks: ["load_shape"],
          },
          review: {
            support: "insufficient",
            concerns: ["window"],
            evidence_refs: ["cpu"],
            required_validation: ["repeat_windows"],
          },
        },
      },
    ];
    data.reports[0].audit.planning_facts =
      data.reports[0].audit.analyses[0].facts.facts;
    await route.fulfill({ response, json: data });
  });
  await page.reload();
  await button(page, "Activity").click();
  const preview = page.locator(".input-preview");
  await preview.getByText("Inspect 2 model inputs").click();
  await expect(preview.getByText("Simulated short window")).toBeVisible();
  const advice = page
    .locator(".advice")
    .filter({ hasText: "Multi-agent review" });
  await expect(advice).toContainText("Simulated CPU observation");
  await advice.getByRole("button", { name: "window" }).first().click();
  await expect(advice).toContainText("Simulated short window");
  await advice.locator("summary").first().click();
  await expect(advice.getByText(/132 input tokens/)).toBeVisible();
  await page.setViewportSize({ width: 320, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    320,
  );
  await button(page, "Experiments").click();
  await expect(page.locator(".gate-panel")).toContainText(
    "Keep current requests",
  );
});

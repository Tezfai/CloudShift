import path from "node:path";
import { defineConfig } from "@playwright/test";

const windows = process.platform === "win32";
const python = windows ? ".venv\\Scripts\\python.exe" : ".venv/bin/python";
const baseURL = "http://127.0.0.1:3179";

export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  timeout: 60000,
  expect: { timeout: 10000 },
  reporter: "list",
  use: {
    baseURL,
    browserName: "chromium",
    channel: windows ? "chrome" : undefined,
    viewport: { width: 1440, height: 980 },
  },
  webServer: {
    command: python + " -B -m scripts.dashboard --sample --port 3179",
    cwd: path.resolve(process.cwd(), "../.."),
    url: baseURL + "/api/dashboard",
    reuseExistingServer: false,
    timeout: 90000,
    env: { LLM_PROVIDER: "disabled" },
  },
});

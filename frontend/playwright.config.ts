import { defineConfig, devices } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  use: {
    baseURL: "http://127.0.0.1:4173",
    trace: "on-first-retry",
    video: process.env.RECORD_FIXTURE_DEMO === "1" ? "on" : "off",
    launchOptions: { slowMo: process.env.RECORD_FIXTURE_DEMO === "1" ? 200 : 0 },
  },
  webServer: {
    command: "npm run build && npm run dev -- --host 127.0.0.1 --port 4173",
    url: "http://127.0.0.1:4173",
    reuseExistingServer: !process.env.CI && process.env.RECORD_FIXTURE_DEMO !== "1",
    env: { VITE_API_BASE_URL: "http://127.0.0.1:8000" },
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});

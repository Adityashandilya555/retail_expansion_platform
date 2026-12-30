// The browser end-to-end suite (S2-16, #57). scripts/e2e.sh sets up the two local clients, seeds
// their e2e users (e2e/.auth/users.json) and runs this; Playwright starts the API on this host and
// the client app's dev server, on ports of their own so a running local-run.sh is left alone.
import { defineConfig, devices } from "@playwright/test";

const apiPort = Number(process.env.E2E_API_PORT ?? 8010);
const webPort = Number(process.env.E2E_WEB_PORT ?? 5190);
const consolePort = Number(process.env.E2E_CONSOLE_PORT ?? 5191);
// one host name for both: the refresh cookie is SameSite=Strict (scripts/local-run.sh)
const web = `http://localhost:${webPort}`;
const api = `http://localhost:${apiPort}`;
/** The owner console (the design pass's agent dock and preview, #59; look.spec.ts reads the same port). */
const consoleUrl = `http://localhost:${consolePort}`;
const pnpm = process.env.PNPM ?? "pnpm";

export default defineConfig({
  testDir: "./tests",
  // each spec walks one case step by step, its tests in order; the clients run one after the other,
  // since one API process on a CI runner slows to seconds a request with both at once
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 8 * 60_000,
  expect: { timeout: 30_000 },
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : [["list"]],
  use: {
    baseURL: web,
    actionTimeout: 30_000,
    navigationTimeout: 30_000,
    // a trace records what was typed, the passwords too: kept locally (gitignored), never in CI's
    // uploaded report, which keeps the screenshots
    trace: process.env.CI ? "off" : "retain-on-failure",
    screenshot: "only-on-failure",
    ...devices["Desktop Chrome"],
  },
  projects: [
    // two tabs of one browser, someone else signing in on the second (#688): first, a pilot run away from look and
    // import, which nearly use up the 10 workspace lookups a minute (POST /auth/workspace) by themselves
    { name: "tabs", testMatch: "tabs.spec.ts" },
    { name: "pilot", testMatch: "pilot.spec.ts" },
    { name: "qsr", testMatch: "qsr.spec.ts" },
    // the design pass on live pages, light and dark (#59): the client app and the owner console
    { name: "look", testMatch: "look.spec.ts" },
    // the client admin's Import wizard (#356, #357), light and dark: last, as it adds sites
    { name: "import", testMatch: "import.spec.ts" },
    // sample sites in a rehearsal (#360): last, as it puts qsr-local in rehearsal while it runs
    { name: "rehearsal", testMatch: "rehearsal.spec.ts" },
  ],
  webServer: [
    {
      command: `uv run --no-build uvicorn zm_api.main:app --host 127.0.0.1 --port ${apiPort} --no-access-log`,
      cwd: "..",
      url: `http://127.0.0.1:${apiPort}/healthz`,
      env: { CORS_ALLOWED_ORIGINS: `${web},${consoleUrl}`, CLIENT_APP_BASE_URL: web, API_BASE_URL: api },
      reuseExistingServer: false,
      timeout: 120_000,
      stdout: "pipe",
    },
    {
      // the production build, served: no on-demand compiling or dependency re-optimising mid-step,
      // and what users get (its own outDir, so the app's dist/ is left alone)
      command: `${pnpm} exec vite build --outDir dist/e2e && ${pnpm} exec vite preview --outDir dist/e2e --port ${webPort} --strictPort`,
      cwd: "../apps/web",
      url: web,
      env: { VITE_API_BASE_URL: api },
      reuseExistingServer: false,
      timeout: 240_000,
    },
    {
      command: `${pnpm} exec vite --port ${consolePort} --strictPort`,
      cwd: "../apps/console",
      url: consoleUrl,
      env: { VITE_API_BASE_URL: api, VITE_WEB_URL: web },
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});

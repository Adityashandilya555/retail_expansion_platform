// Design QA (S2-19, #59): the dev previews (/dev/ui, /dev/layouts) in every preset, scheme and
// accent, checked in a real browser: axe's WCAG 2.2 AA rules, colour contrast included (jsdom can't
// compute it), and no sideways scroll on a phone. No API: the previews draw from fixtures, so this
// needs only the client app's dev server. `pnpm --filter @zm/e2e design`; CI's design-qa job runs it in four shards (`--shard=n/4`).
import { defineConfig, devices } from "@playwright/test";

const webPort = Number(process.env.E2E_WEB_PORT ?? 5190);
const web = `http://localhost:${webPort}`;
const pnpm = process.env.PNPM ?? "pnpm";

export default defineConfig({
  testDir: "./design",
  globalSetup: "./design/warm.ts",
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: 0,
  timeout: 5 * 60_000,
  expect: { timeout: 15_000 },
  reporter: process.env.CI ? [["list"], ["html", { open: "never", outputFolder: "design-report" }]] : [["list"]],
  outputDir: "test-results/design",
  use: { baseURL: web, actionTimeout: 15_000, ...devices["Desktop Chrome"] },
  webServer: {
    command: `${pnpm} exec vite --port ${webPort} --strictPort`,
    cwd: "../apps/web",
    url: web,
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});

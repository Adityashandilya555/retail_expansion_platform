// Before any check: both previews loaded once, so the dev server has compiled them and optimised
// every dependency they reach. Otherwise Vite's "new dependencies optimized, reloading" can reload a
// page in the middle of a check. Playwright starts the web server first, then this.
import { chromium, type FullConfig } from "@playwright/test";

export default async function warm(config: FullConfig): Promise<void> {
  const baseURL = config.projects[0]?.use.baseURL;
  if (!baseURL) throw new Error("design.config.ts names no baseURL");
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ baseURL });
    for (const path of ["/dev/ui", "/dev/layouts"]) {
      await page.goto(path);
      await page.getByRole("heading", { level: 1 }).waitFor();
      await page.waitForLoadState("networkidle");
    }
    // the case page's lazy parts (flow_map and the like, once a release places them)
    await page.getByRole("button", { name: "MX-0001" }).click();
    await page.waitForLoadState("networkidle");
  } finally {
    await browser.close();
  }
}

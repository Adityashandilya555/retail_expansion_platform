// Design QA on live pages (S2-19, #59), light and dark, with what the API really sends: the client
// app (My work, the Sites list, a case with a task's form open), the owner console with a client's
// agent dock, and the draft's preview the dock opens. A serious or critical axe finding fails;
// each page's screenshot lands in test-results for the sign-off (platform/docs/design-qa.md).
import { expect, test, type Page, type TestInfo } from "@playwright/test";
import { audit, blocking, describe } from "../axe";
import { client, openTask, owner, People, startCase } from "./support";

const SCHEMES = ["light", "dark"] as const;
const consoleUrl = `http://localhost:${process.env.E2E_CONSOLE_PORT ?? 5191}`;

let code = "";

/** Fails on a serious finding; files the page's screenshot under `name`. */
async function check(page: Page, info: TestInfo, name: string): Promise<string[]> {
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(300); // Mantine's transitions settle
  await page.screenshot({ path: info.outputPath(`${name}.png`), fullPage: true });
  const findings = await audit(page);
  const minor = describe(findings.filter((f) => !blocking(f)));
  if (minor.length > 0) info.annotations.push({ type: "minor", description: `${name}: ${minor.join("; ")}` });
  return describe(findings.filter(blocking)).map((f) => `${name}: ${f}`);
}

test.describe.configure({ mode: "serial" });

test.beforeAll(async ({ browser }) => {
  // a case of its own, waiting for BD L2's first decision
  const people = new People(browser, client("pilot"));
  code = await startCase(await people.as("bd1"), "sites", "Site", {
    "Site name": "E2E Look",
    City: "Bengaluru",
    Address: "12th Main, HAL 2nd Stage",
    "Store model": "BTC Cafe",
  });
  await people.close();
});

for (const scheme of SCHEMES) {
  test(`client app · ${scheme}: My work, Sites and a case with its task open`, async ({ browser }, info) => {
    const people = new People(browser, client("pilot"), { colorScheme: scheme });
    const page = await people.as("bd2");
    const found: string[] = [];
    await page.goto("/app");
    await expect(page.getByRole("region", { name: "My work" }).getByRole("table").filter({ hasText: code })).toBeVisible();
    found.push(...(await check(page, info, `app-home-${scheme}`)));
    await page.goto("/app/sites");
    await expect(page.getByRole("table", { name: "Sites" }).getByText(code)).toBeVisible();
    found.push(...(await check(page, info, `app-sites-${scheme}`)));
    await openTask(page, code, "Review site draft");
    found.push(...(await check(page, info, `app-case-${scheme}`)));
    await people.close();
    expect(found).toEqual([]);
  });

  test(`owner console · ${scheme}: a client's agent dock, and the preview it opens`, async ({ browser }, info) => {
    const context = await browser.newContext({ colorScheme: scheme });
    const page = await context.newPage();
    const me = owner();
    const found: string[] = [];
    await page.goto(`${consoleUrl}/login`);
    await page.getByLabel(/^Email( \*)?$/).fill(me.email);
    await page.getByLabel(/^Password( \*)?$/).fill(me.password);
    await page.getByRole("button", { name: /sign in/i }).click();
    await expect(page.getByRole("heading", { name: "Clients" })).toBeVisible();
    found.push(...(await check(page, info, `console-clients-${scheme}`)));

    await page.getByRole("table", { name: "Clients" }).getByRole("row").filter({ hasText: client("pilot").code }).click();
    await page.getByRole("tab", { name: /Configure/ }).click();
    const preview = page.getByRole("button", { name: "Preview", exact: true });
    await expect(preview).toBeEnabled();
    found.push(...(await check(page, info, `console-dock-${scheme}`)));

    const [tab] = await Promise.all([context.waitForEvent("page"), preview.click()]);
    await tab.waitForURL("**/app**");
    await expect(tab.getByText(/^Preview — draft of /)).toBeVisible();
    found.push(...(await check(tab, info, `preview-${scheme}`)));
    await context.close();
    expect(found).toEqual([]);
  });
}

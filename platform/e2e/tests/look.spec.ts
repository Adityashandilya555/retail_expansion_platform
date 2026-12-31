// Design QA on live pages (S2-19, #59), light and dark, with what the API really sends: the client
// app (the landing page and login, My work, the Sites list, a case with a task's form open), the
// owner console with a client's agent dock, and the draft's preview the dock opens. A serious or critical axe finding fails;
// each page's screenshot lands in test-results for the sign-off (platform/docs/design-qa.md).
import { expect, test } from "@playwright/test";
import { check, SCHEMES } from "../axe";
import { client, openTask, owner, People, startCase } from "./support";

const consoleUrl = `http://localhost:${process.env.E2E_CONSOLE_PORT ?? 5191}`;

let code = "";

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
  test(`client app · ${scheme}: landing, login, My work, Sites and a case with its task open`, async ({ browser }, info) => {
    const found: string[] = [];
    // signed out: the workspace code, then the client's sign-in, on its look
    const visitor = await browser.newContext({ colorScheme: scheme });
    try {
      const page = await visitor.newPage();
      await page.goto("/");
      await expect(page.getByLabel(/^Workspace code( \*)?$/)).toBeVisible();
      found.push(...(await check(page, info, `app-landing-${scheme}`, scheme)));
      await page.getByLabel(/^Workspace code( \*)?$/).fill(client("pilot").code);
      await page.getByRole("button", { name: "Continue" }).click();
      await page.waitForURL("**/login");
      await expect(page.getByLabel(/^Password( \*)?$/)).toBeVisible();
      found.push(...(await check(page, info, `app-login-${scheme}`, scheme)));
    } finally {
      await visitor.close();
    }

    const people = new People(browser, client("pilot"), { colorScheme: scheme });
    try {
      const page = await people.as("bd2");
      await page.goto("/app");
      await expect(page.getByRole("region", { name: "My work" }).getByRole("row").filter({ hasText: code }).first()).toBeVisible();
      found.push(...(await check(page, info, `app-home-${scheme}`, scheme)));
      await page.goto("/app/sites");
      // S3-43: the template draws its Sites as cards
      await expect(page.getByRole("article", { name: new RegExp(`^${code} `) })).toBeVisible();
      found.push(...(await check(page, info, `app-sites-${scheme}`, scheme)));
      await openTask(page, code, "Review site draft");
      found.push(...(await check(page, info, `app-case-${scheme}`, scheme)));
    } finally {
      await people.close();
    }
    expect(found).toEqual([]);
  });

  test(`owner console · ${scheme}: a client's agent dock, and the preview it opens`, async ({ browser }, info) => {
    const context = await browser.newContext({ colorScheme: scheme });
    const found: string[] = [];
    try {
      const page = await context.newPage();
      const me = owner();
      await page.goto(`${consoleUrl}/login`);
      await page.getByLabel(/^Email( \*)?$/).fill(me.email);
      await page.getByLabel(/^Password( \*)?$/).fill(me.password);
      await page.getByRole("button", { name: /sign in/i }).click();
      await expect(page.getByRole("heading", { name: "Clients" })).toBeVisible();
      found.push(...(await check(page, info, `console-clients-${scheme}`, scheme)));

      await page.getByRole("table", { name: "Clients" }).getByRole("row").filter({ hasText: client("pilot").code }).click();
      await page.getByRole("tab", { name: /Configure/ }).click();
      await expect(page.locator(".react-flow__node").first()).toBeVisible(); // the canvas
      found.push(...(await check(page, info, `console-dock-${scheme}`, scheme)));
      await page.getByRole("button", { name: "Preview as" }).click();
      const preview = page.getByRole("button", { name: "Preview", exact: true });
      await expect(preview).toBeEnabled();

      const [tab] = await Promise.all([context.waitForEvent("page"), preview.click()]);
      await tab.waitForURL("**/app**");
      await expect(tab.getByText(/^Preview — draft of /)).toBeVisible();
      found.push(...(await check(tab, info, `preview-${scheme}`, scheme)));
    } finally {
      await context.close();
    }
    expect(found).toEqual([]);
  });
}

test("owner console: the live preview follows an edit of the draft without a reload", async ({ browser }) => {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    const me = owner();
    await page.goto(`${consoleUrl}/login`);
    await page.getByLabel(/^Email( \*)?$/).fill(me.email);
    await page.getByLabel(/^Password( \*)?$/).fill(me.password);
    const [signedIn] = await Promise.all([page.waitForResponse((r) => r.url().endsWith("/owner/auth/login")), page.getByRole("button", { name: /sign in/i }).click()]);
    const { access_token } = (await signedIn.json()) as { access_token: string };
    const api = new URL(signedIn.url()).origin;
    const headers = { Authorization: `Bearer ${access_token}` };
    const all = (await (await context.request.get(`${api}/owner/clients`, { headers })).json()) as { id: string; workspace_code: string }[];
    const id = all.find((c) => c.workspace_code === client("pilot").code)?.id;
    const draft = `${api}/owner/clients/${id}/draft`;
    const { workflow } = (await (await context.request.get(draft, { headers })).json()) as { workflow: { apps: { theme: string; accent?: string | null } } };
    const { theme, accent = null } = workflow.apps;

    await page.goto(`${consoleUrl}/clients/${id}/preview?open=page:sites&as=bd:1`);
    const frame = page.frameLocator('iframe[title="Live preview"]');
    await expect(frame.getByText(/^Preview — draft of /)).toBeVisible();
    const root = frame.locator("html");
    const before = await root.evaluate((el) => {
      (window as unknown as { kept: boolean }).kept = true; // a reload would lose it
      return getComputedStyle(el).getPropertyValue("--mantine-primary-color-filled");
    });
    try {
      const other = accent === "copper" ? "plum" : "copper";
      expect((await context.request.patch(`${draft}/theme`, { headers, data: { theme, accent: other } })).ok()).toBe(true);
      await expect.poll(() => root.evaluate((el) => getComputedStyle(el).getPropertyValue("--mantine-primary-color-filled")), { timeout: 5000 }).not.toBe(before);
      expect(await root.evaluate(() => (window as unknown as { kept?: boolean }).kept)).toBe(true);
    } finally {
      await context.request.patch(`${draft}/theme`, { headers, data: { theme, accent } });
    }
  } finally {
    await context.close();
  }
});

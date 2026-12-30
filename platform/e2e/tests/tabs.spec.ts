// Two tabs of one browser share the refresh cookie (#688): once someone else signs in on the second,
// the first stops at its next renewal instead of carrying on under their name.
import { expect, test, type Page } from "@playwright/test";
import { client, expectWaiting, openTask, People, startCase } from "./support";

const TASK = "Review site draft";
const people = (browser: ConstructorParameters<typeof People>[0], name: "pilot" | "qsr") => new People(browser, client(name));

/** Holds back the page's renewal, 14 minutes away, so the test can run it. Playwright's clock would move both tabs. */
async function holdRenewal(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const real = window.setTimeout.bind(window);
    window.setTimeout = ((run: () => void, ms?: number) => {
      if ((ms ?? 0) < 10 * 60_000) return real(run, ms);
      Object.assign(window, { renew: run });
      return 0;
    }) as typeof window.setTimeout;
  });
}

/** Renews the tab's token: it shows the message, keeps nothing of `gone` and sends nothing after the renewal. */
async function expectStops(tab: Page, gone: string[]): Promise<void> {
  const sent: string[] = [];
  tab.on("request", (r) => sent.push(`${r.method()} ${new URL(r.url()).pathname}`));
  await tab.evaluate(() => (window as unknown as { renew: () => void }).renew());
  await expect(tab.getByRole("heading", { level: 1, name: "Someone else signed in" })).toBeVisible();
  await tab.evaluate(() => window.dispatchEvent(new Event("visibilitychange"))); // coming back to it refetches nothing
  for (const text of gone) await expect(tab.getByText(text)).toHaveCount(0);
  await expect(tab.getByRole("button")).toHaveCount(0);
  expect(sent).toEqual(["POST /auth/refresh"]);
}

test("another person signs in on tab 2: tab 1 can't approve any more", async ({ browser }) => {
  const pilot = people(browser, "pilot");
  const after = people(browser, "pilot");
  try {
    const code = await startCase(await pilot.as("bd1"), "sites", "Site", {
      "Site name": "E2E Two Tabs",
      City: "Bengaluru",
      Address: "80 Feet Road, Koramangala",
      "Store model": "Kiosk",
    });
    const tab1 = await pilot.as("bd2");
    await expectWaiting(tab1, code, TASK);
    await holdRenewal(tab1);
    const panel = await openTask(tab1, code, TASK);
    await expect(panel.getByRole("button", { name: "Shortlist", exact: true })).toBeVisible();

    await pilot.beside(tab1, "legal2");
    await expectStops(tab1, [code, pilot.user("bd2").name]);
    // the step is still BD's to do: nothing was saved from tab 1
    await expectWaiting(await after.as("bd2"), code, TASK);

    await tab1.getByRole("link", { name: "Open the app" }).click();
    await expect(tab1.getByRole("button", { name: new RegExp(pilot.user("legal2").name) })).toBeVisible();
  } finally {
    await pilot.close();
    await after.close();
  }
});

test("another client opens on tab 2: tab 1 sends it nothing", async ({ browser }) => {
  const pilot = people(browser, "pilot");
  try {
    const tab1 = await pilot.as("bd2");
    await holdRenewal(tab1);
    await tab1.goto("/app/sites");
    await expect(tab1.getByRole("button", { name: new RegExp(pilot.user("bd2").name) })).toBeVisible();
    await tab1.waitForLoadState("networkidle"); // what it asked for as itself has landed

    await people(browser, "qsr").beside(tab1, "bd2");
    await expectStops(tab1, [pilot.user("bd2").name]);
  } finally {
    await pilot.close();
  }
});

// The client admin's Import (#356, #357): a sheet of sites taken through the wizard on the pilot
// client, light and dark, each step checked as look.spec.ts checks a page, and stepped through by
// keyboard with a visible focus; then imported into the stages each status names, and undone.
import { expect, test, type Page } from "@playwright/test";
import { check, SCHEMES } from "../axe";
import { client, People } from "./support";

/** Four sites under way, in the pilot template's columns (#357 imports them). */
const SHEET = {
  name: "4-sites-import.csv",
  mimeType: "text/csv",
  buffer: Buffer.from(
    [
      "Site ID,Site name,City,Address,Store model,Status",
      "E2E-IMP-1,E2E Import Koramangala,Bengaluru,80 Feet Road,BTC Cafe,Qualifying",
      "E2E-IMP-2,E2E Import Bandra,Mumbai,Hill Road,Kiosk,In legal",
      "E2E-IMP-3,E2E Import Anna Nagar,Chennai,2nd Avenue,BTC Cafe,Launched",
      "E2E-IMP-4,E2E Import Salt Lake,Kolkata,Sector V,Kiosk,Dropped",
      "",
    ].join("\n"),
  ),
};
const WHAT = "Sites (Matrix BD - Site lifecycle)";

/** The wizard's first step with `SHEET` chosen; the wizard then shows its columns. */
async function upload(page: Page): Promise<void> {
  await page.goto("/app/admin/import");
  await page.getByRole("combobox", { name: "What to import" }).click();
  await page.getByRole("option", { name: WHAT }).click();
  await page.locator("input[type=file]").setInputFiles(SHEET);
  await expect(page.getByText(`${SHEET.name}: 4 rows.`)).toBeVisible();
}

/** Next by keyboard: Tab from Back, the button before it (a step lists dozens of fields above
 * them), its focus ring visible, then Enter. */
async function next(page: Page): Promise<void> {
  const button = page.getByRole("button", { name: "Next", exact: true });
  await expect(button).toBeEnabled();
  await page.getByRole("button", { name: "Back", exact: true }).focus();
  await page.keyboard.press("Tab");
  await expect(button).toBeFocused();
  const ring = await button.evaluate((b) => getComputedStyle(b).outlineStyle);
  expect(ring, "Next shows where the focus is").not.toBe("none");
  await page.keyboard.press("Enter");
}

test.describe.configure({ mode: "serial" });

for (const scheme of SCHEMES) {
  test(`import wizard · ${scheme}: what and file, columns, values, then the statuses step`, async ({ browser }, info) => {
    const people = new People(browser, client("pilot"), { colorScheme: scheme });
    const found: string[] = [];
    try {
      const page = await people.as("cadmin1");
      await page.goto("/app/admin/import");
      await expect(page.getByRole("combobox", { name: "What to import" })).toBeVisible();
      found.push(...(await check(page, info, `import-file-${scheme}`, scheme)));

      await upload(page);
      // each column found its field by its header; nothing required is left without one
      const columns = page.getByRole("table", { name: "Columns" });
      await expect(columns).toBeVisible();
      await expect(page.getByText(/needs a column$/)).toHaveCount(0);
      found.push(...(await check(page, info, `import-columns-${scheme}`, scheme)));

      await next(page);
      const models = page.getByRole("table", { name: "Values of Store model" });
      await expect(models).toBeVisible();
      await expect(models.getByRole("combobox", { name: "BTC Cafe becomes" })).toHaveValue("BTC Cafe");
      found.push(...(await check(page, info, `import-values-${scheme}`, scheme)));

      await next(page);
      await expect(page.getByRole("table", { name: "Statuses" })).toBeVisible(); // step 4
      found.push(...(await check(page, info, `import-statuses-${scheme}`, scheme)));
    } finally {
      await people.close();
    }
    expect(found).toEqual([]);
  });
}

/** Each status of `SHEET`, where such a site is (#357: one choice per status). */
const WHERE: Record<string, string> = {
  Qualifying: "In BD - Site qualification",
  "In legal": "In Legal - Due diligence",
  Launched: "Completed",
  Dropped: "Closed in BD - LOI",
};

test("import · the four sites land where their statuses say, and Undo removes them", async ({ browser }) => {
  const people = new People(browser, client("pilot"));
  try {
    const page = await people.as("cadmin1");
    await upload(page);
    await next(page);
    await expect(page.getByRole("table", { name: "Values of Store model" })).toBeVisible();
    await next(page);
    const statuses = page.getByRole("table", { name: "Statuses" });
    for (const [status, where] of Object.entries(WHERE)) {
      await statuses.getByRole("combobox", { name: `${status} is` }).click();
      await page.getByRole("option", { name: where, exact: true }).click();
    }
    await next(page); // Dates: none in this sheet
    await next(page); // the dry run runs on arriving
    await expect(page.getByText("4 to import, 0 imported before, 0 refused.")).toBeVisible();
    await expect(page.getByText("2 in a stage · 1 completed · 1 closed")).toBeVisible();

    await page.getByRole("button", { name: "Import 4 rows" }).click();
    await expect(page.getByText("4 imported, 0 skipped, 0 failed of 4.")).toBeVisible({ timeout: 120_000 });

    // each site where its status put it: the Sites page's tabs, and the stage on its card (by
    // the stage's short name: Qualify, Legal DD)
    const card = (name: string) => page.getByRole("article").filter({ hasText: name });
    await page.goto("/app/sites");
    await expect(card("E2E Import Koramangala")).toContainText("At Qualify");
    await expect(card("E2E Import Bandra")).toContainText("At Legal DD");
    await page.getByRole("tab", { name: "Completed" }).click();
    await expect(card("E2E Import Anna Nagar")).toBeVisible();
    await page.getByRole("tab", { name: "Closed" }).click();
    await expect(card("E2E Import Salt Lake")).toBeVisible();

    // Undo, after its confirmation, takes all four away again
    await page.goto("/app/admin/import");
    const row = page.getByRole("table", { name: "Past imports" }).getByRole("row").filter({ hasText: "4 imported" }).first();
    await row.getByRole("button", { name: `Undo ${SHEET.name}` }).click();
    await page.getByRole("dialog", { name: `Undo ${SHEET.name}?` }).getByRole("button", { name: "Undo import" }).click();
    await expect(row).toContainText("Undone");
    await page.goto("/app/sites");
    for (const tab of ["Active", "Completed", "Closed"]) {
      await page.getByRole("tab", { name: tab }).click();
      await expect(page.getByRole("article").filter({ hasText: "E2E Import" })).toHaveCount(0);
    }
  } finally {
    await people.close();
  }
});

// Design QA (S2-19, #59) of what the agent can place: every @zm/ui component and @zm/forms field on
// /dev/ui, every block in its layout on /dev/layouts (the `standard` Sites list and the `case`
// page), in each preset × light/dark × accent. A serious or critical axe finding fails; screenshots of
// each preset and scheme land in test-results/design for the sign-off (platform/docs/design-qa.md).
import { expect, test, type Page } from "@playwright/test";
import { audit, blocking, describe } from "../axe";

// packages/zm-ui/src/theme.ts: PRESETS and ACCENTS (catalogue.json holds the same lists)
const PRESETS = ["quartz", "warm"] as const;
const ACCENTS = ["slate", "blue", "indigo", "teal", "green", "copper", "plum", "pink"] as const;
const SCHEMES = ["light", "dark"] as const;
/** ZmProvider's keys with nobody signed in (accentStorageKey / schemeStorageKey). */
const ACCENT_KEY = "zm:accent:anon";

/** `tabs`: the page has tabs (the `case` layout), each audited in turn: a hidden panel isn't. */
type View = { name: string; path: string; open?: (page: Page) => Promise<void>; tabs?: boolean };
const VIEWS: View[] = [
  { name: "ui", path: "/dev/ui" },
  { name: "layout-standard", path: "/dev/layouts" },
  {
    name: "layout-case",
    path: "/dev/layouts",
    open: async (page) => {
      await page.getByRole("button", { name: "MX-0001" }).click();
      await expect(page.getByRole("region", { name: /^Fill DD checklist/ })).toBeVisible();
    },
    tabs: true,
  },
];

/** Each tab of the page, opened in turn (just the page when it has none): `check` runs on each. */
async function eachTab(page: Page, view: View, check: (tab: string) => Promise<void>): Promise<void> {
  if (!view.tabs) return check("");
  const names = await page.getByRole("tab").allTextContents();
  expect(names.length).toBeGreaterThan(0);
  for (const name of names) {
    await page.getByRole("tab", { name, exact: true }).click();
    await expect(page.getByRole("tabpanel", { name, exact: true })).toBeVisible();
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(300);
    await check(name.toLowerCase());
  }
}

async function show(page: Page, view: View, preset: string): Promise<void> {
  await page.goto(`${view.path}?preset=${preset}`);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await view.open?.(page);
  await page.waitForLoadState("networkidle");
  // Mantine's transitions (tabs, accordion, notifications) settle before anything is measured
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(300);
}

for (const view of VIEWS) {
  for (const preset of PRESETS) {
    for (const scheme of SCHEMES) {
      test(`${view.name} · ${preset} · ${scheme}: no serious axe finding in any accent`, async ({ page }, info) => {
        await page.emulateMedia({ colorScheme: scheme });
        const found: string[] = [];
        for (const accent of ACCENTS) {
          await page.addInitScript(([key, value]) => localStorage.setItem(key, value), [ACCENT_KEY, accent] as const);
          await show(page, view, preset);
          await eachTab(page, view, async (tab) => {
            const findings = await audit(page);
            const where = tab ? `${accent} ${tab}` : accent;
            found.push(...describe(findings.filter(blocking)).map((f) => `${where}: ${f}`));
            const minor = describe(findings.filter((f) => !blocking(f)));
            if (minor.length > 0) info.annotations.push({ type: "minor", description: `${where}: ${minor.join("; ")}` });
          });
        }
        // the sign-off's screenshots: the preset's own default accent
        await page.addInitScript((key) => localStorage.removeItem(key), ACCENT_KEY);
        await show(page, view, preset);
        await eachTab(page, view, async (tab) => {
          const name = [view.name, tab, preset, scheme].filter(Boolean).join("-");
          await page.screenshot({ path: info.outputPath(`${name}.png`), fullPage: true });
        });
        expect(found).toEqual([]);
      });
    }
  }
  for (const width of [375, 768]) {
    test(`${view.name} at ${width}px: no sideways scroll`, async ({ page }, info) => {
      await page.setViewportSize({ width, height: 900 });
      await show(page, view, "quartz");
      const wide = await page.evaluate(() => {
        const limit = document.documentElement.clientWidth;
        // inside a box that scrolls or clips sideways (a wide table's scroll area) is fine
        const contained = (el: HTMLElement) => {
          for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
            if (["auto", "scroll", "hidden", "clip"].includes(getComputedStyle(p).overflowX)) return true;
          }
          return false;
        };
        const over = [...document.querySelectorAll<HTMLElement>("body *")].filter((el) => {
          const r = el.getBoundingClientRect();
          return r.width > 0 && r.right > limit + 1 && getComputedStyle(el).position !== "fixed" && !contained(el);
        });
        // report only the outermost offenders: their children overflow with them
        return over.filter((el) => !over.some((o) => o !== el && o.contains(el))).map((el) => `${el.tagName.toLowerCase()}.${el.className}`.slice(0, 120));
      });
      const scroll = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      await page.screenshot({ path: info.outputPath(`${view.name}-${width}.png`), fullPage: true });
      expect({ scroll, wide }).toEqual({ scroll: 0, wide: [] });
    });
  }
}

// Design QA (S2-19, #59) of what the agent can place: every @zm/ui component and @zm/forms field on
// /dev/ui, every block in its layout on /dev/layouts (the `standard` Sites page and each tab of the
// `case` page), in each preset × light/dark × accent. A serious or critical axe finding fails; each
// view first proves it drew (its own content, in the scheme and accent asked for). Screenshots of
// each preset and scheme land in test-results/design for the sign-off (platform/docs/design-qa.md).
import { expect, test, type Page } from "@playwright/test";
import { readFileSync } from "node:fs";
import { audit, blocking, describe, settle, undecided } from "../axe";

// the shell's presets and accents, as packages/zm-blocks/catalogue.json lists them from theme.ts
// (its catalogue test fails while it's stale): a new one is checked without touching this file
const catalogue = JSON.parse(readFileSync(new URL("../../packages/zm-blocks/catalogue.json", import.meta.url), "utf8")) as {
  presets: string[];
  accents: string[];
};
const { presets: PRESETS, accents: ACCENTS } = catalogue;
const SCHEMES = ["light", "dark"] as const;

/** The accents a preset is audited in, besides its own default (the screenshot pass). quartz, the
 * default look, in every accent; every other look in three, taken in turn round the list, so each
 * accent is seen on several looks without 12 × 15 page loads (S3-38). theme.test.ts proves the
 * accent's contrast numerically on every look. */
function accentsFor(preset: string): string[] {
  if (preset === PRESETS[0]) return ACCENTS;
  const at = PRESETS.indexOf(preset) * 3;
  return [0, 1, 2].map((i) => ACCENTS[(at + i) % ACCENTS.length] as string);
}

/** `drawn`: the view's own content is on the page (a page that failed to load would pass axe).
 * `tabs`: the page has tabs (the `case` layout), each checked in turn: a hidden panel isn't. */
type View = { name: string; path: string; drawn: (page: Page) => Promise<void>; tabs?: boolean };
const VIEWS: View[] = [
  {
    name: "ui",
    path: "/dev/ui",
    drawn: async (page) => {
      await expect(page.getByRole("table", { name: "Sites" })).toBeVisible();
      await expect(page.getByRole("list", { name: "Stages of MX-0001", exact: true })).toBeVisible();
    },
  },
  {
    name: "layout-standard",
    path: "/dev/layouts",
    drawn: async (page) => {
      await expect(page.getByRole("table", { name: "Sites" }).getByText("Indiranagar")).toBeVisible();
      await expect(page.getByRole("heading", { name: "My work" })).toBeVisible();
    },
  },
  {
    // S3-40: the presentation blocks (welcome_hero, kpi_strip and case_table cards, trend_chart, the task panel, activity_feed)
    name: "layout-home",
    path: "/dev/layouts",
    drawn: async (page) => {
      await page.getByRole("button", { name: "Home" }).click();
      await expect(page.getByRole("heading", { name: /^Good (morning|afternoon|evening), Asha$/ })).toBeVisible();
      await expect(page.getByTestId("trend-summary")).toBeVisible();
      await expect(page.getByRole("list", { name: "Recent activity" })).toBeVisible();
      await expect(page.getByRole("article", { name: /^MX-0001 / })).toBeVisible();
    },
  },
  // the design library on client pages: the greeting, KPI cards and charts, then the search with its cards
  {
    name: "layout-new-home",
    path: "/dev/layouts?new=home",
    drawn: async (page) => {
      await expect(page.getByRole("heading", { name: /^Good (morning|afternoon|evening), Asha$/ })).toBeVisible();
      await expect(page.locator(".zk-back")).toBeAttached();
      await expect(page.getByRole("heading", { name: "Open sites by stage" })).toBeVisible();
    },
  },
  {
    name: "layout-new-sites",
    path: "/dev/layouts?new=sites",
    drawn: async (page) => {
      await expect(page.getByRole("heading", { name: "48 sites" })).toBeVisible();
      await expect(page.getByRole("link", { name: "Open MX-0100" })).toBeVisible();
    },
  },
  {
    name: "layout-case",
    path: "/dev/layouts",
    drawn: async (page) => {
      await page.getByRole("button", { name: "MX-0001" }).click();
      await expect(page.getByRole("heading", { level: 1, name: "Indiranagar" })).toBeVisible();
      await expect(page.getByRole("region", { name: /^Fill DD checklist/ })).toBeVisible();
    },
    tabs: true,
  },
];

/** The view in `preset` and `accent` (none: the page's own default), checked to be what was asked. */
async function show(page: Page, view: View, preset: string, scheme: "light" | "dark", accent?: string): Promise<void> {
  await page.goto(`${view.path}${view.path.includes("?") ? "&" : "?"}preset=${preset}${accent ? `&accent=${accent}` : ""}`);
  await view.drawn(page);
  await expect(page.locator("html")).toHaveAttribute("data-mantine-color-scheme", scheme);
  if (accent) {
    // the primary colour Mantine draws with is the asked accent's own (both resolved to a colour)
    const [primary, own] = await page.evaluate((a) => {
      const css = getComputedStyle(document.documentElement);
      return [css.getPropertyValue("--mantine-primary-color-filled"), css.getPropertyValue(`--mantine-color-${a}-filled`)];
    }, accent);
    expect(own, `the theme has an accent ${accent}`).not.toBe("");
    expect(primary, `the page is drawn in ${accent}`).toBe(own);
  }
  await settle(page);
}

/** Each tab of the page, opened in turn (just the page when it has none): `check` runs on each. */
async function eachTab(page: Page, view: View, check: (tab: string) => Promise<void>): Promise<void> {
  if (!view.tabs) return check("");
  const names = await page.getByRole("tab").allTextContents();
  expect(names.length).toBeGreaterThan(0);
  for (const name of names) {
    await page.getByRole("tab", { name, exact: true }).click();
    await expect(page.getByRole("tabpanel", { name, exact: true })).toBeVisible();
    await settle(page);
    await check(name.toLowerCase());
  }
}

for (const view of VIEWS) {
  for (const preset of PRESETS) {
    for (const scheme of SCHEMES) {
      test(`${view.name} · ${preset} · ${scheme}: no serious axe finding in its accents`, async ({ page }, info) => {
        await page.emulateMedia({ colorScheme: scheme });
        // a look may start in its own scheme (S3-38): pick the scheme, as a person would
        await page.addInitScript((picked) => localStorage.setItem("zm:color-scheme:anon", picked), scheme);
        const found: string[] = [];
        const check = async (accent: string) => {
          await eachTab(page, view, async (tab) => {
            const findings = await audit(page);
            const where = tab ? `${accent} ${tab}` : accent;
            found.push(...describe(findings.violations.filter(blocking)).map((f) => `${where}: ${f}`));
            const minor = describe(findings.violations.filter((f) => !blocking(f)));
            if (minor.length > 0) info.annotations.push({ type: "minor", description: `${where}: ${minor.join("; ")}` });
            // contrast axe couldn't decide (text over a gradient, an overlap): reported for a look by eye
            const unsure = describe(undecided(findings));
            if (unsure.length > 0) info.annotations.push({ type: "contrast to check", description: `${where}: ${unsure.join("; ")}` });
          });
        };
        for (const accent of accentsFor(preset)) {
          await show(page, view, preset, scheme, accent);
          await check(accent);
        }
        // the page's own default accent: audited, and the sign-off's screenshots
        await show(page, view, preset, scheme);
        await check("default");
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
      await page.emulateMedia({ colorScheme: "light" });
      await show(page, view, "quartz", "light");
      const problems: string[] = [];
      await eachTab(page, view, async (tab) => {
        const where = tab || view.name;
        const wide = await page.evaluate(() => {
          const limit = document.documentElement.clientWidth;
          // inside a box that scrolls sideways (a wide table's scroll area) is fine; clipped away isn't
          const scrolls = (el: HTMLElement) => {
            for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
              if (["auto", "scroll"].includes(getComputedStyle(p).overflowX)) return true;
            }
            return false;
          };
          const over = [...document.querySelectorAll<HTMLElement>("body *")].filter((el) => {
            const r = el.getBoundingClientRect();
            // decoration (a moving background's rays, a chart's glow) is clipped by its own card, on purpose
            if (el.closest("[aria-hidden=true]")) return false;
            return r.width > 0 && r.right > limit + 1 && getComputedStyle(el).position !== "fixed" && !scrolls(el);
          });
          // report only the outermost offenders: their children overflow with them
          return over.filter((el) => !over.some((o) => o !== el && o.contains(el))).map((el) => `${el.tagName.toLowerCase()}.${el.className}`.slice(0, 120));
        });
        const scroll = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
        if (scroll > 0) problems.push(`${where}: the page scrolls ${scroll}px sideways`);
        problems.push(...wide.map((w) => `${where}: ${w} runs off the screen`));
        await page.screenshot({ path: info.outputPath(`${[view.name, tab, width].filter(Boolean).join("-")}.png`), fullPage: true });
      });
      expect(problems).toEqual([]);
    });
  }
}

// Issue 730: 1024 px is the narrowest page with a side column, so the list beside it has the least room.
test("a list beside a side column at 1024px: no number breaks inside, and its cards keep their room", async ({ page }, info) => {
  await page.setViewportSize({ width: 1024, height: 900 });
  await page.goto("/dev/layouts?new=beside");
  await expect(page.getByRole("heading", { name: "48 sites" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Open sites by stage" })).toBeVisible();
  await settle(page);
  const { numbers, broken, narrowest } = await page.evaluate(() => {
    const main = document.querySelector<HTMLElement>("[data-region=main]") as HTMLElement;
    const texts = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
    const found: Text[] = [];
    while (texts.nextNode()) if (/^\s*[₹$€]?[\d.,]*\d%?\s*$/.test(texts.currentNode.textContent ?? "")) found.push(texts.currentNode as Text);
    const lines = (t: Text) => {
      const range = document.createRange();
      range.selectNodeContents(t);
      return new Set([...range.getClientRects()].map((r) => Math.round(r.top))).size;
    };
    const cards = [...main.querySelectorAll<HTMLElement>(".zl-site")].map((c) => c.getBoundingClientRect().width);
    return { numbers: found.length, broken: found.filter((t) => lines(t) > 1).map((t) => t.textContent), narrowest: Math.min(...cards) };
  });
  await page.screenshot({ path: info.outputPath("beside-1024.png"), fullPage: true });
  expect(numbers).toBeGreaterThan(5);
  expect(broken).toEqual([]);
  expect(narrowest).toBeGreaterThan(260);
});

// Motion (S3-37), in a real browser: jsdom runs no CSS.
const [uiView, standardView] = VIEWS as [View, View];

test("layout-standard: blocks rise in, in page order, each --zm-stagger after the one before", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto("/dev/layouts");
  await standardView.drawn(page);
  const delays = await page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>(".zm-enter")].map((el) => getComputedStyle(el).animationDelay),
  );
  expect(delays.slice(0, 3)).toEqual(["0s", "0.04s", "0.08s"]);
});

// motion.css shortens transitions to 0.01ms, not 0, so transitionend still fires (Mantine's Collapse waits on it)
test("prefers-reduced-motion: nothing animates and no transition lasts longer than 0.01 ms", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  for (const view of [uiView, standardView]) {
    await page.goto(view.path);
    await view.drawn(page);
    const moving = await page.evaluate(() => {
      // in whole microseconds: "1e-05s" (0.01 ms) is 10, without float noise
      const longest = (list: string) => Math.max(...list.split(",").map((s) => Math.round((Number.parseFloat(s) || 0) * 1e6)));
      // A 0.01 ms transition may be caught at its start (the dev server injects some CSS after the
      // first paint, which starts one on every element): it's the one motion.css allows, not motion.
      const running = document
        .getAnimations()
        .filter((a) => a.playState === "running")
        .filter((a) => !(a instanceof CSSTransition) || Number(a.effect?.getComputedTiming().duration) > 0.01)
        .map((a) => (a instanceof CSSAnimation ? a.animationName : `${a.constructor.name} ${(a as CSSTransition).transitionProperty}`));
      const slow = [...document.querySelectorAll<HTMLElement>("body *")]
        .filter((el) => longest(getComputedStyle(el).transitionDuration) > 10)
        .map((el) => `${el.tagName.toLowerCase()}.${el.className}`.slice(0, 80));
      return { running, slow };
    });
    expect(moving, view.path).toEqual({ running: [], slow: [] });
  }
});

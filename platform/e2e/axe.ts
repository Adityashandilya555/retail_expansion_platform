// axe-core in a real browser (design QA, S2-19, #59): WCAG 2.x A and AA, colour contrast included,
// which jsdom can't compute. Shared by design/ (the dev previews) and the live pages of tests/ (look, import).
import { expect, type Page, type TestInfo } from "@playwright/test";
import { createRequire } from "node:module";

const AXE = createRequire(import.meta.url).resolve("axe-core/axe.min.js");

export type Finding = { id: string; impact: string | null; help: string; nodes: { target: string[] }[] };
/** `violations`: what axe found wrong. `incomplete`: what it couldn't decide, e.g. text contrast over
 * a gradient or an overlapping element: never dropped silently (see `undecided`). */
export type Audit = { violations: Finding[]; incomplete: Finding[] };

/** Mantine's transitions (tabs, accordion, notifications) and the fonts settle before anything is
 * measured. Blocks fading in (S3-37) are part-transparent until done, and axe would measure their
 * contrast mid-fade; loops (a skeleton's shimmer) never finish, so only finite animations are awaited. */
export async function settle(page: Page): Promise<void> {
  await page.waitForLoadState("networkidle");
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(300);
  await page.evaluate(() =>
    Promise.all(
      document
        .getAnimations()
        .filter((a) => a.effect?.getComputedTiming().iterations !== Infinity)
        .map((a) => a.finished.catch(() => undefined)),
    ),
  );
}

/** axe's WCAG 2.x A/AA results on the page as it stands. */
export async function audit(page: Page): Promise<Audit> {
  await page.addScriptTag({ path: AXE });
  return page.evaluate(async () => {
    type Raw = Finding & { nodes: { target: string[] }[] };
    const run = (window as unknown as { axe: { run: (c: Document, o: object) => Promise<{ violations: Raw[]; incomplete: Raw[] }> } }).axe.run;
    const { violations, incomplete } = await run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      resultTypes: ["violations", "incomplete"],
    });
    const plain = (fs: Raw[]) => fs.map(({ id, impact, help, nodes }) => ({ id, impact, help, nodes: nodes.map((n) => ({ target: n.target })) }));
    return { violations: plain(violations), incomplete: plain(incomplete) };
  });
}

/** What fails the check: a serious or critical finding. Moderate and minor ones are reported. */
export const blocking = (f: Finding) => f.impact === "serious" || f.impact === "critical";

/** Colour contrast axe couldn't decide: reported with the run, for a look by eye. */
export const undecided = (a: Audit) => a.incomplete.filter((f) => f.id === "color-contrast");

export const describe = (fs: Finding[]) => fs.map((f) => `${f.id} (${f.impact}): ${f.help} at ${f.nodes.map((n) => n.target.join(" ")).join(", ")}`);

export const SCHEMES = ["light", "dark"] as const;
export type Scheme = (typeof SCHEMES)[number];

/** A live page's serious findings (a spec fails on any), its screenshot filed under `name` for the
 * sign-off (platform/docs/design-qa.md), minor findings and undecided contrast as annotations. The
 * page must be in `scheme`: a preference the user saved would otherwise win over the emulated one. */
export async function check(page: Page, info: TestInfo, name: string, scheme: Scheme): Promise<string[]> {
  await expect(page.locator("html")).toHaveAttribute("data-mantine-color-scheme", scheme);
  await settle(page);
  await page.screenshot({ path: info.outputPath(`${name}.png`), fullPage: true });
  const findings = await audit(page);
  const minor = describe(findings.violations.filter((f) => !blocking(f)));
  if (minor.length > 0) info.annotations.push({ type: "minor", description: `${name}: ${minor.join("; ")}` });
  const unsure = describe(undecided(findings));
  if (unsure.length > 0) info.annotations.push({ type: "contrast to check", description: `${name}: ${unsure.join("; ")}` });
  return describe(findings.violations.filter(blocking)).map((f) => `${name}: ${f}`);
}

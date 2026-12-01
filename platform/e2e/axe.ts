// axe-core in a real browser (design QA, S2-19, #59): WCAG 2.x A and AA, colour contrast included,
// which jsdom can't compute. Shared by design/ (the dev previews) and tests/look.spec.ts (live pages).
import type { Page } from "@playwright/test";
import { createRequire } from "node:module";

const AXE = createRequire(import.meta.url).resolve("axe-core/axe.min.js");

export type Finding = { id: string; impact: string | null; help: string; nodes: { target: string[] }[] };

/** axe's WCAG 2.x A/AA findings on the page as it stands. */
export async function audit(page: Page): Promise<Finding[]> {
  await page.addScriptTag({ path: AXE });
  return page.evaluate(async () => {
    const run = (window as unknown as { axe: { run: (c: Document, o: object) => Promise<{ violations: Finding[] }> } }).axe.run;
    const { violations } = await run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] },
      resultTypes: ["violations"],
    });
    return violations.map(({ id, impact, help, nodes }) => ({ id, impact, help, nodes: nodes.map((n) => ({ target: n.target })) }));
  });
}

/** What fails the check: a serious or critical finding. Moderate and minor ones are reported. */
export const blocking = (f: Finding) => f.impact === "serious" || f.impact === "critical";

export const describe = (fs: Finding[]) => fs.map((f) => `${f.id} (${f.impact}): ${f.help} at ${f.nodes.map((n) => n.target.join(" ")).join(", ")}`);

// Pointing at a block in a preview (issue 740): its name, as a person says it to the assistant. Only a preview loads this.
import type { PointedBlock } from "@zm/blocks";
import { notifyInfo } from "@zm/ui";
import { CONSOLE, type AppUi } from "./session";

/** To the console's frame around this preview (apps/console LivePreview.tsx): the name of the block pressed, for its "Change something". */
export const BLOCK_MESSAGE = "zm:preview-block";

const PLACE: Record<string, string> = { hero: "top", aside: "side" };
const NTH = ["1st", "2nd", "3rd"];

/** A block as a person names it to the assistant: "Legal page, side, 2nd: Due diligence results (case_chart)". */
export function sayBlock(at: PointedBlock, ui: AppUi): string {
  const page = ui.pages.find((p) => p.key === at.page);
  const flow = ui.flows.find((f) => f.key === page?.flow);
  const name = ui.nav.find((n) => n.page === at.page)?.label ?? (page?.layout === "case" ? flow?.case_label : undefined) ?? at.page;
  const nth = NTH[at.index] ?? `${at.index + 1}th`;
  return `${name} page, ${PLACE[at.region] ?? at.region}, ${nth}: ${at.title ? `${at.title} (${at.block})` : at.block}`;
}

/** What was pressed goes to the clipboard; where the browser refuses that, it is shown to copy by hand. */
export function copyName(at: PointedBlock, ui: AppUi) {
  const said = sayBlock(at, ui);
  if (window.parent !== window) window.parent.postMessage({ type: BLOCK_MESSAGE, said }, CONSOLE);
  navigator.clipboard.writeText(said).then(
    () => notifyInfo("Copied", said),
    () => notifyInfo("Copy this", said),
  );
}

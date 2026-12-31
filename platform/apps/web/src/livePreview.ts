// A preview that stays open while its draft is edited (issue 740). The console frames the client app and hands it a new
// token before the old one ends; each side takes a message only from the other's address and window.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useSyncExternalStore } from "react";
import { CONSOLE, previewState, renewPreview, watchPreview, type AppUi, type PreviewState } from "./session";
import type { PointedBlock } from "@zm/blocks";

/** How often a preview, and only a preview, asks whether the draft changed while it is on screen. */
export const PREVIEW_POLL_MS = 3000;
/** The console's message with the next token, and this app's when it has none left (apps/console LivePreview.tsx). */
export const TOKEN_MESSAGE = "zm:preview-token";
export const ENDED_MESSAGE = "zm:preview-ended";
/** The name of the block a person pressed, for the console's "Change something". */
export const BLOCK_MESSAGE = "zm:preview-block";

/** This tab's preview, null outside one. In the console's frame it takes each next token, and asks for one once it ended
 * (a reload, or a laptop that slept). */
export function useLivePreview(): PreviewState {
  const queries = useQueryClient();
  const state = useSyncExternalStore(watchPreview, previewState);
  const inside = state !== null;
  const ended = state?.status === "ended";
  useEffect(() => {
    if (!inside) return;
    function take(e: MessageEvent<unknown>) {
      if (e.origin !== CONSOLE || e.source !== window.parent) return;
      const { type, token } = (e.data ?? {}) as { type?: unknown; token?: unknown };
      if (type !== TOKEN_MESSAGE || typeof token !== "string") return;
      const was = previewState()?.status;
      renewPreview(token);
      if (was === "ended") void queries.invalidateQueries();
    }
    window.addEventListener("message", take);
    return () => window.removeEventListener("message", take);
  }, [inside, queries]);
  useEffect(() => {
    if (ended && window.parent !== window) window.parent.postMessage({ type: ENDED_MESSAGE }, CONSOLE);
  }, [ended]);
  return state;
}

export function tellBlock(said: string) {
  if (window.parent !== window) window.parent.postMessage({ type: BLOCK_MESSAGE, said }, CONSOLE);
}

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

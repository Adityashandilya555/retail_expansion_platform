// A preview that stays open while its draft is edited (issue 740). The console frames the client app and hands it a new
// token before the old one ends; each side takes a message only from the other's address and window.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useSyncExternalStore } from "react";
import { CONSOLE, previewState, renewPreview, tellConsole, watchPreview, type PreviewState } from "./session";

/** How often a preview, and only a preview, asks whether the draft changed while it is on screen. */
export const PREVIEW_POLL_MS = 3000;
/** The console's message with the next token, and this app's when it has none left (apps/console LivePreview.tsx). */
export const TOKEN_MESSAGE = "zm:preview-token";
export const ENDED_MESSAGE = "zm:preview-ended";
/** And that it took one: without an answer the console says what is set wrong. */
export const TAKEN_MESSAGE = "zm:preview-token-taken";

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
      tellConsole({ type: TAKEN_MESSAGE });
      if (was === "ended") void queries.invalidateQueries();
    }
    window.addEventListener("message", take);
    return () => window.removeEventListener("message", take);
  }, [inside, queries]);
  useEffect(() => {
    if (ended) tellConsole({ type: ENDED_MESSAGE });
  }, [ended]);
  return state;
}

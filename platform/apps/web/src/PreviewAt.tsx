// Tells the console's frame around a preview which screen it shows (issue 740), so that Looks right passes what the
// person has in front of them: the screen, the persona and the draft it was drawn from. Loaded lazily, by previews only.
import { useIsFetching, useQuery } from "@tanstack/react-query";
import { caseQuery } from "@zm/blocks";
import { useEffect } from "react";
import { useLocation } from "react-router";
import { CONSOLE, api, type AppUi } from "./session";

export const AT_MESSAGE = "zm:preview-at";

/** The case or the page an address of the app shows. */
export function shownAt(pathname: string, search: string, home: string | undefined): { code: string } | { screen: string | null } {
  const [first = "", second = "", third = ""] = pathname.split("/").slice(2).map(decodeURIComponent); // after "/app"
  if (!first) return { screen: home ? `page:${home}` : null };
  if (first === "open") return { screen: second === "start" ? `start:${third}` : null }; // the others are on their way to a case
  if (first !== "cases") return { screen: second ? null : `page:${first}` };
  const task = new URLSearchParams(search).get("task");
  return task ? { screen: `step:${task.split("~")[0] ?? ""}` } : { code: second };
}

export default function PreviewAt({ ui, as, home }: { ui: AppUi; as: string; home: string | undefined }) {
  const { pathname, search } = useLocation();
  const at = shownAt(pathname, search, home);
  const code = "code" in at ? at.code : null;
  const found = useQuery({ ...caseQuery(api, code ?? ""), enabled: code !== null });
  const screen = "screen" in at ? at.screen : found.data ? `case:${found.data.flow}` : null;
  // an edit asks everything on the page again: it is drawn once that has come
  const loading = useIsFetching({ predicate: (q) => q.queryKey[0] !== "ui" }) > 0;
  const draft = loading ? null : (ui.release.digest ?? null);
  useEffect(() => {
    if (window.parent !== window) window.parent.postMessage({ type: AT_MESSAGE, screen, as, draft }, CONSOLE);
  }, [screen, as, draft]);
  return null;
}

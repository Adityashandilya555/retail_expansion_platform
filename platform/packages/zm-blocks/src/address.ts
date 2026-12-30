// What people pick on a page's lists, kept in its address (issue 750). A pick belongs to one list: the page's first
// keeps the plain names (`?stage=legal`), so a page with one list has the links it always had; a further one puts its
// flow before them (`?vendor.stage=kyc`, a second list of the same flow `?vendor.2.stage=kyc`). Blocks ask here; none
// reads the address itself.
import { useSearchParams } from "react-router";
import { flowOf } from "./cases";
import type { AppUi, UiPage } from "./registry";

type List = { props: unknown; flow: string | undefined; prefix: string };

/** The page's lists that keep picks (`case_table`), in the page's order. */
function listsOf(page: UiPage, ui: AppUi): List[] {
  const seen = new Map<string | undefined, number>();
  return Object.values(page.regions ?? {})
    .flat()
    .filter((ref) => ref.block === "case_table")
    .map((ref, i) => {
      const flow = flowOf(ui, (ref.props as { flow?: string } | undefined)?.flow)?.key;
      const n = (seen.get(flow) ?? 0) + 1;
      seen.set(flow, n);
      return { props: ref.props, flow, prefix: i === 0 ? "" : n === 1 ? `${flow}.` : `${flow}.${n}.` };
    });
}

/** What the list drawn with `props` puts before its names. */
export const prefixOf = (page: UiPage, ui: AppUi, props: unknown): string => listsOf(page, ui).find((l) => l.props === props)?.prefix ?? "";

/** The prefix of the list a number about `flow` acts on: the first of that flow; undefined when the page has none. */
export const prefixFor = (page: UiPage, ui: AppUi, flow: string): string | undefined => listsOf(page, ui).find((l) => l.flow === flow)?.prefix;

/** Every list's prefix. */
export const prefixesOn = (page: UiPage, ui: AppUi): string[] => listsOf(page, ui).map((l) => l.prefix);

/** One list's names in the address. */
export function picksIn(params: URLSearchParams, prefix: string) {
  return {
    get: (name: string) => params.get(prefix + name),
    getAll: (name: string) => params.getAll(prefix + name),
    set: (name: string, value: string) => params.set(prefix + name, value),
    append: (name: string, value: string) => params.append(prefix + name, value),
    delete: (name: string) => params.delete(prefix + name),
  };
}
export type Picks = ReturnType<typeof picksIn>;

/** Reads the lists' picks (`of`), and changes one list's, or several at once (two changes in a row would each start from
 * the same address), leaving everything else in it. */
export function usePicks() {
  const [params, setParams] = useSearchParams();
  return {
    of: (prefix: string): Pick<Picks, "get" | "getAll"> => picksIn(params, prefix),
    change: (edits: { list: string; edit: (picks: Picks) => void }[]) =>
      edits.length > 0 &&
      setParams(
        (p) => {
          for (const { list, edit } of edits) edit(picksIn(p, list));
          return p;
        },
        { replace: true },
      ),
  };
}

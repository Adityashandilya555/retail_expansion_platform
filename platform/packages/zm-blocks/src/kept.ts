// A search's words and filters, kept in the page's address (issue 734), so Back and a copied link bring them back; also
// the words of a table's own search box, which is a search with no filters (`WORDS`). By
// case_table's names: `stage=<key>`, `f_<field>=<id>`; the search's own are `q` (its words), `state` (open, completed, …:
// `status` is the business status there) and a range, `f_<field>=<from>..<to>`.
import { useCallback, useEffect, useRef, useState } from "react";
import type { SearchSource, SearchState } from "../library/search/finder";
import { late, usePicks, type Late, type Picks } from "./address";
import { filterParam } from "./cases";

export const NOTHING_PICKED: SearchState = { words: "", picked: {}, ranges: {} };
/** Words alone, with nothing to filter by. */
export const WORDS: Pick<SearchSource, "fields"> = { fields: [] };

/** The name a field's filter has in the address. */
export const nameOf = (field: string) => (field === "stage" ? "stage" : field === "status" ? "state" : filterParam(field));

/** What the address says, by the search's own fields; what it can't read is no filter. */
export function read(picks: Pick<Picks, "get">, { fields }: Pick<SearchSource, "fields">): SearchState {
  const state: SearchState = { words: picks.get("q") ?? "", picked: {}, ranges: {} };
  for (const f of fields) {
    const said = picks.get(nameOf(f.key));
    if (!said) continue;
    if (f.kind === "choice") state.picked[f.key] = f.ids?.get(said) ?? said;
    else {
      const [lo, hi, more] = said.split("..").map(Number);
      if (lo !== undefined && hi !== undefined && more === undefined && lo <= hi) state.ranges[f.key] = [lo, hi];
    }
  }
  return state;
}

/** The names and values a state is kept under; null: not there. */
export function written(state: SearchState, { fields }: Pick<SearchSource, "fields">): [string, string | null][] {
  return [
    ["q", state.words.trim() || null],
    ...fields.map((f): [string, string | null] => {
      if (f.kind === "number") return [nameOf(f.key), state.ranges[f.key]?.join("..") ?? null];
      const label = state.picked[f.key];
      return [nameOf(f.key), label ? ([...(f.ids ?? [])].find(([, name]) => name === label)?.[0] ?? label) : null];
    }),
  ];
}

/** Long enough that a word being typed isn't written letter by letter, nor a slider step by step: a browser refuses too many
 * changes at once. */
const PAUSE = 300;

/** The state of the search whose names start with `prefix`, and how to change it: a choice is in the address at once, words
 * and a range when the typing or the sliding pauses, or when the page is left (`save`, and any link). A link followed or Back while the page stays open is
 * read again. */
export function useKept(prefix: string, source: Pick<SearchSource, "fields">): [SearchState, (next: (was: SearchState) => SearchState) => void, () => void] {
  const picks = usePicks();
  const said = read(picks.of(prefix), source);
  const key = JSON.stringify(written(said, source));
  const [state, setState] = useState(said);
  const [seen, setSeen] = useState(key);
  const [wrote, setWrote] = useState<string | null>(null);
  if (key !== seen) {
    setSeen(key);
    setWrote(null);
    if (key !== wrote) setState(said); // not our own words, which may have grown since
  }
  // the same address may name an option otherwise once more cases are here: a link's record, by its id until one has it
  const names = JSON.stringify(said.picked);
  const [named, setNamed] = useState(names);
  if (names !== named) {
    setNamed(names);
    if (key === seen) setState((s) => ({ ...s, picked: said.picked }));
  }
  const now = useRef({ state, picks, key, source });
  useEffect(() => {
    now.current = { state, picks, key, source };
  });
  const waits = useRef<{ typed: Late; timer?: ReturnType<typeof setTimeout> }>(undefined);
  const forget = useCallback(() => {
    clearTimeout(waits.current?.timer);
    if (waits.current) late.delete(waits.current.typed);
  }, []);
  const save = useCallback(() => {
    if (waits.current && late.has(waits.current.typed)) now.current.picks.change([]);
  }, []);
  useEffect(() => {
    // before the link is followed: after it, the address is another page's
    const leaving = (e: MouseEvent) => e.target instanceof Element && e.target.closest("a[href]") && save();
    document.addEventListener("click", leaving, true);
    return () => {
      document.removeEventListener("click", leaving, true);
      forget();
    };
  }, [save, forget]);
  const change = useCallback(
    (next: (was: SearchState) => SearchState) => {
      const was = now.current.state;
      const to = next(was);
      now.current.state = to;
      setState(to);
      forget();
      const typed: Late = {
        list: prefix,
        edit: (p) => written(now.current.state, now.current.source).forEach(([name, value]) => (value === null ? p.delete(name) : p.set(name, value))),
        take: () => {
          clearTimeout(waits.current?.timer);
          const { state: is } = now.current;
          // a link or Back came in between: it says otherwise. Another name for what is picked is no change
          if (is.words !== to.words || is.ranges !== to.ranges) return false;
          const as = JSON.stringify(written(is, now.current.source));
          if (as === now.current.key) return false;
          setWrote(as);
          return true;
        },
      };
      late.add(typed);
      waits.current = { typed };
      if (to.picked === was.picked && to !== NOTHING_PICKED) waits.current.timer = setTimeout(save, PAUSE);
      else save();
    },
    [prefix, save, forget],
  );
  return [state, change, save];
}

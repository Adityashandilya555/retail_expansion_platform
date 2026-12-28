// The one search bar, wherever something is searched: a field that turns words into filters.
import { Search, X } from "lucide-react";
import { useId, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Beam, useRounds } from "./Beam";
import { useOwnColours } from "./Ground";

/** A filter the words can become: its name, what it filters ("City"), how many it finds, and its picture or icon. */
export type SearchOption = { key: string; label: string; group: string; count?: number; art?: ReactNode };
export type SearchToken = { key: string; label: string; art?: ReactNode };

export function SearchBar({
  label,
  hint,
  value,
  onChange,
  tokens = [],
  onDrop,
  options = [],
  onPick,
  onClear,
  found,
  size = "full",
  menu = "Filters",
}: {
  /** What it searches, for assistive tech: "Search the sites". */
  label: string;
  hint: string;
  value: string;
  onChange: (words: string) => void;
  /** The filters already chosen, in the field. */
  tokens?: SearchToken[];
  onDrop?: (key: string) => void;
  /** What the words could become, the likeliest first. */
  options?: SearchOption[];
  onPick?: (key: string) => void;
  onClear: () => void;
  /** "19 sites", at the end of the field. */
  found?: string;
  /** `full` on a page, `slim` in the top bar, `rail` in a narrow column. */
  size?: "full" | "slim" | "rail";
  /** What the menu lists, for assistive tech. */
  menu?: string;
}) {
  const own = useOwnColours();
  const [open, setOpen] = useState(false);
  const [moved, setMoved] = useState<number | null>(null); // where the arrows or the pointer went
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  const { run, again } = useRounds<HTMLDivElement>(false);
  const shown = open && options.length > 0;
  // words choose the first match by themselves; an empty field chooses nothing until someone moves in the menu
  const at = moved === null ? (value.trim() ? 0 : -1) : Math.min(moved, options.length - 1);
  const close = () => {
    setMoved(null);
    setOpen(false);
  };
  const pick = (option: SearchOption | undefined) => {
    if (!option) return;
    onPick?.(option.key);
    close(); // what it chose is what to look at now; typing or an arrow key opens the menu again
    input.current?.focus();
  };
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setOpen(true);
      if (options.length > 0) setMoved(e.key === "ArrowDown" ? (at + 1) % options.length : (at > 0 ? at : options.length) - 1);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (shown && at >= 0) pick(options[at]);
      else close();
    } else if (e.key === "Escape") {
      if (shown) close();
      else onChange("");
    } else if (e.key === "Backspace" && !value) {
      const last = tokens.at(-1);
      if (last) onDrop?.(last.key);
    }
  };
  return (
    <div className="zk zk-search" data-size={size} style={own} onBlur={(e) => !e.currentTarget.contains(e.relatedTarget) && close()}>
      <Search className="zk-search-icon" size={size === "slim" ? 17 : 20} strokeWidth={1.9} aria-hidden />
      {tokens.map((t) => (
        <button
          key={t.key}
          type="button"
          className="zk-token"
          aria-label={`Remove ${t.label}`}
          onClick={() => {
            onDrop?.(t.key);
            input.current?.focus();
          }}
        >
          {t.art}
          {t.label}
          <X size={13} aria-hidden />
        </button>
      ))}
      <input
        ref={input}
        role="combobox"
        aria-label={label}
        aria-expanded={shown}
        aria-controls={id}
        aria-autocomplete="list"
        aria-activedescendant={shown && at >= 0 ? `${id}-${at}` : undefined}
        autoComplete="off"
        spellCheck={false}
        placeholder={tokens.length > 0 ? "Add more" : hint}
        value={value}
        onChange={(e) => {
          onChange(e.currentTarget.value);
          setMoved(null);
          setOpen(true);
        }}
        onFocus={() => {
          setOpen(true);
          again();
        }}
        onClick={() => setOpen(true)}
        onKeyDown={onKeyDown}
      />
      {(value !== "" || tokens.length > 0) && (
        <button
          type="button"
          className="zk-search-clear"
          aria-label="Clear the search"
          onClick={() => {
            onClear();
            setMoved(null);
            input.current?.focus();
          }}
        >
          <X size={15} aria-hidden />
        </button>
      )}
      {found && (
        <span className="zk-search-found" aria-live="polite">
          {found}
        </span>
      )}
      <Beam run={run} />
      <ul className="zk-menu" role="listbox" id={id} aria-label={menu} hidden={!shown}>
        {shown &&
          options.map((o, i) => (
            <li
              key={o.key}
              id={`${id}-${i}`}
              role="option"
              aria-selected={i === at}
              onPointerDown={(e) => {
                e.preventDefault(); // keeps the focus in the field
                pick(o);
              }}
              onPointerEnter={() => setMoved(i)}
            >
              {o.art && <span className="zk-thumb">{o.art}</span>}
              <strong>{o.label}</strong>
              <small>{o.group}</small>
              {o.count !== undefined && <b>{o.count}</b>}
            </li>
          ))}
      </ul>
    </div>
  );
}

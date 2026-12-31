// The search of a page: one bar and one set of filters, laid out four ways. Which one is decided by `pickSearch`.
import { VisuallyHidden } from "@mantine/core";
import { Num } from "@zm/ui";
import { Backdrop, FilterChips, Ground, KitButton, Lit, RangeFilter, SearchBar, type ChipOption, type KitGround, type SearchOption } from "@zm/ui/kit";
import { ArrowLeft, CircleDot, Hammer, MapPin, SlidersHorizontal, Store, Tag, X, type LucideIcon } from "lucide-react";
import { useState, type ReactNode } from "react";
import { CityPhoto, cityOf } from "../photos/photos";
import "../library.css";
import type { SearchSettings } from "../settings";
import { countText, found, has, sayNumber, tally, type ChoiceField, type Finder, type NumberField, type SearchRow } from "./finder";

const ICONS: Record<string, LucideIcon> = { city: MapPin, stage: Store, status: Tag, trade: Hammer };
const iconOf = (f: ChoiceField) => ICONS[f.key] ?? (f.place ? MapPin : CircleDot);

type Props = {
  settings: SearchSettings;
  finder: Finder;
  /** Opens a row: rows then show in the menu while words are typed, and lists link to them. */
  onOpen?: (row: SearchRow) => void;
  /** How the found rows are drawn: a list or cards unless given, nothing with null (the page draws them itself). */
  show?: ((rows: SearchRow[]) => ReactNode) | null;
};

const choices = (f: Finder, keys: string[]) => keys.flatMap((k) => f.source.fields.filter((x): x is ChoiceField => x.key === k && x.kind === "choice"));
const rangeOf = (f: Finder, key: string | undefined) => f.source.fields.find((x): x is NumberField => x.key === key && x.kind === "number");
const groundOf = (s: SearchSettings): KitGround => (s.style === "bold" ? "bold" : "light");
const capital = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

const Dot = ({ city, photos }: { city: string; photos: boolean }) => <span className="zl-dot">{photos ? <CityPhoto city={city} /> : <span className="zl-photo zl-weave" />}</span>;

/** What an option filters; a city found by another name or its state says which: "City, West Bengal" for "beng". */
function whyFound(field: ChoiceField, option: string, words: string): string {
  const city = field.place && words && !option.toLowerCase().includes(words) ? cityOf(option) : undefined;
  const by = city && [...city.also, city.state].find((name) => name.toLowerCase().includes(words));
  return by ? `${field.label}, ${by}` : field.label;
}

/** The bar with its menu, for any size. */
export function Bar({ settings, finder: f, onOpen, size = "full" }: Omit<Props, "show"> & { size?: "full" | "slim" | "rail" }) {
  const { state, source } = f;
  const photos = settings.photos === "city";
  const words = state.words.trim().toLowerCase();
  const fields = choices(f, settings.filters);
  const free = fields.filter((x) => !state.picked[x.key]);
  const every = free.flatMap((x) => {
    const n = tally(source, { ...state, words: "" }, x.key);
    return x.options.filter((o) => n[o]).map((o) => ({ x, o, n: n[o] ?? 0 }));
  });
  const likely = words
    ? every.filter(({ x, o }) => o.toLowerCase().includes(words) || (x.place && source.rows.some((r) => has(r, x.key, o) && r.words.split(" ").some((w) => w.startsWith(words) && !r.title.toLowerCase().includes(w))))).slice(0, onOpen ? 4 : 6)
    : free.slice(0, 2).flatMap((x) => every.filter((e) => e.x === x).sort((a, b) => b.n - a.n).slice(0, 3));
  const rows = words && onOpen ? f.rows.slice(0, 3) : [];
  const options: SearchOption[] = [
    ...likely.map(({ x, o, n }) => {
      const Icon = iconOf(x);
      return { key: `f:${x.key}:${o}`, label: o, group: whyFound(x, o, words), count: n, art: x.place && photos ? <CityPhoto city={o} /> : <Icon size={17} strokeWidth={1.9} aria-hidden /> };
    }),
    ...rows.map((r) => ({ key: `r:${r.key}`, label: r.title, group: r.note ?? r.key, art: photos ? <CityPhoto city={r.city} of={r.key} /> : <Store size={17} strokeWidth={1.9} aria-hidden /> })),
  ];
  // a column's own filters show what is chosen: only elsewhere is it in the field too
  const tokens = size === "rail" ? [] : fields.flatMap((x) => {
    const v = state.picked[x.key];
    const Icon = iconOf(x);
    return v ? [{ key: x.key, label: v, art: x.place && photos ? <Dot city={v} photos /> : <Icon size={14} aria-hidden /> }] : [];
  });
  return (
    <SearchBar
      size={size}
      label={`Search the ${source.many}`}
      hint={settings.hint ?? `${capital(fields.map((x) => x.label.toLowerCase()).slice(0, 2).join(", "))}${fields.length > 0 ? " or name" : "Name"}`}
      value={state.words}
      onChange={f.type}
      tokens={tokens}
      onDrop={f.drop}
      options={options}
      onPick={(key) => {
        const option = likely.find(({ x, o }) => key === `f:${x.key}:${o}`);
        const row = rows.find((r) => key === `r:${r.key}`);
        if (option) f.take(option.x.key, option.o);
        else if (row) onOpen?.(row);
      }}
      onClear={f.clear}
      found={size === "rail" ? undefined : countText(source, f.rows.length)}
    />
  );
}

function Filter({ finder: f, field, photos, most = 6, bare }: { finder: Finder; field: ChoiceField; photos: boolean; most?: number; bare?: boolean }) {
  const n = tally(f.source, f.state, field.key);
  // cities by how much there is of each; anything with an order of its own (stages) keeps it
  const order = field.place ? [...field.options].sort((a, b) => (n[b] ?? 0) - (n[a] ?? 0)) : field.options;
  const options: ChipOption[] = order.map((o) => ({ value: o, label: o, count: n[o] ?? 0, ...(field.place && photos && { art: <Dot city={o} photos /> }) }));
  return <FilterChips label={field.label} options={options} value={f.state.picked[field.key]} onChange={(v) => f.put(field.key, v)} most={most} bare={bare} />;
}

function Range({ finder: f, field }: { finder: Finder; field: NumberField }) {
  const values = found(f.source, f.state, field.key).flatMap((r) => (typeof r.values[field.key] === "number" ? [r.values[field.key] as number] : []));
  return <RangeFilter label={field.label} min={field.min} max={field.max} step={field.step} value={f.state.ranges[field.key]} values={values} format={(n) => sayNumber(field, n)} onChange={(v) => f.range(field.key, v)} />;
}

const Nothing = ({ finder: f }: { finder: Finder }) => (
  <p className="zl-none">
    Nothing matches.
    {f.any && (
      <KitButton kind="line" size="sm" onClick={f.clear}>
        Clear everything
      </KitButton>
    )}
  </p>
);

/** Found rows as a list: a picture, the name and note, and where it stands. */
export function FoundRows({ rows, photos, onOpen }: { rows: SearchRow[]; photos: boolean; onOpen?: (row: SearchRow) => void }) {
  return (
    <ul className="zl-rows">
      {rows.map((r) => {
        const inside = (
          <>
            <span className="zk-thumb">
              {photos ? <CityPhoto city={r.city} of={r.key} /> : <Store size={18} strokeWidth={1.8} aria-hidden />}
            </span>
            <span className="zl-row-text">
              <strong>{r.title}</strong>
              {r.note && <small>{r.note}</small>}
            </span>
            {r.side && <em>{r.side}</em>}
          </>
        );
        return (
          <li key={r.key}>
            {onOpen ? (
              <button type="button" className="zl-row" onClick={() => onOpen(r)}>
                {inside}
              </button>
            ) : (
              <span className="zl-row">{inside}</span>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function OneLine({ settings, finder: f, onOpen, show }: Props) {
  const photos = settings.photos === "city";
  const first = choices(f, settings.filters)[0];
  return (
    <Ground on={groundOf(settings)} className="zl-one">
      <Backdrop kind={settings.background ?? "flickering_grid"} pattern={settings.pattern} strength="soft" />
      <h2 className="zl-title">{settings.title ?? `Find a ${f.source.one}`}</h2>
      <Bar settings={settings} finder={f} onOpen={onOpen} />
      {first && <Filter finder={f} field={first} photos={photos} most={5} bare />}
      {show !== null &&
        (f.rows.length === 0 ? (
          <Nothing finder={f} />
        ) : show ? (
          show(f.rows)
        ) : (
          <Ground className="zl-sheet">
            <FoundRows rows={f.rows.slice(0, 4)} photos={photos} onOpen={onOpen} />
          </Ground>
        ))}
    </Ground>
  );
}

function FilterRail({ settings, finder: f, onOpen, show }: Props) {
  const photos = settings.photos === "city";
  const number = rangeOf(f, settings.range);
  const [all, setAll] = useState(false);
  // on a phone the results come first: the filters wait behind a button (library.css shows it there only)
  const [filters, setFilters] = useState(false);
  const most = 6;
  const n = f.rows.length;
  const chosen = f.source.fields.flatMap((x) => {
    const range = f.state.ranges[x.key];
    const v = x.kind === "choice" ? f.state.picked[x.key] : range && `${sayNumber(x, range[0])} to ${sayNumber(x, range[1])}`;
    return v ? [{ key: x.key, v }] : [];
  });
  return (
    <div className="zl-rail-fit">
      <Ground className="zl-rail">
        <Ground on={groundOf(settings)} className="zl-rail-side">
          <Bar settings={settings} finder={f} size="rail" />
          <KitButton className="zl-rail-open" kind="soft" leftSection={<SlidersHorizontal size={16} aria-hidden />} aria-expanded={filters} onClick={() => setFilters(!filters)}>
            {filters ? "Hide filters" : chosen.length > 0 ? `Filters, ${chosen.length} on` : "Filters"}
          </KitButton>
          <div className="zl-rail-filters" data-open={filters || undefined}>
            {number && <Range finder={f} field={number} />}
            {choices(f, settings.filters).map((x) => (
              <Filter key={x.key} finder={f} field={x} photos={photos} most={x.options.length > 8 ? 5 : 8} />
            ))}
          </div>
        </Ground>
        <div className="zl-rail-main">
          <div className="zl-rail-top">
            <h2 className="zl-title" aria-live="polite">
              <Num value={n} animate ff="heading" /> {n === 1 ? f.source.one : f.source.many}
            </h2>
            {chosen.map((c) => (
              <button key={c.key} type="button" className="zk-token" aria-label={`Remove ${c.v}`} onClick={() => f.drop(c.key)}>
                {c.v}
                <X size={13} aria-hidden />
              </button>
            ))}
            {f.any && (
              <KitButton kind="bare" size="sm" onClick={f.clear}>
                Clear
              </KitButton>
            )}
          </div>
          {n === 0 ? (
            <Nothing finder={f} />
          ) : show ? (
            show(f.rows)
          ) : (
            show !== null && (
              <>
                <ul className="zl-cards">
                  {(all ? f.rows : f.rows.slice(0, most)).map((r) => (
                    <li key={r.key}>
                      <Lit aria-label={r.title}>
                        <FoundRows rows={[r]} photos={photos} onOpen={onOpen} />
                      </Lit>
                    </li>
                  ))}
                </ul>
                {n > most && (
                  <KitButton kind="line" onClick={() => setAll(!all)}>
                    {all ? "Show fewer" : `Show all ${n}`}
                  </KitButton>
                )}
              </>
            )
          )}
        </div>
      </Ground>
    </div>
  );
}

function PhotoSearch({ settings, finder: f, onOpen, show }: Props) {
  const { source, state } = f;
  const photos = settings.photos === "city";
  const fields = choices(f, settings.filters);
  const main = fields.find((x) => x.place) ?? source.fields.find((x): x is ChoiceField => x.kind === "choice" && !!x.place) ?? fields[0];
  const [near, setNear] = useState<string | undefined>();
  if (!main) return <OneLine settings={settings} finder={f} onOpen={onOpen} show={show} />;
  const rest = fields.filter((x) => x !== main);
  const n = tally(source, state, main.key);
  const shown = main.options.filter((o) => n[o]).sort((a, b) => (n[b] ?? 0) - (n[a] ?? 0));
  const open = state.picked[main.key];
  const behind = open ?? (near && n[near] ? near : shown[0]);
  const status = rest[0];
  const split = status ? tally(source, state, status.key) : {};
  const top = status?.options.filter((o) => split[o]).sort((a, b) => (split[b] ?? 0) - (split[a] ?? 0)).slice(0, 2) ?? [];
  const part = source.rows.length ? Math.round((f.rows.length / source.rows.length) * 100) : 0;
  const photosAndFilters = (
    <Ground on={groundOf(settings)} className="zl-places" data-open={open ? "" : undefined}>
      <div className="zl-places-back" aria-hidden>
        {main.options.filter((o) => o === behind || o === near).map((o) => (
          <span key={o} data-on={o === behind || undefined}>
            {photos ? <CityPhoto city={o} /> : <span className="zl-photo zl-weave" />}
          </span>
        ))}
      </div>
      <div className="zl-places-glass" aria-hidden />
      <div className="zl-places-bar">
        <Bar settings={settings} finder={f} onOpen={onOpen} />
      </div>
      {open ? (
        <div className="zl-places-one" key={open}>
          <KitButton kind="bare" size="sm" leftSection={<ArrowLeft size={15} aria-hidden />} onClick={() => f.drop(main.key)}>
            All cities
          </KitButton>
          <h2 className="zl-title">{open}</h2>
          <dl className="zl-facts">
            <div>
              <dt>{capital(source.many)}</dt>
              <dd>
                <Num value={f.rows.length} animate ff="heading" />
              </dd>
            </div>
            {top.map((o) => (
              <div key={o}>
                <dt>{o}</dt>
                <dd>
                  <Num value={split[o] ?? 0} animate ff="heading" />
                </dd>
              </div>
            ))}
          </dl>
          <div>
            <div className="zl-share">
              <i style={{ transform: `scaleX(${part / 100})` }} />
            </div>
            <p className="zl-quiet">{`${part}% of all ${countText(source, source.rows.length)}`}</p>
          </div>
          {status && <Filter finder={f} field={status} photos={photos} />}
        </div>
      ) : (
        <div className="zl-places-all">
          <div className="zl-places-side">
            {settings.title && <h2 className="zl-title">{settings.title}</h2>}
            {rest.map((x) => (
              <Filter key={x.key} finder={f} field={x} photos={photos} />
            ))}
          </div>
          <div className="zl-places-main">
            <p className="zk-label">{main.options.length === shown.length ? "Cities" : `${shown.length} ${shown.length === 1 ? "city" : "cities"}`}</p>
            {f.rows.length === 0 && <Nothing finder={f} />}
            <ul className="zl-strip">
              {shown.map((o) => (
                <li key={o}>
                  <button type="button" className="zl-place" onPointerEnter={(e) => e.pointerType !== "touch" && setNear(o)} onFocus={() => setNear(o)} onClick={() => f.put(main.key, o)}>
                    <span className="zl-place-art">{photos ? <CityPhoto city={o} /> : <span className="zl-photo zl-weave" />}</span>
                    <strong>{o}</strong>
                    <small>{countText(source, n[o] ?? 0)}</small>
                  </button>
                </li>
              ))}
            </ul>
            {show === undefined && <FoundRows rows={f.rows.slice(0, 3)} photos={photos} onOpen={onOpen} />}
          </div>
        </div>
      )}
      {open && (
        <div className="zl-places-other" role="group" aria-label="Other cities">
          {shown.slice(0, 9).map((o) => (
            <button key={o} type="button" title={o} aria-pressed={o === open} onClick={() => f.take(main.key, o)}>
              {photos ? <CityPhoto city={o} /> : <span className="zl-photo zl-weave" />}
              <VisuallyHidden>{`${o}, ${countText(source, n[o] ?? 0)}`}</VisuallyHidden>
            </button>
          ))}
        </div>
      )}
    </Ground>
  );
  if (!show) return photosAndFilters;
  return (
    <div className="zl-places-found">
      {photosAndFilters}
      {f.rows.length > 0 ? show(f.rows) : open && <Nothing finder={f} />}
    </div>
  );
}

/** For the app's top bar: the slim bar alone. */
const TopBar = ({ settings, finder, onOpen }: Props) => <Bar settings={settings} finder={finder} onOpen={onOpen} size="slim" />;

const LAYOUTS = { one_line: OneLine, photo_search: PhotoSearch, filter_rail: FilterRail, top_bar: TopBar };
/** Draws the search the settings ask for. */
export function SearchBlock(props: Props) {
  const Layout = LAYOUTS[props.settings.layout];
  return <Layout {...props} />;
}

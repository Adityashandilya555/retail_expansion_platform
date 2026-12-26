// Spotlight (sample): one big control at the top of a page. It splits a page's cases by one of their fields (city,
// format, stage…), shows the split as a town where every window is a case, and picking a part narrows the whole page.
// The photo is the client's own picture of that part, when it has one; the town stays when it hasn't.
import { ActionIcon, Autocomplete, Button, Group, Menu, Paper, SegmentedControl, Select, Text, Title, UnstyledButton } from "@mantine/core";
import { kpiToneVariables, motionOff, Num, useMotionLevel } from "@zm/ui";
import { useMantineTheme } from "@mantine/core";
import { ChevronDown, Search, TriangleAlert, X } from "lucide-react";
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import "./spotlight.css";

export type Photo = { src: string; alt: string; credit?: string; focal?: string };
/** One part: its cases, and whether each is done and is let through by the page's other filters. */
export type Part = { key: string; items: { key: string; done: boolean; shown: boolean }[]; photo?: Photo };
export type Figure = { key: string; label: string; value: number | null; currency?: boolean; on?: boolean; onPick?: () => void };

const CHIPS = 6;
const TOWERS = 12;
const vars = (v: Record<string, string | number>) => v as CSSProperties;
const count = (p: Part) => p.items.filter((x) => x.shown).length;

/** The largest in the middle of town, the next on either side of it, and so on outwards. Past what fits, the smallest
 * stay in the menu, but the picked one is always there. */
function asTown(parts: Part[], picked: string | null): { part: Part; rank: number }[] {
  const town: { part: Part; rank: number }[] = [];
  parts.filter((p, i) => i < TOWERS || p.key === picked).forEach((part, rank) => (rank % 2 ? town.push({ part, rank }) : town.unshift({ part, rank })));
  return town;
}

function Town({ parts, picked, away, onPick }: { parts: Part[]; picked: string | null; away: boolean; onPick: (key: string) => void }) {
  const cols = parts.length > 5 ? 3 : 6;
  const floors = Math.max(...parts.map((p) => Math.ceil(p.items.length / cols)), 1);
  return (
    <div className="sp-town" data-away={away || undefined} data-many={parts.length > 7 || undefined} style={vars({ "--floors": floors, "--cols": cols })}>
      {asTown(parts, picked).map(({ part, rank }) => (
        <UnstyledButton
          key={part.key}
          className="sp-tower"
          data-part={part.key}
          data-rank={rank}
          data-dim={(picked !== null && picked !== part.key) || undefined}
          aria-pressed={picked === part.key}
          tabIndex={away ? -1 : 0}
          aria-label={`${part.key}, ${count(part)} sites`}
          onClick={() => onPick(part.key)}
          style={vars({ "--i": rank })}
        >
          <span className="sp-n">{count(part)}</span>
          <span className="sp-roof" data-kind={rank % 3} />
          <span className="sp-block">
            {part.items.map((x, i) => (
              <i key={x.key} data-done={x.done || undefined} data-off={!x.shown || undefined} style={x.done ? vars({ "--p": `${((i * 7 + rank * 5) % 11) * 0.6}s` }) : undefined} />
            ))}
          </span>
          <span className="sp-name">{part.key}</span>
        </UnstyledButton>
      ))}
    </div>
  );
}

export function Spotlight({
  title,
  all,
  parts,
  picked,
  onPick,
  by,
  figures,
  total,
  progress,
}: {
  title: string;
  /** What the whole is called: "All cities". */
  all: string;
  /** The largest first. */
  parts: Part[];
  picked: string | null;
  onPick: (key: string | null) => void;
  by: ReactNode;
  figures: Figure[];
  total: number;
  progress: { value: number; of: number; text: string };
}) {
  const theme = useMantineTheme();
  const level = useMotionLevel();
  const art = useRef<HTMLDivElement>(null);
  const [from, setFrom] = useState("inset(100% 40% 0 40% round 8px)");
  const part = parts.find((p) => p.key === picked);
  // the picked one always has its chip, the rest are in the menu
  const first = parts.slice(0, CHIPS);
  const chips = part && !first.includes(part) ? [...first.slice(0, CHIPS - 1), part] : first;
  const more = parts.filter((p) => !chips.includes(p));
  const everything = parts.reduce((n, p) => n + count(p), 0);

  const pick = (key: string | null) => {
    // the photo opens out of the building it belongs to
    const box = art.current?.getBoundingClientRect();
    const tower = key === null ? null : [...(art.current?.querySelectorAll<HTMLElement>("[data-part]") ?? [])].find((e) => e.dataset.part === key)?.querySelector(".sp-block")?.getBoundingClientRect();
    if (box && tower && tower.width > 0)
      setFrom(`inset(${Math.round(tower.top - box.top)}px ${Math.round(box.right - tower.right)}px ${Math.round(box.bottom - tower.bottom)}px ${Math.round(tower.left - box.left)}px round 6px)`);
    onPick(key === picked ? null : key);
  };
  const chip = (key: string | null, label: string, n: number) => (
    <UnstyledButton key={label} className="sp-chip" aria-pressed={picked === key} onClick={() => pick(key)}>
      {label} <span>{n}</span>
    </UnstyledButton>
  );

  return (
    <Paper withBorder component="section" aria-label={title} className="sp" data-still={motionOff(level) || undefined} data-photo={part?.photo ? "" : undefined} style={vars(kpiToneVariables(theme, "plain") as Record<string, string>)}>
      <div className="sp-say">
        <Group justify="space-between" gap="xs">
          <Text fw={600}>{title}</Text>
          {by}
        </Group>
        <div className="sp-chips" role="group" aria-label={title}>
          {chip(null, "All", everything)}
          {chips.map((p) => chip(p.key, p.key, count(p)))}
          {more.length > 0 && (
            <Menu position="bottom-start" shadow="md">
              <Menu.Target>
                <UnstyledButton className="sp-chip">
                  {more.length} more <ChevronDown size={14} aria-hidden />
                </UnstyledButton>
              </Menu.Target>
              <Menu.Dropdown>
                {more.map((p) => (
                  <Menu.Item key={p.key} rightSection={<Text size="xs" c="dimmed">{count(p)}</Text>} onClick={() => pick(p.key)}>
                    {p.key}
                  </Menu.Item>
                ))}
              </Menu.Dropdown>
            </Menu>
          )}
        </div>
        <div key={picked ?? ""} className="sp-head">
          <Title order={2} className="sp-title">
            {picked ?? all}
          </Title>
          <Text c="dimmed">
            <Num value={total} /> sites{part && `, ${Math.round((part.items.length / parts.reduce((n, p) => n + p.items.length, 0)) * 100)}% of the total`}
          </Text>
        </div>
        <div className="sp-figures">
          {figures.map((f) => {
            const inside = (
              <>
                <span className="sp-label">{f.label}</span>
                <span className="sp-value">
                  <Num value={f.value} currency={f.currency} ff="heading" animate />
                </span>
              </>
            );
            return f.onPick ? (
              <UnstyledButton key={f.key} className="sp-figure" aria-pressed={!!f.on} onClick={f.onPick}>
                {inside}
              </UnstyledButton>
            ) : (
              <div key={f.key} className="sp-figure">
                {inside}
              </div>
            );
          })}
        </div>
        <div>
          <div className="sp-track">
            <span style={{ transform: `scaleX(${progress.of ? progress.value / progress.of : 0})` }} />
          </div>
          <Text size="sm" c="dimmed" mt={6}>
            {progress.text}
          </Text>
        </div>
      </div>
      <div className="sp-art" ref={art}>
        <Town parts={parts} picked={picked} away={!!part?.photo} onPick={pick} />
        {!part?.photo && (
          <Text size="xs" c="dimmed" className="sp-key">
            <i data-done="" /> opened <i /> on the way. Each window is one site.
          </Text>
        )}
        {part?.photo && (
          <figure key={part.key} className="sp-photo" style={vars({ "--from": from })}>
            <img src={part.photo.src} alt={part.photo.alt} style={{ objectPosition: part.photo.focal }} />
          </figure>
        )}
        {part?.photo?.credit && <span className="sp-credit">Photo: {part.photo.credit} / Unsplash</span>}
      </div>
    </Paper>
  );
}

export type Pickable = { key: string; label: string; options: string[]; value: string | null; onPick: (v: string | null) => void };

/** The page's search and filters, right under the spotlight; it stays in reach while the list scrolls. */
export function FilterBar({
  query,
  onQuery,
  suggestions,
  onSuggestion,
  selects,
  overdue,
  onOverdue,
  picked,
  onUnpick,
  shown,
  total,
  onClear,
}: {
  query: string;
  onQuery: (q: string) => void;
  /** Parts first (picking one picks it in the spotlight), then cases. */
  suggestions: { group: string; items: string[] }[];
  /** True: the suggestion was a part, so the search box empties again. */
  onSuggestion: (value: string) => boolean;
  selects: Pickable[];
  overdue: boolean;
  onOverdue: () => void;
  picked: string | null;
  onUnpick: () => void;
  shown: number;
  total: number;
  onClear: (() => void) | null;
}) {
  const edge = useRef<HTMLDivElement>(null);
  const [stuck, setStuck] = useState(false);
  const took = useRef(false);
  useEffect(() => {
    if (!edge.current || typeof IntersectionObserver !== "function") return;
    const watch = new IntersectionObserver(([e]) => e && setStuck(!e.isIntersecting && e.boundingClientRect.top < 80), { rootMargin: "-72px 0px 0px 0px" });
    watch.observe(edge.current);
    return () => watch.disconnect();
  }, []);
  return (
    <>
      {/* leaves the screen when the bar starts to stick */}
      <div ref={edge} className="sp-edge" aria-hidden />
      <Paper withBorder className="sp-bar" role="search" aria-label="Find sites" data-stuck={stuck || undefined}>
        {stuck && picked && (
          <Button size="sm" rightSection={<X size={14} aria-hidden />} onClick={onUnpick} aria-label={`${picked}: show all again`}>
            {picked}
          </Button>
        )}
        <Autocomplete
          className="sp-search"
          aria-label="Search"
          placeholder="Search a city, a site or a code"
          leftSection={<Search size={16} aria-hidden />}
          rightSection={
            query ? (
              <ActionIcon variant="subtle" color="gray" size="sm" aria-label="Clear the search" onClick={() => onQuery("")}>
                <X size={14} aria-hidden />
              </ActionIcon>
            ) : null
          }
          limit={7}
          data={query.trim() ? suggestions : []}
          value={query}
          onOptionSubmit={(v) => {
            took.current = onSuggestion(v);
          }}
          onChange={(v) => {
            onQuery(took.current ? "" : v);
            took.current = false;
          }}
        />
        {selects.map((s) => (
          <Select key={s.key} className="sp-select" aria-label={s.label} placeholder={s.label} clearable data={s.options} value={s.value} onChange={s.onPick} />
        ))}
        <Button variant={overdue ? "filled" : "default"} leftSection={<TriangleAlert size={15} aria-hidden />} aria-pressed={overdue} onClick={onOverdue}>
          Overdue
        </Button>
        <Text size="sm" c="dimmed" className="sp-count" aria-live="polite">
          {shown === total ? `${total} sites` : `${shown} of ${total} sites`}
        </Text>
        {onClear && (
          <Button variant="subtle" size="sm" onClick={onClear}>
            Clear all
          </Button>
        )}
      </Paper>
    </>
  );
}

/** Which field the spotlight splits by. */
export const SplitBy = ({ value, options, onChange }: { value: string; options: { value: string; label: string }[]; onChange: (v: string) => void }) => (
  <SegmentedControl size="xs" aria-label="Split by" value={value} onChange={onChange} data={options} />
);

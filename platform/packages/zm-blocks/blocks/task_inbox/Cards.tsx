// task_inbox's `view: cards` (v3): one card per case, drawn with the design library, so it loads only for a page that asks for it.
import { Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { CaughtUp, dayText, StatusPill } from "@zm/ui";
import { KitButton, KitTabs, Lit } from "@zm/ui/kit";
import { CalendarClock, ClipboardCheck, ListTodo, OctagonPause } from "lucide-react";
import { useId, useState, type CSSProperties } from "react";
import { Link } from "react-router";
import { cityIn } from "../../library/cards/SiteCard";
import { photoUrl } from "../../library/photos/files";
import { cityOf, CityPhoto, PhotoFiles } from "../../library/photos/photos";
import "../../library/library.css";
import { tasksQuery, useBlocksApi } from "../../src/api";
import { Failed, Loading, PRIORITY, useCases, type CaseRow } from "../../src/cases";
import type { AppUi } from "../../src/registry";
import { askedApart, byUrgency, levelOf, missing, taskName, taskPath, type TaskItem } from "./order";

const TABS = {
  next: { label: "Next", icon: ListTodo, none: "Nothing is waiting for you" },
  approvals: { label: "Approvals", icon: ClipboardCheck, none: "No approvals are waiting for you" },
  blocked: { label: "Blocked", icon: OctagonPause, none: "Nothing is blocked" },
  later: { label: "Later", icon: CalendarClock, none: "Nothing put aside for later" },
} as const;
type Tab = keyof typeof TABS;
const KEYS = Object.keys(TABS) as Tab[];
const MOST = 6; // cards before "Show all"
const LINES = 3; // tasks on a card

type Work = { code: string; row?: CaseRow; held: boolean; tasks: TaskItem[] };

/** The user's work, a card per case with what to do there, the most urgent first: what to do next, what waits for their
 * decision, what is blocked (on hold, or details are missing) and what they put aside. */
export default function WorkCards({ scope, flow, ui }: { scope: "mine" | "team"; flow?: string; ui: AppUi }) {
  const api = useBlocksApi();
  const headingId = useId();
  const [now] = useState(() => Date.now());
  const [picked, setPicked] = useState<Tab | null>(null);
  const [all, setAll] = useState(false);
  const tasks = useQuery(tasksQuery(api, scope, flow));
  // with one flow, the request the page's other blocks make anyway
  const cases = useCases(flow ?? (ui.flows.length === 1 ? ui.flows[0]?.key : undefined));
  if (tasks.isError) return <Failed message="Couldn't load your tasks." onRetry={() => void tasks.refetch()} />;
  if (tasks.isPending) return <Loading />;

  // without the cases the cards still say what to do: they only miss the names and photos
  const rows = new Map(cases.data?.rows.map((c) => [c.code, c]));
  // each says it: the cases may not be here (another flow's, or an older one), and a held case may have no task of theirs
  const held = new Set([...tasks.data.rows.filter((t) => t.on_hold).map((t) => t.case_code), ...[...rows.values()].filter((c) => c.on_hold).map((c) => c.code)]);
  const tabOf = (t: TaskItem): Tab => {
    if (missing(t) || held.has(t.case_code)) return "blocked"; // nothing can be submitted on hold
    if (t.follow_up && Date.parse(t.follow_up) > now) return "later";
    return t.decision ? "approvals" : "next";
  };
  const work = Object.fromEntries(KEYS.map((k) => [k, new Map<string, Work>()])) as Record<Tab, Map<string, Work>>;
  const cardOf = (tab: Tab, code: string) => {
    const card = work[tab].get(code) ?? { code, row: rows.get(code), held: held.has(code), tasks: [] };
    work[tab].set(code, card);
    return card;
  };
  for (const t of [...tasks.data.rows].sort(byUrgency)) cardOf(tabOf(t), t.case_code).tasks.push(t);
  for (const code of held) cardOf("blocked", code);

  const tab = picked ?? KEYS.find((k) => work[k].size > 0) ?? "next";
  const cards = [...work[tab].values()];
  const stageName = (t: TaskItem) => ui.flows.find((f) => f.key === t.flow)?.stages.find((s) => s.key === t.stage)?.name;
  return (
    <Stack component="section" aria-labelledby={headingId} gap="md">
      <div className="zl-list-top">
        <Title order={2} size="h4" id={headingId}>
          {tasks.data.scope === "team" ? "Team queue" : "My work"}
        </Title>
        <KitTabs
          size="sm"
          label="Which work"
          value={tab}
          onChange={(k) => {
            setPicked(k as Tab);
            setAll(false);
          }}
          tabs={KEYS.map((key) => ({ key, label: TABS[key].label, icon: TABS[key].icon, count: work[key].size }))}
        />
      </div>
      {cards.length === 0 && (
        <Stack align="center" gap="xs" py="lg">
          {tab === "next" && <CaughtUp />}
          <Text c="dimmed">{TABS[tab].none}</Text>
        </Stack>
      )}
      <PhotoFiles value={photoUrl}>
        <ul className="zl-cards" data-of="work" aria-label={TABS[tab].label}>
          {(all ? cards : cards.slice(0, MOST)).map((c, i) => (
            <li key={c.code} className="zm-enter" style={{ "--i": Math.min(i, 8) } as CSSProperties}>
              <WorkCard work={c} now={now} stageName={stageName} />
            </li>
          ))}
        </ul>
      </PhotoFiles>
      {cards.length > MOST && (
        <KitButton kind="line" size="sm" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${cards.length}`}
        </KitButton>
      )}
    </Stack>
  );
}

function WorkCard({ work: { code, row, held, tasks }, now, stageName }: { work: Work; now: number; stageName: (t: TaskItem) => string | undefined }) {
  const city = row && cityIn(row);
  const title = row?.title || code;
  const more = tasks.length - LINES;
  return (
    <Lit className="zl-site zl-work" aria-label={title === code ? code : `${title}, ${code}`}>
      <div className="zl-site-art">
        <CityPhoto city={city} of={code} />
        {held && (
          <span className="zl-site-marks">
            <StatusPill tone="warning">On hold</StatusPill>
          </span>
        )}
      </div>
      <div className="zl-site-in">
        <div>
          <h3 className="zl-name">{title}</h3>
          <p className="zl-quiet">{[title !== code && code, cityOf(city)?.name].filter(Boolean).join(", ")}</p>
        </div>
        {tasks.length > 0 ? (
          <ul className="zl-work-tasks">
            {tasks.slice(0, LINES).map((t) => (
              <li key={t.id}>
                <Link to={taskPath(t)}>
                  <strong>{taskName(t)}</strong>
                  <small>{missing(t) ? "Details are missing" : (askedApart(t) ?? stageName(t))}</small>
                  <Due task={t} now={now} />
                </Link>
              </li>
            ))}
          </ul>
        ) : (
          <p className="zl-quiet">Nothing can be submitted until it resumes.</p>
        )}
        <Link className="zl-work-all" to={`/app/cases/${encodeURIComponent(code)}${tasks.length > 0 ? "?tab=tasks" : ""}`}>
          {more > 0 ? `${more} more here` : `Open ${title}`}
        </Link>
      </div>
    </Lit>
  );
}

function Due({ task: t, now }: { task: TaskItem; now: number }) {
  const [tone, label] = PRIORITY[levelOf(t)];
  const late = !!t.due && Date.parse(t.due) < now;
  if (!t.due && label === "Normal") return null;
  return (
    <span className="zl-pills">
      {label !== "Normal" && <StatusPill tone={tone}>{label}</StatusPill>}
      {t.due && <StatusPill tone={late ? "closed" : "queued"}>{late ? "Overdue" : `Due ${dayText(t.due)}`}</StatusPill>}
    </span>
  );
}

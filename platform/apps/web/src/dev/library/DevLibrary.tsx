// /dev/library (dev server only, never in production builds): the design library in example pages of the real app frame,
// then piece by piece. `?page=home|sites|cities|site|backgrounds|colours|signin|pieces`, `&preset=`, `&accent=`, `&scheme=` as elsewhere.
import { PasswordInput, SimpleGrid, Stack, Text, TextInput, UnstyledButton, useMantineColorScheme } from "@mantine/core";
import { KpiCard, kpiTemplate, type KpiData } from "@zm/blocks/kpis";
import {
  Bar,
  BLENDS,
  Board,
  casesSource,
  Chart,
  CityPhoto,
  cityOf,
  factsOf,
  PATTERN_USES,
  PhotoFiles,
  pickSearch,
  SearchBlock,
  SiteCards,
  TaskCards,
  TaskList,
  useFinder,
  type Blend,
  type ChartSettings,
  type SearchSettings,
  type SiteCardSettings,
  type Task,
} from "@zm/blocks/library";
import { AppFrame, notifyInfo, PageHeader, StageTracker, ZmProvider, type KpiTone, type ZmClientLook } from "@zm/ui";
import { Backdrop, BACKDROPS, DITHER_PATTERNS, FilterChips, Ground, KitButton, KitIconButton, KitTabs, type BackdropKind, type BackdropSettings, type KitGround } from "@zm/ui/kit";
import { sampleUi } from "@zm/blocks/test";
import { Building2, FileText, House, LayoutGrid, MapPinned, Palette, Plus, Settings2, Sparkles, Store } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { MemoryRouter, useNavigate } from "react-router";
import { byCity, fitOut, flow, NOW, opened, reached, reasons, sites, spend, tasksOf } from "./samples";
import { Colours } from "./Colours";
import { Choice, sentence, words } from "./parts";
import "./library.css";

const FILES = import.meta.glob<string>("../../../../../packages/zm-blocks/library/photos/*.webp", { query: "?url", import: "default", eager: true });
const URLS = new Map(Object.entries(FILES).map(([path, url]) => [path.split("/").at(-1), url]));
const photoUrl = (file: string) => URLS.get(file);

/** What a button here would do. */
const say = (text: string) => notifyInfo("Preview", text);

const PAGES = { home: House, sites: Store, cities: MapPinned, site: Building2, backgrounds: Sparkles, colours: Palette, pieces: LayoutGrid, signin: Settings2 };
const NAMES: Record<keyof typeof PAGES, string> = { home: "Home", sites: "Sites", cities: "Cities", site: "Indiranagar", backgrounds: "Backgrounds", colours: "Chart colours", pieces: "All pieces", signin: "Sign in" };
type PageKey = keyof typeof PAGES;
const FIELDS = ["city", "format", "rent"];
const source = casesSource(sites, flow, FIELDS);

const topBar: SearchSettings = { block: "search", layout: "top_bar", hint: "Site, city or stage", filters: ["city", "stage"], photos: "city", style: "light" };
const rail: SearchSettings = { block: "search", layout: "filter_rail", filters: ["city", "stage", "format"], range: "rent", photos: "city", style: "bold" };
const cities: SearchSettings = { block: "search", layout: "photo_search", filters: ["city", "stage", "format"], photos: "city", style: "bold" };
const oneLine: SearchSettings = { block: "search", layout: "one_line", filters: ["stage", "city"], photos: "city", style: "bold" };
const cards: SiteCardSettings = { block: "site_cards", photos: "city", subtitle: ["city", "format"], details: ["rent"], task: true };

const OPEN = sites.filter((s) => s.status === "open").length;
const LATE = sites.filter((s) => s.stages.some((x) => x.state === "open" && x.due_at && Date.parse(x.due_at) < NOW)).length;
const KPIS: { key: string; data: KpiData; tone?: KpiTone; delta?: { text: string; up: boolean; good: boolean } }[] = [
  { key: "case_pipeline", data: { value: OPEN, series: [11, 17, 20, 18, 19, 27, 26, 30, 29, 33, 35, 36, OPEN] }, delta: { text: "+6", up: true, good: true } },
  { key: "active_markets", data: { value: 12, of: 15 } },
  { key: "awaiting_approval", data: { value: 7, groups: [{ key: "legal", label: "Legal", value: 4 }, { key: "design", label: "Design", value: 2 }, { key: "finance", label: "Finance", value: 1 }] } },
  { key: "overdue_cases", data: { value: LATE, of: OPEN, series: [9, 8, 8, 7, 6, 6, 5] }, tone: "deep", delta: { text: "−3", up: false, good: true } },
];
function Kpis({ onOpen }: { onOpen: () => void }) {
  return KPIS.map(({ key, data, tone, delta }) => {
    const template = kpiTemplate(key);
    return (
      template && (
        <UnstyledButton key={key} h="100%" w="100%" display="block" onClick={onOpen}>
          <KpiCard template={template} data={data} tone={tone} delta={delta} opens />
        </UnstyledButton>
      )
    );
  });
}

type PageProps = { tasks: Task[]; go: (page: PageKey) => void };
const openedChart: ChartSettings = { block: "chart", design: "skyline", title: "Stores opened this year", value_label: "Opened", plan_label: "Plan", better: "more" };
const fitChart: ChartSettings = { block: "chart", design: "line", title: "Fit-out time", value_label: "Fit-out", unit: "days", better: "less" };
const spendChart: ChartSettings = { block: "chart", design: "terrace", title: "Spent on new stores", value_label: "Spent", plan_label: "Budget", format: { currency: true, compact: true }, better: "less" };
const reasonChart: ChartSettings = { block: "chart", design: "ranked", title: "Sites turned down", unit: "sites" };
const stepsChart: ChartSettings = { block: "chart", design: "steps", title: "Proposals that became stores" };
const mapChart: ChartSettings = { block: "chart", design: "map", title: "Sites", unit: "sites" };

function Home({ tasks, go }: PageProps) {
  const waiting = tasks.filter((t) => !t.later).length;
  return (
    <Board
      band={
        <Ground on="bold" className="dl-hero">
          <Backdrop kind="light_rays" />
          <div>
            <h1 className="zl-title">Good morning, Asha</h1>
            <p>{`${waiting} tasks are waiting and ${LATE} sites are overdue.`}</p>
          </div>
          <div className="dl-row">
            <KitButton kind="main" leftSection={<Plus size={16} aria-hidden />} onClick={() => say("Starts a site")}>
              Start a site
            </KitButton>
            <KitButton kind="line" onClick={() => go("sites")}>
              See all sites
            </KitButton>
          </div>
        </Ground>
      }
      tiles={Kpis({ onOpen: () => go("sites") })}
      main={
        <>
          <Chart settings={openedChart} data={opened} />
          <TaskList tasks={tasks} settings={{ block: "task_list", view: "rows", most: 5 }} now={NOW} />
        </>
      }
      side={
        <>
          <Chart settings={{ ...fitChart, tone: "solid" }} data={{ points: fitOut.points }} />
          <Chart settings={reasonChart} data={reasons} />
        </>
      }
    />
  );
}

const TABS = [
  { key: "open", label: "Active" },
  { key: "completed", label: "Open stores" },
  { key: "all", label: "All" },
];
function Sites({ tasks }: PageProps) {
  const [tab, setTab] = useState("open");
  const [view, setView] = useState<"photo" | "plain">("photo");
  const rows = useMemo(() => sites.filter((s) => tab === "all" || s.status === tab), [tab]);
  const here = useMemo(() => casesSource(rows, flow, FIELDS), [rows]);
  const finder = useFinder(here);
  const navigate = useNavigate();
  const byCode = new Map(rows.map((r) => [r.code, r]));
  return (
    <>
      <PageHeader
        title="Sites"
        tabs={<KitTabs label="Which sites" value={tab} onChange={setTab} tabs={TABS.map((t) => ({ ...t, count: sites.filter((s) => t.key === "all" || s.status === t.key).length }))} />}
        actions={
          <>
            <KitTabs size="sm" label="Cards" value={view} onChange={(v) => setView(v === "plain" ? "plain" : "photo")} tabs={[{ key: "photo", label: "Photos" }, { key: "plain", label: "Plain" }]} />
            <KitButton kind="main" leftSection={<Plus size={16} aria-hidden />} onClick={() => say("Starts a site")}>
              Start a site
            </KitButton>
          </>
        }
      />
      <SearchBlock
        settings={rail}
        finder={finder}
        onOpen={(r) => void navigate(`/app/cases/${r.key}`)}
        show={(found) => (
          <SiteCards rows={found.flatMap((r) => byCode.get(r.key) ?? [])} flow={flow} settings={{ ...cards, most: 12, ...(view === "plain" && { photos: "none" }) }} taskOf={(row) => tasks.find((t) => t.code === row.code)} />
        )}
      />
    </>
  );
}

function Cities() {
  const finder = useFinder(source);
  const left = new Set(finder.rows.map((r) => r.key));
  const rows = sites.filter((s) => left.has(s.code));
  return (
    <>
      <PageHeader title="Cities" description="What we have in each city. One filter changes everything below." />
      <Board
        band={<SearchBlock settings={cities} finder={finder} onOpen={(r) => say(`Opens ${r.title}`)} />}
        main={<Chart settings={{ ...mapChart, tone: "plain" }} data={{ points: byCity(rows) }} cityOf={(p) => cityOf(p.label)?.name ?? p.label} />}
        side={<Chart settings={stepsChart} data={{ points: reached(rows) }} />}
      />
    </>
  );
}

const row = sites.find((s) => s.title === "Indiranagar") ?? sites[0];
function Site({ tasks }: PageProps) {
  const [tab, setTab] = useState("tasks");
  if (!row) return null;
  const mine = tasks.slice(0, 3).map((t): Task => ({ ...t, code: row.code, site: row.title }));
  return (
    <Stack gap="lg">
      <Ground className="dl-site">
        <div className="dl-site-words">
          <div className="dl-row">
            <span className="zl-code">{row.code}</span>
          </div>
          <h1 className="zl-title">{row.title}</h1>
          <p className="zl-quiet">Bengaluru, High street</p>
          <StageTracker stages={row.stages.map((s) => ({ key: s.key, label: s.name, state: s.state, short: flow.stages.find((x) => x.key === s.key)?.short }))} />
          <div className="dl-row">
            <KitButton kind="main" onClick={() => say("Moves the site on")}>
              Move to next stage
            </KitButton>
            <KitButton kind="soft" onClick={() => say("Sets the priority")}>
              Set priority
            </KitButton>
            <KitButton kind="bare" onClick={() => say("Closes the site")}>
              Close site
            </KitButton>
          </div>
        </div>
        <div className="dl-site-art">
          <CityPhoto city="Bengaluru" of={row.code} />
        </div>
      </Ground>
      <KitTabs
        label="About this site"
        value={tab}
        onChange={setTab}
        tabs={[
          { key: "overview", label: "Overview" },
          { key: "tasks", label: "Tasks", count: mine.length },
          { key: "activity", label: "Activity" },
          { key: "documents", label: "Documents", count: 4, icon: FileText },
        ]}
      />
      <Board
        main={
          <>
            <TaskCards tasks={mine} now={NOW} strong />
            <Chart settings={spendChart} data={spend} />
          </>
        }
        side={
          <>
            <Ground className="zl-list">
              <h2 className="zl-heading">Details</h2>
              <dl className="zl-pairs">
                {[["City", "Bengaluru"], ["Type", "High street"], ["Rent per sq ft", "₹210"], ["Area", "1,850 sq ft"], ["Owner", "Private owner"]].map(([k, v]) => (
                  <div key={k}>
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </div>
                ))}
              </dl>
            </Ground>
            <Chart settings={{ ...fitChart, title: "Fit-out time in Bengaluru" }} data={{ points: fitOut.points }} />
          </>
        }
      />
    </Stack>
  );
}

function SignInCard() {
  const [state, setState] = useState<"idle" | "busy" | "done">("idle");
  return (
    <Ground className="dl-sign-card">
      <div>
        <h1 className="zl-title">Matrix Retail</h1>
        <p className="zl-quiet">Sign in to your workspace.</p>
      </div>
      <TextInput label="Email" defaultValue="asha@matrix-retail.demo" />
      <PasswordInput label="Password" defaultValue="password" />
      <KitButton
        kind="main"
        fullWidth
        state={state}
        doneLabel="Signed in"
        onClick={() => {
          setState("busy");
          setTimeout(() => setState("done"), 900);
          setTimeout(() => setState("idle"), 2800);
        }}
      >
        Sign in
      </KitButton>
    </Ground>
  );
}
const SignIn = () => (
  <Ground on="bold" className="dl-sign">
    <Backdrop kind="flickering_grid" strength="strong" />
    <SignInCard />
  </Ground>
);

const BACK_USE: Record<BackdropKind, string> = {
  flickering_grid: "Small squares that twinkle",
  dither: `Printed dots, in ${DITHER_PATTERNS.length} patterns`,
  light_rays: "Beams from above",
  ripple: "Rings around a centre",
  animated_grid: "Squares light up on a grid",
  interactive_grid: "A light wanders, then follows the pointer",
};
type Place = "band" | "sign_in";
/** Each background large, where it would be used, with the settings the agent may write. */
function Backgrounds() {
  const wanted = asked.get("background");
  const [set, setSet] = useState<Required<BackdropSettings>>({ kind: BACKDROPS.find((k) => k === wanted) ?? "light_rays", pattern: DITHER_PATTERNS.find((p) => p === asked.get("pattern")) ?? "dunes", strength: "medium", size: "medium", speed: "slow" });
  const [place, setPlace] = useState<Place>("band");
  const [on, setOn] = useState<KitGround>("bold");
  const pick = (kind: BackdropKind) => setSet({ ...set, kind });
  const choice = <K extends "strength" | "size" | "speed">(key: K, options: readonly Required<BackdropSettings>[K][]) => (
    <Choice label={sentence(key)}>
      <KitTabs size="sm" label={key} value={set[key]} onChange={(v) => setSet({ ...set, [key]: v })} tabs={words(options)} />
    </Choice>
  );
  return (
    <Stack gap="md">
      <PageHeader title="Backgrounds" description="One per page, behind a band or a whole page. Each keeps the words on it readable, in every look." />
      <div className="dl-choices">
        <Choice label="Where">
          <KitTabs size="sm" label="Where" value={place} onChange={(v) => setPlace(v === "sign_in" ? "sign_in" : "band")} tabs={[{ key: "band", label: "Page band" }, { key: "sign_in", label: "Sign in" }]} />
        </Choice>
        <Choice label="On">
          <KitTabs size="sm" label="On" value={on} onChange={(v) => setOn(v === "light" ? "light" : "bold")} tabs={words(["bold", "light"])} />
        </Choice>
        {choice("strength", ["soft", "medium", "strong"])}
        {choice("size", ["small", "medium", "large"])}
        {choice("speed", ["still", "slow", "lively"])}
      </div>
      <Ground on={on} className="dl-stage" data-place={place}>
        <Backdrop {...set} />
        {place === "sign_in" ? (
          <SignInCard />
        ) : (
          <div>
            <h2 className="zl-title">214 sites, 58 open for business</h2>
            <p>Mumbai and Pune lead. Nine stores opened in December, one more than planned.</p>
          </div>
        )}
      </Ground>
      <code className="dl-code">{JSON.stringify({ block: "background", ...set, pattern: set.kind === "dither" ? set.pattern : undefined })}</code>
      {set.kind === "dither" && (
        <SimpleGrid cols={{ base: 2, sm: 3, lg: 6 }} spacing="sm">
          {DITHER_PATTERNS.map((pattern) => (
            <button key={pattern} type="button" className="dl-pick" aria-pressed={pattern === set.pattern} onClick={() => setSet({ ...set, pattern })}>
              <Ground on={on} className="dl-back" data-size="small">
                <Backdrop kind="dither" pattern={pattern} size="small" />
              </Ground>
              <strong>{sentence(pattern)}</strong>
              <span>{PATTERN_USES[pattern]}</span>
            </button>
          ))}
        </SimpleGrid>
      )}
      <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }}>
        {BACKDROPS.map((kind) => (
          <button key={kind} type="button" className="dl-pick" aria-pressed={kind === set.kind} onClick={() => pick(kind)}>
            <Ground on={on} className="dl-back">
              <Backdrop kind={kind} size="small" />
            </Ground>
            <strong>{sentence(kind)}</strong>
            <span>{BACK_USE[kind]}</span>
          </button>
        ))}
      </SimpleGrid>
    </Stack>
  );
}
function Shelf({ title, about, children }: { title: string; about: string; children: ReactNode }) {
  return (
    <section>
      <h2 className="zl-title">{title}</h2>
      <Text c="dimmed" mb="md" maw="70ch">
        {about}
      </Text>
      {children}
    </section>
  );
}
function Buttons() {
  const [state, setState] = useState<"idle" | "busy" | "done">("idle");
  return (
    <div className="dl-row">
      <KitButton kind="main" onClick={() => say("Pressed")}>
        Submit
      </KitButton>
      <KitButton kind="go" onClick={() => say("Pressed")}>
        Open site
      </KitButton>
      <KitButton
        kind="soft"
        state={state}
        doneLabel="Taken"
        onClick={() => {
          setState("busy");
          setTimeout(() => setState("done"), 800);
          setTimeout(() => setState("idle"), 2400);
        }}
      >
        Take
      </KitButton>
      <KitButton kind="line" onClick={() => say("Pressed")}>
        Go back
      </KitButton>
      <KitButton kind="bare" onClick={() => say("Pressed")}>
        History
      </KitButton>
      <KitButton kind="main" disabled>
        Submit
      </KitButton>
      <KitButton kind="go" size="sm" onClick={() => say("Pressed")}>
        Open
      </KitButton>
      <KitIconButton aria-label="Add" onClick={() => say("Pressed")}>
        <Plus size={18} aria-hidden />
      </KitIconButton>
    </div>
  );
}
function Pieces({ tasks }: PageProps) {
  const finder = useFinder(source);
  const [tab, setTab] = useState("active");
  const [chip, setChip] = useState<string | undefined>("legal");
  const picked = pickSearch({ ...factsOf(source, ["city", "stage", "format"], "rent") });
  const chips = flow.stages.map((s) => ({ value: s.key, label: s.short ?? s.name, count: sites.filter((r) => r.stages.some((x) => x.key === s.key && x.state === "open")).length }));
  return (
    <Stack gap={48}>
      <Shelf title="Buttons" about="Five kinds, by what they do. The same shape and height as chips and tabs.">
        <SimpleGrid cols={{ base: 1, lg: 2 }}>
          <Ground className="dl-pad">
            <Buttons />
          </Ground>
          <Ground on="bold" className="dl-pad">
            <Buttons />
          </Ground>
        </SimpleGrid>
      </Shelf>
      <Shelf title="Tabs and chips" about="Tabs switch what is shown. Chips filter it, and each says how many it leaves.">
        <SimpleGrid cols={{ base: 1, lg: 2 }}>
          {(["light", "bold"] as const).map((on) => (
            <Ground key={on} on={on} className="dl-pad">
              <Stack>
                <KitTabs label={`Sites, ${on}`} value={tab} onChange={setTab} tabs={[{ key: "active", label: "Active", count: 40 }, { key: "done", label: "Completed", count: 8 }, { key: "rejected", label: "Rejected", count: 3 }]} />
                <FilterChips label="Stage" options={chips} value={chip} onChange={setChip} />
              </Stack>
            </Ground>
          ))}
        </SimpleGrid>
      </Shelf>
      <Shelf title="Search" about={`One bar, four layouts. For these sites the rule picks "${picked.layout.replace("_", " ")}". ${picked.why}`}>
        <Stack gap="lg">
          <SearchBlock settings={oneLine} finder={finder} onOpen={(r) => say(`Opens ${r.title}`)} />
          <SearchBlock settings={{ ...oneLine, style: "light", photos: "none" }} finder={finder} />
          <SearchBlock settings={{ ...cities, style: "light" }} finder={finder} />
          <SearchBlock settings={{ ...rail, style: "light" }} finder={finder} />
        </Stack>
      </Shelf>
      <Shelf title="Site cards" about="Code, status, stages, History and Open as today, with the city's photo and the person's next task.">
        <Stack gap="lg">
          <SiteCards rows={sites.slice(0, 4)} flow={flow} settings={cards} taskOf={(r) => tasks.find((t) => t.code === r.code)} />
          <SiteCards rows={sites.slice(4, 8)} flow={flow} settings={{ ...cards, photos: "none" }} taskOf={(r) => tasks.find((t) => t.code === r.code)} />
        </Stack>
      </Shelf>
      <Shelf title="Tasks" about="The likely action is a button. The rest is under More, always in the same order.">
        <Stack gap="lg">
          <TaskList tasks={tasks} settings={{ block: "task_list", view: "rows" }} now={NOW} />
          <TaskList tasks={tasks} settings={{ block: "task_list", title: "Next up", view: "cards", most: 4 }} now={NOW} />
        </Stack>
      </Shelf>
      <Shelf title="Charts" about="Six designs on the KPI cards' own panel and tones. Point at one, or use the arrow keys.">
        <SimpleGrid cols={{ base: 1, lg: 2 }} spacing="md">
          <Chart settings={openedChart} data={opened} />
          <Chart settings={stepsChart} data={{ points: reached(sites) }} />
          <Chart settings={{ ...fitChart, tone: "solid" }} data={fitOut} />
          <Chart settings={spendChart} data={spend} />
          <Chart settings={{ ...reasonChart, tone: "soft" }} data={reasons} />
          <Chart settings={{ ...openedChart, tone: "bright" }} data={opened} />
          <div className="dl-wide">
            <Chart settings={mapChart} data={{ points: byCity(sites) }} />
          </div>
        </SimpleGrid>
      </Shelf>
      <Shelf title="Chart colours" about="From the look, one accent, or a blend of two by name. Four fills.">
        <SimpleGrid cols={{ base: 1, lg: 2 }} spacing="md">
          <Chart settings={{ ...openedChart, fill: "fade", accent: "teal", title: "Fade, teal" }} data={opened} />
          <Chart settings={{ ...openedChart, fill: "focus", accent: "terracotta", title: "Focus, terracotta" }} data={opened} />
          {(Object.keys(BLENDS) as Blend[]).slice(0, 4).map((blend, i) => (
            <Chart key={blend} settings={{ ...(i % 2 ? reasonChart : openedChart), fill: "blend", blend, title: `Blend, ${blend}` }} data={i % 2 ? reasons : opened} />
          ))}
        </SimpleGrid>
      </Shelf>
      <Shelf title="Backgrounds" about="One per page, behind a band or a whole page. Still when out of sight or when nothing may move.">
        <SimpleGrid cols={{ base: 1, sm: 2, lg: 3 }}>
          {BACKDROPS.map((kind, i) => (
            <Ground key={kind} on={i % 2 ? "light" : "bold"} className="dl-back">
              <Backdrop kind={kind} />
              <span className="zl-heading">{sentence(kind)}</span>
            </Ground>
          ))}
        </SimpleGrid>
      </Shelf>
    </Stack>
  );
}

const asked = new URLSearchParams(window.location.search);
// a preset asked for comes with its own accent, as a client gets it
const look: ZmClientLook = asked.get("preset") ? { theme: asked.get("preset"), accent: asked.get("accent") } : { ...sampleUi.client, ...(asked.get("accent") && { accent: asked.get("accent") }) };
/** `?scheme=dark` for screenshots; else the look's own. */
function Scheme() {
  const { setColorScheme } = useMantineColorScheme();
  useEffect(() => {
    const scheme = asked.get("scheme");
    if (scheme === "light" || scheme === "dark") setColorScheme(scheme);
  }, [setColorScheme]);
  return null;
}

/** Outside `Frame`: one made in it would be a new component each time it draws, and lose the choices made on the page. */
const AskedColours = () => <Colours first={asked.get("set")} />;

function Frame() {
  const first = asked.get("page");
  const [page, setPage] = useState<PageKey>(first && first in PAGES ? (first as PageKey) : "home");
  const [taken, setTaken] = useState(() => new Set<string>());
  const tasks = useMemo(
    () =>
      tasksOf(taken, (id, did) => {
        if (did === "taken" || did === "released") setTimeout(() => setTaken((all) => new Set(did === "taken" ? [...all, id] : [...all].filter((x) => x !== id))), did === "taken" ? 1200 : 0);
        else say(`The task would be ${did}.`);
      }),
    [taken],
  );
  const finder = useFinder(source);
  const Page = { home: Home, sites: Sites, cities: Cities, site: Site, backgrounds: Backgrounds, colours: AskedColours, pieces: Pieces, signin: SignIn }[page];
  const go = (key: PageKey) => {
    setPage(key);
    window.scrollTo(0, 0);
  };
  if (page === "signin") return <Page tasks={tasks} go={go} />;
  return (
    <AppFrame
      clientName="Matrix Retail"
      nav={(Object.keys(PAGES) as PageKey[]).map((key) => ({ key, label: NAMES[key], icon: PAGES[key], ...(key === "home" && { badge: tasks.filter((t) => !t.later).length }) }))}
      activeKey={page}
      onNavigate={(key) => go(key in PAGES ? (key as PageKey) : "home")}
      user={{ name: "Asha Rao", email: "asha@matrix-retail.demo" }}
      search={page === "home" || page === "site" ? <Bar settings={topBar} finder={finder} size="slim" onOpen={() => go("site")} /> : undefined}
    >
      <Page tasks={tasks} go={go} />
    </AppFrame>
  );
}

export default function DevLibrary() {
  return (
    <ZmProvider client={look}>
      <Scheme />
      <PhotoFiles value={photoUrl}>
        <MemoryRouter>
          <Frame />
        </MemoryRouter>
      </PhotoFiles>
    </ZmProvider>
  );
}

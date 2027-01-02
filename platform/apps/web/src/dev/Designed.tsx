// /dev/layouts, "New look": the design library on client pages, placed the way an agent places it (names from the
// manifests, D19b) and drawn by the real blocks over the library preview's made-up sites. `page`: `home`, `sites`,
// `cities`, or `empty`, a client's first day.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BlocksApi, PageRenderer, type AppUi, type UiPage } from "@zm/blocks";
import { fixtureApi, sampleMe, sampleStartForm, sampleTask, startableUi } from "@zm/blocks/test";
import { useState } from "react";
import { flow, sites } from "./library/samples";

const ui: AppUi = { ...startableUi, flows: [{ ...flow, start_form: sampleStartForm }] };
const page = (key: string, regions: UiPage["regions"]): UiPage => ({ key, layout: "standard", regions });
export const PAGES = {
  home: page("home", {
    hero: [{ block: "welcome_hero", props: { find: true, start: true, tiles: [{ kind: "open_cases" }, { kind: "awaiting_me" }, { kind: "overdue" }] } }],
    main: [
      { block: "task_inbox", props: { view: "cards" } },
      {
        block: "kpi_strip",
        props: {
          title: "This month",
          view: "cards",
          tiles: [
            { kind: "kpi", kpi: "opened", card: "case_pipeline" },
            { kind: "overdue", card: "overdue_cases", tone: "solid" },
            { kind: "kpi", kpi: "by_department", card: "awaiting_approval" },
            { kind: "done", card: "stores_trading", tone: "soft" },
          ],
        },
      },
      { block: "case_chart", props: { design: "skyline", measure: { started: true } } },
    ],
    aside: [{ block: "case_chart", props: { design: "ranked", by: "stage" } }],
  }),
  sites: page("sites", { main: [{ block: "case_search", props: { layout: "filter_rail", filters: ["city", "stage", "format"], range: "rent", subtitle_fields: ["city", "format"], detail_fields: ["rent"] } }] }),
  // a side column leaves the cards least room at 1024 px, where it first stands beside them (issue 730)
  beside: page("beside", {
    main: [{ block: "case_search", props: { layout: "filter_rail", filters: ["city", "stage", "format"], range: "rent", ground: "light", subtitle_fields: ["city"], detail_fields: ["rent", "format"], most: 6 } }],
    aside: [{ block: "case_chart", props: { design: "ranked", by: "stage" } }],
  }),
  cities: page("cities", {
    hero: [{ block: "case_search", props: { layout: "photo_search", filters: ["city", "stage", "format"], subtitle_fields: ["city"], most: 6 } }],
    main: [{ block: "case_chart", props: { design: "map", by: "city" } }],
  }),
  find: page("find", { hero: [{ block: "case_search", props: { layout: "one_line", filters: ["stage", "city"], behind: "dither", pattern: "dunes" } }] }),
  empty: page("empty", { hero: [{ block: "case_search", props: { layout: "one_line", filters: ["city"] } }] }),
};

// work of each kind: to do next, to decide, on hold, details missing
const [first, second, held, gap] = sites.filter((c) => c.status === "open");
const cases = sites.map((c) => ({ ...c, on_hold: c.code === held?.code }));
const task = (id: string, name: string, on: typeof first, over: object = {}) => ({ ...sampleTask.task, id, name, case_code: on?.code ?? "", flow: flow.key, stage: "legal", ...over });
const TASKS = [
  task("next", "Upload the signed LOI", first, { priority: 100 }),
  task("decide", "Approve the budget", second, { decision: true }),
  task("held", "Visit the site", held),
  task("gap", "Lease end date", gap, { kind: "missing_details", stage: null }),
];
const at = { case_code: first?.code ?? "", case_title: first?.title, at: "2026-12-01T09:00:00Z" };
const FOUND = { cases: [], people: [{ id: "p-1", name: "Asha Rao", ...at }], documents: [{ id: "f-1", name: "scan.pdf", label: "Signed LOI", ...at }] };

const kpi = { counted: 36, planned: null, definition: "", departments: [], groups: [], others: 0, previous: null, scope: "mine" as const, scopes: ["mine" as const], series: [], stages: [], unit: "count" as const };
const KPIS = [
  { ...kpi, key: "opened", label: "Sites opened", type: "count" as const, value: 36, previous: 30, definition: "Sites that finished Launch in the last 12 months.", series: [11, 17, 20, 18, 19, 27, 26, 30, 29, 33, 35, 36].map((value, i) => ({ period: `2026-${String(i + 1).padStart(2, "0")}-01`, value })) },
  { ...kpi, key: "by_department", label: "Waiting for approval", type: "open" as const, value: 7, counted: 7, definition: "Sites open now, by who decides.", groups: [{ key: "legal", label: "Legal", value: 4 }, { key: "design", label: "Design", value: 2 }, { key: "finance", label: "Finance", value: 1 }] },
];

export function Designed({ show }: { show: keyof typeof PAGES }) {
  const [{ api }] = useState(() =>
    fixtureApi({ "GET /app/cases": () => (show === "empty" ? [] : cases), "GET /app/me": () => sampleMe, "GET /app/tasks": () => TASKS, "GET /app/tasks/taken": () => [], "GET /app/kpis": () => KPIS, "GET /app/search": () => FOUND }),
  );
  const [queries] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return (
    <QueryClientProvider client={queries}>
      <BlocksApi value={api}>
        <PageRenderer page={PAGES[show]} ui={ui} />
      </BlocksApi>
    </QueryClientProvider>
  );
}

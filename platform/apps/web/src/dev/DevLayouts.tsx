// /dev/layouts (dev server only, never in production builds): each layout with each block it takes
// (#37), drawn by the real blocks from the Sprint 1 demo's fixtures: the Sites list (`standard`, with
// batch 2's stage pipeline and flow map) and MX-0001's case page (`case`, its documents too). No API: requests are answered from fixtures, and submitting the DD
// checklist moves MX-0001 on (its tasks, history and activity), as the API would. Workflow is the owner console's
// canvas in its Workbench, on the matrix-retail template.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BlocksApi, PageRenderer, type UiPage } from "@zm/blocks";
import { NodePanel, read, WorkflowCanvas, type Level, type Picked } from "@zm/blocks/canvas";
import { fixtureApi, sampleCase, sampleCases, sampleMe, sampleTask, sampleUi } from "@zm/blocks/test";
import { AppFrame, PageHeader, Workbench, ZmProvider, type ZmClientLook } from "@zm/ui";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import template from "../../../../packages/templates/matrix-retail/workflow.json";
import { Designed, PAGES } from "./Designed";

const sites: UiPage = {
  key: "sites",
  layout: "standard",
  regions: {
    hero: [{ block: "kpi_strip", props: { tiles: [{ kind: "open_cases" }, { kind: "in_stage", stage: "legal" }, { kind: "awaiting_me" }] } }],
    main: [
      { block: "stage_pipeline", props: {} },
      { block: "flow_map", props: {} },
    ],
    aside: [{ block: "task_inbox", props: { scope: "mine" } }],
    below: [{ block: "case_table", props: { flow: "store_launch", views: ["table", "cards"], columns: ["code", "site_name", "city", "stage", "status", "age", "open_tasks"] } }],
  },
};
// the presentation blocks (S3-40): a Home page with the greeting, a trend and the sites as cards
const home: UiPage = {
  key: "home",
  layout: "standard",
  regions: {
    hero: [
      { block: "welcome_hero", props: { image: "hero", tiles: [{ kind: "open_cases" }, { kind: "in_stage", stage: "legal" }, { kind: "awaiting_me" }] } },
    ],
    main: [
      {
        block: "kpi_strip",
        props: {
          view: "cards",
          title: "Launch pipeline",
          tiles: [{ kind: "open_cases" }, { kind: "overdue" }, { kind: "done" }, { kind: "in_stage", stage: "legal" }, { kind: "awaiting_me" }, { kind: "done", stage: "legal" }],
        },
      },
      { block: "trend_chart", props: { measure: { started: true } } },
      { block: "case_table", props: { view: "cards", subtitle_fields: ["city"] } },
    ],
    aside: [
      { block: "task_inbox", props: { scope: "mine", view: "panel" } },
      { block: "activity_feed", props: { limit: 5 } },
    ],
  },
};
// the demo flow's stages with short names and icons, as the case cards' strip shows them
const SHORT: Record<string, { short: string; icon: string }> = {
  bd_qualification: { short: "BD", icon: "handshake" },
  legal: { short: "LEGAL", icon: "scale" },
  design: { short: "DESIGN", icon: "palette" },
};
const flows = sampleUi.flows.map((f) => ({ ...f, stages: f.stages.map((s) => ({ ...s, ...SHORT[s.key] })) }));
// the site's own contracts, for owned_cases
const ui = { ...sampleUi, flows: [...flows, ...flows.map((f) => ({ ...f, key: "contract", case_label: "Contract", case_label_plural: "Contracts" }))] };
const OWNED = [
  {
    flow: "contract",
    truncated: false,
    cases: [
      { code: "CN-0002", title: "Fit-out works", status: "open", stages: ["Legal", "Finance"] },
      { code: "CN-0001", title: "Security", status: "completed", stages: [] },
    ],
  },
];
const site: UiPage = {
  key: "site",
  layout: "case",
  flow: "store_launch",
  regions: {
    header: [{ block: "case_header", props: { title_field: "site_name", fields: ["city"] } }],
    overview: [{ block: "case_fields", props: {} }, { block: "owned_cases", props: { flow: "contract" } }, { block: "flow_map", props: {} }],
    tasks: [{ block: "case_tasks", props: {} }],
    activity: [{ block: "case_activity", props: {} }],
    documents: [{ block: "document_checklist", props: {} }],
  },
  tabs: [{ region: "tasks" }, { region: "documents", label: "Files" }], // the others follow (issue 464)
};
const FEED = [
  { case_code: "MX-0001", flow: "store_launch", kind: "stage_done", at: "2026-10-20T09:00:00Z", stage: "BD qualification", task_name: null, outcome: null, by_name: null },
  { case_code: "MX-0001", flow: "store_launch", kind: "submitted", at: "2026-10-20T08:58:00Z", stage: null, task_name: "Approve site details", outcome: "Approve", by_name: "BD Manager" },
  { case_code: "MX-0002", flow: "store_launch", kind: "created", at: "2026-10-19T10:00:00Z", stage: null, task_name: null, outcome: null, by_name: "Asha" },
];
const SAMPLE_FILES = [
  { id: "f-loi", field: "loi_file", version: 1, name: "loi-mx-0001.pdf", size_bytes: 182_000, content_type: "application/pdf", uploaded_by: "u-bd2", uploaded_by_name: "BD Manager", uploaded_at: "2026-10-19T10:00:00Z" },
];
const VIEWS = { sites: "/app/sites", home: "/app/home", site: "/app/cases/MX-0001?tab=tasks&task=t-dd", workflow: "/app/workflow", new: "/app/new/home" };
const workflow = read(template);

function Workflow() {
  const [level, setLevel] = useState<Level>("stages");
  const [picked, setPicked] = useState<Picked>();
  return (
    <Workbench top={190} sideLabel="Beside the canvas" side="The assistant goes here.">
      <WorkflowCanvas workflow={workflow} level={level} onLevel={setLevel} picked={picked?.id} onPick={setPicked}>
        {picked && <NodePanel picked={picked} workflow={workflow} onClose={() => setPicked(undefined)} onPick={setPicked} />}
      </WorkflowCanvas>
    </Workbench>
  );
}

/** The fixture API; a submitted DD checklist leaves MX-0001's tasks and joins its history. */
function demoApi() {
  // a Finance step beside it, which Legal can only read (issue 463)
  const finance = { state: "taken" as const, departments: [{ key: "finance", name: "Finance" }], user_id: "u-f1", name: "Finance Executive" };
  let mx1 = sampleCase({ open_steps: [{ name: "Pay the deposit", holder: finance, own_department: false, due: "2026-10-30T12:30:00Z", due_hidden: false }] });
  const others = Object.fromEntries(
    sampleCases.slice(1).map((c) => [`GET /app/cases/${c.code}`, () => sampleCase({ ...c, tasks: [], history: [] })]),
  );
  return fixtureApi({
    "GET /app/cases": () => sampleCases,
    "GET /app/me": () => sampleMe,
    "GET /app/activity": () => FEED,
    "GET /app/tasks": () => (mx1.tasks.length > 0 ? [sampleTask.task] : []),
    "GET /app/cases/MX-0001": () => mx1,
    "GET /app/cases/MX-0001/owned": () => OWNED,
    // the signed LOI, for document_checklist (the DD report is still missing); a file slot asks
    // for its own field's versions only
    "GET /app/cases/MX-0001/files": (r: Request) => {
      const field = new URL(r.url).searchParams.get("field");
      return SAMPLE_FILES.filter((f) => !field || f.field === field);
    },
    ...others,
    "GET /app/tasks/t-dd": () => sampleTask,
    "POST /app/tasks/t-dd/submit": () => {
      const at = new Date().toISOString();
      const done = { task: "legal_dd_checklist", task_name: "Fill DD checklist", by: "u-l1", by_name: "Legal Executive", outcome: null, comment: null, at };
      const sent = { kind: "submitted" as const, stage: "legal", task: done.task, task_name: done.task_name, by: done.by, by_name: done.by_name, at };
      mx1 = { ...mx1, tasks: [], open_tasks: 0, my_tasks: 0, history: [...mx1.history, done], events: [...mx1.events, sent] };
      return { submission_id: "s1", status: "committed", case_id: "c-1", release_version: 1 };
    },
  }).api;
}

/** `?preset=warm&accent=teal` draws the page in another preset and accent (the design QA suite, #59,
 * walks them all). */
const asked = new URLSearchParams(window.location.search);
/** `?new=sites` opens the new look on one of its pages; `&kind=dither&scene=waves&speed=lively` sets its background. */
const designed = asked.get("new");
const look = { ...sampleUi.client, ...(designed && { backdrop: { kind: "light_rays", ...Object.fromEntries(asked) } }), ...(asked.get("preset") && { theme: asked.get("preset") }), ...(asked.get("accent") && { accent: asked.get("accent") }) };

/** `look`: a preset and accent other than the URL's (tests draw every preset). */
export default function DevLayouts({ look: asLook = look }: { look?: ZmClientLook } = {}) {
  const [view, setView] = useState<keyof typeof VIEWS>(designed ? "new" : "sites");
  const [api] = useState(demoApi);
  const [queries] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return (
    <ZmProvider client={asLook}>
      <QueryClientProvider client={queries}>
        <BlocksApi value={api}>
          <AppFrame
            clientName="Matrix Retail (preview)"
            nav={[
              { key: "sites", label: "Sites" },
              { key: "home", label: "Home" },
              { key: "site", label: "MX-0001" },
              { key: "workflow", label: "Workflow" },
              { key: "new", label: "New look" },
            ]}
            activeKey={view}
            onNavigate={(key) => setView(key in VIEWS ? (key as keyof typeof VIEWS) : "sites")}
            user={{ name: "Legal Executive", email: "legal.l1@matrix-retail.demo" }}
          >
            <PageHeader
              title="/dev/layouts"
              description="Each layout with each block it takes: the Sites list with its counts above and My work beside it, Home with its greeting, trend and site cards, MX-0001's case page, the workflow canvas, and the design library on client pages, drawn by the real blocks from fixtures (no API). Switch scheme and accent in the top bar."
            />
            <MemoryRouter key={view} initialEntries={[view === "new" && designed ? `/app/new/${designed}` : VIEWS[view]]}>
              <Routes>
                <Route path="/app/cases/:code" element={<PageRenderer page={site} ui={ui} />} />
                <Route path="/app/workflow" element={<Workflow />} />
                {Object.keys(PAGES).map((key) => (
                  <Route key={key} path={`/app/new/${key}`} element={<Designed show={key as keyof typeof PAGES} />} />
                ))}
                <Route path="/app/home" element={<PageRenderer page={home} ui={ui} />} />
                <Route path="*" element={<PageRenderer page={sites} ui={ui} />} />
              </Routes>
            </MemoryRouter>
          </AppFrame>
        </BlocksApi>
      </QueryClientProvider>
    </ZmProvider>
  );
}

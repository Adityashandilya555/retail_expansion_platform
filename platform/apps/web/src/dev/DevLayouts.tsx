// /dev/layouts (dev server only, never in production builds): each layout with each block it takes
// (#37), drawn by the real blocks from the Sprint 1 demo's fixtures: the Sites list (`standard`, with
// batch 2's stage pipeline and flow map) and MX-0001's case page (`case`, its documents too). No API: requests are answered from fixtures, and submitting the DD
// checklist moves MX-0001 on (its tasks, history and activity), as the API would.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BlocksApi, PageRenderer, type UiPage } from "@zm/blocks";
import { fixtureApi, sampleCase, sampleCases, sampleTask, sampleUi } from "@zm/blocks/test";
import { AppFrame, PageHeader, ZmProvider, type ZmClientLook } from "@zm/ui";
import { useState } from "react";
import { MemoryRouter, Route, Routes } from "react-router";

const sites: UiPage = {
  key: "sites",
  layout: "standard",
  regions: {
    hero: [{ block: "kpi_strip", props: { tiles: [{ kind: "open_cases" }, { kind: "in_stage", stage: "legal" }, { kind: "awaiting_me" }] } }],
    main: [
      { block: "stage_pipeline", props: {} },
      { block: "case_table", props: { flow: "store_launch", columns: ["code", "site_name", "city", "stage", "status", "age", "open_tasks"] } },
      { block: "flow_map", props: {} },
    ],
    aside: [{ block: "task_inbox", props: { scope: "mine" } }],
  },
};
const site: UiPage = {
  key: "site",
  layout: "case",
  flow: "store_launch",
  regions: {
    header: [{ block: "case_header", props: { title_field: "site_name", fields: ["city"] } }],
    overview: [{ block: "case_fields", props: {} }, { block: "flow_map", props: {} }],
    tasks: [{ block: "case_tasks", props: {} }],
    activity: [{ block: "case_activity", props: {} }],
    documents: [{ block: "document_checklist", props: {} }],
  },
};
const SAMPLE_FILES = [
  { id: "f-loi", field: "loi_file", version: 1, name: "loi-mx-0001.pdf", size_bytes: 182_000, content_type: "application/pdf", uploaded_by: "u-bd2", uploaded_by_name: "BD Manager", uploaded_at: "2026-10-19T10:00:00Z" },
];
const VIEWS = { sites: "/app/sites", site: "/app/cases/MX-0001?tab=tasks&task=t-dd" };

/** The fixture API; a submitted DD checklist leaves MX-0001's tasks and joins its history. */
function demoApi() {
  let mx1 = sampleCase();
  const others = Object.fromEntries(
    sampleCases.slice(1).map((c) => [`GET /app/cases/${c.code}`, () => sampleCase({ ...c, tasks: [], history: [] })]),
  );
  return fixtureApi({
    "GET /app/cases": () => sampleCases,
    "GET /app/tasks": () => (mx1.tasks.length > 0 ? [sampleTask.task] : []),
    "GET /app/cases/MX-0001": () => mx1,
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
const look = { ...sampleUi.client, ...(asked.get("preset") && { theme: asked.get("preset") }), ...(asked.get("accent") && { accent: asked.get("accent") }) };

/** `look`: a preset and accent other than the URL's (tests draw every preset). */
export default function DevLayouts({ look: asLook = look }: { look?: ZmClientLook } = {}) {
  const [view, setView] = useState<keyof typeof VIEWS>("sites");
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
              { key: "site", label: "MX-0001" },
            ]}
            activeKey={view}
            onNavigate={(key) => setView(key === "site" ? "site" : "sites")}
            user={{ name: "Legal Executive", email: "legal.l1@matrix-retail.demo" }}
          >
            <PageHeader
              title="/dev/layouts"
              description="Each layout with each block it takes: the Sites list with its counts above and My work beside it, and MX-0001's case page, drawn by the real blocks from fixtures (no API). Switch scheme and accent in the top bar."
            />
            <MemoryRouter key={view} initialEntries={[VIEWS[view]]}>
              <Routes>
                <Route path="/app/cases/:code" element={<PageRenderer page={site} ui={sampleUi} />} />
                <Route path="*" element={<PageRenderer page={sites} ui={sampleUi} />} />
              </Routes>
            </MemoryRouter>
          </AppFrame>
        </BlocksApi>
      </QueryClientProvider>
    </ZmProvider>
  );
}

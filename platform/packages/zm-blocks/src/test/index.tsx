// Fixtures for the renderer, the shell, the blocks' tests and /dev/layouts: a `GET /app/ui` answer,
// stand-in blocks (so the shell's tests need no API), the Sprint 1 demo's sites, and an API client
// that answers from fixtures.
import { createApiClient, type ApiClient, type components } from "@zm/api-client";
import { sampleDdChecklist } from "@zm/forms/samples";
import caseActivityManifest from "../../blocks/case_activity/manifest.json";
import caseCommentsManifest from "../../blocks/case_comments/manifest.json";
import caseFieldsManifest from "../../blocks/case_fields/manifest.json";
import caseHeaderManifest from "../../blocks/case_header/manifest.json";
import caseTableManifest from "../../blocks/case_table/manifest.json";
import caseTasksManifest from "../../blocks/case_tasks/manifest.json";
import kpiStripManifest from "../../blocks/kpi_strip/manifest.json";
import taskInboxManifest from "../../blocks/task_inbox/manifest.json";
import type { AppUi, BlockEntry, BlockManifest, BlockRegistry } from "../registry";

type CaseRow = components["schemas"]["CaseRow"];
type CaseDetail = components["schemas"]["CaseDetail"];
type StageOut = components["schemas"]["StageOut"];
type TaskDetail = components["schemas"]["TaskDetail"];
type FormOut = components["schemas"]["FormOut"];

const START_LAYOUT = [
  {
    key: "site",
    title: "Site",
    rows: [[{ field: "site_name", span: 12 }], [{ field: "city", span: 12 }], [{ field: "address", span: 12 }], [{ field: "store_model", span: 12 }]],
  },
];

/** Matrix Retail's store launch start form (compiler output), as `GET /app/ui` sends it to whoever
 * may start a site (BD L1 and above, S3-02). */
export const sampleStartForm: FormOut = {
  schema: {
    $schema: "https://json-schema.org/draft/2020-12/schema",
    type: "object",
    properties: {
      site_name: { type: "string", title: "Site name", "x-zm-type": "text" },
      city: { type: "string", title: "City", "x-zm-type": "text" },
      address: { type: "string", title: "Address", "x-zm-type": "textarea" },
      store_model: {
        type: "string",
        enum: ["btc_cafe", "btc_cafe_plus", "kiosk"],
        title: "Store model",
        "x-zm-type": "select",
        "x-zm-options": [
          { id: "btc_cafe", label: "BTC Cafe" },
          { id: "btc_cafe_plus", label: "BTC Cafe+" },
          { id: "kiosk", label: "Kiosk" },
        ],
      },
    },
    required: ["site_name", "city", "address", "store_model"],
    additionalProperties: false,
    "x-zm-layout": START_LAYOUT,
  },
  layout: START_LAYOUT,
};

const trigger = (needs: string, waits_for: string, stage: string) => ({ needs, waits_for, full: `${waits_for} ${needs.split(" ").at(-1)}`, stages: [stage], any: [] });
/** Design starts once two of Legal's steps are done (issue 549). */
const DESIGN = [trigger("Sign LOI approved", "Sign LOI in Legal", "legal"), trigger("DD checklist done", "DD checklist in Legal", "legal")];

/** Legal L1's `GET /app/ui` on release v1 (the API has already dropped other departments' pages,
 * and Legal may not start a site, so the flow has no start form). */
export const sampleUi: AppUi = {
  archive: false,
  client: { name: "Matrix Retail", theme: "quartz", accent: "teal" },
  release: { version: 1 },
  locale: {
    currency: "INR",
    number_format: "en-IN",
    country: "IN",
    timezone: "Asia/Kolkata",
  },
  nav: [
    { page: "home", label: "Home", visible_to: ["*"] },
    { page: "legal", label: "Legal", visible_to: ["legal", "management"] },
  ],
  pages: [
    { key: "home", layout: "standard", regions: { main: [{ block: "task_inbox", props: { scope: "mine" } }] } },
    {
      key: "legal",
      layout: "standard",
      department: "legal",
      regions: {
        main: [
          { block: "task_inbox", props: { scope: "team" } },
          { block: "case_table", props: { stages: ["legal"] } },
        ],
      },
    },
    {
      key: "site",
      layout: "case",
      flow: "store_launch",
      regions: {
        header: [{ block: "case_header", props: { title_field: "site_name" } }],
        overview: [{ block: "case_fields", props: {} }],
        tasks: [{ block: "case_tasks", props: {} }],
      },
    },
  ],
  flows: [
    {
      key: "store_launch",
      name: "Store launch",
      case_label: "Site",
      case_label_plural: "Sites",
      icon: "store",
      case_code: "MX-{seq:4}",
      stages: [
        { key: "bd_qualification", name: "BD qualification", department: "bd", after: [] },
        { key: "legal", name: "Legal", department: "legal", after: ["bd_qualification"], triggers: [trigger("completed", "BD qualification", "bd_qualification")] },
        { key: "design", name: "Design", department: "design", after: ["legal"], triggers: DESIGN },
      ],
      start_fields: [
        { key: "site_name", label: "Site name", type: "text" },
        { key: "city", label: "City", type: "text" },
      ],
      step_fields: [],
      unique_fields: [],
      start_form: null,
      statuses: [],
      status_from: "highest_rank",
      document_fields: [
        { key: "loi_file", label: "Signed LOI", type: "document" },
        { key: "dd_report", label: "DD report", type: "document" },
      ],
    },
  ],
};

/** `sampleUi` as a user who may start a site gets it: the flow carries its start form. */
export const startableUi: AppUi = { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, start_form: sampleStartForm })) };

function stub(name: string, regions: string[], properties: Record<string, unknown> = {}): BlockEntry {
  const manifest: BlockManifest = {
    name,
    version: 1,
    description: `Stand-in for ${name}`,
    regions,
    props: { type: "object", additionalProperties: false, properties },
  };
  return {
    manifest,
    Block: ({ props }) => (
      <section aria-label={name}>
        {name} {JSON.stringify(props)}
      </section>
    ),
  };
}

const standIn = (manifest: BlockManifest): BlockEntry => ({ ...stub(manifest.name, []), manifest });

/** Stand-ins with the real blocks' manifests (and one block that doesn't exist yet). */
export const testBlocks: BlockRegistry = {
  task_inbox: { 1: standIn(taskInboxManifest) },
  case_table: { 1: standIn(caseTableManifest) },
  case_header: { 1: standIn(caseHeaderManifest) },
  case_fields: { 1: standIn(caseFieldsManifest) },
  case_tasks: { 1: standIn(caseTasksManifest) },
  case_activity: { 1: standIn(caseActivityManifest) },
  case_comments: { 1: standIn(caseCommentsManifest) },
  kpi_strip: { 1: standIn(kpiStripManifest) },
  kpi_tile: { 1: stub("kpi_tile", ["hero"]) },
};

// --- the Sprint 1 demo's sites (#31): one at its first stage, one at Legal, one past Legal -----

const STAGES = sampleUi.flows[0]?.stages ?? [];
const AT = "2026-10-20T09:00:00Z";

/** The flow's stages in the given states, in order. */
function stages(...states: StageOut["state"][]): StageOut[] {
  return STAGES.map((s, i) => {
    const state = states[i] ?? "queued";
    return { ...s, state, started_at: state === "queued" ? null : AT, ended_at: state === "done" ? AT : null, paused_seconds: 0 };
  });
}

function row(code: string, site: string, city: string, states: StageOut["state"][], over: Partial<CaseRow> = {}): CaseRow {
  return {
    code,
    flow: "store_launch",
    title: site,
    status: "open",
    stages: stages(...states),
    fields: { site_name: site, city },
    open_tasks: 1,
    my_tasks: 0,
    on_hold: false,
    hidden: [],
    holders: [],
    statuses: [],
    created_at: AT,
    release_version: 1,
    ...over,
  };
}

export const sampleCases: CaseRow[] = [
  row("MX-0001", "Indiranagar", "Bengaluru", ["done", "open"], { my_tasks: 1 }),
  row("MX-0002", "Koramangala", "Bengaluru", ["open"]),
  row("MX-0003", "Bandra West", "Mumbai", ["done", "done", "open"]),
];

/** `cases` with a target of 5 days on Legal, as the API answers when each is overdue (issue 520). */
export const legalIn5Days = (cases: CaseRow[]): CaseRow[] =>
  cases.map((c) => ({
    ...c,
    stages: c.stages.map((s) =>
      s.key === "legal" && s.state === "open" ? { ...s, due_at: new Date(Date.parse(AT) + 5 * 86_400_000 + s.paused_seconds * 1000).toISOString() } : s,
    ),
  }));

type SampleTask = Omit<CaseDetail["tasks"][number], "kind"> & Partial<Pick<CaseDetail["tasks"][number], "kind">>;
/** Its tasks are steps unless they say otherwise. */
type CaseOver = Omit<Partial<CaseDetail>, "tasks"> & { tasks?: SampleTask[] };
const LEGAL_TASK: SampleTask = { id: "t-dd", name: "Fill DD checklist", stage: "legal", assignee: null, can_act: true, can_reassign: false, can_escalate: false };

/** MX-0001 as Legal L1 sees it: at Legal, with the DD checklist to fill. Design waits for that and the signed LOI. */
export function sampleCase({ tasks = [LEGAL_TASK], ...over }: CaseOver = {}): CaseDetail {
  const [first] = sampleCases;
  if (!first) throw new Error("no sample case");
  return {
    ...first,
    stages: first.stages.map((s) => (s.key === "design" ? { ...s, triggers: DESIGN.map((t, i) => ({ ...t, state: i === 0 ? ("met" as const) : ("open" as const) })) } : s)),
    can_repair: false,
    can_withdraw: false,
    can_set_priority: false,
    priority_by_hand: false,
    withdraw_reason_required: false,
    can_close: false,
    can_archive: false,
    can_restore: false,
    junked: false,
    can_hold: false,
    start_rules: false,
    receivable: [],
    sections: [
      {
        key: "site",
        title: "Site",
        fields: [
          { key: "site_name", label: "Site name", type: "text", value: "Indiranagar", since: null, can_correct: false },
          { key: "city", label: "City", type: "text", value: "Bengaluru", since: null, can_correct: false },
        ],
      },
    ],
    tasks: tasks.map((t) => ({ kind: "step", ...t })),
    open_steps: [],
    waiting_steps: [],
    overwrites: [],
    history: [
      { task: "bd_send_legal", task_name: "Send to Legal", by: "u-bd2", by_name: "BD Manager", outcome: null, comment: null, at: AT },
    ],
    events: [
      { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: "BD Manager" },
      { kind: "stage_started", at: "2026-10-18T09:00:00Z", stage: "bd_qualification" },
      { kind: "submitted", at: "2026-10-20T08:59:00Z", stage: "bd_qualification", task: "bd_send_legal", task_name: "Send to Legal", by: "u-bd2", by_name: "BD Manager" },
      { kind: "stage_done", at: AT, stage: "bd_qualification" },
      { kind: "stage_started", at: AT, stage: "legal" },
    ],
    starting: [],
    started_from: null,
    linked: [],
    ...over,
  };
}

/** `GET /app/me` for Legal L1 (welcome_hero greets them by first name, S3-40). */
export const sampleMe: components["schemas"]["Me"] = {
  id: "u-l1",
  name: "Asha Rao",
  email: "legal.l1@matrix-retail.demo",
  is_client_admin: false,
  preview: false,
  access_pending: false,
  leads: false,
  client: { name: "Matrix Retail", slug: "matrix-retail" },
  memberships: [{ department: "legal", level: 1, scope: "own" }],
  preferences: {},
};

/** `GET /app/tasks/t-dd`: the DD checklist (real compiler output), showing the signed LOI. */
export const sampleTask: TaskDetail = {
  can_release: false,
  task: {
    id: "t-dd",
    name: "Fill DD checklist",
    flow: "store_launch",
    case_code: "MX-0001",
    stage: "legal",
    created: AT,
    priority: 50,
    assignee: null,
    form_key: "zm:legal_dd_checklist",
    kind: "step", decision: false, on_hold: false, held: false,
  },
  case: {
    id: "c-1",
    code: "MX-0001",
    flow: "store_launch",
    release_version: 1,
    process_instance_id: "pi-1",
    created_at: AT,
  },
  editable: true,
  clashes: [],
  saving: false,
  form: { schema: sampleDdChecklist, layout: sampleDdChecklist["x-zm-layout"] ?? [] },
  show: { loi_file: { name: "loi-mx-0001.pdf" } },
  show_labels: { loi_file: "Signed LOI" },
  show_types: { loi_file: "document" },
  show_units: {},
  prefill: {},
  given: {},
  seen: {},
  watched: {},
};

// --- an API that answers from fixtures --------------------------------------------------------

type Handler = (request: Request) => unknown;

export const problem = (status: number, errors: { path: string; message: string }[] | null = null, code: string | null = null) =>
  Response.json({ type: "about:blank", title: "x", status, detail: "x", request_id: "r", errors, code }, { status });

/** A client whose requests are answered by `routes` ("METHOD /path" → a body, or a Response), never
 * the network; unknown routes are 404. `calls` keeps every request, e.g. to read its headers. */
export function fixtureApi(routes: Record<string, Handler>): { api: ApiClient; calls: Request[] } {
  const calls: Request[] = [];
  const api = createApiClient("http://fixtures.test");
  api.use({
    async onRequest({ request }) {
      calls.push(request.clone());
      const handler = routes[`${request.method} ${new URL(request.url).pathname}`];
      if (!handler) return problem(404);
      const out = await handler(request);
      return out instanceof Response ? out : Response.json(out);
    },
  });
  return { api, calls };
}

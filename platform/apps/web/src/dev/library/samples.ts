// Made-up sites for /dev/library: 48 of them over 12 cities, on a five-stage flow, and everything the example pages show
// worked out from them, so the cards, charts and counts agree and one filter changes them all.
import type { AppUi } from "@zm/blocks";
import { sampleUi } from "@zm/blocks/test";
import type { CaseRow, ChartPoint, Task } from "@zm/blocks/library";

const DAY = 86_400_000;
export const NOW = Date.now();
const ago = (days: number) => new Date(NOW - days * DAY).toISOString();

type Flow = AppUi["flows"][number];
const base = sampleUi.flows[0] as Flow;
const STAGES = [
  { key: "legal", name: "Legal check", short: "Legal", icon: "scale" },
  { key: "design", name: "Design", short: "Design", icon: "palette" },
  { key: "fit_out", name: "Fit-out", short: "Fit-out", icon: "hammer" },
  { key: "handover", name: "Handover", short: "Handover", icon: "clipboard-check" },
  { key: "launch", name: "Launch", short: "Launch", icon: "rocket" },
];
export const flow: Flow = {
  ...base,
  stages: STAGES.map((s, i) => ({ ...s, department: s.key, after: i ? [STAGES[i - 1]?.key ?? ""] : [] })),
  start_fields: [
    { key: "site_name", label: "Site name", type: "text" },
    { key: "city", label: "City", type: "text" },
    { key: "format", label: "Type", type: "text" },
    { key: "rent", label: "Rent per sq ft", type: "currency" },
  ],
};

const CITIES: [city: string, sites: number, rent: number, places: string[]][] = [
  ["Mumbai", 7, 383, ["Bandra West", "Lower Parel", "Andheri West", "Powai", "Colaba", "Worli", "Juhu"]],
  ["Bengaluru", 6, 212, ["Indiranagar", "Koramangala", "HSR Layout", "Whitefield", "Jayanagar", "MG Road"]],
  ["Delhi", 5, 312, ["Connaught Place", "Khan Market", "Hauz Khas", "Saket", "Karol Bagh"]],
  ["Pune", 5, 164, ["Koregaon Park", "Baner", "Viman Nagar", "Kalyani Nagar", "Hinjewadi"]],
  ["Hyderabad", 4, 161, ["Banjara Hills", "Jubilee Hills", "HITEC City", "Gachibowli"]],
  ["Chennai", 4, 178, ["T Nagar", "Anna Nagar", "Adyar", "Velachery"]],
  ["Kolkata", 4, 142, ["Park Street", "Salt Lake", "New Town", "Ballygunge"]],
  ["Ahmedabad", 3, 118, ["SG Highway", "CG Road", "Prahlad Nagar"]],
  ["Jaipur", 3, 104, ["C Scheme", "Malviya Nagar", "Vaishali Nagar"]],
  ["Gurugram", 3, 246, ["Cyber Hub", "Golf Course Road", "Sector 29"]],
  ["Kochi", 2, 112, ["Edappally", "Marine Drive"]],
  ["Lucknow", 2, 94, ["Hazratganj", "Gomti Nagar"]],
];
const FORMATS = ["High street", "Mall", "Office park", "Transit"];

export const sites: CaseRow[] = CITIES.flatMap(([city, n, rent, places], c) =>
  Array.from({ length: n }, (_, i) => ({ city, rent, place: places[i] ?? city, c, i })),
)
  .sort((a, b) => a.i - b.i || a.c - b.c)
  .map(({ city, rent, place, c, i }, k): CaseRow => {
    const turn = (k * 5 + c * 3 + i) % 12;
    const at = turn < 3 ? 0 : turn < 5 ? 1 : turn < 8 ? 2 : turn < 9 ? 3 : turn < 10 ? 4 : 5; // 5: opened
    const late = at < 5 && k % 7 === 2;
    return {
      code: `MX-${String(100 + k).padStart(4, "0")}`,
      flow: flow.key,
      title: place,
      status: at === 5 ? "completed" : "open",
      priority: k % 11 === 4 ? "urgent" : k % 9 === 1 ? "high" : "normal",
      stages: flow.stages.map((s, j) => ({
        key: s.key,
        name: s.name,
        department: s.department,
        state: j < at ? "done" : j === at ? "open" : "queued",
        started_at: j <= at ? ago(20 * (at - j) + 9) : null,
        ended_at: j < at ? ago(20 * (at - j) - 8) : null,
        due_at: j === at ? ago(late ? 4 : -9) : null,
        paused_seconds: 0,
      })),
      fields: { site_name: place, city, format: FORMATS[(i + c) % 4], rent: Math.round((rent * (0.82 + ((k * 37) % 40) / 100)) / 5) * 5 },
      open_tasks: at === 5 ? 0 : 1 + (k % 3),
      my_tasks: k % 5 === 0 ? 1 : 0,
      on_hold: false,
      hidden: [],
      holders: [],
      statuses: [],
      created_at: ago(30 + k * 4),
      release_version: 1,
    };
  });

const JOBS: Record<string, string[]> = {
  legal: ["Check the title papers", "Review the lease draft"],
  design: ["Approve the store layout", "Send the drawings"],
  fit_out: ["Record the site visit", "Approve the electrical work"],
  handover: ["Sign the snag list"],
  launch: ["Confirm the opening date"],
};
const wait = () => new Promise((done) => setTimeout(done, 700));
/** The person's own tasks and their team's, one per site that has one. `change` is called with what was done. */
export function tasksOf(taken: Set<string>, change: (task: string, done: string) => void): Task[] {
  return sites
    .filter((s, k) => s.status === "open" && (s.my_tasks > 0 || k % 4 === 1))
    .slice(0, 11)
    .map((s, k) => {
      const at = s.stages.find((x) => x.state === "open");
      const id = `t-${s.code}`;
      const mine = s.my_tasks > 0 || taken.has(id);
      const did = (what: string) => () => change(id, what);
      return {
        id,
        name: JOBS[at?.key ?? "legal"]?.[k % (JOBS[at?.key ?? "legal"]?.length ?? 1)] ?? "Check the site",
        to: `/app/cases/${s.code}?tab=tasks&task=${id}`,
        code: s.code,
        site: s.title,
        stage: flow.stages.find((x) => x.key === at?.key)?.name,
        due: k % 4 === 3 ? null : ago(k % 5 === 1 ? 2 : -(k % 6) - 1),
        priority: s.priority,
        holder: mine ? "You" : null,
        mine,
        later: k === 8 ? ago(-5) : null,
        can: mine
          ? { ask: did("asked"), reassign: did("reassigned"), escalate: did("escalated"), follow_up: did("put aside"), release: did("released") }
          : { take: async () => (await wait(), change(id, "taken")), reassign: did("reassigned") },
      };
    });
}

// --- what the charts show, from whichever sites the page's filters leave ---
export const byCity = (rows: CaseRow[]): ChartPoint[] => {
  const n = new Map<string, number>();
  for (const r of rows) n.set(String(r.fields["city"]), (n.get(String(r.fields["city"])) ?? 0) + 1);
  return [...n].map(([city, value]) => ({ key: city, label: city, value })).sort((a, b) => b.value - a.value);
};
/** How many reached each stage. */
export const reached = (rows: CaseRow[]): ChartPoint[] => [
  ...flow.stages.map((s) => ({ key: s.key, label: s.short ?? s.name, long: s.name, value: rows.filter((r) => r.stages.some((x) => x.key === s.key && x.state !== "queued")).length })),
  { key: "open", label: "Open", value: rows.filter((r) => r.status === "completed").length },
];

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const FULL = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const OPENED = [2, 3, 2, 4, 3, 5, 4, 6, 5, 8, 7, 9];
const PLANNED = [3, 3, 3, 3, 4, 4, 5, 6, 6, 7, 8, 8];
const FIT_OUT = [58, 57, 59, 55, 54, 52, 50, 49, 46, 45, 43, 41];
const month = (i: number, value: number, plan?: number): ChartPoint => ({ key: MONTHS[i] ?? "", label: MONTHS[i] ?? "", long: FULL[i], value, ...(plan !== undefined && { plan }) });
export const opened = { points: OPENED.map((v, i) => month(i, v, PLANNED[i])) };
export const fitOut = {
  points: FIT_OUT.map((v, i) => month(i, v)),
  beside: [
    { key: "legal", label: "Legal", values: [34, 33, 35, 34, 32, 33, 31, 32, 30, 31, 30, 29] },
    { key: "design", label: "Design", values: [21, 22, 20, 21, 20, 19, 20, 18, 19, 18, 18, 17] },
  ],
};
export const spend = {
  points: (
    [
      ["Fit-out", 446, 420],
      ["Deposits", 292, 310],
      ["Equipment", 171, 180],
      ["Licences", 66, 60],
      ["Signage", 38, 45],
    ] as const
  ).map(([label, value, plan]) => ({ key: label, label, value: value * 100_000, plan: plan * 100_000 })),
};
export const reasons = {
  points: (
    [
      ["Rent above band", 17],
      ["Low footfall", 12],
      ["Title not clear", 9],
      ["Narrow frontage", 6],
      ["Weak power line", 4],
      ["Owner withdrew", 3],
    ] as const
  ).map(([label, value]) => ({ key: label, label, value })),
};

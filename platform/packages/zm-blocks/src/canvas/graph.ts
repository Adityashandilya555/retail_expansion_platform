// workflow.json → what the canvas draws, and what differs between two versions. No React here.

export type Performer = { department?: string; level?: number; or_above?: boolean; initiator?: boolean; role?: string; from_field?: string; people_from_field?: string; fallback?: { department?: string; level?: number; role?: string } | null };
type Approver = { department?: string; level?: number; or_above?: boolean; region_from?: string; relative?: string; up?: number; from_field?: string; manager_of?: string; rule?: string; role?: string };
/** What a step that ends its stage as rejected does to the stage's other open steps (issue 552). */
type Others = { others?: keyof typeof OTHERS | null };
const OTHERS = { stop: "they stop", finish: "they finish their open steps first" };
type Outcome = { id: string; label: string; to?: string; comment_required?: boolean } & Others;
type Jump = { to: string };
export type Step = {
  id: string;
  name: string;
  performer?: Performer;
  form?: string;
  show?: string[];
  outcomes?: Outcome[];
  route?: ({ to: string; label: string; outcome?: string | null } & Others)[];
  approval?: { chain: { approver: Approver; name?: string | null; form?: string | null; sla?: Step["sla"] }[]; send_back_to?: string | string[] | null; on_reject?: string | Jump; sla?: Step["sla"] } & Others;
  sla?: { due?: string | { field: string }; on_breach?: { to?: string } & Others } | null;
  skip_if?: unknown;
  /** Steps whose doers may not do this one (issue 504). */
  not_done_by?: string[];
  start_case?: { flow: string };
  wait?: { until?: string; after?: string; event?: string; on_timeout?: string | Jump };
  integration?: { connector: string; on_error?: Jump };
  rule?: string;
  /** Its own triggers (issue 548), as the document says them. */
  after?: After;
  if_not_met?: IfNotMet | null;
  /** False: its stage doesn't wait for it (issue 507), and what happens to it when the stage ends. */
  holds_stage?: boolean;
  at_stage_end?: keyof typeof AT_STAGE_END;
};
const AT_STAGE_END = { stay_open: "it stays open until the case ends", close: "it closes too", move_to_case: "the case waits for it before it completes" };
type Block = { key: string; name?: string; lanes?: Item[][]; branches?: { label: string; when?: unknown; steps: Item[] }[]; otherwise?: Item[]; for_each?: string; steps?: Item[] };
export type Item = Step | Block;
/** What a stage does when what it waits for can't happen any more (issue 546). */
type IfNotMet = "skip" | "start" | "wait" | { reason: string; sets_status?: string | null };
/** `after` holds stage keys; a milestone (issue 409) waits only for steps of its stage: `steps` maps that stage to them.
 * `some` (issue 547): those of them of which a number is enough. */
export type Stage = { key: string; name: string; short?: string; icon?: string; department: string; after: string[]; steps?: Record<string, string[]>; some?: Some[]; if_not_met?: IfNotMet | null; tasks: Item[]; sla_days?: number; sla_count?: "calendar" | "working"; run_if?: unknown };
/** `needs` (issue 546) `ended`: also met once that stage is over, however it went. */
type Trigger = string | { stage: string; step?: string; outcome?: string | null; needs?: "success" | "ended" };
type After = (Trigger | { any: Trigger[]; at_least?: number })[];
/** `stages`: one, or a sub-flow's last ones, all of them needed. */
type Some = { at_least: number; any: { stages: string[]; step?: string }[] };
const isAny = (a: After[number]): a is { any: Trigger[]; at_least?: number } => typeof a !== "string" && "any" in a;
const place = (a: Trigger) => (typeof a === "string" ? { stage: a } : { stage: a.stage, ...(a.step ? { step: a.step } : {}) });
/** What a stage's `after` says, as the canvas reads it. */
function waitedFor(after: After): Waits {
  const steps: Record<string, string[]> = {};
  for (const a of after) if (typeof a !== "string" && !isAny(a) && a.step) (steps[a.stage] ??= []).push(a.step);
  const some = after.filter(isAny).map((a) => ({ at_least: a.at_least ?? 1, any: a.any.map(place).map(({ stage, ...t }) => ({ stages: [stage], ...t })) }));
  const all = after.flatMap((a) => (isAny(a) ? a.any : [a])).map((a) => place(a).stage);
  return { after: [...new Set(all)], ...(Object.keys(steps).length ? { steps } : {}), ...(some.length ? { some } : {}) };
}
type Waits = Pick<Stage, "after" | "steps" | "some">;
type RawStage = Omit<Stage, "after" | "steps"> & { after?: After };
export type Flow = {
  key: string;
  name: string;
  case_label: string;
  start: { performers: Performer[]; form: string };
  stages: Stage[];
  schedule?: { every: string; for_each?: { flow: string } };
};
type Field = { label?: string; type: string };
export type Workflow = {
  org: { departments: { key: string; name: string; levels: { n: number; name: string }[] }[]; roles: { key: string; name: string }[] };
  flows: Flow[];
  fields: Record<string, Field>;
  forms: Record<string, { sections: { rows: { field: string }[][] }[] }>;
  rules: Record<string, { name: string }>;
  date_rules: { key: string; flow: string; field: string; offset?: string; start_flow: string }[];
};

type Raw = Partial<Omit<Workflow, "flows" | "org">> & {
  org?: Partial<Workflow["org"]>;
  flows?: (Omit<Flow, "stages"> & { stages?: (RawStage | { use: string; key: string; after?: After; if_not_met?: IfNotMet | null })[] })[];
  subflows?: Record<string, { stages?: RawStage[] }>;
};

/** A stored `workflow.json` (it leaves defaults out) as the canvas reads it. A shared sub-flow is replaced by its
 * stages: the first ones wait for what the use waits for, and whoever waits for the use waits for the last ones. */
export function read(doc: Record<string, unknown>): Workflow {
  const raw = doc as Raw;
  return {
    org: { departments: raw.org?.departments ?? [], roles: raw.org?.roles ?? [] },
    fields: raw.fields ?? {},
    forms: raw.forms ?? {},
    rules: raw.rules ?? {},
    date_rules: raw.date_rules ?? [],
    flows: (raw.flows ?? []).map((f) => {
      const last = new Map<string, string[]>(); // a use's key → its last stages
      const waits = (s: RawStage): Stage => ({ ...s, ...waitedFor(s.after ?? []), tasks: s.tasks ?? [] });
      const stages = (f.stages ?? []).flatMap((s): Stage[] => {
        if (!("use" in s)) return [waits(s)];
        const own = (raw.subflows?.[s.use]?.stages ?? []).map(waits);
        last.set(s.key, own.filter((x) => !own.some((y) => y.after.includes(x.key))).map((x) => x.key));
        return own.map((x) => (x.after.length ? x : { ...x, ...waitedFor(s.after ?? []), if_not_met: s.if_not_met }));
      });
      return { ...f, start: { performers: f.start?.performers ?? [], form: f.start?.form ?? "" }, stages: stages.map((s) => ({
        ...s,
        after: s.after.flatMap((k) => last.get(k) ?? [k]),
        ...(s.some && { some: s.some.map((g) => ({ ...g, any: g.any.map((t) => ({ ...t, stages: t.stages.flatMap((k) => last.get(k) ?? [k]) })) })) }),
      })) };
    }),
  };
}

export type Change = "added" | "changed" | "removed";
export type Diff = Map<string, Change>;
export type Level = "flows" | "stages" | "steps";
export type Row = [label: string, value: string];

export const isStep = (i: Item): i is Step => "id" in i;
/** A block's sequences of steps, each with the words on the line into it. */
const lanesOf = (b: Block): { label?: string; steps: Item[] }[] => [
  ...(b.lanes ?? []).map((steps) => ({ steps })),
  ...(b.branches ?? []),
  ...(b.otherwise?.length ? [{ label: "Otherwise", steps: b.otherwise }] : []),
  ...(b.steps ? [{ label: "For each", steps: b.steps }] : []),
];
export const steps = (items: Item[]): Step[] => items.flatMap((i) => (isStep(i) ? [i] : lanesOf(i).flatMap((l) => steps(l.steps))));

// ── words ───────────────────────────────────────────────────────────────────
export const department = (wf: Workflow, key: string) => wf.org.departments.find((d) => d.key === key)?.name ?? key;
const fieldName = (wf: Workflow, key: string) => wf.fields[key]?.label ?? key;
const levelName = (wf: Workflow, p: { department?: string; level?: number }) =>
  wf.org.departments.find((d) => d.key === p.department)?.levels.find((l) => l.n === p.level)?.name ?? `${department(wf, p.department ?? "")} level ${p.level}`;
const roleName = (wf: Workflow, key: string) => wf.org.roles.find((r) => r.key === key)?.name ?? key;

export function who(wf: Workflow, p?: Performer): string {
  if (!p) return "The system";
  if (p.initiator) return "Whoever started it";
  if (p.role) return roleName(wf, p.role);
  if (p.fallback) return `${who(wf, { ...p, fallback: null })}, or ${who(wf, p.fallback)} if it is empty`;
  if (p.from_field) return `The person in “${fieldName(wf, p.from_field)}”`;
  if (p.people_from_field) return `Everyone in “${fieldName(wf, p.people_from_field)}”`;
  return levelName(wf, p) + (p.or_above ? " or above" : "");
}
function approver(wf: Workflow, a: Approver): string {
  if (a.relative) return a.up === 1 ? "One level above whoever started it" : `${a.up} levels above whoever started it`;
  if (a.manager_of) return `The manager of ${a.manager_of === "initiator" ? "whoever started it" : `“${fieldName(wf, a.manager_of)}”`}`;
  if (a.from_field) return `The person in “${fieldName(wf, a.from_field)}”`;
  if (a.rule) return `Whoever “${wf.rules[a.rule]?.name ?? a.rule}” picks`;
  if (a.role) return roleName(wf, a.role);
  return levelName(wf, a) + (a.or_above ? " or above" : "") + (a.region_from ? ` for the case's ${fieldName(wf, a.region_from)}` : "");
}
const fieldsOf = (wf: Workflow, form?: string) => (form ? (wf.forms[form]?.sections ?? []).flatMap((s) => (s.rows ?? []).flat().map((c) => c.field)) : []);
export function parts(wf: Workflow, s: Step) {
  const ids = fieldsOf(wf, s.form);
  const docs = ids.filter((f) => wf.fields[f]?.type === "document");
  return { fields: ids.filter((f) => !docs.includes(f)), docs, approvers: s.approval?.chain ?? [] };
}
const labels = (wf: Workflow, ids: string[]) => ids.map((f) => fieldName(wf, f)).join(", ");
const UNITS: Record<string, string> = { Y: "year", W: "week", D: "day", H: "hour", S: "second" };
/** `-P30D` → `30 days`, `PT30M` → `30 minutes` (M after T is minutes, before it months). */
export const period = (iso: string) => {
  const found = /(\d{1,9})([YMWDHS])/.exec(iso);
  const [n = "1", u = "D"] = found ? [found[1], found[2]] : [];
  const time = found !== null && iso.lastIndexOf("T", found.index) !== -1;
  const unit = u === "M" ? (time ? "minute" : "month") : UNITS[u];
  return `${n} ${unit}${n === "1" ? "" : "s"}`;
};
const system = (s: Step) => !s.performer && !s.approval;

/** A route's label, after its button's when it is tried once that is chosen. */
const routeLabel = (s: Step, r: NonNullable<Step["route"]>[number]) => {
  const button = s.outcomes?.find((o) => o.id === r.outcome);
  return button ? `${button.label}, ${r.label}` : r.label;
};

/** Where a step may go other than the next one: the target's id and the words on the line. */
function jumps(s: Step): { to: string; label: string }[] {
  const to = (j: string | Jump | null | undefined, label: string) => (j && typeof j === "object" ? [{ to: j.to, label }] : []);
  const back = s.approval?.send_back_to;
  return [
    ...(s.outcomes ?? []).flatMap((o) => (o.to ? [{ to: o.to, label: o.label }] : [])),
    ...(s.route ?? []).map((r) => ({ to: r.to, label: routeLabel(s, r) })),
    ...(back ? [back].flat() : []).map((id) => ({ to: id, label: "Send back" })),
    ...to(s.approval?.on_reject, "Reject"),
    ...(s.sla?.on_breach?.to ? [{ to: s.sla.on_breach.to, label: "If late" }] : []),
    ...to(s.wait?.on_timeout, "No answer in time"),
    ...to(s.integration?.on_error, "If it fails"),
  ];
}

const rows = (all: [string, string | undefined | false][]) => all.filter((r): r is Row => !!r[1]);
export function describeStep(wf: Workflow, flow: Flow, s: Step): Row[] {
  const { fields, docs, approvers } = parts(wf, s);
  const name = (id: string) =>
    id === "@reject" ? "rejects the case" : id === "@close" ? "closes the case" : id === "@end" ? "ends the stage" : id === "@reject_stage" ? "ends the stage as rejected" : `goes to “${flow.stages.flatMap((x) => steps(x.tasks)).find((x) => x.id === id)?.name ?? id}”`;
  const due = s.sla?.due;
  // shortcut: a shared sub-flow it waits for is shown by its key, until a step names one often
  const late = [s.sla, s.approval?.sla, ...(s.approval?.chain ?? []).map((a) => a.sla)].map((sla, i) => ({ label: i ? "If its approval is late" : "If late", others: sla?.on_breach?.others }));
  const ends = [...(s.outcomes ?? []), ...(s.route ?? []).map((r) => ({ label: routeLabel(s, r), others: r.others })), { label: "Reject", others: s.approval?.others }, ...late];
  const others = [...new Set(ends.flatMap((x) => (x.others ? [`${x.label}: ${OTHERS[x.others]}`] : [])))];
  const waits = s.after?.length ? waitedFor(s.after) : undefined;
  return rows([
    ["Starts after", waits && startsAfter(flow, waits)],
    ["If that can't happen", !!waits && !!s.if_not_met && notMet(s.if_not_met)],
    ["Done by", system(s) ? "The system" : s.performer && who(wf, s.performer)],
    ["Not done by whoever did", (s.not_done_by ?? []).map((id) => flow.stages.flatMap((x) => steps(x.tasks)).find((x) => x.id === id)?.name ?? id).join("\n")],
    ["Approved by", approvers.map((a) => approver(wf, a.approver) + (a.name ? `, as “${a.name}”` : "") + (a.form ? `, who fills in ${labels(wf, fieldsOf(wf, a.form))}` : "")).join("\n")],
    ["Opens", s.start_case && `A new ${wf.flows.find((f) => f.key === s.start_case?.flow)?.case_label ?? s.start_case.flow}`],
    ["Waits", s.wait && (s.wait.until ? `Until “${fieldName(wf, s.wait.until)}”` : s.wait.after ? `For ${period(s.wait.after)}` : "Until it's told to go on")],
    ["Runs", s.rule && `The rules in “${wf.rules[s.rule]?.name ?? s.rule}”`],
    ["Fills in", labels(wf, fields)],
    ["Uploads", labels(wf, docs)],
    ["Sees", labels(wf, s.show ?? [])],
    ["Choices", (s.outcomes ?? []).map((o) => o.label + (o.to ? `: ${name(o.to)}` : "") + (o.comment_required ? " (comment needed)" : "")).join("\n")],
    ["Can also go", jumps(s).slice((s.outcomes ?? []).filter((o) => o.to).length).map((j) => `${j.label}: ${name(j.to)}`).join("\n")],
    ["Other teams then", others.join("\n")],
    ["Due", due && (typeof due === "string" ? `In ${period(due)}` : `By “${fieldName(wf, due.field)}”`)],
    ["Skipped", !!s.skip_if && "When its condition is met"],
    ["Holds its stage", s.holds_stage === false && `No. When the stage ends, ${AT_STAGE_END[s.at_stage_end ?? "stay_open"]}`],
  ]);
}
/** What `s` waits for in stage `k`: its name, and for a milestone (issue 409) its steps, e.g. "Legal (Sign LOI)". */
export function waitsFor(flow: Flow, s: Waits, k: string, waited = s.steps?.[k]): string {
  const other = flow.stages.find((x) => x.key === k);
  if (!waited?.length) return other?.name ?? k;
  const name = (step: string) => (other && steps(other.tasks).find((t) => t.id === step)?.name) ?? step;
  return `${other?.name ?? k} (${waited.map(name).join(", ")})`;
}
const enough = (n: number) => (n === 1 ? "any of" : `at least ${n} of`);
const inSome = (s: Waits, k: string) => (s.some ?? []).filter((g) => g.any.some((t) => t.stages.includes(k)));
/** A line per trigger of `s` on stage `k` (issue 549), with its words: the step, that some are enough; none for the whole stage. */
const triggersOn = (flow: Flow, s: Stage, k: string): (string | undefined)[] => {
  const tasks = steps(flow.stages.find((x) => x.key === k)?.tasks ?? []);
  const name = (step: string) => tasks.find((t) => t.id === step)?.name ?? step;
  const some = (s.some ?? []).flatMap((g) => g.any.filter((t) => t.stages.includes(k)).map((t) => `${enough(g.at_least)} ${g.any.length}${t.step ? `: ${name(t.step)}` : ""}`));
  const all = [...(s.steps?.[k] ?? []).map(name), ...some];
  return all.length ? all : [undefined];
};
/** All `s` starts after, in words: "Finance, at least 2 of (Legal (Sign LOI), Design)". */
const startsAfter = (flow: Flow, s: Waits) =>
  [
    ...s.after.filter((k) => s.steps?.[k] || !inSome(s, k).length).map((k) => waitsFor(flow, s, k)),
    ...(s.some ?? []).map((g) => `${enough(g.at_least)} (${g.any.map((t) => t.stages.map((k) => waitsFor(flow, s, k, t.step ? [t.step] : [])).join(" and ")).join(", ")})`),
  ].join(", ");
const NOT_MET = { skip: "It is skipped", start: "It starts anyway", wait: "It waits until someone starts it" };
const notMet = (how: IfNotMet) => (typeof how === "string" ? NOT_MET[how] : `The case is rejected: ${how.reason}`);
export const describeStage = (wf: Workflow, flow: Flow, s: Stage): Row[] =>
  rows([
    ["Department", department(wf, s.department)],
    ["Starts after", startsAfter(flow, s) || "The start form"],
    ["If that can't happen", !!s.if_not_met && notMet(s.if_not_met)],
    ["Steps", steps(s.tasks).map((t) => t.name).join("\n")],
    ["Deadline", s.sla_days !== undefined && `${s.sla_days} ${s.sla_count === "working" ? "working " : ""}days`],
    ["Runs", !!s.run_if && "Only when its condition is met"],
  ]);
export const describeFlow = (wf: Workflow, f: Flow): Row[] =>
  rows([
    ["One case is a", f.case_label],
    ["Started by", f.start.performers.map((p) => who(wf, p)).join(", ")],
    ["Starts by itself", f.schedule && `Every ${period(f.schedule.every)}`],
    ["Start form", labels(wf, fieldsOf(wf, f.start.form))],
    ["Stages", f.stages.map((s) => s.name).join("\n")],
  ]);

// ── what changed ────────────────────────────────────────────────────────────
/** The same text for the same settings: keys in one order, unset and empty ones left out, and the
 * versions publish stamps on a field ignored. */
const text = (v: unknown): string =>
  JSON.stringify(v, (k, x: unknown) => {
    if (k === "since" || k === "required_from_version" || x === null) return undefined;
    if (Array.isArray(x)) return k && !x.length ? undefined : x;
    return typeof x === "object" ? Object.fromEntries(Object.entries(x as object).sort(([a], [b]) => (a < b ? -1 : 1))) : x;
  }) ?? "";
/** A form with the fields it asks for: a step whose form changed has changed. */
const formOf = (wf: Workflow, form?: string) => (form ? [wf.forms[form], fieldsOf(wf, form).map((f) => wf.fields[f])] : undefined);
/** The order and blocks of a stage's steps, without the steps themselves. */
const outline = (items: Item[]): unknown => items.map((i) => (isStep(i) ? i.id : { ...i, lanes: i.lanes?.map(outline), branches: i.branches?.map((b) => ({ ...b, steps: outline(b.steps) })), otherwise: i.otherwise && outline(i.otherwise), steps: i.steps && outline(i.steps) }));

/** Keys: `flow`, `flow/stage`, `flow/stage/step`. A flow or stage is "changed" when its own settings or
 * anything inside it changed; `start:flow` when the flow's own settings did. */
export function diff(from: Workflow, to: Workflow): Diff {
  const out: Diff = new Map();
  const pair = <T>(a: T[], b: T[], key: (t: T) => string, at: string, differs: (x: T, y: T, at: string) => boolean) => {
    let any = false;
    for (const y of b) {
      const x = a.find((v) => key(v) === key(y));
      const id = at + key(y);
      if (!x) out.set(id, "added");
      else if (differs(x, y, id)) out.set(id, "changed");
      any ||= out.has(id);
    }
    for (const x of a) if (!b.some((v) => key(v) === key(x))) any = !!out.set(at + key(x), "removed");
    return any;
  };
  const step = (wf: Workflow, s: Step) => text([s, formOf(wf, s.form), s.rule && wf.rules[s.rule]]);
  pair(from.flows, to.flows, (f) => f.key, "", (f, g, at) => {
    const inside = pair(f.stages, g.stages, (s) => s.key, `${at}/`, (s, t, id) => {
      // `||` last: every step is compared, whatever the stage's own settings
      const changed = pair(steps(s.tasks), steps(t.tasks), (x) => x.id, `${id}/`, (x, y) => step(from, x) !== step(to, y));
      return changed || text({ ...s, tasks: outline(s.tasks) }) !== text({ ...t, tasks: outline(t.tasks) });
    });
    const own = (wf: Workflow, x: Flow) => text([{ ...x, stages: 0 }, formOf(wf, x.start.form), wf.date_rules.filter((r) => r.start_flow === x.key)]);
    if (own(from, f) === own(to, g)) return inside;
    out.set(`start:${at}`, "changed");
    return true;
  });
  return out;
}

const ELSEWHERE: Record<string, string> = { org: "Departments and roles", apps: "Pages and look", kpis: "KPIs", kpi_scope: "KPI scope", lists: "Lists", events: "Events" };
/** What else differs between two stored documents, in words: the canvas draws the flows only. */
export const elsewhere = (from: Record<string, unknown>, to: Record<string, unknown>) => Object.entries(ELSEWHERE).flatMap(([k, word]) => (text(from[k]) === text(to[k]) ? [] : [word]));

/** `to`, with what it removed put back where it was, so the canvas can show it struck out.
 * ponytail: a step removed from inside a parallel block or a decision isn't put back; it is still listed. */
export function withRemoved(from: Workflow, to: Workflow): Workflow {
  const merge = <T>(a: T[], b: T[], key: (t: T) => string, inner?: (x: T, y: T) => T) => {
    const out = b.map((y) => {
      const x = a.find((v) => key(v) === key(y));
      return x && inner ? inner(x, y) : y;
    });
    a.forEach((x, i) => {
      if (b.some((v) => key(v) === key(x))) return;
      const before = a[i - 1];
      out.splice(before ? out.findIndex((v) => key(v) === key(before)) + 1 : 0, 0, x);
    });
    return out;
  };
  const kept = new Set(to.flows.flatMap((f) => f.stages.flatMap((s) => steps(s.tasks).map((t) => `${f.key}/${s.key}/${t.id}`))));
  return {
    ...to,
    fields: { ...from.fields, ...to.fields }, // a removed step still names its fields
    forms: { ...from.forms, ...to.forms },
    flows: merge(from.flows, to.flows, (f) => f.key, (f, g) => ({
      ...g,
      stages: merge(f.stages, g.stages, (s) => s.key, (s, t) => ({
        ...t,
        // a step now inside a block (or a block's steps now outside it) moved: only what is gone comes back
        tasks: merge(s.tasks.filter((i) => steps([i]).every((x) => !kept.has(`${g.key}/${t.key}/${x.id}`)) || t.tasks.some((j) => itemKey(j) === itemKey(i))), t.tasks, itemKey),
      })),
    })),
  };
}
const itemKey = (i: Item) => (isStep(i) ? i.id : i.key);

// ── layout ──────────────────────────────────────────────────────────────────
export type Box = { id: string; kind: "trigger" | "stage" | "step" | "part" | "frame" | "lane" | "flow"; x: number; y: number; w: number; h: number; data: BoxData };
export type BoxData = {
  flow: Flow;
  stage?: Stage;
  step?: Step;
  title: string;
  sub?: string;
  icon?: string;
  tone?: string;
  ends?: boolean;
  /** Opened by another flow: a line comes in where a hand-started one has its bolt. */
  linked?: boolean;
  change?: Change;
};
export type Link = { id: string; from: string; to: string; label?: string; kind: "next" | "over" | "part" | "flow"; lift?: number; shift?: number; change?: Change; gutter?: number };

const TILE = 96;
const WIDE = 232;
const PART = 56;

export function layout(wf: Workflow, level: Level, open: Set<string>, changes: Diff): { boxes: Box[]; links: Link[] } {
  const boxes: Box[] = [];
  const links: Link[] = [];
  const GAP = level === "steps" ? 88 : 76;
  const LABEL = level === "steps" ? 76 : 56; // the name and the small line under a square tile
  const stageId = (f: Flow, s: Stage) => `${f.key}/${s.key}`;
  const isOpen = (id: string) => (level === "steps") !== open.has(id); // a double-click flips one stage

  // every way one flow starts another
  const starts = [
    ...wf.flows.flatMap((f) => f.stages.flatMap((s) => steps(s.tasks).flatMap((t) => (t.start_case ? [{ from: f, stage: s, step: t as Step | undefined, to: t.start_case.flow, label: "Then opens" }] : [])))),
    ...wf.date_rules.flatMap((r) => {
      const f = wf.flows.find((x) => x.key === r.flow);
      const stage = f?.stages.find((s) => steps(s.tasks).some((t) => fieldsOf(wf, t.form).includes(r.field))) ?? f?.stages[0];
      const step = stage && steps(stage.tasks).find((t) => fieldsOf(wf, t.form).includes(r.field));
      const offset = r.offset ?? "P0D";
      const label = `${/\D0\D$/.test(offset) ? "On" : `${period(offset)} ${offset.startsWith("-") ? "before" : "after"}`} “${fieldName(wf, r.field)}”`;
      return f && stage ? [{ from: f, stage, step, to: r.start_flow, label }] : [];
    }),
    ...wf.flows.flatMap((g) => {
      const f = wf.flows.find((x) => x.key === g.schedule?.for_each?.flow);
      const stage = f?.stages[f.stages.length - 1];
      return f && stage && g.schedule ? [{ from: f, stage, step: undefined, to: g.key, label: `Every ${period(g.schedule.every)}` }] : [];
    }),
  ];

  if (level === "flows") {
    const depth = (key: string, seen: string[] = []): number =>
      Math.max(0, ...starts.filter((s) => s.to === key && !seen.includes(s.from.key)).map((s) => 1 + depth(s.from.key, [...seen, key])));
    const columns: Flow[][] = [];
    for (const f of wf.flows) (columns[depth(f.key)] ??= []).push(f);
    columns.forEach((col, c) =>
      col.forEach((f, r) =>
        boxes.push({
          id: f.key,
          kind: "flow",
          x: c * 520,
          y: (r - (col.length - 1) / 2) * 280,
          w: 272,
          h: TILE,
          data: { flow: f, title: f.name, sub: `${f.stages.length} stages, ${f.stages.reduce((n, s) => n + steps(s.tasks).length, 0)} steps`, change: changes.get(f.key) },
        }),
      ),
    );
    starts.forEach((s, i) => links.push({ id: `link${i}`, from: s.from.key, to: s.to, label: s.label, kind: "flow" }));
    return { boxes, links };
  }

  const link = (from: { id: string; label?: string; nth?: number; shift?: number }[], to: { id: string; label?: string }[]) => {
    for (const a of from)
      for (const b of to) {
        const id = `${a.id}>${b.id}${a.nth ? `#${a.nth}` : ""}`;
        if (links.some((l) => l.id === id)) continue; // two empty branches lead to the same step
        const gone = [a, b].some((x) => changes.get(x.id) === "removed");
        const label = [a.label, b.label].filter(Boolean).join(", ") || undefined;
        links.push({ id, from: a.id, to: b.id, label, kind: "next", ...(a.shift && { shift: a.shift }), change: changes.get(b.id) === "added" ? "added" : gone ? "removed" : undefined });
      }
  };
  /** A sequence of steps from (x, y = its middle): what it drew, how wide and tall it is. */
  function sequence(items: Item[], flow: Flow, stage: Stage, x: number, mid: number) {
    const id = (s: Step) => `${stageId(flow, stage)}/${s.id}`;
    type End = { id: string; label?: string };
    let heads: End[] = [];
    let tails: End[] = [];
    let cursor = x;
    let top = mid - TILE / 2;
    let bottom = mid + TILE / 2;
    const join = (next: End[]) => {
      if (!heads.length) heads = next;
      link(tails, next);
    };
    for (const item of items) {
      if (isStep(item)) {
        const p = parts(wf, item);
        const round = [
          ...(p.fields.length ? [{ key: "form", icon: "form", title: "Form", sub: `${p.fields.length} field${p.fields.length > 1 ? "s" : ""}` }] : []),
          ...(p.docs.length ? [{ key: "docs", icon: "docs", title: "Uploads", sub: `${p.docs.length} file${p.docs.length > 1 ? "s" : ""}` }] : []),
          ...(p.approvers.length ? [{ key: "approvers", icon: "approvers", title: "Approvers", sub: `${p.approvers.length} in turn` }] : []),
        ];
        const w = round.length ? WIDE : TILE;
        boxes.push({
          id: id(item),
          kind: "step",
          x: cursor,
          y: mid - TILE / 2,
          w,
          h: TILE,
          data: { flow, stage, step: item, title: item.name, sub: system(item) ? "Automatic" : item.performer ? who(wf, item.performer) : "Approval", tone: item.performer?.department ?? stage.department, ends: item.outcomes?.some((o) => o.to === "@close"), change: changes.get(id(item)) },
        });
        round.forEach((r, i) => {
          const pid = `${id(item)}#${r.key}`;
          boxes.push({ id: pid, kind: "part", x: cursor + w / 2 - PART / 2 + (i - (round.length - 1) / 2) * 104, y: mid + TILE / 2 + 56, w: PART, h: PART, data: { flow, stage, step: item, title: r.title, sub: r.sub, icon: r.icon } });
          links.push({ id: `${pid}~`, from: id(item), to: pid, kind: "part" });
        });
        bottom = Math.max(bottom, mid + TILE / 2 + (round.length ? 56 + PART + 44 : LABEL));
        join([{ id: id(item) }]);
        // the next step follows unless every choice names its own target; one plain choice labels the line
        const plain = (item.outcomes ?? []).filter((o) => !o.to);
        tails = item.outcomes?.length && !plain.length ? [] : [{ id: id(item), label: (item.outcomes?.length ?? 0) > 1 && plain.length === 1 ? plain[0]?.label : undefined }];
        cursor += w + GAP;
      } else {
        const lanes = lanesOf(item);
        const skips = item.branches && !item.otherwise?.length ? tails.map((t) => ({ ...t, label: "Otherwise" })) : []; // no branch applies
        const height = TILE + LABEL + 36;
        const laid = lanes.map((l, i) => sequence(l.steps, flow, stage, cursor, mid + (i - (lanes.length - 1) / 2) * height));
        join(laid.flatMap((l, i) => l.heads.map((h) => ({ id: h.id, label: lanes[i]?.label === "For each" ? `For each ${fieldName(wf, item.for_each ?? "")}` : (lanes[i]?.label ?? h.label) }))));
        tails = [...laid.flatMap((l) => l.tails), ...skips];
        cursor = Math.max(...laid.map((l) => l.right)) + GAP;
        top = Math.min(top, ...laid.map((l) => l.top));
        bottom = Math.max(bottom, ...laid.map((l) => l.bottom));
      }
    }
    return { heads, tails, right: cursor - GAP, top, bottom };
  }

  let [y, rowX, rowH, rowW] = [0, 0, 0, 0];
  for (const flow of wf.flows) {
    const columnOf = new Map<string, number>();
    const column = (s: Stage, seen: string[] = []): number => {
      const before = s.after.flatMap((k) => flow.stages.filter((x) => x.key === k && !seen.includes(k))); // validation refuses loops; never hang on one
      if (!columnOf.has(s.key)) columnOf.set(s.key, 1 + Math.max(0, ...before.map((x) => column(x, [...seen, s.key]))));
      return columnOf.get(s.key) ?? 1;
    };
    flow.stages.forEach((s) => column(s));

    // each stage at (0, 0) first, to know its size
    const drawn = flow.stages.map((stage) => {
      const sid = stageId(flow, stage);
      const n = steps(stage.tasks).length;
      const data: BoxData = { flow, stage, title: stage.short ?? stage.name, sub: `${n} step${n === 1 ? "" : "s"}`, icon: stage.icon, tone: stage.department, change: changes.get(sid) };
      if (!isOpen(sid)) return { stage, sid, w: TILE, h: TILE + LABEL, axis: TILE / 2, boxes: [{ id: sid, kind: "stage", x: 0, y: 0, w: TILE, h: TILE, data } as Box], links: [] as Link[], heads: [{ id: sid }] as { id: string; label?: string }[], tails: [{ id: sid }] as { id: string; label?: string }[] };
      const [b0, l0] = [boxes.length, links.length];
      const seq = sequence(stage.tasks, flow, stage, 40, 0);
      const inner = boxes.splice(b0);
      const own = links.splice(l0);
      // a choice that jumps goes over the top: the names are under the tiles
      const at = new Map(inner.map((b) => [b.id, b.x] as const));
      const over = steps(stage.tasks).flatMap((s) => jumps(s).map((j) => ({ from: `${sid}/${s.id}`, to: `${sid}/${j.to}`, label: j.label })).filter((j) => at.has(j.to)));
      const merged = new Map<string, (typeof over)[number]>();
      for (const j of over) {
        const k = `${j.from}>${j.to}`;
        const m = merged.get(k);
        merged.set(k, m ? { ...m, label: `${m.label}, ${j.label}` } : j);
      }
      const spans = [...merged.values()].map((j) => ({ ...j, a: Math.min(at.get(j.from) ?? 0, at.get(j.to) ?? 0), b: Math.max(at.get(j.from) ?? 0, at.get(j.to) ?? 0) })).sort((p, q) => p.b - p.a - (q.b - q.a));
      const rows: (typeof spans)[] = [];
      for (const s of spans) {
        let r = 0;
        while (rows[r]?.some((o) => s.a <= o.b && o.a <= s.b)) r += 1;
        (rows[r] ??= []).push(s);
        own.push({ id: `over${s.from}>${s.to}`, from: s.from, to: s.to, label: s.label, kind: "over", lift: 34 + r * 32 });
      }
      const head = 44 + (rows.length ? 34 + rows.length * 32 : 24);
      const [w, h] = [Math.max(seq.right, 40 + TILE) + 40, head + (seq.bottom - seq.top) + 20];
      const shift = head - seq.top;
      for (const b of inner) b.y += shift;
      return { stage, sid, w, h, axis: shift, boxes: [{ id: sid, kind: "frame", x: 0, y: 0, w, h, data: { ...data, title: stage.name } } as Box, ...inner], links: own, heads: seq.heads.length ? seq.heads : [{ id: sid }], tails: seq.tails.length ? seq.tails : [{ id: sid }] };
    });

    const columns = Math.max(0, ...columnOf.values());
    const x0 = 56;
    const colX = [x0];
    for (let c = 1, x = x0 + TILE + GAP; c <= columns; c += 1) {
      colX[c] = x;
      x += Math.max(0, ...drawn.filter((d) => columnOf.get(d.stage.key) === c).map((d) => d.w)) + GAP;
    }
    // stages in one column stack around one middle line, so a lone stage lines up with its neighbours
    const above = (col: typeof drawn) => (col.length === 1 ? (col[0]?.axis ?? 0) : col.reduce((n, d) => n + d.h + 40, -40) / 2);
    const below = (col: typeof drawn) => (col.length === 1 ? (col[0]?.h ?? 0) - (col[0]?.axis ?? 0) : above(col));
    const cols = Array.from({ length: columns }, (_, i) => drawn.filter((d) => columnOf.get(d.stage.key) === i + 1));
    const up = Math.max(TILE / 2, ...cols.map(above));
    const down = Math.max(TILE / 2 + LABEL, ...cols.map(below));
    const height = 64 + up + down + 40; // room for a name on two lines
    const right = Math.max(x0 + TILE, ...drawn.map((d) => (colX[columnOf.get(d.stage.key) ?? 1] ?? 0) + d.w)) + 72;

    // a flow that fits beside the one before it goes there, else on a new row
    const widest = Math.max(rowW, ...boxes.filter((b) => b.kind === "lane").map((b) => b.x + b.w));
    if (rowX && rowX + right > Math.max(widest, 1400)) [y, rowX, rowH] = [y + rowH + 84, 0, 0];
    const left = rowX;
    const middle = y + 64 + up;
    [rowX, rowH, rowW] = [rowX + right + 84, Math.max(rowH, height), Math.max(rowW, rowX + right)];

    const n = flow.stages.reduce((sum, s) => sum + steps(s.tasks).length, 0);
    boxes.push({ id: `lane:${flow.key}`, kind: "lane", x: left, y, w: right, h: height, data: { flow, title: flow.name, sub: `${flow.stages.length} stages, ${n} steps`, change: changes.get(flow.key) } });
    const start = `start:${flow.key}`;
    const timed = flow.schedule ? `Every ${period(flow.schedule.every)}` : undefined;
    boxes.push({ id: start, kind: "trigger", x: left + x0, y: middle - TILE / 2, w: TILE, h: TILE, data: { flow, change: changes.get(`start:${flow.key}`), title: `New ${flow.case_label}`, sub: timed ?? (flow.start.performers[0] ? who(wf, flow.start.performers[0]) : undefined), linked: starts.some((s) => s.to === flow.key), icon: timed ? "schedule" : "start" } });
    for (const [i, col] of cols.entries()) {
      let top = middle - above(col);
      for (const d of col) {
        for (const b of d.boxes) boxes.push({ ...b, x: left + b.x + (colX[i + 1] ?? 0), y: b.y + top });
        links.push(...d.links);
        top += d.h + 40;
      }
    }
    for (const d of drawn) {
      const before = d.stage.after.map((k) => drawn.find((x) => x.stage.key === k)).filter((x) => !!x);
      link(before.length ? before.flatMap((b) => {
        const needs = triggersOn(flow, d.stage, b.stage.key);
        return needs.flatMap((n, i) => b.tails.map((t) => ({ id: t.id, nth: i, shift: (i - (needs.length - 1) / 2) * 34, label: [t.label, n].filter(Boolean).join(", ") || undefined })));
      }) : [{ id: start }], d.heads);
    }
  }
  // links between flows run in the space between two lanes
  const lane = (key: string) => boxes.find((b) => b.id === `lane:${key}`);
  starts.forEach((s, i) => {
    const source = isOpen(stageId(s.from, s.stage)) && s.step ? `${stageId(s.from, s.stage)}/${s.step.id}` : stageId(s.from, s.stage);
    const target = lane(s.to);
    if (!target) return;
    links.push({ id: `link${i}`, from: source, to: `start:${s.to}`, label: s.label, kind: "flow", gutter: target.y - 26 - (i % 2) * 34 });
  });
  return { boxes, links };
}

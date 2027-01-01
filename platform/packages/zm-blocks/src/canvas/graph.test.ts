import { describe, expect, it } from "vitest";
import { describeStage, describeStep, diff, elsewhere, layout, period, read, steps, who, withRemoved, type Level, type Workflow } from "./graph";

const FILES = import.meta.glob<Record<string, unknown>>(["../../../schema/tests/valid/*.json", "../../../templates/*/workflow.json"], { eager: true, import: "default" });
const SAMPLES = Object.keys(FILES);
const LEVELS: Level[] = ["flows", "stages", "steps"];

/** Every kind of step and block the schema has, in one flow, with a shared sub-flow. */
const by = { department: "ops", level: 1 };
const every = {
  schema_version: 9,
  org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }, { n: 2, name: "Head" }] }], roles: [{ key: "cfo", name: "CFO" }] },
  fields: { rent: { type: "currency", label: "Rent" }, deed: { type: "document", label: "Deed" }, items: { type: "line_items", label: "Items" }, ends: { type: "date", label: "Lease ends" } },
  forms: { start: { sections: [{ key: "a", title: "A", rows: [[{ field: "rent" }]] }] }, deal: { sections: [{ key: "a", title: "A", rows: [[{ field: "rent" }, { field: "deed" }]] }] } },
  subflows: { checks: { name: "Checks", stages: [{ key: "kyc", name: "KYC", department: "ops", tasks: [{ id: "kyc_t", name: "KYC", performer: by }] }, { key: "kyb", name: "KYB", department: "ops", after: ["kyc"], tasks: [{ id: "kyb_t", name: "KYB", performer: by }] }] } },
  flows: [
    {
      key: "site",
      name: "Sites",
      case_label: "Site",
      case_code: { pattern: "S-{seq:3}" },
      start: { performers: [by], form: "start" },
      stages: [
        {
          key: "one",
          name: "One",
          department: "ops",
          tasks: [
            { id: "fill", name: "Fill", performer: { role: "cfo" }, form: "deal" },
            { key: "which", name: "Which", branches: [{ label: "High rent", when: { field: "rent", op: "gt", value: 5 }, steps: [{ id: "high", name: "High", performer: by }] }] },
            { key: "both", lanes: [[{ id: "left", name: "Left", performer: by }], [{ id: "right", name: "Right", performer: by }]] },
            { key: "each", for_each: "items", steps: [{ id: "item", name: "Item", performer: by }] },
            { id: "rest", name: "Rest", wait: { after: "P3D" } },
            { id: "mail", name: "Mail", integration: { connector: "email", inputs: { to: "a" }, on_error: { to: "fill" } } },
            { id: "ok", name: "Approve", performer: by, approval: { chain: [{ approver: { department: "ops", level: 2, or_above: true } }, { approver: { relative: "initiator", up: 1 } }], send_back_to: "fill" } },
          ],
        },
        { use: "checks", key: "checked", after: ["one"] },
        { key: "last", name: "Last", department: "ops", after: ["checked"], tasks: [{ id: "end", name: "End", performer: by }] },
      ],
    },
    { key: "renewal", name: "Renewals", case_label: "Renewal", case_code: { pattern: "R-{seq:3}" }, start: { performers: [by], form: "start" }, stages: [{ key: "r", name: "R", department: "ops", tasks: [{ id: "renew", name: "Renew", performer: by }] }] },
  ],
  date_rules: [{ key: "renew", flow: "site", field: "ends", offset: "-P30D", start_flow: "renewal" }],
};
type Doc = { [key: string]: unknown };
/** The sample with the value at `path` replaced. */
function edit(path: (string | number)[], value: unknown): Doc {
  const doc = structuredClone(every) as unknown as Doc;
  let at = doc;
  for (const key of path.slice(0, -1)) at = at[key] as Doc;
  at[path.at(-1) ?? ""] = value;
  return doc;
}
const TASKS = ["flows", 0, "stages", 0, "tasks"];
const tasks = (every.flows[0]?.stages[0] as { tasks: unknown[] }).tasks;
const idsOf = (wf: Workflow) => steps(wf.flows[0]?.stages[0]?.tasks ?? []).map((s) => s.id);

describe("who", () => {
  it("names a step's fallback", () => {
    const wf = read(edit(["fields", "owner"], { type: "user", label: "Owner" }));
    expect(who(wf, { from_field: "owner", fallback: { department: "ops", level: 2 } })).toBe("The person in “Owner”, or Head if it is empty");
    expect(who(wf, { from_field: "owner", fallback: { role: "cfo" } })).toBe("The person in “Owner”, or CFO if it is empty");
  });
});

describe("layout", () => {
  it("has the schema's samples and the templates to draw", () => expect(SAMPLES.length).toBeGreaterThanOrEqual(7));

  it.each([...SAMPLES, "every"].flatMap((s) => LEVELS.map((l) => [s, l] as const)))("%s at %s: one box each, nothing over anything, links join boxes", (sample, level) => {
    const wf = read(sample === "every" ? every : (FILES[sample] ?? {}));
    const { boxes, links } = layout(wf, level, new Set(), new Map());
    const ids = new Set(boxes.map((b) => b.id));
    expect(ids.size).toBe(boxes.length);
    expect(new Set(links.map((l) => l.id)).size).toBe(links.length);
    expect(links.filter((l) => !ids.has(l.from) || !ids.has(l.to))).toEqual([]);
    const tiles = boxes.filter((b) => b.kind !== "lane" && b.kind !== "frame");
    const over = tiles.flatMap((a) => tiles.filter((b) => a.id < b.id && a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h).map((b) => `${a.id} over ${b.id}`));
    expect(over).toEqual([]);
    const drawn = wf.flows.flatMap((f) => f.stages.flatMap((s) => steps(s.tasks)));
    if (level === "steps") expect(boxes.filter((b) => b.kind === "step")).toHaveLength(drawn.length);
  });

  it.each(LEVELS)("draws a stage with no step and a flow with no stage, as a draft may hold (%s)", (level) => {
    const wf = read(edit(TASKS, []));
    const bare = read(edit(["flows", 1, "stages"], []));
    for (const doc of [wf, bare]) {
      const { boxes, links } = layout(doc, level, new Set(), new Map());
      const ids = new Set(boxes.map((b) => b.id));
      expect(boxes.filter((b) => ![b.x, b.y, b.w, b.h].every(Number.isFinite) || b.w <= 0 || b.h <= 0)).toEqual([]);
      expect(links.filter((l) => !ids.has(l.from) || !ids.has(l.to))).toEqual([]);
    }
    // the empty stage still stands between the start and the stage after it
    if (level !== "flows") expect(layout(wf, level, new Set(), new Map()).links.map((l) => `${l.from}>${l.to}`)).toEqual(expect.arrayContaining(["start:site>site/one", expect.stringMatching(/^site\/one>site\/kyc/)]));
  });

  it("puts a shared sub-flow's stages where it is used", () => {
    const [flow] = read(every).flows;
    expect(flow?.stages.map((s) => [s.key, s.after])).toEqual([["one", []], ["kyc", ["one"]], ["kyb", ["kyc"]], ["last", ["kyb"]]]);
  });

  it("labels branches, the way round them, a repeat, a send back and a linked flow", () => {
    const { links, boxes } = layout(read(every), "steps", new Set(), new Map());
    const label = (from: string, to: string) => links.find((l) => l.from === `site/one/${from}` && l.to === `site/one/${to}`)?.label;
    expect(label("fill", "high")).toBe("High rent");
    expect(label("fill", "left")).toBe("Otherwise");
    expect(label("left", "item")).toBe("For each Items");
    expect(label("ok", "fill")).toBe("Send back");
    expect(label("mail", "fill")).toBe("If it fails");
    expect(links.find((l) => l.kind === "flow")).toMatchObject({ to: "start:renewal", label: "30 days before “Lease ends”" });
    expect(boxes.find((b) => b.id === "site/one/ok#approvers")?.data.sub).toBe("2 in turn");
  });
});

it("describes a step in words", () => {
  const wf = read(every);
  const said = (id: string) => Object.fromEntries(wf.flows.flatMap((f) => f.stages.flatMap((s) => steps(s.tasks).filter((t) => t.id === id).flatMap((t) => describeStep(wf, f, t)))));
  expect(said("fill")).toEqual({ "Done by": "CFO", "Fills in": "Rent", Uploads: "Deed" });
  expect(said("ok")["Approved by"]).toBe("Head or above\nOne level above whoever started it");
  expect(said("ok")["Can also go"]).toBe("Send back: goes to “Fill”");
  expect(said("rest")).toEqual({ "Done by": "The system", Waits: "For 3 days" });
  // issue 505: an approver's own name for the step, and what they fill in
  const ok = wf.flows.flatMap((f) => f.stages.flatMap((s) => steps(s.tasks))).find((t) => t.id === "ok");
  Object.assign(ok?.approval?.chain[0] ?? {}, { name: "Sign off", form: "deal" });
  expect(said("ok")["Approved by"]).toBe("Head or above, as “Sign off”, who fills in Rent, Deed\nOne level above whoever started it");
});

it("names the button a route follows", () => {
  const ask = { id: "ask", name: "Ask", performer: by, outcomes: [{ id: "yes", label: "Approved" }, { id: "no", label: "No", to: "@close" }], route: [{ when: { field: "rent", op: "gt", value: 5 }, to: "rest", label: "Over 10 L", outcome: "yes" }] };
  const wf = read(edit(TASKS, [ask, ...tasks]));
  const [flow] = wf.flows;
  const step = steps(flow?.stages[0]?.tasks ?? []).find((s) => s.id === "ask");
  if (!flow || !step) throw new Error("no step");
  expect(Object.fromEntries(describeStep(wf, flow, step))["Can also go"]).toBe("Approved, Over 10 L: goes to “Rest”");
});

// issue 552
it.each([["stop", "No: they stop"], ["finish", "No: they finish their open steps first"], [undefined, undefined]])("says what a rejected stage does to the others: %s", (others, said) => {
  const ask = { id: "ask", name: "Ask", performer: by, outcomes: [{ id: "yes", label: "Yes" }, { id: "no", label: "No", to: "@reject_stage", others }] };
  const wf = read(edit(TASKS, [ask, ...tasks]));
  const [flow] = wf.flows;
  const step = steps(flow?.stages[0]?.tasks ?? []).find((s) => s.id === "ask");
  if (!flow || !step) throw new Error("no step");
  const rows = Object.fromEntries(describeStep(wf, flow, step));
  expect(rows.Choices).toBe("Yes\nNo: ends the stage as rejected");
  expect(rows["Other teams then"]).toBe(said);
});

it("says it for each way the step may end the stage", () => {
  const no = { to: "@reject_stage" };
  const ask = { id: "ask", name: "Ask", performer: by, outcomes: [{ id: "yes", label: "Yes" }, { id: "no", label: "No", ...no, others: "finish" }, { id: "never", label: "Never", ...no, others: "stop" }], route: [{ when: { field: "rent", op: "gt", value: 5 }, ...no, label: "Too dear", outcome: "yes", others: "stop" }], sla: { due: "P1D", on_breach: { after: "P1D", do: "end_stage", others: "finish" } } };
  const wf = read(edit(TASKS, [ask, ...tasks]));
  const [flow] = wf.flows;
  const step = steps(flow?.stages[0]?.tasks ?? []).find((s) => s.id === "ask");
  if (!flow || !step) throw new Error("no step");
  expect(Object.fromEntries(describeStep(wf, flow, step))["Other teams then"]).toBe("No: they finish their open steps first\nNever: they stop\nYes, Too dear: they stop\nIf late: they finish their open steps first");
});

describe("diff", () => {
  const from = read(every);
  const against = (path: (string | number)[], value: unknown) => Object.fromEntries(diff(from, read(edit(path, value))));

  it("is empty for the same workflow, whatever order its keys are in or defaults it spells out", () => {
    const stored = JSON.parse(JSON.stringify(every, (_, v: unknown) => (v && typeof v === "object" && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).reverse()) : v))) as Doc;
    Object.assign((stored.flows as Doc[])[1] ?? {}, { watch: [], schedule: null });
    Object.assign((stored.fields as { rent: Doc }).rent, { since: 3 }); // publish stamps it
    expect([...diff(from, read(stored))]).toEqual([]);
    expect(elsewhere(every, stored)).toEqual([]);
  });

  it("marks a step whose form changed, and the stage and flow around it", () => {
    expect(against(["fields", "deed", "label"], "Title deed")).toEqual({ site: "changed", "site/one": "changed", "site/one/fill": "changed" });
  });

  it("marks the start when its form changed, the stage when only its order or a branch did", () => {
    expect(against(["flows", 1, "start", "performers"], [{ department: "ops", level: 2 }])).toEqual({ renewal: "changed", "start:renewal": "changed" });
    expect(against([...TASKS, 1, "branches", 0, "label"], "Expensive")).toEqual({ site: "changed", "site/one": "changed" });
  });

  it("lists a removed step and draws it where it was", () => {
    const to = read(edit(TASKS, tasks.toSpliced(4, 1)));
    expect(Object.fromEntries(diff(from, to))).toMatchObject({ "site/one/rest": "removed" });
    expect(idsOf(withRemoved(from, to))).toEqual(idsOf(from));
  });

  it("doesn't draw a step twice when it moved into a block", () => {
    const both = { key: "both", lanes: [...(tasks[2] as { lanes: unknown[] }).lanes, [tasks[4]]] };
    const ids = idsOf(withRemoved(from, read(edit(TASKS, tasks.with(2, both).toSpliced(4, 1)))));
    expect(ids).toContain("rest");
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("names what changed outside the flows", () => {
    expect(elsewhere(every, { ...every, apps: { theme: "fog" } })).toEqual(["Pages and look"]);
  });
});

describe("period", () => {
  it("reads M as months before T and minutes after it", () => {
    expect(period("-P30D")).toBe("30 days");
    expect(period("P1M")).toBe("1 month");
    expect(period("PT30M")).toBe("30 minutes");
    expect(period("PT4H")).toBe("4 hours");
    expect(period("P2W")).toBe("2 weeks");
  });
});

it("reads a milestone as its stage and names the step it waits for (issue 409)", () => {
  const doc = {
    schema_version: 9,
    org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }] }] },
    flows: [
      {
        key: "site",
        name: "Sites",
        case_label: "Site",
        start: { performers: [by], form: "" },
        stages: [
          { key: "legal", name: "Legal", department: "ops", tasks: [{ id: "sign", name: "Sign LOI", performer: by }, { id: "reg", name: "Register", performer: by }] },
          { key: "fit", name: "Fit-out", department: "ops", after: [{ stage: "legal", step: "sign" }, { stage: "legal", step: "reg", needs: "success" }], if_not_met: { reason: "Not cleared" }, tasks: [{ id: "build", name: "Build", performer: by }] },
        ],
      },
    ],
  };
  const wf = read(doc);
  const [flow] = wf.flows;
  if (!flow) throw new Error("no flow");
  const [legal, fit] = flow.stages;
  if (!legal || !fit) throw new Error("no stages");
  expect(fit.after).toEqual(["legal"]);
  expect(describeStage(wf, flow, fit).find(([k]) => k === "Starts after")?.[1]).toBe("Legal (Sign LOI, Register)");
  // issue 549: a line for each step waited for, apart from each other
  const lines = layout(wf, "stages", new Set(), new Map()).links.filter((l) => l.to.endsWith("/fit"));
  expect(lines.map((l) => [l.label, l.shift])).toEqual([["Sign LOI", -17], ["Register", 17]]);
  // issue 546: what the stage does when a step it waits for can't succeed any more
  expect(describeStage(wf, flow, fit).find(([k]) => k === "If that can't happen")?.[1]).toBe("The case is rejected: Not cleared");
  expect(describeStage(wf, flow, legal).find(([k]) => k === "Starts after")?.[1]).toBe("The start form");
});

it("issue 547: a stage says how many of its triggers are enough, and a change of that is a change", () => {
  const stage = (key: string, name: string, after: unknown[] = []) => ({ key, name, department: "ops", after, tasks: [{ id: `${key}_do`, name: `Do ${name}`, performer: by }] });
  const draft = (after: unknown[]) =>
    read({
      schema_version: 9,
      org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }] }] },
      flows: [{ key: "site", name: "Sites", case_label: "Site", start: { performers: [by], form: "" }, stages: [stage("legal", "Legal"), stage("design", "Design"), stage("tax", "Tax"), stage("fit", "Fit-out", after)] }],
    });
  const starts = (after: unknown[]) => {
    const wf = draft(after);
    const flow = wf.flows[0];
    const fit = flow?.stages[3];
    if (!flow || !fit) throw new Error("no stage");
    return [fit.after, describeStage(wf, flow, fit).find(([k]) => k === "Starts after")?.[1]];
  };
  expect(starts(["legal", { any: ["tax", "design"] }])).toEqual([["legal", "tax", "design"], "Legal, any of (Tax, Design)"]);
  expect(starts([{ any: [{ stage: "legal", step: "legal_do" }, "tax", "design"], at_least: 2 }])[1]).toBe("at least 2 of (Legal (Do Legal), Tax, Design)");
  const marks = diff(draft(["legal", "design"]), draft([{ any: ["legal", "design"] }]));
  expect(marks.get("site/fit")).toBe("changed");
});

it("issue 548: a step says what it waits for itself, and a change of that is a change", () => {
  const draft = (more: object) =>
    read({
      schema_version: 9,
      org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }] }] },
      flows: [
        {
          key: "site",
          name: "Sites",
          case_label: "Site",
          start: { performers: [by], form: "" },
          stages: [
            { key: "legal", name: "Legal", department: "ops", tasks: [{ id: "loi", name: "Sign LOI", performer: by }] },
            { key: "fit", name: "Fit-out", department: "ops", tasks: [{ key: "all", lanes: [[{ id: "draw", name: "Draw", performer: by }], [{ id: "build", name: "Build", performer: by, ...more }]] }] },
          ],
        },
      ],
    });
  const said = (more: object) => {
    const wf = draft(more);
    const flow = wf.flows[0];
    const build = flow && steps(flow.stages[1]?.tasks ?? []).find((t) => t.id === "build");
    if (!flow || !build) throw new Error("no step");
    return describeStep(wf, flow, build).slice(0, 2);
  };
  const after = [{ stage: "legal", step: "loi" }, { any: [{ stage: "fit", step: "draw" }, "legal"] }];
  expect(said({ after, if_not_met: "skip" })).toEqual([
    ["Starts after", "Legal (Sign LOI), any of (Fit-out (Draw), Legal)"],
    ["If that can't happen", "It is skipped"],
  ]);
  expect(said({})[0]?.[0]).toBe("Done by");
  // issue 507: a step its stage doesn't wait for
  expect(said({ holds_stage: false })[1]).toEqual(["Holds its stage", "No. When the stage ends, it stays open until the case ends"]);
  expect(said({ holds_stage: false, at_stage_end: "close" })[1]?.[1]).toBe("No. When the stage ends, it closes too");
  expect(said({ not_done_by: ["loi", "draw"] })[1]).toEqual(["Not done by whoever did", "Sign LOI\nDraw"]);
  expect(diff(draft({}), draft({ after })).get("site/fit/build")).toBe("changed");
});

it("issue 547: a sub-flow among several triggers is one choice, however many stages it ends with", () => {
  const stage = (key: string, name: string, after: unknown[] = []) => ({ key, name, department: "ops", after, tasks: [] });
  const wf = read({
    schema_version: 9,
    org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }] }] },
    subflows: { kyc: { name: "KYC", stages: [stage("x", "Identity"), stage("y", "Address")] } },
    flows: [{ key: "site", name: "Sites", case_label: "Site", start: { performers: [by], form: "" }, stages: [stage("a", "Legal"), { key: "vendor", use: "kyc" }, stage("fit", "Fit-out", [{ any: ["vendor", "a"] }])] }],
  });
  const flow = wf.flows[0];
  const fit = flow?.stages.at(-1);
  if (!flow || !fit) throw new Error("no stage");
  expect(fit.after).toEqual(["x", "y", "a"]);
  expect(describeStage(wf, flow, fit).find(([k]) => k === "Starts after")?.[1]).toBe("any of (Identity and Address, Legal)");
  expect(layout(wf, "stages", new Set(), new Map()).links.map((l) => l.label).filter((l) => l?.includes("any of"))).toEqual(["any of 2", "any of 2", "any of 2"]);
});

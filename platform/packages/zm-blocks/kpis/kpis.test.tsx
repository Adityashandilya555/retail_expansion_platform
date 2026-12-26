import { ajv } from "@zm/forms";
import { ICONS, KPI_TONES, MotionScope } from "@zm/ui";
import { MantineProvider } from "@mantine/core";
import { cleanup, render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { describe, expect, test } from "vitest";
import workflowSchema from "../../schema/workflow.schema.json";
import { DRAWINGS } from "./drawings";
import { marks, scaled, smooth, type KpiData } from "./drawings/shared";
import { captionOf, KPI_PURPOSES, KPI_TEMPLATES, KpiCard, kpiTemplate, templatesFor, words } from "./index";
import library from "./templates.json";
import schema from "./templates.schema.json";

const draw = (ui: ReactElement) => render(<MantineProvider>{ui}</MantineProvider>);
const template = (key: string) => {
  const t = kpiTemplate(key);
  if (!t) throw new Error(`no template ${key}`);
  return t;
};

describe("the library (templates.json)", () => {
  test("follows its schema, and every name in it exists", () => {
    const valid = ajv.compile(schema);
    expect(valid(library), ajv.errorsText(valid.errors)).toBe(true);
    const keys = KPI_TEMPLATES.map((t) => t.key);
    expect(new Set(keys).size).toBe(keys.length);
    const more = ["calendar-check", "hourglass", "ticket", "triangle-alert"];
    for (const t of KPI_TEMPLATES) {
      expect(KPI_PURPOSES.map((p) => p.key), t.key).toContain(t.purpose);
      expect(Object.keys(DRAWINGS), t.key).toContain(t.drawing);
      expect([...Object.keys(ICONS), ...more], t.key).toContain(t.icon);
    }
    // every purpose has templates, and every drawing is used
    for (const p of KPI_PURPOSES) expect(KPI_TEMPLATES.some((t) => t.purpose === p.key), p.key).toBe(true);
    for (const d of Object.keys(DRAWINGS)) expect(KPI_TEMPLATES.some((t) => t.drawing === d), d).toBe(true);
  });

  test("fits only KPI types a workflow.json can hold", () => {
    const types = JSON.stringify((workflowSchema as { $defs: Record<string, unknown> }).$defs["Kpi"]);
    for (const type of new Set(KPI_TEMPLATES.flatMap((t) => t.fits))) expect(types).toContain(`"${type}"`);
  });

  test("a sample has what its template needs, and its caption has no gap", () => {
    for (const t of KPI_TEMPLATES) {
      for (const need of t.needs) expect(t.sample[need], `${t.key}.${need}`).toBeTruthy();
      const caption = captionOf(t, t.sample);
      expect(caption, t.key).toBeTruthy();
      expect(`${caption}${words(t.label)}${words(t.period)}`, t.key).not.toMatch(/[{}]/);
    }
  });
});

test("the client's own word for a case is in every text", () => {
  const outlets = { one: "Outlet", many: "Outlets" };
  expect(words("Active {case} pipeline", outlets)).toBe("Active outlet pipeline");
  expect(words("{Cases} launched", outlets)).toBe("Outlets launched");
  draw(<KpiCard template={template("cases_launched")} data={{ value: 3, series: [1, 2, 3] }} nouns={outlets} />);
  expect(screen.getByText("Outlets launched")).toBeTruthy();
});

test("a caption about a figure the data lacks is left out, not drawn with a hole", () => {
  expect(captionOf(template("overdue_cases"), { value: 3, of: 33 })).toBe("Of 33 open sites");
  expect(captionOf(template("overdue_cases"), { value: 3 })).toBeUndefined();
  expect(captionOf(template("launches_against_plan"), { value: 23, of: 20 })).toBe("0 to go of 20 planned");
  expect(captionOf(template("awaiting_approval"), { value: 2, groups: [{ key: "a", label: "Legal", value: 1 }, { key: "b", label: "Finance", value: 2 }] })).toBe("Longest queue: Finance");
});

describe("templatesFor: the choice at compile time", () => {
  const keys = (kpi: Parameters<typeof templatesFor>[0]) => templatesFor(kpi).map((t) => t.key);
  test("only templates for the KPI's type whose drawing has its data", () => {
    expect(keys({ type: "duration", per: "month" })[0]).toBe("offer_to_launch");
    expect(keys({ type: "duration" })).toEqual(["days_in_stage"]); // no series, so no trend
    expect(keys({ type: "overdue", of: "open_sites" })).toEqual(expect.arrayContaining(["overdue_tasks", "overdue_cases"]));
    expect(keys({ type: "sum", of: "budget" })[0]).toBe("budget_used");
    expect(keys({ type: "stage_duration" })).toEqual(["days_by_stage", "days_in_stage"]); // its stages are its groups
    expect(keys({ type: "nonsense" })).toEqual([]);
  });
  test("every KPI type has a template, even with nothing but a value", () => {
    for (const type of ["duration", "count", "open", "rejected", "closed", "stage_duration", "average"]) expect(keys({ type }).length, type).toBeGreaterThan(0);
  });
  test("the retail template's own KPIs each find one", () => {
    for (const kpi of [{ type: "count", per: "month" }, { type: "duration", per: "month" }, { type: "open", per: "month" }, { type: "overdue", of: "open" }, { type: "stage_duration" }])
      expect(templatesFor(kpi).length, kpi.type).toBeGreaterThan(0);
  });
});

describe("drawings", () => {
  const EDGES: KpiData[] = [
    { value: 0, of: 0 },
    { value: 0, of: 12, series: [0, 0, 0], groups: [] },
    { value: 5, of: 5, series: [4], groups: [{ key: "a", label: "A", value: 5 }] },
    { value: 9000, of: 12000, series: [null, 3, null, 9], groups: Array.from({ length: 30 }, (_, i) => ({ key: `${i}`, label: `G${i}`, value: i % 7 ? i : null })) },
    { value: 130, of: 100 }, // over the whole
    { value: -4 },
  ];
  test("every one draws its sample and every edge without a broken number", () => {
    for (const t of KPI_TEMPLATES)
      for (const data of [t.sample, ...EDGES]) {
        const { container } = draw(<KpiCard template={t} data={data} />);
        expect(container.innerHTML, `${t.key} ${JSON.stringify(data)}`).not.toMatch(/NaN|Infinity|undefined/);
        cleanup();
      }
  });
  test("marks: exact while they fit, in proportion past that, never all or none when it isn't", () => {
    expect(marks({ value: 7, of: 10 }, 15)).toEqual({ filled: 7, total: 10 });
    expect(marks({ value: 1, of: 900 }, 20)).toEqual({ filled: 1, total: 20 });
    expect(marks({ value: 899, of: 900 }, 20)).toEqual({ filled: 19, total: 20 });
    expect(marks({ value: 0, of: 900 }, 20)).toEqual({ filled: 0, total: 20 });
  });
  test("a flat series runs through the middle; a curve needs two points", () => {
    expect(scaled([4, null, 4])).toEqual([0.5, 0.5]);
    expect(smooth([[0, 0]])).toBe("");
  });
});

test("one of a thing is singular", () => {
  const unit = (key: string, value: number) => {
    const text = draw(<KpiCard template={template(key)} data={{ value }} />).container.querySelector(".k-unit")?.textContent;
    cleanup();
    return text;
  };
  expect([unit("cases_by_city", 1), unit("cases_by_city", 2), unit("days_to_approve", 1), unit("nearest_rival", 1)]).toEqual(["site", "sites", "day", "m"]);
});

test("more reasons than fit are left out, not piled up", () => {
  const groups = Array.from({ length: 12 }, (_, i) => ({ key: `g${i}`, label: `Group ${i}`, value: 40 - i }));
  const { container } = draw(<KpiCard template={template("rejected_by_reason")} data={{ value: 400, groups }} />);
  const tops = [...container.querySelectorAll(".k-art rect")].map((r) => Number(r.getAttribute("y")));
  expect(Math.min(...tops)).toBeGreaterThan(0);
  cleanup();
});

test("the slowest stage is drawn, however many there are", () => {
  const groups = Array.from({ length: 14 }, (_, i) => ({ key: `s${i}`, label: `Stage ${i}`, value: i === 13 ? 90 : 5 + i }));
  const { container } = draw(<KpiCard template={template("days_by_stage")} data={{ value: 12, groups }} />);
  const figures = [...container.querySelectorAll(".k-art text")].map((e) => e.textContent);
  expect(figures).toHaveLength(10);
  expect(figures.at(-1)).toBe("90");
  cleanup();
});

test("every clip a drawing refers to is in it", () => {
  for (const t of KPI_TEMPLATES) {
    const { container } = draw(<KpiCard template={t} data={t.sample} />);
    for (const e of container.querySelectorAll("[clip-path]")) {
      const id = e.getAttribute("clip-path")?.slice(5, -1);
      expect([...container.querySelectorAll("clipPath")].some((c) => c.id === id), `${t.key} ${id}`).toBe(true);
    }
    cleanup();
  }
});

test("past its goal, a drawing about one turns to the late colour", () => {
  for (const key of ["days_to_approve", "rent_to_sales"]) {
    const { of } = template(key).sample;
    const late = (value: number) => draw(<KpiCard template={template(key)} data={{ value, of }} />).container.querySelector(".k-over") !== null;
    expect([late((of ?? 0) - 1), late(of ?? 0)], key).toEqual([false, false]);
    cleanup();
    expect(late((of ?? 0) + 1), key).toBe(true);
    cleanup();
  }
});

test("a card never shows a placeholder, whatever the client calls its cases", () => {
  for (const t of KPI_TEMPLATES) {
    const { container } = draw(<KpiCard template={t} data={t.sample} nouns={{ one: "outlet", many: "outlets" }} />);
    const card = container.querySelector(".zm-kpi"); // the card alone: Mantine puts its own CSS beside it
    expect(card?.textContent, t.key).toBeTruthy();
    expect(card?.textContent, t.key).not.toMatch(/[{}]|\bsites?\b/i);
    cleanup();
  }
});

test("the figure is text; the drawing is not read out; no value shows a dash and no drawing", () => {
  const { container } = draw(<KpiCard template={template("overdue_cases")} data={{ value: 3, of: 33 }} delta={{ text: "−2", up: false, good: true }} />);
  expect(container.querySelector(".k-figure")?.textContent).toBe("3sites");
  expect(container.querySelector(".k-art")?.getAttribute("aria-hidden")).toBe("true");
  expect(container.querySelector(".k-delta")?.textContent).toBe("−2 against the period before");
  cleanup();
  const none = draw(<KpiCard template={template("offer_to_launch")} data={{ value: null }} />).container;
  expect(none.querySelector(".k-figure")?.textContent).toBe("—");
  expect(none.querySelector(".k-art")?.childElementCount).toBe(0);
});

test("the look's motion level decides how much it moves; `none` beats what a page asks for", () => {
  const play = (level: "none" | "subtle" | "expressive", asked?: "always") => {
    const { container } = draw(
      <MotionScope level={level}>
        <KpiCard template={template("nearest_rival")} data={{ value: 1 }} play={asked} />
      </MotionScope>,
    );
    const at = container.querySelector(".zm-kpi")?.getAttribute("data-play");
    cleanup();
    return at;
  };
  expect(play("none")).toBe("still");
  expect(play("none", "always")).toBe("still");
  expect(play("subtle")).toBe("hover");
  expect(play("expressive")).toBe("always");
});

test("a card is on one of the look's tones, by name", () => {
  for (const tone of KPI_TONES) {
    const { container } = draw(<KpiCard template={template("budget_used")} data={{ value: 1, of: 2 }} tone={tone} accent="plum" />);
    expect(container.querySelector(".zm-kpi")?.getAttribute("data-tone")).toBe(tone);
    cleanup();
  }
});

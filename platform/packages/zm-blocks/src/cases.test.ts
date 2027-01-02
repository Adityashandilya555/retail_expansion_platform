import { expect, test } from "vitest";
import { currentStage, placeText, stagesOf } from "./cases";
import { sampleCases, sampleUi } from "./test";

const [flow] = sampleUi.flows;
const [first] = sampleCases;
if (!flow || !first) throw new Error("the fixtures have a flow and a case");
const at = (...stages: [state: string, started: string | null][]) =>
  first.stages.map((s, i) => ({ ...s, state: stages[i]?.[0], started_at: stages[i]?.[1] ?? null })) as typeof first.stages;
const NOV = (day: number) => `2026-11-${String(day).padStart(2, "0")}T00:00:00Z`;

test.each(["withdrawn", "closed", "closing"] as const)("issue 731: a %s case is where it stopped; the stages it never reached are closed too", (status) => {
  const c = { status, stages: at(["done", NOV(1)], ["closed", NOV(9)], ["closed", null]) };
  expect(currentStage(c)?.key).toBe("legal");
  expect(stagesOf(c)).toEqual(["legal"]);
  expect(placeText(flow, status, currentStage(c))).toBe("Stopped at Legal");
  // between two stages: none was running
  expect(currentStage({ status, stages: at(["done", NOV(1)], ["done", NOV(9)], ["closed", null]) })?.key).toBe("legal");
});

test("of stages side by side, the one that closed the case is where it stopped, whichever began last", () => {
  for (const design of [["closed", NOV(9)], ["closed", NOV(12)], ["done", NOV(12)]] as [string, string][]) {
    const stages = at(["done", NOV(1)], ["closed", NOV(9)], design).map((s) => ({ ...s, ended_case: s.key === "legal" }));
    expect(currentStage({ status: "closed", stages })?.key).toBe("legal");
    expect(stagesOf({ status: "closed", stages })).toEqual(["legal"]);
  }
});

test("a person closed it with two stages running: it is in both, as it was while open, and a list names its own", () => {
  const c = { status: "closed" as const, stages: at(["done", NOV(1)], ["closed", NOV(9)], ["closed", NOV(9)]) };
  expect(stagesOf(c)).toEqual(["legal", "design"]);
  expect(currentStage(c)?.key).toBe("legal");
  expect(currentStage(c, ["design"])?.key).toBe("design");
});

test("a case that runs or completed is where it was before", () => {
  expect(placeText(flow, "open", currentStage({ status: "open", stages: at(["done", NOV(1)], ["open", NOV(9)], ["queued", null]) }))).toBe("At Legal");
  expect(placeText(flow, "completed", currentStage({ status: "completed", stages: at(["done", NOV(9)], ["done", NOV(2)], ["done", NOV(1)]) }))).toBe("At Design");
  expect(placeText(flow, "open", currentStage({ status: "open", stages: at(["queued", null], ["queued", null], ["queued", null]) }))).toBe("Not started");
});

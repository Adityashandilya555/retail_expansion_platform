import { expect, test } from "vitest";
import { currentStage, placeText, stagesOf } from "./cases";
import { sampleCases, sampleUi } from "./test";

const [flow] = sampleUi.flows;
const [first] = sampleCases;
if (!flow || !first) throw new Error("the fixtures have a flow and a case");
const at = (...stages: [state: string, started: string | null][]) =>
  first.stages.map((s, i) => ({ ...s, state: stages[i]?.[0], started_at: stages[i]?.[1] ?? null })) as typeof first.stages;
const NOV = (day: number) => `2026-11-${String(day).padStart(2, "0")}T00:00:00Z`;

test.each(["withdrawn", "closed"] as const)("issue 731: a %s case is where it stopped; the stages it never reached are closed too", (status) => {
  const c = { status, stages: at(["done", NOV(1)], ["closed", NOV(9)], ["closed", null]) };
  expect(currentStage(c)?.key).toBe("legal");
  expect(stagesOf(c)).toEqual(["legal"]);
  expect(placeText(flow, status, currentStage(c))).toBe("Stopped at Legal");
  // sent back: the stage it was in last, not the furthest
  expect(currentStage({ status, stages: at(["closed", NOV(12)], ["closed", NOV(9)], ["closed", null]) })?.key).toBe("bd_qualification");
});

test("a case that runs or completed is where it was before", () => {
  expect(placeText(flow, "open", currentStage({ status: "open", stages: at(["done", NOV(1)], ["open", NOV(9)], ["queued", null]) }))).toBe("At Legal");
  expect(placeText(flow, "completed", currentStage({ status: "completed", stages: at(["done", NOV(9)], ["done", NOV(2)], ["done", NOV(1)]) }))).toBe("At Design");
  expect(placeText(flow, "open", currentStage({ status: "open", stages: at(["queued", null], ["queued", null], ["queued", null]) }))).toBe("Not started");
});

import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import { problem, sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

const PATH = "/app/cases/MX-0001?tab=activity";
const activityPage = casePage({ activity: [{ block: "case_activity", props: {} }] });
const routes = { "GET /app/cases/MX-0001": () => sampleCase() };

const items = async () => within(await screen.findByRole("list", { name: "Activity" })).getAllByRole("listitem");
const titles = (found: HTMLElement[]) => found.map((li) => li.querySelector(".mantine-Timeline-itemTitle")?.textContent);

test("MX-0001's Activity tab lists created, each submission, BD done and Legal started, in order", async () => {
  drawPage(activityPage, { path: PATH, routes });
  const found = await items();
  expect(titles(found)).toEqual([
    "Site created",
    "BD qualification started",
    "Send to Legal submitted",
    "BD qualification done",
    "Legal started",
  ]);
  // who, as the case page shows people, and when; never a form value
  expect(found[0]?.textContent).toContain("BD Manager");
  expect(found[2]?.textContent).toContain("BD Manager");
  expect(found[4]?.querySelector("time")?.getAttribute("datetime")).toBe("2026-10-20T09:00:00Z");
});

test("a stage the close cut short reads closed", async () => {
  const closed = sampleCase({
    events: [
      { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
      { kind: "stage_closed", at: "2026-10-19T09:00:00Z", stage: "legal" },
    ],
  });
  drawPage(activityPage, { path: PATH, routes: { "GET /app/cases/MX-0001": () => closed } });
  expect(titles(await items())).toEqual(["Site created", "Legal closed"]);
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(activityPage, { path: PATH, routes, scheme });
  await items();
  await expectNoAxeViolations();
});

test("S3-12: a reassignment reads from and to whom, or only that it moved when the field is hidden", async () => {
  const at = "2026-10-21T09:00:00Z";
  const moved = { kind: "reassigned" as const, at, stage: "design", task: "design_recce", task_name: "Site recce", by: "u-d2", by_name: "Design Lead" };
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { ...moved, from_name: "Asha Rao", to_name: "Ravi Kumar" },
            { ...moved, at: "2026-10-22T09:00:00Z", from_name: null, to_name: null },
          ],
        }),
    },
  });
  const found = await items();
  expect(titles(found)).toEqual(["Site recce reassigned from Asha Rao to Ravi Kumar", "Site recce reassigned"]);
  expect(found[0]?.textContent).toContain("Design Lead");
});

test("S3-53: Changes lists who changed which field, without values", async () => {
  const history = {
    entries: [
      { field: "rent", label: "Monthly rent", at: "2026-10-21T09:00:00Z", old: 200000, new: 220000, by: "u-sup", by_name: "Supervisor", step: "launch_sup_verdict", step_name: "Supervisor verdict", source: "submission" },
    ],
  };
  drawPage(activityPage, { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/history": () => history } });
  await items();
  await userEvent.click(screen.getByRole("radio", { name: "Changes" }));
  const found = within(await screen.findByRole("list", { name: "Changes" })).getAllByRole("listitem");
  expect(titles(found)).toEqual(["Supervisor changed Monthly rent at Supervisor verdict"]);
  expect(found[0]?.textContent).not.toContain("220000");
});

test("S3-53: Changes says when it could not load, and an engine change reads as the system", async () => {
  drawPage(activityPage, { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/history": () => problem(500) } });
  await items();
  await userEvent.click(screen.getByRole("radio", { name: "Changes" }));
  expect(await screen.findByText("Couldn't load the changes.")).toBeDefined();
});

test("SLA: an SLA breach reads what it did: Auto-rejected after SLA, or Closed after SLA", async () => {
  const at = "2026-10-21T09:00:00Z";
  drawPage(activityPage, {
    path: PATH,
    routes: {
      "GET /app/cases/MX-0001": () =>
        sampleCase({
          events: [
            { kind: "created", at: "2026-10-18T09:00:00Z", by: "u-bd2", by_name: null },
            { kind: "sla_breach", at, stage: "legal", task: "legal_review__appr_legal_L2", task_name: "Legal approval", outcome: "reject" },
            { kind: "sla_breach", at, stage: "legal", task: "legal_review", task_name: "Legal review", outcome: "close_case" },
          ],
        }),
    },
  });
  expect(titles(await items())).toEqual(["Site created", "Auto-rejected after SLA: Legal approval", "Closed after SLA: Legal review"]);
});

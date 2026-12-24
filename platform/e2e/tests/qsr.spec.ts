// qsr-local (QSR template): one store from start to finish through four departments, with Legal's
// three levels (L1 fills, L2 then L3 approve). Every step is done in the browser by the role it
// belongs to; before it, that person's inbox lists it and people of other departments see nothing
// of the case (the role scoping matrix.py `check` asserted, S1-17).
import { expect, test } from "@playwright/test";
import { client, complete, expectNothingFor, expectWaiting, People, startCase } from "./support";

test.describe.configure({ mode: "serial" });

let people: People;
let code = "";

test.beforeAll(async ({ browser }) => {
  people = new People(browser, client("qsr"));
});

test.afterAll(async () => {
  await people.close();
});

/** `role` has `task` waiting; each of `others` sees nothing of the case. Then `role` does it. */
async function step(role: string, task: string, button: string, others: string[], answers = {}) {
  const page = await people.as(role);
  await expectWaiting(page, code, task);
  for (const other of others) await expectNothingFor(await people.as(other), code);
  await complete(page, code, task, button, answers);
}

test("BD L1 starts a store and fills its brief; BD L2 approves the site", async () => {
  const bd1 = await people.as("bd1");
  code = await startCase(bd1, "stores", "Store", { "Store name": "E2E Koramangala", City: "Bengaluru", "Drive-thru": "No" });
  expect(code).toMatch(/^QSR-\d{4,}$/);
  await step("bd1", "Site brief", "Submit", ["bd2", "legal1", "design1"], { "Monthly rent": "185000", "Carpet area (sq ft)": "1200" });
  await step("bd2", "Approve site", "Approve", ["bd1", "legal1", "design1", "budget1"]);
});

test("Legal goes up its three levels: L1 fills the licences, L2 and L3 approve", async () => {
  // L1 "or above" may fill the licences, so L2 and L3 have it too; each approval is its level's alone
  await expectWaiting(await people.as("legal3"), code, "Statutory licences");
  await step("legal1", "Statutory licences", "Submit", ["bd1", "design2", "budget1"], {
    "FSSAI number": "11224999000123",
    "Valid until": "2027-12-31",
  });
  await step("legal2", "Statutory licences: Legal & Statutory L2 approval", "Approve", ["legal1", "legal3", "bd2"]);
  await step("legal3", "Statutory licences: Legal & Statutory L3 approval", "Approve", ["legal1", "legal2", "design2"]);
});

test("Design, in parallel: L1 submits the layout, L2 approves it", async () => {
  await step("design1", "Store layout", "Submit", ["design2", "legal1", "budget1"]);
  await step("design2", "Review layout", "Approve", ["design1", "bd2", "budget2"]);
});

test("Budget, once Legal and Design are done: L1 estimates capex, L2 approves; the store is finished", async () => {
  await step("budget1", "Capex estimate", "Submit", ["budget2", "design1", "legal3"], { "Capex total": "4200000" });
  await step("budget2", "Capex estimate: Budget L2 approval", "Approve", ["budget1", "bd1"]);
  for (const role of Object.keys(people.client.users)) await expectNothingFor(await people.as(role), code);

  const bd1 = await people.as("bd1");
  await bd1.goto(`/app/cases/${code}?tab=tasks`);
  await expect(bd1.getByText("Completed", { exact: true }).first()).toBeVisible(); // ended at its end, not cut short
  const history = bd1.getByRole("table", { name: "Decision history" });
  for (const task of ["Site brief", "Approve site", "Statutory licences", "Review layout", "Capex estimate: Budget L2 approval"]) {
    await expect(history.getByRole("cell", { name: task, exact: true }).first()).toBeVisible();
  }
});

test("a rejected approval rejects the store (issue 552): Design's open step closes too, and the store says why", async () => {
  const bd1 = await people.as("bd1");
  code = await startCase(bd1, "stores", "Store", { "Store name": "E2E Hennur", City: "Bengaluru", "Drive-thru": "No" });
  await step("bd1", "Site brief", "Submit", [], { "Monthly rent": "185000", "Carpet area (sq ft)": "1200" });
  await step("bd2", "Approve site", "Approve", []);
  await expectWaiting(await people.as("design1"), code, "Store layout");
  await step("legal1", "Statutory licences", "Submit", [], { "FSSAI number": "11224999000123", "Valid until": "2027-12-31" });
  const approval = "Statutory licences: Legal & Statutory L2 approval";
  await step("legal2", approval, "Reject", [], { Comment: "Title is disputed" });
  await expectNothingFor(await people.as("design1"), code);

  await bd1.goto(`/app/cases/${code}`);
  await expect(bd1.getByText("Rejected", { exact: true }).first()).toBeVisible();
  await expect(bd1.getByText(`Rejected at ${approval}: Title is disputed (E2E Legal L2)`)).toBeVisible();
});

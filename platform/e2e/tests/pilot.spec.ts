// pilot-local (Matrix Retail template): one site through BD, Legal, Finance and into Design, the
// run matrix.py `check` made (S1-17), in the browser. Each step is done by the role it belongs to;
// before it, that person's inbox lists it and people of other departments see nothing of the case.
import { expect, test } from "@playwright/test";
import { client, complete, expectMenu, expectNoAccess, expectNothingFor, expectWaiting, People, startCase } from "./support";

test.describe.configure({ mode: "serial" });

let people: People;
let code = "";

test.beforeAll(async ({ browser }) => {
  people = new People(browser, client("pilot"));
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

test("Each department's menu holds its own pages, and another department's page doesn't open by URL", async () => {
  const shared = ["Home", "Sites"];
  await expectMenu(await people.as("bd1"), [...shared, "Business development"], ["Legal", "Design", "Management"]);
  await expectMenu(await people.as("legal1"), [...shared, "Legal"], ["Business development", "Design", "Management"]);
  await expectMenu(await people.as("design2"), [...shared, "Design"], ["Business development", "Legal", "Management"]);
  await expectMenu(await people.as("admin1"), [...shared, "Business development", "Legal", "Design", "Management"], []);
  const legal1 = await people.as("legal1");
  await legal1.goto("/app/bd");
  await expect(legal1.getByRole("heading", { name: "Page not found" })).toBeVisible();
});

test("BD: L1 starts a site and fills it in, L2 shortlists, approves and sends it on", async () => {
  const bd1 = await people.as("bd1");
  code = await startCase(bd1, "sites", "Site", {
    "Site name": "E2E Indiranagar",
    City: "Bengaluru",
    Address: "100 Feet Road, Indiranagar",
    "Store model": "Kiosk",
  });
  expect(code).toMatch(/^MX-\d{4,}$/);
  // before the case reaches Legal it doesn't exist there, even by a pasted link: L1's scope is
  // their own cases, L2's their department's
  const review = await expectWaiting(await people.as("bd2"), code, "Review site draft");
  for (const outsider of ["legal1", "legal2"]) await expectNoAccess(await people.as(outsider), code, "Site", review);
  await step("bd2", "Review site draft", "Shortlist", ["bd1", "legal1", "design2", "admin1"]);
  await step("bd1", "Submit site details", "Submit", ["legal2", "design1"], {
    "Carpet area (sq ft)": "850",
    "Frontage (ft)": "24",
    "Monthly rent (INR)": "160000",
    "Nearest competitor (m)": "350",
  });
  await step("bd2", "Approve site details", "Approve", ["bd1", "legal1", "admin1"]);
  await step("bd1", "Upload LOI", "Submit", ["legal2", "design2"], { "LOI signed on": "2026-11-20" });
  await step("bd2", "Send to Legal and Finance", "Send to Legal + Finance", ["bd1", "legal1", "design1"]);
});

test("Legal: L1 fills the due diligence checklist, L2 decides and finishes the agreement and licences", async () => {
  await step("legal1", "Fill DD checklist", "Submit", ["legal2", "design1", "admin1"], {
    "Title document clear": "Yes",
  });
  await step("legal2", "Finalise DD verdict", "Positive", ["legal1", "design2"]);
  await step("legal2", "Save agreement", "Submit", ["legal1", "design1"], { Agreement: "Signed" });
  // a licence still pending sends the step back to Legal L2 (matrix.py check's lic_fire_noc: no)
  const licences = {
    "FSSAI cleared (yes / N/A)": "Yes",
    "Health trade cleared": "Yes",
    "Shops and establishment cleared": "Yes",
    "Storage licence cleared": "Yes",
  };
  await step("legal2", "Update licensing (5 licences)", "Submit", ["legal1", "design2"], { ...licences, "Fire NOC cleared": "No" });
  await step("legal2", "Update licensing (5 licences)", "Submit", ["legal1", "design2"], { ...licences, "Fire NOC cleared": "Yes" });
  await expectNothingFor(await people.as("legal2"), code);
});

test("Finance: BD L1 enters the CA code, BD L2 and Management approve", async () => {
  await step("bd1", "Enter CA code, KYC and amount", "Submit", ["legal2", "admin1"], {
    "CA code": "CA-E2E-01",
    "KYC complete": "Yes",
    "Amount (INR)": "250000",
  });
  await step("bd2", "Supervisor finance review", "Approve", ["bd1", "legal2", "admin1"]);
  await step("admin1", "Admin finance approval", "Approve", ["bd2", "design2"]);
});

test("Design: L2 allocates an executive, who uploads the recce, and L2 approves it", async () => {
  const executive = people.user("design1").name;
  await step("design2", "Allocate design executive", "Submit", ["design1", "legal2", "bd1"], {
    "Design executive": executive,
  });
  await step("design1", "Upload recce", "Submit", ["design2", "bd2", "admin1"]);
  await step("design2", "Review recce", "Approve", ["design1", "legal1"]);
  // Design's next step is the executive's again: nobody else has it
  await expectWaiting(await people.as("design1"), code, "Upload 2D layout");
  for (const other of ["design2", "bd1", "bd2", "legal1", "legal2", "admin1"]) {
    await expectNothingFor(await people.as(other), code);
  }
});

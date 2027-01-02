import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import { problem, sampleCase, sampleUi } from "../../src/test";
import { casePage, drawPage, location } from "../../src/test/render";

// issue 728: a vendor's page lists the contracts that belong to it.
const [flow] = sampleUi.flows;
if (!flow) throw new Error("the sample has a flow");
const ui = {
  ...sampleUi,
  flows: [
    flow,
    { ...flow, key: "contract", case_label: "Contract", case_label_plural: "Contracts" },
    { ...flow, key: "invoice", case_label: "Invoice", case_label_plural: "Invoices" },
  ],
};
const PATH = "/app/cases/MX-0001";
const OWNED = "GET /app/cases/MX-0001/owned";
const CONTRACTS = [
  { code: "CN-0002", title: "Cleaning 2027", status: "open", stages: ["Legal", "Finance"] },
  { code: "CN-0001", title: "Cleaning 2026", status: "closed", stages: [] },
];
const list = (flow: string, cases: unknown[], truncated = false) => ({ flow, cases, truncated });
const page = (...flows: string[]) => casePage({ overview: flows.map((f) => ({ block: "owned_cases", props: { flow: f } })) });
const draw = (answer: () => unknown, ...flows: string[]) =>
  drawPage(page(...flows), { path: PATH, ui, routes: { "GET /app/cases/MX-0001": () => sampleCase(), [OWNED]: answer } });
const rows = (table: HTMLElement) =>
  [...table.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));

test("lists what belongs to the case: code, title, every open stage and status; the code opens it", async () => {
  draw(() => [list("contract", CONTRACTS)], "contract");
  const table = await screen.findByRole("table", { name: "Contracts" });
  await within(table).findByText("Cleaning 2027");
  expect(rows(table)).toEqual([
    ["CN-0002", "Cleaning 2027", "Legal, Finance", "Open"],
    ["CN-0001", "Cleaning 2026", "—", "Closed"],
  ]);
  await expectNoAxeViolations();
  await userEvent.setup().click(within(table).getByRole("link", { name: "CN-0002" }));
  expect(location()).toBe("/app/cases/CN-0002");
});

test("two lists on a page share one request, and each shows its own flow", async () => {
  const calls = draw(() => [list("contract", CONTRACTS), list("invoice", [])], "contract", "invoice");
  await screen.findByText("Cleaning 2027");
  expect(within(screen.getByRole("table", { name: "Invoices" })).getByText("No invoices yet")).toBeDefined();
  expect(calls.filter((r) => r.url.endsWith("/owned"))).toHaveLength(1);
});

test("more than fit says so", async () => {
  draw(() => [list("contract", CONTRACTS, true)], "contract");
  expect(await screen.findByText("Showing the newest 2 contracts.")).toBeDefined();
});

test("a list that fails to load says so, and Retry loads it", async () => {
  let tries = 0;
  draw(() => (tries++ === 0 ? problem(500, null, "internal") : [list("contract", CONTRACTS)]), "contract");
  expect(await screen.findByText("Couldn't load the contracts.")).toBeDefined();
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Cleaning 2027")).toBeDefined();
});

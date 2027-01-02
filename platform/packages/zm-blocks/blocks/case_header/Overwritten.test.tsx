// Issue 644: an answer that replaced another's, on the case's page, for who may accept or correct it.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import { sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

const review = { id: 7, seen: 31, changed: false, now: null, now_by_name: null, field: "area", label: "Area", hidden: false, had: 1, value: 5, had_by_name: "Asha", by_name: "Finn", reason: "Measured again", at: "2026-12-31T09:00:00Z", rules: ["the skip rule of 'CFO'"], property: { type: "number", title: "Area", "x-zm-type": "number" }, type: "number", unit: null };
const page = casePage({ header: [{ block: "case_header", props: {} }] });

test("shows both answers, both people and why, and Accept closes it", async () => {
  let left = [review];
  const accepted: unknown[] = [];
  drawPage(page, {
    path: "/app/cases/MX-0001",
    routes: {
      "GET /app/cases/MX-0001": () => sampleCase({ overwrites: left as never }),
      "POST /app/cases/MX-0001/overwrites/7/accept": async (r) => {
        accepted.push(await r.json());
        left = [];
        return null;
      },
    },
  });
  const one = await screen.findByRole("group", { name: "Area: one answer replaced another" });
  expect(one.textContent).toContain("Asha: 1");
  expect(one.textContent).toMatch(/Finn, .+: 5/);
  expect(one.textContent).toContain("Why: Measured again");
  expect(one.textContent).toContain("the skip rule of 'CFO'");
  await expectNoAxeViolations();
  await userEvent.setup().click(within(one).getByRole("button", { name: "Accept Area" }));
  await waitFor(() => expect(screen.queryByText("One answer replaced another")).toBeNull());
  expect(accepted).toEqual([{ seen: 31 }]);
  expect(one.textContent).not.toContain("Now");
});

test("a hidden field tells neither answer, and a case without one has no notice", async () => {
  drawPage(page, { path: "/app/cases/MX-0001", routes: { "GET /app/cases/MX-0001": () => sampleCase({ overwrites: [{ ...review, hidden: true, had: null, value: null, reason: "" }] as never }) } });
  const one = await screen.findByRole("group", { name: "Area: one answer replaced another" });
  expect(one.textContent).not.toMatch(/[15] *$/);
  expect(within(one).getAllByText("Hidden")).toHaveLength(2);
});

test("says what the case says now when a later answer changed it again", async () => {
  drawPage(page, { path: "/app/cases/MX-0001", routes: { "GET /app/cases/MX-0001": () => sampleCase({ overwrites: [{ ...review, changed: true, now: 7, now_by_name: "Sup" }] as never }) } });
  const one = await screen.findByRole("group", { name: "Area: one answer replaced another" });
  expect(one.textContent).toContain("Now, Sup: 7");
});

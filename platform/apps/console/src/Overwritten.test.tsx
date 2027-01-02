import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Overwritten } from "./Overwritten";

afterEach(() => vi.unstubAllGlobals());
const row = { flow: "f", field: "area", label: "Area", first: "a", first_name: "Survey", then: "b", then_name: "Budget", times: 3, cases: 2, last_at: "2026-12-31T09:00:00Z", rules: ["the skip rule of 'CFO'"] };

function draw(rows: unknown[]) {
  const asked = vi.fn(async () => new Response(JSON.stringify(rows), { headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", asked);
  renderWithZm(
    <QueryClientProvider client={new QueryClient()}>
      <Overwritten clientId="0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90" />
    </QueryClientProvider>,
  );
  return asked;
}

test("lists the field, both steps, how often and the rules that read it", async () => {
  draw([row, { ...row, first: "b", then: "c", then_name: "Sign off", cases: 1, times: 1, rules: [] }]);
  const table = within(await screen.findByRole("table", { name: "Answers one step replaced for another" }));
  const said = table.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));
  expect(said[0]?.slice(0, 4)).toEqual(["Area", "Survey", "Budget", "3 in 2 cases"]);
  expect(said[0]?.[5]).toBe("the skip rule of 'CFO'");
  expect(said[1]?.[3]).toBe("1 in 1 case");
  expect(said[1]?.[5]).toBe("None");
  await expectNoAxeViolations();
});

test("with nothing replaced there is no section", async () => {
  const asked = draw([]);
  await waitFor(() => expect(asked).toHaveBeenCalled());
  expect(screen.queryByRole("heading")).toBeNull();
});

test("a failed look says so, and can be tried again", async () => {
  let up = false;
  vi.stubGlobal("fetch", vi.fn(async () => (up ? new Response(JSON.stringify([row]), { headers: { "content-type": "application/json" } }) : new Response("{}", { status: 503, headers: { "content-type": "application/json" } }))));
  renderWithZm(
    <QueryClientProvider client={new QueryClient()}>
      <Overwritten clientId="0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90" />
    </QueryClientProvider>,
  );
  const retry = await screen.findByRole("button", { name: "Retry" });
  await expectNoAxeViolations();
  up = true;
  await userEvent.setup().click(retry);
  expect(await screen.findByRole("table")).toBeDefined();
});

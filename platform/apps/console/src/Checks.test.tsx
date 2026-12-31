import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { BuildChecks, StepChecks } from "./Checks";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(status === 204 ? null : JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

test.each(["light", "dark"] as const)("issue 539: Build checks shows what was passed and sets a check to warn (%s)", async (scheme) => {
  const put: { path: string; body: unknown }[] = [];
  let mode = "stop";
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      if (r.method === "PUT") {
        put.push({ path: new URL(r.url).pathname, body: await r.json() });
        mode = "warn";
        return json(null, 204);
      }
      const passed = [{ summary: "path a isn't simulated", reason: "Tried by hand", by_name: "Asha", at: "2026-12-22T09:00:00Z" }];
      const base = { phase: 7, phase_name: "Proof", passable: false, seen: "s" };
      return json({
        checks: [
          { ...base, rule: "brief_empty", title: "The brief is empty", stops: true, passable: true, problems: ["the brief is empty"], passed: [] },
          { ...base, rule: "paths_proved", title: "Paths not proved", stops: false, problems: [], passed },
        ],
        settings: [{ rule: "paths_proved", title: "Paths not proved", phase: 7, phase_name: "Proof", mode, default: "stop" }],
      });
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BuildChecks clientId={CLIENT} />
    </QueryClientProvider>,
    { scheme },
  );
  expect(await screen.findByText("Publish is stopped by: The brief is empty.")).toBeDefined();
  expect(within(screen.getByRole("list", { name: "Passed checks" })).getByText(/Passed by Asha: Tried by hand/)).toBeDefined();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Choose what stops" }));
  const select = screen.getByRole("combobox", { name: "Paths not proved: when it finds something" }) as HTMLSelectElement;
  expect(select.value).toBe("stop");
  await expectNoAxeViolations();
  await user.selectOptions(select, "warn");
  expect(put).toEqual([]); // it stops by default, so turning it down needs a reason
  await user.type(screen.getByRole("textbox", { name: 'Why may "Paths not proved" only warn?' }), "Tried by hand");
  await expectNoAxeViolations();
  await user.click(screen.getByRole("button", { name: "Only warn, for this reason" }));
  await vi.waitFor(() => expect(select.value).toBe("warn"));
  expect(put).toEqual([{ path: `/owner/clients/${CLIENT}/checks/paths_proved/setting`, body: { mode: "warn", reason: "Tried by hand" } }]);
});

test("issue 730: Build checks and Publish list what only warns, without stopping", async () => {
  const base = { phase: 6, phase_name: "Views", stops: false, passable: false, seen: "s", passed: [] };
  const second = "page 'list', region 'main': block 'case_search' is a second search, and a page has one: remove one of them";
  const checks = [
    { ...base, rule: "page_design", title: "Pages that don't work well", problems: [second] },
    { ...base, rule: "new_role", title: "New roles to assign after Publish", phase: 8, problems: ["a role"] }, // about going live
  ];
  vi.stubGlobal("fetch", vi.fn(async () => json({ checks, settings: [] })));
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BuildChecks clientId={CLIENT} />
      <StepChecks clientId={CLIENT} step="publish" checks={checks} />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("Nothing stops Publish.")).toBeDefined();
  expect(screen.getAllByText("Worth a look, but doesn't stop Publish")).toHaveLength(2);
  for (const list of screen.getAllByRole("list", { name: "Pages that don't work well" })) expect(within(list).getByText(second)).toBeDefined();
  expect(screen.queryByText("New roles to assign after Publish")).toBeNull();
  expect(screen.queryByRole("button", { name: /^Pass/ })).toBeNull();
  await expectNoAxeViolations();
});

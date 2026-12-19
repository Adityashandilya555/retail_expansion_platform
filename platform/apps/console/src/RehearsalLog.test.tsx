import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { RehearsalVersions } from "./RehearsalLog";

type LogEntryOut = components["schemas"]["LogEntryOut"];
const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

function draw(log: LogEntryOut[], failFirst = false) {
  const asked: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname.replace(`/owner/clients/${CLIENT}`, "");
      asked.push(path);
      if (path === "/rehearsal/log") {
        if (failFirst) {
          failFirst = false;
          return new Response("{}", { status: 500 });
        }
        return json(log);
      }
      if (path === "/release-change") return json({ to_version: 2, older: [], change: null, moves: [] });
      if (path === "/owner/clients/overview") return json([{ id: CLIENT, case_nouns: { one: "site", many: "sites" } }]);
      return json([]);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RehearsalVersions clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return asked;
}

test("#362: running sites and the log, newest first, with a move's changed decisions", async () => {
  const asked = draw([
    {
      kind: "move",
      at: "2026-12-15T10:00:00Z",
      text: "Moved 19 of 20 sites from v1 to v2",
      status: "done",
      changed_decisions: ["MX-0012: Finance L3 above 10 L was Finance L3, now Otherwise (keep)"],
    },
    { kind: "release", at: "2026-12-15T09:00:00Z", text: "Published v2", status: null, changed_decisions: [] },
    { kind: "import", at: "2026-12-14T09:00:00Z", text: "Imported 20 of 20 store_launch from Sample sites", status: "undone", changed_decisions: [] },
    { kind: "release", at: "2026-12-14T08:00:00Z", text: "Published v1", status: null, changed_decisions: [] },
  ]);
  const log = await screen.findByRole("list", { name: "Rehearsal log" });
  const items = Array.from(log.children) as HTMLElement[];
  expect(items.map((i) => i.querySelector("[data-entry]")?.textContent)).toEqual([
    "Moved 19 of 20 sites from v1 to v2",
    "Published v2",
    "Imported 20 of 20 store_launch from Sample sites",
    "Published v1",
  ]);
  expect(within(log).getByText("MX-0012: Finance L3 above 10 L was Finance L3, now Otherwise (keep)")).toBeDefined();
  expect(within(log).getByText("Undone")).toBeDefined();
  expect(await screen.findByRole("heading", { name: "Running sites" })).toBeDefined();
  expect(asked).toContain("/release-change");
  await expectNoAxeViolations(document.body);
});

test("#362: an empty rehearsal says what will show", async () => {
  draw([]);
  expect(await screen.findByText("Nothing yet: releases, sample cases and moves show here.")).toBeDefined();
});

test("#362: a failed load says so, and Retry reads the log again", async () => {
  draw([{ kind: "release", at: "2026-12-14T08:00:00Z", text: "Published v1", status: null, changed_decisions: [] }], true);
  await userEvent.setup().click(await screen.findByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Published v1")).toBeDefined();
  expect(screen.queryByText("Couldn't load the rehearsal log.")).toBeNull();
});

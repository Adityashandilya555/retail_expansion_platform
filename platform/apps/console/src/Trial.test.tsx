import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { PublishDialog } from "./Publish";
import type { Try } from "./Trial";

const ID = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const C = `/owner/clients/${ID}`;
const TRIAL = { copy_id: "11111111-1111-4111-8111-111111111111", copy_name: "Pilot (copy)", state: "ready", steps_done: 9, steps: 9, error: null, tried_by: "Asha", tried_at: "2027-01-03T09:00:00Z", lists: false, keep: false, ends_at: "2027-01-10T09:00:00Z" } as const;
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

/** The Publish dialog of a live client whose try is `now`; what was sent, and a way to change `now`. */
function draw(now: Partial<Try>) {
  const at = { now: { needed: true, trial: null, missing: [], copies: 0, ...now } as Try };
  const sent: [string, unknown][] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      if (r.method === "POST") {
        const text = await r.text();
        sent.push([path, text ? JSON.parse(text) : null]);
        if (path.endsWith("/publish")) return json({ version: 8, deployment_id: "d", created: true, sha256: "s", warnings: [], moved: { people: 0, unplaced: 0 } });
        return json(at.now, 202);
      }
      if (path === `${C}/try`) return json(at.now);
      if (path.endsWith("/missing-approvals")) return json({ draft_sha256: "s", asks: [] });
      if (path.endsWith("/draft/checks")) return json({ checks: [] });
      if (path.endsWith("/overview")) return json({ clients: [] });
      return json(path.endsWith("/draft/diff") ? { groups: [] } : path.includes("moves") ? { moves: [], problems: [] } : path.includes("dropped") ? { flows: [] } : []);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <PublishDialog clientId={ID} clientName="Pilot" next={8} opened onClose={() => undefined} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { at, sent };
}

const release = () => screen.getByRole("button", { name: "Release v8 to client" }) as HTMLButtonElement;

test("a live client's change is tried first: a copy is made, and what is missing is listed", async () => {
  const { at, sent } = draw({ missing: ["Nobody tried this change: press Try it first"], copies: 1 });
  const user = userEvent.setup();
  expect(await screen.findByText(/There is 1 copy now/)).toBeDefined();
  expect(release().disabled).toBe(true);
  await expectNoAxeViolations(document.body);
  at.now = { ...at.now, trial: { ...TRIAL, state: "making", steps_done: 2 }, missing: ["The copy isn't ready yet"] };
  await user.click(screen.getByRole("button", { name: "Try it" }));
  expect(await screen.findByText("The copy is being made: step 3 of 9")).toBeDefined();
  expect(sent).toEqual([[`${C}/try`, { lists: false }]]);
});

test("a change that was tried whole is released, and the copy can be kept", async () => {
  const { at, sent } = draw({ trial: TRIAL });
  const user = userEvent.setup();
  expect(await screen.findByText(/Asha published it on the copy/)).toBeDefined();
  at.now = { ...at.now, trial: { ...TRIAL, keep: true, ends_at: null } };
  await user.click(screen.getByRole("button", { name: "Keep it longer" }));
  expect(await screen.findByText(/Kept until you remove it/)).toBeDefined();
  await waitFor(() => expect(release().disabled).toBe(false));
  await user.click(release());
  await waitFor(() => expect(sent.at(-1)?.[0]).toBe(`${C}/publish`));
  expect(sent.at(-1)?.[1]).not.toHaveProperty("urgent");
});

test("an urgent fix goes out with its reason", async () => {
  const { sent } = draw({ trial: TRIAL, missing: ["No case of Store opening was started on the copy and run to its end"] });
  const user = userEvent.setup();
  expect(await screen.findByText(/No case of Store opening/)).toBeDefined();
  await user.type(screen.getByLabelText(/^Urgent\?/), "Nobody can submit");
  await waitFor(() => expect(release().disabled).toBe(false));
  await user.click(release());
  await waitFor(() => expect(sent.at(-1)?.[1]).toMatchObject({ urgent: "Nobody can submit" }));
});

test("a copy that couldn't be made says why", async () => {
  draw({ trial: { ...TRIAL, state: "failed", error: "no more projects" }, missing: ["The copy isn't ready yet"] });
  expect(await screen.findByText(/no more projects Pilot is as it was/)).toBeDefined();
});

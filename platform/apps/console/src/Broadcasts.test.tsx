import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Broadcasts } from "./Broadcasts";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const RECHECK = { flow: "store_launch", key: "fssai", label: "Re-check FSSAI", stages: ["legal", "dd"] };

afterEach(() => vi.unstubAllGlobals());

function draw(found: unknown[], skipped: unknown[] = []) {
  const sent: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      sent.push({ method: r.method, path, body: r.method === "POST" ? await r.clone().json() : null });
      if (r.method === "POST") return json({ broadcast: "fssai", cases: ["MX-0001", "MX-0004"], skipped });
      return json(found);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Broadcasts clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return sent;
}

test("issue 248: the owner sends Re-check FSSAI to Legal cases in Bengaluru", async () => {
  const sent = draw([RECHECK]);
  const table = await screen.findByRole("table", { name: "Broadcast steps" });
  const user = userEvent.setup();
  await user.click(await within(table).findByRole("button", { name: "Send Re-check FSSAI" }));
  const dialog = await screen.findByRole("dialog", { name: "Send Re-check FSSAI" });
  await user.click(within(dialog).getByRole("combobox", { name: "Stage (optional)" }));
  await user.click(await screen.findByRole("option", { name: "legal", hidden: true }));
  await user.type(within(dialog).getByRole("textbox", { name: "Start field (optional)" }), "city");
  await user.type(within(dialog).getByRole("textbox", { name: "Value" }), "Bengaluru");
  await user.click(within(dialog).getByRole("button", { name: "Send" }));
  await waitFor(() =>
    expect(sent.find((s) => s.method === "POST")).toEqual({
      method: "POST",
      path: `/owner/clients/${CLIENT}/broadcasts/fssai`,
      body: { flow: "store_launch", stage: "legal", fields: { city: "Bengaluru" } },
    }),
  );
  expect(await screen.findByText("Re-check FSSAI opened in MX-0001, MX-0004.")).toBeDefined();
});

test("issue 698: a case the send may not have reached is named", async () => {
  draw([RECHECK], [{ code: "MX-0002", why: "No answer from the engine: check the case before sending again" }]);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Send Re-check FSSAI" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Send" }));
  expect(await screen.findByText("Re-check FSSAI opened in MX-0001, MX-0004.")).toBeDefined();
  expect(await screen.findByText("MX-0002: No answer from the engine: check the case before sending again")).toBeDefined();
});

test("a release without broadcasts shows nothing", async () => {
  const sent = draw([]);
  await waitFor(() => expect(sent.length).toBe(1));
  expect(screen.queryByRole("heading", { name: "Broadcasts" })).toBeNull();
});

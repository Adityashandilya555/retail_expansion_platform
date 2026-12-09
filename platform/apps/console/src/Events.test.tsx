import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Events } from "./Events";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const EVENT = { key: "vendor_signed", label: "Vendor signed", path: "/hooks/acme/vendor_signed", secret_kind: null, secret_set_at: null };
const UNMATCHED = {
  id: 1,
  event: "vendor_signed",
  delivery_id: "d1",
  case_code: "MX-0009",
  status: "unmatched",
  reason: "Nothing of the case waits for this event now",
  received_at: "2026-12-09T10:00:00Z",
  payload: {},
};

afterEach(() => vi.unstubAllGlobals());

function draw(events: unknown[]) {
  const sent: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      const path = new URL(r.url).pathname;
      sent.push({ method: r.method, path, body: r.method === "PUT" ? await r.clone().json() : null });
      if (r.method === "PUT") return new Response(null, { status: 204 });
      if (r.method === "POST") return json({ status: "matched" });
      return json(path.endsWith("/deliveries") ? [UNMATCHED] : events);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Events clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return sent;
}

test("issue 244: an event's webhook URL, its secret set by the owner, and the unmatched deliveries", async () => {
  const sent = draw([EVENT]);
  const user = userEvent.setup();
  expect(await screen.findByText("http://localhost:8000/hooks/acme/vendor_signed")).toBeDefined();
  expect(screen.getByText("Not set: refused")).toBeDefined();
  expect(await screen.findByText("MX-0009")).toBeDefined();
  expect(screen.getByText("Nothing of the case waits for this event now")).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Set secret" }));
  const dialog = await screen.findByRole("dialog", { name: "Secret: Vendor signed" });
  const save = within(dialog).getByRole("button", { name: "Save secret" });
  expect((save as HTMLButtonElement).disabled).toBe(true); // too short
  await user.type(within(dialog).getByLabelText(/Secret/), "a-long-shared-secret");
  await user.click(save);
  await waitFor(() => expect(sent.some((s) => s.method === "PUT")).toBe(true));
  expect(sent.find((s) => s.method === "PUT")).toEqual({
    method: "PUT",
    path: `/owner/clients/${CLIENT}/events/vendor_signed/secret`,
    body: { kind: "hmac", secret: "a-long-shared-secret" },
  });
});

test("no events, no section", async () => {
  const sent = draw([]);
  await waitFor(() => expect(sent.length).toBeGreaterThan(0));
  expect(screen.queryByText("Events from outside")).toBeNull();
});

test("an unmatched delivery is delivered again", async () => {
  const sent = draw([EVENT]);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Deliver again" }));
  await waitFor(() => expect(sent.some((s) => s.method === "POST")).toBe(true));
  expect(sent.find((s) => s.method === "POST")?.path).toBe(`/owner/clients/${CLIENT}/events/deliveries/1/deliver`);
  expect(await screen.findByText("Delivered")).toBeDefined();
});

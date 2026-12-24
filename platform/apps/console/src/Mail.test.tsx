// Mail that can't go out (issue 472): the client page says so, and lists each one with its reason.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Mail } from "./Mail";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const INVITE = { id: "invite-1", to: "ana@pilot.test", subject: "Invite", created_at: "2026-12-16T09:30:00Z", reason: "Email isn't set up" };

afterEach(() => vi.unstubAllGlobals());

function draw(body: unknown, status = 200) {
  const fetched = vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetched);
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Mail clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return fetched;
}

test("email not set up: names the missing settings, and lists what waits and why", async () => {
  draw({ missing: ["RESEND_API_KEY", "EMAIL_FROM"], unsent: [INVITE] });
  const notice = await screen.findByRole("alert", { name: "Email isn't set up" });
  expect(notice.textContent).toContain("RESEND_API_KEY");
  expect(notice.textContent).toContain("EMAIL_FROM");
  const row = within(screen.getByRole("table", { name: "Unsent mail" })).getByRole("row", { name: /ana@pilot\.test/ });
  expect(within(row).getByText("Email isn't set up")).toBeDefined();
  await expectNoAxeViolations();
});

test("email set up but refused: only the list, with the mail service's reason", async () => {
  const reason = "The mail service answered 403: The pilot.test domain is not verified";
  draw({ missing: [], unsent: [{ ...INVITE, reason }] });
  expect(await screen.findByText(reason)).toBeDefined();
  expect(screen.queryByRole("alert")).toBeNull();
});

test.each([[[]], [null]])("nothing to say when mail goes out, or the worker hasn't looked yet (%j)", async (missing) => {
  const fetched = draw({ missing, unsent: [] });
  await vi.waitFor(() => expect(fetched).toHaveBeenCalled());
  await new Promise((r) => setTimeout(r, 0));
  expect(screen.queryByRole("heading", { name: "Email" })).toBeNull();
});

test("a failed check says so, not that all is well", async () => {
  draw({ detail: "down" }, 503);
  expect(await screen.findByRole("alert", { name: "Couldn't check whether email works." })).toBeDefined();
  expect(screen.getByRole("button", { name: "Retry" })).toBeDefined();
});

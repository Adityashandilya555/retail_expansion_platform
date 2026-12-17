import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import { renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { Outbox } from "./Outbox";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

function draw(found: unknown[]) {
  const paths: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      paths.push(new URL(r.url).pathname);
      return json(found);
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Outbox clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return paths;
}

test("#361: the Outbox panel lists the suppressed mail with recipient, subject and when", async () => {
  const paths = draw([{ id: 7, to: "tester@pilot.test", subject: "MX-0001 approved", suppressed_at: "2026-12-16T09:30:00Z" }]);
  const table = await screen.findByRole("table", { name: "Suppressed mail" });
  const row = await within(table).findByRole("row", { name: /tester@pilot\.test/ });
  expect(within(row).getByText("MX-0001 approved")).toBeTruthy();
  expect(paths).toEqual([`/owner/clients/${CLIENT}/rehearsal/outbox`]);
});

test("#361: an empty outbox says nothing was held back", async () => {
  draw([]);
  expect(await screen.findByText("No mail held back yet")).toBeTruthy();
});

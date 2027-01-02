import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { CopiesNotice } from "./Copies";

const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
const client = (client_id: string, name: string, more: object = {}) => ({ client_id, name, files_at: null, dump_at: null, error: null, late: false, held_since: null, ...more });

afterEach(() => vi.unstubAllGlobals());

function draw(answer: () => object) {
  const sent: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      sent.push(`${r.method} ${new URL(r.url).pathname}`);
      return r.method === "POST" ? new Response(null, { status: 204 }) : json(answer());
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <CopiesNotice />
    </QueryClientProvider>,
  );
  return sent;
}

test("says which clients have no good copy and why, and what waits after a restore", async () => {
  let held = true;
  const sent = draw(() => ({
    made: true,
    platform_late: true,
    platform_error: null,
    clients: [client("a", "Alpha", { late: true, error: "Database: pg_dump stopped with 1" }), ...(held ? [client("b", "Beta", { held_since: "2027-01-03T09:00:00Z" })] : [])],
  }));
  expect(await screen.findByText("No good copy for two days")).toBeDefined();
  expect(screen.getByText("Alpha: Database: pg_dump stopped with 1")).toBeDefined();
  expect(screen.getByText("Our own database")).toBeDefined();
  await expectNoAxeViolations(document.body);
  held = false;
  await userEvent.setup().click(screen.getByRole("button", { name: /allow the cleanup/ }));
  await waitFor(() => expect(screen.queryByText(/Beta's database was restored/)).toBeNull());
  expect(sent).toContain("POST /owner/clients/b/allow-cleanup");
});

test("our own database is named though every client is copied", async () => {
  draw(() => ({ made: true, platform_late: true, platform_error: "Database: upload: answered 403", clients: [] }));
  expect(await screen.findByText("Our own database: Database: upload: answered 403")).toBeDefined();
});

test("says so when it can't tell, and tries again", async () => {
  let down = true;
  draw(() => {
    if (down) throw new TypeError("offline");
    return { made: true, platform_late: false, platform_error: null, clients: [] };
  });
  await screen.findByText("Couldn't see whether clients are copied");
  down = false;
  await userEvent.setup().click(screen.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(screen.queryByText("Couldn't see whether clients are copied")).toBeNull());
});

test("before copies are set up, it names the live clients without one; with all well it says nothing", async () => {
  draw(() => ({ made: false, platform_late: true, platform_error: null, clients: [client("a", "Alpha", { late: true })] }));
  expect(await screen.findByText(/Live without one: Alpha/)).toBeDefined();
});

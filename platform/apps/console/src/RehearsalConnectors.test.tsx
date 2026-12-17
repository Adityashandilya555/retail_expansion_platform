import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { RehearsalConnectors } from "./RehearsalConnectors";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
const STEP = { flow_key: "site", step_id: "create_vendor", name: "Create vendor", connector: "http_post", on_error: false, answer: "done" };
const RUN = {
  case_code: "MX-0007",
  step_id: "send_loi",
  connector: "email",
  outcome: "done",
  comment: "Rehearsal: would have sent to asha@example.com: LOI",
  at: "2026-12-16T10:00:00Z",
};

afterEach(() => vi.unstubAllGlobals());

function draw(found: unknown) {
  const sent: { path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      if (r.method !== "PUT") return json(found);
      sent.push({ path: new URL(r.url).pathname, body: await r.clone().json() });
      return new Response(null, { status: 204 });
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RehearsalConnectors clientId={CLIENT} />
    </QueryClientProvider>,
  );
  return sent;
}

test("#364: the owner sets how a connector step answers, and sees what the stand-ins did", async () => {
  const sent = draw({ steps: [STEP], runs: [RUN] });
  const user = userEvent.setup();
  expect(await screen.findByText("Rehearsal: would have sent to asha@example.com: LOI")).toBeDefined();
  await user.click(screen.getByRole("combobox", { name: "Answer for Create vendor" }));
  await user.click(await screen.findByRole("option", { name: "Stop: Needs attention" }));
  await waitFor(() =>
    expect(sent).toEqual([{ path: `/owner/clients/${CLIENT}/rehearsal/connectors/site/create_vendor`, body: { answer: "stop" } }]),
  );
});

test("no connector steps, no section", async () => {
  draw({ steps: [], runs: [] });
  await waitFor(() => expect(screen.queryByText("Connectors in the rehearsal")).toBeNull());
});

test("a letter step runs as usual in a rehearsal: no answer to pick", async () => {
  draw({ steps: [{ ...STEP, step_id: "loi", name: "LOI", connector: "pdf_letter" }], runs: [] });
  expect(await screen.findByText("Makes the file as usual")).toBeDefined();
  expect(screen.queryByRole("combobox", { name: "Answer for LOI" })).toBeNull();
});

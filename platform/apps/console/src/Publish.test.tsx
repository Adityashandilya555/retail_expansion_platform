import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { SaveAsTemplate } from "./Publish";

const CLIENT = "0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

afterEach(() => vi.unstubAllGlobals());

function draw(answer: () => Response) {
  const sent: { method: string; path: string; body: unknown }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => {
      sent.push({ method: r.method, path: new URL(r.url).pathname, body: r.method === "POST" ? await r.clone().json() : null });
      return answer();
    }),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <SaveAsTemplate clientId={CLIENT} version={2} />
    </QueryClientProvider>,
  );
  return sent;
}

test("S3-29: save a release as a template", async () => {
  const sent = draw(() => json({ key: "shop_v2", name: "Shop v2", origin: "client", source_client: "shop", source_version: 2 }, 201));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Save as template: v2" }));
  const dialog = await screen.findByRole("dialog", { name: "Save v2 as a template" });
  const save = within(dialog).getByRole("button", { name: "Save template" });
  expect((save as HTMLButtonElement).disabled).toBe(true);
  await user.type(within(dialog).getByLabelText(/Key/), "shop_v2");
  await user.type(within(dialog).getByLabelText(/Name/), "Shop v2");
  await expectNoAxeViolations();
  await user.click(save);
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toEqual({ method: "POST", path: `/owner/clients/${CLIENT}/templates`, body: { key: "shop_v2", name: "Shop v2", version: 2 } });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

test("a taken key keeps the dialog open with the reason", async () => {
  draw(() => json({ type: "about:blank", title: "x", status: 409, detail: "Template 'qsr' exists already", request_id: "r", errors: null }, 409));
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Save as template: v2" }));
  const dialog = await screen.findByRole("dialog");
  await user.type(within(dialog).getByLabelText(/Key/), "qsr");
  await user.type(within(dialog).getByLabelText(/Name/), "QSR again");
  await user.click(within(dialog).getByRole("button", { name: "Save template" }));
  expect(await within(dialog).findByText("Template 'qsr' exists already")).toBeDefined();
});

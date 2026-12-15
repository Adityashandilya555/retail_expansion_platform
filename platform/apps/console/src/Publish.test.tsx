import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { moveLines, PublishDialog, SaveAsTemplate } from "./Publish";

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

const place = (department: string, level: number, name: string) => ({ department, level, name });
const none = { added: [], changed: [], removed: [] };

test("#332: the org moves read as who moves where and the open tasks that follow", () => {
  expect(
    moveLines({
      moves: [
        { from: place("legal", 3, "Legal L3"), to: place("compliance", 2, "Compliance L2"), people: 12, tasks: 3 },
        { from: place("audit", 1, "Audit L1"), to: place("legal", 1, "Legal L1"), people: 1, tasks: 1 },
        { from: place("audit", 2, "Audit L2"), to: place("legal", 2, "Legal L2"), people: 0, tasks: 0 },
      ],
      problems: [],
    }),
  ).toEqual([
    "12 people: Legal L3 → Compliance L2; 3 open tasks follow them",
    "1 person: Audit L1 → Legal L1; 1 open task follows them",
    "Nobody now: Audit L2 → Legal L2",
  ]);
});

test("#332: the Publish dialog lists the moves first, and a move with nowhere to go blocks Publish", async () => {
  const answers: Record<string, unknown> = {
    validate: [],
    diff: { fields: none, stages: none, tasks: none, rules: none, blocks: [], theme: null, accent: null },
    decisions: [],
    moves: {
      moves: [{ from: place("legal", 3, "Legal L3"), to: place("legal", 2, "Legal L2"), people: 2, tasks: 1 }],
      problems: ["audit L3 has nowhere to go: legal has no level 3"],
    },
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (r: Request) => json(answers[new URL(r.url).pathname.split("/").pop() ?? ""] ?? {})),
  );
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PublishDialog clientId={CLIENT} clientName="Shop" next={3} opened onClose={() => undefined} />
    </QueryClientProvider>,
  );
  const dialog = await screen.findByRole("dialog", { name: "Publish v3?" });
  const list = await within(dialog).findByRole("list", { name: "People who move on Publish" });
  expect(within(list).getByText("2 people: Legal L3 → Legal L2; 1 open task follows them")).toBeDefined();
  expect(within(dialog).getByText("audit L3 has nowhere to go: legal has no level 3")).toBeDefined();
  await waitFor(() => expect((within(dialog).getByRole("button", { name: "Publish" }) as HTMLButtonElement).disabled).toBe(true));
  await expectNoAxeViolations();
});

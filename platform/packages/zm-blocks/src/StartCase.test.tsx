import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent, { type UserEvent } from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import type { UiPage } from ".";
import { BlocksApi } from "./api";
import { StartCase } from "./StartCase";
import { fixtureApi, problem, sampleCases, startableUi } from "./test";
import { drawPage, location } from "./test/render";
import { START_TIMEOUT_MS } from "./StartCase";

// "New Site" (S3-02) on the Sites page, as BD L1 meets it: the start form in a modal, `POST /app/cases`.
const SITES: UiPage = {
  key: "sites",
  layout: "standard",
  regions: {
    main: [
      { block: "task_inbox", props: { scope: "mine" } },
      { block: "case_table", props: { flow: "store_launch" } },
    ],
  },
};
const START = { site_name: "Whitefield", city: "Bengaluru", address: "ITPL Main Road", store_model: "kiosk" };
const CREATED = {
  id: "c-4",
  code: "MX-0004",
  flow: "store_launch",
  release_version: 1,
  process_instance_id: "pi-4",
  created_at: "2026-10-25T09:00:00Z",
};
const readOnly = () =>
  Response.json(
    { type: "about:blank", title: "Forbidden", status: 403, detail: "A preview is read-only", request_id: "r", errors: null },
    { status: 403 },
  );
const reads = { "GET /app/cases": () => sampleCases, "GET /app/tasks": () => [] };

/** A screen from sm up: every `min-width` query matches. */
const wide = (query: string) =>
  ({
    matches: query.includes("min-width"),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }) as unknown as MediaQueryList;

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function openStart(): Promise<{ user: UserEvent; dialog: HTMLElement }> {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "New Site" }));
  const dialog = await screen.findByRole("dialog", { name: "New Site" });
  await within(dialog).findByLabelText(/Site name/); // the form loads with the first one a page shows
  return { user, dialog };
}

/** One paste per text field (keystroke by keystroke is slow on a busy runner). */
async function fill(user: UserEvent, dialog: HTMLElement) {
  const form = within(dialog);
  for (const [label, value] of [[/Site name/, START.site_name], [/City/, START.city], [/Address/, START.address]] as const) {
    await user.click(form.getByLabelText(label));
    await user.paste(value);
  }
  await user.click(form.getByLabelText(/Store model/, { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Kiosk" }));
}

const sent = (calls: Request[], key: string) => calls.filter((c) => `${c.method} ${new URL(c.url).pathname}` === key);

/** A send the server never answers: it fails only when the client aborts it, at once if it already has (as
 * `fetch` does). The harness answers in openapi-fetch's middleware, where a slow runner can call this after
 * the test's 30 s already passed, and an abort listener added then would never fire. */
const noAnswer = (r: Request) =>
  new Promise<Response>((_, reject) => {
    const fail = () => reject(new DOMException("aborted", "AbortError"));
    if (r.signal.aborted) fail();
    else r.signal.addEventListener("abort", fail);
  });

test("the four start fields start the site: its page opens, and the sites and inboxes reload", async () => {
  let body: unknown;
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: {
      ...reads,
      "POST /app/cases": async (r) => {
        body = await r.json();
        return Response.json(CREATED, { status: 201 });
      },
    },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));

  await waitFor(() => expect(location()).toBe("/app/cases/MX-0004"));
  expect(body).toEqual({ flow: "store_launch", values: START });
  expect(screen.queryByRole("dialog", { name: "New Site" })).toBeNull();
  // ["app","cases"] and ["app","tasks"] were invalidated: both lists asked again
  await waitFor(() => expect(sent(calls, "GET /app/cases")).toHaveLength(2));
  await waitFor(() => expect(sent(calls, "GET /app/tasks")).toHaveLength(2));
});

test("an empty required field says Required and sends nothing; the API's 422 lands on its field", async () => {
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: { ...reads, "POST /app/cases": () => problem(422, [{ path: "/city", message: "Not a city we open in" }]) },
  });
  const { user, dialog } = await openStart();
  await user.type(within(dialog).getByLabelText(/Site name/), START.site_name);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  expect(within(dialog).getAllByText("Required")).toHaveLength(3); // city, address, store model
  expect(sent(calls, "POST /app/cases")).toEqual([]);

  await user.clear(within(dialog).getByLabelText(/Site name/));
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  expect(await within(dialog).findByText("Not a city we open in")).toBeDefined();
  expect(within(dialog).getByLabelText(/City/).getAttribute("aria-invalid")).toBe("true");
  expect(location()).toBe("/app/sites"); // still here, the form still open
});

test("under a preview the form opens and Submit shows the read-only error", async () => {
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: { ...reads, "POST /app/cases": readOnly } });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  expect(await screen.findByText("A preview is read-only")).toBeDefined();
  expect(screen.getByRole("dialog", { name: "New Site" })).toBe(dialog);
  expect(location()).toBe("/app/sites");
});

test("while Submit is in flight the modal can't be closed; the answer then opens the case", async () => {
  let answer: (r: Response) => void = () => {};
  drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: { ...reads, "POST /app/cases": () => new Promise<Response>((resolve) => (answer = resolve)) },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  const close = within(dialog).getByRole<HTMLButtonElement>("button", { name: "Close" });
  await waitFor(() => expect(close.disabled).toBe(true));
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog", { name: "New Site" })).toBe(dialog);

  answer(Response.json(CREATED, { status: 201 }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0004"));
});

test("Enter twice in quick succession starts one site", async () => {
  let answer: (r: Response) => void = () => {};
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: { ...reads, "POST /app/cases": () => new Promise<Response>((resolve) => (answer = resolve)) },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  const form = within(dialog).getByLabelText(/Site name/).closest("form") as HTMLFormElement;
  // both land before the disabled Submit renders
  fireEvent.submit(form);
  fireEvent.submit(form);
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(1));
  await user.click(within(dialog).getByLabelText(/Site name/));
  await user.keyboard("{Enter}");
  expect(sent(calls, "POST /app/cases")).toHaveLength(1);

  answer(Response.json(CREATED, { status: 201 }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0004"));
  expect(sent(calls, "POST /app/cases")).toHaveLength(1);
});

test("the modal keeps focus inside, Escape closes it, and focus goes back to New Site", async () => {
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: reads });
  const { user, dialog } = await openStart();
  await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
  const stops = dialog.querySelectorAll("input, textarea, button").length;
  for (let i = 0; i <= stops; i++) {
    await user.tab();
    expect(dialog.contains(document.activeElement)).toBe(true);
  }
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "New Site" })).toBeNull());
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "New Site" })));
});

test("full screen below sm, a dialog from sm up", async () => {
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: reads });
  const phone = await openStart(); // jsdom's matchMedia matches no width: a phone
  expect(phone.dialog.closest("[data-full-screen]")).not.toBeNull();
  cleanup();

  vi.spyOn(window, "matchMedia").mockImplementation(wide);
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: reads });
  const { dialog } = await openStart();
  expect(dialog.closest("[data-full-screen]")).toBeNull();
});

test.each(["light", "dark"] as const)("axe passes in %s with the form open", async (scheme) => {
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: reads, scheme });
  await openStart();
  await expectNoAxeViolations();
});

test("a start form's document slot uploads for the flow", async () => {
  const flows = startableUi.flows.map((f) => {
    if (!f.start_form) return f;
    const schema = f.start_form.schema as { properties: Record<string, unknown> };
    const noc = { type: "object", title: "Fire NOC", "x-zm-type": "document", "x-zm-document": { accept: ["pdf"], max_mb: 5 } };
    return {
      ...f,
      start_form: {
        schema: { ...schema, properties: { ...schema.properties, noc } },
        layout: [...f.start_form.layout, { key: "files", title: "Files", rows: [[{ field: "noc" }]] }],
      },
    };
  });
  let body: unknown;
  drawPage(SITES, {
    path: "/app/sites",
    ui: { ...startableUi, flows },
    routes: {
      ...reads,
      "POST /app/files/upload": async (r) => {
        body = await r.json();
        return problem(503, null, "storage_not_configured");
      },
    },
  });
  const { user } = await openStart();
  await user.upload(document.querySelector("input[type=file]") as HTMLInputElement, new File(["%PDF-"], "noc.pdf", { type: "application/pdf" }));
  expect(await screen.findByText("Uploads aren't available in this workspace")).toBeDefined();
  expect(body).toEqual({ flow: "store_launch", field: "noc", name: "noc.pdf", size_bytes: 5 });
});

test("a start form's user field picks from the people listed for the flow", async () => {
  const flows = startableUi.flows.map((f) => {
    if (!f.start_form) return f;
    const schema = f.start_form.schema as { properties: Record<string, unknown> };
    return {
      ...f,
      start_form: {
        schema: { ...schema, properties: { ...schema.properties, owner: { type: "string", title: "Owner", "x-zm-type": "user" } } },
        layout: [...f.start_form.layout, { key: "who", title: "Who", rows: [[{ field: "owner" }]] }],
      },
    };
  });
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: { ...startableUi, flows },
    routes: { ...reads, "GET /app/fields/owner/people": () => ({ department: null, people: [{ id: "u-asha", name: "Asha Rao", email: "asha@matrix.test" }] }) },
  });
  const { user, dialog } = await openStart();
  await user.click(within(dialog).getByLabelText(/Owner/, { selector: "input" }));
  expect(await screen.findByRole("option", { name: /Asha Rao/ })).toBeDefined();
  const asked = calls.find((c) => new URL(c.url).pathname === "/app/fields/owner/people");
  expect(new URL(asked?.url ?? "").searchParams.get("flow")).toBe("store_launch");
});

const keyOf = (r: Request | undefined) => r?.headers.get("Idempotency-Key");

test("a retry of one form sends the same Idempotency-Key; the next form gets a new one (S3-10)", async () => {
  let answers = [() => problem(503), () => Response.json(CREATED, { status: 200 })];
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: { ...reads, "POST /app/cases": () => (answers.shift() ?? (() => Response.json(CREATED, { status: 201 })))() },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(1));
  await user.click(within(dialog).getByRole("button", { name: "Submit" })); // the retry: the first case comes back
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0004"));
  // a 200 is a repeat: the person learns later edits weren't saved
  expect(await screen.findByText("This site was already started")).toBeDefined();
  const [first, retry] = sent(calls, "POST /app/cases");
  expect(keyOf(first)).toMatch(/^[0-9a-f-]{36}$/);
  expect(keyOf(retry)).toBe(keyOf(first));

  answers = [];
  await user.click(screen.getByRole("button", { name: "New Site" }));
  const next = await screen.findByRole("dialog", { name: "New Site" });
  expect(within(next).getByLabelText<HTMLInputElement>(/Site name/).value).toBe(""); // a new, empty form
  await fill(user, next);
  await user.click(within(next).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(3));
  expect(keyOf(sent(calls, "POST /app/cases")[2])).not.toBe(keyOf(first));
}, 20_000); // fills two forms: past the 5 s default on CI runners

test("typed values survive Escape and the close button; a click outside doesn't close; Discard clears (S3-10)", async () => {
  drawPage(SITES, { path: "/app/sites", ui: startableUi, routes: reads });
  const { user, dialog } = await openStart();
  await user.click(within(dialog).getByLabelText(/Site name/));
  await user.paste("Indiranagar");
  const overlay = document.querySelector(".mantine-Modal-overlay") as HTMLElement;
  await user.click(overlay);
  expect(screen.getByRole("dialog", { name: "New Site" })).toBe(dialog);

  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "New Site" })).toBeNull());
  let reopened = (await openStart()).dialog;
  expect(within(reopened).getByLabelText<HTMLInputElement>(/Site name/).value).toBe("Indiranagar");

  await user.click(within(reopened).getByRole("button", { name: "Close" }));
  reopened = (await openStart()).dialog;
  expect(within(reopened).getByLabelText<HTMLInputElement>(/Site name/).value).toBe("Indiranagar");

  await user.click(within(reopened).getByRole("button", { name: "Discard" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "New Site" })).toBeNull());
  reopened = (await openStart()).dialog;
  expect(within(reopened).getByLabelText<HTMLInputElement>(/Site name/).value).toBe("");
});

test("a start with no answer unlocks after 30 s and says so; the retry reuses the key (S3-10)", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let hang = true;
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: {
      ...reads,
      "POST /app/cases": (r) =>
        hang
          ? noAnswer(r)
          : Response.json(CREATED, { status: 200 }),
    },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  const close = within(dialog).getByRole<HTMLButtonElement>("button", { name: "Close" });
  await waitFor(() => expect(close.disabled).toBe(true));

  act(() => vi.advanceTimersByTime(START_TIMEOUT_MS));
  expect(await screen.findByText("The server didn't answer. Try again.")).toBeDefined();
  await waitFor(() => expect(close.disabled).toBe(false));
  expect(within(dialog).getByLabelText<HTMLInputElement>(/Site name/).value).toBe(START.site_name);

  hang = false;
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(location()).toBe("/app/cases/MX-0004"));
  const [first, retry] = sent(calls, "POST /app/cases");
  expect(keyOf(first)).toMatch(/^[0-9a-f-]{36}$/);
  expect(keyOf(retry)).toBe(keyOf(first));
});

test("Discard after a send with no answer warns the site may already exist (S3-10)", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  drawPage(SITES, {
    path: "/app/sites",
    ui: startableUi,
    routes: {
      ...reads,
      "POST /app/cases": (r) => noAnswer(r),
    },
  });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  act(() => vi.advanceTimersByTime(START_TIMEOUT_MS));
  expect(await screen.findByText("The server didn't answer. Try again.")).toBeDefined();
  await waitFor(() => expect(within(dialog).getByRole<HTMLButtonElement>("button", { name: "Discard" }).disabled).toBe(false));
  await user.click(within(dialog).getByRole("button", { name: "Discard" }));
  expect(await screen.findByText("The earlier send may still have started it")).toBeDefined();
});

type Schema = { properties: Record<string, Record<string, unknown>> } & Record<string, unknown>;

/** `StartCase` for the first flow, with a handle to swap its start form as a new release would. */
function drawStart(routes: Parameters<typeof fixtureApi>[0]) {
  const { api, calls } = fixtureApi(routes);
  const flow = startableUi.flows[0];
  const form = flow?.start_form;
  if (!flow || !form) throw new Error("the sample UI has no start form");
  let swap: (edit: (schema: Schema) => Schema) => void = () => undefined;
  const Harness = () => {
    const [schema, setSchema] = useState<Schema>(form.schema as Schema);
    swap = (edit) => setSchema((s) => edit(s));
    return <StartCase flow={{ ...flow, start_form: { ...form, schema } }} />;
  };
  renderWithZm(
    <QueryClientProvider client={new QueryClient()}>
      <BlocksApi value={api}>
        <MemoryRouter>
          <Harness />
        </MemoryRouter>
      </BlocksApi>
    </QueryClientProvider>,
  );
  return { calls, swap: (edit: (schema: Schema) => Schema) => act(() => swap(edit)) };
}

const typeSite = async (user: UserEvent, dialog: HTMLElement, text: string) => {
  await user.click(within(dialog).getByLabelText(/Site name/));
  await user.paste(text);
};

test("a schema change remounts with a fresh Idempotency-Key", async () => {
  const { calls, swap } = drawStart({ "POST /app/cases": () => problem(503) });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(1));

  // a new release relabels a field: same property names, different form
  swap((s) => ({ ...s, properties: { ...s.properties, site_name: { ...s.properties.site_name, title: "Site title" } } }));
  const next = await screen.findByRole("dialog", { name: "New Site" });
  expect(within(next).getByLabelText<HTMLInputElement>(/Site title/).value).toBe("");
  await user.click(within(next).getByLabelText(/Site title/));
  await user.paste(START.site_name);
  await user.click(within(next).getByLabelText(/City/));
  await user.paste(START.city);
  await user.click(within(next).getByLabelText(/Address/));
  await user.paste(START.address);
  await user.click(within(next).getByLabelText(/Store model/, { selector: "input" }));
  await user.click(await screen.findByRole("option", { name: "Kiosk" }));
  await user.click(within(next).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(2));
  const [first, second] = sent(calls, "POST /app/cases");
  expect(keyOf(second)).not.toBe(keyOf(first));
});

test("a type-only change remounts the form", async () => {
  const { swap } = drawStart({});
  const { user, dialog } = await openStart();
  await typeSite(user, dialog, "Indiranagar");
  expect(within(dialog).getByLabelText<HTMLInputElement>(/Site name/).value).toBe("Indiranagar");
  // the same property names; city goes from a one-line text to a text area
  swap((s) => ({ ...s, properties: { ...s.properties, city: { ...s.properties.city, "x-zm-type": "textarea" } } }));
  const next = await screen.findByRole("dialog", { name: "New Site" });
  expect(within(next).getByLabelText<HTMLInputElement>(/Site name/).value).toBe("");
});

test("a schema change under a send in flight waits for the answer: the key stays", async () => {
  let answer: (r: Response) => void = () => undefined;
  const { calls, swap } = drawStart({ "POST /app/cases": () => new Promise<Response>((resolve) => (answer = resolve)) });
  const { user, dialog } = await openStart();
  await fill(user, dialog);
  await user.click(within(dialog).getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(sent(calls, "POST /app/cases")).toHaveLength(1));

  swap((s) => ({ ...s, properties: { ...s.properties, site_name: { ...s.properties.site_name, title: "Site title" } } }));
  // not remounted: what was typed stays (the label follows the new schema)
  expect(within(screen.getByRole("dialog", { name: "New Site" })).getByLabelText<HTMLInputElement>(/Site title/).value).toBe(START.site_name);
  await act(async () => answer(problem(503)));
  // once the answer is in, the new release's form replaces it (empty, under its own key)
  const next = await screen.findByRole("dialog", { name: "New Site" });
  await waitFor(() => expect(within(next).getByLabelText<HTMLInputElement>(/Site title/).value).toBe(""));
});

test("issue 481: a value another site has shows on its field as the person leaves it, before any submit", async () => {
  const [flow, ...rest] = startableUi.flows;
  const form = flow?.start_form;
  if (!flow || !form) throw new Error("the sample flow has a start form");
  const ui = { ...startableUi, flows: [{ ...flow, start_form: { ...form, schema: { ...form.schema, "x-zm-unique": ["address"] } } }, ...rest] };
  let asked: unknown;
  const calls = drawPage(SITES, {
    path: "/app/sites",
    ui,
    routes: {
      ...reads,
      "POST /app/unique-check": async (r) => {
        asked = await r.json();
        return [{ fields: ["address"], message: "Site address is already used by MX-0001", case_code: "MX-0001", refused: true }];
      },
    },
  });
  const { user, dialog } = await openStart();
  await user.click(within(dialog).getByLabelText(/Address/));
  await user.paste(START.address);
  await user.tab();
  expect(await within(dialog).findByText("Site address is already used by MX-0001")).toBeDefined();
  expect(asked).toEqual({ flow: "store_launch", values: { address: START.address } });
  expect(sent(calls, "POST /app/cases")).toEqual([]);
});

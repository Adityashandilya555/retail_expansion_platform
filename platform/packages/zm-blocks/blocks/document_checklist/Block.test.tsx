import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test, vi } from "vitest";
import { problem, sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

// S2-12: the case's document slots, uploaded or missing.
const PATH = "/app/cases/MX-0001?tab=documents";
const page = (props: Record<string, unknown> = {}) => casePage({ documents: [{ block: "document_checklist", props }] });
const LOI = {
  id: "f1",
  field: "loi_file",
  version: 2,
  name: "loi-signed.pdf",
  size_bytes: 1000,
  content_type: "application/pdf",
  uploaded_by: "u-bd",
  uploaded_by_name: "BD Executive",
  uploaded_at: "2026-11-20T10:00:00Z",
};
const routes = { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/files": () => [LOI] };
const items = async () => within(await screen.findByRole("list", { name: "Documents" })).getAllByRole("listitem");

test("each slot says uploaded with its latest file, or missing; Download opens a signed URL", async () => {
  drawPage(page(), { path: PATH, routes: { ...routes, "GET /app/files/f1/download": () => ({ url: "http://storage.test/f1?token=t", expires_at: "2026-11-20T10:01:00Z" }) } });
  const [loi, dd] = await items();
  expect(loi?.textContent).toContain("Uploaded");
  expect(loi?.textContent).toContain("loi-signed.pdf · v2 · BD Executive");
  expect(dd?.textContent).toContain("Missing");
  expect(screen.getByText("1 of 2 documents uploaded")).toBeDefined();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  await userEvent.setup().click(screen.getByRole("button", { name: "Download Signed LOI" }));
  await waitFor(() => expect(click).toHaveBeenCalled());
});

test("issue 804: a client admin sees who opened a document", async () => {
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const opens = [{ name: "Asha Rao", kind: "preview", at: "2027-01-02T10:00:00Z" }];
  const download = () => {
    opens.unshift({ name: "Raj Nair", kind: "download", at: "2027-01-02T11:00:00Z" });
    return { url: "http://storage.test/f1?token=t", expires_at: "2027-01-02T11:01:00Z" };
  };
  drawPage(page(), { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/files": () => [{ ...LOI, opens: [...opens] }], "GET /app/files/f1/download": download } });
  const user = userEvent.setup();
  await user.click(await screen.findByText("Opened once"));
  const who = screen.getByRole("list", { name: "Who opened Signed LOI" });
  expect(who.textContent).toContain("Asha Rao previewed it");
  await user.click(screen.getByRole("button", { name: "Download Signed LOI" }));
  await waitFor(() => expect(who.textContent).toContain("Raj Nair downloaded it")); // their own, at once
});

test("issue 804: a download that can't be made says why", async () => {
  const gone = { type: "about:blank", title: "x", status: 404, detail: "No such file", request_id: "r", errors: null, code: null };
  const answers = [() => Response.json(gone, { status: 404 }), () => Promise.reject(new TypeError("Failed to fetch"))];
  const calls = drawPage(page(), {
    path: PATH,
    routes: { ...routes, "GET /app/cases/MX-0001/files": () => [{ ...LOI, opens: [] }], "GET /app/files/f1/download": () => answers.shift()?.() },
  });
  const user = userEvent.setup();
  const button = await screen.findByRole("button", { name: "Download Signed LOI" });
  await user.click(button);
  expect(await screen.findByText("No such file")).toBeDefined();
  await user.click(button);
  expect(await screen.findByText("Something went wrong. Check your connection and try again.")).toBeDefined();
  expect(calls.filter((c) => c.url.endsWith("/files"))).toHaveLength(1); // nothing was opened: not listed again
});

test("`fields` picks and orders the slots", async () => {
  drawPage(page({ fields: ["dd_report"] }), { path: PATH, routes });
  const shown = await items();
  expect(shown.map((li) => li.textContent?.includes("DD report"))).toEqual([true]);
});

test("a workspace without Storage lists every slot as missing and says why", async () => {
  drawPage(page(), { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001/files": () => problem(503, null, "storage_not_configured") } });
  expect(await screen.findByText(/uploads aren't available in this workspace/)).toBeDefined();
  expect((await items()).every((li) => li.textContent?.includes("Missing"))).toBe(true);
});

test("when the case fails to load, Retry asks for the case again, then lists the documents", async () => {
  let tries = 0;
  const failingCase = () => (++tries === 1 ? problem(500, null, "boom") : sampleCase());
  drawPage(page(), { path: PATH, routes: { ...routes, "GET /app/cases/MX-0001": failingCase } });
  const alerts = await screen.findAllByRole("alert");
  const mine = alerts.find((a) => a.textContent?.includes("Couldn't load the documents."));
  expect(mine).toBeDefined();
  await userEvent.setup().click(within(mine as HTMLElement).getByRole("button", { name: "Retry" }));
  expect((await items()).length).toBe(2);
});

test.each(["light", "dark"] as const)("axe passes (%s)", async (scheme) => {
  drawPage(page(), { path: PATH, routes, scheme });
  await items();
  await expectNoAxeViolations();
});

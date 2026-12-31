import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test, vi } from "vitest";
import { problem, sampleCase, sampleUi } from "../../src/test";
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
  current: true,
};
const routes = { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/files": () => [LOI] };
const items = async () => [...(await screen.findByRole("list", { name: "Documents" })).children];

test("each slot says uploaded with its latest file, or missing; Download opens a signed URL", async () => {
  drawPage(page(), { path: PATH, routes: { ...routes, "GET /app/files/f1/download": () => ({ url: "http://storage.test/f1?token=t", expires_at: "2026-11-20T10:01:00Z" }) } });
  const [loi, dd] = await items();
  expect(loi?.textContent).toContain("Uploaded");
  expect(loi?.textContent).toContain("v2 · loi-signed.pdf");
  expect(dd?.textContent).toContain("Missing");
  expect(screen.getByText("1 of 2 documents uploaded")).toBeDefined();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  await userEvent.setup().click(screen.getByRole("button", { name: "Download loi-signed.pdf v2" }));
  await waitFor(() => expect(click).toHaveBeenCalled());
});

// issue 733: a slot for photos, "at least two" when `min`
const photo = (n: number, more: Record<string, unknown> = {}) => ({ ...LOI, id: `p${n}`, field: "dd_report", version: 1, name: `photo-${n}.jpg`, content_type: "image/jpeg", ...more });
const withFiles = (rows: unknown[], min?: number) => ({
  path: PATH,
  ui: { ...sampleUi, flows: sampleUi.flows.map((f) => ({ ...f, document_fields: f.document_fields.map((d) => (d.key === "dd_report" ? { ...d, label: "Photos", min_files: min } : d)) })) },
  routes: { ...routes, "GET /app/cases/MX-0001/files": () => rows },
});
const photos = async () => (await screen.findByText("Photos")).closest("li") as HTMLElement;

test("three photos in a slot show as three, each with its preview and download", async () => {
  drawPage(page({ fields: ["dd_report"] }), withFiles([photo(3), photo(2), photo(1)]));
  const slot = within(await photos());
  expect(slot.getByText("Uploaded")).toBeDefined();
  expect(slot.getByText("3 files")).toBeDefined();
  for (const n of [1, 2, 3]) {
    expect(slot.getByRole("button", { name: `Preview photo-${n}.jpg v1` })).toBeDefined();
    expect(slot.getByRole("button", { name: `Download photo-${n}.jpg v1` })).toBeDefined();
  }
});

test("Preview opens the photo in the tab, from a copy typed as an image; a Word file only downloads", async () => {
  const word = photo(9, { name: "note.docx", content_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" });
  const drawn = withFiles([photo(1), word]);
  drawPage(page({ fields: ["dd_report"] }), { ...drawn, routes: { ...drawn.routes, "GET /app/files/p1/download": () => ({ url: "http://storage.test/p1", expires_at: "2026-11-20T10:01:00Z" }) } });
  await photos();
  expect(screen.queryByRole("button", { name: "Preview note.docx v1" })).toBeNull();
  expect(screen.getByRole("button", { name: "Download note.docx v1" })).toBeDefined();
  vi.stubGlobal("fetch", vi.fn(async () => new Response("jpg")));
  Object.assign(URL, { createObjectURL: (b: Blob) => `blob:${b.type}`, revokeObjectURL: () => {} }); // jsdom has none
  await userEvent.setup().click(screen.getByRole("button", { name: "Preview photo-1.jpg v1" }));
  expect((await screen.findByRole("img", { name: "photo-1.jpg" })).getAttribute("src")).toBe("blob:image/jpeg");
});

test("an optional file taken off when the step was redone: Missing, with the file under Earlier versions", async () => {
  drawPage(page({ fields: ["dd_report"] }), withFiles([photo(1, { current: false })]));
  const slot = within(await photos());
  expect(slot.getByText("Missing")).toBeDefined();
  expect(slot.queryByText("Uploaded")).toBeNull();
  expect(screen.getByText("0 of 1 documents uploaded")).toBeDefined();
  expect(within(slot.getByRole("list", { name: "Photos earlier versions" })).getByText(/photo-1\.jpg/)).toBeDefined();
});

test("a set of five with one changed in rework shows the five that count, the old one apart", async () => {
  const rows = [photo(6, { version: 2 }), photo(5), photo(4), photo(3, { current: false }), photo(2), photo(1)];
  drawPage(page({ fields: ["dd_report"] }), withFiles(rows));
  const slot = within(await photos());
  expect(slot.getByText("5 files")).toBeDefined();
  const names = (list: string) => within(slot.getByRole("list", { name: list })).getAllByRole("listitem").map((li) => /photo-\d/.exec(li.textContent ?? "")?.[0]);
  expect(names("Photos files")).toEqual(["photo-6", "photo-5", "photo-4", "photo-2", "photo-1"]);
  expect(names("Photos earlier versions")).toEqual(["photo-3"]);
});

test.each([
  [[photo(1)], "Missing", "1 of at least 2 files"],
  [[photo(2), photo(1)], "Uploaded", "2 files"],
])("a slot that needs two files is uploaded only once it has two (%#)", async (rows, pill, count) => {
  drawPage(page({ fields: ["dd_report"] }), withFiles(rows, 2));
  const slot = within(await photos());
  expect(slot.getByText(pill)).toBeDefined();
  expect(slot.getByText(count)).toBeDefined();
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
  drawPage(page(), { ...withFiles([LOI, photo(2), photo(1, { current: false })], 2), scheme });
  await photos();
  await expectNoAxeViolations();
});

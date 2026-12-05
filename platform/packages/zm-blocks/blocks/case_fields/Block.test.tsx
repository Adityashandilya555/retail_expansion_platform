import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations } from "@zm/ui/test";
import { afterEach, expect, test, vi } from "vitest";
import { problem, sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

const PATH = "/app/cases/MX-0001";
const overview = (props: Record<string, unknown> = {}) => casePage({ overview: [{ block: "case_fields", props }] });

// Legal L1's view: the API already left out the start form's section hidden below Legal L2.
const withDocuments = () =>
  sampleCase({
    sections: [
      ...sampleCase().sections,
      {
        key: "documents",
        title: "Documents",
        fields: [
          { key: "loi_file", label: "Signed LOI", type: "file", value: { name: "loi-mx-0001.pdf" }, since: null },
          { key: "dd_title_doc", label: "Title document clear", type: "yes_no", value: true, since: null },
          { key: "frontage_ft", label: "Frontage (ft)", type: "number", value: null, since: null },
          // added by release 2, after this site started on release 1 (#35)
          { key: "gst_certificate", label: "GST certificate", type: "document", value: null, since: 2 },
        ],
      },
    ],
  });

const value = (label: string) => screen.getByText(label).nextElementSibling?.textContent;

afterEach(() => vi.restoreAllMocks());

test("Legal L1 sees the sections the API sent, read-only; the one hidden below L2 isn't there", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("Site name");
  expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(["Site", "Documents"]);
  expect(screen.queryByText("Partner review")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull(); // values, not inputs
  expect([value("Site name"), value("City")]).toEqual(["Indiranagar", "Bengaluru"]);
  expect([value("Signed LOI"), value("Title document clear"), value("Frontage (ft)")]).toEqual(["loi-mx-0001.pdf", "Yes", "—"]);
});

test("a field the site's release didn't have reads — with the release that added it", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("GST certificate");
  expect(value("GST certificate")).toBe("— added in v2");
  expect(value("Frontage (ft)")).toBe("—"); // empty, but the site's release had it: no hint
});

test("`sections` keeps only those sections; no values says so", async () => {
  drawPage(overview({ sections: ["documents"] }), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments } });
  await screen.findByText("Signed LOI");
  expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual(["Documents"]);
});

test("a case without start values says so", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase({ sections: [] }) } });
  expect(await screen.findByText("No details yet")).toBeDefined();
});

test.each(["light", "dark"] as const)("axe passes in %s", async (scheme) => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": withDocuments }, scheme });
  await screen.findByText("Signed LOI");
  await expectNoAxeViolations();
});

test("S3-53: the history icon opens the field's timeline, old → new", async () => {
  const history = {
    entries: [
      { field: "city", label: "City", at: "2026-10-21T09:00:00Z", old: "Pune", new: "Bengaluru", by: "u-sup", by_name: "Supervisor", step: "launch_sup_verdict", step_name: "Supervisor verdict", source: "submission" },
      { field: "city", label: "City", at: "2026-10-18T09:00:00Z", old: null, new: "Pune", by: "u-bd2", by_name: "BD Manager", step: "start", step_name: "Start", source: "start" },
    ],
  };
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => history } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  const found = within(await screen.findByRole("list", { name: "City history" })).getAllByRole("listitem");
  expect(found[0]?.textContent).toContain("Pune → Bengaluru");
  expect(found[0]?.textContent).toContain("Supervisor · Supervisor verdict");
  expect(found[1]?.textContent).toContain("— → Pune");
});

test("S3-53: the drawer says loading, then that nothing changed, or offers a retry", async () => {
  let release: (v: unknown) => void = () => undefined;
  const slow = new Promise((resolve) => (release = resolve));
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => slow.then(() => ({ entries: [] })) } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  expect(await screen.findByText("Loading…")).toBeDefined();
  release(undefined);
  expect(await screen.findByText("No changes recorded")).toBeDefined();
});

test("S3-53: a failed history offers Retry", async () => {
  drawPage(overview(), { path: PATH, routes: { "GET /app/cases/MX-0001": () => sampleCase(), "GET /app/cases/MX-0001/history": () => problem(500) } });
  await userEvent.click(await screen.findByRole("button", { name: "History of City" }));
  expect(await screen.findByText("Couldn't load this history.")).toBeDefined();
  await userEvent.click(screen.getByRole("button", { name: "Retry" })); // asks again
  expect(await screen.findByText("Couldn't load this history.")).toBeDefined();
  await userEvent.keyboard("{Escape}"); // closes the drawer
  await waitFor(() => expect(screen.queryByText("Couldn't load this history.")).toBeNull());
});

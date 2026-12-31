// Issue 750: two lists on one page, of sites and of vendors, each with its own picks.
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test } from "vitest";
import { prefixesOn, prefixFor, prefixOf } from "./address";
import type { AppUi, UiPage } from "./index";
import { sampleCases, sampleUi } from "./test";
import { drawPage, location } from "./test/render";

afterEach(cleanup);

const [site] = sampleUi.flows;
const [first] = sampleCases;
if (!site || !first?.stages[0]) throw new Error("the fixtures have a flow and sites");
const kyc = { ...first.stages[0], key: "kyc", name: "KYC", state: "open" as const };
const signed = { ...kyc, key: "signed", name: "Signed", state: "queued" as const };
const vendorStages = [kyc, signed].map((s) => ({ ...site.stages[0], key: s.key, name: s.name }));
const ui = {
  ...sampleUi,
  flows: [site, { ...site, key: "vendor", name: "Vendor", case_label: "Vendor", case_label_plural: "Vendors", stages: vendorStages }],
} as AppUi;
const vendors = [
  { ...first, code: "VN-1", title: "Acme", flow: "vendor", my_tasks: 0, stages: [kyc, signed] },
  { ...first, code: "VN-2", title: "Zed", flow: "vendor", my_tasks: 0, stages: [{ ...kyc, state: "done" as const }, { ...signed, state: "open" as const }] },
];
const routes = { "GET /app/cases": (r: Request) => (new URL(r.url).searchParams.get("flow") === "vendor" ? vendors : sampleCases) };

const SITES = { block: "case_table", props: { flow: "store_launch", columns: ["code"] } };
const VENDORS = { block: "case_table", props: { flow: "vendor", columns: ["code"] } };
const strip = (flow: string, tiles: unknown[]) => ({ block: "kpi_strip", props: { flow, tiles } });
const pageOf = (main: unknown[], hero: unknown[] = []) => ({ key: "p", layout: "standard", regions: { hero, main } }) as unknown as UiPage;
const draw = (page: UiPage, path = "/app/p", more = {}) => drawPage(page, { path, ui, routes: { ...routes, ...more } });

const codes = (name: string) => [...screen.getByRole("table", { name }).querySelectorAll("tbody tr")].map((tr) => tr.querySelector("td")?.textContent);
const shown = async (sites: string[], of: string[]) =>
  waitFor(() => {
    expect(codes("Sites")).toEqual(sites);
    expect(codes("Vendors")).toEqual(of);
  });
const ALL = ["MX-0001", "MX-0002", "MX-0003"];

test("the first list keeps the plain names; a further one has its flow's, a second of a flow its number too", () => {
  const again = { ...VENDORS, props: { ...VENDORS.props } };
  const page = pageOf([SITES, VENDORS, again]);
  expect(prefixesOn(page, ui)).toEqual(["", "vendor.", "vendor.2."]);
  expect([SITES, VENDORS, again].map((b) => prefixOf(page, ui, b.props))).toEqual(["", "vendor.", "vendor.2."]);
  expect(prefixFor(page, ui, "vendor")).toBe("vendor."); // a number acts on the first of its flow
  expect(prefixFor(pageOf([SITES]), ui, "vendor")).toBeUndefined();
  expect(prefixesOn(pageOf([VENDORS]), ui)).toEqual([""]); // alone: the links it always had
  const search = { block: "case_search", props: { flow: "store_launch", layout: "one_line", filters: ["stage"] } };
  expect([SITES, search].map((b) => prefixOf(pageOf([search, SITES]), ui, b.props))).toEqual(["", "store_launch.2."]); // so does a table with a search above it
});

test("a stage or tab picked in one list leaves the other, and a link holds both lists' picks", async () => {
  draw(pageOf([SITES, VENDORS]), "/app/p?note=1");
  await shown(ALL, ["VN-1", "VN-2"]);
  const user = userEvent.setup();
  await user.click(screen.getByRole("checkbox", { name: "Legal (1)" }));
  await shown(["MX-0001"], ["VN-1", "VN-2"]);
  await user.click(screen.getByRole("checkbox", { name: "KYC (1)" }));
  await shown(["MX-0001"], ["VN-1"]);
  expect(location()).toBe("/app/p?note=1&stage=legal&vendor.stage=kyc");
  cleanup();
  draw(pageOf([SITES, VENDORS]), "/app/p?stage=legal&vendor.stage=signed");
  await shown(["MX-0001"], ["VN-2"]);
  await user.click(screen.getAllByRole("tab", { name: /^Completed/ })[1] as HTMLElement); // the vendors'
  await waitFor(() => expect(location()).toBe("/app/p?stage=legal&vendor.tab=done"));
  expect(codes("Sites")).toEqual(["MX-0001"]);
});

test("a number filters the list of its own flow, and only it lights up", async () => {
  const open = [{ kind: "open_cases" }];
  const ofVendors = strip("vendor", [...open, { kind: "in_stage", stage: "kyc" }]);
  draw(pageOf([ofVendors, SITES, VENDORS], [strip("store_launch", [...open, { kind: "awaiting_me" }])]));
  await shown(ALL, ["VN-1", "VN-2"]);
  const on = (name: RegExp) => screen.getByRole("button", { name }).getAttribute("aria-pressed");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /^Open vendors/ }));
  expect(location()).toBe("/app/p?vendor.kpi=open_cases");
  expect([on(/^Open vendors/), on(/^Open sites/)]).toEqual(["true", "false"]);
  await user.click(screen.getByRole("button", { name: /^In KYC/ }));
  await user.click(screen.getByRole("button", { name: /^Awaiting me/ }));
  await shown(["MX-0001"], ["VN-1"]);
  expect([on(/^In KYC/), on(/^Awaiting me/), on(/^Open vendors/)]).toEqual(["true", "true", "false"]);
});

test("whose figures: switching it moves every list that shows one of the strip's KPIs", async () => {
  const kpi = (key: string, flow: string, scope: string) => ({ key, label: key, type: "open", unit: "count", field_unit: null, flow, value: 1, previous: null, series: [], stages: [], groups: [], scope, scopes: ["mine", "client"], departments: [], definition: "", cases: scope === "mine" ? [] : flow === "vendor" ? ["VN-2"] : ["MX-0003"], others: 0 });
  const both = (r: Request) => {
    const scope = new URL(r.url).searchParams.get("scope") ?? "mine";
    return [kpi("our_sites", "store_launch", scope), kpi("our_vendors", "vendor", scope)];
  };
  const tiles = [{ kind: "kpi", kpi: "our_sites" }, { kind: "kpi", kpi: "our_vendors" }];
  const path = "/app/p?kpi=kpi.our_sites.mine&vendor.kpi=kpi.our_vendors.mine";
  draw(pageOf([SITES, VENDORS], [strip("store_launch", tiles)]), path, { "GET /app/kpis": both });
  await userEvent.setup().click(await screen.findByRole("radio", { name: "All" }));
  await waitFor(() => expect(location()).toBe("/app/p?kpi=kpi.our_sites.client&vendor.kpi=kpi.our_vendors.client"));
  await shown(["MX-0003"], ["VN-2"]);
});

test("a link with two lists in two views: each figure counts what its own list shows", async () => {
  const kpi = (key: string, flow: string, scope: string) => ({ key, label: key, type: "open", unit: "count", field_unit: null, flow, value: scope === "client" ? 9 : 1, previous: null, series: [], stages: [], groups: [], scope, scopes: ["mine", "client"], departments: [], definition: "", cases: [], others: 0 });
  const both = (r: Request) => {
    const asked = new URL(r.url).searchParams;
    return [kpi("our_sites", "store_launch", asked.get("scope") ?? "mine"), kpi("our_vendors", "vendor", asked.get("scope") ?? "mine")].filter((k) => asked.get("keys")?.split(",").includes(k.key));
  };
  const tiles = [{ kind: "kpi", kpi: "our_sites" }, { kind: "kpi", kpi: "our_vendors" }];
  draw(pageOf([SITES, VENDORS], [strip("store_launch", tiles)]), "/app/p?kpi=kpi.our_sites.mine&vendor.kpi=kpi.our_vendors.client", { "GET /app/kpis": both });
  const figure = (name: RegExp) => screen.getByRole("button", { name });
  await waitFor(() => expect(figure(/^our_vendors/).textContent).toContain("9"));
  expect(figure(/^our_sites/).textContent).toContain("1");
  expect([/^our_sites/, /^our_vendors/].map((n) => figure(n).getAttribute("aria-pressed"))).toEqual(["true", "true"]);
  await userEvent.setup().click(figure(/^our_vendors/)); // let go, it counts what the strip does again
  await waitFor(() => expect(location()).toBe("/app/p?kpi=kpi.our_sites.mine"));
  await waitFor(() => expect(figure(/^our_vendors/).textContent).toContain("1"));
});

test("a count without a list of its flow opens its cases, and changes nothing on the page", async () => {
  draw(pageOf([SITES], [strip("vendor", [{ kind: "in_stage", stage: "kyc" }, { kind: "open_cases" }])]));
  await userEvent.setup().click(await screen.findByRole("button", { name: /^In KYC/ }));
  const dialog = await screen.findByRole("dialog", { name: "In KYC" });
  expect(await within(dialog).findByRole("link", { name: "Acme" })).toBeDefined();
  expect(within(dialog).queryByRole("link", { name: "Zed" })).toBeNull();
  expect(location()).toBe("/app/p");
  expect(codes("Sites")).toEqual(ALL);
});

test("a vendor figure on the sites' strip is about vendors: its words, its list and its cases", async () => {
  const kpi = { key: "active", label: "Active vendors", type: "open", unit: "count", field_unit: null, flow: "vendor", value: 1, previous: null, series: [], stages: [], groups: [], scope: "client", scopes: ["client"], departments: [], definition: "Vendors open now.", cases: ["VN-2"], others: 0 };
  const more = { "GET /app/kpis": () => [kpi] };
  const own = [strip("store_launch", [{ kind: "kpi", kpi: "active" }, { kind: "open_cases" }])];
  draw(pageOf([SITES, VENDORS], own), "/app/p", more);
  const card = await screen.findByRole("button", { name: /^Active vendors/ });
  await waitFor(() => expect(card.textContent).toContain("All vendors"));
  const user = userEvent.setup();
  await user.click(card);
  await shown(ALL, ["VN-2"]);
  expect(location()).toMatch(/^\/app\/p\?vendor\.kpi=kpi\.active/);
  cleanup();
  draw(pageOf([SITES], own), "/app/p", more); // no vendors' list: it opens them, by name
  await user.click(await screen.findByRole("button", { name: /^Active vendors/ }));
  expect(await within(await screen.findByRole("dialog")).findByRole("link", { name: "Zed" })).toBeDefined();
});

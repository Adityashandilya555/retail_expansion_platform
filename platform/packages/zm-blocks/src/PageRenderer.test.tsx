import { cleanup, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { MemoryRouter, useLocation } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { PageRenderer, casePageFor, defaultCasePage, layouts, type BlockEntry, type UiPage } from "./index";
import { sampleUi, testBlocks } from "./test";
import { casePage, drawPage } from "./test/render";

const pageOf = (key: string) => sampleUi.pages.find((p) => p.key === key) as UiPage;

function Search() {
  return <output data-testid="search">{useLocation().search}</output>;
}

function draw(page: UiPage, { path = "/", scheme }: { path?: string; scheme?: "light" | "dark" } = {}) {
  return renderWithZm(
    <MemoryRouter initialEntries={[path]}>
      <PageRenderer page={page} ui={sampleUi} registry={testBlocks} />
      <Search />
    </MemoryRouter>,
    { scheme },
  );
}

const blockNames = () => screen.queryAllByRole("region").map((r) => r.getAttribute("aria-label"));

afterEach(() => vi.restoreAllMocks());

test("a standard page draws its blocks in the release's order", async () => {
  draw(pageOf("legal"));
  expect(blockNames()).toEqual(["task_inbox", "case_table"]);
  expect(screen.getByRole("region", { name: "task_inbox" }).textContent).toContain('"scope":"team"');
  await expectNoAxeViolations();
});

test("the same page with another block order draws the new order", () => {
  const legal = pageOf("legal");
  draw({ ...legal, regions: { main: [...(legal.regions.main ?? [])].reverse() } });
  expect(blockNames()).toEqual(["case_table", "task_inbox"]);
});

test("an unknown block or invalid props show a placeholder; the rest of the page works", () => {
  const error = vi.spyOn(console, "error").mockImplementation(() => {});
  draw({
    key: "legal",
    layout: "standard",
    regions: {
      main: [
        { block: "no_such_block", props: {} },
        { block: "task_inbox", props: { scope: "everyone" } },
        { block: "case_table", props: {} },
      ],
    },
  });
  expect(blockNames()).toEqual(["case_table"]);
  const placeholders = screen.getAllByRole("alert");
  expect(placeholders.map((p) => p.textContent)).toEqual([
    expect.stringContaining("no_such_block: unknown block"),
    expect.stringContaining("task_inbox: props/scope must be equal to one of the allowed values"),
  ]);
  expect(error.mock.calls.map((c) => String(c[0]))).toEqual(
    expect.arrayContaining([expect.stringContaining("no_such_block"), expect.stringContaining("props/scope")]),
  );
});

test("a block outside its regions, past a region's max, or crashing becomes a placeholder", () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const crashing = {
    ...testBlocks,
    boom: {
      1: {
        manifest: { name: "boom", version: 1, description: "", regions: ["aside"], props: { type: "object" } },
        Block: () => {
          throw new Error("kaput");
        },
      },
    },
  };
  renderWithZm(
    <MemoryRouter>
      <PageRenderer
        ui={sampleUi}
        registry={crashing}
        page={{
          key: "p",
          layout: "standard",
          regions: {
            hero: [
              { block: "kpi_tile", props: {} },
              { block: "kpi_tile", props: {} },
            ],
            main: [{ block: "case_header", props: {} }, { block: "case_table", props: {} }],
            aside: [{ block: "boom", props: {} }],
          },
        }}
      />
    </MemoryRouter>,
  );
  expect(blockNames()).toEqual(["kpi_tile", "case_table"]);
  expect(screen.getAllByRole("alert").map((p) => p.textContent)).toEqual([
    expect.stringContaining('region "hero" takes at most 1'),
    expect.stringContaining('case_header: not allowed in region "main"'),
    expect.stringContaining("boom: kaput"),
  ]);
});

test("a page names no block version: the newest version that takes its props draws", () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  const tile = (version: number, prop: string): BlockEntry => ({
    manifest: { name: "tile", version, description: "", regions: ["main"], props: { type: "object", additionalProperties: false, properties: { [prop]: { type: "string" } } } },
    Block: () => <section aria-label={`tile v${version}`} />,
  });
  renderWithZm(
    <MemoryRouter>
      <PageRenderer
        ui={sampleUi}
        registry={{ ...testBlocks, tile: { 1: tile(1, "label"), 2: tile(2, "title") } }}
        page={{
          key: "p",
          layout: "standard",
          regions: {
            main: [
              { block: "tile", props: { label: "a" } },
              { block: "tile", props: { title: "b" } },
              { block: "tile", props: {} },
              { block: "tile", props: { label: 1 } },
            ],
          },
        }}
      />
    </MemoryRouter>,
  );
  expect(blockNames()).toEqual(["tile v1", "tile v2", "tile v2"]);
  expect(screen.getByRole("alert").textContent).toContain("props must NOT have additional properties"); // v2's errors
});

test("each block fades in at its place in the page: --i counts blocks across regions, in layout order (S3-37)", () => {
  renderWithZm(
    <MemoryRouter>
      <PageRenderer
        ui={sampleUi}
        registry={testBlocks}
        page={{
          key: "p",
          layout: "standard",
          regions: {
            // written out of layout order: the hero still draws, and animates, first
            main: [{ block: "task_inbox", props: {} }, { block: "case_table", props: {} }],
            hero: [{ block: "kpi_tile", props: {} }],
          },
        }}
      />
    </MemoryRouter>,
  );
  const entering = [...document.querySelectorAll<HTMLElement>(".zm-enter")];
  expect(entering.map((e) => [e.querySelector("[aria-label]")?.getAttribute("aria-label"), e.style.getPropertyValue("--i")])).toEqual([
    ["kpi_tile", "0"],
    ["task_inbox", "1"],
    ["case_table", "2"],
  ]);
});

test("an unknown layout is a placeholder", () => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  draw({ key: "p", layout: "dashboard", regions: {} });
  expect(screen.getByRole("alert").textContent).toContain('unknown layout "dashboard"');
});

test("standard: main takes 12 columns, or 8 with a 4-column aside when the aside has content", () => {
  const spans = () => [...document.querySelectorAll("[data-region]")].map((c) => `${c.getAttribute("data-region")}:${c.getAttribute("data-span")}`);
  const legal = pageOf("legal");
  const { unmount } = draw(legal);
  expect(spans()).toEqual(["main:12"]);
  unmount();
  draw({ ...legal, regions: { ...legal.regions, aside: [{ block: "task_inbox", props: {} }] } });
  expect(spans()).toEqual(["main:8", "aside:4"]);
});

test.each(["light", "dark"] as const)("case (%s): header, then one tab per non-empty region; ?tab= picks the tab", async (scheme) => {
  draw(pageOf("site"), { path: "/app/cases/MX-0001?tab=tasks", scheme });
  expect(screen.getByRole("region", { name: "case_header" })).toBeDefined();
  expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Overview", "Tasks"]);
  expect(screen.getByRole("tab", { name: "Tasks" }).getAttribute("aria-selected")).toBe("true");
  expect(within(screen.getByRole("tabpanel")).getByRole("region", { name: "case_tasks" })).toBeDefined();
  expect(screen.queryByRole("region", { name: "case_fields" })).toBeNull(); // hidden tabs aren't mounted
  await expectNoAxeViolations();
});

test("case: without ?tab= the first tab opens, and choosing a tab puts it in the URL", async () => {
  draw(pageOf("site"), { path: "/app/cases/MX-0001?task=t1" });
  expect(screen.getByRole("tab", { name: "Overview" }).getAttribute("aria-selected")).toBe("true");
  await userEvent.setup().click(screen.getByRole("tab", { name: "Tasks" }));
  expect(screen.getByTestId("search").textContent).toBe("?task=t1&tab=tasks");
  expect(screen.getByRole("region", { name: "case_tasks" })).toBeDefined();
});

test("the built-in case page: case_header, then case_fields, case_tasks and case_activity tabs", () => {
  draw(defaultCasePage("store_launch"), { path: "/app/cases/MX-0001?tab=overview" });
  expect(blockNames()).toEqual(["case_header", "case_fields"]);
  expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Overview", "Tasks", "Activity"]);
});

test("issue 470: the built-in case page's Activity tab shows the case's comments", () => {
  draw(defaultCasePage("store_launch"), { path: "/app/cases/MX-0001?tab=activity" });
  expect(blockNames()).toEqual(["case_header", "case_activity", "case_comments"]);
});

test("issue 470: a link naming a comment and no tab opens the tab holding case_comments", async () => {
  const page = casePage({
    header: [{ block: "case_header", props: {} }],
    overview: [{ block: "case_fields", props: {} }],
    tasks: [
      { block: "case_tasks", props: {} },
      { block: "case_comments", props: {} },
    ],
    activity: [{ block: "case_activity", props: {} }],
  });
  draw(page, { path: "/app/cases/MX-0001?comment=7" });
  expect(screen.getByRole("tab", { name: "Tasks" }).getAttribute("aria-selected")).toBe("true");
  expect(blockNames()).toContain("case_comments");
  // a tab the person picks wins, and drops the comment so it stays picked
  await userEvent.setup().click(screen.getByRole("tab", { name: "Activity" }));
  expect(screen.getByTestId("search").textContent).toBe("?tab=activity");
});

test("issue 470: a tab named in the link wins over the comment", () => {
  draw(defaultCasePage("store_launch"), { path: "/app/cases/MX-0001?tab=tasks&comment=7" });
  expect(screen.getByRole("tab", { name: "Tasks" }).getAttribute("aria-selected")).toBe("true");
});

test("issue 470: a page without case_comments opens its first tab for a comment link", () => {
  draw(casePage({ overview: [{ block: "case_fields", props: {} }], tasks: [{ block: "case_tasks", props: {} }] }), {
    path: "/app/cases/MX-0001?comment=7",
  });
  expect(screen.getByRole("tab", { name: "Overview" }).getAttribute("aria-selected")).toBe("true");
});

const tabNames = () => screen.getAllByRole("tab").map((t) => t.textContent);
const openTab = () => screen.getByRole("tab", { selected: true }).textContent;
/** The built-in case page with a file block, whose tabs the client arranged. */
const arranged = (tabs: UiPage["tabs"]): UiPage => {
  const page = defaultCasePage("store_launch");
  return { ...page, tabs, regions: { ...page.regions, documents: [{ block: "document_checklist", props: {} }] } };
};

test("issue 464: a client puts Tasks first and renames Documents: the case page follows it", async () => {
  draw(arranged([{ region: "tasks" }, { region: "documents", label: "Files" }, { region: "overview" }, { region: "activity" }]), {
    path: "/app/cases/MX-0001",
  });
  expect(tabNames()).toEqual(["Tasks", "Files", "Overview", "Activity"]);
  expect(openTab()).toBe("Tasks"); // the first one opens
  const user = userEvent.setup();
  await user.click(screen.getByRole("tab", { name: "Files" }));
  expect(screen.getByTestId("search").textContent).toBe("?tab=documents"); // the URL keeps the region's key
  expect(screen.getByRole("tabpanel", { name: "Files" })).toBeDefined();
  await user.keyboard("{ArrowRight}"); // arrow keys follow the order on screen
  expect(openTab()).toBe("Overview");
  await expectNoAxeViolations();
});

test("issue 464: a link opens its tab by key after a rename and a new order", () => {
  const tabs = [{ region: "documents", label: "Files" }, { region: "activity", label: "Talk" }];
  const { unmount } = draw(arranged(tabs), { path: "/app/cases/MX-0001?tab=tasks&task=t1" });
  expect(openTab()).toBe("Tasks");
  unmount();
  draw(arranged(tabs), { path: "/app/cases/MX-0001?comment=7" }); // a mention's notice
  expect(openTab()).toBe("Talk");
});

test("issue 464: no tabs set, null included, is the layout's own order and names", () => {
  for (const tabs of [undefined, null]) {
    const { unmount } = draw(arranged(tabs));
    expect(tabNames()).toEqual(["Overview", "Tasks", "Activity", "Documents"]);
    unmount();
  }
});

test("issue 464: a tab left out of the list comes after it, and one without blocks isn't drawn", () => {
  const page = arranged([{ region: "documents", label: "Files" }, { region: "tasks" }]);
  draw({ ...page, regions: { ...page.regions, documents: [] } });
  expect(tabNames()).toEqual(["Tasks", "Overview", "Activity"]);
});

test("a case page with no block falls back to the built-in one; one with blocks is used as it is", () => {
  const empty: UiPage = { key: "site", layout: "case", flow: "store_launch", regions: { header: [], tasks: [] } };
  expect(casePageFor([empty], "store_launch")).toEqual(defaultCasePage("store_launch"));
  expect(casePageFor([], "store_launch")).toEqual(defaultCasePage("store_launch"));
  const placed: UiPage = { ...empty, regions: { header: [], tasks: [{ block: "case_tasks", props: {} }] } };
  const other: UiPage = { ...placed, key: "other", flow: "vendor" };
  expect(casePageFor([other, placed], "store_launch")).toBe(placed);
});

test("layout manifests: names match their keys, standard has hero (max 1), main, aside, below; case needs a flow", () => {
  for (const [key, { manifest }] of Object.entries(layouts)) expect(manifest.name).toBe(key);
  expect(layouts.standard?.manifest.regions.map((r) => [r.key, r.max])).toEqual([
    ["hero", 1],
    ["main", undefined],
    ["aside", undefined],
    ["below", undefined],
  ]);
  expect(layouts.case?.manifest.requires).toEqual(["flow"]);
  expect(layouts.case?.manifest.regions.map((r) => r.key)).toEqual(["header", "overview", "tasks", "activity", "documents"]);
});

test("issue 731: `below` is as wide as the page, under main and aside; a page without one has none", () => {
  const inbox = { block: "task_inbox", props: {} };
  const page: UiPage = { key: "legal", layout: "standard", regions: { main: [inbox], aside: [{ block: "stage_pipeline", props: {} }], below: [{ block: "case_table", props: {} }] } };
  drawPage(page, { routes: {} });
  const at = (region: string) => document.querySelector(`[data-region="${region}"]`);
  expect(at("main")?.getAttribute("data-span")).toBe("8");
  const below = at("below");
  expect(below?.closest(".mantine-Grid-root")).toBeNull();
  expect(at("aside")?.compareDocumentPosition(below as Node)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
  expect(below?.textContent).not.toContain("not allowed"); // it takes what main takes
  cleanup();
  drawPage({ ...page, regions: { main: [inbox] } }, { routes: {} });
  expect(at("below")).toBeNull();
  expect(at("main")?.getAttribute("data-span")).toBe("12");
});

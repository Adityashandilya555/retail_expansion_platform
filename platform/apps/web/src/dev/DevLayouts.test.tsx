import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PRESETS, displayFontStack } from "@zm/ui";
import { expect, test } from "vitest";
import DevLayouts from "./DevLayouts";

// S3-38: every look draws the layouts, with its display font on the headings and its canvas behind the page
test.each(Object.values(PRESETS))("/dev/layouts draws the Sites page in $key", async (preset) => {
  render(<DevLayouts look={{ theme: preset.key }} />);
  await within(await screen.findByRole("table", { name: "Sites" })).findByText("Indiranagar");
  expect(document.querySelector("main.zm-canvas")).not.toBeNull();
  const styles = [...document.querySelectorAll("style")].map((s) => s.textContent).join("");
  expect(styles).toContain(`--mantine-font-family-headings: ${displayFontStack(preset.overrides.displayFont)}`);
}, 20_000);

test("/dev/layouts draws each layout with each block it takes, from fixtures", async () => {
  render(<DevLayouts />);
  // standard: kpi_strip in hero, stage_pipeline, case_table and flow_map in main, task_inbox in aside
  expect(await screen.findByRole("button", { name: /^In Legal/ })).toBeDefined();
  const sites = await screen.findByRole("table", { name: "Sites" });
  await within(sites).findByText("Indiranagar");
  expect(within(sites).getAllByRole("row")).toHaveLength(4); // the header and three sites
  expect(screen.getByRole("heading", { name: "My work" })).toBeDefined();
  await within(await screen.findByRole("table", { name: /MX-0001/ })).findByText("Fill DD checklist");
  // case: case_header, then case_fields (+ flow_map), case_tasks, case_activity and document_checklist tabs
  const [nav] = screen.getAllByRole("button", { name: "MX-0001" });
  if (!nav) throw new Error("no MX-0001 nav item");
  await userEvent.setup().click(nav);
  expect(await screen.findByRole("heading", { level: 1, name: "Indiranagar" })).toBeDefined();
  expect(await screen.findByRole("group", { name: "Fill DD checklist" })).toBeDefined();
  expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Overview", "Tasks", "Activity", "Documents"]);
}, 20_000); // the whole preview page draws: slower than one component under a full parallel run

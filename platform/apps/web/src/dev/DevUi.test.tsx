import { DEFAULT_THEME, defaultCssVariablesResolver } from "@mantine/core";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PRESETS, presetCssVariables } from "@zm/ui";
import { expect, test } from "vitest";
import DevUi from "./DevUi";

const rootVar = (name: string) =>
  [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("")
    .match(new RegExp(`${name}: ([^;]+);`))?.[1];

// every preset once, alternating schemes: both schemes are covered without drawing the whole page
// 2 × 19 times (the preset's variables checked here don't depend on the scheme)
const matrix = Object.values(PRESETS).map((preset, i) => ({ preset, scheme: i % 2 ? "Dark" : "Light" }));

// a look's card is named by its label, then its description: it is the card of the longest label its name
// starts with ("Midnight Sky" starts with "Midnight" too)
const LABELS = Object.values(PRESETS).map((p) => p.label);
const cardOf = (label: string) => (name: string) => LABELS.filter((l) => name.startsWith(l)).sort((a, b) => b.length - a.length)[0] === label;

test.each(matrix)("/dev/ui draws every component in $preset.key · $scheme (#34)", async ({ preset, scheme }) => {
  render(<DevUi env="test" />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("radio", { name: cardOf(preset.label) }));
  await user.click(screen.getByRole("button", { name: "Appearance" })); // one pick per render: jsdom has no layout
  // `hidden: true`: under a parallel run jsdom can leave the dropdown in Mantine's enter transition
  // (display: none) although it's open; what's checked here is the pick, not the animation (the
  // real-browser design QA opens this menu in every preset and scheme)
  await user.click(await screen.findByRole("radio", { name: scheme, hidden: true }));
  expect(document.documentElement.getAttribute("data-mantine-color-scheme")).toBe(scheme.toLowerCase());
  const own = presetCssVariables(preset, preset.defaultAccent, "light");
  // Mantine leaves out a variable that has its default value (saffron's 700 heading weight)
  const mantine = defaultCssVariablesResolver(DEFAULT_THEME).variables as Record<string, string>;
  for (const name of ["--mantine-heading-font-weight", "--mantine-radius-default"]) expect(rootVar(name) ?? mantine[name]).toBe(own[name]);
  expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
    "Presets (the owner console's picker)",
    "Status pills",
    "Notices",
    "Brand fillers (S3-39): the generated mark's six patterns, and a missing photo",
    "Invite link (after an invite, in the console and on People)",
    "Code to copy (assistant setup, in the console and the client app)",
    "Message box (beside the workflow canvas)",
    "Assistant tokens (AI assistants, in the console and the client app)",
    "Stage tracker",
    "Data table",
    "Sign-in form (AuthCard frames it on /, /login and the console's /login)",
    "Numbers",
    "Motion",
    "Forms (@zm/forms): Legal DD checklist, QSR licences, a Legal L3 approval, a person picker, a fit-out (checklist, line items, computed), lease amounts (currency in words) and measures (units)",
    "Mantine inputs (used directly, styled by the theme)",
  ]);
  expect(screen.getByRole("table", { name: "Sites" })).toBeDefined();
  expect(screen.getByRole("list", { name: "Stages of MX-0001" })).toBeDefined();
  expect(screen.getByRole("textbox", { name: "Site name" })).toBeDefined();
  expect(screen.getAllByRole("textbox", { name: "Invite link" })).toHaveLength(2); // emailed, and not (issue 472)
  // batch 2's field types (S2-12)
  expect(screen.getByRole("radiogroup", { name: "Power connected" })).toBeDefined();
  expect(screen.getByRole("textbox", { name: "Item 1" })).toBeDefined();
  expect(screen.getByRole("textbox", { name: "Capex with GST" })).toBeDefined();
  // a currency with its amount in words, and an earlier amount read-only with ₹ (issue 338)
  expect(screen.getByRole<HTMLInputElement>("textbox", { name: /Rent per month/ }).value).toBe("₹ 2,50,000");
  expect(screen.getByText("₹2.5 lakh")).toBeDefined();
  expect(screen.getByText("₹25,00,000")).toBeDefined();
  // a measured number with its unit, typed and read-only (issue 339)
  expect(screen.getByRole<HTMLInputElement>("textbox", { name: /Carpet area/ }).value).toBe("1,200 sq ft");
  expect(screen.getByText("40 ft")).toBeDefined();
  // the ApprovalBar (S2-11): send back to a chosen step, reject with a reason
  expect(screen.getAllByRole("button", { name: /^Send back/ }).some((b) => b.getAttribute("aria-haspopup") === "menu")).toBe(true);
}, 20_000); // the whole preview page draws: slower than one component under a full parallel run

test("/dev/ui's Motion section plays every pattern at the level picked (S3-37)", async () => {
  render(<DevUi env="test" />);
  const user = userEvent.setup();
  const scope = () => document.querySelector("[data-zm-motion]") as HTMLElement;
  expect(scope().getAttribute("data-zm-motion")).toBe("subtle");
  expect(scope().style.getPropertyValue("--zm-rise")).toBe("8px");
  expect(scope().querySelectorAll(".zm-enter")).toHaveLength(3);
  await user.click(screen.getByRole("radio", { name: "expressive" }));
  expect(scope().style.getPropertyValue("--zm-stagger")).toBe("80ms");
  await user.click(screen.getByRole("radio", { name: "none" }));
  expect(scope().style.getPropertyValue("--zm-dur")).toBe("0ms");
  // the tile's text is its final value at once; a refetch's new row flashes
  await user.click(screen.getByRole("button", { name: /^Open sites/ }));
  expect(screen.getByRole("button", { name: /^Open sites/ }).querySelector("[data-num]")?.textContent).toBe("48");
  await user.click(screen.getByRole("button", { name: /^Refetch/ }));
  expect([...document.querySelectorAll("tr[data-flash]")].map((tr) => tr.querySelector("td")?.textContent)).toEqual(["MX-0004"]);
  expect(screen.getByText("Updated just now")).toBeDefined();
}, 20_000);

// @zm/ui/kit: its colours read in every look, and its parts work by keyboard, for assistive tech and with motion off.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { DEFAULT_THEME, MantineProvider, mergeMantineTheme } from "@mantine/core";
import userEvent from "@testing-library/user-event";
import { useState, type ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { MotionScope } from "../motion";
import { ACCENTS, createZmTheme, PRESETS, type Preset } from "../theme";
import { BACKDROPS, Backdrop, contrastRatio, FilterChips, Ground, KIT_GROUNDS, KitButton, kitColors, KitTabs, RangeFilter, SearchBar, type SearchOption } from "./index";
import css from "./kit.css?raw";

const draw = (ui: ReactElement) => render(<MantineProvider>{ui}</MantineProvider>);

test.each(Object.values(PRESETS))("$key: every part reads on both grounds, light and dark, with every accent", (preset) => {
  const weak: string[] = [];
  for (const accent of ACCENTS) {
    const theme = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent }));
    for (const scheme of ["light", "dark"] as const)
      for (const ground of KIT_GROUNDS) {
        const c = kitColors(theme, scheme, ground);
        const need: [string, string, string, number][] = [
          ["words, one side", c.ink, c.from, 4.5],
          ["words, other side", c.ink, c.to, 4.5],
          ["quiet words, one side", c.quiet, c.from, 4.5],
          ["quiet words, other side", c.quiet, c.to, 4.5],
          ["a resting chip", c["chip-ink"], c.chip, 4.5],
          ["a chosen chip", c["on-ink"], c.on, 4.5],
          ["a chosen chip among the others", c.on, c.chip, 1.5],
          ["the main button", c["act-ink"], c.act, 4.5],
          ["words on a background at its strongest", c.ink, c.wash, 4.5],
          ["a drawing, one side", c.mark, c.from, 3],
          ["a drawing, other side", c.mark, c.to, 3],
          ["words in the field", c["field-ink"], c.field, 4.5],
          ["its hint", c["field-quiet"], c.field, 4.5],
          ["words on the glass", c.ink, c.glass, 4.5],
          ["words at its end", c.ink, c["glass-end"], 4.5],
          ["quiet words on the glass", c.quiet, c.glass, 4.5],
          ["quiet words at its end", c.quiet, c["glass-end"], 4.5],
        ];
        for (const [what, ink, on, min] of need) if (contrastRatio(ink, on) < min) weak.push(`${accent} ${scheme} ${ground}: ${what} ${contrastRatio(ink, on).toFixed(2)}`);
      }
  }
  expect(weak).toEqual([]);
});

describe("buttons", () => {
  test("say what they do, once, whatever they are doing", () => {
    const press = vi.fn();
    const { rerender } = draw(<KitButton kind="go" onClick={press}>Open site</KitButton>);
    fireEvent.click(screen.getByRole("button", { name: "Open site" }));
    expect(press).toHaveBeenCalledOnce();
    rerender(<MantineProvider><KitButton state="busy" onClick={press}>Take</KitButton></MantineProvider>);
    expect((screen.getByRole("button") as HTMLButtonElement).disabled).toBe(true);
    rerender(<MantineProvider><KitButton state="done" doneLabel="Taken">Take</KitButton></MantineProvider>);
    expect(screen.getByRole("button", { name: "Taken" })).toBeTruthy();
  });

  test("a link looks like a button and stays a link", () => {
    draw(<KitButton kind="go" component="a" href="/app/cases/MX-0001">Open</KitButton>);
    expect(screen.getByRole("link", { name: "Open" }).getAttribute("href")).toBe("/app/cases/MX-0001");
  });

  test("with motion off, a press leaves no ripple", () => {
    const { container } = draw(<MotionScope level="none"><KitButton>Take</KitButton></MotionScope>);
    fireEvent.pointerDown(screen.getByRole("button"));
    expect(container.querySelector(".zk-drop")).toBeNull();
  });
});

test("tabs: the arrow keys move the choice, and a count is part of the tab's name", async () => {
  const user = userEvent.setup();
  function Page() {
    const [tab, setTab] = useState("open");
    return <KitTabs label="Which sites" value={tab} onChange={setTab} tabs={[{ key: "open", label: "Active", count: 40 }, { key: "done", label: "Completed", count: 8 }]} />;
  }
  draw(<Page />);
  const first = screen.getByRole("tab", { name: "Active 40" });
  expect(first.getAttribute("aria-selected")).toBe("true");
  act(() => first.focus());
  await user.keyboard("{ArrowRight}");
  expect(screen.getByRole("tab", { name: "Completed 8" }).getAttribute("aria-selected")).toBe("true");
});

describe("the search bar", () => {
  const OPTIONS: SearchOption[] = [
    { key: "mumbai", label: "Mumbai", group: "City", count: 7 },
    { key: "pune", label: "Pune", group: "City", count: 5 },
  ];
  function Page({ onPick, onDrop }: { onPick: (key: string) => void; onDrop?: (key: string) => void }) {
    const [words, setWords] = useState("");
    return <SearchBar label="Search the sites" hint="City or name" value={words} onChange={setWords} options={OPTIONS} onPick={onPick} tokens={onDrop && [{ key: "city", label: "Delhi" }]} onDrop={onDrop} onClear={() => setWords("")} found="12 sites" />;
  }

  test("arrow keys and Enter pick; then the menu is out of the way", async () => {
    const user = userEvent.setup();
    const pick = vi.fn();
    draw(<Page onPick={pick} />);
    const field = screen.getByRole("combobox", { name: "Search the sites" });
    await user.click(field);
    expect(screen.getAllByRole("option")).toHaveLength(2);
    expect(screen.queryByRole("option", { selected: true })).toBeNull(); // nothing is chosen until someone moves
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(field.getAttribute("aria-activedescendant")).toBe(screen.getByRole("option", { selected: true }).id);
    await user.keyboard("{Enter}");
    expect(pick).toHaveBeenCalledWith("pune");
    expect(field.getAttribute("aria-expanded")).toBe("false");
    await user.keyboard("m");
    expect(field.getAttribute("aria-expanded")).toBe("true");
    await user.keyboard("{Escape}");
    expect(field.getAttribute("aria-expanded")).toBe("false");
  });

  test("the first and the last suggestion are one key away, a single one too", async () => {
    const user = userEvent.setup();
    const pick = vi.fn();
    const { unmount } = draw(<Page onPick={pick} />);
    await user.click(screen.getByRole("combobox"));
    await user.keyboard("{ArrowDown}{Enter}{ArrowUp}{Enter}");
    expect(pick.mock.calls).toEqual([["mumbai"], ["pune"]]);
    unmount();
    draw(<SearchBar label="Search the sites" hint="City" value="" onChange={() => {}} options={OPTIONS.slice(0, 1)} onPick={pick} onClear={() => {}} />);
    await user.click(screen.getByRole("combobox"));
    await user.keyboard("{ArrowDown}{ArrowDown}{Enter}");
    expect(pick).toHaveBeenLastCalledWith("mumbai");
    expect(pick).toHaveBeenCalledTimes(3);
  });

  test("Enter in an empty field picks nothing, and Backspace takes the last filter off", async () => {
    const user = userEvent.setup();
    const [pick, drop] = [vi.fn(), vi.fn()];
    draw(<Page onPick={pick} onDrop={drop} />);
    await user.click(screen.getByRole("combobox"));
    await user.keyboard("{Enter}{Backspace}");
    expect(pick).not.toHaveBeenCalled();
    expect(drop).toHaveBeenCalledWith("city");
  });
});

describe("filters", () => {
  test("a chip toggles, one that would leave nothing can't be pressed, and the chosen one is never hidden", () => {
    const change = vi.fn();
    const options = ["Legal", "Design", "Fit-out", "Launch"].map((label, i) => ({ value: label, label, count: 3 - i }));
    draw(<FilterChips label="Stage" options={options} value="Launch" onChange={change} most={2} />);
    const group = within(screen.getByRole("group", { name: "Stage" }));
    fireEvent.click(group.getByRole("button", { name: "Launch 0" }));
    expect(change).toHaveBeenLastCalledWith(undefined);
    fireEvent.click(group.getByRole("button", { name: "Legal 3" }));
    expect(change).toHaveBeenLastCalledWith("Legal");
    expect(group.queryByRole("button", { name: "Fit-out 1" })).toBeNull();
    fireEvent.click(group.getByRole("button", { name: "2 more" }));
    expect(group.getByRole("button", { name: "Fit-out 1" })).toBeTruthy();
  });

  test("a range's ends never cross, and the whole range is no filter", () => {
    const change = vi.fn();
    draw(<RangeFilter label="Rent" min={0} max={100} step={10} value={[20, 60]} values={[5, 30, 95]} format={(n) => `₹${n}`} onChange={change} />);
    const low = screen.getByRole("slider", { name: "Lowest rent" });
    expect(low.getAttribute("aria-valuetext")).toBe("₹20");
    fireEvent.change(low, { target: { value: "90" } });
    expect(change).toHaveBeenLastCalledWith([50, 60]);
    fireEvent.change(low, { target: { value: "0" } });
    expect(change).toHaveBeenLastCalledWith([0, 60]);
    draw(<RangeFilter label="Score" min={0} max={100} step={10} value={[20, 100]} values={[]} format={String} onChange={change} />);
    fireEvent.change(screen.getByRole("slider", { name: "Lowest score" }), { target: { value: "0" } });
    expect(change).toHaveBeenLastCalledWith(undefined);
  });
});

test("a background is decoration: hidden from assistive tech, and it takes no clicks", () => {
  for (const kind of BACKDROPS) {
    const { container, unmount } = draw(<Ground on="bold"><Backdrop kind={kind} /></Ground>);
    expect(container.querySelector(".zk-back")?.getAttribute("aria-hidden"), kind).toBe("true");
    unmount();
  }
  expect(css).toMatch(/\.zk-back \{[^}]*pointer-events: none/);
});

describe("backgrounds that move", () => {
  const [W, H, CELL] = [460, 230, 46];
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("IntersectionObserver", class { constructor(private readonly told: (e: { isIntersecting: boolean }[]) => void) {} observe() { this.told([{ isIntersecting: true }]); } unobserve() {} disconnect() {} });
    vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(W);
    vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(H);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });
  const squares = (root: Element) => [...root.querySelectorAll<HTMLElement>(".zk-square")];
  const inside = (all: HTMLElement[]) => all.every((s) => parseFloat(s.style.left) >= 0 && parseFloat(s.style.left) < W && parseFloat(s.style.top) >= 0 && parseFloat(s.style.top) < H);

  test("the animated grid lights squares inside its own area, each somewhere else the next time", () => {
    const { container } = draw(<Ground on="bold"><Backdrop kind="animated_grid" /></Ground>);
    const before = squares(container).map((s) => `${s.style.left} ${s.style.top}`);
    expect(before.length).toBeGreaterThanOrEqual(5);
    expect(inside(squares(container))).toBe(true);
    for (let round = 0; round < 4; round++) for (const s of squares(container)) fireEvent(s, new Event("webkitAnimationIteration", { bubbles: true })); // the name React listens for in jsdom
    expect(inside(squares(container))).toBe(true);
    expect(squares(container).map((s) => `${s.style.left} ${s.style.top}`)).not.toEqual(before);
  });

  test("the interactive grid wanders by itself, follows the pointer, and rests when told to be still", () => {
    const { container, rerender } = draw(<Ground on="bold"><Backdrop kind="interactive_grid" /></Ground>);
    act(() => void vi.advanceTimersByTime(3000));
    expect(squares(container).length).toBeGreaterThan(3);
    expect(inside(squares(container))).toBe(true);
    const ground = container.querySelector(".zk-ground") as Element;
    fireEvent(ground, new MouseEvent("pointermove", { bubbles: true, clientX: 3 * CELL + 5, clientY: 2 * CELL + 5 }));
    expect(squares(container).at(-1)?.style).toMatchObject({ left: `${3 * CELL}px`, top: `${2 * CELL}px` });
    rerender(<MantineProvider><Ground on="bold"><Backdrop kind="interactive_grid" speed="still" /></Ground></MantineProvider>);
    act(() => void vi.advanceTimersByTime(3000));
    expect(squares(container)).toHaveLength(0);
  });

  test("more rays where there is more room", () => {
    const { container } = draw(<Ground on="bold"><Backdrop kind="light_rays" size="small" /></Ground>);
    expect(container.querySelectorAll(".zk-ray")).toHaveLength(Math.round(W / 67.5));
  });
});

test("a drawn background takes the new colour when the accent or its ground changes", () => {
  const paint = { clearRect: vi.fn(), fillRect: vi.fn(), scale: vi.fn(), fillStyle: "", globalAlpha: 1 };
  const context = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(paint as unknown as RenderingContext);
  vi.stubGlobal("ResizeObserver", class { constructor(private readonly told: () => void) {} observe() { this.told(); } unobserve() {} disconnect() {} });
  const page = (accent: "teal" | "pink", on: "light" | "bold") => (
    <MantineProvider theme={createZmTheme({ preset: PRESETS.quartz as Preset, accent })}>
      <Ground on={on}><Backdrop kind="flickering_grid" /></Ground>
    </MantineProvider>
  );
  try {
    const { rerender } = render(page("teal", "bold"));
    const reads = () => paint.scale.mock.calls.length;
    const before = reads();
    expect(before).toBeGreaterThan(0);
    rerender(page("pink", "bold"));
    const after = reads();
    expect(after).toBeGreaterThan(before);
    rerender(page("pink", "light"));
    expect(reads()).toBeGreaterThan(after);
  } finally {
    context.mockRestore();
    vi.unstubAllGlobals();
  }
});

test("nothing moves for someone who asked for less motion", () => {
  const less = css.slice(css.indexOf("@media (prefers-reduced-motion: reduce)"));
  for (const part of [".zk-beam", ".zk-drop", ".zk-back i", ".zk-menu", ".zk-btn-done"]) expect(less, part).toContain(part);
  // every time in the kit comes from the motion tokens, so the look's `none` level stops it too
  for (const [, rule] of css.matchAll(/transition:([^;]+);/g)) expect(rule).toContain("--zm-dur");
});

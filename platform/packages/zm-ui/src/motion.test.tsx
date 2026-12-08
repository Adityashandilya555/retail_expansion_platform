// The motion system (S3-37): tokens from theme.ts, the level, reduced motion, Num's count-up,
// page cross-fades, skeletons and new-row flashes. jsdom draws no CSS, so motion.css is read as text.
import { act, render, screen, waitFor, within } from "@testing-library/react";
import { startTransition, useState } from "react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { AppFrame } from "./AppFrame";
import { DataTable } from "./DataTable";
import motionCss from "./motion.css?raw";
import { MotionScope, useViewTransition } from "./motion";
import { Num } from "./Num";
import { sampleNav } from "./samples";
import { renderWithZm } from "./test";
import { MOTION_LEVELS, motionCssVariables, type MotionLevel } from "./theme";
import { ZmProvider } from "./ZmProvider";

// the variables ZmProvider (Mantine) writes, not motion.css's own reduced-motion block
const rootVar = (name: string) =>
  [...document.querySelectorAll("style[data-mantine-styles]")]
    .map((s) => s.textContent)
    .join("")
    .match(new RegExp(`${name}: ([^;]+);`))?.[1];

/** `prefers-reduced-motion: reduce` on (true) or off, as the browser would answer matchMedia. */
function reducedMotion(on: boolean) {
  vi.mocked(window.matchMedia).mockImplementation((query: string) => ({
    matches: on && query.includes("prefers-reduced-motion: reduce"),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

/** requestAnimationFrame driven by hand: `step(ms)` advances the clock and runs one frame. */
function manualFrames() {
  let now = 0;
  let queue: FrameRequestCallback[] = [];
  vi.spyOn(performance, "now").mockImplementation(() => now);
  const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
    queue.push(cb);
    return queue.length;
  });
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {
    queue = [];
  });
  const step = (ms: number) =>
    act(() => {
      now += ms;
      const run = queue;
      queue = [];
      for (const cb of run) cb(now);
    });
  return { raf, step };
}

beforeEach(() => reducedMotion(false));
afterEach(() => {
  vi.restoreAllMocks();
  reducedMotion(false);
  Reflect.deleteProperty(document, "startViewTransition");
});

describe("tokens", () => {
  test("subtle (the default) is the spec's values; expressive doubles rise and stagger; none is still", () => {
    expect(MOTION_LEVELS).toEqual(["none", "subtle", "expressive"]);
    expect(motionCssVariables("subtle")).toEqual({
      "--zm-dur-fast": "120ms",
      "--zm-dur": "220ms",
      "--zm-dur-slow": "400ms",
      "--zm-ease": "cubic-bezier(.2,.8,.2,1)",
      "--zm-rise": "8px",
      "--zm-stagger": "40ms",
    });
    expect(motionCssVariables("expressive")).toMatchObject({ "--zm-dur": "220ms", "--zm-rise": "16px", "--zm-stagger": "80ms" });
    expect(motionCssVariables("none")).toMatchObject({
      "--zm-dur-fast": "0ms",
      "--zm-dur": "0ms",
      "--zm-dur-slow": "0ms",
      "--zm-rise": "0px",
      "--zm-stagger": "0ms",
    });
  });

  test.each([
    [undefined, "8px"],
    ["expressive", "16px"],
    ["none", "0px"],
  ] as const)("ZmProvider (motion=%s) sets the tokens on :root", (motion, rise) => {
    render(
      <ZmProvider env="test" motion={motion}>
        <p>page</p>
      </ZmProvider>,
    );
    expect(rootVar("--zm-rise")).toBe(rise);
    expect(rootVar("--zm-ease")).toBe("cubic-bezier(.2,.8,.2,1)");
  });
});

describe("motion.css", () => {
  const reduced = motionCss.slice(motionCss.indexOf("@media (prefers-reduced-motion: reduce)"));

  test("prefers-reduced-motion: reduce zeroes every duration token and stops every animation and transition", () => {
    expect(reduced.length).toBeGreaterThan(0);
    for (const token of ["--zm-dur-fast", "--zm-dur", "--zm-dur-slow", "--zm-stagger"]) {
      expect(reduced).toMatch(new RegExp(`${token}: 0ms !important`));
    }
    // every class that animates or transitions is listed in the reduced block
    const moving = new Set([...motionCss.matchAll(/(\.zm-[a-z-]+)[^{}]*\{[^}]*\b(?:animation|transition):/g)].map((m) => m[1]));
    expect(moving.size).toBeGreaterThan(4);
    for (const cls of moving) expect(reduced, cls).toContain(cls);
    expect(reduced).toMatch(/animation: none !important/);
    expect(reduced).toMatch(/transition: none !important/);
    expect(reduced).toContain("::view-transition");
  });

  test("reduced motion shortens every transition to 0.01ms, not 0, so transitionend still fires", () => {
    // Mantine's Collapse (Accordion, nested NavLink) clears the height it opened to only on
    // transitionend; a 0 s transition never starts, so the panel would stay clipped at that height
    expect(reduced).toMatch(/\*,\s*::before,\s*::after\s*\{\s*transition-duration: 0\.01ms !important;/);
    expect(reduced).not.toMatch(/transition-duration: 0m?s/);
  });

  test("keyframes move only transform and opacity", () => {
    const frames = [...motionCss.matchAll(/@keyframes [\w-]+ \{([\s\S]*?)\n\}/g)].map((m) => m[1] ?? "");
    expect(frames.length).toBeGreaterThan(2);
    const props = new Set(frames.flatMap((body) => [...body.matchAll(/([a-z-]+):/g)].map((m) => m[1])));
    expect([...props].sort()).toEqual(["opacity", "transform"]);
  });
});

describe("Num", () => {
  test("its text is the final value from the first render while the digits count up", () => {
    const { step } = manualFrames();
    renderWithZm(<Num value={36} animate />);
    const num = document.querySelector("[data-num]") as HTMLElement;
    expect(num.textContent).toBe("36");
    expect(num.dataset.count).toBe("0"); // drawn, not read: the text never changes
    step(100);
    const mid = Number(num.dataset.count);
    expect(mid).toBeGreaterThan(0);
    expect(mid).toBeLessThan(36);
    expect(num.textContent).toBe("36");
    step(400);
    expect(num.dataset.count).toBeUndefined();
    expect(num.textContent).toBe("36");
  });

  test("a new value counts from the old one; the same value doesn't animate again", () => {
    const { raf, step } = manualFrames();
    const { rerender } = renderWithZm(<Num value={10} animate />);
    step(500);
    const num = () => document.querySelector("[data-num]") as HTMLElement;
    rerender(<Num value={20} animate />);
    expect(num().textContent).toBe("20");
    expect(num().dataset.count).toBe("10");
    step(500);
    const calls = raf.mock.calls.length;
    rerender(<Num value={20} animate />);
    expect(raf.mock.calls.length).toBe(calls);
    expect(num().dataset.count).toBeUndefined();
  });

  test.each([
    ["prefers-reduced-motion", "subtle", true],
    ["the none level", "none", false],
  ] as const)("doesn't count with %s", (_, level: MotionLevel, reduce) => {
    reducedMotion(reduce);
    const { raf } = manualFrames();
    renderWithZm(
      <MotionScope level={level}>
        <Num value={36} animate />
      </MotionScope>,
    );
    const num = document.querySelector("[data-num]") as HTMLElement;
    expect(num.textContent).toBe("36");
    expect(num.dataset.count).toBeUndefined();
    expect(raf).not.toHaveBeenCalled();
  });

  test("without `animate`, or with no value, nothing counts", () => {
    const { raf } = manualFrames();
    renderWithZm(
      <>
        <Num value={36} />
        <Num value={null} animate />
      </>,
    );
    expect([...document.querySelectorAll("[data-num]")].map((n) => n.textContent)).toEqual(["36", "—"]);
    expect(raf).not.toHaveBeenCalled();
  });
});

describe("page cross-fade", () => {
  function stubViewTransitions() {
    const start = vi.fn((update: () => void) => {
      update();
      return { ready: Promise.resolve(), finished: Promise.resolve(), updateCallbackDone: Promise.resolve() };
    });
    Object.defineProperty(document, "startViewTransition", { configurable: true, value: start });
    return start;
  }

  function Go({ onGo }: { onGo: () => void }) {
    const transition = useViewTransition();
    return <button onClick={() => transition(onGo)}>Go</button>;
  }

  test("with View Transitions, the update runs inside one", async () => {
    const start = stubViewTransitions();
    const onGo = vi.fn();
    renderWithZm(<Go onGo={onGo} />);
    await userEvent.setup().click(screen.getByRole("button", { name: "Go" }));
    expect(start).toHaveBeenCalledTimes(1);
    expect(onGo).toHaveBeenCalledTimes(1);
  });

  test("without them, or with reduced motion, the update just runs", async () => {
    const onGo = vi.fn();
    const user = userEvent.setup();
    const { unmount } = renderWithZm(<Go onGo={onGo} />);
    await user.click(screen.getByRole("button", { name: "Go" }));
    expect(onGo).toHaveBeenCalledTimes(1);
    unmount();

    reducedMotion(true);
    const start = stubViewTransitions();
    renderWithZm(<Go onGo={onGo} />);
    await user.click(screen.getByRole("button", { name: "Go" }));
    expect(onGo).toHaveBeenCalledTimes(2);
    expect(start).not.toHaveBeenCalled();
  });

  /** Like the browser: snapshots the old page, runs the update, and snapshots the new page when the
   * update's promise settles. Returns what each snapshot showed. */
  function snapshottingViewTransitions(read: () => string) {
    const shots: { old: string; new?: string }[] = [];
    const start = vi.fn((update: () => unknown) => {
      const shot: { old: string; new?: string } = { old: read() };
      shots.push(shot);
      // the browser runs the update a frame later, outside the click (and outside React's act())
      const updateCallbackDone = new Promise((resolve) => setTimeout(resolve, 0))
        .then(() => update())
        .then(() => {
          shot.new = read();
        });
      return { ready: updateCallbackDone, finished: updateCallbackDone, updateCallbackDone };
    });
    Object.defineProperty(document, "startViewTransition", { configurable: true, value: start });
    return { shots, start };
  }

  // react-router 8 renders every navigation in React.startTransition (unless useTransitions={false}),
  // which flushSync doesn't flush: the "new" snapshot must still show the new page
  function Pages() {
    const [page, setPage] = useState("A");
    const goTo = (next: string) => startTransition(() => setPage(next));
    return (
      <main>
        <Go onGo={() => goTo("A")} />
        <h1>{page} page</h1>
        {page === "A" && <PageA goTo={goTo} />}
      </main>
    );
  }
  function PageA({ goTo }: { goTo: (page: string) => void }) {
    const transition = useViewTransition();
    return <button onClick={() => transition(() => goTo("B"))}>Open B</button>;
  }

  test("the new snapshot shows the new page, even when the navigation renders in a transition", async () => {
    const { shots } = snapshottingViewTransitions(() => screen.getByRole("heading").textContent ?? "");
    const user = userEvent.setup();
    renderWithZm(<Pages />);
    // PageA, which started the transition, unmounts with the old page
    await user.click(screen.getByRole("button", { name: "Open B" }));
    await waitFor(() => expect(shots[0]?.new).toBeDefined());
    expect(shots[0]).toEqual({ old: "A page", new: "B page" });
    // Go, outside the pages, stays mounted across the change back
    await user.click(screen.getByRole("button", { name: "Go" }));
    await waitFor(() => expect(shots[1]?.new).toBeDefined());
    expect(shots[1]).toEqual({ old: "B page", new: "A page" });
  });

  test("AppFrame's nav links and DataTable's row clicks cross-fade", async () => {
    const start = stubViewTransitions();
    const onNavigate = vi.fn();
    const onRowClick = vi.fn();
    const user = userEvent.setup();
    renderWithZm(
      <AppFrame clientName="Matrix" nav={sampleNav} onNavigate={onNavigate}>
        <DataTable caption="Sites" columns={[{ key: "code", header: "Code" }]} rows={[{ code: "MX-0001" }]} rowKey={(r) => r.code} onRowClick={onRowClick} />
      </AppFrame>,
    );
    await user.click(screen.getByRole("button", { name: /Sites/ }));
    expect(onNavigate).toHaveBeenCalledWith("sites");
    await user.click(screen.getByText("MX-0001"));
    expect(onRowClick).toHaveBeenCalledWith({ code: "MX-0001" });
    expect(start).toHaveBeenCalledTimes(2);
  });
});

describe("DataTable", () => {
  type Row = { code: string };
  const table = (rows: Row[], loading = false) => (
    <DataTable caption="Sites" columns={[{ key: "code", header: "Code" }]} rows={rows} rowKey={(r) => r.code} loading={loading} />
  );
  const flashing = () => [...document.querySelectorAll("tr[data-flash]")].map((tr) => tr.textContent);

  test("loading draws skeleton rows shaped like the table, announced once", () => {
    renderWithZm(table([], true));
    expect(screen.getByRole("status").textContent).toBe("Loading…");
    expect(within(screen.getByRole("table")).getAllByRole("row").length).toBeGreaterThan(2);
    expect(document.querySelectorAll(".zm-skeleton").length).toBeGreaterThan(2);
  });

  test("rows that arrive with a refetch flash once; the first load and rows already there don't", () => {
    const { rerender } = renderWithZm(table([], true));
    rerender(table([{ code: "MX-0001" }]));
    expect(flashing()).toEqual([]);
    rerender(table([{ code: "MX-0002" }, { code: "MX-0001" }]));
    expect(flashing()).toEqual(["MX-0002"]);
    rerender(table([{ code: "MX-0002" }]));
    expect(flashing()).toEqual([]);
  });

  test("rows a search or filter hid and then shows again don't flash; only keys never shown do", () => {
    const all = [{ code: "MX-0001" }, { code: "MX-0002" }, { code: "MX-0003" }];
    const { rerender } = renderWithZm(table(all));
    // narrow (a case_table search), then clear it
    rerender(table([{ code: "MX-0002" }]));
    expect(flashing()).toEqual([]);
    rerender(table(all));
    expect(flashing()).toEqual([]);
    // a refetch through the narrowed view still flashes what it brought
    rerender(table([{ code: "MX-0001" }]));
    rerender(table([...all, { code: "MX-0004" }]));
    expect(flashing()).toEqual(["MX-0004"]);
  });
});

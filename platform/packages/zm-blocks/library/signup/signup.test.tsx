import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { fireEvent, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, test, vi } from "vitest";
import { SignUpPage } from "./SignUpPage";

const some = (n: number, what: string) => Array.from({ length: n }, (_, i) => ({ name: `${what} ${i}`, logo: `${what}-${i}.webp` }));
const [BRANDS, TECHNOLOGIES] = [some(2, "brand"), some(12, "tech")];
const page = (over = {}) => {
  const told = { onSignUp: vi.fn(), onSignIn: vi.fn() };
  const { container } = renderWithZm(<SignUpPage brands={BRANDS} technologies={TECHNOLOGIES} {...told} {...over} />);
  return { ...told, container };
};

describe("the sign-up page", () => {
  test("asks for an email and a password only, and hands them over once both are filled in", async () => {
    const { onSignUp, onSignIn, container } = page();
    const user = userEvent.setup();
    expect([...container.querySelectorAll("input")].map((i) => i.labels?.[0]?.textContent)).toEqual(["Work email", "Password"]);
    await user.type(screen.getByLabelText("Work email"), "sample@example.com");
    await user.click(screen.getByRole("button", { name: "Sign up" }));
    expect(onSignUp).not.toHaveBeenCalled();
    // the browser refuses a shorter one; jsdom doesn't
    expect(screen.getByLabelText("Password").getAttribute("minlength")).toBe("12");
    await user.type(screen.getByLabelText("Password"), "twelve-chars");
    await user.click(screen.getByRole("button", { name: "Sign up" }));
    expect(onSignUp).toHaveBeenCalledExactlyOnceWith({ email: "sample@example.com", password: "twelve-chars" });
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(onSignIn).toHaveBeenCalledOnce();
  });

  test("reads out each brand once, however often its logo goes round; with nothing to show, no hill and no orbit", async () => {
    const { container } = page();
    expect(screen.getAllByRole("img").map((i) => i.getAttribute("aria-label"))).toEqual(["Retail Expansion"]);
    expect(container.querySelector(".su-brands p")?.textContent).toBe("Brands we work with: brand 0, brand 1");
    await expectNoAxeViolations(container);
    expect(page({ brands: [], technologies: [] }).container.querySelector(".su-brands, .su-ring")).toBeNull();
  });

  test.each([1, 3, 17, 40])("%s brands: each one comes over the hill in its turn", (n) => {
    const { container } = page({ brands: some(n, "brand") });
    const badges = [...container.querySelectorAll(".su-brands li")];
    const shown = (at: number) => badges[at]?.querySelector("img")?.getAttribute("src");
    // the wheel turns, so the badge at the top is followed by the last one, then the one before it
    const over = [shown(0)];
    for (let turn = 1; over.length < 60; turn++) {
      const at = (badges.length - (turn % badges.length)) % badges.length;
      // half a round before it is at the top, a badge passed the bottom; the first half round has none that did
      if (turn > badges.length / 2) fireEvent(badges[at] as Element, new Event("webkitAnimationIteration", { bubbles: true })); // the name React listens for in jsdom
      over.push(shown(at));
    }
    expect(over).toEqual(over.map((_, i) => `brand-${i % n}.webp`));
  });

  test.each([[12, 8, 4], [1, 1, 0], [5, 4, 1], [24, 16, 8]])("%s technologies: %s on the outer ring and %s on the inner", (n, outer, inner) => {
    const { container } = page({ technologies: some(n, "tech") });
    expect([...container.querySelectorAll(".su-ring")].map((r) => r.querySelectorAll(".su-stop").length)).toEqual([outer, inner]);
  });

  test("lights the technology pointed at", async () => {
    const { container } = page();
    const stops = [...container.querySelectorAll(".su-stop")];
    await userEvent.hover(stops[8]?.querySelector(".su-tile") as HTMLElement);
    expect(container.querySelector(".su-stop[data-active]")?.textContent).toBe("tech 8");
  });
});

describe("the ribbons", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });
  test.each([[false, "keep moving"], [true, "are one picture for someone who asked for less motion"]])("reduced motion %s: they %s", (less) => {
    const clear = { addColorStop: vi.fn() };
    const paint = { clearRect: vi.fn(), setTransform: vi.fn(), stroke: vi.fn(), fillRect: vi.fn(), createRadialGradient: () => clear };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(paint as unknown as RenderingContext);
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({ matches: less && query.includes("reduced-motion"), media: query, addEventListener: () => {}, removeEventListener: () => {}, addListener: () => {}, removeListener: () => {} }) as unknown as MediaQueryList);
    vi.stubGlobal("Path2D", class { moveTo() {} lineTo() {} });
    vi.stubGlobal("ResizeObserver", class { constructor(private readonly told: () => void) {} observe(el: Element) { if (el instanceof HTMLCanvasElement) this.told(); } unobserve() {} disconnect() {} });
    const next = vi.spyOn(window, "requestAnimationFrame").mockReturnValue(1);
    const { container } = page();
    expect(paint.stroke).toHaveBeenCalledTimes(120); // four ribbons of fifteen lines, behind and in front
    expect(next.mock.calls.length > 0).toBe(!less);
    expect(container.querySelector(".su")?.hasAttribute("data-still")).toBe(less);
  });
});

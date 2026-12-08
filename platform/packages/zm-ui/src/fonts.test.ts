// S3-38: ₹ never comes from a system font, and only the picked look's display font loads.
import { DEFAULT_THEME, mergeMantineTheme } from "@mantine/core";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { DISPLAY_FONTS, MONO_FONT_STACK, TEXT_FONT_STACK, displayFontStack, loadDisplayFont } from "./fonts";
import { PRESETS, createZmTheme } from "./theme";

// Each lazily loaded Fontsource package, replaced by one that records that it was loaded.
const loaded = vi.hoisted(() => [] as string[]);
vi.mock("@fontsource-variable/fraunces", () => (loaded.push("fraunces"), {}));
vi.mock("@fontsource-variable/playfair-display", () => (loaded.push("playfair-display"), {}));
vi.mock("@fontsource-variable/space-grotesk", () => (loaded.push("space-grotesk"), {}));
vi.mock("@fontsource-variable/figtree", () => (loaded.push("figtree"), {}));
vi.mock("@fontsource-variable/manrope", () => (loaded.push("manrope"), {}));
vi.mock("@fontsource/dm-serif-display", () => (loaded.push("dm-serif-display"), {}));
vi.mock("@fontsource/instrument-serif", () => {
  loaded.push("instrument-serif");
  throw new Error("offline");
});

/** The families in a CSS font stack, in order. */
const families = (stack: string) => stack.split(",").map((f) => f.trim());
const GENERIC = ["serif", "sans-serif", "monospace", "system-ui", "ui-monospace"];

describe("every stack draws ₹ from its own font or Inter, never a system font", () => {
  const stacks = {
    text: TEXT_FONT_STACK,
    monospace: MONO_FONT_STACK,
    ...Object.fromEntries(Object.keys(DISPLAY_FONTS).map((key) => [key, displayFontStack(key)])),
  };

  test.each(Object.entries(stacks))("%s: 'Inter Variable' comes before the generic family", (_, stack) => {
    const list = families(stack);
    const inter = list.indexOf("'Inter Variable'");
    const generic = list.findIndex((f) => GENERIC.includes(f));
    expect(inter).toBeGreaterThanOrEqual(0);
    expect(generic).toBeGreaterThan(inter);
  });

  test("the number font (Num) is JetBrains Mono, then Inter for ₹", () => {
    expect(families(MONO_FONT_STACK).slice(0, 2)).toEqual(["'JetBrains Mono Variable'", "'Inter Variable'"]);
  });

  test.each(Object.values(PRESETS))("$key: its headings, text and numbers use those stacks", (preset) => {
    const theme = mergeMantineTheme(DEFAULT_THEME, createZmTheme({ preset, accent: preset.defaultAccent }));
    expect(theme.headings.fontFamily).toBe(displayFontStack(preset.overrides.displayFont));
    expect(theme.fontFamily).toBe(TEXT_FONT_STACK);
    expect(theme.fontFamilyMonospace).toBe(MONO_FONT_STACK);
  });

  test("an unknown font key (a newer release's) draws in the default display font", () => {
    expect(displayFontStack("geist")).toBe(displayFontStack("plus-jakarta-sans"));
    expect(displayFontStack(undefined)).toBe("'Plus Jakarta Sans Variable', 'Inter Variable', system-ui, sans-serif");
    expect(displayFontStack("fraunces")).toBe("'Fraunces Variable', 'Inter Variable', serif");
  });
});

describe("display fonts load lazily, one look at a time", () => {
  beforeEach(() => {
    loaded.length = 0;
  });

  test("espresso loads Fraunces' package and no other display font", async () => {
    await loadDisplayFont(PRESETS.espresso?.overrides.displayFont);
    expect(loaded).toEqual(["fraunces"]);
    await loadDisplayFont("fraunces"); // once only
    expect(loaded).toEqual(["fraunces"]);
  });

  test("fonts loaded with the app (Plus Jakarta Sans, Inter) need nothing more", async () => {
    await loadDisplayFont("plus-jakarta-sans");
    await loadDisplayFont("inter");
    await loadDisplayFont(undefined);
    expect(loaded).toEqual([]);
  });

  test("each lazy font is its own package", async () => {
    for (const key of ["playfair-display", "space-grotesk", "figtree", "manrope", "dm-serif-display"]) await loadDisplayFont(key);
    expect(loaded).toEqual(["playfair-display", "space-grotesk", "figtree", "manrope", "dm-serif-display"]);
  });

  test("a font that fails to load warns and leaves the stack's fallback", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    await expect(loadDisplayFont("instrument-serif")).resolves.toBeUndefined();
    expect(loaded).toEqual(["instrument-serif"]);
    expect(warn).toHaveBeenCalledOnce();
    warn.mockRestore();
  });
});

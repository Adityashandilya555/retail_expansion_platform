import { expect, test } from "vitest";

// Every package source file as text (Vite's raw glob). Colours live only in theme.ts.
const sources = import.meta.glob<string>("../../*/{src,layouts,blocks,kpis,library}/**/*.{ts,tsx,css}", { query: "?raw", import: "default", eager: true });
const COLOUR = /#[0-9a-fA-F]{3,8}\b|\brgba?\(/;

test("no hex or rgb colours in packages/*/src (TS and CSS) outside theme.ts", () => {
  expect(Object.keys(sources).length).toBeGreaterThan(5);
  // the stylesheets too (looks.css, focus.css, a block's CSS): a colour there would dodge the theme.
  // Read as text, not blanked (vitest.config.ts's css.include), or the check would pass on nothing.
  const stylesheets = Object.entries(sources).filter(([path]) => path.endsWith(".css"));
  expect(stylesheets.length).toBeGreaterThanOrEqual(3);
  for (const [path, text] of stylesheets) expect(text.trim(), path).not.toBe("");
  const offenders = Object.entries(sources)
    .filter(([path]) => !path.endsWith("/theme.ts") && !path.endsWith("/no-hex.test.ts"))
    .flatMap(([path, text]) =>
      text.split("\n").flatMap((line, i) => (COLOUR.test(line) ? [`${path}:${i + 1}: ${line.trim()}`] : [])),
    );
  expect(offenders).toEqual([]);
});

// #20 acceptance, run after `pnpm --filter @zm/web build` (CI `web` job): the production build
// leaves out /dev/ui, loads no Google Fonts, keeps the initial JS within 320 kB gzip and all of its
// JS, lazy chunks included, within 710 kB gzip (December 2026: initial 281, flow_map's React Flow 59 (#53),
// Sentry 30 (#60); about 50 kB to spare, as when the budget was set). S3-40 raised the total from 420 kB for
// trend_chart's @mantine/charts + recharts 3 (about 130 kB, the issue's chosen chart library): lazy, so only a
// page that places a chart loads it. S3-46 then raised the initial budget from 300 kB
// (Adi, 2026-12-09): S3-39/S3-40 left 1.4 kB, and the case header's Mark received took 300.8 kB. The total went
// from 600 kB to 605 kB (Adi, 2026-12-16): the import wizard (#356, #357) and its review fixes took it to 600.6 kB,
// and to 615 kB (Adi, 2026-12-22): #508 took it to 605.3 kB, and the Archive page (#555) and Junk (#556) follow.
// Both went up again (Adi, 2026-12-25), to 315 kB and 625 kB: #458 took them to 309.5 and 615.0 kB, #558 to 615.3 kB in total,
// and more open PRs each add a little.
// The total then went to 700 kB (Adi, 2026-12-26) for the design library (@zm/blocks/kpis and @zm/blocks/library): with both
// reached by lazy imports it measured 663.0 kB, 46.5 more, so every page keeps loading them lazily and the initial budget stays.
// Both went up (Adi, 2027-01-03), to 320 kB and 710 kB: main measured 315.5 and 700.8 kB, and #747 315.8 and 701.1 kB.
import { readFileSync, readdirSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

const dist = join(dirname(fileURLToPath(import.meta.url)), "..", "dist");
const BUDGET_GZIP = 320 * 1024;
const TOTAL_BUDGET_GZIP = 710 * 1024;
const kB = (bytes) => `${(bytes / 1024).toFixed(1)} kB`;

const walk = (dir) =>
  readdirSync(dir, { withFileTypes: true }).flatMap((d) =>
    d.isDirectory() ? walk(join(dir, d.name)) : [join(dir, d.name)],
  );
const files = walk(dist).filter((f) => /\.(js|css|html)$/.test(f));
const problems = [];
if (files.length === 0) problems.push(`no build output in ${dist}`);

// initial = what index.html loads up front (its module scripts and modulepreloads); a chunk only a lazy import
// reaches (e.g. flow_map's @xyflow/react, #53) loads when a page places it, so it isn't part of the budget
let initial = new Set();
try {
  const html = readFileSync(join(dist, "index.html"), "utf8");
  for (const m of html.matchAll(/<(?:script[^>]*\ssrc|link[^>]*rel="modulepreload"[^>]*\shref)="\/?([^"]+\.js)"/g)) initial.add(join(dist, m[1]));
} catch {
  initial = new Set(files.filter((f) => f.endsWith(".js"))); // no index.html: count everything
}
let jsGzip = 0;
let lazyGzip = 0;
for (const file of files) {
  const bytes = readFileSync(file);
  const text = bytes.toString("utf8");
  const name = relative(dist, file);
  if (text.includes("Every @zm/ui extra") || /DevUi/.test(text)) problems.push(`${name}: contains the /dev/ui preview`);
  if (text.includes("/dev/layouts") || /DevLayouts/.test(text)) problems.push(`${name}: contains the /dev/layouts preview`);
  if (text.includes("/dev/kpis") || /DevKpis/.test(text)) problems.push(`${name}: contains the /dev/kpis preview`);
  if (text.includes("/dev/library") || /DevLibrary/.test(text)) problems.push(`${name}: contains the /dev/library preview`);
  if (text.includes("/dev/spotlight") || /DevSpotlight/.test(text)) problems.push(`${name}: contains the /dev/spotlight preview`);
  if (text.includes("fonts.googleapis.com")) problems.push(`${name}: references fonts.googleapis.com`);
  // S3-40: the chart library loads only with trend_chart (a page without one never requests it)
  if (initial.has(file) && text.includes("recharts-wrapper")) problems.push(`${name}: the initial JS contains recharts`);
  if (file.endsWith(".js")) {
    const gzip = gzipSync(bytes).length;
    if (initial.has(file)) jsGzip += gzip;
    else lazyGzip += gzip;
  }
}
if (initial.size === 0) problems.push("index.html loads no JS: can't measure the initial JS");
// never pass by counting nothing: every script index.html names must be a built file (a `base` or asset layout
// change would otherwise leave them all unmatched)
for (const file of initial) if (!files.includes(file)) problems.push(`index.html loads ${relative(dist, file)}, which isn't in the build`);
if (initial.size > 0 && jsGzip === 0) problems.push("the initial JS measured 0 bytes");
if (jsGzip > BUDGET_GZIP) problems.push(`initial JS is ${kB(jsGzip)} gzip (budget 320 kB)`);
const totalGzip = jsGzip + lazyGzip;
if (totalGzip > TOTAL_BUDGET_GZIP) problems.push(`all JS is ${kB(totalGzip)} gzip (budget 710 kB)`);

if (problems.length) {
  for (const p of problems) console.error(`check-build: ${p}`);
  process.exit(1);
}
console.log(
  `check-build: ok (no /dev/ui, /dev/layouts, /dev/kpis, /dev/library or /dev/spotlight, no Google Fonts, initial JS ${kB(jsGzip)}, lazy chunks ${kB(lazyGzip)}, all JS ${kB(totalGzip)} gzip)`,
);

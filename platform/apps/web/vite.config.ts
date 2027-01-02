import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

/** A manifest's `description` is for the agent, which reads it in catalogue.json; the shell never shows it, so the
 * build leaves it out of the bundle (issue 463). */
const withoutDescriptions = {
  name: "zm-manifests",
  apply: "build" as const,
  enforce: "pre" as const,
  transform(code: string, id: string) {
    if (!/zm-blocks\/(blocks|layouts)\/\w+\/manifest(\.v\d+)?\.json$/.test(id)) return;
    return { code: JSON.stringify({ ...JSON.parse(code), description: "" }), map: null };
  },
};

/** Mantine's charts bring the bar to zoom in on a part of one (`withBrush`), which none of ours has. */
const withoutBrush = {
  name: "zm-no-chart-brush",
  apply: "build" as const,
  enforce: "pre" as const,
  load: (id: string) => (id.endsWith("/@mantine/charts/esm/ChartBrush/ChartBrush.mjs") ? "export const ChartBrush = () => null;" : null),
};

// tests render @zm/forms' ZmForm itself, not its lazy wrapper (S3-55): a form shows at once, so tests that open one
// don't wait on a dynamic import under a busy run
export default defineConfig({
  plugins: [react(), withoutDescriptions, withoutBrush],
  // Sentry's own switches: we send errors only, so its debug log and its tracing stay out of the build
  define: { __SENTRY_DEBUG__: false, __SENTRY_TRACING__: false },
  server: { port: 5173 },
  test: { alias: [{ find: /^\.\/LazyZmForm$/, replacement: fileURLToPath(new URL("../../packages/zm-forms/src/ZmForm.tsx", import.meta.url)) }], environment: "jsdom", setupFiles: ["../../packages/zm-ui/src/test/setup.ts"] },
});

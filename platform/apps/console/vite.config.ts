import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// tests render @zm/forms' ZmForm itself, not its lazy wrapper (S3-55): a form shows at once, so tests that open one
// don't wait on a dynamic import under a busy run. The App tests render the whole console (Publish dialog, axe), which
// takes about 5.5 s on a CI runner: 15 s keeps them off the default 5 s edge (S3-40).
export default defineConfig({
  plugins: [react()],
  server: { port: 5174 },
  test: { alias: [{ find: /^\.\/LazyZmForm$/, replacement: fileURLToPath(new URL("../../packages/zm-forms/src/ZmForm.tsx", import.meta.url)) }], environment: "jsdom", testTimeout: 15_000, setupFiles: ["../../packages/zm-ui/src/test/setup.ts"] },
});

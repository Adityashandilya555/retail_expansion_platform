import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// tests render @zm/forms' ZmForm itself, not its lazy wrapper (S3-55): a form shows at once, so tests that open one
// don't wait on a dynamic import under a busy run. Its whole-app tests take 3-4 s alone: 15 s, as zm-blocks and zm-forms
export default defineConfig({
  plugins: [react()],
  server: { port: 5174 },
  test: { testTimeout: 15_000, alias: [{ find: /^\.\/LazyZmForm$/, replacement: fileURLToPath(new URL("../../packages/zm-forms/src/ZmForm.tsx", import.meta.url)) }], environment: "jsdom", setupFiles: ["../../packages/zm-ui/src/test/setup.ts"] },
});

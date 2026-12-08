import react from "@vitejs/plugin-react";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// tests render @zm/forms' ZmForm itself, not its lazy wrapper (S3-55): a form shows at once, so tests that open one
// don't wait on a dynamic import; and a test that fills a form has 15 s on a busy run
export default defineConfig({
  plugins: [react()],
  test: { testTimeout: 15_000, alias: [{ find: /^\.\/LazyZmForm$/, replacement: fileURLToPath(new URL("../zm-forms/src/ZmForm.tsx", import.meta.url)) }], environment: "jsdom", setupFiles: ["@zm/ui/test-setup"] },
});

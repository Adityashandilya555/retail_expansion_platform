import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// a test that fills a form (date pickers, selects) has 15 s on a busy run (S3-55)
export default defineConfig({
  plugins: [react()],
  test: { testTimeout: 15_000, environment: "jsdom", setupFiles: ["@zm/ui/test-setup"] },
});

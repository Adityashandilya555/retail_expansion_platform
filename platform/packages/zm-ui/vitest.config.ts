import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  // our own stylesheets are read as text by theme.test.ts (focus.css), motion.test.tsx (motion.css) and no-hex.test.ts (every one);
  // vitest blanks CSS otherwise. Mantine's and Fontsource's stay blank.
  test: { environment: "jsdom", setupFiles: ["./src/test/setup.ts"], css: { include: [/\/packages\/zm-[\w-]+\/(?:src|layouts|blocks|kpis|library)\/[^?]*\.css(?:\?|$)/] } },
});

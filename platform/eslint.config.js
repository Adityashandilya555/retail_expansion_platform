import js from "@eslint/js";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["**/dist/**", "e2e/test-results/**", "e2e/playwright-report/**", "e2e/design-report/**", "**/coverage/**", "**/node_modules/**", ".venv/**", "prototype/**"] },
  js.configs.recommended,
  ...tseslint.configs.strict,
  {
    files: ["**/*.{ts,tsx}"],
    languageOptions: { globals: globals.browser },
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "@typescript-eslint/no-explicit-any": "error",
    },
  },
  {
    // Node build/check scripts (e.g. apps/web/scripts/check-build.mjs).
    files: ["**/scripts/**/*.mjs"],
    languageOptions: { globals: globals.node },
  },
  {
    // the browser end-to-end suite (#57) runs in Node; react-hooks reads Playwright's `use` as React's
    files: ["e2e/**/*.ts"],
    languageOptions: { globals: globals.node },
    rules: { "react-hooks/rules-of-hooks": "off" },
  },
);

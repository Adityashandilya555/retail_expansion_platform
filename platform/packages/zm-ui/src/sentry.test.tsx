// #60: when the lazy Sentry chunk can't load (offline, a newer deploy), reporting just stays off.
import { render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";

vi.mock("@sentry/react", () => {
  throw new Error("Failed to fetch dynamically imported module");
});

test("a Sentry chunk that fails to load leaves the app and its error boundary working", async () => {
  const { ErrorBoundary, setSentryTag, startSentry } = await import("./sentry");
  await expect(startSentry("https://public@o0.ingest.sentry.io/1")).resolves.toBeUndefined();
  setSentryTag("client", "pilot");
  vi.spyOn(console, "error").mockImplementation(() => {});
  function Boom(): never {
    throw new Error("render failed");
  }

  render(
    <ErrorBoundary>
      <Boom />
    </ErrorBoundary>,
  );

  expect(screen.getByRole("alert").textContent).toContain("Something went wrong");
});

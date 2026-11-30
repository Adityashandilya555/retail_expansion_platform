// #60: Sentry is off without a DSN, and an error caught on `/preview#<token>` (#42) reaches Sentry
// without the token: not in the event's URL, not in its navigation breadcrumbs.
import { render, screen } from "@testing-library/react";
import { ErrorBoundary, scrubHash, startSentry } from "@zm/ui/sentry";
import { expect, test, vi } from "vitest";

type ErrorEvent = Parameters<typeof scrubHash>[0];
const TOKEN = "preview-token-0123456789";

function Boom(): never {
  throw new Error("render failed");
}

test("without a DSN nothing starts", () => {
  expect(startSentry(undefined)).toBeUndefined();
});

test("an error caught on /preview#<token> reaches Sentry without the hash", async () => {
  const events: ErrorEvent[] = [];
  await startSentry("https://public@o0.ingest.sentry.io/1", {
    transport: () => ({
      send(envelope) {
        for (const [header, item] of envelope[1]) if (header.type === "event") events.push(item as ErrorEvent);
        return Promise.resolve({});
      },
      flush: () => Promise.resolve(true),
    }),
  });
  window.history.pushState(null, "", `/preview#${TOKEN}`); // a navigation breadcrumb to the token
  vi.spyOn(console, "error").mockImplementation(() => {}); // React reports the caught error

  render(
    <ErrorBoundary>
      <Boom />
    </ErrorBoundary>,
  );

  expect(screen.getByRole("alert").textContent).toContain("Something went wrong");
  await vi.waitFor(() => expect(events).toHaveLength(1));
  const [event] = events;
  expect(event?.request?.url).toBe(`${window.location.origin}/preview`);
  expect(event?.breadcrumbs?.some((b) => b.category === "navigation")).toBe(true);
  expect(JSON.stringify(event)).not.toContain(TOKEN);
  expect(event?.sdk?.settings?.infer_ip).toBe("never"); // no IP address either
});

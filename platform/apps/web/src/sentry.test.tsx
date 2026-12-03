// #60: Sentry is off without a DSN, and an error caught on a token-bearing URL, `/preview#<token>`
// (#42) or `/invite/<token>` (S2-23), reaches Sentry without the token: not in the event's URL, not
// in its navigation breadcrumbs. Events name the signed-in client.
import { render, screen } from "@testing-library/react";
import { ErrorBoundary, scrubEvent, setSentryTag, startSentry } from "@zm/ui/sentry";
import { beforeAll, beforeEach, expect, test, vi } from "vitest";

type ErrorEvent = Parameters<typeof scrubEvent>[0];
const TOKEN = "token-0123456789abcdef";
const events: ErrorEvent[] = [];

function Boom(): never {
  throw new Error("render failed");
}

async function crash() {
  render(
    <ErrorBoundary>
      <Boom />
    </ErrorBoundary>,
  );
  expect(screen.getByRole("alert").textContent).toContain("Something went wrong");
  await vi.waitFor(() => expect(events).toHaveLength(1));
  return events[0];
}

test("without a DSN nothing starts", () => {
  expect(startSentry(undefined)).toBeUndefined();
});

beforeAll(async () => {
  await startSentry("https://public@o0.ingest.sentry.io/1", {
    transport: () => ({
      send(envelope) {
        for (const [header, item] of envelope[1]) if (header.type === "event") events.push(item as ErrorEvent);
        return Promise.resolve({});
      },
      flush: () => Promise.resolve(true),
    }),
  });
});

beforeEach(() => {
  events.length = 0;
  window.history.replaceState(null, "", "/");
  vi.spyOn(console, "error").mockImplementation(() => {}); // React reports the caught error
});

test.each([
  [`/preview#${TOKEN}`, "/preview"],
  [`/invite/${TOKEN}`, "/invite/[token]"],
])("an error caught on %s reaches Sentry as %s", async (path, sent) => {
  window.history.pushState(null, "", path); // a navigation breadcrumb to the token, too

  const event = await crash();

  expect(event?.request?.url).toBe(`${window.location.origin}${sent}`);
  expect(event?.breadcrumbs?.findLast((b) => b.category === "navigation")?.data?.to).toBe(sent);
  expect(JSON.stringify(event)).not.toContain(TOKEN);
  expect(event?.sdk?.settings?.infer_ip).toBe("never"); // no IP address either
});

test("after sign-in, events carry the client", async () => {
  setSentryTag("client", "pilot");
  const event = await crash();
  expect(event?.tags?.client).toBe("pilot");
  setSentryTag("client", undefined);
});

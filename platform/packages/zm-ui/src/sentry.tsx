// Sentry for the client app and the console (#60): errors only, no tracing, no replay. It starts only
// when VITE_SENTRY_DSN is set and loads after the app, so it stays out of the initial bundle.
import type { BrowserOptions, ErrorEvent } from "@sentry/react";
import { Component, type ErrorInfo, type ReactNode } from "react";

let capture: Promise<(error: unknown, info: ErrorInfo) => void> | undefined;

const noHash = (url: unknown) => (typeof url === "string" ? url.replace(/#.*/s, "") : url);

/** Preview tokens travel in `/preview#<token>` (#42): no URL in an event keeps its hash. */
export function scrubHash(event: ErrorEvent): ErrorEvent {
  if (event.request?.url) event.request.url = event.request.url.replace(/#.*/s, "");
  for (const { data } of event.breadcrumbs ?? []) {
    for (const key of ["from", "to", "url"]) if (data?.[key]) data[key] = noHash(data[key]);
  }
  return event;
}

/** Starts Sentry when `dsn` is set; `options` let tests swap the transport. */
export function startSentry(dsn: string | undefined, options: BrowserOptions = {}) {
  if (!dsn) return undefined;
  capture = import("@sentry/react").then(({ init, captureReactException }) => {
    // userInfo off: Sentry doesn't infer the user's IP address
    init({ ...options, dsn, dataCollection: { userInfo: false }, beforeSend: scrubHash });
    return captureReactException;
  });
  return capture;
}

/** The root error boundary: reports a render crash (once Sentry is loaded) and asks for a reload.
 * It sits outside the Mantine provider, so its fallback is plain markup. */
export class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override componentDidCatch(error: Error, info: ErrorInfo) {
    void capture?.then((report) => report(error, info));
  }

  override render() {
    return this.state.failed ? (
      <p role="alert" style={{ padding: "1rem" }}>
        Something went wrong. Reload the page to try again.
      </p>
    ) : (
      this.props.children
    );
  }
}

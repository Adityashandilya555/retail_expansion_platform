// Sentry for the client app and the console (#60): errors only, no tracing, no replay. It starts only
// when VITE_SENTRY_DSN is set and loads after the app, so it stays out of the initial bundle.
import type { Breadcrumb, BrowserOptions, ErrorEvent } from "@sentry/react";
import { Component, type ErrorInfo, type ReactNode } from "react";

type Sdk = Pick<typeof import("@sentry/react"), "captureReactException" | "setTag">;
let sdk: Promise<Sdk | undefined> | undefined;

/** Tokens travel in URLs: `/preview#<token>` (#42) and `/invite/<token>` (S2-23). */
export function scrubUrl<T>(url: T): T | string {
  return typeof url === "string" ? url.replace(/#.*/s, "").replace(/\/invite\/[^/?#]+/, "/invite/[token]") : url;
}

export function scrubBreadcrumb(crumb: Breadcrumb): Breadcrumb {
  for (const key of ["from", "to", "url"]) if (crumb.data?.[key]) crumb.data[key] = scrubUrl(crumb.data[key]);
  return crumb;
}

/** No URL an event carries keeps a token: the page's, its referrer, its breadcrumbs'. */
export function scrubEvent(event: ErrorEvent): ErrorEvent {
  if (event.request?.url) event.request.url = scrubUrl(event.request.url);
  if (event.request?.headers?.Referer) event.request.headers.Referer = scrubUrl(event.request.headers.Referer);
  event.breadcrumbs?.forEach(scrubBreadcrumb);
  return event;
}

/** Starts Sentry when `dsn` is set; `options` let tests swap the transport. A chunk that fails to
 * load (offline, a newer deploy) just leaves reporting off. */
export function startSentry(dsn: string | undefined, options: BrowserOptions = {}) {
  if (!dsn) return undefined;
  sdk = import("@sentry/react")
    .then(({ init, captureReactException, setTag }) => {
      // userInfo off: Sentry doesn't infer the user's IP address
      init({
        ...options,
        dsn,
        dataCollection: { userInfo: false },
        beforeSend: scrubEvent,
        beforeBreadcrumb: scrubBreadcrumb,
      });
      return { captureReactException, setTag };
    })
    .catch(() => undefined);
  return sdk;
}

/** Tags every later event, once Sentry is loaded (the signed-in client's slug); undefined clears it. */
export function setSentryTag(key: string, value: string | undefined) {
  void sdk?.then((s) => s?.setTag(key, value));
}

/** The root error boundary: reports a render crash (once Sentry is loaded) and asks for a reload.
 * It sits outside the Mantine provider, so its fallback is plain markup. */
export class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override componentDidCatch(error: Error, info: ErrorInfo) {
    void sdk?.then((s) => s?.captureReactException(error, info));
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

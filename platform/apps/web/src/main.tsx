import { StrictMode, Suspense, lazy } from "react";
import { createRoot } from "react-dom/client";
import { ErrorBoundary, startSentry } from "@zm/ui/sentry";
import { App } from "./App";

startSentry(import.meta.env.VITE_SENTRY_DSN);

// /dev/ui, /dev/layouts, /dev/kpis, /dev/library and /dev/spotlight exist only on the dev server: in production builds this branch and the
// pages' chunks are dropped.
const Dev = !import.meta.env.DEV
  ? null
  : window.location.pathname.startsWith("/dev/ui")
    ? lazy(() => import("./dev/DevUi"))
    : window.location.pathname.startsWith("/dev/layouts")
      ? lazy(() => import("./dev/DevLayouts"))
      : window.location.pathname.startsWith("/dev/kpis")
        ? lazy(() => import("./dev/DevKpis"))
        : window.location.pathname.startsWith("/dev/library")
          ? lazy(() => import("./dev/library/DevLibrary"))
          : window.location.pathname.startsWith("/dev/spotlight")
            ? lazy(() => import("./dev/DevSpotlight"))
            : null;

const root = document.getElementById("root");
if (!root) throw new Error("#root missing");
createRoot(root).render(
  <StrictMode>
    <ErrorBoundary>
      {Dev ? (
        <Suspense fallback={null}>
          <Dev />
        </Suspense>
      ) : (
        <App />
      )}
    </ErrorBoundary>
  </StrictMode>,
);

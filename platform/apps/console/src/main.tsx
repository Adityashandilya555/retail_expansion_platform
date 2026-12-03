import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { ErrorBoundary, startSentry } from "@zm/ui/sentry";
import { App } from "./App";

startSentry(import.meta.env.VITE_SENTRY_DSN);

const root = document.getElementById("root");
if (!root) throw new Error("#root missing");
createRoot(root).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </StrictMode>,
);

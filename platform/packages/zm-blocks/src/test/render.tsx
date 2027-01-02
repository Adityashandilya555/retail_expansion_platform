// Draws a page as the shell does, for the blocks' tests: the real registry, an API answering from
// fixtures, and the client app's routes (`/app/cases/:code` gives the case blocks their code).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "@testing-library/react";
import { renderWithZm } from "@zm/ui/test";
import { useEffect } from "react";
import { onTestFinished } from "vitest";
import { MemoryRouter, Route, Routes, useLocation, useNavigate, type NavigateFunction } from "react-router";
import { BlocksApi } from "../api";
import "../onDemand"; // loaded already: a busy machine takes longer over it than a test waits
import { BrandImages, type BrandImageResolver } from "../brand";
import { PageRenderer } from "../PageRenderer";
import type { AppUi, UiPage } from "../registry";
import { stopSending } from "../sender";
import { fixtureApi, sampleUi } from "./index";

let go: NavigateFunction | undefined;
/** Follow a link while the page stays open. */
export const follow = (to: string) => act(() => go?.(to));
/** The browser's Back. */
export const back = () => act(() => go?.(-1));

function Location() {
  const navigate = useNavigate();
  useEffect(() => {
    go = navigate;
  }, [navigate]);
  const { pathname, search } = useLocation();
  return <div data-testid="location">{pathname + search}</div>;
}

export function drawPage(
  page: UiPage,
  {
    path = "/app",
    routes = {},
    scheme,
    ui = sampleUi,
    brand = () => null,
  }: { path?: string; routes?: Parameters<typeof fixtureApi>[0]; scheme?: "light" | "dark"; ui?: AppUi; brand?: BrandImageResolver } = {},
): Request[] {
  const { api, calls } = fixtureApi(routes);
  onTestFinished(() => stopSending(api)); // an unfinished form still asks before the page closes
  const drawn = <PageRenderer page={page} ui={ui} />;
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BlocksApi value={api}>
        <BrandImages value={brand}>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route path="/app/cases/:code" element={drawn} />
              <Route path="*" element={drawn} />
            </Routes>
            <Location />
          </MemoryRouter>
        </BrandImages>
      </BlocksApi>
    </QueryClientProvider>,
    { scheme, client: ui.client },
  );
  return calls;
}

export const location = () => document.querySelector("[data-testid=location]")?.textContent;

/** The case page (`case` layout) with the given blocks in their regions. */
export function casePage(regions: UiPage["regions"]): UiPage {
  return { key: "site", layout: "case", flow: "store_launch", regions };
}

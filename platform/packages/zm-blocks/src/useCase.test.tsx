import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router";
import { expect, test, vi } from "vitest";
import { BlocksApi } from "./api";
import { useCase } from "./cases";
import { fixtureApi, sampleCase } from "./test";

test("issue 261: once the stage has started, My work and the case lists are read again", async () => {
  let n = 0;
  const { api } = fixtureApi({
    "GET /app/cases/MX-0001": () =>
      n++ === 0 ? sampleCase({ starting: [{ stage: "legal", name: "Legal", stuck: false }] }) : sampleCase({ starting: [] }),
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <BlocksApi value={api}>
        <MemoryRouter initialEntries={["/app/cases/MX-0001"]}>
          <Routes>
            <Route path="/app/cases/:code" element={children} />
          </Routes>
        </MemoryRouter>
      </BlocksApi>
    </QueryClientProvider>
  );
  const { result } = renderHook(() => useCase(), { wrapper });
  await waitFor(() => expect(result.current.data?.starting).toHaveLength(1));
  expect(invalidate).not.toHaveBeenCalled();
  await waitFor(() => expect(result.current.data?.starting).toHaveLength(0), { timeout: 5000 });
  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["app", "tasks"] }));
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["app", "cases"] });
});

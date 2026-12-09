// S3-56: a lookup's pick on a case page: its label, a link to a case the viewer may open, and its current values.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithZm } from "@zm/ui/test";
import { MemoryRouter } from "react-router";
import { expect, test } from "vitest";
import { BlocksApi } from "./api";
import { FieldValue } from "./cases";
import { fixtureApi } from "./test";

const LOOKUP = { type: "object", title: "Vendor", "x-zm-type": "lookup" };

function draw(routes: Parameters<typeof fixtureApi>[0], value: unknown) {
  const { api } = fixtureApi(routes);
  renderWithZm(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <BlocksApi value={api}>
        <MemoryRouter>
          <FieldValue flow={undefined} field="vendor" value={value} property={LOOKUP} />
        </MemoryRouter>
      </BlocksApi>
    </QueryClientProvider>,
  );
}

test("a case the viewer may open is a link; Current values shows its columns now", async () => {
  draw({ "GET /app/lookups/vendor/current/VN-0012": () => ({ columns: { vendor_name: "Acme Interiors Pvt", bank: null }, may_open: true }) }, { source: "flow:vendor", id: "VN-0012", label: "Acme Interiors" });
  const link = await screen.findByRole("link", { name: "Acme Interiors" });
  expect(link.getAttribute("href")).toBe("/app/cases/VN-0012");
  await userEvent.setup().click(screen.getByRole("button", { name: "Current values" }));
  expect(screen.getByText("Acme Interiors Pvt · —")).toBeTruthy();
});

test("a pick the viewer can't open, or whose record is gone, is its label only", async () => {
  draw({ "GET /app/lookups/vendor/current/CC-1": () => ({ columns: {}, may_open: false }) }, { id: "CC-1" });
  expect(await screen.findByText("CC-1")).toBeTruthy();
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.queryByRole("button", { name: "Current values" })).toBeNull();
});

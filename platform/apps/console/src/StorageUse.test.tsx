import type { components } from "@zm/api-client";
import { screen } from "@testing-library/react";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { expect, test } from "vitest";
import { StorageUse } from "./StorageUse";

const GB = 1024 ** 3;
const reading = (over: Partial<components["schemas"]["ClientStorage"]> = {}) => ({
  measured_at: "2026-12-31T05:00:00Z",
  used_bytes: 12 * GB,
  growth_bytes_30d: 1.5 * GB,
  upload_limit_mb: 50,
  plan: "pro",
  all_used_bytes: 40 * GB,
  included_bytes: 100 * GB,
  share: 0.4,
  warning: false,
  ...over,
});

test("shows what the client's files take, its growth and the plan's space", async () => {
  renderWithZm(<StorageUse reading={reading()} />);
  expect(screen.getByText("Files: 12 GB, +1.5 GB in the last 30 days")).toBeDefined();
  expect(screen.getByText(/^all clients here: 40 GB of 100 GB · biggest file: 50 MB · measured /)).toBeDefined();
  expect(screen.queryByText(/of the plan's space/)).toBeNull();
  await expectNoAxeViolations();
});

test("warns at 80% of the space, which all clients share", async () => {
  renderWithZm(<StorageUse reading={reading({ all_used_bytes: 81 * GB, share: 0.81, warning: true })} />);
  expect(screen.getByText("File storage is at 81% of the plan's space")).toBeDefined();
  expect(screen.getByText(/The clients of this console together use 81 GB of the 100 GB in our Supabase plan, 12 GB of it here. Our other environments share that space/)).toBeDefined();
  await expectNoAxeViolations();
});

test("says what isn't known, and that nothing is measured yet", () => {
  const { unmount } = renderWithZm(<StorageUse reading={reading({ plan: null, included_bytes: null, share: null, upload_limit_mb: null })} />);
  expect(screen.getByText(/^space in the plan unknown · biggest file unknown/)).toBeDefined();
  unmount();
  renderWithZm(<StorageUse reading={null} />);
  expect(screen.getByText(/Not measured yet/)).toBeDefined();
});

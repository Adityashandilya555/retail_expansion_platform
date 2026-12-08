import { screen } from "@testing-library/react";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { expect, test } from "vitest";
import { EngineHistory, formatBytes } from "./EngineHistory";

type Reading = components["schemas"]["EngineHistory"];

const MB = 1024 ** 2;
const GB = 1024 ** 3;

function reading(over: Partial<Reading> = {}): Reading {
  return {
    measured_at: "2026-12-07T03:00:00Z",
    operaton_bytes: 1.3 * GB,
    history_bytes: 1.2 * GB,
    database_bytes: 1.4 * GB,
    growth_bytes_30d: 80 * MB,
    rows_30d: 4200,
    disk_bytes: 8 * GB,
    disk_used_bytes: 2 * GB,
    disk_share: 0.25,
    disk_warning: false,
    largest: [{ name: "act_hi_detail", bytes: 700 * MB, rows: 100, rows_30d: 20 }],
    ...over,
  };
}

test("sizes read as the console shows them", () => {
  expect(formatBytes(1.2 * GB)).toBe("1.2 GB");
  expect(formatBytes(80 * MB)).toBe("80 MB");
  expect(formatBytes(512)).toBe("512 bytes");
  expect(formatBytes(150 * MB)).toBe("150 MB");
});

test("the client page shows the engine history size and its 30-day growth", async () => {
  const { container } = renderWithZm(<EngineHistory clientName="Matrix Retail" reading={reading()} />);
  expect(screen.getByText("Engine history: 1.2 GB, +80 MB/month")).toBeDefined();
  expect(screen.getByText(/25% of a 8 GB disk/)).toBeDefined();
  expect(screen.getByText("Largest: act_hi_detail 700 MB")).toBeDefined();
  expect(screen.queryByRole("alert")).toBeNull();
  await expectNoAxeViolations(container);
});

test("at 70% of the disk the page warns, naming the client", () => {
  renderWithZm(<EngineHistory clientName="QSR" reading={reading({ disk_share: 0.74, disk_warning: true, disk_used_bytes: 5.92 * GB })} />);
  expect(screen.getByText("QSR is at 74% of its disk")).toBeDefined();
  expect(screen.getByText(/Its 8 GB disk is 74% full \(the database, its WAL and everything else on it\)/)).toBeDefined();
  expect(screen.queryByText(/Its database uses/)).toBeNull();
});

test("without the disk's used bytes, the warning says the share is the database's alone", () => {
  renderWithZm(<EngineHistory clientName="QSR" reading={reading({ disk_share: 0.71, disk_warning: true, disk_used_bytes: null })} />);
  expect(screen.getByText(/Its database alone fills 71% of the project's 8 GB disk/)).toBeDefined();
});

test("before the first reading, and without a disk or a growth, it says so", () => {
  const { unmount } = renderWithZm(<EngineHistory clientName="New Co" reading={null} />);
  expect(screen.getByText(/Not measured yet/)).toBeDefined();
  unmount();
  renderWithZm(<EngineHistory clientName="Local" reading={reading({ disk_bytes: null, disk_used_bytes: null, disk_share: null, growth_bytes_30d: null })} />);
  expect(screen.getByText("Engine history: 1.2 GB, growth not known yet")).toBeDefined();
  expect(screen.getByText(/disk size unknown/)).toBeDefined();
});

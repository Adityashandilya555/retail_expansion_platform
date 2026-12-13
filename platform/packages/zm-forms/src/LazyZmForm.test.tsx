import { screen } from "@testing-library/react";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { expect, test, vi } from "vitest";
import { ZmForm } from "./LazyZmForm";
import { sampleApproval } from "./samples";

vi.mock("./ZmForm", () => new Promise(() => {})); // never arrives: the fallback stays

test("while the form loads, a named status stands in for it, with no axe violations", async () => {
  renderWithZm(<ZmForm schema={sampleApproval} layout={[]} onSubmit={async () => undefined} />);
  expect(screen.getByRole("status", { name: "Loading the form" })).toBeDefined();
  await expectNoAxeViolations();
});

import { screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { StageTracker } from "./StageTracker";
import { renderWithZm } from "./test";

test("S3-40: a stage's own icon sits before its name; a stage without one shows its state's icon alone", () => {
  renderWithZm(<StageTracker stages={[{ key: "legal", label: "Legal", state: "open", icon: "scale" }, { key: "nso", label: "NSO", state: "queued" }]} />);
  expect(screen.getAllByRole("listitem").map((li) => li.querySelectorAll("svg").length)).toEqual([2, 1]);
});

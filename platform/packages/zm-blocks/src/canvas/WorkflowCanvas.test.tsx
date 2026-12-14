import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expectNoAxeViolations, renderWithZm } from "@zm/ui/test";
import { useState } from "react";
import { expect, test, vi } from "vitest";
import { changeRows, NodePanel, read, WorkflowCanvas, type Level, type Picked } from ".";

const doc = (second: string) => ({
  org: { departments: [{ key: "ops", name: "Operations", levels: [{ n: 1, name: "Executive" }] }] },
  flows: [
    {
      key: "launch",
      name: "Site launch",
      case_label: "Site",
      start: { performers: [{ department: "ops", level: 1 }], form: "new" },
      stages: [{ key: "legal", name: "Legal", department: "ops", tasks: [{ id: "review", name: "Review", performer: { department: "ops", level: 1 } }, { id: second, name: second, performer: { department: "ops", level: 1 } }] }],
    },
  ],
});
const live = read(doc("sign"));
const next = read(doc("stamp"));

function Canvas({ onPick }: { onPick?: (p?: Picked) => void }) {
  const [level, setLevel] = useState<Level>("steps");
  const [picked, setPicked] = useState<Picked>();
  const pick = (p?: Picked) => (setPicked(p), onPick?.(p));
  return (
    <WorkflowCanvas workflow={next} compare={live} level={level} onLevel={setLevel} picked={picked?.id} onPick={pick}>
      {picked && <NodePanel picked={picked} workflow={next} compare={live} onClose={() => pick()} onPick={pick} />}
    </WorkflowCanvas>
  );
}

test.each(["light", "dark"] as const)("draws the steps with what is new and what was removed (%s)", async (scheme) => {
  renderWithZm(<Canvas />, { scheme });
  expect(await screen.findByLabelText("stamp, Executive, New")).toBeDefined();
  expect(screen.getByLabelText("sign, Executive, Removed")).toBeDefined();
  expect(screen.getByLabelText("Review, Executive")).toBeDefined(); // unchanged: no mark
  await expectNoAxeViolations();
});

test("a step opens from the keyboard, and closes", async () => {
  const onPick = vi.fn();
  const user = userEvent.setup();
  renderWithZm(<Canvas onPick={onPick} />);
  (await screen.findByLabelText("Review, Executive")).focus();
  await user.keyboard("{Enter}");
  await waitFor(() => expect(onPick).toHaveBeenLastCalledWith(expect.objectContaining({ id: "launch/legal/review" })));
  expect(await screen.findByRole("region", { name: "Settings of Review" })).toBeDefined();
  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("region", { name: "Settings of Review" })).toBeNull();
});

test("the list has one row per change: a new stage is one, not one per step", () => {
  const [flow] = next.flows;
  if (!flow?.stages[0]) throw new Error("no stage");
  const added = { ...next, flows: [{ ...flow, stages: [...flow.stages, { ...flow.stages[0], key: "fit", name: "Fit-out", after: ["legal"] }] }] };
  expect(changeRows(live, added).map((r) => [r.p.title, r.change])).toEqual([["sign", "removed"], ["stamp", "added"], ["Fit-out", "added"]]);
});

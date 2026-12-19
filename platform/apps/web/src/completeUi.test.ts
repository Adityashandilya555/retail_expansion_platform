import { expect, test } from "vitest";
import { completeUi, type AppUi } from "./session";

const older = { key: "site", name: "Sites", case_label: "Site" };
const flow = { ...older, case_label_plural: "Branches", icon: "store" };

test("an older API's release, without a flow's plural or icon, is filled as the API fills it; a new one is kept", () => {
  const ui = (flows: unknown[]) => ({ flows }) as unknown as AppUi;
  expect(completeUi(ui([older])).flows[0]).toMatchObject({ case_label_plural: "Sites", icon: "folder" });
  expect(completeUi(ui([flow])).flows[0]).toMatchObject({ case_label_plural: "Branches", icon: "store" });
});

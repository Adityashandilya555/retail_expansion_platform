import { fireEvent, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import AppBackdrop from "./AppBackdrop";
import { backdropOf, storedBackdrop, type BackdropChoice } from "./backdrop";
import BackdropPicker from "./BackdropPicker";
import { renderWithZm } from "./test";

test("what was saved is read by name; a name this build doesn't know is left out, an unknown background is no choice", () => {
  expect(backdropOf({ kind: "dither", scene: "waves", speed: "lively", strength: null, size: "huge" })).toEqual({ kind: "dither", scene: "waves", speed: "lively" });
  expect([backdropOf("none"), backdropOf(null), backdropOf({ kind: "stars" }), backdropOf("ripple")]).toEqual(["none", null, null, null]);
  expect([storedBackdrop('{"kind":"ripple"}'), storedBackdrop('"none"'), storedBackdrop("not json"), storedBackdrop(null)]).toEqual([{ kind: "ripple" }, "none", null, null]);
});

const draw = (value: BackdropChoice) => {
  const onChange = vi.fn();
  renderWithZm(<BackdropPicker value={value} onChange={onChange} />);
  return onChange;
};

test("speed, strength and size are picked for the background that is on, and stay when another is", () => {
  const onChange = draw({ kind: "light_rays", speed: "still" });
  const checked = screen.getAllByRole("radio").filter((r) => (r as HTMLInputElement).checked);
  expect(checked.map((r) => (r as HTMLInputElement).value)).toEqual(["still", "medium", "large"]);
  for (const name of ["Lively", "Strong", "Small"]) fireEvent.click(screen.getByRole("radio", { name }));
  fireEvent.click(screen.getByRole("button", { name: "Background: Ripple" }));
  expect(onChange.mock.calls.map(([c]) => c)).toEqual([
    { kind: "light_rays", speed: "lively" },
    { kind: "light_rays", speed: "still", strength: "strong" },
    { kind: "light_rays", speed: "still", size: "small" },
    { kind: "ripple", speed: "still" },
  ]);
  expect(screen.queryByRole("combobox", { name: "Scene" })).toBeNull();
});

test("the dithered one has all 17 scenes; none has no settings", () => {
  const onChange = draw({ kind: "dither" });
  const scene = screen.getByRole("combobox", { name: "Scene" });
  expect(scene.querySelectorAll("option")).toHaveLength(17);
  fireEvent.change(scene, { target: { value: "sunset" } });
  expect(onChange).toHaveBeenCalledWith({ kind: "dither", scene: "sunset" });
});

test("no background has nothing to set", () => {
  draw("none");
  expect(screen.queryAllByRole("radio")).toEqual([]);
});

test("the app draws what was picked", () => {
  renderWithZm(<AppBackdrop kind="dither" scene="sunset" strength="strong" size="medium" />);
  const back = screen.getByTestId("app-backdrop").querySelector<HTMLElement>(".zk-back");
  expect([back?.dataset.kind, back?.dataset.pattern, back?.style.getPropertyValue("--s"), back?.style.getPropertyValue("--cell")]).toEqual(["dither", "sunset", "1.5", "46px"]);
});

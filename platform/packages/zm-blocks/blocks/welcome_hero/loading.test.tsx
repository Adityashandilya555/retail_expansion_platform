import { screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { startableUi } from "../../src/test";
import { drawPage } from "../../src/test/render";

const background = vi.hoisted(() => {
  let arrive = () => {};
  return { slow: new Promise<void>((r) => (arrive = r)), arrive: () => arrive() };
});
vi.mock("./Moving", async (real) => {
  await background.slow;
  return real();
});

test("no start button until the background is in: a form opened on the page before it would be lost", async () => {
  await import("../../src/StartButton"); // the button's own code is there first
  const hero = { block: "welcome_hero", props: { behind: "dither", start: true, summary: "none" } };
  drawPage({ key: "home", layout: "standard", regions: { hero: [hero] } }, { routes: { "GET /app/me": () => ({ name: "Asha" }) }, ui: startableUi });
  await screen.findByRole("heading", { name: /Asha/ });
  expect(screen.queryByRole("button", { name: "New Site" })).toBeNull();
  background.arrive();
  expect(await screen.findByRole("button", { name: "New Site" })).toBeDefined();
});

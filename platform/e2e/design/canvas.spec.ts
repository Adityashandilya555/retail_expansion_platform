// The workflow canvas on /dev/layouts, in a real browser: React Flow draws the lines only once it has
// measured the nodes, which jsdom can't. In Steps the lines cross most of the canvas, so a drag that
// starts on one has to move the canvas like the ground under it.
import { expect, test } from "@playwright/test";

test("in Steps, a drag that starts on a line pans the canvas", async ({ page }) => {
  await page.goto("/dev/layouts");
  await page.getByRole("button", { name: "Workflow" }).click();
  await page.getByText("Steps", { exact: true }).click();
  const canvas = page.locator(".react-flow");
  await expect(page.locator(".react-flow__edge-path").first()).toBeAttached();
  const box = await canvas.boundingBox();
  if (!box) throw new Error("no canvas");

  // the middle of each line in view, clear of the panels at the canvas's corners
  const points = await page.locator(".react-flow__edge-path").evaluateAll(
    (paths, b) =>
      (paths as SVGPathElement[]).flatMap((path) => {
        const at = path.getPointAtLength(path.getTotalLength() / 2);
        const m = path.getScreenCTM();
        if (!m) return [];
        const [x, y] = [at.x * m.a + m.e, at.y * m.d + m.f];
        return x > b.x + 80 && x < b.x + b.width - 80 && y > b.y + 80 && y < b.y + b.height - 80 ? [[x, y] as const] : [];
      }),
    box,
  );
  expect(points.length).toBeGreaterThan(3);

  const viewport = page.locator(".react-flow__viewport");
  for (const [x, y] of points) {
    const before = await viewport.getAttribute("style");
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x + 12, y + 8, { steps: 6 });
    await page.mouse.up();
    await expect(viewport, `a drag from (${Math.round(x)}, ${Math.round(y)})`).not.toHaveAttribute("style", before ?? "");
  }
});

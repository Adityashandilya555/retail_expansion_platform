// A forgotten password (issue 711), on pilot-local: from "Forgot password?" on the sign-in page, through the link the
// worker would email (scripts/e2e_users.py link: nothing is sent here), to a new password and a new sign-in with it.
import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { fileURLToPath } from "node:url";
import { client } from "./support";

const platform = fileURLToPath(new URL("../..", import.meta.url));

test("someone who forgot their password chooses a new one and signs in with it", async ({ page, browser }) => {
  const pilot = client("pilot");
  const me = pilot.users["forgot1"];
  if (!me) throw new Error("no e2e user forgot1: run scripts/e2e.sh again");
  const chosen = randomBytes(18).toString("base64url");

  await page.goto("/");
  await page.getByLabel(/^Workspace code/).fill(pilot.code);
  await page.getByRole("button", { name: "Continue" }).click();
  await page.getByRole("link", { name: "Forgot password?" }).click();
  await page.getByLabel(/^Email/).fill(me.email);
  await page.getByRole("button", { name: "Email me a link" }).click();
  await expect(page.getByRole("status")).toContainText("a link is on its way");

  // the link is made just after the answer
  let link = "";
  await expect(() => {
    link = execFileSync("uv", ["run", "--no-build", "python", "scripts/e2e_users.py", "link", "pilot", "forgot1"], { cwd: platform, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  }).toPass();
  await page.goto(link);
  await expect(page.getByRole("heading", { name: "Choose a new password" })).toBeVisible();
  await page.getByLabel(/^New password/).fill(chosen);
  await page.getByRole("button", { name: "Set password" }).click();
  await page.waitForURL("**/app");
  await expect(page.getByRole("button", { name: new RegExp(me.name) })).toBeVisible();

  const context = await browser.newContext();
  const again = await context.newPage();
  await again.goto(`/?workspace=${encodeURIComponent(pilot.code)}&email=${encodeURIComponent(me.email)}`);
  await again.waitForURL("**/login");
  await again.getByLabel(/^Password/).fill(me.password);
  await again.getByRole("button", { name: /sign in/i }).click();
  await expect(again.getByText("Wrong email or password.")).toBeVisible();
  await again.getByLabel(/^Password/).fill(chosen);
  await again.getByRole("button", { name: /sign in/i }).click();
  await again.waitForURL("**/app");
  await context.close();
});

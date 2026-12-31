// Sample sites in a rehearsal (#360), on qsr-local: the owner sets the test password, creates the cast and adds sample
// sites in the console's Rehearsal tab; one of them is opened from the inbox of the member its step waits on; then the
// batch is undone and the case is gone from that inbox. The local clients are registered live, so qsr-local is put in
// rehearsal for this spec and back to live after it (scripts/e2e_users.py stage); it runs last.
import { expect, test, type Page, type Response } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { client, myWork, openTask, owner, People, type TaskRow, type User } from "./support";

const consoleUrl = `http://localhost:${process.env.E2E_CONSOLE_PORT ?? 5191}`;
const platform = fileURLToPath(new URL("../..", import.meta.url));
// about a third of them are made already over: of 5, all were once in some 120 runs, and no inbox had a step to open
const COUNT = 15;

type Member = { email: string; name: string; is_client_admin: boolean };
type Batch = { id: string; file_name: string; imported: number; failed: number };
type Site = { code: string; status: string; created_at: string };

function stage(to: "rehearsal" | "live"): void {
  execFileSync("uv", ["run", "--no-build", "python", "scripts/e2e_users.py", "stage", "qsr", to], { cwd: platform, stdio: "inherit" });
}

/** The JSON of the console's next `method` call to a path ending in `tail`, while `act` runs. */
async function answer<T>(page: Page, method: string, tail: string, act: () => Promise<void>): Promise<T> {
  const seen = page.waitForResponse((r: Response) => new URL(r.url()).pathname.endsWith(tail) && r.request().method() === method);
  await act();
  const got = await seen;
  expect(got.ok(), `${method} ${tail}: ${got.status()} ${await got.text()}`).toBe(true);
  return (await got.json()) as T;
}

/** The sites the test client admin sees, by the API the app calls (its own sign-in). */
async function sites(page: Page): Promise<Site[]> {
  await page.goto("about:blank");
  const tasks = page.waitForResponse((r: Response) => new URL(r.url()).pathname === "/app/tasks" && r.request().method() === "GET");
  await page.goto("/app");
  const seen = await tasks;
  const authorization = (await seen.request().allHeaders())["authorization"] ?? "";
  const listed = await page.request.get(new URL("/app/cases", seen.url()).toString(), { headers: { authorization } });
  expect(listed.ok()).toBe(true);
  return (await listed.json()) as Site[];
}

test.describe.configure({ mode: "serial" });
test.beforeAll(() => stage("rehearsal"));
test.afterAll(() => stage("live"));

test("sample sites: one opens from its step's member's inbox, then Undo takes the batch away", async ({ browser }) => {
  const qsr = client("qsr");
  const context = await browser.newContext();
  let people: People | null = null;
  try {
    const page = await context.newPage();
    const me = owner();
    await page.goto(`${consoleUrl}/login`);
    await page.getByLabel(/^Email( \*)?$/).fill(me.email);
    await page.getByLabel(/^Password( \*)?$/).fill(me.password);
    await page.getByRole("button", { name: /sign in/i }).click();
    await page.getByRole("table", { name: "Clients" }).getByRole("row").filter({ hasText: qsr.code }).click();
    await page.getByRole("tab", { name: "Rehearsal" }).click();

    const password = (
      await answer<{ password: string }>(page, "POST", "/rehearsal/password", () => page.getByRole("button", { name: /^(Set a password|New password)$/ }).click())
    ).password;
    const members = await answer<Member[]>(page, "POST", "/rehearsal/cast", () => page.getByRole("button", { name: "Create the cast" }).click());
    const users: Record<string, User> = Object.fromEntries(members.map((m) => [m.email, { email: m.email, password, name: m.name }]));
    const admin = members.find((m) => m.is_client_admin);
    if (!admin) throw new Error("the cast has no test client admin");

    const since = Date.now() - 10_000; // the API's clock is this machine's; older runs' batches fall before it
    const count = page.getByLabel("How many");
    await count.fill(String(COUNT));
    const batch = await answer<Batch>(page, "POST", "/rehearsal/sites", () => page.getByRole("button", { name: new RegExp(`^Add ${COUNT} sample `) }).click());
    expect([batch.imported, batch.failed]).toEqual([COUNT, 0]);
    const batches = page.getByRole("table", { name: "Sample batches" });
    const status = (name: string) => batches.getByRole("row").filter({ has: page.getByRole("cell", { name, exact: true }) }).first();
    const row = status("Added");
    await expect(row).toContainText(`${COUNT} of ${COUNT}`);

    // the test client admin sees the new sites in the client app
    people = new People(browser, { code: qsr.code, users });
    const samples = (await sites(await people.as(admin.email))).filter((s) => Date.parse(s.created_at) >= since);
    expect(samples).toHaveLength(COUNT);
    const codes = new Set(samples.map((s) => s.code));

    // one sample's open step, from the inbox of the member it waits on
    // (a stage starts as a job (#261), a moment after its site is added: ask everyone again until one is there)
    let found: { who: string; task: TaskRow } | null = null;
    for (let round = 0; round < 3 && !found; round++) {
      for (const m of members) {
        const task = (await myWork(await people.as(m.email))).find((t) => codes.has(t.case_code));
        if (task) {
          found = { who: m.email, task };
          break;
        }
      }
    }
    if (!found) throw new Error("no member's inbox has a sample site's step");
    const member = await people.as(found.who);
    await openTask(member, found.task.case_code, found.task.name);

    // Undo: the batch is undone, and the step is gone from that inbox
    // the newest batch's Undo (older runs' batches have the same name); then wait for its answer
    const undone = await answer<{ count: number }>(page, "POST", `/rehearsal/sites/${batch.id}/undo`, () =>
      page.getByRole("button", { name: `Undo ${batch.file_name}` }).first().click(),
    );
    expect(undone.count).toBe(COUNT);
    await expect(batches.getByRole("row").nth(1)).toContainText("Undone"); // newest first, under the header
    expect((await myWork(member)).filter((t) => codes.has(t.case_code))).toEqual([]);
  } finally {
    await people?.close();
    await context.close();
  }
});

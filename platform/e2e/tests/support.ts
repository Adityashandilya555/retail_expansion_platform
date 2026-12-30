// What every e2e spec does in the client app (#57): sign people in, start a case, open one of its
// tasks, fill it and decide, and read a person's inbox. Everything goes through the browser, as a
// user would; the only shortcut is the workspace a later sign-in starts from (see `People`).
import { expect, type Browser, type BrowserContextOptions, type Locator, type Page, type Response } from "@playwright/test";
import { readFileSync } from "node:fs";

export type User = { email: string; password: string; name: string };
export type Client = { code: string; users: Record<string, User> };
/** A field's label → its answer: text for inputs, the option's label for a select, person
 * picker or radio group (`Yes`). */
export type Answers = Record<string, string>;

/** scripts/e2e.sh seeds the users and writes their passwords here (gitignored, mode 600). */
const USERS = new URL("../.auth/users.json", import.meta.url);
/** apps/web/src/session.ts keeps the workspace a sign-in starts from under this key. */
const WORKSPACE_KEY = "zm:workspace";

type Seeded = { clients: Record<string, Client>; owner: User };

function seeded(): Seeded {
  try {
    return JSON.parse(readFileSync(USERS, "utf8")) as Seeded;
  } catch {
    throw new Error("no e2e/.auth/users.json: run scripts/e2e.sh, which seeds the users first");
  }
}

/** The suite's platform owner (the owner console's sign-in). */
export function owner(): User {
  return seeded().owner;
}

export function client(name: "pilot" | "qsr"): Client {
  const found = seeded().clients[name];
  if (!found) throw new Error(`e2e/.auth/users.json has no client ${name}: run scripts/e2e.sh again`);
  return found;
}

const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/** A field's label as drawn: a required field's ends in Mantine's asterisk. */
const labelled = (label: string) => new RegExp(`^${escape(label)}( \\*)?$`);

/** One signed-in browser per role, each in a context of its own (its own refresh cookie). */
export class People {
  private readonly pages = new Map<string, Page>();
  private workspace: string | null = null;

  constructor(
    private readonly browser: Browser,
    readonly client: Client,
    /** e.g. `{ colorScheme: "dark" }` for every person's browser */
    private readonly options: BrowserContextOptions = {},
  ) {}

  user(role: string): User {
    const found = this.client.users[role];
    if (!found) throw new Error(`no e2e user for role ${role}`);
    return found;
  }

  /** `role`'s page, signed in on first use. */
  async as(role: string): Promise<Page> {
    const open = this.pages.get(role);
    if (open) return open;
    const page = await this.signIn(role);
    this.pages.set(role, page);
    return page;
  }

  /** The first person comes in by the workspace code, as anyone does. POST /auth/workspace allows
   * 10 lookups a minute per IP, so the others start from the workspace it found, as a second
   * sign-in in the same tab would. */
  private async signIn(role: string): Promise<Page> {
    const user = this.user(role);
    const context = await this.browser.newContext(this.options);
    const page = await context.newPage();
    if (this.workspace === null) {
      await this.enterCode(page);
      this.workspace = await page.evaluate((key) => sessionStorage.getItem(key), WORKSPACE_KEY);
      expect(this.workspace, "the landing page kept the workspace").not.toBeNull();
    } else {
      await context.addInitScript(([key, value]) => sessionStorage.setItem(key, value), [WORKSPACE_KEY, this.workspace] as const);
      await page.goto("/login");
    }
    await this.enterPassword(page, user);
    return page;
  }

  /** `role` signs in on a second tab of `tab`'s browser, sharing its refresh cookie (#688). */
  async beside(tab: Page, role: string): Promise<Page> {
    const page = await tab.context().newPage();
    await this.enterCode(page);
    await this.enterPassword(page, this.user(role));
    return page;
  }

  private async enterCode(page: Page): Promise<void> {
    await page.goto("/");
    await page.getByLabel(labelled("Workspace code")).fill(this.client.code);
    await page.getByRole("button", { name: "Continue" }).click();
    await page.waitForURL("**/login");
  }

  private async enterPassword(page: Page, user: User): Promise<void> {
    await page.getByLabel(labelled("Email")).fill(user.email);
    await page.getByLabel(labelled("Password")).fill(user.password);
    await page.getByRole("button", { name: /sign in/i }).click();
    await page.waitForURL("**/app");
    await expect(page.getByRole("button", { name: new RegExp(escape(user.name)) })).toBeVisible();
  }

  async close(): Promise<void> {
    await Promise.all([...this.pages.values()].map((p) => p.context().close()));
    this.pages.clear();
  }
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** Picks `iso` (YYYY-MM-DD) in a date picker (S3-55): opens it, goes up to the decade, then down by year, month, day.
 * Clicks inside the picker are dispatched: a popover near the bottom of the page may reposition as its level changes,
 * which Playwright's stability wait reads as never settling. */
async function pickDate(input: Locator, iso: string): Promise<void> {
  const [year = 0, month = 1, day = 1] = iso.split("-").map(Number);
  const page = input.page();
  await input.click();
  // a popover from sm up, a modal at phone width
  const picker = page.locator("[data-dates-dropdown], .mantine-Modal-content").last();
  const press = async (name: string | RegExp) => {
    const button = picker.getByRole("button", { name, exact: true }).first();
    await button.waitFor();
    await button.dispatchEvent("click");
  };
  await press("Pick a month"); // month → year
  await press("Pick a year"); // year → decade
  await picker.getByRole("button", { name: /^\d{4}$/ }).first().waitFor();
  for (let i = 0; i < 20 && (await picker.getByRole("button", { name: String(year), exact: true }).count()) === 0; i++) {
    const first = Number(await picker.getByRole("button", { name: /^\d{4}$/ }).first().textContent());
    await press(year < first ? "Previous decade" : "Next decade");
  }
  await press(String(year));
  await press(MONTHS[month - 1] ?? "");
  await press(`${day} ${new Date(year, month - 1, 1).toLocaleString("en-GB", { month: "long" })} ${year}`);
  await picker.waitFor({ state: "hidden" });
}

/** Fills each field by its label, whatever input draws it; a date as YYYY-MM-DD. */
export async function fill(scope: Locator, answers: Answers): Promise<void> {
  for (const [label, answer] of Object.entries(answers)) {
    const group = scope.getByRole("radiogroup", { name: label, exact: true });
    // the form loads the first time a page shows one (S3-55): wait for the field before asking what draws it
    await group.or(scope.getByLabel(labelled(label))).first().waitFor();
    if ((await group.count()) > 0) {
      await group.getByRole("radio", { name: answer, exact: true }).check();
      continue;
    }
    const input = scope.getByLabel(labelled(label));
    if ((await input.getAttribute("aria-haspopup")) === "listbox") {
      await input.click();
      // a person picker's option reads "<name> <email>"
      await scope.page().getByRole("option", { name: new RegExp(`^${escape(answer)}(\\s|$)`) }).click();
    } else if (/^\d{4}-\d{2}-\d{2}$/.test(answer) && (await input.evaluate((e) => e.tagName)) === "BUTTON") {
      await pickDate(input, answer);
    } else {
      await input.fill(answer);
    }
  }
}

/** `New <case label>` on `list`'s page: fills the start form and returns the new case's code. */
export async function startCase(page: Page, list: string, caseLabel: string, answers: Answers): Promise<string> {
  await page.goto(`/app/${list}`);
  await page.getByRole("button", { name: `New ${caseLabel}` }).click();
  const dialog = page.getByRole("dialog", { name: `New ${caseLabel}` });
  await fill(dialog, answers);
  await dialog.getByRole("button", { name: "Submit", exact: true }).click();
  await page.waitForURL(/\/app\/cases\/[^/?]+/);
  const code = decodeURIComponent(new URL(page.url()).pathname.split("/").pop() ?? "");
  expect(code).not.toBe("");
  return code;
}

const taskPath = /^\/app\/tasks\/[^/]+$/;

/** Opens `task` on the case's Tasks tab and returns its panel, with the form loaded: the API has
 * answered the panel's GET /app/tasks/{id} and its buttons are enabled. */
export async function openTask(page: Page, code: string, task: string): Promise<Locator> {
  await page.goto(`/app/cases/${encodeURIComponent(code)}?tab=tasks`);
  const control = page.getByRole("button", { name: new RegExp(`^${escape(task)}`) });
  // a fresh page has no task cached: the panel asks for it once it opens
  const loaded = page.waitForResponse((r: Response) => taskPath.test(new URL(r.url()).pathname) && r.request().method() === "GET");
  await control.click();
  const answer = await loaded;
  expect(answer.ok(), `${task}: GET ${new URL(answer.url()).pathname} answered ${answer.status()}`).toBe(true);
  const panel = page.getByRole("region", { name: new RegExp(`^${escape(task)}`) });
  await expect(panel.getByRole("button").last()).toBeEnabled();
  return panel;
}

/** Fills `task`'s form, presses `button` (Submit, or an outcome) and waits for it to be done. */
export async function complete(page: Page, code: string, task: string, button: string, answers: Answers = {}): Promise<void> {
  const panel = await openTask(page, code, task);
  await fill(panel, answers);
  // the API's answer to this submit, then the app's word that it's done
  const sent = page.waitForResponse((r: Response) => /^\/app\/tasks\/[^/]+\/submit$/.test(new URL(r.url()).pathname) && r.request().method() === "POST");
  await panel.getByRole("button", { name: button, exact: true }).click();
  const answer = await sent;
  expect(answer.ok(), `${task}: ${answer.status()} ${await answer.text()}`).toBe(true);
  await expect(page.getByText(`${task} is done.`)).toBeVisible();
}

export type TaskRow = { id: string; case_code: string; name: string };

/** The rows of the person's own inbox (`My work`, GET /app/tasks), as its page loaded them. */
export async function myWork(page: Page): Promise<TaskRow[]> {
  // leave the last page first: a refetch it started mustn't be taken for this page's request
  await page.goto("about:blank");
  const loaded = page.waitForResponse((r: Response) => {
    const url = new URL(r.url());
    return url.pathname === "/app/tasks" && url.searchParams.get("scope") === "mine" && r.request().method() === "GET";
  });
  await page.goto("/app");
  const response = await loaded;
  expect(response.ok()).toBe(true);
  return (await response.json()) as TaskRow[];
}

/** The person's inbox lists `task` of the case, and shows it. Returns the task's id. */
export async function expectWaiting(page: Page, code: string, task: string): Promise<string> {
  // a stage starts as a job (#261), a moment after the step before it: ask again until it's there
  let rows: TaskRow[] = [];
  await expect
    .poll(async () => {
      rows = await myWork(page);
      return rows.filter((r) => r.case_code === code).map((r) => r.name);
    })
    .toContain(task);
  const work = page.getByRole("region", { name: "My work" }).getByRole("row");
  await expect(work.filter({ hasText: code }).filter({ hasText: task })).toHaveCount(1);
  const row = rows.find((r) => r.case_code === code && r.name === task);
  if (!row) throw new Error(`${task} of ${code} isn't in the inbox`);
  return row.id;
}

/** The person's inbox has nothing of the case: the step isn't theirs to see. */
export async function expectNothingFor(page: Page, code: string): Promise<void> {
  const rows = await myWork(page);
  expect(rows.filter((r) => r.case_code === code)).toEqual([]);
  await expect(page.getByRole("region", { name: "My work" }).getByRole("row").filter({ hasText: code })).toHaveCount(0);
}

/** The case doesn't exist for the person (#56): its URL gets the API's 404 and the page says it
 * can't load it, and asking the API for one of its tasks by id is 404 too. */
export async function expectNoAccess(page: Page, code: string, caseLabel: string, taskId: string): Promise<void> {
  const path = `/app/cases/${encodeURIComponent(code)}`;
  await page.goto("about:blank");
  // the app's own call to the API, not the page navigation to the same path on the web server
  const asked = page.waitForResponse(
    (r: Response) => new URL(r.url()).pathname === path && r.request().method() === "GET" && r.request().resourceType() === "fetch",
  );
  await page.goto(`${path}?tab=tasks`);
  const answer = await asked;
  expect(answer.status(), `${path} for someone outside its scope`).toBe(404);
  await expect(page.getByText(`Couldn't load this ${caseLabel.toLowerCase()}.`).first()).toBeVisible();
  // the same sign-in the page used, on the task's own URL
  const headers = await answer.request().allHeaders();
  const task = await page.request.get(new URL(`/app/tasks/${encodeURIComponent(taskId)}`, answer.url()).toString(), {
    headers: { authorization: headers["authorization"] ?? "" },
  });
  expect(task.status(), `GET /app/tasks/{id} of ${code} for someone outside its scope`).toBe(404);
}

/** The person's sidebar has exactly the release's entries for their departments. */
export async function expectMenu(page: Page, has: string[], hasNot: string[]): Promise<void> {
  await page.goto("/app");
  const menu = page.getByRole("navigation", { name: "Main" });
  // an entry is a button; with open tasks its name ends in the badge's count (expanded) or reads
  // "<label>, <n> open" (collapsed)
  const entry = (label: string) => menu.getByRole("button", { name: new RegExp(`^${escape(label)}(,? \\d+( open)?)?$`) });
  for (const label of has) await expect(entry(label), `${label} in the menu`).toHaveCount(1);
  for (const label of hasNot) await expect(entry(label), `${label} not in the menu`).toHaveCount(0);
}

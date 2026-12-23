import { screen, within } from "@testing-library/react";
import type { components } from "@zm/api-client";
import { expectNoAxeViolations } from "@zm/ui/test";
import { expect, test } from "vitest";
import { sampleCase } from "../../src/test";
import { casePage, drawPage } from "../../src/test/render";

type CommentOut = components["schemas"]["CommentOut"];

const comment = (id: number, body: string, task: string | null): CommentOut => ({
  id,
  task_id: task && `task-${id}`,
  task_def_key: task,
  author: "u-fin",
  author_name: "Finance Lead",
  body,
  mentions: id === 2 ? [{ id: "u-obs", name: "Observer" }] : [],
  files: [],
  at: "2026-12-20T09:00:00Z",
  edited_at: null,
});

// a Finance step, submitted since: its comments come back with the case's (the API keeps them)
const thread = [comment(1, "Opened the case", null), comment(2, "Observer, see the capex", "finance_review"), comment(3, "Done", null)];
const routes = {
  "GET /app/cases/MX-0001": () => sampleCase(),
  "GET /app/cases/MX-0001/comments": (r: Request) => (new URL(r.url).searchParams.has("task") ? [] : thread),
  "GET /app/cases/MX-0001/comments/people": () => [],
};
const page = casePage({ activity: [{ block: "case_comments", props: {} }] });

test("issue 470: the case's thread shows a submitted step's comments, named by step", async () => {
  drawPage(page, { path: "/app/cases/MX-0001?tab=activity", routes });
  const items = within(await screen.findByRole("list")).getAllByRole("listitem");
  expect(items).toHaveLength(3);
  thread.forEach((c, i) => expect(items[i]?.textContent).toContain(c.body));
  expect(items[1]?.textContent).toContain("on finance_review");
  expect(items.some((li) => li.hasAttribute("aria-current"))).toBe(false);
});

test("issue 470: a mention's notice opens the thread at its comment and marks it", async () => {
  drawPage(page, { path: "/app/cases/MX-0001?comment=2", routes });
  const items = within(await screen.findByRole("list")).getAllByRole("listitem");
  expect(items.map((li) => li.getAttribute("aria-current"))).toEqual([null, "true", null]);
  expect(items[1]?.textContent).toContain("Mentions Observer");
  await expectNoAxeViolations();
});

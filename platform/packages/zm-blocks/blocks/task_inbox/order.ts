// How task_inbox orders and links its tasks, whichever way it draws them.
import type { components } from "@zm/api-client";
import type { PriorityLevel } from "../../src/cases";

export type TaskItem = components["schemas"]["TaskItem"];

/** Most urgent first, then the earlier due date (none last), then the oldest (the API sorts the same way). */
export const priorityOf = (t: TaskItem) => t.priority ?? 50;
/** The level of a task's priority (`zm_api.tasks.priority_label`). */
export function levelOf(t: TaskItem): PriorityLevel {
  const priority = priorityOf(t);
  if (priority >= 100) return "urgent";
  if (priority >= 75) return "high";
  return priority <= 25 ? "low" : "normal";
}
export const byUrgency = (a: TaskItem, b: TaskItem) =>
  priorityOf(b) - priorityOf(a) ||
  (a.due ? Date.parse(a.due) : Infinity) - (b.due ? Date.parse(b.due) : Infinity) ||
  Date.parse(a.created) - Date.parse(b.created) ||
  a.id.localeCompare(b.id);

/** issue 218: a for-each step's tasks differ only by their item. */
export const taskName = (t: TaskItem) => (t.item ? `${t.name} · ${t.item}` : t.name);
/** issue 424: details a newer release requires of a moved case, asked apart from its steps. */
export const missing = (t: TaskItem) => t.kind === "missing_details";
/** What a newer release asks of a moved case apart from its steps, or that my step is on its way (issue 747), as its pill
 * says; null for any other step. */
export const askedApart = (t: TaskItem) => (missing(t) ? "Missing details" : t.kind === "missing_approval" ? "Approval missing" : t.sending ? "Sending…" : null); // issue 844
export const taskPath = (t: TaskItem) =>
  missing(t) ? `/app/missing-details/${encodeURIComponent(t.id)}` : `/app/cases/${encodeURIComponent(t.case_code)}?tab=tasks&task=${encodeURIComponent(t.id)}`;

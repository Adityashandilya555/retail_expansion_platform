// A task with everything that can be done to it, in one order wherever it shows: the one likely action as a button, the
// rest behind "More". What a person may do is the API's to say (can_act, can_reassign…): only those actions are given.
import { Menu, Text } from "@mantine/core";
import { dayText, notifyError, StatusPill } from "@zm/ui";
import { Ground, KitButton, KitIconButton, KitTabs, Lit } from "@zm/ui/kit";
import { CalendarClock, CornerUpLeft, Ellipsis, HandHelping, MessageCircleQuestion, TriangleAlert, UserRoundPen, type LucideIcon } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { PRIORITY, type PriorityLevel } from "../../src/cases";
import type { TaskListSettings } from "../settings";
import "../library.css";

/** The order they are offered in; the words are case_tasks' own. */
export const TASK_ACTIONS = ["take", "ask", "reassign", "escalate", "follow_up", "release"] as const;
export type TaskAction = (typeof TASK_ACTIONS)[number];
const SAYS: Record<TaskAction, { label: string; done: string; failed: string; icon: LucideIcon }> = {
  take: { label: "Take", done: "Taken", failed: "Couldn't take the task.", icon: HandHelping },
  ask: { label: "Ask a colleague", done: "Asked", failed: "Couldn't ask about the task.", icon: MessageCircleQuestion },
  reassign: { label: "Reassign", done: "Reassigned", failed: "Couldn't reassign the task.", icon: UserRoundPen },
  escalate: { label: "Escalate", done: "Escalated", failed: "Couldn't escalate the task.", icon: TriangleAlert },
  follow_up: { label: "Follow up…", done: "Put aside", failed: "Couldn't set the follow-up.", icon: CalendarClock },
  release: { label: "Release", done: "Released", failed: "Couldn't release the task.", icon: CornerUpLeft },
};

export type Task = {
  id: string;
  name: string;
  /** Where its page is. */
  to: string;
  /** "MX-0001", and the site's name where it helps. */
  code: string;
  site?: string;
  stage?: string;
  due?: string | null;
  priority?: PriorityLevel | null;
  /** Who holds it; null: nobody yet. */
  holder?: string | null;
  mine?: boolean;
  /** Put aside until this day. */
  later?: string | null;
  /** What this person may do. One may return a promise: Take shows it busy, then done, and any that fails says so. */
  can?: Partial<Record<TaskAction, () => unknown>>;
};

const sayFailed = (action: TaskAction, e: unknown) => notifyError(e instanceof Error && e.message ? e.message : SAYS[action].failed);

/** Untaken and takeable: Take. Otherwise its page. */
export const mainAction = (t: Task): "take" | "open" => (t.can?.take && !t.holder ? "take" : "open");

const DONE_MS = 1600;
/** The task's one likely action as a button. */
export function TaskButton({ task, size = "sm", strong = false }: { task: Task; size?: "sm" | "md"; /** The view's one main button. */ strong?: boolean }) {
  const [state, setState] = useState<"idle" | "busy" | "done">("idle");
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  if (mainAction(task) === "open")
    return (
      <KitButton className="zl-task-button" kind={strong ? "main" : "go"} size={size} component={Link} to={task.to} aria-label={`Open ${task.name}, ${task.code}`}>
        Open
      </KitButton>
    );
  const take = async () => {
    setState("busy");
    try {
      await task.can?.take?.();
      setState("done");
      timer.current = setTimeout(() => setState("idle"), DONE_MS);
    } catch (e) {
      setState("idle");
      sayFailed("take", e);
    }
  };
  return (
    <KitButton className="zl-task-button" kind={strong ? "main" : "soft"} size={size} state={state} doneLabel={SAYS.take.done} onClick={() => void take()} aria-label={`${state === "done" ? "Taken:" : "Take"} ${task.name}, ${task.code}`}>
      {SAYS.take.label}
    </KitButton>
  );
}

/** Everything else a person may do to it. */
export function TaskMenu({ task }: { task: Task }) {
  const main = mainAction(task);
  const rest = TASK_ACTIONS.filter((a) => task.can?.[a] && a !== main);
  if (rest.length === 0 && main === "open") return null;
  const run = async (action: TaskAction) => {
    try {
      await task.can?.[action]?.();
    } catch (e) {
      sayFailed(action, e);
    }
  };
  return (
    <Menu position="bottom-end" withinPortal>
      <Menu.Target>
        <KitIconButton aria-label={`More for ${task.name}, ${task.code}`}>
          <Ellipsis size={18} aria-hidden />
        </KitIconButton>
      </Menu.Target>
      <Menu.Dropdown>
        {main !== "open" && (
          <Menu.Item component={Link} to={task.to}>
            Open
          </Menu.Item>
        )}
        {rest.map((a) => {
          const { label, icon: Icon } = SAYS[a];
          return (
            <Menu.Item key={a} leftSection={<Icon size={15} strokeWidth={1.8} aria-hidden />} onClick={() => void run(a)}>
              {label}
            </Menu.Item>
          );
        })}
      </Menu.Dropdown>
    </Menu>
  );
}

function Pills({ task: t, now }: { task: Task; now: number }) {
  const late = !!t.due && Date.parse(t.due) < now;
  return (
    <span className="zl-pills">
      {t.priority && t.priority !== "normal" && <StatusPill tone={PRIORITY[t.priority][0]}>{PRIORITY[t.priority][1]}</StatusPill>}
      {t.due && <StatusPill tone={late ? "closed" : "queued"}>{late ? "Overdue" : `Due ${dayText(t.due)}`}</StatusPill>}
    </span>
  );
}
const whereOf = (t: Task) => [t.code, t.site, t.stage].filter(Boolean).join(", ");
const holderOf = (t: Task) => (t.mine ? "With you" : t.holder ? `With ${t.holder}` : "Not taken");

/** A task across: what and where on the left, what matters and its buttons on the right, in columns that line up. */
export function TaskRow({ task: t, now }: { task: Task; now: number }) {
  return (
    <div className="zl-task" data-task={t.id}>
      <div className="zl-row-text">
        <strong>{t.name}</strong>
        <small>{whereOf(t)}</small>
      </div>
      <Pills task={t} now={now} />
      <span className="zl-task-do">
        <TaskButton task={t} />
        <TaskMenu task={t} />
      </span>
    </div>
  );
}

/** A task as a card: for the one to do next, or a few side by side. */
export function TaskCard({ task: t, now, strong = false }: { task: Task; now: number; strong?: boolean }) {
  return (
    <Lit className="zl-taskcard" aria-label={`${t.name}, ${t.code}`}>
      <div className="zl-between">
        <span className="zl-code">{t.code}</span>
        <Pills task={t} now={now} />
      </div>
      <div>
        <h3 className="zl-name">{t.name}</h3>
        <p className="zl-quiet">{[t.site, t.stage].filter(Boolean).join(", ")}</p>
      </div>
      <div className="zl-site-foot">
        <Text span size="sm" className="zl-push zl-quiet">
          {holderOf(t)}
        </Text>
        <TaskMenu task={t} />
        <TaskButton task={t} strong={strong} />
      </div>
    </Lit>
  );
}

/** Task cards side by side. `strong`: the first one's button is the view's main one. */
export function TaskCards({ tasks, now, strong = false }: { tasks: Task[]; now: number; strong?: boolean }) {
  return (
    <ul className="zl-cards" data-of="tasks">
      {tasks.map((t, i) => (
        <li key={t.id}>
          <TaskCard task={t} now={now} strong={strong && i === 0} />
        </li>
      ))}
    </ul>
  );
}

const byUrgency = (a: Task, b: Task) => {
  const rank = (t: Task) => ["urgent", "high", "normal", "low"].indexOf(t.priority ?? "normal");
  return rank(a) - rank(b) || (a.due ? Date.parse(a.due) : Infinity) - (b.due ? Date.parse(b.due) : Infinity);
};
/** The person's tasks: now or put aside for later, the most urgent first (task_inbox's own order). */
export function TaskList({ tasks, settings, now }: { tasks: Task[]; settings: TaskListSettings; now: number }) {
  const [when, setWhen] = useState("now");
  const [all, setAll] = useState(false);
  const isLater = (t: Task) => !!t.later && Date.parse(t.later) > now;
  const later = tasks.filter(isLater);
  const list = (when === "later" ? later : tasks.filter((t) => !isLater(t))).sort(byUrgency);
  const most = settings.most ?? 6;
  const shown = all ? list : list.slice(0, most);
  return (
    <Ground className="zl-list">
      <div className="zl-list-top">
        <h2 className="zl-heading">{settings.title ?? "My work"}</h2>
        <KitTabs
          size="sm"
          label="When"
          value={when}
          onChange={setWhen}
          tabs={[
            { key: "now", label: "Now", count: tasks.length - later.length },
            { key: "later", label: "Later", count: later.length },
          ]}
        />
      </div>
      {list.length === 0 && <p className="zl-none">{when === "later" ? "Nothing put aside for later." : "Nothing waiting for you."}</p>}
      {settings.view === "cards" ? (
        <TaskCards tasks={shown} now={now} />
      ) : (
        <ul className="zl-rows">
          {shown.map((t) => (
            <li key={t.id}>
              <TaskRow task={t} now={now} />
            </li>
          ))}
        </ul>
      )}
      {list.length > most && (
        <KitButton kind="line" size="sm" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${list.length}`}
        </KitButton>
      )}
    </Ground>
  );
}

import { SegmentedControl, Stack, Text, Timeline } from "@mantine/core";
import { useState } from "react";
import { useFieldHistory } from "../../src/FieldHistory";
import { Failed, flowOf, Loading, PRIORITY, rejectedText, startFieldText, WithCase, type CaseDetail, type PriorityLevel } from "../../src/cases";
import type { BlockProps } from "../../src/registry";
import type { FieldSchema } from "@zm/forms";
import { dateFormat, timeText } from "@zm/ui";

type CaseEvent = CaseDetail["events"][number];
const ENDS = { stage_started: "started", stage_done: "done", stage_closed: "closed" } as const;

const BREACHES = {
  approve: "Auto-approved",
  reject: "Auto-rejected",
  send_back: "Auto-sent back",
  outcome: "Answered",
  end_stage: "Stage ended",
  reject_case: "Case rejected",
  close_case: "Closed",
} as const;

// `keep` is only a settled choice (issue 367), never a repair; listed so every action has its words
const REPAIRS = { move: "Moved to", skip: "Skipped", reopen: "Reopened at", keep: "Kept at" } as const;

/** how a connector's step ended (issue 245) */
const CONNECTOR = { done: "done", refused: "refused: sent back to a person", by_hand: "done by hand" } as const;

const CONTROLS = { withdrawn: "Withdrawn", closed: "Closed", flow_changed: "Moved from", held: "Put on hold", resumed: "Resumed", archived: "Archived", restored: "Restored", junked: "Moved to Junk", unjunked: "Taken out of Junk" } as const;
const isControl = (kind: string): kind is keyof typeof CONTROLS => kind in CONTROLS;

/** "Changes" (S3-53): who changed which field and at which step, without values. */
function Changes({ code }: { code: string }) {
  const found = useFieldHistory(code, undefined);
  if (found.isPending) return <Loading />;
  if (found.isError) return <Failed message="Couldn't load the changes." onRetry={() => void found.refetch()} />;
  return (
    <Timeline role="list" aria-label="Changes" bulletSize={12} lineWidth={2}>
      {found.data.map((e, i) => (
        <Timeline.Item key={i} role="listitem" title={`${e.by_name ?? "The system"} changed ${e.label}${e.step_name ? ` at ${e.step_name}` : ""}`}>
          <Text size="sm" c="dimmed">
            <time dateTime={e.at}>{timeText(e.at)}</time>
          </Text>
        </Timeline.Item>
      ))}
    </Timeline>
  );
}

/** case_activity v1 (S2-29, #94): the case's events from `GET /app/cases/{code}`, oldest first:
 * what, who and when; the API sends no values (a reassignment's names only to those who may see
 * the person field). */
export function CaseActivity({ ui, page }: BlockProps) {
  const flow = flowOf(ui, page.flow);
  const stageName = (key: string | null | undefined) => flow?.stages.find((s) => s.key === key)?.name ?? key;
  // a corrected field's schema, from the case's sections (a step form's field isn't on the start form), so its values
  // read by type (S3-55)
  const fieldOf = (c: CaseDetail, key: string) => c.sections.flatMap((s) => s.fields).find((f) => f.key === key);
  const title = (e: CaseEvent, label: string, c: CaseDetail) => {
    if (e.kind === "created") return `${label} created`;
    if (e.kind === "submitted") return `${e.task_name ?? e.task} ${e.connector ? CONNECTOR[e.connector] : "submitted"}`;
    // S3-12: names only when the user may see the person field; else just that it moved
    // issue 423: a step the client admin gave someone or offered to a team carries the admin's reason
    if (e.kind === "reassigned")
      return `${e.task_name ?? e.task} reassigned${e.to_name ? ` ${e.from_name ? `from ${e.from_name} ` : ""}to ${e.to_name}` : ""}${e.action === "later_steps" ? ", later steps too" : ""}${e.reason ? `: ${e.reason}` : ""}`;
    if (e.kind === "repaired" && e.action === "step") return `Reopened ${e.label ?? "a step"} in ${stageName(e.stage)}${e.reason ? `: ${e.reason}` : ""}`;
    if (e.kind === "repaired") return `${REPAIRS[e.action === "skip" || e.action === "reopen" || e.action === "keep" ? e.action : "move"]} ${stageName(e.stage)}${e.reason ? `: ${e.reason}` : ""}`;
    // S3-61: "Rent corrected from 120000 to 12000 by Asha: typo in LOI"; no values when the field is hidden from the user
    if (e.kind === "corrected") {
      const key = e.field ?? "";
      const f = fieldOf(c, key);
      const text = (v: unknown) => startFieldText(flow, key, v, f?.property as FieldSchema | null | undefined, f?.type);
      const values = e.old !== null && e.old !== undefined && e.new !== null && e.new !== undefined ? ` from ${text(e.old)} to ${text(e.new)}` : "";
      return `${e.label ?? key} corrected${values}${e.by_name ? ` by ${e.by_name}` : ""}${e.reason ? `: ${e.reason}` : ""}`;
    }
    if (e.kind === "sla_breach") {
      const did = BREACHES[e.outcome ?? "close_case"] + (e.outcome === "outcome" && e.label ? ` “${e.label}”` : "");
      return `${did} after SLA: ${e.task_name ?? e.task}${e.reason ? `. ${e.reason}` : ""}`;
    }
    // issue 516: a deadline that only told someone
    if (e.kind === "deadline_notice") return `${e.task_name ?? e.task} still open: ${e.to_name ?? "someone"} told`;
    if (e.kind === "rejected") return rejectedText(e, c.stages);
    // issue 220: withdraw, hold and resume, with the reason when one was given
    if (e.kind === "flow_changed") return `${CONTROLS[e.kind]} ${e.reason ?? "another flow"}`; // issue 526: "Old to New, Legal: why"
    if (isControl(e.kind)) return `${CONTROLS[e.kind]}${e.reason ? `: ${e.reason}` : ""}`;
    // issue 248: an escalation by hand (the step stays open) and a broadcast step
    // issue 463: one its SLA made has nobody behind it; the person is left out for whoever may not know them
    if (e.kind === "escalated" && !e.by)
      return `${e.task_name ?? e.task} ${e.action === "handover" ? "handed over" : "escalated"} automatically${e.to_name ? ` to ${e.to_name}` : ""}`;
    // issue 506: by hand, a flow may hand the step over instead of asking for a note
    if (e.kind === "escalated") return `${e.task_name ?? e.task} ${e.action === "handover" ? "handed over" : "escalated"} to ${e.to_name ?? "the next level"}${e.by_name ? ` by ${e.by_name}` : ""}${e.reason ? `: ${e.reason}` : ""}`;
    // issue 558: by a person, with a reason, or (nobody in `by`) by a value the flow's rule reads
    if (e.kind === "priority") {
      const level = (v: unknown) => PRIORITY[v as PriorityLevel][1];
      const who = `${e.by_name ? ` by ${e.by_name}` : ""}${e.reason ? `: ${e.reason}` : ""}`;
      if (e.action === "by_rule") return `Priority back to its rule (${level(e.new)})${who}`;
      if (e.old === e.new) return `Priority kept at ${level(e.new)}${who}`;
      return `Priority changed from ${level(e.old)} to ${level(e.new)}${e.by ? who : " by its rule"}`;
    }
    // issue 500: a question to a colleague; who asked and who answered is the line under it. No question or answer text
    if (e.kind === "help_asked") return `${e.task_name ?? e.task}: ${e.to_name ?? "a colleague"} asked to help`;
    if (e.kind === "help_answered") return `${e.task_name ?? e.task}: ${e.to_name ? `${e.to_name}'s ` : ""}question answered`;
    // issue 367: the owner's choice on a move with changed decisions; a reopen reads as done only once the worker
    // says so (`reason`): before, or when it failed, as asked
    if (e.kind === "settled") {
      const moved = `Moved to ${e.label ?? "a new release"}`;
      if (e.action === "ask") return `${moved}: the approvals it was done without are asked for`; // issue 844
      if (e.action !== "reopen") return `${moved}: its changed decisions kept as they were`;
      if (e.reason === "Reopened") return `${moved}: ${stageName(e.stage)} reopened for its changed decisions`;
      return `${moved}: reopening ${stageName(e.stage)} asked for its changed decisions${e.reason ? ` (${e.reason})` : ""}`;
    }
    // issue 424: details a newer release required of the moved case, filled in or waived; issue 844: an approval, refused or waived
    if (e.kind === "details")
      return e.action === "waived" || e.action === "refused"
        ? `${e.label ?? "Missing details"} ${e.action}${e.by_name ? ` by ${e.by_name}` : ""}${e.reason ? `: ${e.reason}` : ""}`
        : `Missing details filled in: ${e.label ?? ""}`;
    // issue 720: more time for a step, its due dates before and after
    if (e.kind === "more_time") {
      const day = (at: unknown) => dateFormat({ day: "numeric", month: "short" }).format(new Date(String(at)));
      const why = e.reason ? `: ${e.reason}` : "";
      if (e.action === "asked") return `${e.task_name}: more time asked, until ${day(e.new)}${why}`;
      if (e.action === "refused") return `${e.task_name}: no more time${why}`;
      if (e.action === "too_late") return `${e.task_name}: more time came too late, it had ended`;
      return `${e.task_name}: due ${day(e.new)}, was ${day(e.old)}${why}`;
    }
    // issue 775: who let the case go on is the line under it
    if (e.kind === "went_on") return `Went on without ${e.label} (${e.task_name})${e.reason ? `: ${e.reason}` : ""}`;
    if (e.kind === "broadcast") return `${e.label ?? "A step"} sent to ${stageName(e.stage)}${e.by_name ? ` by ${e.by_name}` : ""}`;
    // issue 247: a finished stage's cleanup, run as the case closes
    if (e.kind === "cleanup_started" || e.kind === "cleanup_done") return `Cleanup of ${stageName(e.stage)} ${e.kind === "cleanup_done" ? "done" : "started"}`;
    return `${stageName(e.stage)} ${ENDS[e.kind]}`;
  };
  const [view, setView] = useState<"All" | "Changes">("All");
  return (
    <WithCase ui={ui} page={page}>
      {(c, label) => (
        <Stack gap="md">
          <SegmentedControl aria-label="Activity filter" data={["All", "Changes"]} value={view} onChange={(v) => setView(v === "Changes" ? "Changes" : "All")} />
          {view === "Changes" ? (
            <Changes code={c.code} />
          ) : (
            <Timeline role="list" aria-label="Activity" bulletSize={12} lineWidth={2}>
              {c.events.map((e, i) => (
                <Timeline.Item key={i} role="listitem" title={title(e, label, c)}>
                  <Text size="sm" c="dimmed">
                    {e.by_name && `${e.by_name} · `}
                    {e.deadline && `By the system, deadline ${e.deadline} · `}
                    <time dateTime={e.at}>{timeText(e.at)}</time>
                  </Text>
                </Timeline.Item>
              ))}
            </Timeline>
          )}
        </Stack>
      )}
    </WithCase>
  );
}

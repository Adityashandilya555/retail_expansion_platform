"""Approvals (#52, S2-11): reject reasons, a choice of where to send back, and chain progress.

An approval is a chain of steps the compiler adds after a task (`zm_compiler.compile.approvals`):
step `<task>__appr_<dept>_L<n>` (a repeat gets `_<i>`), each with outcome `approve`, `reject`
(if allowed) and `send_back`, or, when the approval lists several targets, `send_back__<task>`
for each (S3-D6). A decision is its submission (S3-D5): outcome, comment and, for a rejection
with reasons, `app.submissions.reason`.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from zm_api.errors import FieldError, FormInvalid
from zm_schema import approvals as policy
from zm_schema import flat_stages
from zm_schema.blocks import blocks_in, stage_steps, tasks_in
from zm_schema.semantics import REJECTS

SEND_BACK = "send_back"
SEND_BACK_TO = "send_back__"
LABELS = {"approve": "Approve", "send_back": "Send back", "reject": "Reject"}


def _tasks(workflow: Mapping[str, Any]) -> Iterable[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Each task with the tasks of its stage."""
    for flow in workflow.get("flows", []):
        for stage in flat_stages(workflow, flow):
            found = list(tasks_in(stage_steps(stage)))
            for t in found:
                yield t, found


def step_ids(task: Mapping[str, Any]) -> list[str]:
    """The approval steps of `task`, in chain order, named as the compiler names them."""
    return policy.step_ids(task["id"], (task.get("approval") or {}).get("chain", []))


@dataclass(frozen=True)
class Step:
    """An approval step: the task it approves, its stage's tasks, and the chain's step ids."""

    task: dict[str, Any]
    stage_tasks: list[dict[str, Any]]
    ids: list[str]
    rules: dict[str, str] = field(default_factory=dict)
    """Each rule table's name by key (#228), for a rule approver's name."""
    roles: dict[str, str] = field(default_factory=dict)
    """Each role's name by key (issue 509), for a role approver's name."""

    @property
    def approval(self) -> dict[str, Any]:
        return self.task["approval"]

    @property
    def reasons(self) -> list[dict[str, str]]:
        return list(self.approval.get("reject_reasons") or [])

    def targets(self) -> list[dict[str, str]]:
        """Where Send back can go, with each task's name."""
        back = self.approval.get("send_back_to") or self.task["id"]
        names = {t["id"]: t["name"] for t in self.stage_tasks}
        return [
            {"task_id": b, "name": names.get(b, b)}
            for b in ([back] if isinstance(back, str) else back)
        ]


def step_of(workflow: Mapping[str, Any], task_def_key: str) -> Step | None:
    """The approval `task_def_key` is a step of; None for any other task."""
    base, sep, _ = task_def_key.partition("__appr_")
    if not sep:
        return None
    for t, stage_tasks in _tasks(workflow):
        if t["id"] == base and t.get("approval"):
            ids = step_ids(t)
            rules = {k: r["name"] for k, r in (workflow.get("rules") or {}).items()}
            roles = {r["key"]: r["name"] for r in workflow["org"].get("roles") or []}
            return Step(t, stage_tasks, ids, rules, roles) if task_def_key in ids else None
    return None


def decides(workflow: Mapping[str, Any], task_def_key: str) -> bool:
    """Whether the task is a decision: an approval step, or a step with two buttons or more."""
    if step_of(workflow, task_def_key):
        return True
    task = next((t for t, _ in _tasks(workflow) if t["id"] == task_def_key), {})
    return len(task.get("outcomes") or []) > 1


def kept_apart(workflow: Mapping[str, Any], task_def_key: str) -> list[dict[str, Any]]:
    """The steps whose doers may not do the task (`not_done_by`, issue 504); none for an approval's
    step, which has its own separation of duties."""
    sent = [b["step"] for f in workflow.get("flows", []) for b in f.get("broadcasts") or []]
    steps = {t["id"]: t for t in [*(t for t, _ in _tasks(workflow)), *sent]}
    return [steps[k] for k in steps.get(task_def_key, {}).get("not_done_by") or [] if k in steps]


def standing_on(
    workflow: Mapping[str, Any], flow_key: str, task_def_key: str
) -> list[tuple[str, dict[str, Any], bool]]:
    """The steps of the flow's other stages that are `not_done_by` whoever does the task, each with
    its stage's key and whether it is done for each item of a list. Reopened on its own, the task
    comes after such a step, which may not come again (`tasks._barred`); one of the task's own
    stage always does. A sub-flow's isn't told."""
    flow = next((f for f in workflow.get("flows", []) if f["key"] == flow_key), {})
    out = []
    for stage in flow.get("stages", []):
        if "use" in stage:
            continue
        found = list(tasks_in(stage_steps(stage)))
        if any(t["id"] == task_def_key for t in found):
            continue
        loops = [b for b in blocks_in(stage_steps(stage)) if "for_each" in b]
        looped = {t["id"] for t in tasks_in(loops)}
        out += [
            (stage["key"], t, t["id"] in looped)
            for t in found
            if task_def_key in (t.get("not_done_by") or [])
        ]
    return out


def _button(
    workflow: Mapping[str, Any], task_def_key: str, outcome: str | None
) -> dict[str, Any] | None:
    """The outcome button of a task (not an approval's step) that `outcome` names."""
    for t, _ in _tasks(workflow):
        if t["id"] == task_def_key:
            return next((o for o in t.get("outcomes") or [] if o["id"] == outcome), None)
    return None


def reject_reasons(
    workflow: Mapping[str, Any], task_def_key: str, outcome: str | None
) -> list[dict[str, str]] | None:
    """The reasons a decision may give, if it is a rejection: an approval's reject, or a button
    that rejects the case or its stage (issue 552). None for any other decision."""
    step = step_of(workflow, task_def_key)
    if step is not None:
        return step.reasons if outcome == "reject" else None
    button = _button(workflow, task_def_key, outcome)
    if button is None or button.get("to") not in REJECTS:
        return None
    return list(button.get("reject_reasons") or [])


def rejects_case(workflow: Mapping[str, Any], task_def_key: str, outcome: str | None) -> bool:
    """Whether the decision rejects the whole case (issue 552), as its release says."""
    step = step_of(workflow, task_def_key)
    if step is None:
        return (_button(workflow, task_def_key, outcome) or {}).get("to") == "@reject"
    on_reject = policy.on_reject(step.approval, workflow.get("schema_version"))
    return outcome == "reject" and on_reject == "reject_case"


def rejects(workflow: Mapping[str, Any], task_def_key: str, outcome: str | None) -> bool:
    """Whether the decision rejects the whole case or its stage (issue 552). An approval's reject
    of its stage only counts where its release says what the `others` do: the history of a case on
    an older one stays as it was."""
    step = step_of(workflow, task_def_key)
    if step is None:
        return (_button(workflow, task_def_key, outcome) or {}).get("to") in REJECTS
    on_reject = policy.on_reject(step.approval, workflow.get("schema_version"))
    ends = on_reject == "reject_case" or (on_reject == "end_stage" and step.approval.get("others"))
    return outcome == "reject" and bool(ends)


def rejects_stage(workflow: Mapping[str, Any], task_def_key: str, outcome: str | None) -> bool:
    """Whether the decision rejects its stage only, and the case goes on."""
    step = step_of(workflow, task_def_key)
    if step is None:
        return (_button(workflow, task_def_key, outcome) or {}).get("to") == "@reject_stage"
    on_reject = policy.on_reject(step.approval, workflow.get("schema_version"))
    return outcome == "reject" and on_reject == "end_stage"


def ends_case(workflow: Mapping[str, Any], task_def_key: str, outcome: str | None) -> bool:
    """Whether the decision ended the case early: rejected it or closed it."""
    step = step_of(workflow, task_def_key)
    if step is None:
        to = (_button(workflow, task_def_key, outcome) or {}).get("to")
        return to in ("@reject", "@close")
    on_reject = policy.on_reject(step.approval, workflow.get("schema_version"))
    return outcome == "reject" and on_reject in ("reject_case", "close_case")


def check_reason(
    workflow: Mapping[str, Any], task_def_key: str, outcome: str | None, reason: str | None
) -> None:
    """A rejection with reasons needs one of them; nothing else takes a reason (422)."""
    reasons = reject_reasons(workflow, task_def_key, outcome)
    if reason is not None and reasons is None:
        raise FormInvalid([FieldError(path="/reason", message="Only a rejection takes a reason")])
    if not reasons:
        return
    if reason is None:
        raise FormInvalid([FieldError(path="/reason", message="Pick a reason")])
    if reason not in {r["id"] for r in reasons}:
        raise FormInvalid([FieldError(path="/reason", message="Not one of this step's reasons")])


def goes_back_over(workflow: Mapping[str, Any], by: str, outcome: str | None, key: str) -> bool:
    """Whether step `by` can have sent the case back to step `key`, or to one before it that leads
    to it again (issue 474): an approval whose `outcome` was a send back, or a
    reject that goes back to a task (`on_reject: {to}`), or a task with a route to
    an earlier step. A send back in another lane doesn't pass over `key`."""
    base = by.partition("__appr_")[0]
    for t, stage_tasks in _tasks(workflow):
        order = [x["id"] for x in stage_tasks]
        if t["id"] != base or key not in order:
            continue
        step = step_of(workflow, by)
        if step is None:
            to = [r["to"] for r in t.get("route") or []]
        elif status_of(outcome) == "rejected":
            on_reject = step.approval.get("on_reject")
            to = [on_reject["to"]] if isinstance(on_reject, Mapping) else []
        elif status_of(outcome) != "sent_back":
            to = []
        elif (outcome or "").startswith(SEND_BACK_TO):
            to = [(outcome or "").removeprefix(SEND_BACK_TO)]
        else:
            to = [step.targets()[0]["task_id"]]
        at = order.index(key)
        return any(x in order and order.index(x) <= at <= order.index(base) for x in to)
    return False


Status = Literal["approved", "pending", "sent_back", "rejected", "skipped"]


@dataclass(frozen=True)
class Link:
    name: str
    """Who approves, in words: "Legal L2", "One level above the initiator", a field's label."""
    department: str | None
    department_name: str | None
    level: int | None
    status: Status
    by: UUID | None = None
    by_name: str | None = None
    at: datetime | None = None


def status_of(outcome: str | None) -> Status:
    if outcome == "approve":
        return "approved"
    if outcome == "reject":
        return "rejected"
    if outcome == SEND_BACK or (outcome or "").startswith(SEND_BACK_TO):
        return "sent_back"
    return "pending"


def approver_name(
    link: Mapping[str, Any],
    names: Mapping[str, str],
    fields: Mapping[str, str],
    rules: Mapping[str, str] | None = None,
    roles: Mapping[str, str] | None = None,
) -> str:
    """Who approves, in words; not the step's own name (`cases.task_name`)."""
    a = policy.approver(link)
    if "manager_of" in a:  # issue 256
        whose = (
            "the initiator"
            if a["manager_of"] == "initiator"
            else fields.get(a["manager_of"], a["manager_of"])
        )
        return f"Manager of {whose}" if a.get("up", 1) == 1 else f"Manager's manager of {whose}"
    if "region_from" in a:  # issue 256
        name = names.get(a["department"], a["department"])
        return f"{name} L{a['level']} of the {fields.get(a['region_from'], a['region_from'])}"
    if "department" in a:
        above = " or above" if a.get("or_above") else ""  # issue 502
        return f"{names.get(a['department'], a['department'])} L{a['level']}{above}"
    if "relative" in a:
        up = int(a["up"])
        return "One level above the initiator" if up == 1 else f"{up} levels above the initiator"
    if "rule" in a:  # issue 228: the group a rule table gave
        return f"Chosen by {(rules or {}).get(a['rule'], a['rule'])}"
    if "role" in a:  # issue 509
        return (roles or {}).get(a["role"], a["role"])
    return fields.get(a["from_field"], a["from_field"])


def this_round(step: Step, decisions: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The decisions after the approved task's last submission: a send back, and the task
    again, starts a new round."""
    seen = list(decisions)
    starts = [i for i, d in enumerate(seen) if d["task_def_key"] == step.task["id"]]
    return seen[starts[-1] + 1 :] if starts else seen


def ends_step(
    step: Step, key: str, decisions: Iterable[Mapping[str, Any]], submission_id: Any
) -> bool:
    """Issue 218: whether approval `submission_id` on step `key` ends it: always for mode one;
    for an N-of-M step only the round's k-th approval (the engine then closes the others). An
    approval still `pending` (the engine hasn't taken it, and may refuse it) doesn't count
    before this one."""
    link = step.approval["chain"][step.ids.index(key)]
    if policy.mode(link) == "one":
        return True
    approves = [
        d["id"]
        for d in this_round(step, decisions)
        if d["task_def_key"] == key
        and d["outcome"] == "approve"
        and (d["id"] == submission_id or d.get("status") != "pending")
    ]
    return submission_id in approves and approves.index(submission_id) == policy.needed(link) - 1


def chain(
    step: Step,
    decisions: Iterable[Mapping[str, Any]],
    names: Mapping[str, str] | None = None,
    fields: Mapping[str, str] | None = None,
    current_step: str | None = None,
) -> list[Link]:
    """Each approver's state in the current round: the decisions after the approved task's last
    submission (a send back, and the task again, starts a new round). An N-of-M step (issue 218)
    is pending until its k-th approval or its first other decision. `decisions`: the case's
    submissions the engine took or may have taken (not failed), oldest first, with
    `task_def_key`, `outcome`, `submitted_by`, `name`, `created_at`. `current_step`: the open
    step, so the conditional steps before it that were never decided show as skipped."""
    links = step.approval["chain"]
    current = this_round(step, decisions)
    latest: dict[str, Mapping[str, Any]] = {}
    for aid, link in zip(step.ids, links, strict=True):
        mine = [d for d in current if d["task_def_key"] == aid]
        if mine and policy.mode(link) == "one":
            latest[aid] = mine[-1]
            continue
        approves = [d for d in mine if d["outcome"] == "approve"]
        ending = next((d for d in mine if d["outcome"] != "approve"), None)
        if ending is None and len(approves) >= policy.needed(link):
            ending = approves[policy.needed(link) - 1]  # issue 218: decided at the k-th approve
        if ending is not None:
            latest[aid] = ending
    reached = step.ids.index(current_step) if current_step in step.ids else 0
    out = []
    for i, (aid, link) in enumerate(zip(step.ids, links, strict=True)):
        d = latest.get(aid)
        fixed = policy.dept_level(link)
        status: Status = status_of(d["outcome"]) if d else "pending"
        # a conditional step (#217) a later one already decided past was skipped
        if (
            d is None
            and link.get("when")
            and (i < reached or any(x in latest for x in step.ids[i + 1 :]))
        ):
            status = "skipped"
        out.append(
            Link(
                name=approver_name(link, names or {}, fields or {}, step.rules, step.roles),
                department=fixed["department"] if fixed else None,
                department_name=(names or {}).get(fixed["department"]) if fixed else None,
                level=fixed["level"] if fixed else None,
                status=status,
                by=d["submitted_by"] if d else None,
                by_name=d["name"] if d else None,
                at=d["created_at"] if d else None,
            )
        )
    return out


CONNECTOR_LABELS = {"done": "Done", "refused": "Refused", "by_hand": "Done by hand"}
"""A connector step's outcomes (#245, `zm_api.connections`)."""


def outcome_label(
    workflow: Mapping[str, Any], task_def_key: str, outcome: str | None
) -> str | None:
    """How the case history names a decision: an approval's outcomes as the compiler labels them
    ("Send back to Due diligence"), a task's own outcomes by their label."""
    if outcome is None:
        return None
    step = step_of(workflow, task_def_key)
    if step is not None:
        if outcome.startswith(SEND_BACK_TO):
            target = outcome.removeprefix(SEND_BACK_TO)
            name = next((t["name"] for t in step.targets() if t["task_id"] == target), target)
            return f"Send back to {name}"
        return LABELS.get(outcome, outcome)
    for t, _ in _tasks(workflow):
        if t["id"] == task_def_key:
            return next((o["label"] for o in t.get("outcomes", []) if o["id"] == outcome), outcome)
    return CONNECTOR_LABELS.get(outcome, outcome)


def reason_label(
    workflow: Mapping[str, Any], task_def_key: str, outcome: str | None, reason: str | None
) -> str | None:
    if reason is None:
        return None
    reasons = reject_reasons(workflow, task_def_key, outcome) or []
    return next((r["label"] for r in reasons if r["id"] == reason), reason)

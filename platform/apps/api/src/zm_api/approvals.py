"""Approvals (#52, S2-11): reject reasons, a choice of where to send back, and chain progress.

An approval is a chain of steps the compiler adds after a task (`zm_compiler.compile.approvals`):
step `<task>__appr_<dept>_L<n>` (a repeat gets `_<i>`), each with outcome `approve`, `reject`
(if allowed) and `send_back`, or, when the approval lists several targets, `send_back__<task>`
for each (S3-D6). A decision is its submission (S3-D5): outcome, comment and, for a rejection
with reasons, `app.submissions.reason`.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from zm_api.errors import FieldError, FormInvalid
from zm_schema import flat_stages

SEND_BACK = "send_back"
SEND_BACK_TO = "send_back__"
LABELS = {"approve": "Approve", "send_back": "Send back", "reject": "Reject"}


def _tasks(workflow: Mapping[str, Any]) -> Iterable[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Each task with the tasks of its stage."""
    for flow in workflow.get("flows", []):
        for stage in flat_stages(workflow, flow):
            found = [
                t
                for item in stage["tasks"]
                for t in item.get("parallel", [item])
                if "start_case" not in t
            ]
            for t in found:
                yield t, found


def step_ids(task: Mapping[str, Any]) -> list[str]:
    """The approval steps of `task`, in chain order, named as the compiler names them."""
    ids: list[str] = []
    for i, link in enumerate((task.get("approval") or {}).get("chain", [])):
        aid = f"{task['id']}__appr_{link['department']}_L{link['level']}"
        ids.append(aid if aid not in ids else f"{aid}_{i}")
    return ids


@dataclass(frozen=True)
class Step:
    """An approval step: the task it approves, its stage's tasks, and the chain's step ids."""

    task: dict[str, Any]
    stage_tasks: list[dict[str, Any]]
    ids: list[str]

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
            return Step(t, stage_tasks, ids) if task_def_key in ids else None
    return None


def check_reason(step: Step | None, outcome: str | None, reason: str | None) -> None:
    """A rejection with reasons needs one of them; nothing else takes a reason (422)."""
    if reason is not None and (step is None or outcome != "reject"):
        raise FormInvalid([FieldError(path="/reason", message="Only a rejection takes a reason")])
    if step is None or outcome != "reject" or not step.reasons:
        return
    if reason is None:
        raise FormInvalid([FieldError(path="/reason", message="Pick a reason")])
    if reason not in {r["id"] for r in step.reasons}:
        raise FormInvalid(
            [FieldError(path="/reason", message="Not one of this approval's reasons")]
        )


Status = Literal["approved", "pending", "sent_back", "rejected"]


@dataclass(frozen=True)
class Link:
    department: str
    department_name: str
    level: int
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


def chain(
    step: Step, decisions: Iterable[Mapping[str, Any]], names: Mapping[str, str] | None = None
) -> list[Link]:
    """Each approver's state in the current round: the decisions after the approved task's last
    submission (a send back, and the task again, starts a new round). `decisions`: the case's
    submissions the engine took or may have taken (not failed), oldest first, with
    `task_def_key`, `outcome`, `submitted_by`, `name`, `created_at`."""
    seen = list(decisions)
    starts = [i for i, d in enumerate(seen) if d["task_def_key"] == step.task["id"]]
    current = seen[starts[-1] + 1 :] if starts else seen
    latest = {d["task_def_key"]: d for d in current if d["task_def_key"] in step.ids}
    out = []
    for aid, link in zip(step.ids, step.approval["chain"], strict=True):
        d = latest.get(aid)
        out.append(
            Link(
                department=link["department"],
                department_name=(names or {}).get(link["department"], link["department"]),
                level=link["level"],
                status=status_of(d["outcome"]) if d else "pending",
                by=d["submitted_by"] if d else None,
                by_name=d["name"] if d else None,
                at=d["created_at"] if d else None,
            )
        )
    return out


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
    return outcome


def reason_label(workflow: Mapping[str, Any], task_def_key: str, reason: str | None) -> str | None:
    if reason is None:
        return None
    step = step_of(workflow, task_def_key)
    reasons = {r["id"]: r["label"] for r in (step.reasons if step else [])}
    return reasons.get(reason, reason)

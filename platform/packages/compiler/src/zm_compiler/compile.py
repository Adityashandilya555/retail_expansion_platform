"""`workflow.json` → `Release` (#19, S1-08a), ported from the prototype's compiler
(`compile_main` :408, `compile_module` :352, `add_task` :379 in platform/prototype/matrix.py).

Pure and deterministic: no network, no clock, and the same document gives byte-identical output.
"""

import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from zm_compiler.bpmn import CompileError, End, Proc, set_var
from zm_compiler.conditions import fields_read, juel
from zm_compiler.dmn import decision_key, dmn
from zm_compiler.forms import build_form
from zm_compiler.release import FormSpec, Group, Release, document
from zm_schema import WorkflowV1, flat_stage_models, formula, group_id, role_group, validate
from zm_schema.approvals import approver_levels, manager_var, step_ids, step_name, up_var
from zm_schema.blocks import ask_id, blocks_in, count_var, stage_steps, steps_in, sum_var
from zm_schema.conditions import MAX_ENGINE_TEXT, TEXT, asks_for, limit_var, reads_today, turns_on
from zm_schema.formula import parse, references
from zm_schema.groups import did_var, level_groups, region_group
from zm_schema.models import (
    PRIORITY_VALUES,
    AnyTrigger,
    ApprovalStep,
    Breach,
    Broadcast,
    Calendar,
    Cell,
    Condition,
    Decision,
    DeptLevel,
    DueField,
    Escalation,
    FieldApprover,
    FieldAssignee,
    FieldDef,
    FieldPerformer,
    FieldValidate,
    Flow,
    ForEachBlock,
    Form,
    InitiatorPerformer,
    IntegrationStep,
    LegacyRule,
    LevelPerformer,
    ManagerApprover,
    NotMetReject,
    OpensStage,
    Option,
    Outcome,
    Parallel,
    PeopleFromFieldPerformer,
    PriorityRule,
    RegionApprover,
    RejectTo,
    RelativeApprover,
    RoleApprover,
    RolePerformer,
    RuleApprover,
    RuleStep,
    RuleTable,
    Section,
    Sla,
    Stage,
    StageItem,
    StartCaseStep,
    StepRef,
    SubflowUse,
    Task,
    TimeoutTo,
    Trigger,
    WaitStep,
    Watch,
    after_any,
    after_key,
    after_keys,
    after_needs,
    after_step,
    after_triggers,
    gated,
)
from zm_schema.rules import default_row, found_var, input_type, person_var
from zm_schema.rules import var as rule_var
from zm_schema.semantics import (
    BROADCAST_PREFIX,
    ESCALATE_MESSAGE,
    ESCALATE_NODE,
    ESCALATION_TASK,
    FIELD_KEY,
    GROUP_ID,
    Place,
    ancestors,
    breaches,
    broadcast_message,
    comes_after,
    duration_seconds,
    skips_unruled,
    sla_at,
    sla_later,
    sla_offset,
    stage_fills,
    stage_items,
    stage_tasks,
    step_order,
    watch_end,
    watch_flag,
    watch_node,
    watch_start,
    watched_fields,
)

SLUG = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
IDENT = re.compile(r"\b[a-z][a-z0-9_]*\b")
Ending = Literal["closed", "rejected"]
CLOSED = End("Closed", error="CLOSED")
REJECTED = End("Rejected", error="REJECTED")
"""Issue 552: thrown by a step that rejects the case, caught as a close is."""
CLOSING = [("stage", "Closing (cleanup)")]
"""Issue 247: what the case shows while its finished stages' cleanup runs."""


def _read(filled: Iterable[str], rule_fields: Collection[str]) -> list[str]:
    """What the engine needs of the fields a step or an event fills: a value, or a person's groups
    (issue 498), a rule reads."""
    return [n for f in filled for n in (f, person_var(f)) if n in rule_fields]


ENDS_CASE = ("reject_case", "close_case")
"""The `on_reject`s that end the whole case, so set no stage result."""


ENDINGS = ("@reject", "@close", "@reject_stage")
"""The `to`s of a route whose taking the engine's history must tell (`route_end`)."""


def send_back_outcome(task_id: str) -> str:
    """The outcome of sending an approval back to one of several targets (#52)."""
    return f"send_back__{task_id}"


BREACH_COMMENTS = {
    "approve": "Auto-approved after SLA",
    "reject": "Auto-rejected after SLA",
    "send_back": "Auto-sent back after SLA",
    "outcome": "Auto-answered after SLA",
}

APPROVAL_OUTCOMES = {
    "approve": "Approve",
    "send_back": "Send back",
    "reject": "Reject",
}


START_CASE_TOPIC = "zm-start-case"
RULE_TOPIC = "zm-rule-result"
"""Issue 557: the worker writes what a collecting rule table found to its field."""


def connector_topic(connector: str) -> str:
    """The external-task topic of a connector's steps (#245)."""
    return f"zm.{connector}"


def connector_error(connector: str) -> str:
    """The BPMN error the worker reports when the other side refuses the data."""
    return f"ZM_{connector}_FAILED"


ROOT = "execution.getProcessEngineServices().getRuntimeService()"
"""Reads and sets a variable of the case's main instance from a stage's (issue 249)."""


def child_done_message(step_id: str) -> str:
    """The message a worker correlates when the case a waiting step opened has ended (#223)."""
    return f"zm_child_done__{step_id}"


def milestone_flag(ref: StepRef) -> str:
    """The variable a milestone (#409) sets on the case's main instance, once. One that needs
    success (issue 546) has a name of its own: in a for-each it takes every item, while `ended`
    keeps what the mark of a release before v9 says, the first item's."""
    mark = "zm_ms" if ref.needs == "ended" else "zm_ok"
    return f"{mark}_{ref.step}" + (f"__{ref.outcome}" if ref.outcome else "")


UNDOABLE = "undoable-"
"""Before a stage's key (issue 525): the activity that registers its cleanup with the case."""


def undo_marks(stage: str, undoes: Iterable[str | None]) -> list[str]:
    """What says whether each cleanup step of `stage` has something to undo (issue 525): a variable
    of the case's main instance, set when the step it `undoes` is done, or, for one that names
    none, when the stage has finished. The cleanup takes the marks, so nothing is undone twice.
    Empty when no step names one: the stage's cleanup then runs whole, for each finished run."""
    steps = list(undoes)
    if not any(steps):
        return []
    return [f"zm_did_{s}" if s else f"zm_did__{stage}" for s in steps]  # no id starts with "_"


def cleanup_marks(stage: Mapping[str, Any]) -> list[str]:
    """`undo_marks` of a stored release's stage."""
    return undo_marks(stage["key"], (c.get("undoes") for c in stage.get("cleanup") or []))


def _marks(stage: Stage) -> list[str]:
    """`undo_marks` of a stage."""
    return undo_marks(stage.key, (c.undoes for c in stage.cleanup))


def step_ref(entry: Mapping[str, Any], version: Any) -> StepRef:
    """A step trigger of a stored release, with what it needs by the release's `schema_version`."""
    return StepRef.model_validate({**entry, "needs": after_needs(entry, version)})


def _count(conditions: Iterable[str], n: int) -> str:
    """The condition that at least `n` of `conditions` hold (issue 547)."""
    of = list(conditions)
    if n == 1 or n == len(of):
        return f"({(' || ' if n == 1 else ' && ').join(of)})"
    return f"({' + '.join(f'({c} ? 1 : 0)' for c in of)} >= {n})"


@dataclass(frozen=True)
class Marks:
    """How a gate reads what its triggers left on the case: a stage's gate, which is in the process
    that holds the marks."""

    def has(self, variable: str, value: str) -> str:
        """Read by name, as a mark never set is null; a bare unset name fails the whole
        condition."""
        return _is(variable, value)

    def ended(self, a: Trigger) -> str:
        k = after_key(a)
        return f"m_{k} == 'done' || m_{k} == 'skipped'"

    def over(self, a: Trigger) -> str:
        """The condition that nothing more can come of `a`."""
        k = after_key(a)
        return f"({self.has(f'm_{k}', 'done')} || {self.has(f'm_{k}', 'skipped')})"


@dataclass(frozen=True)
class StepMarks(Marks):
    """The same for the gate of a step (issue 548), which is in its stage's process: the marks are
    the case's main instance's (its own copy is as old as its start)."""

    stage: Stage
    step: str

    def has(self, variable: str, value: str) -> str:
        root = "execution.getRootProcessInstanceId()"
        return f"{ROOT}.getVariable({root}, '{variable}') == '{value}'"

    def ended(self, a: Trigger) -> str:
        return self.over(a)

    def over(self, a: Trigger) -> str:
        """For a step of the same stage: its lane's end, or, when it comes before this one, at
        once."""
        if isinstance(a, StepRef) and a.stage == self.stage.key:
            order = step_order(self.stage.tasks, a.step, self.step)
            return _is(over_flag(*order), "true") if isinstance(order, tuple) else "true"
        return super().over(a)


GATE = Marks()


def trigger_settled(entry: Trigger | AnyTrigger, marks: Marks = GATE) -> str:
    """The condition that one `after` entry of a gated stage (#409) needs no more waiting: a stage
    has ended or was skipped; a step's mark is set, or else its stage has ended or was skipped
    (the step was skipped, rejected or cancelled); an `any` (issue 547) is met, or too few of its
    triggers are left."""
    if isinstance(entry, AnyTrigger):
        return f"({trigger_met(entry, marks)} || {trigger_failed(entry, marks)})"
    ended = marks.ended(entry)
    if not isinstance(entry, StepRef):
        return f"({ended})"
    return f"({marks.has(milestone_flag(entry), 'true')} || {ended})"


def _set(variable: str, value: str) -> str:
    return f"execution.setVariable('{variable}', '{value}')"


def _is(variable: str, value: str) -> str:
    """Read by name: true or false whatever is set."""
    return f"execution.getVariable('{variable}') == '{value}'"


def trigger_met(entry: Trigger | AnyTrigger, marks: Marks = GATE) -> str:
    """The condition that one `after` entry got what it needs (issue 546): the step's mark, or the
    stage's completion; with `needs: ended`, `trigger_settled`; enough of an `any`'s."""
    if isinstance(entry, AnyTrigger):
        return _count((trigger_met(x, marks) for x in entry.any), entry.at_least)
    if not isinstance(entry, str) and entry.needs == "ended":
        return trigger_settled(entry, marks)
    if isinstance(entry, StepRef):
        return f"({marks.has(milestone_flag(entry), 'true')})"
    k = after_key(entry)
    return f"({marks.has(f'm_{k}', 'done')} && !({marks.has(f'{k}_result', 'rejected')}))"


def trigger_failed(entry: Trigger | AnyTrigger, marks: Marks = GATE) -> str:
    """The condition that one `after` entry can no longer get what it needs (issue 546)."""
    if isinstance(entry, AnyTrigger):
        failed = (trigger_failed(x, marks) for x in entry.any)
        return _count(failed, len(entry.any) - entry.at_least + 1)
    return f"({marks.over(entry)} && !{trigger_met(entry, marks)})"


def can_fail(entry: Trigger | AnyTrigger) -> bool:
    """Whether an `after` entry can be out of reach at all: `needs: ended` never is."""
    if isinstance(entry, AnyTrigger):
        return sum(map(can_fail, entry.any)) > len(entry.any) - entry.at_least
    return isinstance(entry, str) or entry.needs != "ended"


def trigger_state(
    entry: str | Mapping[str, Any],
    held: Mapping[str, Any],
    version: Any,
    own: Mapping[str, bool] | None = None,
) -> Literal["met", "failed", "open"]:
    """`trigger_met` and `trigger_failed` read outside the engine: one `after` entry of a stored
    release (`version`: its `schema_version`) by the variables the case's main instance holds
    (`trigger_marks`). `own`: for a step's trigger (issue 548), whether each step of its own stage
    it waits for is over (`own_over`)."""
    if (some := after_any(entry)) is not None:
        states = [trigger_state(x, held, version, own) for x in some[0]]
        if states.count("met") >= some[1]:
            return "met"
        return "failed" if states.count("failed") > len(states) - some[1] else "open"
    k = after_key(entry)
    over = held.get(f"m_{k}") in ("done", "skipped")
    if after_step(entry):
        assert not isinstance(entry, str)
        over = (own or {}).get(entry["step"], over)
        met = held.get(milestone_flag(step_ref(entry, version))) == "true"
    else:
        met = held.get(f"m_{k}") == "done" and held.get(f"{k}_result") != "rejected"
    if met or (over and after_needs(entry, version) == "ended"):
        return "met"
    return "failed" if over else "open"


def trigger_marks(entry: str | Mapping[str, Any], version: Any) -> list[str]:
    """The variables `trigger_state` reads for an entry."""
    if (some := after_any(entry)) is not None:
        return list(dict.fromkeys(n for x in some[0] for n in trigger_marks(x, version)))
    k = after_key(entry)
    step = [milestone_flag(step_ref(entry, version))] if after_step(entry) else []
    return [f"m_{k}", f"{k}_result", *step]


def lanes_read(stage: Stage) -> set[tuple[str, int]]:
    """Issue 548: the lanes (block, number) whose end a waiting step beside them reads."""
    found = [
        step_order(stage.tasks, a.step, t.id)
        for t in _waiting(stage)
        for a in after_triggers(t.after)
        if isinstance(a, StepRef) and a.stage == stage.key
    ]
    return {x for x in found if isinstance(x, tuple)}


def own_over(stage: Stage, step: Task, held: Mapping[str, Any]) -> dict[str, bool]:
    """`StepMarks.over` read outside the engine: whether each step of `stage` that `step` waits for
    is over, once the case is at `step`'s gate; `held`: the variables of the stage's instance."""
    out = {}
    for a in after_triggers(step.after):
        if isinstance(a, StepRef) and a.stage == stage.key:
            order = step_order(stage.tasks, a.step, step.id)
            out[a.step] = not isinstance(order, tuple) or held.get(over_flag(*order)) == "true"
    return out


def gate_condition(entry: Stage | SubflowUse | Task, marks: Marks = GATE) -> str:
    """When a gated stage's (or step's, issue 548) gate opens (issue 546): once every trigger is
    met; to skip it or start it anyway, once every trigger is settled; to reject the case, as soon
    as one fails; to wait, also when someone starts it by hand (`go_flag`)."""
    how = entry.if_not_met
    if how in ("skip", "start"):
        return " && ".join(trigger_settled(a, marks) for a in entry.after)
    met = " && ".join(trigger_met(a, marks) for a in entry.after)
    if isinstance(how, NotMetReject):
        failed = [trigger_failed(a, marks) for a in entry.after if can_fail(a)]
        return " || ".join([f"({met})", *failed])
    if not any(map(can_fail, entry.after)):
        return met
    go = step_go_flag(entry.id) if isinstance(entry, Task) else go_flag(entry.key)
    return f"{_is(go, 'true')} || ({met})"


def go_flag(stage_key: str) -> str:
    """The variable that starts a stage waiting for a trigger that failed (issue 546)."""
    return f"zm_go_{stage_key}"


def kept_flag(task_id: str) -> str:
    """The variable of a stage's process by which a repair lets a step's approval stand
    (issue 550): `true` until the step is sent, `kept` once it went on so, `false` when it is to
    be asked."""
    return f"zm_keep_{task_id}"


def step_go_flag(step_id: str) -> str:
    """The same for a step (issue 548), on its stage's own instance."""
    return f"zm_open_{step_id}"


def step_gate(step_id: str) -> str:
    """The BPMN id of a waiting step's gate (issue 548)."""
    return f"{step_id}__after"


STEP_UNMET = "__unmet"


GO_END, STILL_END, NO_END, OR_END, OVER_END = "-go", "-still", "-no", "-or", "-over"
"""Issue 552, only in a stage a step may end while the others finish: the gateway in front of each
step and block, the one after a step's own triggers, what ends the stage, a plain wait's gateway,
and what ends a wait. No name of a step, block or watch holds a `-`, so none clashes."""


def step_unmet(step_id: str) -> str:
    """The event a case passes when a step's failed trigger rejects it (issue 548)."""
    return f"{step_id}{STEP_UNMET}"


def route_end(step_id: str, route: int) -> str:
    """The event a case passes when a step's route ends it (issue 495): nobody chose that, so the
    engine's history is what tells which route did, and so why."""
    return f"{step_id}__ends_{route}"


def over_flag(block: str, lane: int) -> str:
    """The variable a lane sets as it ends, for a step beside it that waits for one of its steps
    (issue 548), on the stage's own instance."""
    return f"zm_over_{block}_{lane}"


def was_flag(name: str) -> str:
    """The variable of a stage's process with the value `name` had when the stage last took it from
    the case, for a step that waits for another stage (issue 548)."""
    return f"zm_was_{name}"


def no_flag(step: str) -> str:
    """The variable of a stage's process a step sets when it ends the stage as rejected and lets
    the other open steps finish (issue 552); `false` again once that step is reopened."""
    return f"zm_no_{step}"


def opened_flag(item: str) -> str:
    """Set in such a stage as a step or block is entered (issue 552): once the stage is ending, one
    never entered is skipped, but a step sent back to be redone is not."""
    return f"zm_opened_{item}"


def again_flag(block: str) -> str:
    """Whether the stage was ending as a for-each block was entered (issue 552): it was open before,
    as one never entered is skipped, so it is done again and its steps open for each item."""
    return f"zm_again_{block}"


NO_TURN = "zm_no_turn"
"""A counter of such a stage's process, raised by what ends the stage and by each wait that begins:
at the same moment neither would see the other, and the wait would never end. The second loses the
engine's optimistic lock and is done again, as with `GATE_TURN`."""
RAISE_NO_TURN = f"${{execution.setVariable('{NO_TURN}', execution.getVariable('{NO_TURN}') + 1)}}"


WAKE = "zm_wake"
"""Issue 548: a variable of a stage's instance; a write makes its waiting steps' gates read the
marks again, as the engine re-reads a condition only on a write to the gate's own instance."""


def wake(process: str) -> str:
    """The expression that wakes the waiting steps of the case's running stage `process`, if it
    runs. Not while the case is being cancelled: that instance may be gone already."""
    found = (
        f"{ROOT}.createProcessInstanceQuery()"
        ".superProcessInstanceId(execution.getRootProcessInstanceId())"
        f".processDefinitionKey('{process}').singleResult()"
    )
    return (
        f"${{execution.isCanceled() || {found} == null ? null"
        f" : {ROOT}.setVariable({found}.getId(), '{WAKE}', 'true')}}"
    )


UNMET = "unmet_"
"""The event a case passes when a stage's failed trigger rejects it (issue 546), or its `run_if`
that doesn't hold (issue 483): `unmet_<stage>`."""


def unruled_node(stage_key: str) -> str:
    """Where a case waits when a stage's `run_if` doesn't hold and its `if_not_met` is `wait`
    (issue 483)."""
    return f"unruled_{stage_key}"


GATE_TURN = "zm_gate"
"""Issue 546: a counter of the process that holds the gates, raised by everything a gate waits
for. Two triggers met at the same moment would each see only their own mark, and no gate would
open: raising one counter, the second loses the engine's optimistic lock and is done again."""


def _each_vars(flag: str) -> tuple[str, str]:
    """For a step in a for-each: its item's own mark, and how many items have it (issue 546)."""
    return f"{flag}__item", f"{flag}__items"


def _turn(on: str = "execution.", args: str = "") -> str:
    """The expression that raises `GATE_TURN`, 1 first; `on`, `args`: whose it is."""
    now = f"{on}getVariable({args}'{GATE_TURN}')"
    return f"${{{on}setVariable({args}'{GATE_TURN}', {now} + 1)}}"


ROOT_TURN = _turn(f"{ROOT}.", "execution.getRootProcessInstanceId(), ")
"""`_turn` from a stage's process."""


def give(name: str) -> str:
    """A stage's process gives the case its value of a variable."""
    root = "execution.getRootProcessInstanceId()"
    return f"${{{ROOT}.setVariable({root}, '{name}', execution.getVariable('{name}'))}}"


SIDES_DONE = "zm_sides_done"
"""Where a case whose stages are over waits for its `move_to_case` side steps (issue 507)."""


def withdraw_message(process_key: str) -> str:
    """The message that withdraws a case of the process (issue 220): one name per process key, as
    the engine wants a message start event's name unique and expression-free."""
    return f"zm_withdraw__{process_key}"


def start_message(process_key: str, stage_key: str) -> str:
    """The message that starts a stage early (#394), before the stages in its `after` have
    ended: one name per process and stage; the API correlates it by the case code."""
    return f"zm_early__{process_key}__{stage_key}"


def side_node(step_id: str) -> str:
    """Issue 507: a side step's event subprocess in the case's main process."""
    return f"zm_side__{step_id}"


def side_open(step_id: str) -> str:
    """In the main process: whether the side step is open."""
    return f"execution.getVariable('{side_flag(step_id)}') == execution.getProcessInstanceId()"


def side_flag(step_id: str) -> str:
    """The main instance's variable with where a side step is: the instance's id while it is open
    (a reopened case is a new instance that carries the old values, and nothing is open in it),
    `done`, or `close` once its stage has ended and it closes with it."""
    return f"zm_side_{step_id}"


def event_message(event_key: str) -> str:
    """The message a wait for an event from outside catches (issue 244); the API correlates it
    by the case code, which every stage instance carries as its business key."""
    return f"zm_{event_key}"


def cleanup_process_key(main_key: str, stage_key: str) -> str:
    """The process of a stage's cleanup steps (issue 247)."""
    return f"{main_key}__{stage_key}__cleanup"


def process_key(client_slug: str, flow_key: str) -> str:
    return f"zm_{client_slug.replace('-', '_')}__{flow_key}"


def subflow_process_key(client_slug: str, subflow_key: str) -> str:
    """The process of a shared sub-flow (S3-54); `sub` is not a valid flow key, so no clash."""
    return f"{process_key(client_slug, 'sub')}__{subflow_key}"


def form_key(form_id: str) -> str:
    key = f"zm:{form_id}"
    if "${" in key:  # Operaton parses form keys as expressions (BpmnParse.java:2861-2869)
        raise CompileError(f"form key {key!r} must not contain an expression")
    return key


def first_stages(doc: Mapping[str, Any]) -> dict[str, str]:
    """The first stage with each step id and block key, as `ask_id` names it, in the order the API
    looks for one (`tasks.stage_of`)."""
    out: dict[str, str] = {}
    for flow in doc["flows"]:
        for entry in flow["stages"]:
            use = entry.get("use")
            unit = f"sub__{use}" if use else flow["key"]
            for s in doc["subflows"][use]["stages"] if use else [entry]:
                for i in (*steps_in(stage_steps(s)), *blocks_in(s["tasks"])):
                    out.setdefault(i.get("id") or i.get("key", ""), f"{unit}.{s['key']}")
    return out


class _Compiler:
    def __init__(self, wf: WorkflowV1, client_slug: str, doc: dict) -> None:
        self.wf = wf
        self.calendar = wf.org.calendar or Calendar()
        self.doc = doc
        """`wf` as JSON, for the rules shared with the API (`zm_schema.approvals.step_name`)."""
        self.slug = client_slug
        self.levels = {d.key: sorted(lv.n for lv in d.levels) for d in wf.org.departments}
        self.forms: dict[str, FormSpec] = {}
        self.routing: dict[str, list[str]] = {}
        every = [st for f in wf.flows for st in f.stages if isinstance(st, Stage)]
        every += [st for sub in wf.subflows.values() for st in sub.stages]
        self.results = any(
            st.run_if is not None
            or any(t.approval and t.approval.on_reject not in ENDS_CASE for t in _tasks(st))
            or any(x.to == "@reject_stage" for t in _tasks(st) for x in [*t.outcomes, *t.route])
            or any(w.then.end_stage for w in st.watch)  # #392: an exit watch's result
            for st in every
        )
        """#216: stages set `<stage>_result`. Off when nothing reads or sets one, so such a
        draft compiles byte-identically to the compiler before it."""
        self.askers: dict[tuple[str, str, int, str], list[LevelPerformer]] = {}
        """Issue 492: who a gateway's rules ask for a field, by its process and `ask_id`'s first
        three."""
        self.where = ""
        """The stage being compiled, as `ask_id` names it."""
        self.first_in = first_stages(doc)
        self.stage_key = ""
        """The stage being compiled, whose result an `end_stage` reject sets."""
        self.stage_dept = ""
        """Its department: a wait's follow-up task (issue 244) goes to it."""
        self.milestones: dict[str, list[StepRef]] = {}
        """#409: the milestones other stages wait for among this stage's steps, by step id; those
        steps wait for too (issue 548)."""
        self.undone: set[str] = set()
        """Issue 525: the steps of this stage that a cleanup step undoes."""
        self.finished: list[tuple[str, str]] = []
        """Issue 525: what this stage's ends set, for the cleanup steps that need it finished."""
        self.due: dict[str, str] = {}
        """Issue 525: the condition a cleanup step opens on, by its id."""
        self.wakes: dict[str, list[str]] = {}
        """Issue 548: the processes of the stages whose steps wait for each of them, by step id."""
        self.lanes_read: set[tuple[str, int]] = set()
        """Issue 548: the lanes (block, number) whose end a waiting step beside them reads."""
        self.here: Stage | None = None
        """The stage being compiled, None for a cleanup."""
        self.noes: list[str] = []
        """Issue 552: the steps and watches of this stage (as `no_flag` names them) that end it but
        let its other open steps finish. None: it compiles as before."""
        self.lane_end = "done"
        """Where the lane (or branch) being compiled ends."""
        self.nobodies: list[str] = []
        """`nobody`'s `rule_fields` for the sequence being compiled."""
        self.cleans = False
        """Issue 247: the flow being compiled has a stage with cleanup, so its closes and its
        withdraw first undo the finished stages. Off otherwise: byte-identical output."""
        self.main_proc: Proc | None = None
        """The main process of the flow being compiled, which holds its side steps (issue 507)."""
        self.for_each_fields = {
            item.for_each
            for st in every
            for item, _, _ in stage_items(st.tasks, "", Place(()))
            if isinstance(item, ForEachBlock)
        }
        """Issue 218: fields a for-each runs over; a form filling one sends `<field>_count`."""
        self.each_filled: dict[str, set[str]] = {}
        """Issue 218: of each task inside a for-each, the fields its block's tasks fill. Every
        item writes them to the one case, so the case's latest value may be another item's."""
        for st in every:
            for item, _, _ in stage_items(st.tasks, "", Place(())):
                if isinstance(item, ForEachBlock):
                    inside = [x for x, _, _ in stage_items(item.steps, "", Place(()))]
                    tasks = [x for x in inside if isinstance(x, Task)]
                    filled = {f for x in tasks for f in _filled(wf, x)}
                    for x in tasks:
                        self.each_filled.setdefault(x.id, set()).update(filled)

    def counts(self, form_id: str | None, rule_fields: list[str]) -> list[str]:
        """The item counts a form's for-each fields send (issue 218), the counts and totals
        rules read of its line_items fields (#214), and the groups of the people rule tables read
        (issue 498)."""
        out = []
        for f in self.form_fields(form_id):
            if f in self.for_each_fields or count_var(f) in rule_fields:
                out.append(count_var(f))
            if sum_var(f) in rule_fields:
                out.append(sum_var(f))
            if person_var(f) in rule_fields:
                out.append(person_var(f))
        return out

    # ── helpers ──

    def ask(
        self,
        p: Proc,
        gw: str,
        owner: tuple[str, int],
        name: str,
        rule: Condition,
        only: str = "",
    ) -> bool:
        """Issue 492: before the ways `rule` decides out of the gateway `gw`, one for each field it
        has a person fill first: taken while the rule turns on it, to a step that asks for it and
        comes back to the gateway. `owner`: `ask_id`'s first two; `only`: the JUEL of what else
        must hold. Returns whether there is one."""
        found = asks_for(rule)
        for key, who in found.items():
            asked = self.askers.setdefault((p.pid, *owner, key), [])
            new = who not in asked
            if new:  # a step for each person: two branches may name different ones
                asked.append(who)
            where = "" if self.first_in[owner[0]] == self.where else self.where
            aid = ask_id(*owner, key, asked.index(who), where)
            f = self.wf.fields[key]
            # a checklist answered with nothing ticked is an answer, though the rule reads it empty
            answered = f"{key} != ',,' && " if f.type == "checklist" else ""
            p.flow(gw, aid, f"${{{only}{answered}{self.cond(turns_on(rule, key))}}}", "Empty")
            if not new:  # another branch asks them for it too
                continue
            groups = ",".join(self.groups_for(who.department, who.level, who.or_above))
            p.node(aid, "task", name, form=form_key(aid), groups=groups)
            f = f.model_copy(update={"required": True, "visible_if": None, "required_if": None})
            if f.type in TEXT:  # what the engine can't hold would read as empty again
                checks = f.validate_ or FieldValidate()
                most = min(checks.max_length or MAX_ENGINE_TEXT, MAX_ENGINE_TEXT)
                f = f.model_copy(
                    update={"validate_": checks.model_copy(update={"max_length": most})}
                )
            title = f"{f.label} is needed to go on"[:200]
            form = Form(sections=[Section(key="answer", title=title, rows=[[Cell(field=key)]])])
            wf = self.wf.model_copy(update={"fields": {**self.wf.fields, key: f}})
            self.forms[aid] = build_form(wf, form)
            schema = self.forms[aid].schema["properties"][key]
            if schema.get("type") == "string":  # "" is no answer: the rule would ask again
                schema["minLength"] = 1
            # the answer changes the computed fields that read it (the API sends them too)
            read = {x for fl in self.wf.flows for x in self.rule_fields(fl)}
            self.routing[aid] = [
                key,
                *([count_var(key)] if key in self.for_each_fields else []),
                *_read(self.computed_from(key), read),
            ]
            p.flow(aid, gw)
        return bool(found)

    def unless(
        self, p: Proc, gw: str, to: str, c: str, rule: Condition | None, name: str = ""
    ) -> None:
        """The way out of the gateway `gw` when its other way's rule, `c` in JUEL, doesn't hold. A
        rule on today is read once: read twice, either side of midnight, neither way might hold,
        so this one is the default."""
        if rule is not None and reads_today(rule):
            p.flow(gw, to, name=name, default=True)
        else:
            p.flow(gw, to, f"${{!({c})}}", name)

    def computed_from(self, key: str) -> list[str]:
        """The computed fields that read field `key`, themselves or through another."""
        reads = {
            k: set().union(*references(parse(f.formula)))
            for k, f in self.wf.fields.items()
            if f.formula
        }
        found = {key}
        while new := {k for k, r in reads.items() if k not in found and r & found}:
            found |= new
        return sorted(found - {key})

    def groups_for(self, department: str, level: int, or_above: bool) -> list[str]:
        return level_groups(self.levels, department, level, or_above)

    def cond(self, rule: Condition) -> str:
        """A rule as JUEL (without `${}`), null-safe and escaped (#214)."""
        types = {k: f.type for k, f in self.wf.fields.items()}
        steps = {
            item.id
            for sub in self.wf.subflows.values()
            for st in sub.stages
            for item, _, _ in stage_items(st.tasks, "", Place(()))
            if isinstance(item, StartCaseStep)
        } | {
            item.id
            for flow in self.wf.flows
            for st in flow.stages
            if isinstance(st, Stage)
            for item, _, _ in stage_items(st.tasks, "", Place(()))
            if isinstance(item, StartCaseStep)
        }
        zone = (self.wf.org.calendar or Calendar()).timezone
        return juel(rule, types, self.levels, steps, zone)

    def rule_fields(self, flow: Flow) -> list[str]:
        """Fields any rule or assignee of the flow reads, the `<field>_sum` and `<field>_count`
        of line_items ones, and the `<field>_groups` of the people a rule table reads: they must
        reach Operaton (D5)."""
        found: list[str] = []
        lists = [k for k, f in self.wf.fields.items() if f.type == "line_items"]
        people = {k for k, f in self.wf.fields.items() if f.type == "user"}
        known = {*self.wf.fields, *map(sum_var, lists), *map(count_var, lists)}
        known |= set(map(person_var, people)) | set(map(limit_var, self.wf.limits))
        steps = [t for s in flat_stage_models(self.wf, flow) for t in _tasks(s)]
        known |= {did_var(t.id) for t in steps}  # issue 493: who did a step

        def add(key: str) -> None:
            if key in known and key not in found:
                found.append(key)

        calendar = self.wf.org.calendar
        if calendar is not None and calendar.region_field is not None:
            add(calendar.region_field)  # issue 257: the worker reads a case's region holidays
        for stage in flat_stage_models(self.wf, flow):
            for name in fields_read(stage.run_if) if stage.run_if is not None else []:
                add(name)  # #216: read at the main process's gateway
            for item, _, _ in stage_items(stage.tasks, "", Place(())):
                if isinstance(item, StartCaseStep):  # the worker reads the map's values
                    for name in item.start_case.map.values():
                        add(name)
                if isinstance(item, RuleStep):  # #228: the decision reads its inputs
                    for name in self.wf.rules[item.rule].inputs:
                        add(person_var(name) if name in people else name)
                if isinstance(item, WaitStep) and item.wait.until is not None:  # issue 220
                    add(item.wait.until)
                if isinstance(item, ForEachBlock) and item.until is not None:  # issue 262
                    for name in fields_read(item.until):
                        add(name)
            for t in _tasks(stage):
                rules = [r.when for r in t.route] + ([t.skip_if] if t.skip_if is not None else [])
                if isinstance(t.priority, PriorityRule):  # read when the task is created (#250)
                    rules.append(t.priority.when)
                for rule in rules:
                    if isinstance(rule, LegacyRule):  # read as v1 did: any field key in the text
                        for name in IDENT.findall(rule.legacy):
                            add(name)
                    else:
                        for name in fields_read(rule):
                            add(name)
                if isinstance(t.performer, FieldPerformer):
                    add(t.performer.from_field)
                elif isinstance(t.performer, PeopleFromFieldPerformer):
                    add(t.performer.people_from_field)
                chain = t.approval.chain if t.approval else []
                for sla in (t.sla, *(t.approval.sla_of(x) for x in chain if t.approval)):
                    for key in _sla_fields(sla):  # a due date and a person to escalate to
                        add(key)
                for step in t.approval.chain if t.approval else []:  # #217
                    if step.when is not None:
                        for name in fields_read(step.when):
                            add(name)
                    if isinstance(step.approver, FieldApprover):
                        add(step.approver.from_field)
                    if isinstance(step.approver, RegionApprover):  # issue 256: in the group
                        add(step.approver.region_from)
            for item, _, _ in stage_items(stage.tasks, "", Place(())):
                for b in item.branches if isinstance(item, Decision) else []:  # #215
                    for name in fields_read(b.when):
                        add(name)
            for w in stage.watch:  # issue 249: a form's value reaches the stage's process
                for name in fields_read(w.when):
                    add(name)
        for w in flow.watch:
            for name in fields_read(w.when):
                add(name)
        return found

    def priority_args(self, t: Task) -> dict[str, object]:
        """`priority` for a user task (#250): a constant, or the one generated attribute
        expression, built only from a validated rule (never author text, #213)."""
        pr = t.priority
        if pr is None:
            return {}
        if isinstance(pr, PriorityRule):
            try:
                c = self.cond(pr.when)
            except CompileError as e:
                raise CompileError(f"priority of {t.id}: {e}") from e
            hi, lo = PRIORITY_VALUES[pr.then], PRIORITY_VALUES[pr.otherwise]
            return {"priority": f"${{({c}) ? {hi} : {lo}}}"}
        return {"priority": str(PRIORITY_VALUES[pr])}

    def form_fields(self, form_id: str | None) -> list[str]:
        if form_id is None:
            return []
        out: list[str] = []
        for s in self.wf.forms[form_id].sections:
            for row in s.rows:
                out += [c.field for c in row if c.field not in out]
        return out

    def filled(self, fields: Iterable[str]) -> list[str]:
        """`fields`, then each computed field that reads one of them, itself or through another:
        the API works it out again with them, on whichever form it is (issue 475)."""
        out = list(fields)
        reads = {
            k: set().union(*formula.references(formula.parse(f.formula)))
            for k, f in self.wf.fields.items()
            if f.type == "computed" and f.formula
        }
        for _ in reads:  # enough passes for any chain
            out += [k for k, r in reads.items() if k not in out and not r.isdisjoint(out)]
        return out

    def sla_args(
        self, sla: Sla | None, tid: str, next_group: str | None, groups: list[str]
    ) -> dict[str, object]:
        """`due` and `timeouts` for a user task (#219). Every expression is built from ids that
        passed validation, never from author text (#213): groups and field keys are re-checked.
        `groups`: the task's own candidate groups, which a `reassign` removes. Whoever was given
        the step by hand before (`GRANT`) keeps it: their group or they themselves (issue 712) stay,
        and a person is offered the step beside them instead of holding it."""
        if sla is None:
            return {}
        due = (
            f"${{empty {sla.due.field} ? null : {day_end(sla.due, self.calendar)}.toDate()}}"
            if isinstance(sla.due, DueField)
            else DORMANT
            if sla.count == "working"
            else sla.due
            if sla.due
            else None
        )
        timeouts: list[tuple[str, str, str]] = []

        def target(to: object) -> tuple[str, str]:
            """('user' | 'group', the id or variable name) an escalation hands the task to."""
            if to == "initiator" or isinstance(to, FieldPerformer):
                var = "initiator" if to == "initiator" else to.from_field
                if not FIELD_KEY.fullmatch(var) and var != "initiator":
                    raise CompileError(f"escalation target {var!r} of {tid} is not a field key")
                return "user", var
            if to == "next_level":
                group = next_group
            elif isinstance(to, DeptLevel):
                group = group_id(to.department, to.level)
            else:
                group = role_group(to.role)  # type: ignore[attr-defined]
            if group is None or not GROUP_ID.fullmatch(group):
                raise CompileError(f"escalation group {group!r} of {tid} is not allowed")
            return "group", group

        # the worker adds the holder's manager and tells people; nothing for the engine to time
        escalate = [e for e in sla.escalate if not e.by_worker]
        targets = [target(e.to) for e in escalate]
        for i, e in enumerate(escalate):
            eid, (kind, who) = f"{tid}_esc{i}", targets[i]
            # a working-day one's index is in its seconds: all the worker can tell it by
            when = f"{DORMANT}T{i}S" if sla.set_by_worker(e) else sla_timer(sla, e, self.calendar)
            if e.action == "reassign":
                # the task is the target's alone: no assignee, and none of the links it has by
                # then (its own groups, and what escalations before this one added) can claim it
                timeouts.append((eid, when, UNASSIGN))
                gone = [("group", g) for g in groups] + [
                    targets[j]
                    for j, other in enumerate(escalate)
                    # one that may come first, from the other start say: dropped to be sure
                    if j != i and not sla_later(sla, other, e)
                ]
                links = [x for k, x in enumerate(gone) if x != (kind, who) and x not in gone[:k]]
                for k, (gk, g) in enumerate(links):
                    call = "deleteCandidateGroup" if gk == "group" else "deleteCandidateUser"
                    arg = f"'{g}'" if gk == "group" else g
                    it = f"',{g},'" if gk == "group" else f"','.concat({g}).concat(',')"
                    theirs = f"{GRANTED} != null && {GRANTED}.contains({it})"
                    drop = f"${{{theirs} ? null : task.{call}({arg})}}"
                    timeouts.append((f"{eid}_del{k}", when, drop))
                eid += "_add"
            if kind == "user":
                call = "setAssignee" if e.action == "reassign" else "addCandidateUser"
                give = f"task.{call}({who})"
                if e.action == "reassign":
                    offer = f"empty {who} ? null : task.addCandidateUser({who})"
                    give = f"{GRANTED} == null ? {give} : ({offer})"
                timeouts.append((eid, when, f"${{{give}}}"))
            else:
                group = f"${{task.addCandidateGroup('{who}')}}"
                timeouts.append((eid, when, group))
        out: dict[str, object] = {"timeouts": timeouts}
        if due:
            out["due"] = due
        return out

    # ── main process per flow (compile_main) ──

    def main(self, flow: Flow) -> Proc:
        key = process_key(self.slug, flow.key)
        starters: list[str] = []
        for p in flow.start.performers:
            if isinstance(p, LevelPerformer):
                starters += [
                    g
                    for g in self.groups_for(p.department, p.level, p.or_above)
                    if g not in starters
                ]
            elif isinstance(p, RolePerformer) and role_group(p.role) not in starters:
                starters.append(role_group(p.role))
        p = self.main_proc = Proc(key, flow.name, starters=starters or None)
        self.cleans = any(isinstance(s, Stage) and s.cleanup for s in flow.stages)
        p.node(
            "start",
            "start",
            f"New {flow.case_label.lower()}",
            form=form_key("start"),
            initiator=True,
            listeners=[
                ("start", set_var("stage", "Created")),
                ("start", set_var("case_status", "open")),
                *self.gate_start(flow.stages),
            ],
        )
        early = {r.opens.stage for r in flow.start_rules if isinstance(r.opens, OpensStage)}
        last = self.wire(p, key, flow.stages, early=early)
        sides = [t for s in flow.stages for t in side_steps(s)]
        if held := [t for t in sides if t.at_stage_end == "move_to_case"]:
            over = " && ".join(f"!({side_open(t.id)})" for t in held)
            p.node(
                SIDES_DONE, "until", "Side steps done", condition=f"${{{over}}}",
                listeners=[("start", _turn())],
            )  # fmt: skip
            p.flow(last, SIDES_DONE)
            last = SIDES_DONE
        if sides and self.escalates(flow):  # its message goes to the process the step is in
            self.escalation(p)
        p.flow(
            last,
            End(
                "Completed",
                terminate=bool(sides),  # issue 507: a side step nobody did ends with the case
                sets=[("stage", "Completed"), ("case_status", "completed")],
            ),
            hint="completed",
        )
        if flow.controls is not None and flow.controls.withdraw is not None:
            # issue 220: an interrupting event subprocess; it cancels every running stage
            withdrawn = [("stage", "Withdrawn"), ("case_status", "withdrawn")]
            # issue 247: the finished stages' cleanup first; the case shows closing meanwhile
            cleanup = {"sets": CLOSING + [("case_status", "closing")], "cleanup": withdrawn}
            p.node(
                "withdraw",
                "withdraw",
                "Withdrawn",
                message=withdraw_message(key),
                **(cleanup if self.cleans else {"sets": withdrawn}),
            )

        start_form = self.wf.forms.get(flow.start.form)
        self.forms[f"start:{flow.key}"] = build_form(self.wf, start_form)
        rule_fields = self.rule_fields(flow)
        self.routing[f"start:{flow.key}"] = (
            ["initiator", "initiator_groups"]
            + [f for f in self.filled(self.form_fields(flow.start.form)) if f in rule_fields]
            + self.counts(flow.start.form, rule_fields)
            + [v for v in map(limit_var, self.wf.limits) if v in rule_fields]  # issue 494
        )
        return p

    @staticmethod
    def gate_start(stages: Sequence[Stage | SubflowUse]) -> list[tuple[str, str]]:
        """Issue 546: a process with gates counts what they wait for (`GATE_TURN`)."""
        first = f"${{execution.setVariableLocal('{GATE_TURN}', 0)}}"
        return [("start", first)] if _gates(stages) else []

    def wire(
        self,
        p: Proc,
        key: str,
        stages: Sequence[Stage | SubflowUse],
        *,
        in_sub: bool = False,
        early: Collection[str] = (),
    ) -> str:
        """The call activities of a flow's (or a sub-flow's) stages, joined by their `after`;
        returns the node where the process ends. A use calls the shared sub-flow's process, and
        catches the close of each of its stages. Inside a sub-flow a close is re-thrown as
        `CLOSED_<stage>` for the using flow to catch. A stage with `run_if` sits between an
        exclusive gateway, whose default flow skips it, and an XOR merge (#216); its `if_not_met`
        may make that flow wait or reject the case instead (issue 483). A stage in
        `early` (#394) waits from the case's start at a gate of its own: a message starts it at
        once, else it starts once its `after` stages have ended; they no longer lead to it."""
        # #409, #546: a stage waiting for a step, or that says what a failed trigger does, leaves
        # the graph too, to a gate of its own
        gates = {s.key: s for s in stages if gated(s)}
        watched = {k for s in gates.values() for k in after_keys(s.after)}
        # issue 548: the stages whose steps wait for each stage, or for a step of it
        wakes: dict[str, list[str]] = {}
        for s in stages:
            for t in _waiting(s):
                for a in after_keys(t.after):
                    if a != s.key and s.key not in wakes.setdefault(a, []):
                        wakes[a].append(s.key)
        watched |= set(wakes)
        preds = {s.key: [] if s.key in early or s.key in gates else [after_key(a) for a in s.after]
                 for s in stages}  # fmt: skip
        succs = {k: [s.key for s in stages if k in preds[s.key]] for k in preds}
        ruled = {s.key for s in stages if isinstance(s, Stage) and s.run_if is not None}
        by_key: dict[str, Any] = {s.key: s for s in stages}
        # issue 483: where a rule that doesn't hold waits or rejects the case instead
        unruled = {k: by_key[k].if_not_met for k in ruled if not skips_unruled(by_key[k])}
        guarded = (ruled - unruled.keys()) | {k for k, s in gates.items() if s.if_not_met == "skip"}

        def entry(k: str) -> str:
            return f"run_{k}" if k in ruled else f"call_{k}"

        def inn(k: str) -> str:
            return f"join_{k}" if len(preds[k]) > 1 else entry(k)

        def out(k: str) -> str:
            if len(succs[k]) > 1:
                return f"split_{k}"
            return f"ran_{k}" if k in guarded else f"call_{k}"

        roots = [k for k in preds if not preds[k]]
        sinks = [k for k in preds if not succs[k]]
        undoable = [s for s in stages if isinstance(s, Stage) and _marks(s)]
        first = "start"
        if len(roots) + len(undoable) > 1:
            first = p.node("split_start", "par")
            p.flow("start", first)
        for k in roots:
            if k not in early:
                if k in gates:
                    cond = f"${{{gate_condition(gates[k])}}}"
                    gate = p.node(f"after_{k}", "until", "Steps before done", condition=cond)
                    p.flow(first, gate)
                    self.after_gate(p, gates[k], gate, inn(k), in_sub=in_sub)
                else:
                    p.flow(first, inn(k))
                continue
            gate = p.node(f"early_{k}", "evgw", "Start now or after")
            p.flow(first, gate)
            now = p.node(
                f"early_{k}__now", "message", "Started early", message=start_message(key, k)
            )
            ended = (
                gate_condition(gates[k])
                if k in gates
                else " && ".join(map(trigger_settled, by_key[k].after))
            )
            later = p.node(
                f"early_{k}__after", "until", "Stages before ended", condition=f"${{{ended}}}"
            )
            p.flow(gate, now)
            p.flow(gate, later)
            go = p.node(f"early_{k}__go", "xor")
            p.flow(now, go)
            if k in gates:
                self.after_gate(p, gates[k], later, go, in_sub=in_sub)
            else:
                p.flow(later, go)
            p.flow(go, inn(k))
        for s in undoable:  # issue 525
            # The engine registers a cleanup with the case as the activity it hangs on ends, which
            # a stage the close cuts short never does. It hangs on this one instead, done at the
            # start: a branch of its own that leads nowhere, so the API can add it to a case.
            p.flow(first, p.node(f"{UNDOABLE}{s.key}", "pass", f"{s.name} can be undone"))
            self.cleanup_handler(p, key, s, f"{UNDOABLE}{s.key}")
        for s in stages:
            k = s.key
            if len(preds[k]) > 1:
                p.node(f"join_{k}", "par")
                p.flow(f"join_{k}", entry(k))
            turn = [("end", _turn())] if k in watched else []
            turn += [("end", wake(f"{key}__{w}")) for w in wakes.get(k, [])]
            if k in ruled:
                assert isinstance(s, Stage) and s.run_if is not None
                p.node(f"run_{k}", "xor", f"Run {s.name}?")
            if isinstance(s, SubflowUse):
                sub = self.wf.subflows[s.use]
                p.node(
                    f"call_{k}",
                    "call",
                    sub.name,
                    called=subflow_process_key(self.slug, s.use),
                    async_before=True,  # #261: as a stage start below
                    # a stage has its marks; a sub-flow's use only where a gate reads them
                    **({"listeners": [("start", set_var(f"m_{k}", "in progress")),
                                      ("end", set_var(f"m_{k}", "done")), *turn]}
                       if k in watched else {}),
                )  # fmt: skip
                for inner in sub.stages:
                    how_: list[Ending] = self.endings(inner)
                    if isinstance(inner.if_not_met, NotMetReject) and "rejected" not in how_:
                        how_ = [*how_, "rejected"]
                    for how in how_:
                        p.node(
                            f"{how}_{inner.key}",
                            "boundary",
                            how.title(),
                            host=f"call_{k}",
                            error=f"{how.upper()}_{inner.key}",
                        )
                        self.close(p, f"{how}_{inner.key}", inner, how)
            else:
                p.node(
                    f"call_{k}",
                    "call",
                    s.name,
                    called=f"{key}__{k}",
                    # #261: the step that finished the last stage commits before this one starts,
                    # so a failure here is a retried job (then an incident), never the user's
                    # rollback
                    async_before=True,
                    listeners=[
                        ("start", set_var("stage", s.name)),
                        ("start", set_var(f"m_{k}", "in progress")),
                        ("end", set_var(f"m_{k}", "done")),
                        *turn,
                        *[
                            (
                                "end",
                                f"${{{side_open(t.id)} ? {_set(side_flag(t.id), 'close')} : null}}",
                            )
                            for t in side_steps(s)
                            if t.at_stage_end == "close"
                        ],
                    ],
                )
                for how in self.endings(s):
                    code = how.upper()
                    p.node(f"{how}_{k}", "boundary", how.title(), host=f"call_{k}", error=code)
                    self.close(p, f"{how}_{k}", s, how, rethrow=in_sub)
                if s.cleanup and not _marks(s):
                    self.cleanup_handler(p, key, s, f"call_{k}")
            if k in unruled:
                assert isinstance(s, Stage) and s.run_if is not None
                c = self.cond(s.run_if)
                p.flow(f"run_{k}", f"call_{k}", f"${{{c}}}", hint=f"run_{k}")
                if unruled[k] == "wait":  # until it holds after all, or someone starts the stage
                    c = f"{_is(go_flag(k), 'true')} || ({c})"
                    p.node(unruled_node(k), "until", "Condition not met", condition=f"${{{c}}}")
                    p.flow(f"run_{k}", unruled_node(k), name="Wait", default=True)
                    p.flow(unruled_node(k), f"call_{k}")
                else:
                    p.flow(f"run_{k}", f"{UNMET}{k}", name="Reject", default=True)
            if k in guarded:
                names = [k]
                if isinstance(s, SubflowUse):  # its stages are what people see
                    names += [x.key for x in self.wf.subflows[s.use].stages]
                skipped = [
                    x
                    for n in names
                    for x in (set_var(f"m_{n}", "skipped"), set_var(f"{n}_result", "skipped"))
                ]
                skipped += [x for _, x in turn]
                if k in ruled:
                    assert isinstance(s, Stage) and s.run_if is not None
                    p.flow(f"run_{k}", f"call_{k}", f"${{{self.cond(s.run_if)}}}", hint=f"run_{k}")
                p.node(f"skip_{k}", "xor", "Skipped", listeners=[("start", x) for x in skipped])
                if k in ruled:
                    p.flow(f"run_{k}", f"skip_{k}", name="Skip", default=True)
                if k in gates and gates[k].if_not_met == "skip":
                    p.flow(f"met_{k}", f"skip_{k}", name="Skip", default=True)
                p.node(f"ran_{k}", "xor")
                p.flow(f"call_{k}", f"ran_{k}")
                p.flow(f"skip_{k}", f"ran_{k}")
            if len(succs[k]) > 1:
                p.node(f"split_{k}", "par")
                p.flow(f"ran_{k}" if k in guarded else f"call_{k}", f"split_{k}")
            for nxt in succs[k]:
                p.flow(out(k), inn(nxt))
        last = out(sinks[0])
        if len(sinks) > 1:
            last = p.node("join_end", "par")
            for s in sinks:
                p.flow(out(s), last)
        return last

    def after_gate(
        self, p: Proc, s: Stage | SubflowUse, gate: str, go: str, *, in_sub: bool
    ) -> None:
        """Issue 546: from a gate that opened on to the stage (`go`), or, when a trigger failed, to
        what its `if_not_met` says. The skip itself is wired with the stage (`wire`)."""
        k, how = s.key, s.if_not_met
        if how != "skip" and not isinstance(how, NotMetReject):
            p.flow(gate, go)
            return
        met = p.node(f"met_{k}", "xor", "Triggers met?")
        p.flow(gate, met)
        p.flow(met, go, f"${{{' && '.join(map(trigger_met, s.after))}}}")
        if how == "skip":
            return
        # a job of its own: the step or stage whose end failed the trigger commits first
        no = p.node(f"{UNMET}{k}", "throw", "Triggers not met", async_before=True)
        p.flow(met, no, name="Reject", default=True)
        stage = s if isinstance(s, Stage) else self.wf.subflows[s.use].stages[0]
        self.close(p, no, stage, "rejected", rethrow=in_sub)

    @staticmethod
    def endings(stage: Stage) -> list[Ending]:
        """How a step of `stage` can end the case. A catch for a reject only where one can
        happen, so a draft that rejects no case compiles as before issue 552."""
        rejects = any(
            any(x.to == "@reject" for x in [*t.outcomes, *t.route])
            or (t.approval and t.approval.allow_reject and t.approval.on_reject == "reject_case")
            or any(b.do == "reject_case" for _, b in breaches(t))  # issue 516
            or (t.after and isinstance(t.if_not_met, NotMetReject))  # issue 548
            for t in _tasks(stage)
        )
        return ["closed", "rejected"] if rejects else ["closed"]

    def close(
        self, p: Proc, boundary: str, stage: Stage, how: Ending, *, rethrow: bool = False
    ) -> None:
        """A close (or a reject, issue 552) caught at `boundary` ends the case. In a
        flow with cleanup (issue 247) it is thrown on as `CLOSING_<stage>` to an interrupting
        event subprocess, which cancels every running stage (so no second close
        can end the case mid-cleanup), then throws compensation: each finished stage's cleanup,
        and waits for them. Thrown there, the compensation reaches the process scope, as the
        withdraw's does."""
        if not self.cleans or rethrow:
            p.flow(boundary, self.closed(stage, how, rethrow=rethrow))
            return
        k = stage.key
        verb, status = ("Close", "closing") if how == "closed" else ("Reject", "rejecting")
        sub, code, name = f"{verb.lower()}-{k}", f"{status.upper()}_{k}", f"{verb} in {stage.name}"
        sets = CLOSING + [("case_status", f"{status}:{k}")]
        p.flow(boundary, End(name, error=code, sets=sets))
        if sub in p.nodes:  # a step of the stage can reject the case, and so can its trigger
            return
        outer, p.scope = p.scope, p.node(sub, "watch", name)
        p.node(f"{sub}-start", "start", how.title(), error=code)
        p.node(f"{sub}-cleanup", "compensate", "Clean up")  # a stage key has no "-"
        p.flow(f"{sub}-start", f"{sub}-cleanup")
        p.flow(f"{sub}-cleanup", replace(self.closed(stage, how), terminate=False), hint=sub)
        p.scope = outer

    def cleanup_handler(self, p: Proc, key: str, stage: Stage, host: str) -> None:
        """Issue 247: `host`, the stage's call activity, gets a compensation boundary, whose
        handler calls the stage's cleanup process. The engine starts a compensation handler in the
        closing step's transaction, ignoring asyncBefore: the cleanup process's start is async
        instead."""
        k = stage.key
        handler = p.node(
            f"cleanup-{k}",
            "call",
            f"Clean up {stage.name}",
            called=cleanup_process_key(key, k),
            for_compensation=True,
        )
        p.node(f"undo-{k}", "boundary", "Clean up", host=host, handler=handler)

    def cleanup(self, flow: Flow, stage: Stage) -> Proc:
        """A stage's cleanup steps, in order, as a process of their own (issue 247)."""
        key = cleanup_process_key(process_key(self.slug, flow.key), stage.key)
        p = Proc(key, f"Clean up {stage.name}", startable=False)
        self.stage_key, self.milestones, self.wakes, self.lanes_read = stage.key, {}, {}, set()
        self.where = f"{flow.key}.{stage.key}"
        self.here, self.undone, self.noes = None, set(), []
        marks = _marks(stage)
        self.due = {c.id: _is(m, "true") for c, m in zip(stage.cleanup, marks, strict=False)}
        ways = {t.id: self.entry(t) for t in stage.cleanup}
        # issue 525: it takes the marks from the case as it starts, and gives none back
        root = "execution.getRootProcessInstanceId()"
        take = [
            ("start", f"${{{x}}}")
            for m in dict.fromkeys(marks)
            for x in (
                f"execution.setVariable('{m}', {ROOT}.getVariable({root}, '{m}'))",
                f"{ROOT}.removeVariable({root}, '{m}')",
            )
        ]
        p.drops = sorted({m for s in flow.stages if isinstance(s, Stage) for m in _marks(s)})
        # a job of its own (issue 261): a failing start is retried, then an incident, never a
        # rollback of the reject or withdraw that closed the case
        more = {"listeners": take} if take else {}
        p.node("start", "start", "Start", async_before=True, **more)
        p.flow("start", self.entry(stage.cleanup[0]))
        p.node("done", "end", "Done")
        self.seq(p, stage.cleanup, "done", self.rule_fields(flow), ways)
        self.due = {}
        return p

    @staticmethod
    def closed(stage: Stage, how: Ending, *, rethrow: bool = False) -> End:
        """Where a close in `stage` ends: the case (flow), or its code thrown on (sub-flow)."""
        name = f"{how.title()} in {stage.name}"
        if rethrow:
            return End(name, error=f"{how.upper()}_{stage.key}")
        return End(
            name, terminate=True, sets=[("stage", name), ("case_status", f"{how}:{stage.key}")]
        )

    def subflow(self, sub_key: str) -> Proc:
        """A shared sub-flow: `main` without the start form and `case_status` (S3-54)."""
        sub = self.wf.subflows[sub_key]
        key = subflow_process_key(self.slug, sub_key)
        p = Proc(key, sub.name, startable=False)
        listeners = self.gate_start(sub.stages)
        if listeners:  # a use that runs again starts with the marks its last run left the case
            names = {f"m_{k}" for s in sub.stages if gated(s) for k in after_keys(s.after)}
            listeners += [
                ("start", f"${{execution.setVariable('{n}', null)}}") for n in sorted(names)
            ]
        p.node("start", "start", "Start", **({"listeners": listeners} if listeners else {}))
        last = self.wire(p, key, sub.stages, in_sub=True)
        p.flow(last, End("Done"), hint="done")
        return p

    # ── one process per stage (compile_module + add_task) ──

    def stage(self, flow: Flow | str, stage: Stage) -> Proc:
        """A stage's process; `flow` is its flow, or the key of the sub-flow that holds it."""
        if isinstance(flow, Flow):
            key = f"{process_key(self.slug, flow.key)}__{stage.key}"
            rule_fields = self.rule_fields(flow)
        else:
            key = f"{subflow_process_key(self.slug, flow)}__{stage.key}"
            users = [f for f in self.wf.flows if any(_uses(e, flow) for e in f.stages)]
            rule_fields = list(dict.fromkeys(x for f in users for x in self.rule_fields(f)))
        p = Proc(key, stage.name, startable=False)
        self.stage_key, self.stage_dept = stage.key, stage.department
        self.where = f"{flow.key if isinstance(flow, Flow) else f'sub__{flow}'}.{stage.key}"
        self.here = stage
        self.milestones, self.wakes, self.lanes_read = {}, {}, lanes_read(stage)
        outside: set[str] = set()
        """The steps other stages (not steps) wait for."""
        for other in flow.stages if isinstance(flow, Flow) else []:
            for a in after_triggers(other.after) if isinstance(other, Stage) else []:
                if isinstance(a, StepRef) and a.stage == stage.key:
                    self.milestones.setdefault(a.step, []).append(a)
                    outside.add(a.step)
            for t in _waiting(other):
                for a in after_triggers(t.after):
                    if isinstance(a, StepRef) and a.stage == stage.key:
                        self.milestones.setdefault(a.step, []).append(a)
                        process = f"{key.removesuffix(stage.key)}{other.key}"
                        if process not in self.wakes.setdefault(a.step, []):
                            self.wakes[a.step].append(process)
        if waiting := _waiting(stage):
            own = {over_flag(*x) for x in self.lanes_read} | {step_go_flag(t.id) for t in waiting}
            p.drops = sorted({*own, WAKE, GATE_TURN})
        self.noes, self.lane_end = _noes(stage), "done"
        ways = {t.id: self.entry(t) for t in _tasks(stage)}
        fresh: dict[str, Any] = {}
        if self.noes:
            flags = [no_flag(x) for x in self.noes]
            added = [w.then.add_step for w in stage.watch if w.then.add_step is not None]
            if isinstance(flow, Flow):
                added += [b.step for b in flow.broadcasts if stage.key in b.stages]
            inside = [*_inside(stage.tasks), *added]
            flags += [opened_flag(_key(x)) for x in inside]
            flags += [again_flag(x.key) for x in inside if isinstance(x, ForEachBlock)]
            # on the start event: a repair may send the running stage back to it
            clear = [("start", set_var(f, "false")) for f in flags]
            turn = ("start", f"${{execution.setVariable('{NO_TURN}', 0)}}")
            fresh = {"listeners": [*clear, turn]}
            p.drops = sorted({*p.drops, *flags, NO_TURN})
        p.node("start", "start", "Start", **fresh)
        p.flow("start", self.entry(stage.tasks[0]))
        self.undone = {c.undoes for c in stage.cleanup if c.undoes}
        self.finished = [(m, "true") for m in _marks(stage) if m == f"zm_did__{stage.key}"][:1]
        done = [("start", set_var(f"{stage.key}_result", "completed"))] if self.results else []
        if self.noes:  # as it ends: a step a watch or a broadcast opened may say no after `done`
            done = [("start", set_var(f"{stage.key}_result", "completed"))]
            rejected = f"execution.setVariable('{stage.key}_result', 'rejected')"
            p.ends = [f"${{{self.ending()} ? {rejected} : null}}"]
        done += [("start", set_var(*x)) for x in self.finished]
        p.node("done", "end", "Done", **({"listeners": done} if done else {}))
        self.seq(p, stage.tasks, "done", rule_fields, ways)
        for step in dict.fromkeys([*self.milestones, *sorted(self.undone)]):
            waiters = self.wakes.get(step)
            # issue 548: only steps of this stage; a cleanup (issue 525) may run before it ends
            if waiters == [p.pid] and step not in outside | self.undone:
                continue
            if f"{step}__ms" in p.nodes:
                p.nodes[f"{step}__ms"]["listeners"][:0] = self.handover(stage, step)
        for w in self.watches(flow, stage):
            self.watch(p, w, rule_fields, ways)
        if self.escalates(flow):  # issue 248: only a flow that opts in, so others stay identical
            self.escalation(p)
        if isinstance(flow, Flow):
            for b in flow.broadcasts:
                if stage.key in b.stages:
                    self.broadcast(p, flow, b, stage, rule_fields, ways)
        return p

    def escalates(self, flow: Flow | str) -> bool:
        """Issue 248: the flow (or a flow using the sub-flow) lets steps be escalated by hand."""
        if isinstance(flow, Flow):
            return flow.escalate_to is not None
        return any(
            f.escalate_to is not None and any(_uses(e, flow) for e in f.stages)
            for f in self.wf.flows
        )

    def escalation(self, p: Proc) -> None:
        """Issue 248: a non-interrupting message event subprocess (`zm_escalate`) that opens an
        "Escalation" task beside the stage's own steps, which carry on. The API correlates the
        message to the stage's instance with the target's candidate groups (`zm_esc_groups`), the
        task's name (`zm_esc_name`), the reason (`zm_esc_reason`, the task's description) and the
        escalation's id (`zm_esc_id`, kept on the task); the correlation creates the task in the
        same transaction, so a later escalation's values can't reach it. Each value is the API's
        data, read as a variable: never an expression built from it."""
        p.node(ESCALATE_NODE, "watch", "Escalation")
        outer, p.scope = p.scope, ESCALATE_NODE
        start = p.node(f"{ESCALATE_NODE}__start", "start", "Escalated", message=ESCALATE_MESSAGE)
        p.node(
            ESCALATION_TASK,
            "task",
            "Escalation",
            form=form_key(ESCALATION_TASK),
            groups="${zm_esc_groups}",
            task_listeners=[
                ("create", "${task.setName(zm_esc_name)}"),
                ("create", "${task.setDescription(zm_esc_reason)}"),
                ("create", "${task.setVariableLocal('zm_escalation', zm_esc_id)}"),
            ],
        )
        p.flow(start, ESCALATION_TASK)
        p.flow(ESCALATION_TASK, End("Answered"), hint=ESCALATE_NODE)
        p.scope = outer
        self.forms[ESCALATION_TASK] = build_form(
            self.wf, None, outcome_var=None, outcomes=[], show=[]
        )
        self.routing[ESCALATION_TASK] = []

    def broadcast(
        self,
        p: Proc,
        flow: Flow,
        b: Broadcast,
        stage: Stage,
        rule_fields: list[str],
        ways: Mapping[str, str],
    ) -> None:
        """Issue 248: a non-interrupting message event subprocess that opens the broadcast's step
        beside the stage's own; the stage waits for it too. One message per stage
        (`broadcast_message`): the API sends it to every waiting instance (no filter) or to each
        selected case by its business key."""
        sid = f"{BROADCAST_PREFIX}{b.key}"
        p.node(sid, "watch", b.label)
        outer, p.scope = p.scope, sid
        start = p.node(
            f"{sid}__start", "start", b.label, message=broadcast_message(flow.key, b.key, stage.key)
        )
        end = p.node(f"{sid}__end", "end", "Done")
        p.flow(start, self.added(p, sid, b.step, end))
        self.seq(p, [b.step], end, rule_fields, ways)
        p.scope = outer

    def watches(self, flow: Flow | str, stage: Stage) -> list[Watch]:
        """The stage's own watches, then the flow's that read a field the stage's forms fill."""
        if not isinstance(flow, Flow):  # shortcut: a flow's watch skips sub-flow stages
            return list(stage.watch)
        fills = stage_fills(self.wf, stage)
        return [*stage.watch, *(w for w in flow.watch if watched_fields(w) & fills)]

    def watch(self, p: Proc, w: Watch, rule_fields: list[str], ways: Mapping[str, str]) -> None:
        """A non-interrupting conditional event subprocess (issue 249): it starts when a write of
        a field it reads leaves `when` holding (or `when` holds as the stage starts). Once per
        case unless `repeat`: it sets its flag first, and the rule reads the flag. The flag is
        the case's main instance's: a stage's own would reach the main one only when the stage
        ends, so a flow's watch in two stages at once would fire in each."""
        sid, flag = watch_node(w.key), watch_flag(w.key)
        cond = self.cond(w.when)
        on_case = f"{ROOT}.getVariable(execution.getRootProcessInstanceId(), '{flag}')"
        if not w.repeat:
            cond = f"({cond}) && {on_case} != 'true'"
        set_flag = (
            f"${{{ROOT}.setVariable(execution.getRootProcessInstanceId(), '{flag}', 'true')}}"
        )
        read = fields_read(w.when)
        p.node(
            sid,
            "watch",
            f"Watch {w.key}",
            listeners=[] if w.repeat else [("start", set_flag)],
        )
        outer, p.scope = p.scope, sid
        exits = w.then.exits
        finish = exits == "stage" and w.then.others == "finish"
        start = p.node(
            watch_start(w.key),
            "start",
            "Value changed",
            condition=f"${{{cond}}}",
            # the engine takes one name: a rule over several fields runs on every write
            variable=read[0] if len(read) == 1 else None,
            # #392: an exit criterion cancels the stage's other work, then ends as a reject does
            **({"interrupting": True} if exits and not finish else {}),
        )
        if finish:  # issue 552: beside the stage's open steps, which go on
            # issue 753: as a job too, for a write of variables may find only waits open
            no = self.no(p, sid, "Stage rejected", async_before=True)
            p.flow(start, no)
            p.flow(no, p.node(watch_end(w.key), "end", "Done"))
            p.scope = outer
            return
        if exits:
            # issue 753: as a job. Operaton 2.2.2 fails with a NullPointerException when a write of
            # variables ends the process they are written to (PvmExecutionImpl.dispatchScopeEvents)
            end = self.rejected("close_case" if exits == "case" else "end_stage")
            assert isinstance(end, End)
            p.flow(start, replace(end, async_before=True))
            p.scope = outer
            return
        end = p.node(watch_end(w.key), "end", "Done")
        step = w.then.add_step
        if step is None:  # notify: the worker reads the start event from history
            p.flow(start, end)
        else:
            p.flow(start, self.added(p, sid, step, end))
            self.seq(p, [step], end, rule_fields, ways)
        p.scope = outer

    def added(self, p: Proc, sid: str, step: Task, end: str) -> str:
        """Where the watch or broadcast `sid` enters the step it opens. It may open it again and
        again, so once the stage is ending it doesn't, also when the step was open before."""
        if not self.noes:
            return self.entry(step)
        gw = p.node(f"{sid}{GO_END}", "xor", "Stage ending?")
        p.flow(gw, end, f"${{{self.ending()}}}", "Not opened")
        p.flow(gw, self.entry(step), name="Go on", default=True)
        return gw

    def ending(self) -> str:
        """The condition that a step has ended the stage and its open steps are to finish
        (issue 552)."""
        return "(" + " || ".join(_is(no_flag(x), "true") for x in self.noes) + ")"

    def no(self, p: Proc, who: str, name: str, **node: Any) -> str:
        """Issue 552: the event a case passes when `who` ends the stage but lets its other open
        steps finish: no step opens after it, and what waits in the stage goes on."""
        marks = [("start", set_var(no_flag(who), "true")), ("start", RAISE_NO_TURN)]
        return p.node(f"{who}{NO_END}", "throw", name, listeners=marks, **node)

    def not_opened(
        self, p: Proc, gw: str, item: StageItem, nxt: str, go: str, *, enters: bool = True
    ) -> None:
        """Issue 552: the gateway `gw` in front of `item` skips it, to `nxt`, when the stage is
        ending and the case was never in it; else it goes on to `go`, and is in it if `enters`.
        A case moved here from an older release has no flags, and skips nothing: a step sent back
        must not be lost."""
        key = _key(item)
        p.node(gw, "xor", "Stage ending?")
        c = f"${{{self.ending()} && {_is(opened_flag(key), 'false')}}}"
        p.flow(gw, nxt, c, "Not opened", listeners=self.nobody(key, self.nobodies))
        marks = [("take", set_var(opened_flag(key), "true"))] if enters else []
        if isinstance(item, ForEachBlock):  # entered now, it is done again: so is each item's work
            again = f"{self.ending()} ? 'true' : 'false'"
            marks.append(("take", f"${{execution.setVariable('{again_flag(key)}', {again})}}"))
        if isinstance(item, WaitStep):
            marks.append(("take", RAISE_NO_TURN))
        p.flow(gw, go, name="Go on", default=True, listeners=marks)

    def or_ending(self, p: Proc, wait: str, gw: str, to: str) -> None:
        """Issue 552: what waits at the event-based gateway `gw` also goes on, to `to`, once the
        stage is ending: nothing would open after the wait."""
        over = p.node(
            f"{wait}{OVER_END}", "until", "Stage ending", condition=f"${{{self.ending()}}}"
        )
        p.flow(gw, over)
        p.flow(over, to)

    def entry(self, item: StageItem) -> str:
        """Where the flow enters a step or block: with `noes`, a gateway that may skip it."""
        return f"{_key(item)}{GO_END}" if self.noes else self.way_in(item)

    def way_in(self, item: StageItem) -> str:
        """Where a step or block starts (#215)."""
        if self.noes and isinstance(item, WaitStep) and item.wait.timeout is None:
            return f"{item.id}{OR_END}"
        if isinstance(item, Parallel | Decision | ForEachBlock):
            return item.key
        if isinstance(item, StartCaseStep | WaitStep | RuleStep | IntegrationStep):
            return item.id
        if item.after:
            return step_gate(item.id)
        return f"{item.id}_skip" if item.skip_if is not None or item.id in self.due else item.id

    def step_wait(self, p: Proc, t: Task, nxt: str) -> None:
        """Issue 548: the gate in front of a step with a trigger of its own, in its stage's
        process, so whatever ends the stage ends the wait too. Raising the count as the case gets
        there (`GATE_TURN`), a trigger met at that moment can't be missed by both."""
        tid, how = t.id, t.if_not_met
        assert self.here is not None
        marks = StepMarks(self.here, tid)
        opens = gate_condition(t, marks)
        gate = p.node(
            step_gate(tid),
            "until",
            f"{t.name}, waiting for its triggers",
            condition=f"${{{self.ending()} || ({opens})}}" if self.noes else f"${{{opens}}}",
            listeners=[("start", ROOT_TURN), *([("start", RAISE_NO_TURN)] if self.noes else [])],
        )
        go = self.way_in(t.model_copy(update={"after": []}))
        if self.noes:  # what it waits for may never come once the stage is ending
            still = f"{tid}{STILL_END}"
            met_next = how == "skip" or isinstance(how, NotMetReject)
            self.not_opened(p, still, t, nxt, f"{tid}__met" if met_next else go)
            p.flow(gate, still)
            gate = still
            if not met_next:
                return
        if how != "skip" and not isinstance(how, NotMetReject):
            p.flow(gate, go)
            return
        met = p.node(f"{tid}__met", "xor", "Triggers met?")
        if not self.noes:
            p.flow(gate, met)
        p.flow(met, go, f"${{{' && '.join(trigger_met(a, marks) for a in t.after)}}}")
        if how == "skip":
            p.flow(met, nxt, name="Skip", default=True)
            return
        # a job of its own, as a stage's
        no = p.node(step_unmet(tid), "throw", "Triggers not met", async_before=True)
        p.flow(met, no, name="Reject", default=True)
        p.flow(no, REJECTED)

    def lane_listeners(self, block: str, lane: int | None = None) -> dict[str, Any]:
        """Issue 548: a lane a waiting step beside it reads says when it ends; the block forgets it
        as it starts (again). A block nothing reads compiles as before."""
        flags = [over_flag(b, n) for b, n in sorted(self.lanes_read)
                 if b == block and lane in (None, n)]  # fmt: skip
        if lane is None:
            found = [("start", f"${{execution.setVariable('{f}', null)}}") for f in flags]
        else:
            found = [("start", x) for f in flags for x in (ROOT_TURN, set_var(f, "true"))]
        return {"listeners": found} if found else {}

    def seq(
        self,
        p: Proc,
        items: Sequence[StageItem],
        nxt: str,
        rule_fields: list[str],
        ways: Mapping[str, str],
    ) -> str:
        """A sequence of steps and blocks that goes on to `nxt` (flows into it come first, for a
        stable output); returns where it is entered."""
        for i, item in enumerate(items):
            after = self.entry(items[i + 1]) if i + 1 < len(items) else nxt
            if self.noes:
                self.nobodies = rule_fields
                self.gate(p, item, after)
            if isinstance(item, Parallel):
                self.parallel(p, item, after, rule_fields, ways)
            elif isinstance(item, Decision):
                self.decision(p, item, after, rule_fields, ways)
            elif isinstance(item, StartCaseStep):
                self.start_case(p, item, after)
            elif isinstance(item, ForEachBlock):
                self.for_each(p, item, after, rule_fields, ways)
            elif isinstance(item, WaitStep):
                self.wait(p, item, after, ways)
            elif isinstance(item, RuleStep):
                self.rule_step(p, item, after, rule_fields)
            elif isinstance(item, IntegrationStep):
                self.integration(p, item, after, rule_fields, ways)
            else:
                self.task(p, item, after, rule_fields, ways)
        return self.entry(items[0]) if items else nxt

    def gate(self, p: Proc, item: StageItem, nxt: str) -> None:
        """Issue 552: the gateway `entry` names. A step with a trigger of its own is entered only
        past its triggers (`step_wait`)."""
        waits = isinstance(item, Task) and bool(item.after)
        self.not_opened(p, self.entry(item), item, nxt, self.way_in(item), enters=not waits)

    def lane(
        self,
        p: Proc,
        items: Sequence[StageItem],
        end: str,
        rule_fields: list[str],
        ways: Mapping[str, str],
    ) -> None:
        """`seq` for one of several at once, which ends at `end`."""
        outer, self.lane_end = self.lane_end, end
        self.seq(p, items, end, rule_fields, ways)
        self.lane_end = outer

    def parallel(
        self, p: Proc, b: Parallel, nxt: str, rule_fields: list[str], ways: Mapping[str, str]
    ) -> None:
        """Lanes at once (#215). An XOR merge first: a parallel gateway with two incoming flows (a
        skip rule, or two buttons to the next step) is a join, and would wait forever for both;
        each lane ends in an XOR merge too, so it brings the join one token, however it ran."""
        k = b.key
        p.node(k, "xor", **self.lane_listeners(k))
        p.node(f"{k}__split", "par")
        p.node(f"{k}__join", "par")
        p.flow(k, f"{k}__split")
        for li, lane in enumerate(b.lanes):
            end = p.node(f"{k}__lane{li}", "xor", **self.lane_listeners(k, li))
            p.flow(f"{k}__split", self.entry(lane[0]))
            self.lane(p, lane, end, rule_fields, ways)
            p.flow(end, f"{k}__join")
        p.flow(f"{k}__join", nxt)

    def decision(
        self, p: Proc, b: Decision, nxt: str, rule_fields: list[str], ways: Mapping[str, str]
    ) -> None:
        """`first`: an exclusive gateway, the first branch that holds in order, else its default
        flow, `otherwise`. `all`: a parallel split into one lane per branch, each behind its own
        rule (and `otherwise` behind none of them holding), joined; no inclusive gateway, whose
        join can wait on tokens elsewhere in the process (#215)."""
        k = b.key
        conds = [self.cond(br.when) for br in b.branches]
        if b.mode == "first":
            p.node(k, "xor", b.name)
            for bi, (br, c) in enumerate(zip(b.branches, conds, strict=True)):
                self.ask(p, k, (k, 0), b.name, br.when)
                p.flow(k, self.entry(br.steps[0]), f"${{{c}}}", br.label, hint=f"{k}_b{bi}")
                self.seq(p, br.steps, nxt, rule_fields, ways)
            p.flow(
                k,
                self.entry(b.otherwise[0]) if b.otherwise else nxt,
                name="Otherwise",
                default=True,
            )
            self.seq(p, b.otherwise, nxt, rule_fields, ways)
            return
        p.node(k, "xor", b.name, **self.lane_listeners(k))  # a merge, as before a parallel block
        p.node(f"{k}__split", "par")
        p.node(f"{k}__join", "par")
        # asked before the split: two branches at once would ask for one field twice
        asks = [self.ask(p, k, (k, 0), b.name, br.when) for br in b.branches]
        p.flow(k, f"{k}__split", default=any(asks))
        lanes = [(br.label, c, br.steps) for br, c in zip(b.branches, conds, strict=True)]
        if b.otherwise:
            lanes.append(("Otherwise", " && ".join(f"!({c})" for c in conds), b.otherwise))
        for li, (label, c, steps) in enumerate(lanes):
            gw = p.node(f"{k}__b{li}", "xor", f"{label}?")
            end = p.node(f"{k}__b{li}_end", "xor", **self.lane_listeners(k, li))
            p.flow(f"{k}__split", gw)
            p.flow(gw, self.entry(steps[0]), f"${{{c}}}", label)
            self.lane(p, steps, end, rule_fields, ways)
            p.flow(gw, end, name="Not needed", default=True)
            p.flow(end, f"{k}__join")
        p.flow(f"{k}__join", nxt)

    def for_each(
        self, p: Proc, b: ForEachBlock, nxt: str, rule_fields: list[str], ways: Mapping[str, str]
    ) -> None:
        """Issue 218: an embedded sub-process, parallel multi-instance, one instance per item. The
        cardinality is `<field>_count`, which the API sends with the form that fills the field
        (a collection would have to be a `java.util.Collection`,
        MultiInstanceActivityBehavior.java:110-131 at v2.2.2); null (never filled) runs none.
        Each instance has its `loopCounter`, by which the API names the item on its tasks.
        Issue 262: `sequential` runs one instance at a time; `until` is the completion condition,
        checked as each instance ends."""
        if not FIELD_KEY.fullmatch(b.for_each):
            raise CompileError(f"{b.for_each!r} of {b.key} is not a field key")
        n = count_var(b.for_each)
        label = self.wf.fields[b.for_each].label
        until = f"${{{self.cond(b.until)}}}" if b.until is not None else None
        seq = {"sequential": True} if b.order == "sequential" else {}
        p.node(b.key, "sub", f"For each: {label}", mi=(f"${{{n} == null ? 0 : {n}}}", until), **seq)
        outer, p.scope = p.scope, b.key
        # issue 262: what `until` reads of the block starts null on each item, so a field an
        # item leaves blank can't stop the loop with an earlier item's (or an earlier run's) value
        inside = [x for x, _, _ in stage_items(b.steps, "", Place(())) if isinstance(x, Task)]
        filled = {
            v for x in inside for f in _filled(self.wf, x) for v in (f, count_var(f), sum_var(f))
        }
        reset = [f for f in fields_read(b.until) if f in filled] if b.until is not None else []
        listeners = [("start", f"${{execution.setVariable('{f}', null)}}") for f in reset]
        for x in inside:  # issue 546: a step another stage waits for (`milestone`)
            strict = [r for r in self.milestones.get(x.id, []) if r.needs != "ended"]
            for flag in dict.fromkeys(map(milestone_flag, strict)):
                own, n_done = _each_vars(flag)
                first = f"execution.setVariable('{n_done}', 0)"  # item 0 starts first
                listeners.append(("start", f"${{loopCounter == 0 ? {first} : null}}"))
                listeners.append(("start", f"${{execution.setVariableLocal('{own}', 'false')}}"))
        for x in _inside(b.steps) if self.noes else []:  # issue 552: each item its own
            local = f"execution.setVariableLocal('{opened_flag(_key(x))}', {again_flag(b.key)})"
            listeners.append(("start", f"${{{local}}}"))
        p.node(
            f"{b.key}__fe_start", "start", "Item", **({"listeners": listeners} if listeners else {})
        )
        end = p.node(f"{b.key}__fe_end", "end", "Item done")
        p.flow(f"{b.key}__fe_start", self.entry(b.steps[0]))
        self.seq(p, b.steps, end, rule_fields, ways)
        p.scope = outer
        p.flow(b.key, nxt)

    def start_case(self, p: Proc, step: StartCaseStep, nxt: str) -> None:
        """A step the worker runs: it opens a case of another flow (#223), and with `wait` the
        stage then waits for the message the worker correlates when that case ends."""
        sid = step.id
        p.node(sid, "external", step.name, topic=START_CASE_TOPIC)
        self.routing[sid] = [f"{sid}_child", f"{sid}_result"]
        if not step.start_case.wait:
            p.flow(sid, nxt)
            return
        p.node(f"{sid}_wait", "message", step.name, message=child_done_message(sid))
        p.flow(sid, f"{sid}_wait")
        p.flow(f"{sid}_wait", nxt)

    def integration(
        self,
        p: Proc,
        step: IntegrationStep,
        nxt: str,
        rule_fields: list[str],
        ways: Mapping[str, str],
    ) -> None:
        """A connector the worker runs (#245). With `on_error`, the worker's BPMN error (the other
        side refused the data) takes the case to that step of the stage; without, it is an incident,
        as a failure that is out of tries is."""
        sid, it = step.id, step.integration
        p.node(sid, "external", step.name, topic=connector_topic(it.connector))
        self.routing[sid] = _read(self.filled(it.outputs.values()), rule_fields)
        p.flow(sid, nxt)
        if it.on_error is not None:
            error = connector_error(it.connector)
            p.node(f"{sid}__refused", "boundary", "Refused", host=sid, error=error)
            to = it.on_error.to
            p.flow(f"{sid}__refused", ways.get(to, to))

    def rule_step(self, p: Proc, step: RuleStep, nxt: str, rule_fields: list[str]) -> None:
        """A business rule task (#228): the release's decision for the table, each output into
        `<rule>__<output>` for routing and approvers. With `ask` (issue 498), a case no row
        matches waits for a person, who gives the outputs instead. A collecting table (issue 557)
        says which rows matched, and the worker puts what they give in its field."""
        table = self.wf.rules[step.rule]
        outputs = [(v, o.key) for v, o in zip(self.outputs(step), table.outputs, strict=False)]
        found = found_var(step.id) if table.into is not None else None
        p.node(
            step.id,
            "rule",
            step.name,
            decision=decision_key(self.slug, step.rule),
            outputs=outputs,
            found=found,
            # #261: work after the user's step, so a decision that throws is a retried job (then
            # an incident on this step), never a rollback of the submit before it
            async_before=True,
        )
        answers, given = [var for var, _ in outputs], nxt
        if table.into is not None:
            fill = p.node(f"{step.id}__fill", "external", step.name, topic=RULE_TOPIC)
            p.flow(fill, nxt)
            given = fill
            answers = _read(self.filled([table.into]), rule_fields)
            if table.into in self.for_each_fields or count_var(table.into) in rule_fields:
                answers.append(count_var(table.into))
            self.routing[step.id] = answers
        if table.ask is None:
            p.flow(step.id, given)
            return
        gw = p.node(f"{step.id}_gw", "xor", "A row matches?")
        aid = f"{step.id}__ask"
        # every row gives every output: the first is null only when none matched
        none = (
            f"${{{found} == '[]'}}"
            if found
            else f"${{execution.getVariable('{outputs[0][0]}') == null}}"
        )
        p.flow(step.id, gw)
        p.flow(gw, aid, none, "No")
        p.flow(gw, given, name="Yes", default=True)
        p.node(aid, "task", step.name, form=form_key(aid), groups=self.asked(table))
        self.forms[aid] = self.ask_form(step.rule, table)
        self.routing[aid] = answers
        p.flow(aid, nxt)

    def asked(self, table: RuleTable) -> str:
        """The candidate groups of who a rule table asks, comma-joined."""
        assert table.ask is not None
        a = table.ask
        return ",".join(self.groups_for(a.department, a.level, a.or_above))

    def ask_form(self, rule: str, table: RuleTable) -> FormSpec:
        """What they fill in: the table's outputs (or the field it fills, issue 557), beside its
        inputs (issue 498). A person comes
        with the groups the table tested (`person_var`), which the API puts in words."""
        org = self.wf.org
        groups = {
            group_id(d.key, lv.n): f"{d.name} L{lv.n}" for d in org.departments for lv in d.levels
        } | {role_group(r.key): r.name for r in org.roles}
        fields = {
            rule_var(rule, o.key): FieldDef(
                type="select" if o.type == "group" else o.type,
                label=o.key.replace("_", " ").capitalize(),
                required=True,
                options=[Option(id=k, label=n) for k, n in groups.items()]
                if o.type == "group"
                else o.options,
            )
            for o in table.outputs
            if table.into is None
        }
        if table.into is not None:
            asks = {"required": True, "hidden": False, "visible_if": None}
            fields[table.into] = self.wf.fields[table.into].model_copy(update=asks)
        rows = [[Cell(field=k)] for k in fields]
        title = f"No row of {table.name} matches this case"
        form = Form(sections=[Section(key="answer", title=title[:200], rows=rows)])
        wf = self.wf.model_copy(update={"fields": {**self.wf.fields, **fields}})
        show = [
            x
            for k in table.inputs
            for x in ([k, person_var(k)] if input_type(k, self.wf.fields) == "user" else [k])
        ]
        return build_form(wf, form, show=show)

    def wait(self, p: Proc, step: WaitStep, nxt: str, ways: Mapping[str, str]) -> None:
        """A timer the stage waits on (issue 220): a date field's value (`timeDate`, an ISO date
        string) or a duration from reaching it. An empty date doesn't wait (`PT0S`, which the
        engine's due-date calendar reads as a duration): a null `timeDate` would fail the
        transaction and leave the case stuck. An event (issue 244) is a message catch, or with a
        timeout an event-based gateway: whichever comes first, the message or the timer."""
        if step.wait.event is not None:
            self.wait_event(p, step, nxt, ways)
            return
        if step.wait.until is not None:
            f = step.wait.until
            p.node(step.id, "timer", step.name, date=f"${{empty {f} ? 'PT0S' : {f}}}")
        else:
            p.node(step.id, "timer", step.name, duration=step.wait.after)
        p.flow(step.id, nxt)
        self.wait_or(p, step, nxt)

    def wait_or(self, p: Proc, step: WaitStep, nxt: str) -> None:
        """Issue 552: with `noes`, a plain wait is an event-based gateway: it, or the stage's
        ending."""
        if self.noes:
            gw = p.node(self.way_in(step), "evgw", step.name)
            p.flow(gw, step.id)
            self.or_ending(p, step.id, gw, nxt)

    def wait_event(self, p: Proc, step: WaitStep, nxt: str, ways: Mapping[str, str]) -> None:
        w, sid = step.wait, step.id
        assert w.event is not None
        message = event_message(w.event)
        if w.timeout is None:
            p.node(sid, "message", step.name, message=message)
            p.flow(sid, nxt)
            self.wait_or(p, step, nxt)
            return
        label = next(e.label for e in self.wf.events if e.key == w.event)
        if w.on_timeout == "remind":
            self.wait_remind(p, step, label, message, nxt)
            return
        p.node(sid, "evgw", step.name)
        got = p.node(f"{sid}__event", "message", label, message=message)
        late = p.node(f"{sid}__timeout", "timer", "Timed out", duration=w.timeout)
        p.flow(sid, got)
        p.flow(sid, late)
        p.flow(got, nxt)
        if self.noes:
            self.or_ending(p, sid, sid, nxt)
        on = w.on_timeout
        if on == "close_case":
            p.flow(late, CLOSED)
        else:
            assert isinstance(on, TimeoutTo)  # a step of the stage, as a route's `to`
            p.flow(late, ways.get(on.to, on.to))

    def wait_remind(self, p: Proc, step: WaitStep, label: str, message: str, nxt: str) -> None:
        """`on_timeout: remind`: an embedded sub-process whose message catch stays armed while a
        lane beside it gives the stage's department a follow-up each timeout. The event ends
        the sub-process (a terminate end, which cancels an open follow-up too)."""
        sid, timeout = step.id, step.wait.timeout
        p.node(sid, "sub", step.name)
        outer, p.scope = p.scope, sid
        p.node(f"{sid}__start", "start", "Wait")
        p.node(f"{sid}__split", "par")
        got = p.node(f"{sid}__event", "message", label, message=message)
        late = p.node(f"{sid}__timeout", "timer", "Timed out", duration=timeout)
        rid = f"{sid}__remind"
        groups = ",".join(self.groups_for(self.stage_dept, 1, True))
        p.node(rid, "task", f"Follow up: {step.name}", form=form_key(rid), groups=groups)
        self.forms[rid] = build_form(self.wf, None, outcome_var=None, outcomes=[], show=[])
        self.routing[rid] = []
        p.flow(f"{sid}__start", f"{sid}__split")
        p.flow(f"{sid}__split", got)
        p.flow(f"{sid}__split", late)
        if self.noes:  # issue 552: a follow-up still open goes too, as when the event comes
            over = p.node(
                f"{sid}{OVER_END}", "until", "Stage ending", condition=f"${{{self.ending()}}}"
            )
            p.flow(f"{sid}__split", over)
            p.flow(over, End("Stage ending", terminate=True))
        p.flow(got, End("Received", terminate=True))
        p.flow(late, rid)
        p.flow(rid, late)  # followed up: wait another timeout
        p.scope = outer
        p.flow(sid, nxt)

    def task(
        self,
        p: Proc,
        t: Task,
        nxt: str,
        rule_fields: list[str],
        ways: Mapping[str, str],
    ) -> None:
        if not t.holds_stage:
            self.side_step(p, t, nxt, rule_fields)
            return
        tid = t.id
        approval_ids = self.approval_ids(t)
        done = self.milestone(p, t, nxt)
        after = self.approval_entry(t, approval_ids, 0) if approval_ids else done
        if t.approval is not None and t.approval.if_reopened == "keep":
            # issue 550: a repair that reopens the step sets the flag when it was approved
            asked, after = after, p.node(f"{tid}__kept", "xor", "Approved before?")
            again = ("take", set_var(kept_flag(tid), "kept"))
            kept = f"${{{_is(kept_flag(tid), 'true')}}}"
            p.flow(after, done, kept, "Approval kept", listeners=[again])
            p.flow(after, asked, name="Ask", default=True)

        def target(to: str | None, others: str | None = None) -> str | End:
            if to is None:
                return after
            if to == "@end":
                return "done"
            if to == "@close":
                return CLOSED
            if to == "@reject":
                return REJECTED
            if to == "@reject_stage":
                return self.rejected("end_stage", p, tid, others)
            return ways.get(to, to)  # a route still honours the skip rule and the triggers

        if t.after:
            self.step_wait(p, t, nxt)
        if t.skip_if is not None or tid in self.due:
            why = [f"!({self.due[tid]})"] if tid in self.due else []
            c = " || ".join([*why, *([self.cond(t.skip_if)] if t.skip_if is not None else [])])
            p.node(tid + "_skip", "xor", "Skip?")
            due = f"({self.due[tid]}) && " if tid in self.due else ""  # else it is skipped
            self.ask(p, tid + "_skip", (tid, 0), t.name, t.skip_if, due)
            self.unless(p, tid + "_skip", tid, c, t.skip_if)
            p.flow(tid + "_skip", nxt, f"${{{c}}}", "Skip", listeners=self.nobody(tid, rule_fields))
        perf = t.performer
        if isinstance(perf, InitiatorPerformer):
            who = {"assignee": "${initiator}"}
        elif isinstance(perf, FieldPerformer):
            who = {"assignee": f"${{{perf.from_field}}}"}
        elif isinstance(perf, PeopleFromFieldPerformer):
            if not FIELD_KEY.fullmatch(perf.people_from_field):
                raise CompileError(f"{perf.people_from_field!r} of {tid} is not a field key")
            who = {"users": f"${{{perf.people_from_field}}}"}
        elif isinstance(perf, RolePerformer):
            who = {"groups": role_group(perf.role)}
        else:
            who = {"groups": ",".join(self.groups_for(perf.department, perf.level, perf.or_above))}
        own = [g for g in str(who.get("groups", "")).split(",") if g]
        listeners: dict[str, object] = {}
        if isinstance(perf, FieldAssignee | PeopleFromFieldPerformer) and perf.fallback:
            group = self.fallback_group(perf.fallback, tid)
            key, var = next((k, v[2:-1]) for k, v in who.items())
            # an empty field names nobody (`,`: no candidate, which can't be null) and the
            # fallback's group gets the step (issue 488)
            nobody = "null" if key == "assignee" else "','"
            who = {key: f"${{empty {var} ? {nobody} : {var}}}"}
            give = f"${{empty {var} ? task.addCandidateGroup('{group}') : null}}"
            listeners, own = {"task_listeners": [("create", give)]}, [group]
        if t.approval is not None and t.approval.if_reopened == "keep":
            # sent back to it, not reopened: what was kept is asked again
            flag = kept_flag(tid)
            reset = f"execution.setVariable('{flag}', 'false')"
            listeners["listeners"] = [("start", f"${{{_is(flag, 'kept')} ? {reset} : null}}")]
        if tid in self.noes:  # issue 552: reopened, it hasn't ended the stage any more
            again = ("start", set_var(no_flag(tid), "false"))
            listeners["listeners"] = [*listeners.get("listeners", []), again]
        next_group = None
        if isinstance(perf, LevelPerformer):
            next_group = group_id(perf.department, perf.level + 1)
        p.node(
            tid,
            "task",
            t.name,
            form=form_key(tid),
            **who,
            **listeners,
            **self.sla_args(sla_at(self.wf, t.sla, perf), tid, next_group, own),
            **self.priority_args(t),
        )
        if t.sla is not None and (late := t.sla.on_breach) is not None:
            timer = sla_timer(t.sla, late, self.calendar)
            p.node(f"{tid}_breach", "boundary", "SLA breached", host=tid, timer=timer)
            if late.do == "outcome":  # issue 516: as if the button was pressed, its routes too
                gated = len(t.outcomes) > 1 or bool(t.route)
                chosen = next(o for o in t.outcomes if o.id == late.outcome)
                p.flow(
                    f"{tid}_breach",
                    f"{tid}_gw" if gated else target(chosen.to, chosen.others),
                    listeners=[
                        ("take", set_var(f"{tid}_outcome", chosen.id)),
                        ("take", set_var(f"{tid}_comment", BREACH_COMMENTS["outcome"])),
                        *self.nobody(tid, rule_fields),
                    ],
                )
            else:  # a send-back goes past the step's skip rule, as an approval's
                gone = self.nobody(tid, rule_fields)
                to = late.to or self.rejected(late.do, p, tid, late.others)
                p.flow(f"{tid}_breach", to, listeners=gone)

        outcome_var = f"{tid}_outcome" if t.outcomes else None
        form = self.wf.forms.get(t.form) if t.form else None
        self.forms[tid] = build_form(
            self.wf,
            form,
            outcome_var=outcome_var,
            outcomes=list(t.outcomes),
            show=list(t.show),
            unfilled=t.show_unfilled,
        )
        if (key := t.documents_from) is not None:  # issue 557: the API keeps what the case needs
            of = [o.id for o in self.wf.fields[key].options or []]
            self.forms[tid].schema["x-zm-documents-from"] = {"field": key, "of": of}
        routing = [f for f in self.filled(self.form_fields(t.form)) if f in rule_fields]
        routing += self.counts(t.form, rule_fields)
        routing += [v for v in (did_var(tid),) if v in rule_fields]  # issue 493
        if t.outcomes:
            routing += [f"{tid}_outcome", f"{tid}_comment"]
        self.routing[tid] = routing

        outs, routes = t.outcomes, t.route
        if not outs and not routes:
            p.flow(tid, after)
        elif len(outs) == 1 and all(r.outcome is None for r in routes):
            # one button: no gateway (a single conditional flow is refused by the engine, #213);
            # the form still shows its label and sets `<task>_outcome`
            to = target(outs[0].to, outs[0].others)
            p.flow(tid, to, name=outs[0].label, hint=f"{tid}_{outs[0].id}")
        else:
            self.branches(p, t, after, target)
        if approval_ids:
            self.approvals(p, t, approval_ids, done, rule_fields)

    @staticmethod
    def nobody(step: str, rule_fields: Collection[str]) -> list[tuple[str, str]]:
        """Issue 493: a step skipped or ended by its deadline has nobody who did it, whoever did it
        the time before."""
        var = did_var(step)
        if var not in rule_fields:
            return []
        return [("take", f"${{execution.setVariable('{var}', null)}}")]

    def side_step(self, p: Proc, t: Task, nxt: str, rule_fields: list[str]) -> None:
        """Issue 507: a step its stage doesn't wait for. The stage's process ends with everything in
        it, so the step runs in the case's main process, in a non-interrupting event subprocess.
        In its place the stage has an event that hands over what it holds and raises the step's
        flag, which opens it, and goes on. Not while it is open: a stage that runs again (a repair,
        a send-back) doesn't open it twice."""
        assert self.here is not None and self.main_proc is not None
        flag, main = side_flag(t.id), self.main_proc
        root = "execution.getRootProcessInstanceId()"
        open_ = f"{ROOT}.setVariable({root}, '{flag}', {root})"
        is_open = f"{ROOT}.getVariable({root}, '{flag}') == {root}"
        p.node(
            t.id,
            "throw",
            f"{t.name} opens",
            listeners=[
                *self.handover(self.here, t.id),
                ("start", f"${{{is_open} ? null : {open_}}}"),
            ],
        )
        p.flow(t.id, nxt)
        if t.skip_if is not None:
            c = self.cond(t.skip_if)
            p.node(f"{t.id}_skip", "xor", "Skip?")
            self.unless(p, f"{t.id}_skip", t.id, c, t.skip_if)
            p.flow(f"{t.id}_skip", nxt, f"${{{c}}}", "Skip")
        sid = main.node(side_node(t.id), "watch", t.name)
        outer, main.scope = main.scope, sid
        start = main.node(
            f"{sid}-start", "start", "Opened", variable=flag, condition=f"${{{side_open(t.id)}}}"
        )
        done = [("start", set_var(flag, "done")), ("start", _turn())]
        end = main.node(f"{sid}-done", "end", "Done", listeners=done)
        main.flow(start, t.id)
        own = t.model_copy(update={"holds_stage": True, "skip_if": None})
        self.task(main, own, end, rule_fields, {t.id: t.id})
        if t.at_stage_end == "close":
            main.scope = main.node(f"{sid}-close", "watch", "Its stage ended")
            start = main.node(
                f"{sid}-closing", "start", "Its stage ended", variable=flag,
                condition=f"${{{_is(flag, 'close')}}}", interrupting=True,
            )  # fmt: skip
            main.flow(start, End("Closed with its stage"), hint=f"{sid}-closed")
        main.scope = outer

    def handover(self, stage: Stage, step: str) -> list[tuple[str, str]]:
        """Issue 483: a stage gives the case its variables only when it ends. A step another stage
        waits for gives it those its stage's steps set up to then, before the mark that opens the
        waiting stage's gate, so that stage's rules and assignees read them. So does one a cleanup
        step undoes (issue 525): the case may close with the stage open. Not what a for-each fills:
        each item has its own."""
        items = list(stage_items(stage.tasks, "", Place(("",))))
        each = {
            x.id
            for b, _, _ in items
            if isinstance(b, ForEachBlock)
            for x, _, _ in stage_items(b.steps, "", Place(()))
            if not isinstance(x, Parallel | Decision | ForEachBlock)
        }
        # a watch's side step (issue 507) isn't among them: all of the stage's may have come before
        found = next(((p, w) for x, p, w in items if isinstance(x, Task) and x.id == step), None)
        names: list[str] = []
        for x, path, there in items:
            if isinstance(x, Parallel | Decision | ForEachBlock) or x.id in each:
                continue
            if isinstance(x, Task) and not x.holds_stage:
                continue
            if found is None or x.id == step or comes_after(*found, path, there):
                names += self.routing.get(x.id, [])
                if isinstance(x, Task):  # issue 505: what its approvers filled in
                    for aid in self.approval_ids(x):
                        decided = (f"{aid}_outcome", f"{aid}_comment")
                        names += [n for n in self.routing.get(aid, []) if n not in decided]
                if isinstance(x, RuleStep):
                    names += self.outputs(x)
                elif isinstance(x, WaitStep):
                    names += self.event_values(x.wait.event)
        return [("start", give(n)) for n in dict.fromkeys(names)]

    def outputs(self, step: RuleStep) -> list[str]:
        """The variables a rule step sets itself; a collecting table's worker fills its field."""
        table = self.wf.rules[step.rule]
        return [rule_var(step.rule, o.key) for o in table.outputs if table.into is None]

    def event_values(self, event: str | None) -> list[str]:
        """The variables an event sets (issue 244): as a form's (D5), those a rule reads,
        a person's groups too (issue 498), and the computed fields that follow them (issue 475)."""
        read = {f for fl in self.wf.flows for f in self.rule_fields(fl)}
        sets = next((e.sets for e in self.wf.events if e.key == event), [])
        return _read(self.filled(s.field for s in sets), read)

    def milestone(self, p: Proc, t: Task, nxt: str) -> str:
        """#409: a step another stage waits for (or a cleanup step undoes, issue 525) goes on
        through a none throw event whose start listener marks it on the case's main instance; that
        wakes the waiting stage's gate in the same transaction. Only the step's normal way on
        passes it (after its approval chain passed); a skip, a reject, an outcome sent elsewhere or
        a cancel (whose `end` listeners fire too) doesn't. A milestone's mark is never unset.
        Returns where the step goes on to."""
        refs = self.milestones.get(t.id, [])
        if not refs and t.id not in self.undone:
            return nxt
        root = "execution.getRootProcessInstanceId()"
        listeners = []
        for flag, outcome, needs in dict.fromkeys(
            (milestone_flag(r), r.outcome, r.needs) for r in refs
        ):
            steps = [f"{ROOT}.setVariable({root}, '{flag}', 'true')"]
            if t.id in self.each_filled and needs != "ended":
                # issue 546: in a for-each, only once it has gone on in every item. Each item
                # counts once, however often it is redone; `for_each` resets both
                own, n = _each_vars(flag)
                steps = [
                    # a case moved here mid-way has no `own`: that item is never counted
                    f"{_is(own, 'false')} ? execution.setVariable('{n}',"
                    f" execution.getVariable('{n}') + 1) : null",
                    f"{_is(own, 'false')} ? execution.setVariable('{own}', 'true') : null",
                    f"execution.getVariable('{n}') == nrOfInstances ? {steps[0]} : null",
                ]
            for step in steps:
                if outcome is not None:
                    step = f"{t.id}_outcome == '{outcome}' ? ({step}) : null"
                listeners.append(("start", f"${{{step}}}"))
        if refs:
            listeners.append(("start", ROOT_TURN))
        for w in self.wakes.get(t.id, []):  # issue 548: the steps that wait, here or elsewhere
            listeners.append(("start", set_var(WAKE, "true") if w == p.pid else wake(w)))
        if t.id in self.undone:  # issue 525
            [mark] = undo_marks("", [t.id])
            listeners.append(("start", f"${{{ROOT}.setVariable({root}, '{mark}', 'true')}}"))
        ms = p.node(f"{t.id}__ms", "throw", f"{t.name} done", listeners=listeners)
        p.flow(ms, nxt)
        return ms

    def branches(self, p: Proc, t: Task, after: str, target: Callable[..., str | End]) -> None:
        tid, outs, routes = t.id, t.outcomes, t.route
        p.node(tid + "_gw", "xor")
        p.flow(tid, tid + "_gw")

        def way(i: int, to: str) -> str | End:
            if to not in ENDINGS:
                return target(to)
            end = target(to, routes[i].others)
            p.flow(p.node(route_end(tid, i), "throw", routes[i].label), end)
            return route_end(tid, i)

        for o in outs:
            # issue 496: the button's routes first, in order; the engine takes the first way that
            # holds, so the button's own is what is left
            for i, r in enumerate(routes):
                if r.outcome == o.id:
                    only = f"{tid}_outcome == '{o.id}' && "
                    self.ask(p, tid + "_gw", (tid, 1), t.name, r.when, only)
                    c = f"${{{only}({self.cond(r.when)})}}"
                    p.flow(tid + "_gw", way(i, r.to), c, r.label, hint=f"{tid}_r{i}")
            p.flow(
                tid + "_gw",
                target(o.to, o.others),
                f"${{{tid}_outcome == '{o.id}'}}",
                o.label,
                hint=f"{tid}_{o.id}",
            )
        if routes and not outs:
            conds = [self.cond(r.when) for r in routes]
            for i, (r, c) in enumerate(zip(routes, conds, strict=True)):
                self.ask(p, tid + "_gw", (tid, 1), t.name, r.when)
                p.flow(tid + "_gw", way(i, r.to), f"${{{c}}}", r.label, hint=f"{tid}_r{i}")
            p.flow(tid + "_gw", after, name="Otherwise", default=True)

    @staticmethod
    def approval_ids(t: Task) -> list[str]:
        chain = t.approval.chain if t.approval else []
        return step_ids(t.id, [s.approver.model_dump() for s in chain])

    @staticmethod
    def approval_entry(t: Task, ids: list[str], i: int) -> str:
        """Where the flow enters approval step `i`: its `when` gateway, or the step itself."""
        assert t.approval is not None
        return f"{ids[i]}_when" if t.approval.chain[i].when is not None else ids[i]

    @staticmethod
    def fallback_group(to: DeptLevel | RolePerformer, tid: str) -> str:
        """The candidate group of whoever gets a step that names nobody."""
        by_role = isinstance(to, RolePerformer)
        group = role_group(to.role) if by_role else group_id(to.department, to.level)
        if not GROUP_ID.fullmatch(group):
            raise CompileError(f"fallback group {group!r} of {tid} is not allowed")
        return group

    def approver(self, t: Task, a: object) -> dict[str, object]:
        """The candidate groups or assignee (#217) of an approval step that isn't for a fixed
        level (`level_step_groups`); its name is `step_name`'s."""
        if isinstance(a, RelativeApprover):
            # the group is the case's own: the API sets it at start from the initiator's level
            return {"groups": f"${{{up_var(a.up)}}}"}
        if isinstance(a, FieldApprover):
            return {"assignee": f"${{{a.from_field}}}"}
        if isinstance(a, ManagerApprover):  # issue 256: the person the API looked up
            var = manager_var(a.manager_of, a.up)
            if not FIELD_KEY.fullmatch(var):
                raise CompileError(f"manager variable {var!r} of {t.id} is not allowed")
            if a.fallback is None:
                return {"users": f"${{{var}}}"}
            group = self.fallback_group(a.fallback, t.id)
            # no manager: the API set the variable to '', and the fallback level gets the step
            return {
                "task_listeners": [
                    (
                        "create",
                        f"${{{var} != '' ? task.addCandidateUser({var})"
                        f" : task.addCandidateGroup('{group}')}}",
                    )
                ]
            }
        if isinstance(a, RegionApprover):  # issue 256: the region's group, from the case
            if not FIELD_KEY.fullmatch(a.region_from):
                raise CompileError(f"region field {a.region_from!r} of {t.id} is not a field key")
            return {"groups": region_group(a.department, a.level, f"${{{a.region_from}}}")}
        if isinstance(a, RuleApprover):  # #228: the group the table gave, set by its rule step
            table = self.wf.rules[a.rule]
            row = default_row(table)  # none: who the table asks, the validator's rule
            back = row.then[a.output] if row is not None else self.asked(table)
            # unset (the step was skipped, or the case moved here past it) or null: the default
            got = f"execution.getVariable('{rule_var(a.rule, a.output)}')"
            return {"groups": f"${{{got} != null ? {got} : '{back}'}}"}
        if isinstance(a, RoleApprover):  # issue 509: whoever holds the role when it opens
            return {"groups": role_group(a.role)}
        raise CompileError(f"an approver of {t.id} is not one the compiler knows")

    def level_step_groups(self, t: Task, i: int) -> list[str]:
        """The candidate groups of approval step `i` when it is for a fixed level: that level's
        and, with `or_above` (issue 502), the levels' above it; none for any other approver."""
        assert t.approval is not None
        a = t.approval.chain[i].approver
        if not isinstance(a, DeptLevel):
            return []
        chain = [s.model_dump(mode="json", by_alias=True) for s in t.approval.chain]
        ns = approver_levels(chain, i, self.levels.get(a.department, []))
        return [group_id(a.department, n) for n in ns]

    def judged(self, t: Task, i: int = 0) -> list[str]:
        """Approval step `i`'s read-only panel: what `t` was shown, then what `t` filled (its
        answers and documents), so the approver sees, and can open, what they approve. Inside a
        for-each (issue 218) it leaves out what the block fills: the panel reads the case's
        latest value, which may be another item's, so the approver sees the item's name (the
        task's label) and what was filled before the block, never another item's answers. Then
        what the approvers before it filled in (issue 505), but for what its own form asks."""
        chain = t.approval.chain if t.approval else []
        earlier = [f for x in chain[:i] for f in _filled(self.wf, x)]
        asked = _filled(self.wf, chain[i]) if chain else []
        out = self.each_filled.get(t.id, set()).union(asked)
        return [f for f in dict.fromkeys([*t.show, *_filled(self.wf, t), *earlier]) if f not in out]

    def stage_tasks(self, t: Task) -> list[Task]:
        """Every task of the stage that holds `t` (send-back targets are among them)."""
        every = [st for sub in self.wf.subflows.values() for st in sub.stages]
        every += [st for flow in self.wf.flows for st in flow.stages if isinstance(st, Stage)]
        for stage in every:
            found = _tasks(stage)
            if any(x.id == t.id for x in found):
                return found
        return []

    def rejected(
        self,
        on_reject: str | RejectTo,
        p: Proc | None = None,
        step: str = "",
        others: str | None = None,
    ) -> str | End:
        """Where an approval's reject goes (#216): the case's reject or close, the stage's end
        with the result `rejected` (a terminate end: lanes still open in the stage end too), or a
        task of the stage, straight, as a send-back. When `step` lets the others finish
        (issue 552), its lane goes straight to its end, and so to the join the others come to."""
        if isinstance(on_reject, RejectTo):
            return on_reject.to
        if on_reject == "end_stage" and others == "finish":
            assert p is not None
            if f"{step}{NO_END}" not in p.nodes:
                p.flow(self.no(p, step, "Stage rejected"), self.lane_end)
            return f"{step}{NO_END}"
        if on_reject == "end_stage":
            result = (f"{self.stage_key}_result", "rejected")
            return End("Rejected", terminate=True, sets=[result, *self.finished])
        return REJECTED if on_reject == "reject_case" else CLOSED

    def approvals(self, p: Proc, t: Task, ids: list[str], nxt: str, rule_fields: list[str]) -> None:
        """One user task + gateway per approval chain entry after `t` (send back, reject)."""
        assert t.approval is not None
        chain = t.approval.chain
        # one target (default: the approved task) keeps the plain `send_back` outcome; several
        # are the approver's choice, one outcome each, `send_back__<task>` (#52, S3-D6)
        back = t.approval.send_back_to or t.id
        # a send-back goes straight to the task, past its skip rule: the approver asked for it
        # to be done again, so it must not be skipped (routes and outcomes use `target()`)
        backs = None if isinstance(back, str) else list(back)
        counted: dict[str, tuple[str, str]] = {}
        for i, (aid, step) in enumerate(zip(ids, chain, strict=True)):
            approve_to = self.approval_entry(t, ids, i + 1) if i + 1 < len(ids) else nxt
            if step.when is not None:  # a conditional step (#217): skipped when it doesn't hold
                c = self.cond(step.when)
                p.node(aid + "_when", "xor", "Needed?")
                self.ask(p, aid + "_when", (t.id, i + 2), t.name, step.when)
                p.flow(aid + "_when", aid, f"${{{c}}}")
                self.unless(p, aid + "_when", approve_to, c, step.when, "Not needed")
            name = step_name(self.doc, t.name, step.model_dump(mode="json", exclude_none=True))
            step_groups = self.level_step_groups(t, i)
            who = (
                {"groups": ",".join(step_groups)}
                if step_groups
                else self.approver(t, step.approver)
            )
            many: dict[str, object] = {}
            if step.mode != "one":  # issue 218: N of M, each a different person (the API's check)
                assert step.of is not None
                k = step.of if step.mode == "all" else step.k
                ap, rj, out = f"{aid}_ap", f"{aid}_rj", f"{aid}_outcome"
                many = {
                    # checked on the instance that just ended
                    # (ParallelMultiInstanceActivityBehavior.java:101 at v2.2.2): enough
                    # approvals, or any other answer, ends the step, and the gateway reads that
                    # last answer
                    "mi": (str(step.of), f"${{{ap} >= {k} || {rj} >= 1}}"),
                    "task_listeners": [
                        (
                            "complete",
                            f"${{execution.setVariable('{ap}', {ap} + "
                            f"({out} == 'approve' ? 1 : 0))}}",
                        ),
                        (
                            "complete",
                            f"${{execution.setVariable('{rj}', {rj} + "
                            f"({out} == 'approve' ? 0 : 1))}}",
                        ),
                    ],
                }
                counted[aid] = (ap, rj)
            sla = sla_at(self.wf, t.approval.sla_of(step), step.approver)
            next_group, own = None, []
            if isinstance(step.approver, DeptLevel):
                dept_level = step.approver
                next_group = group_id(dept_level.department, dept_level.level + 1)
                own = step_groups  # a reassign removes them all
            else:
                if isinstance(step.approver, RoleApprover):  # issue 509: a reassign removes it
                    own = [role_group(step.approver.role)]
                if sla is not None:
                    # a relative, by-field or role step has no fixed level above it: no
                    # `next_level`
                    keep = [e for e in sla.escalate if e.to != "next_level"]
                    sla = sla.model_copy(update={"escalate": keep})
            p.node(
                aid,
                "task",
                name,
                form=form_key(aid),
                **who,
                **self.sla_args(sla, aid, next_group, own),
                **many,
            )
            gw = aid + "_gw"
            p.node(gw, "xor")
            p.flow(aid, gw)
            if sla is not None and (breach := sla.on_breach) is not None:
                timer = sla_timer(sla, breach, self.calendar)
                p.node(f"{aid}_breach", "boundary", "SLA breached", host=aid, timer=timer)
                if breach.do in ("end_stage", "reject_case", "close_case"):
                    to = self.rejected(breach.do, p, t.id, breach.others)
                    p.flow(f"{aid}_breach", to)
                else:
                    oid = breach.do
                    if oid == "send_back" and backs is not None:
                        oid = send_back_outcome(backs[0])  # one target, checked by the schema
                    p.flow(
                        f"{aid}_breach",
                        gw,
                        listeners=[
                            ("take", set_var(f"{aid}_outcome", oid)),
                            ("take", set_var(f"{aid}_comment", BREACH_COMMENTS[breach.do])),
                        ],
                    )
            p.flow(
                gw, approve_to, f"${{{aid}_outcome == 'approve'}}", "Approve", hint=f"{aid}_approve"
            )
            outcomes = [Outcome(id="approve", label=APPROVAL_OUTCOMES["approve"])]
            if backs is None:
                assert isinstance(back, str)
                p.flow(
                    gw,
                    back,
                    f"${{{aid}_outcome == 'send_back'}}",
                    "Send back",
                    hint=f"{aid}_send_back",
                )
                outcomes.append(
                    Outcome(
                        id="send_back", label=APPROVAL_OUTCOMES["send_back"], comment_required=True
                    )
                )
            else:
                names = {x.id: x.name for x in self.stage_tasks(t)}
                for target in backs:
                    oid = send_back_outcome(target)
                    label = f"Send back to {names.get(target, target)}"
                    p.flow(gw, target, f"${{{aid}_outcome == '{oid}'}}", label, hint=f"{aid}_{oid}")
                    outcomes.append(Outcome(id=oid, label=label, comment_required=True))
            if t.approval.allow_reject:
                p.flow(
                    gw,
                    self.rejected(t.approval.on_reject, p, t.id, t.approval.others),
                    f"${{{aid}_outcome == 'reject'}}",
                    "Reject",
                    hint=f"{aid}_reject",
                )
                outcomes.append(
                    Outcome(id="reject", label=APPROVAL_OUTCOMES["reject"], comment_required=True)
                )
            self.forms[aid] = build_form(
                self.wf,
                self.wf.forms.get(step.form) if step.form else None,
                outcome_var=f"{aid}_outcome",
                outcomes=outcomes,
                show=self.judged(t, i),
                unfilled=t.show_unfilled,
                asked_for=["approve"],
            )
            routing = [f for f in self.filled(self.form_fields(step.form)) if f in rule_fields]
            routing += self.counts(step.form, rule_fields)
            self.routing[aid] = [*routing, f"{aid}_outcome", f"{aid}_comment"]
        # an N-of-M step's counters start at 0 on each way in (a send-back's rework comes again)
        for f in p.flows:
            if f["tgt"] in counted:
                f["listeners"] += [
                    ("take", f"${{execution.setVariable('{v}', 0)}}") for v in counted[f["tgt"]]
                ]


UNASSIGN = (
    "${task.getProcessEngineServices().getTaskService()"
    ".deleteUserIdentityLink(task.getId(), task.getAssignee(), 'assignee')}"
)
"""Leaves a step with no holder. `task.setAssignee(null)` doesn't: an expression passes null as
an empty string, and a step held by "" is in nobody's list (#516)."""
GRANT = "zm_granted"
"""Issue 506: the task's own variable naming whom a person gave it to by hand, as `,a,b,`: groups,
or the ids of several people (issue 712);
null or absent when nobody did, or when it was given to one person since."""
GRANTED = f"task.getVariableLocal('{GRANT}')"
DORMANT = "P3650D"
"""Issue 257: a working-day SLA timer's duration until the worker sets its real due date
(`zm_worker.working_days`): it never fires early, even with the worker down."""


def day_end(due: DueField, cal: Calendar) -> str:
    """The end of the date's day in the client's timezone (issue 515), as `working_days.date_due`
    of the worker works it out; that also moves a day off for `count: working`, by the holidays
    the engine doesn't know."""
    if not FIELD_KEY.fullmatch(due.field):
        raise CompileError(f"due date {due.field!r} is not a field key")
    zone = f"dateTime().getZone().forID('{cal.timezone}')"
    return f"dateTime().parse({due.field}.concat('T{cal.day_end}Z')).withZoneRetainFields({zone})"


def sla_timer(sla: Sla, x: Escalation | Breach, cal: Calendar) -> str:
    """When `x` happens, as the engine times it: a duration from the task's creation, an
    expression that reads the due date's field (issue 514; dormant while that is empty), or
    dormant when working days decide it."""
    if sla.set_by_worker(x):
        return DORMANT
    dated, seconds = sla_offset(sla, x)
    if dated:
        assert isinstance(sla.due, DueField)
        name = sla.due.field
        at = f"{day_end(sla.due, cal)}.plusSeconds({seconds}).toDate()"
        return f"${{empty {name} ? '{DORMANT}' : {at}}}"
    if x.after is not None and seconds == duration_seconds(x.after):
        return x.after  # counted from the opening: as written
    minutes, s = divmod(seconds, 60)
    hours, m = divmod(minutes, 60)
    d, h = divmod(hours, 24)
    clock = "".join(f"{n}{unit}" for n, unit in ((h, "H"), (m, "M"), (s, "S")) if n)
    return f"P{d}D" + (f"T{clock}" if clock else "")


def _sla_fields(sla: Sla | None) -> list[str]:
    """Field keys an SLA reads: a due date, a person to escalate to."""
    if sla is None:
        return []
    keys = [sla.due.field] if isinstance(sla.due, DueField) else []
    return keys + [e.to.from_field for e in sla.escalate if isinstance(e.to, FieldPerformer)]


def _filled(wf: WorkflowV1, t: Task | ApprovalStep) -> list[str]:
    """The fields `t`'s own form asks for, in layout order: what an approver of `t` judges."""
    form = wf.forms.get(t.form) if t.form else None
    out: list[str] = []
    for section in form.sections if form else []:
        for row in section.rows:
            for cell in row:
                f = wf.fields[cell.field]
                if not f.hidden and f.type != "info" and cell.field not in out:
                    out.append(cell.field)
    return out


def _uses(entry: Stage | SubflowUse, subflow: str) -> bool:
    return isinstance(entry, SubflowUse) and entry.use == subflow


def _inside(items: Sequence[StageItem]) -> list[Any]:
    """Every step and block of a sequence, those in its blocks included."""
    return [x for x, _, _ in stage_items(items, "", Place(()))]


def _key(item: StageItem) -> str:
    return item.key if isinstance(item, Parallel | Decision | ForEachBlock) else item.id


def _noes(stage: Stage) -> list[str]:
    """Issue 552: the steps and watches that end the stage and let its open steps finish."""
    return [
        t.id
        for t in _tasks(stage)
        if any(x.to == "@reject_stage" and x.others == "finish" for x in [*t.outcomes, *t.route])
        or (t.approval and t.approval.on_reject == "end_stage" and t.approval.others == "finish")
        or any(b.do == "end_stage" and b.others == "finish" for _, b in breaches(t))
    ] + [watch_node(w.key) for w in stage.watch if w.then.end_stage and w.then.others == "finish"]


def _tasks(stage: Stage) -> list[Task]:
    return [t for t, _, _ in stage_tasks(stage, "")]


def _waiting(entry: Stage | SubflowUse) -> list[Task]:
    """The steps of a stage with a trigger of their own (issue 548)."""
    return [t for t in _tasks(entry) if t.after] if isinstance(entry, Stage) else []


def side_steps(entry: Stage | SubflowUse) -> list[Task]:
    """The steps a stage doesn't wait for (issue 507)."""
    return [t for t in _tasks(entry) if not t.holds_stage] if isinstance(entry, Stage) else []


def _gates(stages: Iterable[Stage | SubflowUse]) -> bool:
    """Whether anything in a flow waits at a gate, so its case counts `GATE_TURN`."""
    return any(gated(s) or _waiting(s) or side_steps(s) for s in stages)


def concurrent(
    stages: Sequence[Stage | SubflowUse], early: Collection[str] = ()
) -> dict[str, set[str]]:
    """#394: the stages (and sub-flow uses) of one unit each may run beside: neither waits for
    the other, as compiled (a stage in `early` waits for none of its `after`; one waiting for a
    step, #409, runs beside that step's stage, and one waiting for an `any`, issue 547, beside
    each stage in it). A gated stage waits for none of them either: a repair may run one again
    beside it (issue 550). Counting too many beside is safe: a drop of a
    name the stage doesn't fill only keeps the case's own value."""
    preds = {
        s.key: set() if s.key in early or gated(s) else {after_key(a) for a in s.after}
        for s in stages
    }

    def ancestors(k: str, seen: set[str]) -> set[str]:
        for a in preds.get(k, ()):
            if a not in seen:
                seen.add(a)
                ancestors(a, seen)
        return seen

    anc = {k: ancestors(k, set()) for k in preds}
    return {k: {j for j in preds if j != k and j not in anc[k] and k not in anc[j]} for k in preds}


def _drop_stale(
    wf: WorkflowV1,
    c: "_Compiler",
    owns: Mapping[tuple[str, str], set[str]],
    staged: Mapping[tuple[str, str], Proc],
    procs: Mapping[str, Proc],
    slug: str,
) -> None:
    """#394 review: a stage's process copies the case's variables in when it starts and every
    variable back when it ends. Beside another stage, its copy of what that one fills (the case
    seeds each as null), of its progress marks and of `stage` goes stale, and would overwrite the
    newer value. Each such stage drops them as it ends. Dropping a name it doesn't fill is always
    harmless: the case keeps its own value; reads during the stage are unchanged. A stage that
    runs beside none compiles as before."""

    def names(unit: str, key: str) -> set[str]:
        """The routing names a stage (or a use: its sub-flow's stages) fills."""
        if (unit, key) in owns:
            found = {n for r in owns[(unit, key)] for n in c.routing.get(r, [])}
            stage = next(
                (s for s in _unit_stages(wf, unit) if s.key == key and isinstance(s, Stage)), None
            )
            items = stage.model_dump(by_alias=True)["tasks"] if stage is not None else []
            for i in steps_in(items):  # a wait's event fills fields as a form would
                if isinstance(i.get("wait"), dict) and (ev := i["wait"].get("event")):
                    found |= set(c.routing.get(f"event:{ev}", []))
            for x, _, _ in stage_items(stage.tasks if stage else [], "", Place(())):
                if isinstance(x, RuleStep):  # beside it, a stage started by a step holds a copy
                    found |= set(c.outputs(x))
            return found
        use = next(s for s in _unit_stages(wf, unit) if s.key == key)
        assert isinstance(use, SubflowUse)
        return set().union(*(names(f"sub:{use.use}", s.key) for s in wf.subflows[use.use].stages))

    def take_over(flow: Flow, s: Stage) -> None:
        """Issue 548: the stage's copy of the case is as old as its start. A step of it that waited
        for another stage, or a step of one, first takes what the stages on the way there filled
        (issue 483). What its own stage fills too, only until it does: while the value is still the
        one the stage took from the case. Not a value it holds already, which would open a watch's
        step again."""
        graph = {
            x.key: {k for e in (x, *_waiting(x)) for k in after_keys(e.after)} for x in flow.stages
        }
        root = "execution.getRootProcessInstanceId()"
        proc = staged[(flow.key, s.key)]
        own = names(flow.key, s.key)
        shared: set[str] = set()
        for t in _waiting(s):
            sources = {k for k in after_keys(t.after) if k != s.key}
            sources |= {x for k in sources for x in ancestors(graph, k)}
            fills = {n for k in sources - {s.key} for n in names(flow.key, k)}
            shared |= fills & own
            ends = proc.nodes[step_gate(t.id)]["listeners"]
            for n in sorted(fills):
                case, mine = f"{ROOT}.getVariable({root}, '{n}')", f"execution.getVariable('{n}')"
                old, take = f"{case} != {mine}", f"execution.setVariable('{n}', {case})"
                if n in own:
                    old += f" && {mine} == execution.getVariable('{was_flag(n)}')"
                    # both: setting a variable returns null
                    take = (
                        f"({take} == null ? execution.setVariable('{was_flag(n)}', {case}) : null)"
                    )
                ends.append(("end", f"${{{old} ? {take} : null}}"))
        for n in sorted(shared):
            proc.opens.append(
                f"${{execution.setVariable('{was_flag(n)}', execution.getVariable('{n}'))}}"
            )
        proc.drops = sorted({*proc.drops, *map(was_flag, shared)})

    for f in wf.flows:
        for s in f.stages:
            if isinstance(s, Stage):
                take_over(f, s)
        # issue 507: a side step fills the case itself while any stage may run, so no stage gives
        # back its copy of that; what a stage's own steps fill of it goes to the case at once
        sides = [t for s in f.stages for t in side_steps(s)]
        if sides:
            fills = {n for t in sides for i in (t.id, *c.approval_ids(t)) for n in c.routing[i]}
            flags = {side_flag(t.id) for t in sides} | {GATE_TURN}
            for s in f.stages:
                own_proc = (
                    staged[(f.key, s.key)]
                    if isinstance(s, Stage)
                    else procs[subflow_process_key(slug, s.use)]
                )
                own_proc.drops = sorted({*own_proc.drops, *flags, *fills})
                for unit, stage in _stages_in(wf, f.key, s):
                    _share(c, staged[(unit, stage.key)], stage, fills)

    def marks(k: str) -> set[str]:
        return {f"m_{k}", f"{k}_result"}

    units: list[tuple[str, Sequence[Stage | SubflowUse], Collection[str]]] = [
        (
            f.key,
            f.stages,
            {r.opens.stage for r in f.start_rules if isinstance(r.opens, OpensStage)},
        )
        for f in wf.flows
    ] + [(f"sub:{k}", s.stages, ()) for k, s in wf.subflows.items()]
    # issue 546: a stale count set back could hide a raise from the lock it is for
    turn = {GATE_TURN} if any(_gates(stages) for _, stages, _ in units) else set()
    for unit, stages, early in units:
        beside = concurrent(stages, early)
        for k, others in beside.items():
            if not others:
                continue
            stale = set().union(*(names(unit, j) | marks(j) for j in others)) | {"stage"} | turn
            if (unit, k) in staged:
                proc = staged[(unit, k)]
                proc.drops = sorted(set(proc.drops) | (stale - names(unit, k)))
            else:  # a use: the sub-flow's own process copies back what its stages filled
                use = next(s for s in stages if s.key == k)
                assert isinstance(use, SubflowUse)
                proc = procs.get(subflow_process_key(slug, use.use))
                if proc is not None:
                    proc.drops = sorted(set(proc.drops) | (stale - names(unit, k)))


def _stages_in(wf: WorkflowV1, unit: str, entry: Stage | SubflowUse) -> Iterator[tuple[str, Stage]]:
    """The stage, or every one a sub-flow's use runs, each with the unit it is in."""
    if isinstance(entry, Stage):
        yield unit, entry
        return
    for s in wf.subflows[entry.use].stages:
        yield from _stages_in(wf, f"sub:{entry.use}", s)


def _share(c: "_Compiler", proc: Proc, stage: Stage, fills: set[str]) -> None:
    """Issue 507: a stage's step that fills what a side step fills too. The last to be done wins:
    it takes the case's value as it opens, and gives the case its own as it is done if that changed
    meanwhile (a submit may leave the field out, or as it was), so `handover` has none left to give.
    shortcut: a for-each's items share what they took, as they share the field itself."""
    root = "execution.getRootProcessInstanceId()"
    events = {
        x.id: c.event_values(x.wait.event)
        for x, _, _ in stage_items(stage.tasks, "", Place(()))
        if isinstance(x, WaitStep)
    }
    given = {("start", give(n)) for n in fills}
    for nid, node in proc.nodes.items():
        if "listeners" in node:
            node["listeners"] = [x for x in node["listeners"] if x not in given]
        shared = sorted(fills & {*c.routing.get(nid, []), *events.get(nid, [])})
        if not shared or node["kind"] == "throw":  # a side step's own event only opens it
            continue
        gives: list[str] = []
        # issue 552: a wait behind a gateway begins there; its own listeners run as the event comes
        begins = proc.nodes.get(f"{nid}{OR_END}", node)
        for n in shared:
            case, mine = f"{ROOT}.getVariable({root}, '{n}')", f"execution.getVariable('{n}')"
            was = was_flag(f"{nid}__{n}")
            begins.setdefault("listeners", []).extend(
                [
                    # not one it has already, which would open a watch's step again
                    (
                        "start",
                        f"${{{case} != {mine} ? execution.setVariable('{n}', {case}) : null}}",
                    ),
                    ("start", f"${{execution.setVariable('{was}', {mine})}}"),
                ]
            )
            changed = f"{mine} != execution.getVariable('{was}')"
            gives.append(f"${{{changed} ? {give(n)[2:-1]} : null}}")
            proc.drops = sorted({*proc.drops, was})
        if node["kind"] == "task":  # not an `end` listener: that is told of a cancel too
            node.setdefault("task_listeners", []).extend(("complete", x) for x in gives)
            continue
        done = f"{nid}__event" if node["kind"] == "evgw" else nid
        for flow in proc.flows:
            if flow["src"] == done:
                flow["listeners"] = [*flow["listeners"], *(("take", x) for x in gives)]


def _unit_stages(wf: WorkflowV1, unit: str) -> Sequence[Stage | SubflowUse]:
    if unit.startswith("sub:"):
        return wf.subflows[unit.removeprefix("sub:")].stages
    return next(f.stages for f in wf.flows if f.key == unit)


def compile(wf: WorkflowV1, client_slug: str, *, rules: bool = True) -> Release:  # noqa: A001
    """Compile a validated document for one client into a release. `rules=False` accepts
    `legacy` rules (`zm_schema.validate`): only for releases already live (the deploy gate)."""
    if not SLUG.fullmatch(client_slug):
        raise CompileError(f"client slug {client_slug!r} must match {SLUG.pattern}")
    doc = wf.model_dump(mode="json", by_alias=True, exclude_unset=True)
    errors = validate(doc, rules=rules)
    if errors:
        raise CompileError("invalid workflow: " + "; ".join(str(e) for e in errors))
    c = _Compiler(wf, client_slug, doc)
    bpmn: dict[str, bytes] = {}
    keys: dict[str, str] = {}
    subflow_keys: dict[str, str] = {}

    procs: list[Proc] = []

    def add(proc: Proc) -> None:
        if any(p.pid == proc.pid for p in procs):  # two processes with one key: the second
            raise CompileError(f"two processes would have the key {proc.pid!r}")  # would win
        procs.append(proc)

    # #394: the routing keys each stage's process holds (its steps', compiled within it)
    owns: dict[tuple[str, str], set[str]] = {}
    staged: dict[tuple[str, str], Proc] = {}

    def stage_proc(unit: Flow | str, stage: Stage) -> Proc:
        before = set(c.routing)
        proc = c.stage(unit, stage)
        at = (unit.key if isinstance(unit, Flow) else f"sub:{unit}", stage.key)
        # these fill the case, not the stage
        sides = {i for t in side_steps(stage) for i in (t.id, *c.approval_ids(t))}
        owns[at], staged[at] = set(c.routing) - before - sides, proc
        return proc

    for flow in wf.flows:
        main = c.main(flow)
        keys[flow.key] = main.pid
        add(main)
        for stage in flow.stages:
            if isinstance(stage, Stage):
                add(stage_proc(flow, stage))
                if stage.cleanup:
                    add(c.cleanup(flow, stage))
    for ev in wf.events:  # issue 244: a delivery's routing values
        c.routing[f"event:{ev.key}"] = c.event_values(ev.key)
    used = {u.use for f in wf.flows for u in f.stages if isinstance(u, SubflowUse)}
    for sub_key, sub in wf.subflows.items():
        if sub_key not in used:
            continue
        subflow_keys[sub_key] = subflow_process_key(client_slug, sub_key)
        sproc = c.subflow(sub_key)
        add(sproc)
        for stage in sub.stages:
            add(stage_proc(sub_key, stage))
    _drop_stale(wf, c, owns, staged, {p.pid: p for p in procs}, client_slug)
    for proc in procs:
        bpmn[f"{proc.pid}.bpmn"] = proc.xml().encode()
    types = dict(wf.fields)
    for key, table in wf.rules.items():  # #228: one decision each, in the same deployment
        name = decision_key(client_slug, key)
        bpmn[f"{name}.dmn"] = dmn(name, table, types, wf.org)
    groups = [
        Group(group_id(d.key, lv.n), f"{d.name} L{lv.n} · {lv.name}")
        for d in wf.org.departments
        for lv in sorted(d.levels, key=lambda lv: lv.n)
    ]
    groups += [Group(role_group(r.key), r.name) for r in wf.org.roles]
    groups += [  # issue 256: only when the client set regions
        Group(region_group(d.key, lv.n, rg.key), f"{d.name} L{lv.n} · {lv.name} · {rg.name}")
        for d in wf.org.departments
        for lv in sorted(d.levels, key=lambda lv: lv.n)
        for rg in wf.org.regions
    ]
    return Release(
        bpmn=bpmn,
        forms=c.forms,
        ui=wf.apps.model_dump(mode="json", by_alias=True),
        groups=groups,
        routing_vars=c.routing,
        process_keys=keys,
        subflow_keys=subflow_keys,
        document=document(wf),
    )

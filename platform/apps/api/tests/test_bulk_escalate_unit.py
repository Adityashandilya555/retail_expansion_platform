"""Issue 248 without the stack: escalate a step by hand, select cases by a filter, hold and resume
many cases in one engine batch, and broadcast a step, against a fake database and a fake engine."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from zm_api import (
    bulk,
    case_controls,
    cases,
    delegation,
    escalate,
    handovers,
    missing_details,
    notifications,
    reassign,
    tasks,
    uniques,
)
from zm_api.errors import ApiError, Conflict, Forbidden, UnprocessableContent
from zm_api.operaton import OperatonError
from zm_compiler import ESCALATE_MESSAGE, ESCALATION_TASK, GRANT, broadcast_message

from .conftest import lock_free

ASHA = uuid.uuid4()
ORG = {
    "departments": [
        {"key": "legal", "name": "Legal", "levels": [{"n": 1}, {"n": 2}, {"n": 3}]},
        {"key": "bd", "name": "BD", "levels": [{"n": 1}, {"n": 2}]},
    ],
    "roles": [{"key": "cfo", "name": "CFO"}],
}
STAGES = [
    {"key": "bd", "name": "BD", "department": "bd", "tasks": [{"id": "bd_task", "name": "BD"}]},
    {
        "key": "legal",
        "name": "Legal",
        "department": "legal",
        "tasks": [{"id": "legal_l1", "name": "Legal L1 review", "performer": {}}],
    },
]
RECHECK = {
    "key": "fssai",
    "label": "Re-check FSSAI",
    "stages": ["legal"],
    "step": {"id": "fssai_recheck", "name": "Re-check FSSAI"},
}


def workflow(**flow: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "flows": [
            {
                "key": "launch",
                "start": {"form": "start"},
                "stages": STAGES,
                "broadcasts": [RECHECK],
                **flow,
            }
        ],
        "forms": {"start": {"sections": [{"rows": [[{"field": "city"}, {"field": "site"}]]}]}},
    }


def case(n: int) -> tasks.Case:
    return tasks.Case(
        id=uuid.uuid4(),
        code=f"MX-{n:04d}",
        flow="launch",
        release_version=1,
        process_instance_id=f"main-{n}",
        created_at=None,  # type: ignore[arg-type]
    )


class FakeDb:
    def __init__(self) -> None:
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.cases: dict[str, tasks.Case] = {}

    @asynccontextmanager
    async def connect(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
                sql = str(stmt)
                if sql.startswith("insert"):
                    db.writes.append((sql, params or {}))
                    return None
                if "select workflow from app.releases" in sql:
                    return SimpleNamespace(scalar_one=workflow)
                if "from app.case_controls" in sql:  # held before issue 521 recorded why
                    return SimpleNamespace(all=lambda: [])
                raise AssertionError(sql)

        yield Conn()

    begin = connect


# --- escalate -----------------------------------------------------------------------------------


def test_next_level_is_the_level_above_the_steps_lowest_group() -> None:
    wf = workflow()
    assert escalate.next_level(wf, ["legal__L1", "legal__L2", "legal__L3"], None) == ("legal", 2)
    assert escalate.next_level(wf, ["role__cfo"], ("bd", 1)) == ("bd", 2)
    assert escalate.next_level(wf, ["legal__L3"], None) is None  # the top has no level above
    assert escalate.next_level(wf, [], None) is None


def test_a_target_resolves_to_its_level_and_those_above_or_a_roles_group() -> None:
    wf = workflow()
    target = {"department": "legal", "level": 2}
    assert escalate.resolve(wf, target, None) == (["legal__L2", "legal__L3"], "Legal L2")
    assert escalate.resolve(wf, {"role": "cfo"}, None) == (["role__cfo"], "CFO")
    assert escalate.resolve(wf, "next_level", ("legal", 3)) == (["legal__L3"], "Legal L3")
    with pytest.raises(UnprocessableContent):
        escalate.resolve(wf, "next_level", None)


class EscEngine:
    def __init__(self, *, correlates: bool = True) -> None:
        self.correlates = correlates
        self.calls: list[tuple[Any, ...]] = []

    async def identity_links(self, task_id: str) -> list[dict]:
        return [{"groupId": "legal__L1", "type": "candidate"}]

    async def correlate(self, message: str, instance: str, values: dict) -> bool:
        self.calls.append(("correlate", message, instance, values))
        return self.correlates

    async def list_tasks(self, query: dict, *, max_results: int = 200) -> list[dict]:
        self.calls.append(("list", query))
        return [{"id": "esc-task-1"}]


def esc_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    flow: dict[str, Any] | None = None,
    suspended: bool = False,
    engine: EscEngine | None = None,
    form_key: str = "legal_l1",
) -> Any:
    wf = workflow(
        **({"escalate_to": ["next_level", {"department": "legal", "level": 3}]} | (flow or {}))
    )
    c = case(1)
    view = SimpleNamespace(
        task={
            "id": "t-1",
            "taskDefinitionKey": "legal_l1",
            "processInstanceId": "stage-legal-1",
            "assignee": str(ASHA),
            "suspended": suspended,
        },
        item=SimpleNamespace(name="Legal L1 review", stage="legal"),
        case=c,
        release=SimpleNamespace(workflow=wf),
        form_key=form_key,
        hidden=frozenset(),
    )

    async def open_task(ctx: Any, uid: Any, task_id: str) -> Any:
        return view

    monkeypatch.setattr(tasks, "open_task", open_task)
    return SimpleNamespace(
        db=FakeDb(), operaton=engine or EscEngine(), client=SimpleNamespace(slug="acme")
    ), c


def test_escalating_a_legal_l1_step_to_legal_l3_opens_a_task_and_leaves_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1 (the API's half): the message goes to the step's own stage instance with
    Legal L3's group and the reason; nothing completes, claims or reassigns the step; the
    escalation is recorded for the activity, with the actor."""
    ctx, c = esc_world(monkeypatch)
    body = escalate.EscalateIn(
        target=escalate.LevelTarget(department="legal", level=3), reason=" Landlord silent "
    )
    out = asyncio.run(escalate.escalate(ctx, ASHA, "t-1", body))
    assert out.task_id == "esc-task-1" and out.target_label == "Legal L3"
    kind, message, instance, values = ctx.operaton.calls[0]
    assert (kind, message, instance) == ("correlate", ESCALATE_MESSAGE, "stage-legal-1")
    assert values["zm_esc_groups"] == "legal__L3"
    assert values["zm_esc_reason"] == "Landlord silent"
    assert values["zm_esc_name"] == "Escalation: Legal L1 review on MX-0001"
    assert values["zm_esc_id"] == str(out.id)
    listed = ctx.operaton.calls[1][1]
    assert listed["taskDefinitionKey"] == ESCALATION_TASK
    assert listed["taskVariables"][0]["value"] == str(out.id)
    assert [c[0] for c in ctx.operaton.calls] == ["correlate", "list"]  # the step is untouched
    ((sql, row),) = ctx.db.writes
    assert "app.case_escalations" in sql
    assert row["c"] == c.id and row["u"] == ASHA and row["k"] == "legal_l1"
    assert row["e"] == "esc-task-1" and row["label"] == "Legal L3" and row["s"] == "legal"


def test_next_level_from_a_legal_l1_step_is_legal_l2(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch)
    out = asyncio.run(
        escalate.escalate(ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x"))
    )
    assert out.target_label == "Legal L2"
    assert ctx.operaton.calls[0][3]["zm_esc_groups"] == "legal__L2,legal__L3"


def test_a_target_the_flow_doesnt_list_is_422_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, _ = esc_world(monkeypatch)
    body = escalate.EscalateIn(target=escalate.RoleTarget(role="cfo"), reason="x")
    with pytest.raises(UnprocessableContent) as e:
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", body))
    assert e.value.errors[0].path == "/target"
    assert ctx.operaton.calls == [] and ctx.db.writes == []


def test_a_flow_without_escalate_to_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, flow={"escalate_to": None})
    with pytest.raises(Forbidden):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )


def test_a_held_case_or_a_stage_without_the_event_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, suspended=True)
    with pytest.raises(Conflict, match="on hold"):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )
    ctx, _ = esc_world(monkeypatch, engine=EscEngine(correlates=False))
    with pytest.raises(Conflict, match="doesn't take escalations"):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )
    assert ctx.db.writes == []


def test_an_escalation_task_cant_be_escalated_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, form_key=ESCALATION_TASK)
    with pytest.raises(Conflict):
        asyncio.run(escalate.targets(ctx, ASHA, "t-1"))


def test_the_targets_are_labelled_with_the_next_level(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch)

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels={"legal": 1})

    monkeypatch.setattr(tasks, "person", person)
    found = asyncio.run(escalate.targets(ctx, ASHA, "t-1"))
    assert [t.label for t in found] == ["Next level up (Legal L2)", "Legal L3"]


# --- escalating by hand that hands the step on (issue 506) --------------------------------------

BINA, CARL = uuid.uuid4(), uuid.uuid4()


class HandEngine(EscEngine):
    """The step's links and holder as Operaton keeps them; `fails` names a call that breaks."""

    def __init__(self, task: dict[str, Any], *, fails: str = "") -> None:
        super().__init__()
        self.task, self.fails = task, fails
        self.groups, self.users = {"legal__L1"}, {str(CARL)}
        self.local: dict[tuple[str, str], Any] = {}

    def _call(self, name: str) -> None:
        self.calls.append((name,))
        if name == self.fails:
            self.fails = ""
            raise RuntimeError(name)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return dict(self.task)

    async def identity_links(self, task_id: str) -> list[dict]:
        links = [{"groupId": g} for g in self.groups] + [{"userId": u} for u in self.users]
        return [{"type": "candidate", "userId": None, "groupId": None, **x} for x in links]

    async def add_candidate_group(self, task_id: str, group: str) -> None:
        self._call("add_group")
        self.groups.add(group)

    async def add_candidate_user(self, task_id: str, user: str) -> None:
        self._call("add_user")
        self.users.add(user)

    async def delete_candidate_group(self, task_id: str, group: str) -> None:
        self._call("delete_group")
        self.groups.discard(group)

    async def delete_candidate_user(self, task_id: str, user: str) -> None:
        self._call("delete_user")
        self.users.discard(user)

    async def task_variable(self, task_id: str, name: str) -> Any:
        return self.local.get((task_id, name))

    async def set_task_local(self, task_id: str, values: dict[str, Any]) -> None:
        self._call("grant")
        self.local |= {(task_id, k): v for k, v in values.items()}

    async def hand(self, task_id: str, user: str | None) -> None:
        self._call("hand")
        self.task |= {"assignee": user, "owner": None, "delegationState": None}

    async def restore_holder(self, task: dict[str, Any]) -> None:
        self.task |= {k: task.get(k) for k in ("assignee", "owner", "delegationState")}


def hand_world(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    *,
    fails: str = "",
    editable: bool = True,
    supervises: bool = False,
    barred: tuple[uuid.UUID, ...] = (),
    holds_cfo: tuple[uuid.UUID, ...] = (BINA,),
    **task: Any,
) -> tuple[Any, HandEngine, list[tuple[Any, ...]]]:
    """Asha holds Legal's step, Bina is the CFO; the flow's escalations `action` the step."""
    ctx, c = esc_world(
        monkeypatch, flow={"escalate_to": [{"role": "cfo"}], "escalate_action": action}
    )
    view = asyncio.run(tasks.open_task(ctx, ASHA, "t-1"))
    view.task |= {"owner": None, "delegationState": None, **task}
    view.editable = editable
    view.me = tasks.Person(ASHA, {"legal": 1})
    engine = HandEngine(dict(view.task), fails=fails)
    links = asyncio.run(engine.identity_links("t-1"))
    view.offered = tasks.offered_to(links if view.task["assignee"] is None else [])
    ctx.operaton = engine
    told: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any) -> Any:
        yield SimpleNamespace(rollback=lambda: value(None), begin=ctx.db.begin)

    async def cancel(conn: Any, ids: Any, only: Any = None) -> None:
        told.append(("submissions cancelled", list(ids)))

    async def people(ctx: Any) -> Any:
        return {u: (None, {}, {"cfo"} if u in holds_cfo else set(), {}) for u in (ASHA, BINA)}

    async def emit(conn: Any, kind: str, case_id: Any, dedupe: str, **kw: Any) -> bool:
        assert case_id == c.id
        told.append((kind, kw["actor"], kw["payload"]))
        return True

    async def end_questions(conn: Any, case_id: Any, ids: Any, by: Any, to: Any = None) -> None:
        told.append(("questions end", list(ids)))

    async def value(x: Any) -> Any:
        return x

    monkeypatch.setattr(reassign, "moving", moving)
    monkeypatch.setattr(handovers, "_live", lambda conn, ids: value([]))
    monkeypatch.setattr(handovers, "cancel", cancel)
    monkeypatch.setattr(reassign, "people", people)
    monkeypatch.setattr(reassign, "end_questions", end_questions)
    monkeypatch.setattr(reassign, "supervises", lambda ctx, view, me=None: value(supervises))
    monkeypatch.setattr(tasks, "person", lambda conn, uid: value(view.me))
    monkeypatch.setattr(notifications, "emit", emit)
    monkeypatch.setattr(tasks, "barred_approvers", lambda ctx, view: value(set(barred)))
    monkeypatch.setattr(tasks, "_deciders", lambda ctx, wf, key, case: value({}))
    return ctx, engine, told


TO_CFO = escalate.EscalateIn(target=escalate.RoleTarget(role="cfo"), reason=" Too big for me ")


def test_handing_over_makes_the_step_the_targets_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, engine, told = hand_world(monkeypatch, "reassign")
    out = asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
    assert (out.action, out.task_id, out.target_label) == ("reassign", "t-1", "CFO")
    assert (engine.groups, engine.users) == ({"role__cfo"}, set())
    assert engine.task["assignee"] is None  # any holder of the role may take it
    # let go last: until then its holder keeps it, so nobody it was taken from can claim it
    assert engine.calls[-1] == ("hand",) and ("delete_group",) in engine.calls
    assert "correlate" not in [c[0] for c in engine.calls]  # no note opens beside it
    raised = {"groups": ["role__cfo"], "label": "CFO", "reason": "Too big for me"}
    assert ("escalated", ASHA, raised | {"action": "handover"}) in told
    assert ("questions end", ["t-1"]) in told
    assert ("submissions cancelled", ["t-1"]) in told
    # "Taken by <name>" (issue 500) finds who held it before by this event
    assert ("step_released", ASHA, {"user": str(ASHA), "to": None}) in told


def test_adding_puts_the_step_up_for_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step someone holds can be taken by nobody else, so it is let go: its holder, who may
    have had it from a person field, can take it again."""
    ctx, engine, told = hand_world(monkeypatch, "add")
    asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
    assert engine.groups == {"legal__L1", "role__cfo"}
    assert engine.users == {str(CARL), str(ASHA)}
    assert engine.task["assignee"] is None
    assert [t[2]["action"] for t in told if t[0] == "escalated"] == [None]


@pytest.mark.parametrize("fails", ["grant", "add_group", "hand", "delete_group", "delete_user"])
def test_a_step_half_handed_over_is_put_back(monkeypatch: pytest.MonkeyPatch, fails: str) -> None:
    ctx, engine, told = hand_world(monkeypatch, "reassign", fails=fails)
    with pytest.raises(RuntimeError, match=fails):
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
    assert (engine.groups, engine.users) == ({"legal__L1"}, {str(CARL)})
    assert engine.task["assignee"] == str(ASHA) and told == []
    assert not any(engine.local.values())


def test_a_step_goes_only_to_someone_who_can_do_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody holds the role, or its one holder submitted what the step approves: handed over, it
    would be nobody's."""
    for left in ({"holds_cfo": ()}, {"barred": (BINA,)}):
        ctx, engine, _ = hand_world(monkeypatch, "reassign", **left)  # type: ignore[arg-type]
        with pytest.raises(UnprocessableContent, match="Nobody") as e:
            asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
        assert e.value.errors[0].path == "/target" and engine.calls == []


def test_only_its_holder_or_who_may_reassign_it_hands_a_step_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A note takes nothing from anyone, so whoever sees the step may send one. Not this: not a
    reader, nor a colleague who was only asked to help."""

    def go(**who: Any) -> Any:
        ctx, engine, _ = hand_world(monkeypatch, "reassign", **who)
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
        return engine.groups

    helping = {"assignee": str(ASHA), "owner": str(CARL), "delegationState": "PENDING"}
    for who in ({"assignee": str(CARL), "editable": False}, helping):
        with pytest.raises(Forbidden):
            go(**who)
    asked = {"assignee": str(CARL), "owner": str(ASHA), "delegationState": "PENDING"}
    for who in (
        {"assignee": str(CARL), "editable": False, "supervises": True},
        {"assignee": None},  # one of the group it is offered to
        asked | {"editable": False},  # still theirs while a colleague helps
    ):
        assert go(**who) == {"role__cfo"}


def test_a_step_that_moved_meanwhile_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, engine, _ = hand_world(monkeypatch, "reassign")
    engine.task["assignee"] = str(CARL)
    with pytest.raises(Conflict, match="changed hands"):
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
    assert engine.calls == []


def test_only_the_first_of_two_hand_overs_at_once_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asha and Carl both see the step, which nobody holds. Once Asha has handed it on it isn't
    offered to Carl's group any more, so his hand-over, checked before hers, changes nothing."""
    ctx, engine, _ = hand_world(monkeypatch, "reassign", assignee=None)
    view = asyncio.run(tasks.open_task(ctx, ASHA, "t-1"))
    asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
    before = (set(engine.groups), dict(engine.local), len(engine.calls))
    view.me = tasks.Person(CARL, {"legal": 1})
    with pytest.raises(Conflict, match="changed hands"):
        asyncio.run(escalate.escalate(ctx, CARL, "t-1", TO_CFO))
    assert (engine.groups, engine.local, len(engine.calls)) == before


def test_a_right_to_hand_on_that_ends_while_waiting_no_longer_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step stayed as it was; Asha is no longer its supervisor, or left its group."""
    for who in ({"assignee": str(CARL), "editable": False}, {"assignee": None}):
        ctx, engine, _ = hand_world(monkeypatch, "reassign", **who)  # type: ignore[arg-type]

        async def supervises(ctx: Any, view: Any, me: Any = None) -> bool:
            return me is None  # before the lock; within it they are read again

        async def person(conn: Any, uid: Any) -> Any:
            return tasks.Person(ASHA, {})

        monkeypatch.setattr(reassign, "supervises", supervises)
        monkeypatch.setattr(tasks, "person", person)
        with pytest.raises(Forbidden):
            asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
        assert engine.calls == []


def test_a_hand_over_is_noted_for_later_deadlines(monkeypatch: pytest.MonkeyPatch) -> None:
    """`add` counts beside an earlier one, `reassign` instead of it."""
    for does, noted in (("add", ",legal__L3,role__cfo,"), ("reassign", ",role__cfo,")):
        ctx, engine, _ = hand_world(monkeypatch, does)
        engine.local["t-1", GRANT] = ",legal__L3,"
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
        assert engine.local == {("t-1", GRANT): noted}


@pytest.mark.parametrize("by", ["claim", "submit"])
@pytest.mark.parametrize("fails", ["", "hand"])
def test_nobody_takes_a_step_in_the_middle_of_a_hand_over(
    monkeypatch: pytest.MonkeyPatch, by: str, fails: str
) -> None:
    """Carl has the step open, which nobody holds, when Asha hands it over. Taking it, or
    submitting it, which takes it too, waits until the hand-over is through (409: it isn't his any
    more) or all put back (it still is)."""
    ctx, engine, told = hand_world(monkeypatch, "reassign", fails=fails, assignee=None)
    ashas = asyncio.run(tasks.open_task(ctx, ASHA, "t-1"))
    offered = tasks.offered_to(asyncio.run(engine.identity_links("t-1")))
    carls = SimpleNamespace(
        **vars(ashas) | {"task": dict(ashas.task), "offered": offered, "assignee_name": None},
        read_only_reason=None,
    )
    carls.item.item_key = None
    carls.release.version, carls.release.routing_vars = 1, {}
    row = {k: None for k in tasks.Submission.__dataclass_fields__}
    row |= {"id": uuid.uuid4(), "submitted_by": CARL, "values": {}}
    statuses: list[str] = []

    async def open_task(ctx: Any, uid: Any, task_id: str) -> Any:
        return carls if uid == CARL else ashas

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def checked(*_: Any) -> Any:
        return {}, None, None, []

    async def follow(conn: Any, case: Any, key: str, values: Any, *_: Any) -> Any:
        return values

    async def set_status(ctx: Any, sid: Any, status: str, error: str | None = None) -> None:
        statuses.append(status)

    async def pending(conn: Any, sid: Any) -> bool:
        return True

    async def claim(task_id: str, user: str) -> None:
        engine._call("claim")
        engine.task["assignee"] = user

    async def complete(*_: Any) -> None:
        engine._call("complete")

    @asynccontextmanager
    async def begin() -> Any:
        rows = SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))

        async def execute(*_: Any) -> Any:
            return rows

        yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(handovers, "on", lambda ctx, held: ctx)
    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(tasks, "check", checked)
    monkeypatch.setattr(tasks, "follow", follow)
    carls.form = {"schema": {}}
    monkeypatch.setattr(tasks, "_set_status", set_status)
    monkeypatch.setattr(tasks, "_still_pending", pending)
    monkeypatch.setattr(tasks, "_complete", complete)
    for module, name in (
        (tasks, "_submission"),
        (tasks, "refuse_if_unsaved"),
        (tasks, "refuse_self_approval"),
        (tasks, "commit"),
        (uniques, "claim"),
        (handovers, "landed"),
        (handovers, "settled"),
        (missing_details, "refuse_if_missing"),
        (reassign, "record"),
        (delegation, "_name"),
    ):
        monkeypatch.setattr(module, name, nothing)
    engine.claim = claim  # type: ignore[attr-defined]
    ctx.db = SimpleNamespace(connect=begin, begin=begin)

    async def race() -> Any:
        lock, middle, go, waits = asyncio.Lock(), asyncio.Event(), asyncio.Event(), asyncio.Event()
        withdraw = engine.delete_candidate_group

        async def paused(task_id: str, group: str) -> None:
            if group == "legal__L1":
                middle.set()
                await go.wait()
            await withdraw(task_id, group)

        @asynccontextmanager
        async def moving(ctx: Any, case_id: Any) -> Any:
            if lock.locked():
                waits.set()
            async with lock:
                yield SimpleNamespace(rollback=nothing, begin=begin, execute=nothing)

        monkeypatch.setattr(engine, "delete_candidate_group", paused)
        monkeypatch.setattr(reassign, "moving", moving)
        asha = asyncio.create_task(escalate.escalate(ctx, ASHA, "t-1", TO_CFO))
        await middle.wait()
        carl = asyncio.create_task(
            delegation.claim(ctx, CARL, "t-1")
            if by == "claim"
            else tasks.submit(ctx, CARL, "t-1", {}, idempotency_key="k")
        )
        waiting = asyncio.create_task(waits.wait())
        await asyncio.wait({carl, waiting}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        assert ("claim",) not in engine.calls  # not in between
        go.set()
        return await asyncio.gather(asha, carl, return_exceptions=True)

    asha, carl = asyncio.run(race())
    if fails:
        assert isinstance(asha, RuntimeError) and not isinstance(carl, BaseException), carl
        assert (engine.groups, engine.task["assignee"]) == ({"legal__L1"}, str(CARL))
    else:
        assert asha.action == "reassign"
        assert isinstance(carl, Conflict)
        said = {"claim": "changed hands", "submit": "saved as a draft"}[by]
        assert said in str(carl)
        assert (engine.groups, engine.task["assignee"]) == ({"role__cfo"}, None)
        assert ("complete",) not in engine.calls
        # by the hand-over, and by the submit in case it was recorded only after that
        assert told.count(("submissions cancelled", ["t-1"])) == (2 if by == "submit" else 1)
        assert statuses == []


def test_the_targets_say_what_escalating_does(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _, _ = hand_world(monkeypatch, "reassign")
    assert [t.action for t in asyncio.run(escalate.targets(ctx, ASHA, "t-1"))] == ["reassign"]
    ctx, _ = esc_world(monkeypatch, flow={"escalate_to": [{"role": "cfo"}]})
    assert [t.action for t in asyncio.run(escalate.targets(ctx, ASHA, "t-1"))] == ["note"]


# --- the filter ---------------------------------------------------------------------------------


def test_a_filter_names_the_flows_own_stages_and_start_fields() -> None:
    wf = workflow()
    bulk.check_filter(
        wf, bulk.CaseFilter(flow="launch", stage="legal", fields={"city": "Bengaluru"})
    )
    for f, path in (
        (bulk.CaseFilter(flow="nope"), "/filter/flow"),
        (bulk.CaseFilter(flow="launch", stage="nope"), "/filter/stage"),
        (bulk.CaseFilter(flow="launch", fields={"budget": 1}), "/filter/fields/budget"),
    ):
        with pytest.raises(UnprocessableContent) as e:
            bulk.check_filter(wf, f)
        assert e.value.errors[0].path == path


def test_select_reads_each_fields_latest_value_with_bound_parameters() -> None:
    seen: dict[str, Any] = {}

    class Conn:
        async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
            seen["sql"], seen["params"] = str(stmt), params
            return SimpleNamespace(mappings=lambda: [])

    f = bulk.CaseFilter(flow="launch", fields={"city": "Bengaluru", "site": "A'1"})
    assert asyncio.run(bulk.select(Conn(), f, ["main-1"])) == []  # type: ignore[arg-type]
    assert "c.flow_key = :flow" in seen["sql"] and "Bengaluru" not in seen["sql"]
    assert seen["sql"].count("from app.case_values v") == 2
    assert seen["params"] == {
        "flow": "launch",
        "instances": ["main-1"],
        "f0": "city",
        "v0": "Bengaluru",
        "f1": "site",
        "v1": "A'1",
    }


# --- bulk hold and resume -----------------------------------------------------------------------


class BulkEngine:
    """Each case `MX-000n` runs `main-n` and a stage instance `stage-n`; `suspend` changes them."""

    def __init__(self, held: set[str] = set(), stage: str = "legal") -> None:  # noqa: B006
        self.stage = stage
        self.moved: dict[int, str] = {}
        self.suspended = {
            f"{kind}-{code.split('-')[1].lstrip('0')}"
            for code in held
            for kind in ("main", "stage")
        }
        self.refuse: set[str] = set()
        self.calls: list[tuple[Any, ...]] = []

    async def find_instances(self, query: dict) -> list[dict]:
        n = int(query["businessKey"].split("-")[1])
        return [
            {
                "id": f"stage-{n}",
                "definitionKey": f"zm_acme__launch__{self.moved.get(n, self.stage)}",
                "suspended": f"stage-{n}" in self.suspended,
            },
            {
                "id": f"main-{n}",
                "definitionKey": "zm_acme__launch",
                "suspended": f"main-{n}" in self.suspended,
            },
        ]

    async def history_variables(self, ids: list[str], names: list[str]) -> list[dict]:
        return [{"processInstanceId": ids[0], "name": "case_status", "value": "open"}]

    async def set_variables(self, instance: str, values: dict) -> None:
        self.calls.append(("vars", instance, values))

    async def suspend(self, instance: str, suspended: bool) -> None:
        if instance in self.refuse:
            raise ApiError("engine said no")
        self.calls.append(("suspend", instance, suspended))
        (self.suspended.add if suspended else self.suspended.discard)(instance)


def bulk_world(monkeypatch: pytest.MonkeyPatch, known: list[tasks.Case], engine: BulkEngine) -> Any:
    async def active(ctx: Any) -> Any:
        return SimpleNamespace(workflow=workflow())

    async def by_code(conn: Any, codes: Any) -> dict[str, tasks.Case]:
        return {c.code: c for c in known if c.code in set(codes)}

    monkeypatch.setattr(bulk, "_active", active)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    return SimpleNamespace(db=FakeDb(), operaton=engine, client=SimpleNamespace(slug="acme"))


def names(*codes: str, stage: str | None = None, reason: str = "x") -> bulk.BulkIn:
    return bulk.BulkIn(flow="launch", stage=stage, codes=list(codes), reason=reason)


def test_a_bulk_hold_of_five_cases_suspends_every_main_and_stage_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3 (the API's half): each case's main and stage instances are suspended (so
    their tasks refuse a submit, issue 220's check), the flag set on each main one, and each
    case's hold recorded with the reason, by the single hold."""
    five = [case(n) for n in range(1, 6)]
    ctx = bulk_world(monkeypatch, five, BulkEngine())
    body = names(*(c.code for c in five), reason="City launch freeze")
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, body, True))
    assert out.cases == [c.code for c in five] and not out.skipped
    assert ctx.operaton.suspended == {f"{k}-{n}" for n in range(1, 6) for k in ("main", "stage")}
    flags = sorted(c for c in ctx.operaton.calls if c[0] == "vars")
    assert flags == [("vars", f"main-{n}", {case_controls.ON_HOLD: True}) for n in range(1, 6)]
    rows = sorted((row for _, row in ctx.db.writes), key=lambda r: str(r["c"]))
    assert len(rows) == 5 and all("app.case_controls" in sql for sql, _ in ctx.db.writes)
    assert rows == sorted(
        (
            {"c": c.id, "a": "hold", "r": "City launch freeze", "u": ASHA, "k": "pause"}
            for c in five
        ),
        key=lambda r: str(r["c"]),
    )


def test_bulk_resume_skips_cases_not_on_hold_and_activates_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    two = [case(1), case(2)]
    ctx = bulk_world(monkeypatch, two, BulkEngine(held={"MX-0001"}))
    body = names("MX-0001", "MX-0002", reason="Freeze over")
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, body, False))
    assert out.cases == ["MX-0001"]
    assert [(s.code, s.why) for s in out.skipped] == [("MX-0002", "The case isn't on hold")]
    assert ctx.operaton.suspended == set()
    assert [row["a"] for _, row in ctx.db.writes] == ["resume"]


def test_only_the_named_cases_are_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 698: MX-0003 came in after the list was shown, so its code isn't sent."""
    ctx = bulk_world(monkeypatch, [case(1), case(2), case(3)], BulkEngine())
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, names("MX-0001", "MX-0002"), True))
    assert out.cases == ["MX-0001", "MX-0002"] and out.skipped == []
    assert ctx.operaton.suspended == {"main-1", "stage-1", "main-2", "stage-2"}


def test_of_14_named_the_two_that_left_the_stage_are_skipped_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 698: 12 are held, and the two that moved on meanwhile aren't touched."""
    engine = BulkEngine()
    engine.moved = {4: "bd", 9: "bd"}
    found = [case(n) for n in range(1, 15)]
    ctx = bulk_world(monkeypatch, found, engine)
    out = asyncio.run(
        bulk.bulk_hold(ctx, ASHA, names(*(c.code for c in found), stage="legal"), True)
    )
    assert len(out.cases) == 12
    assert [(s.code, s.why) for s in out.skipped] == [
        ("MX-0004", "Not in Legal any more"),
        ("MX-0009", "Not in Legal any more"),
    ]
    assert not {"main-4", "stage-4", "main-9", "stage-9"} & engine.suspended
    assert len(ctx.db.writes) == 12


def test_one_cases_unexpected_error_doesnt_hide_what_was_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 698: e.g. no connection to be had for MX-0002 (a `TimeoutError`, no `ApiError`)."""
    ctx = bulk_world(monkeypatch, [case(1), case(2), case(3)], BulkEngine())
    hold = case_controls.hold_case

    async def hold_case(ctx: Any, c: tasks.Case, reason: Any, by: Any) -> Any:
        if c.code == "MX-0002":
            raise TimeoutError("QueuePool limit reached")
        return await hold(ctx, c, reason, by)

    monkeypatch.setattr(case_controls, "hold_case", hold_case)
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, names("MX-0001", "MX-0002", "MX-0003"), True))
    assert out.cases == ["MX-0001", "MX-0003"]
    assert [(s.code, s.why) for s in out.skipped] == [
        ("MX-0002", "Something went wrong: check the case before trying again")
    ]


def test_a_code_of_another_flow_or_of_no_case_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = bulk_world(monkeypatch, [case(1), replace(case(2), flow="survey")], BulkEngine())
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, names("MX-0001", "MX-0002", "MX-9999"), True))
    assert out.cases == ["MX-0001"]
    assert [(s.code, s.why) for s in out.skipped] == [
        ("MX-0002", "Not in this flow"),
        ("MX-9999", "Not in this flow"),
    ]


def test_an_action_takes_1_to_500_codes_and_no_filter() -> None:
    codes = [f"MX-{n:04d}" for n in range(501)]
    assert len(names(*codes[:500]).codes) == 500
    for bad in (
        {"flow": "launch", "codes": codes},
        {"flow": "launch", "codes": []},
        {"flow": "launch"},
        {"filter": {"flow": "launch"}},
    ):
        with pytest.raises(ValidationError):
            bulk.BulkIn.model_validate({**bad, "reason": "x"})
        with pytest.raises(ValidationError):
            bulk.CasesIn.model_validate(bad)


# --- the list shown before (issue 698) ----------------------------------------------------------


def list_world(
    monkeypatch: pytest.MonkeyPatch, count: int, in_legal: set[int] | None = None
) -> Any:
    """`count` open cases, newest first, of which `in_legal` (all) are in Legal; `list_cases`
    draws the rows it is asked for."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    # two and two came in at the same moment, as an import's do
    found = [
        replace(case(n), created_at=at + timedelta(minutes=n // 2)) for n in range(count, 0, -1)
    ]
    ctx = bulk_world(monkeypatch, found, BulkEngine())
    asked: list[dict[str, Any]] = []

    class Engine:
        async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append(query)
            stage = query["processDefinitionKey"].endswith("__legal")
            there = [n for n in range(1, count + 1) if not stage or n in (in_legal or set())]
            kind = "stage" if stage else "main"
            return [{"id": f"{kind}-{n}", "businessKey": f"MX-{n:04d}"} for n in there]

    async def select(conn: Any, f: Any, instances: list[str]) -> list[tasks.Case]:
        return [c for c in found if c.process_instance_id in instances]

    async def list_cases(ctx: Any, uid: Any, flow: str, *, among: list[str]) -> Any:
        open_, done = (
            SimpleNamespace(name="Legal", state="open"),
            SimpleNamespace(name="BD", state="done"),
        )
        rows = [SimpleNamespace(code=c, title=f"Site {c}", stages=[done, open_]) for c in among]
        return rows, False

    monkeypatch.setattr(bulk, "select", select)
    monkeypatch.setattr(cases, "list_cases", list_cases)
    ctx.operaton = Engine()
    return ctx, asked


def test_the_list_says_all_600_and_gives_them_in_batches_of_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, asked = list_world(monkeypatch, 600)
    first = asyncio.run(bulk.selected(ctx, ASHA, bulk.SelectIn(flow="launch")))
    assert (len(first.cases), first.total, first.more) == (500, 600, True)
    assert first.cases[0].model_dump() == {
        "code": "MX-0600",
        "title": "Site MX-0600",
        "stages": ["Legal"],
    }
    # only open cases: a closing one's cleanup isn't to be touched
    status = {"name": "case_status", "operator": "eq", "value": "open"}
    assert asked == [{"processDefinitionKey": "zm_acme__launch", "variables": [status]}]
    last = first.cases[-1].code
    rest = asyncio.run(bulk.selected(ctx, ASHA, bulk.SelectIn(flow="launch", after=last)))
    assert (len(rest.cases), rest.total, rest.more) == (100, 600, False)
    assert not {c.code for c in first.cases} & {c.code for c in rest.cases}
    with pytest.raises(UnprocessableContent):
        asyncio.run(bulk.selected(ctx, ASHA, bulk.SelectIn(flow="launch", after="MX-9999")))


def test_the_list_holds_only_the_cases_in_the_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = list_world(monkeypatch, 5, in_legal={2, 4})
    out = asyncio.run(bulk.selected(ctx, ASHA, bulk.SelectIn(flow="launch", stage="legal")))
    assert ([c.code for c in out.cases], out.total) == (["MX-0004", "MX-0002"], 2)


def test_a_field_that_picks_from_a_data_list_offers_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf = workflow() | {"fields": {"city": {"options_from": {"list": "cities", "label": "name"}}}}

    async def active(ctx: Any) -> Any:
        return SimpleNamespace(workflow=wf)

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            async def execute(stmt: Any, params: dict[str, Any]) -> Any:
                assert params == {"c": "name", "l": "cities"}
                return SimpleNamespace(scalars=lambda: ["Bengaluru", "Pune"])

            yield SimpleNamespace(execute=execute)

    monkeypatch.setattr(bulk, "_active", active)
    found = asyncio.run(bulk.get_options("launch", SimpleNamespace(db=Db())))  # type: ignore[arg-type]
    assert found == {"city": ["Bengaluru", "Pune"]}


def test_a_case_the_engine_refuses_is_put_back_and_reported_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex review: the response says exactly what changed. A case whose suspension fails is
    put back (instances active, flag off), isn't recorded, and is in `skipped`; the rest hold."""
    engine = BulkEngine()
    engine.refuse = {"main-2"}  # stage-2 suspends first, then main-2 fails
    one, two = case(1), case(2)
    ctx = bulk_world(monkeypatch, [one, two], engine)
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, names("MX-0001", "MX-0002"), True))
    assert out.cases == ["MX-0001"]
    assert [(s.code, s.why) for s in out.skipped] == [("MX-0002", "The engine refused: try again")]
    assert engine.suspended == {"main-1", "stage-1"}  # stage-2 was put back
    flags = [c for c in engine.calls if c[0] == "vars" and c[1] == "main-2"]
    assert flags == [
        ("vars", "main-2", {case_controls.ON_HOLD: True}),
        ("vars", "main-2", {case_controls.ON_HOLD: False}),
    ]
    assert [row["c"] for _, row in ctx.db.writes] == [one.id]


def test_bulk_filter_values_take_their_fields_types() -> None:
    """Codex review: the forms send "2" and "true"; `app.case_values` holds a number field's
    JSON number and a yes/no field's boolean, so the filter compares those."""
    assert bulk.typed("number", "2", "/p") == 2
    assert bulk.typed("percent", "12.5", "/p") == 12.5
    assert bulk.typed("yes_no", "true", "/p") is True
    assert bulk.typed("yes_no", "No", "/p") is False
    assert bulk.typed("text", "2", "/p") == "2"
    assert bulk.typed("number", 3, "/p") == 3
    for kind, bad in (("number", "two"), ("number", "nan"), ("yes_no", "maybe")):
        with pytest.raises(UnprocessableContent) as refused:
            bulk.typed(kind, bad, "/filter/fields/x")
        assert refused.value.errors and refused.value.errors[0].path == "/filter/fields/x"


# --- broadcasts ---------------------------------------------------------------------------------


class CastEngine:
    def __init__(self, in_legal: set[str]) -> None:
        self.in_legal = in_legal
        self.held: set[str] = set()
        self.fails: dict[str, Exception] = {}
        self.calls: list[tuple[Any, ...]] = []

    async def correlate_all(self, message: str, business_key: str, values: dict) -> int:
        self.calls.append(("one", message, business_key))
        if business_key in self.fails:
            raise self.fails[business_key]
        return 1 if business_key in self.in_legal else 0

    async def find_instances(self, query: dict) -> list[dict]:
        code = query["businessKey"]
        n, stage = int(code.split("-")[1]), "legal" if code in self.in_legal else "bd"
        held = code in self.held
        return [
            {"id": f"main-{n}", "definitionKey": "zm_acme__launch", "suspended": held},
            {"id": f"stage-{n}", "definitionKey": f"zm_acme__launch__{stage}", "suspended": held},
        ]

    async def correlate_everywhere(self, message: str) -> list[str]:
        self.calls.append(("all", message))
        return ["stage-7"]

    async def process_instances(self, ids: list[str]) -> list[dict]:
        return [{"id": "stage-7", "businessKey": "MX-0007"}]


def cast_world(
    monkeypatch: pytest.MonkeyPatch, chosen: list[tasks.Case], engine: CastEngine
) -> Any:
    db = FakeDb()

    async def active(ctx: Any) -> Any:
        return SimpleNamespace(workflow=workflow())

    async def matching(ctx: Any, f: Any) -> list[tasks.Case]:
        return chosen

    known = {c.code: c for c in chosen} | {"MX-0007": case(7)}

    async def by_code(conn: Any, codes: Any) -> dict:
        return {k: v for k, v in known.items() if k in set(codes)}

    monkeypatch.setattr(bulk, "_active", active)
    monkeypatch.setattr(bulk, "matching", matching)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="acme"))


def test_a_broadcast_filtered_to_bengaluru_in_legal_reaches_exactly_those_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2 (the API's half): the filter selects Bengaluru's cases from our tables; a
    message goes to each by its code, and only the ones in Legal take it (and are recorded)."""
    bengaluru = [case(1), case(2), case(3)]
    engine = CastEngine(in_legal={"MX-0001", "MX-0003"})
    ctx = cast_world(monkeypatch, bengaluru, engine)
    f = bulk.CaseFilter(flow="launch", stage="legal", fields={"city": "Bengaluru"})
    out = asyncio.run(bulk.broadcast(ctx, None, "owner", "fssai", f))
    assert out.cases == ["MX-0001", "MX-0003"]
    message = broadcast_message("launch", "fssai", "legal")
    assert engine.calls == [("one", message, c.code) for c in bengaluru]
    assert [row["c"] for _, row in ctx.db.writes] == [bengaluru[0].id, bengaluru[2].id]
    assert all(
        row["u"] is None and row["k"] == "owner" and row["l"] == "Re-check FSSAI"
        for _, row in ctx.db.writes
    )


def test_a_client_admins_broadcast_reaches_only_the_named_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 698: MX-0005 is in Legal too, but wasn't named. One that left Legal, a held one and
    one of no flow are skipped, with why; with no stage given, one in none of the step's stages."""
    engine = CastEngine(in_legal={"MX-0001", "MX-0003", "MX-0005"})
    engine.held = {"MX-0003"}
    ctx = cast_world(monkeypatch, [case(n) for n in (1, 2, 3, 5)], engine)
    codes = ["MX-0001", "MX-0002", "MX-0003", "MX-9999"]
    for stage, why in (
        ("legal", "Not in Legal any more"),
        (None, "Not in a stage that takes this step"),
    ):
        to = bulk.CasesIn(flow="launch", stage=stage, codes=codes)
        out = asyncio.run(bulk.broadcast(ctx, ASHA, "client", "fssai", to))
        assert out.cases == ["MX-0001"]
        assert [(s.code, s.why) for s in out.skipped] == [
            ("MX-9999", "Not in this flow"),
            ("MX-0002", why),
            ("MX-0003", "The case is on hold"),
        ]
    assert "MX-0005" not in {c[2] for c in engine.calls}
    assert [(row["u"], row["k"]) for _, row in ctx.db.writes] == [(ASHA, "client")] * 2


@pytest.mark.parametrize("by", ["client", "owner"])
def test_a_send_that_fails_for_one_case_records_and_names_the_rest(
    monkeypatch: pytest.MonkeyPatch, by: Any
) -> None:
    """Issue 698: a lost answer may have opened the step, so it never says "try again"; one the
    engine refused may. The console's filtered send records whom it reached too."""
    engine = CastEngine(in_legal={"MX-0001", "MX-0002", "MX-0003", "MX-0004"})
    engine.fails = {
        "MX-0002": OperatonError("correlate_all", None, None),
        "MX-0003": OperatonError("correlate_all", 500, "ProcessEngineException"),
    }
    found = [case(n) for n in range(1, 5)]
    ctx = cast_world(monkeypatch, found, engine)
    to = (
        bulk.CasesIn(flow="launch", stage="legal", codes=[c.code for c in found])
        if by == "client"
        else bulk.CaseFilter(flow="launch", stage="legal")
    )
    out = asyncio.run(bulk.broadcast(ctx, None, by, "fssai", to))
    assert out.cases == ["MX-0001", "MX-0004"]
    assert [(s.code, s.why) for s in out.skipped] == [
        ("MX-0002", "No answer from the engine: check the case before sending again"),
        ("MX-0003", "The engine refused: try again"),
    ]
    assert [row["c"] for _, row in ctx.db.writes] == [found[0].id, found[3].id]


def test_a_broadcast_without_a_filter_is_one_message_to_every_waiting_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = CastEngine(in_legal=set())
    ctx = cast_world(monkeypatch, [], engine)
    out = asyncio.run(bulk.broadcast(ctx, None, "owner", "fssai", bulk.CaseFilter(flow="launch")))
    assert engine.calls == [("all", broadcast_message("launch", "fssai", "legal"))]
    assert out.cases == ["MX-0007"]
    ((_, row),) = ctx.db.writes
    assert row["u"] is None and row["k"] == "owner"


def test_an_unknown_broadcast_or_a_stage_it_skips_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = cast_world(monkeypatch, [], CastEngine(set()))
    from zm_api.errors import NotFound

    with pytest.raises(NotFound):
        asyncio.run(bulk.broadcast(ctx, ASHA, "client", "nope", bulk.CaseFilter(flow="launch")))
    with pytest.raises(UnprocessableContent):
        asyncio.run(
            bulk.broadcast(ctx, ASHA, "client", "fssai", bulk.CaseFilter(flow="launch", stage="bd"))
        )


def test_the_activity_shows_escalations_and_broadcasts() -> None:
    assert "escalated" in cases.EventKind.__args__ and "broadcast" in cases.EventKind.__args__
    assert cases.task_name(workflow(), ESCALATION_TASK) == "Escalation"
    assert cases.task_name(workflow(), "fssai_recheck") == "Re-check FSSAI"
    assert tasks.stage_of(workflow(), "fssai_recheck")["key"] == "legal"  # type: ignore[index]


def test_a_number_filter_refuses_infinity() -> None:
    for bad in ("inf", "-Infinity"):
        with pytest.raises(UnprocessableContent):
            bulk.typed("number", bad, "/filter/fields/x")


@pytest.fixture(autouse=True)
def unlocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case's lock, on a fake database; no case is archived (#555)."""
    from zm_api import endings

    async def locked(_conn: Any, code: str) -> Any:
        return SimpleNamespace(code=code, archived_at=None)

    monkeypatch.setattr(endings, "locked", locked)
    lock_free(monkeypatch)

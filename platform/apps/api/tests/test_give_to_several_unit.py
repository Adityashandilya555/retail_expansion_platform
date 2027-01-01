"""Issue 712: a supervisor gives a step to several people; whoever takes it first has it."""

import asyncio
import contextlib
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import (
    cases,
    delegation,
    escalate,
    handovers,
    notifications,
    org_moves,
    reassign,
    releases,
    tasks,
)
from zm_api.errors import Conflict, UnprocessableContent
from zm_compiler import GRANT

from .test_bulk_escalate_unit import HandEngine
from .test_reassign_unit import Site, spend

RAVI, MEERA, DEV, ASHA, PRIYA = (uuid.uuid4() for _ in range(5))
NAMES = {RAVI: "Ravi", MEERA: "Meera", DEV: "Dev", ASHA: "Asha", PRIYA: "Priya"}
STEP = "t-fin_check"


class Engine(HandEngine):
    """Ravi holds a Finance L1 step nobody was offered by name."""

    def __init__(self, fails: str = "", holder: uuid.UUID | None = RAVI, **links: Any) -> None:
        task = {"id": STEP, "taskDefinitionKey": "fin_check", "processInstanceId": "p"}
        super().__init__(task | {"assignee": str(holder) if holder else None}, fails=fails)
        self.groups = links.get("groups", {"finance__L1"})
        self.users = links.get("users", set())

    async def all_tasks(self, query: Any) -> list[dict[str, Any]]:
        return [dict(self.task)]

    async def claim(self, task_id: str, user: str) -> None:
        self._call("claim")
        self.task["assignee"] = user

    @property
    def state(self) -> Any:
        return self.task["assignee"], set(self.groups), set(self.users), self.noted

    @property
    def noted(self) -> dict[str, Any]:
        return {k: v for (_, k), v in self.local.items() if v is not None}


class World:
    def __init__(self, mp: pytest.MonkeyPatch, engine: Engine, able: Any = None) -> None:
        self.engine, self.told, self.rows = engine, [], []  # type: ignore[var-annotated]
        self.barred: set[uuid.UUID] = set()
        self.active = set(NAMES)
        able = able or (RAVI, MEERA, DEV, ASHA)
        doc, _ = spend()
        self.case = SimpleNamespace(
            id=uuid.uuid4(), code="SP-1", flow="spend", release_version=1, started_version=1
        )
        told, rows, world = self.told, self.rows, self

        @asynccontextmanager
        async def begin() -> Any:
            yield

        async def execute(sql: Any, params: Any = None) -> Any:
            if "insert into app.task_reassignments" in str(sql):
                rows.append(params)

        async def rollback() -> None: ...

        @asynccontextmanager
        async def moving(ctx: Any, case_id: Any) -> Any:
            yield SimpleNamespace(execute=execute, begin=begin, rollback=rollback)

        async def emit(conn: Any, kind: str, case_id: Any, dedupe: str, **kw: Any) -> bool:
            told.append((kind, kw["payload"]))
            return True

        def give(x: Any) -> Any:
            async def f(*_: Any, **__: Any) -> Any:
                return x() if callable(x) else x

            return f

        def open_task() -> Any:
            links = asyncio_links(engine)
            return SimpleNamespace(
                task=dict(engine.task),
                offered=tasks.offered_to(links) if engine.task["assignee"] is None else frozenset(),
                case=self.case,
                release=SimpleNamespace(workflow=doc),
                me=SimpleNamespace(id=PRIYA, levels={"finance": 2}, roles=frozenset()),
                hidden=frozenset(),
                item=SimpleNamespace(name="Costing", item=None),
                editable=True,
                read_only_reason=None,
                assignee_name=None,
            )

        async def reassignable(*_: Any) -> Any:
            people = [tasks.Candidate(str(u), NAMES[u], f"{u}@x.test") for u in able]
            return reassign.Reassignable(open_task(), None, tasks.Pickable("Finance", people))  # type: ignore[arg-type]

        async def everyone(ctx: Any) -> Any:
            return {
                u: (tasks.Candidate(str(u), n, "x"), {"finance": 1}, set(), {})
                for u, n in NAMES.items()
                if u in world.active
            }

        mp.setattr(reassign, "moving", moving)
        mp.setattr(reassign, "reassignable", reassignable)
        mp.setattr(reassign, "people", everyone)
        mp.setattr(reassign, "supervises", give(True))
        mp.setattr(reassign, "end_questions", give(None))
        mp.setattr(handovers, "_live", give(lambda: []))
        mp.setattr(handovers, "cancel", give(None))
        mp.setattr(notifications, "emit", emit)
        mp.setattr(tasks, "barred_approvers", give(lambda: self.barred))
        mp.setattr(tasks, "_deciders", give(lambda: {}))
        mp.setattr(tasks, "open_task", give(open_task))
        mp.setattr(delegation, "_name", give("x"))
        self.ctx: Any = SimpleNamespace(operaton=engine, db=None)

    def give(self, *people: uuid.UUID, **more: Any) -> reassign.Reassigned:
        more = {"reason": "Ravi is ill", "several": people, **more}
        return asyncio.run(reassign.reassign(self.ctx, PRIYA, STEP, None, **more))

    def one(self, who: uuid.UUID) -> reassign.Reassigned:
        return asyncio.run(reassign.reassign(self.ctx, PRIYA, STEP, who, reason="x"))

    def to_group(self) -> reassign.Reassigned:
        return self.give(several=(), to_group=True)

    def take(self, who: uuid.UUID) -> None:
        asyncio.run(delegation.claim(self.ctx, who, STEP))

    def release(self, who: uuid.UUID) -> None:
        asyncio.run(delegation.unclaim(self.ctx, who, STEP))


def asyncio_links(engine: Engine) -> list[dict[str, Any]]:
    links = [{"groupId": g} for g in engine.groups] + [{"userId": u} for u in engine.users]
    return [{"groupId": None, "userId": None, **x} for x in links]


BOTH = {str(MEERA), str(DEV)}


def test_only_the_chosen_people_may_take_it_and_each_is_told_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    done = w.give(MEERA, DEV, MEERA)
    assert (done.assignee, done.offered_to) == (None, ["Meera", "Dev"])
    assert w.engine.state[:3] == (None, set(), BOTH)
    # noted for a later deadline, which leaves the step with them (zm_compiler's `GRANTED`)
    assert set(w.engine.noted[GRANT].strip(",").split(",")) == BOTH
    assert w.told == [
        ("step_reassigned", {"user": str(RAVI), "to": None}),
        ("task_assigned", {"users": [str(MEERA), str(DEV)]}),
    ]
    (row,) = w.rows
    assert (row["k"], row["to"], row["r"]) == ("reassign", None, "Ravi is ill")
    assert row["g"] == f"{MEERA},{DEV}"


def test_its_holder_among_the_chosen_isnt_told_they_lost_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(RAVI, DEV)
    assert w.told[0] == ("step_reassigned", {"user": None, "to": None})


def test_released_it_goes_back_to_the_same_people(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)
    assert w.engine.state[:3] == (str(MEERA), set(), BOTH)
    w.release(MEERA)
    assert w.engine.state[:3] == (None, set(), BOTH)
    assert set(w.rows[-1]["g"].split(",")) == BOTH


def test_a_step_offered_by_name_can_be_released(monkeypatch: pytest.MonkeyPatch) -> None:
    """F47: `people_from_field` offers it by name and never had a group."""
    w = World(monkeypatch, Engine(holder=MEERA, groups=set(), users=set(BOTH)))
    w.release(MEERA)
    assert w.engine.state == (None, set(), BOTH, {})


def test_released_to_nobody_active_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine(holder=MEERA, groups=set(), users=set(BOTH)))
    w.active -= {MEERA, DEV}
    with pytest.raises(Conflict, match="Nobody else is offered"):
        w.release(MEERA)
    assert w.engine.task["assignee"] == str(MEERA)


@pytest.mark.parametrize("taken", [False, True])
def test_opened_to_its_group_again_it_is_as_it_was(
    monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.give(ASHA, DEV)  # given again: the group it had first is still what it goes back to
    if taken:
        w.take(DEV)
    w.to_group()
    assert w.engine.state == (None, {"finance__L1"}, set(), {})
    assert w.rows[-1]["g"] == "finance__L1"


def test_given_to_one_person_after_that_a_release_goes_to_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.one(ASHA)
    assert w.engine.state == (str(ASHA), {"finance__L1"}, set(), {})


def test_one_name_alone_is_theirs_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine())
    done = w.give(MEERA)
    assert (done.assignee, done.offered_to) == (str(MEERA), [])
    assert w.engine.state == (str(MEERA), {"finance__L1"}, set(), {})


def test_whom_a_deadline_added_keeps_it_when_it_is_opened_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.engine.groups.add("finance__L2")
    w.engine.users.add(str(PRIYA))
    w.to_group()
    assert w.engine.state[1:3] == ({"finance__L1", "finance__L2"}, {str(PRIYA)})


@pytest.mark.parametrize("fails", ["grant", "add_user", "delete_group", "hand"])
def test_an_engine_failure_half_way_leaves_it_as_it_was(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    engine = Engine(fails)
    engine.local[STEP, GRANT] = ",finance__L1,"
    before = engine.state
    w = World(monkeypatch, engine)
    with pytest.raises(RuntimeError):
        w.give(MEERA, DEV)
    assert engine.state == before
    assert w.told == [] and w.rows == []


@pytest.mark.parametrize("fails", ["grant", "add_group", "delete_user", "hand"])
def test_a_failure_opening_it_again_leaves_it_with_the_chosen(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    before = w.engine.state
    w.engine.fails = fails
    with pytest.raises(RuntimeError):
        w.to_group()
    assert w.engine.state == before


def test_the_same_request_again_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    calls, rows = len(w.engine.calls), len(w.rows)
    w.give(DEV, MEERA)
    assert (len(w.engine.calls), len(w.rows)) == (calls, rows)


def test_of_two_supervisors_at_once_the_second_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine(holder=None))
    looked = asyncio.run(reassign.reassignable(w.ctx, PRIYA, STEP))
    w.give(MEERA, DEV)
    before = w.engine.state

    async def reassignable(*_: Any) -> Any:
        return looked

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    with pytest.raises(Conflict, match="changed hands"):
        w.give(ASHA, DEV)
    assert w.engine.state == before


def test_someone_who_couldnt_do_it_refuses_them_all(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine())
    before = w.engine.state
    with pytest.raises(UnprocessableContent) as refused:
        w.give(MEERA, PRIYA)
    assert refused.value.errors[0].path == "/user_ids/1"
    w.barred = {DEV}
    with pytest.raises(UnprocessableContent) as refused:
        w.give(MEERA, DEV)
    assert refused.value.errors[0].path == "/user_ids/1"
    with pytest.raises(UnprocessableContent, match="one person only"):
        w.give(MEERA, ASHA, later_steps=True)
    assert w.engine.state == before


def test_who_could_do_it_is_read_from_the_group_it_had(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it the step has no group, and everyone of the department was listed."""
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)

    async def everyone(ctx: Any) -> Any:
        who = {u: tasks.Candidate(str(u), NAMES[u], "x") for u in (ASHA, PRIYA)}
        return {ASHA: (who[ASHA], {"finance": 1}, set(), {}),
                PRIYA: (who[PRIYA], {"finance": 2}, set(), {})}  # fmt: skip

    monkeypatch.setattr(reassign, "people", everyone)
    listed = asyncio.run(reassign.eligible(w.ctx, STEP, "finance"))
    assert [p.name for p in listed] == ["Asha"]


def test_a_renumbered_level_moves_the_group_it_goes_back_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org change (#422) doesn't open the step to the renamed group meanwhile."""
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    asyncio.run(org_moves.move_task(w.ctx, STEP, ["finance__L2"], ["finance__L1"]))
    assert w.engine.state[:3] == (None, set(), BOTH)
    assert json.loads(w.engine.noted[handovers.GIVEN])["groupId"] == ["finance__L2"]
    w.to_group()
    assert w.engine.state == (None, {"finance__L2"}, set(), {})


def test_the_same_org_move_again_doesnt_open_it_to_the_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first run wrote the note and its answer was lost."""
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    for _ in range(2):
        asyncio.run(org_moves.move_task(w.ctx, STEP, ["finance__L2"], ["finance__L1"]))
    assert w.engine.state[:3] == (None, set(), BOTH)


def test_an_org_move_waits_for_whoever_changes_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[Any] = []

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any) -> Any:
        held.append(case_id)
        raise reassign.Busy
        yield

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield self

        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(all=lambda: [(2, STEP, ["a__L2"], ["a__L1"], "case")])

    w = World(monkeypatch, Engine())
    monkeypatch.setattr(reassign, "moving", moving)
    w.ctx.db, w.ctx.client = Db(), SimpleNamespace(slug="x")
    counts: Counter[str] = Counter()
    asyncio.run(org_moves._finish(w.ctx, counts))
    assert held == ["case"] and counts == {"task_move_failed": 1}  # the next pass tries again
    assert w.engine.calls == []


def test_the_level_above_is_counted_from_the_group_it_had(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine(groups={"finance__L2"}))
    w.give(MEERA, DEV)
    view = asyncio.run(tasks.open_task(w.ctx, MEERA, STEP))
    assert asyncio.run(escalate._up(w.ctx, view, STEP)) == ("finance", 3)


def test_released_with_none_of_them_left_it_goes_to_the_group_it_had(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)
    w.active -= {DEV}
    w.barred = {MEERA}
    w.release(MEERA)
    assert w.engine.state == (None, {"finance__L1"}, set(), {})
    assert w.rows[-1]["g"] == "finance__L1"


def test_not_released_to_someone_kept_from_it(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine(holder=MEERA, groups=set(), users={str(MEERA)}))
    w.barred = {MEERA}
    with pytest.raises(Conflict, match="Nobody else is offered"):
        w.release(MEERA)


def down(w: World, after: int) -> None:
    """The engine stops after `after` more changes and stays down, so undoing fails too."""
    left, call = [after], type(w.engine)._call

    def failing(name: str) -> None:
        if left[0] <= 0:
            raise RuntimeError(name)
        left[0] -= 1
        call(w.engine, name)

    w.engine._call = failing  # type: ignore[method-assign]


def up(w: World) -> None:
    del w.engine._call


@pytest.mark.parametrize("after", range(6))
def test_opened_again_after_a_cut_it_is_as_it_was(
    monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    """Wherever the engine stopped, and though undoing failed, trying again leaves nobody behind."""
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    down(w, after)
    with contextlib.suppress(RuntimeError):
        w.to_group()
    up(w)
    w.to_group()
    assert w.engine.state == (None, {"finance__L1"}, set(), {})


@pytest.mark.parametrize("after", range(8))
def test_given_to_others_after_a_cut_only_they_have_it(
    monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    down(w, after)
    with contextlib.suppress(RuntimeError):
        w.give(ASHA, RAVI)
    up(w)
    w.give(ASHA, RAVI)
    assert w.engine.state[:3] == (None, set(), {str(ASHA), str(RAVI)})
    w.to_group()
    assert w.engine.state == (None, {"finance__L1"}, set(), {})


@pytest.mark.parametrize("after", range(6))
def test_given_to_one_after_a_cut_it_is_theirs_alone(
    monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    down(w, after)

    async def still_down(task: Any) -> None:
        raise RuntimeError

    with monkeypatch.context() as mp:
        mp.setattr(w.engine, "restore_holder", still_down)
        with contextlib.suppress(RuntimeError):
            w.one(ASHA)
    up(w)
    w.one(ASHA)
    assert w.engine.state == (str(ASHA), {"finance__L1"}, set(), {})


def test_given_to_the_one_who_took_it_the_others_are_out(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)
    w.told.clear()
    w.one(MEERA)
    assert "step_reassigned" not in [kind for kind, _ in w.told]  # she didn't lose it
    w.release(MEERA)
    assert w.engine.state == (None, {"finance__L1"}, set(), {})


@pytest.mark.parametrize("fails", ["grant", "add_group", "delete_user", "hand"])
def test_an_admin_giving_it_that_fails_leaves_it_with_the_chosen(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    before = w.engine.state
    w.engine.fails = fails
    with pytest.raises(RuntimeError):
        asyncio.run(handovers.hand_to_one(w.ctx, STEP, str(ASHA)))
    assert w.engine.state == before
    asyncio.run(handovers.hand_to_one(w.ctx, STEP, str(ASHA)))
    assert w.engine.state == (str(ASHA), {"finance__L1"}, set(), {})


def test_not_released_to_one_who_decided_another_of_its_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)
    w.barred = {MEERA}

    async def decided(*_: Any) -> Any:
        return Counter({DEV: 1})

    monkeypatch.setattr(tasks, "_deciders", decided)
    w.release(MEERA)
    assert w.engine.state == (None, {"finance__L1"}, set(), {})


def test_a_group_escalated_to_meanwhile_keeps_it_past_a_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.engine.groups.add("finance__L2")
    w.engine.local[STEP, GRANT] = handovers.grant_of(["finance__L2"], w.engine.noted[GRANT])
    w.to_group()
    assert w.engine.state[1:] == ({"finance__L1", "finance__L2"}, set(), {GRANT: ",finance__L2,"})


@pytest.mark.parametrize(
    ("levels", "live", "noted"),
    [
        ({("finance", 1): ("money", 1), ("finance", 2): ("money", 2)}, "money__L2", "money__L1"),
        ({("finance", 1): ("finance", 2), ("finance", 2): ("finance", 3)}, "finance__L3",
         "finance__L2"),
    ],
)  # fmt: skip
def test_an_org_change_moves_who_has_it_and_who_had_it_apart(
    monkeypatch: pytest.MonkeyPatch, levels: Any, live: str, noted: str
) -> None:
    """A deadline had added L2 meanwhile: L1, who had it before, doesn't get it back."""
    add, remove = org_moves.plan_task({"finance__L2"}, levels)
    for plan, more in zip((add, remove), org_moves.plan_task({"finance__L1"}, levels), strict=True):
        plan += [org_moves.NOTED + g for g in more]
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.engine.groups.add("finance__L2")
    for _ in range(2):
        asyncio.run(org_moves.move_task(w.ctx, STEP, add, remove))
        assert w.engine.groups == {live}
        assert json.loads(w.engine.noted[handovers.GIVEN])["groupId"] == [noted]
    # opened to its group between the plan and the move
    assert org_moves.after_plan({"finance__L1", "finance__L2"}, None, add, remove) == (
        {live, noted},
        None,
    )


@pytest.mark.parametrize("how", ["from_field", "people_from_field"])
def test_the_activity_names_nobody_a_hidden_field_names(how: str) -> None:
    """Given to several, taken and released, the step says whom the field names: not to someone who
    may not see it. The supervisor who gave it is still named."""
    doc, flow = spend()
    step = next(t for t in tasks._flow_tasks(flow) if t["id"] == "fin_check")
    step |= {"name": "Check", "performer": {how: "squad"}}
    row = {
        "task_def_key": "fin_check",
        "field": "",
        "at": None,
        "by_kind": "client",
        "later": False,
    }
    row |= {"reason": None, "by_user": MEERA, "by_name": "Meera", "from_name": "Meera"}
    row |= {"to_name": None, "to_people": "Dev or Meera", "to_group": f"{DEV},{MEERA}"}

    def names(own: bool, hidden: set[str]) -> tuple[Any, ...]:
        e = cases.hand_over_event(doc, flow, SimpleNamespace(**row, own=own), hidden)
        return e.by_name, e.from_name, e.to_name

    assert names(True, {"other"}) == ("Meera", "Meera", "Dev or Meera")
    assert names(True, {"squad"}) == (None, None, None)
    assert names(False, {"squad"}) == ("Meera", None, None)
    row["task_def_key"] = "gone"  # nobody can say what decided it: only to who may see it all
    assert names(True, {"other"}) == (None, None, None)
    assert names(True, set()) == ("Meera", "Meera", "Dev or Meera")


def test_a_step_offered_by_name_is_opened_to_the_same_people_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`people_from_field`: it never had a group."""
    w = World(monkeypatch, Engine(holder=None, groups=set(), users={str(RAVI), str(ASHA)}))
    w.give(MEERA, DEV)
    w.to_group()
    assert w.engine.state == (None, set(), {str(RAVI), str(ASHA)}, {})


def test_approvals_of_one_step_go_to_as_many_people_at_least(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each may decide one: a third approval given to two would be nobody's. Those two who hold
    two of them now may be given both, for either to take either."""
    monkeypatch.setattr(reassign, "_counted", lambda *_: True)
    three = {f"A:fin_check#{i}": h for i, h in enumerate((str(MEERA), str(DEV), None))}
    site = Site(monkeypatch, three)
    site.people = [tasks.Candidate(str(u), NAMES[u], "x") for u in (MEERA, DEV)]
    offered: list[str] = []

    async def change_offer(ctx: Any, task_id: str, now: Any, want: Any) -> None:
        offered.append(task_id)

    async def decided(*_: Any) -> dict:
        return {}

    monkeypatch.setattr(handovers, "change_offer", change_offer)
    monkeypatch.setattr(tasks, "_deciders", decided)

    def give(*ids: str) -> Any:
        both = reassign.reassign(
            site.ctx, PRIYA, ids[0], None, reason="x", others=ids[1:], several=[MEERA, DEV]
        )
        return asyncio.run(both)

    with pytest.raises(UnprocessableContent, match="only one of this step's approvals"):
        give(*three)
    with pytest.raises(UnprocessableContent, match="only one of this step's approvals"):
        give("A:fin_check#2")  # each holds another, which stays theirs
    assert offered == []
    give("A:fin_check#0", "A:fin_check#1")
    assert offered == ["A:fin_check#0", "A:fin_check#1"]
    assert set(site.steps.values()) == {None}


def decided_meanwhile(mp: pytest.MonkeyPatch, *who: uuid.UUID, barred: Any = ()) -> None:
    """Someone else holds the case's lock: when it is ours, `who` decided another of the step's
    approvals, and the `barred` did its work."""
    free = reassign.moving

    @asynccontextmanager
    async def waited(ctx: Any, case_id: Any) -> Any:
        async def decided(*_: Any) -> Any:
            return Counter(dict.fromkeys(who, 1))

        async def kept(*_: Any) -> Any:
            return set(barred)

        mp.setattr(tasks, "_deciders", decided)
        mp.setattr(tasks, "barred_approvers", kept)
        mp.setattr(tasks, "_barred", kept)
        async with free(ctx, case_id) as conn:
            yield conn

    mp.setattr(reassign, "moving", waited)


@pytest.mark.parametrize("kept", ["decided", "barred"])
@pytest.mark.parametrize("alone", [True, False])
def test_someone_kept_from_it_while_waiting_isnt_given_it(
    monkeypatch: pytest.MonkeyPatch, alone: bool, kept: str
) -> None:
    w = World(monkeypatch, Engine())
    before = w.engine.state
    decided_meanwhile(monkeypatch, *[DEV][: kept == "decided"], barred=[DEV][: kept == "barred"])
    with pytest.raises(UnprocessableContent):
        w.one(DEV) if alone else w.give(MEERA, DEV)
    assert (w.engine.state, w.told, w.rows) == (before, [], [])


def test_a_release_reads_who_still_can_once_it_has_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dev decided another of its approvals while the release waited: back to the group."""
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)
    decided_meanwhile(monkeypatch, DEV, barred=[MEERA])
    w.release(MEERA)
    assert w.engine.state == (None, {"finance__L1"}, set(), {})
    assert w.rows[-1]["g"] == "finance__L1"


@pytest.mark.parametrize("to", [None, ASHA], ids=["nobody", "someone"])
def test_a_leavers_step_goes_to_who_still_can_once_it_has_the_lock(
    monkeypatch: pytest.MonkeyPatch, to: uuid.UUID | None
) -> None:
    w = World(monkeypatch, Engine())
    w.give(MEERA, DEV)
    w.take(MEERA)

    async def items(ctx: Any, raw: Any, flow: Any) -> Any:
        return [(SimpleNamespace(id=STEP), w.case, None) for _ in raw]

    async def release(*_: Any) -> Any:
        return SimpleNamespace(workflow=spend()[0])

    async def nobody(*_: Any) -> Any:
        return set()

    w.engine.task["processDefinitionId"] = "p"
    monkeypatch.setattr(tasks, "_items", items)
    monkeypatch.setattr(tasks, "_barred", nobody)
    monkeypatch.setattr(releases, "release_for_task", release)
    decided_meanwhile(monkeypatch, DEV, barred=[ASHA])
    assert asyncio.run(delegation.hand_over(w.ctx, MEERA, to, PRIYA)) == 1
    assert w.engine.state == (None, {"finance__L1"}, set(), {})

"""Issue 712: a supervisor gives a step to several people; whoever takes it first has it."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import delegation, handovers, notifications, org_moves, reassign, tasks
from zm_api.errors import Conflict, UnprocessableContent
from zm_compiler import GRANT

from .test_bulk_escalate_unit import HandEngine
from .test_reassign_unit import spend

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

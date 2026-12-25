"""Issue 558 without the stack: which level a case has, what its steps take, who may set it and what
the history tells."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from zm_api import case_priority, cases, notifications, tasks
from zm_api.errors import Conflict, Forbidden, NotFound, UnprocessableContent

T0 = datetime(2026, 12, 1, 9, tzinfo=UTC)
ASHA, RAVI = uuid.uuid4(), uuid.uuid4()
CASE = tasks.Case(
    id=uuid.uuid4(),
    code="MX-0001",
    flow="f",
    release_version=1,
    process_instance_id="pi-1",
    created_at=T0,
)
PRIORITY = {
    "table": {"rule": "urgency", "output": "level"},
    "set_by": [{"department": "bd", "level": 2}],
}


def workflow(priority: Any = PRIORITY) -> dict[str, Any]:
    """Metro and rent over 5 lakh: urgent."""
    row = [{"op": "is_true"}, {"op": "gt", "value": 500000}]
    steps = [{"id": "visit", "name": "Visit"}, {"id": "sign", "name": "Sign", "priority": "low"}]
    return {
        "org": {"departments": []},
        "fields": {"metro": {"type": "yes_no"}, "rent": {"type": "currency"}},
        "rules": {
            "urgency": {
                "name": "Urgency",
                "inputs": ["metro", "rent"],
                "outputs": [{"key": "level", "type": "text"}],
                "rows": [{"when": row, "then": {"level": "urgent"}}],
            }
        },
        "flows": [
            {
                "key": "f",
                "stages": [{"key": "s", "name": "S", "tasks": steps}],
                **({"priority": priority} if priority else {}),
            }
        ],
    }


class Db:
    """The case, its saved values (field, value, at) and its `priority_set` events."""

    def __init__(self, wf: dict[str, Any], saved: list[tuple[str, Any, datetime]] = []) -> None:  # noqa: B006
        self.workflow, self.saved = wf, saved
        self.case = CASE
        self.events: list[Any] = []
        self.asked: list[str] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    begin = connect

    async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
        sql = str(stmt)
        self.asked.append(sql)
        rows: list[Any] = []
        if "update app.cases set priority" in sql:
            self.case = replace(self.case, priority=params["p"])
        elif "pg_advisory_xact_lock" in sql:
            pass  # `endings.locked`
        elif "select created_by" in sql:
            rows = [(ASHA,)]
        elif "from app.events" in sql:
            rows = self.events
        elif "select distinct on (case_id, field)" in sql:
            last = {f: v for f, v, _ in self.saved if f in params["fields"]}
            rows = [SimpleNamespace(case_id=i, field=f, value=v)
                    for i in params["ids"] for f, v in last.items()]  # fmt: skip
        elif "from app.case_values" in sql:
            rows = [SimpleNamespace(field=f, value=v, at=at) for f, v, at in self.saved]
        else:
            raise AssertionError(sql)

        class Result(list):
            all = lambda self: list(self)  # noqa: E731
            scalar_one = lambda self: self[0][0]  # noqa: E731

        return Result(rows)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`world(db, levels=…)`: the client's context, for a user of those levels."""

    def make(db: Db, *, levels: dict[str, int] | None = None, visible: bool = True,
             status: str = "open", archived: bool = False) -> Any:  # fmt: skip
        async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
            return {"MX-0001": db.case}

        async def person(conn: Any, uid: Any) -> Any:
            return SimpleNamespace(levels=levels or {}, roles=frozenset())

        async def is_visible(*_: Any) -> bool:
            return visible

        async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
            return {1: db.workflow}

        async def held(conn: Any, case_id: Any) -> None:
            if archived:
                raise Conflict(tasks.ARCHIVED)

        async def status_of(ctx: Any, case: Any) -> str:
            return status

        async def emit(conn: Any, kind: str, case_id: Any, dedupe: str, *, actor: Any,
                       payload: dict[str, Any]) -> bool:  # fmt: skip
            assert kind == case_priority.SET
            at = T0 + timedelta(days=10 + len(db.events))
            db.events.append(SimpleNamespace(at=at, actor=actor, name="Asha", payload=payload))
            return True

        monkeypatch.setattr(tasks, "_cases_by_code", by_code)
        monkeypatch.setattr(tasks, "person", person)
        monkeypatch.setattr(tasks, "_workflows", workflows)
        monkeypatch.setattr(tasks, "hold_unarchived", held)
        monkeypatch.setattr(cases, "visible", is_visible)
        monkeypatch.setattr(cases, "status_of", status_of)
        monkeypatch.setattr(notifications, "emit", emit)
        return SimpleNamespace(db=db)

    return make


def level(db: Db) -> Any:
    found = asyncio.run(case_priority.levels(db, [db.case], {1: db.workflow}))  # type: ignore[arg-type]
    return found.get(CASE.id)


MATCHES = [("metro", True, T0), ("rent", 600000, T0 + timedelta(days=1))]


def test_a_matching_site_is_urgent_and_its_steps_with_it() -> None:
    """The first acceptance criterion, but for the engine: the steps come first by it."""
    db = Db(workflow(), MATCHES)
    assert level(db) == "urgent"
    own = case_priority.own_steps(db.workflow)
    assert case_priority.for_step("urgent", 50, sets_own="visit" in own) == 100
    assert case_priority.for_step("urgent", 25, sets_own="sign" in own) == 25  # its own `low`
    assert case_priority.for_step(None, 75, sets_own=False) == 75  # a flow without a priority


def test_a_level_by_hand_counts_first_then_the_table_then_the_flows_own() -> None:
    db = Db(workflow({**PRIORITY, "level": "low"}))
    assert level(db) == "low"  # nothing filled yet, so no row matches
    db.saved = MATCHES
    assert level(db) == "urgent"
    db.case = replace(CASE, priority="normal")
    assert level(db) == "normal"


def test_a_flow_without_a_table_costs_no_query() -> None:
    fixed, none = Db(workflow({"level": "high"})), Db(workflow(None))
    assert (level(fixed), level(none)) == ("high", None)
    assert fixed.asked == none.asked == []


def test_an_allowed_person_sets_it_and_history_shows_who_and_why(world: Any) -> None:
    """The second acceptance criterion."""
    db = Db(workflow(), MATCHES)
    body = case_priority.PriorityIn(level="normal", reason="  Landlord agreed to wait ")
    out = asyncio.run(case_priority.set_level(world(db, levels={"bd": 2}), RAVI, "MX-0001", body))
    assert out.priority == level(db) == "normal"
    told = asyncio.run(case_priority.history(db, db.case, db.workflow))  # type: ignore[arg-type]
    by_hand, by_rule = told
    assert (by_hand.old, by_hand.new, by_hand.by) == ("urgent", "normal", RAVI)
    assert (by_hand.by_name, by_hand.reason) == ("Asha", "Landlord agreed to wait")
    # and the rent that made it urgent, when it was saved: by nobody
    assert (by_rule.old, by_rule.new, by_rule.by) == ("normal", "urgent", None)
    assert by_rule.at == MATCHES[1][2]


def test_values_saved_while_a_level_stands_by_hand_tell_no_change(world: Any) -> None:
    db = Db(workflow(), list(MATCHES))
    ctx = world(db, levels={"bd": 2})

    def put(to: Any) -> None:
        body = case_priority.PriorityIn(level=to, reason="why")
        asyncio.run(case_priority.set_level(ctx, RAVI, "MX-0001", body))

    put("high")  # on day 10
    db.saved.append(("rent", 100, T0 + timedelta(days=10, hours=1)))
    assert level(db) == "high"
    put(None)  # on day 11: the table's again, which now says normal
    assert level(db) == "normal"
    db.saved.append(("rent", 700000, T0 + timedelta(days=12)))
    told = asyncio.run(case_priority.history(db, db.case, db.workflow))  # type: ignore[arg-type]
    assert [(e.old, e.new, e.action) for e in sorted(told, key=lambda e: e.at)] == [
        ("normal", "urgent", None),
        ("urgent", "high", None),
        ("high", "normal", "by_rule"),
        ("normal", "urgent", None),
    ]


def test_who_may_set_it(world: Any) -> None:
    body = case_priority.PriorityIn(level="high", reason="why")

    def refused(why: type[Exception], db: Db, **kw: Any) -> None:
        with pytest.raises(why):
            asyncio.run(case_priority.set_level(world(db, **kw), RAVI, "MX-0001", body))
        assert db.case.priority is None and db.events == []

    refused(Forbidden, Db(workflow()), levels={"bd": 1})
    refused(Forbidden, Db(workflow({"level": "high"})), levels={"bd": 3})  # nobody may
    refused(Forbidden, Db(workflow(None)), levels={"bd": 3})
    refused(NotFound, Db(workflow()), levels={"bd": 3}, visible=False)
    refused(Conflict, Db(workflow()), levels={"bd": 3}, status="completed")
    refused(Conflict, Db(workflow()), levels={"bd": 3}, archived=True)
    starter = Db(workflow({"set_by": [{"initiator": True}]}))
    out = asyncio.run(case_priority.set_level(world(starter), ASHA, "MX-0001", body))
    assert out.priority == "high"
    with pytest.raises(UnprocessableContent):  # it has it already
        asyncio.run(case_priority.set_level(world(starter), ASHA, "MX-0001", body))


def test_a_release_that_got_stricter_meanwhile_decides_who_may_set_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case moves to a release with other `set_by` rules before its lock is held."""
    db = Db(workflow())
    ctx = world(db, levels={"bd": 2})
    stricter = workflow({**PRIORITY, "set_by": [{"department": "bd", "level": 3}]})

    async def moved(conn: Any, case_id: Any) -> None:
        db.case, db.workflow = replace(db.case, release_version=2), stricter

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return dict.fromkeys(versions, db.workflow)

    monkeypatch.setattr(tasks, "hold_unarchived", moved)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    body = case_priority.PriorityIn(level="high", reason="why")
    with pytest.raises(Forbidden):
        asyncio.run(case_priority.set_level(ctx, RAVI, "MX-0001", body))
    assert db.case.priority is None and db.events == []


def test_a_case_that_closes_after_the_first_look_isnt_changed(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read again once the lock a close takes is held, then the row's, in the archive's order."""
    db = Db(workflow())
    ctx = world(db, levels={"bd": 2})
    seen: list[str] = []
    held = tasks.hold_unarchived

    async def status_of(ctx: Any, case: Any) -> str:
        locked = any("zm_repair:" in q for q in db.asked)
        seen.append("locked" if locked else "free")
        return "closed" if locked else "open"

    async def hold(conn: Any, case_id: Any) -> None:
        assert any("zm_repair:" in q for q in db.asked)
        await held(conn, case_id)
        seen.append("held")

    monkeypatch.setattr(cases, "status_of", status_of)
    monkeypatch.setattr(tasks, "hold_unarchived", hold)
    body = case_priority.PriorityIn(level="high", reason="why")
    with pytest.raises(Conflict, match="already ended"):
        asyncio.run(case_priority.set_level(ctx, RAVI, "MX-0001", body))
    assert seen == ["free", "held", "locked"]
    assert db.case.priority is None and db.events == []


def test_changes_by_hand_stay_in_history_once_the_flow_has_no_priority(world: Any) -> None:
    db = Db(workflow(), MATCHES)
    body = case_priority.PriorityIn(level="normal", reason="Landlord agreed")
    asyncio.run(case_priority.set_level(world(db, levels={"bd": 2}), RAVI, "MX-0001", body))
    [told] = asyncio.run(case_priority.history(db, db.case, workflow(None)))  # type: ignore[arg-type]
    assert (told.old, told.new, told.by, told.reason) == ("urgent", "normal", RAVI, body.reason)


@pytest.mark.parametrize("body", [{"level": "asap", "reason": "x"}, {"level": "high"},
                                  {"level": "high", "reason": "  "}])  # fmt: skip
def test_it_takes_one_of_the_levels_and_a_reason(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        case_priority.PriorityIn.model_validate(body)

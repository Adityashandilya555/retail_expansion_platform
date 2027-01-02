"""Issue 220 without the stack: who may withdraw or hold a case, and what reaches the engine and
the database, against a fake database and a fake engine."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from zm_api import case_controls, cases, tasks
from zm_api.errors import Conflict, Forbidden, NotFound, UnprocessableContent
from zm_compiler import process_key, withdraw_message

from .conftest import lock_free

CASE = tasks.Case(
    id=uuid.uuid4(),
    code="MX-0001",
    flow="f",
    release_version=1,
    process_instance_id="pi-1",
    created_at=None,  # type: ignore[arg-type]
)
ASHA, RAVI = uuid.uuid4(), uuid.uuid4()
STOPPED = datetime(2027, 1, 1, 9, tzinfo=UTC)
"""When the engine was told that the case is on hold, by its history."""
CONTROLS = {
    "withdraw": {"who": [{"initiator": True}], "reason_required": True},
    "hold": {"who": [{"department": "bd", "level": 2}, {"role": "cfo"}]},
}


def workflow(controls: Any = CONTROLS) -> dict[str, Any]:
    return {"flows": [{"key": "f", "stages": [], **({"controls": controls} if controls else {})}]}


class Result:
    def __init__(self, row: Any) -> None:
        self.row = row

    def scalar_one(self) -> Any:
        return self.row

    def scalar_one_or_none(self) -> Any:
        return self.row

    def all(self) -> Any:
        return self.row


class FakeDb:
    def __init__(self, wf: dict[str, Any]) -> None:
        self.workflow = wf
        self.writes: list[dict[str, Any]] = []
        self.holds: list[Any] = []
        """The case's last control, for `pauses.holds`; none: held before 0029 recorded it."""
        self.log: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: dict[str, Any]) -> Result:
                sql = str(stmt)
                if "from operaton.act_hi_detail" in sql:
                    return Result(STOPPED)
                if "from app.releases" in sql:
                    return Result(db.workflow)
                if "from app.cases" in sql:
                    return Result(ASHA)  # the initiator
                if "update app.case_controls set dues" in sql:
                    db.log.append(("dues kept",))
                    db.holds = [
                        SimpleNamespace(**{**vars(db.holds[0]), "dues": json.loads(params["d"])})
                    ]
                    return Result(None)
                if "select action from app.case_controls" in sql:
                    return Result(db.writes[-1]["a"] if db.writes else None)
                if "from app.case_controls" in sql:
                    return Result(db.holds)
                if "insert into app.case_controls" in sql:
                    db.log.append(("recorded", params["a"]))
                    db.writes.append(params)
                    return Result(None)
                raise AssertionError(sql)

        yield Conn()

    begin = connect


class Engine:
    def __init__(
        self,
        *,
        ended: bool = False,
        correlates: bool = True,
        held: bool = False,
        status: str = "open",
    ) -> None:
        self.instances = (
            [] if ended else [{"id": "pi-2", "suspended": held}, {"id": "pi-1", "suspended": held}]
        )
        self.correlates = correlates
        self.status = status
        self.calls: list[tuple[Any, ...]] = []

        self.late: dict[str, Any] | None = None
        """An instance that appears after the first listing (a stage starting meanwhile)."""

    async def find_instances(self, query: dict) -> list[dict]:
        assert query == {"businessKey": "MX-0001"}
        found = [dict(i) for i in self.instances]
        if self.late is not None:
            self.instances.append(self.late)
            self.late = None
        return found

    async def history_variables(self, ids: list[str], names: list[str]) -> list[dict]:
        assert ids == ["pi-1"] and names == ["case_status"]
        return [{"processInstanceId": "pi-1", "name": "case_status", "value": self.status}]

    async def suspend(self, instance: str, suspended: bool) -> None:
        self.calls.append(("suspend", instance, suspended))
        for i in self.instances:
            if i["id"] == instance:
                i["suspended"] = suspended

    async def set_variables(self, instance: str, values: dict) -> None:
        self.calls.append(("vars", instance, values))

    async def correlate(self, message: str, instance: str, values: dict) -> bool:
        self.calls.append(("correlate", message, instance, values))
        return self.correlates


def world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    controls: Any = CONTROLS,
    levels: dict[str, int] | None = None,
    roles: frozenset[str] = frozenset(),
    visible: bool = True,
    engine: Engine | None = None,
) -> Any:
    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels=levels or {}, roles=roles)

    async def is_visible(*_: Any) -> bool:
        return visible

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases, "visible", is_visible)
    return SimpleNamespace(
        db=FakeDb(workflow(controls)),
        operaton=engine or Engine(),
        client=SimpleNamespace(slug="acme"),
    )


def test_may_admits_the_initiator_a_role_holder_and_a_level_or_above() -> None:
    wf = workflow()

    def may(kind: Any, user: uuid.UUID, levels: dict[str, int], roles: set[str]) -> bool:
        return case_controls.may(
            wf, "f", kind, user_id=user, initiator=ASHA, memberships=levels, roles=roles
        )

    assert may("withdraw", ASHA, {}, set())
    assert not may("withdraw", RAVI, {"bd": 9}, {"cfo"})
    assert may("hold", RAVI, {"bd": 2}, set())
    assert may("hold", RAVI, {}, {"cfo"})
    assert not may("hold", RAVI, {"bd": 1, "legal": 3}, set())
    assert not may("hold", ASHA, {}, set())  # the initiator isn't named for hold
    no = workflow(None)
    assert not case_controls.may(
        no, "f", "withdraw", user_id=ASHA, initiator=ASHA, memberships={}, roles=set()
    )


def test_the_initiator_withdraws_with_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    body = case_controls.WithdrawIn(reason="landlord backed out")
    out = asyncio.run(case_controls.withdraw(ctx, ASHA, "MX-0001", body))
    assert out.status == "withdrawn"
    correlate = [c for c in ctx.operaton.calls if c[0] == "correlate"]
    assert correlate == [
        (
            "correlate",
            withdraw_message(process_key("acme", "f")),
            "pi-1",
            {
                "withdraw_reason": "landlord backed out",
                "withdrawn_by": str(ASHA),
                "case_on_hold": False,
            },
        )
    ]
    assert ctx.db.writes == [
        {
            "c": CASE.id,
            "a": "withdraw",
            "r": "landlord backed out",
            "u": ASHA,
            "k": None,
            "b": "client",
            "s": None,
        }
    ]


def test_withdraw_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    other = world(monkeypatch)
    with pytest.raises(Forbidden):
        asyncio.run(case_controls.withdraw(other, RAVI, "MX-0001", case_controls.WithdrawIn()))
    no_reason = world(monkeypatch)
    with pytest.raises(UnprocessableContent):
        asyncio.run(case_controls.withdraw(no_reason, ASHA, "MX-0001", case_controls.WithdrawIn()))
    hidden = world(monkeypatch, visible=False)
    with pytest.raises(NotFound):
        asyncio.run(case_controls.withdraw(hidden, ASHA, "MX-0001", case_controls.WithdrawIn()))
    body = case_controls.WithdrawIn(reason="x")
    for engine in (Engine(ended=True), Engine(correlates=False)):
        ctx = world(monkeypatch, engine=engine)
        with pytest.raises(Conflict):
            asyncio.run(case_controls.withdraw(ctx, ASHA, "MX-0001", body))
        assert ctx.db.writes == []


def test_withdraw_resumes_a_held_case_first(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch, engine=Engine(held=True))
    asyncio.run(case_controls.withdraw(ctx, ASHA, "MX-0001", case_controls.WithdrawIn(reason="x")))
    kinds = [c[0] for c in ctx.operaton.calls]
    assert kinds == ["suspend", "suspend", "correlate"]


def test_hold_suspends_every_instance_and_resume_activates_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch, roles=frozenset({"cfo"}))
    out = asyncio.run(
        case_controls.hold(ctx, RAVI, "MX-0001", case_controls.HoldIn(reason="audit"))
    )
    assert out.status == "on_hold"
    assert ctx.operaton.calls == [
        ("vars", "pi-1", {"case_on_hold": True}),
        ("suspend", "pi-1", True),  # the main instance first
        ("suspend", "pi-2", True),
    ]
    with pytest.raises(Conflict):  # held now: a second hold is 409
        asyncio.run(case_controls.hold(ctx, RAVI, "MX-0001", case_controls.HoldIn()))
    with pytest.raises(Conflict):  # an open case has nothing to resume
        fresh = world(monkeypatch, roles=frozenset({"cfo"}))
        asyncio.run(case_controls.resume(fresh, RAVI, "MX-0001", case_controls.HoldIn()))

    held = world(monkeypatch, roles=frozenset({"cfo"}), engine=Engine(held=True))
    held.db.writes.append({"a": "hold"})
    with pytest.raises(Conflict):
        asyncio.run(case_controls.hold(held, RAVI, "MX-0001", case_controls.HoldIn()))
    out = asyncio.run(case_controls.resume(held, RAVI, "MX-0001", case_controls.HoldIn()))
    assert out.status == "open"
    assert held.operaton.calls == [
        ("vars", "pi-1", {"case_on_hold": False}),  # the flag first, as hold sets it first
        ("suspend", "pi-1", False),
        ("suspend", "pi-2", False),
    ]
    assert [w["a"] for w in ctx.db.writes + held.db.writes[1:]] == ["hold", "resume"]


def test_hold_by_someone_not_named_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch, levels={"bd": 1})
    with pytest.raises(Forbidden):
        asyncio.run(case_controls.hold(ctx, ASHA, "MX-0001", case_controls.HoldIn()))
    assert ctx.operaton.calls == []


def test_a_failing_suspend_puts_the_others_back(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = Engine()
    real = engine.suspend

    async def suspend(instance: str, suspended: bool) -> None:
        if instance == "pi-2" and suspended:
            raise RuntimeError("engine down")
        await real(instance, suspended)

    engine.suspend = suspend  # type: ignore[method-assign]
    ctx = world(monkeypatch, roles=frozenset({"cfo"}), engine=engine)
    with pytest.raises(RuntimeError):
        asyncio.run(case_controls.hold(ctx, RAVI, "MX-0001", case_controls.HoldIn()))
    assert engine.calls[-2:] == [
        ("suspend", "pi-1", False),
        ("vars", "pi-1", {"case_on_hold": False}),
    ]
    assert ctx.db.writes == []


def test_a_withdraw_that_fails_puts_a_held_case_back_on_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch, engine=Engine(held=True, correlates=False))
    body = case_controls.WithdrawIn(reason="x")
    with pytest.raises(Conflict):
        asyncio.run(case_controls.withdraw(ctx, ASHA, "MX-0001", body))
    assert [c[:3] for c in ctx.operaton.calls if c[0] == "suspend"] == [
        ("suspend", "pi-1", False),
        ("suspend", "pi-2", False),
        ("suspend", "pi-1", True),
        ("suspend", "pi-2", True),
    ]
    assert all(i["suspended"] for i in ctx.operaton.instances)
    assert ctx.db.writes == []


def test_hold_also_suspends_a_stage_that_started_meanwhile(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = Engine()
    engine.late = {"id": "pi-3", "suspended": False}
    ctx = world(monkeypatch, roles=frozenset({"cfo"}), engine=engine)
    asyncio.run(case_controls.hold(ctx, RAVI, "MX-0001", case_controls.HoldIn()))
    assert all(i["suspended"] for i in engine.instances) and len(engine.instances) == 3


def test_a_system_hold_needs_no_permission_and_records_no_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch, controls=None)
    out = asyncio.run(case_controls.hold_case(ctx, CASE, "rent changed", None))
    assert out.status == "on_hold"
    assert ctx.db.writes == [
        {
            "c": CASE.id,
            "a": "hold",
            "r": "rent changed",
            "u": None,
            "k": "pause",
            "b": "client",
            "s": None,
        }
    ]


def test_a_hold_cut_short_before_it_was_recorded_is_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 732: it read as on hold, and nothing found it again. Recorded, it is on hold, since
    the engine stopped it: else the time till then is lost."""
    ctx = world(monkeypatch, engine=Engine(held=True))
    asyncio.run(case_controls.hold_case(ctx, CASE, "audit", None))
    assert [(w["a"], w["s"]) for w in ctx.db.writes] == [("hold", STOPPED)]
    with pytest.raises(Conflict, match="already on hold"):
        asyncio.run(case_controls.hold_case(ctx, CASE, "audit", None))


def test_a_cut_hold_that_cant_be_recorded_either_stays_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 732: woken, its deadlines that passed meanwhile would act at once."""
    ctx = world(monkeypatch, engine=Engine(held=True))

    async def down(*_: Any) -> None:
        raise ConnectionError

    monkeypatch.setattr(case_controls, "_record", down)
    with pytest.raises(ConnectionError):
        asyncio.run(case_controls.hold_case(ctx, CASE, "audit", None))
    assert all(i["suspended"] for i in ctx.operaton.instances)


@pytest.mark.parametrize("act", ["hold_case", "resume_case"])
def test_a_case_that_runs_though_its_record_says_held_gets_its_resume_recorded(
    monkeypatch: pytest.MonkeyPatch, act: str
) -> None:
    """Issue 732: its hold was undone as it was being saved, or its resume died before the record.
    A new hold is then the first one again, and a resume has nothing to refuse."""
    ctx = world(monkeypatch)
    ctx.operaton.instances[0]["suspended"] = True  # a stage the cut left behind
    ctx.db.writes.append({"a": "hold"})
    asyncio.run(getattr(case_controls, act)(ctx, CASE, "x", None, owner=True))
    after = ["resume", "hold"] if act == "hold_case" else ["resume"]
    assert [w["a"] for w in ctx.db.writes[1:]] == after
    assert {i["suspended"] for i in ctx.operaton.instances} == {act == "hold_case"}


def test_a_hold_waits_for_a_resume_that_was_cut_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 732: the dates that hold kept would be lost under a new one."""
    ctx = world(monkeypatch)
    ctx.db.holds = [
        SimpleNamespace(
            code=CASE.code,
            id=1,
            action="hold",
            clock="pause",
            held=timedelta(days=1),
            moved=timedelta(),
            dues={},
        )
    ]
    with pytest.raises(Conflict, match="being resumed"):
        asyncio.run(case_controls.hold_case(ctx, CASE, None, None, owner=True))
    assert ctx.operaton.calls == [] and ctx.db.writes == []


def test_an_owners_hold_covers_a_cleanup_and_goes_on_top_of_a_hold_whose_clock_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 732."""
    ctx = world(monkeypatch, engine=Engine(status="closing"))
    asyncio.run(case_controls.hold_case(ctx, CASE, "Workspace paused", None, owner=True))
    assert (ctx.db.writes[-1]["b"], ctx.db.writes[-1]["k"]) == ("owner", "pause")

    held = world(monkeypatch, engine=Engine(held=True))
    held.db.writes.append({"a": "hold"})  # the fake has no stopped clock for it
    asyncio.run(case_controls.hold_case(held, CASE, "Workspace paused", None, owner=True))
    assert held.operaton.calls == []  # it stands still already
    assert [w["a"] for w in held.db.writes] == ["hold", "hold"]


def test_a_reason_is_at_most_1000_characters() -> None:
    with pytest.raises(ValidationError):
        case_controls.WithdrawIn(reason="x" * 1001)
    with pytest.raises(ValidationError):
        case_controls.HoldIn(reason="x" * 1001)
    assert case_controls.WithdrawIn(reason="x" * 1000).reason


def test_a_closing_case_cant_be_withdrawn_or_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 247: a withdraw would cancel the running cleanup, and a hold would strand it. #526:
    `closed`, with the cleanup still running, once a person closed it."""
    for status in ("closing:legal", "closing", "closed"):
        ctx = world(monkeypatch, engine=Engine(status=status))
        with pytest.raises(Conflict, match="cleanup"):
            asyncio.run(
                case_controls.withdraw(ctx, ASHA, "MX-0001", case_controls.WithdrawIn(reason="x"))
            )
        with pytest.raises(Conflict, match="cleanup"):
            asyncio.run(case_controls.hold_case(ctx, CASE, None, None))
        assert ctx.operaton.calls == [] and ctx.db.writes == []


# --- issue 405: the engine side, shared by production and the sandbox --------------------------


class Suspending:
    """An engine whose `suspend` fails on instance `fail_on`; a stage starts after the first
    listing, so hold lists again."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.fail_on, self.calls = fail_on, []  # type: ignore[var-annotated]
        self.listed = 0

    async def set_variables(self, instance_id, values):  # noqa: ANN001, ANN201
        self.calls.append(("vars", instance_id, dict(values)))

    async def suspend(self, instance_id, suspended):  # noqa: ANN001, ANN201
        if instance_id == self.fail_on:
            raise case_controls.ApiError("refused")
        self.calls.append(("suspend", instance_id, suspended))

    async def find_instances(self, query):  # noqa: ANN001, ANN201
        self.listed += 1
        late = {"id": "stage-2", "suspended": False}
        return [{"id": "main", "suspended": True}, {"id": "stage-1", "suspended": True}] + (
            [late] if self.listed == 1 else [{**late, "suspended": True}]
        )


def test_suspend_case_flags_and_suspends_every_instance_a_late_stage_too() -> None:
    engine = Suspending()
    instances = [{"id": "main", "suspended": False}, {"id": "stage-1", "suspended": False}]
    asyncio.run(case_controls.suspend_case(engine, "T-1", "main", instances))  # type: ignore[arg-type]
    assert engine.calls == [
        ("vars", "main", {"case_on_hold": True}),
        ("suspend", "main", True),
        ("suspend", "stage-1", True),
        ("suspend", "stage-2", True),
    ]


def test_suspend_case_puts_everything_back_when_one_instance_fails() -> None:
    engine = Suspending(fail_on="stage-2")
    instances = [{"id": "main", "suspended": False}, {"id": "stage-1", "suspended": False}]
    with pytest.raises(case_controls.ApiError):
        asyncio.run(case_controls.suspend_case(engine, "T-1", "main", instances))  # type: ignore[arg-type]
    assert engine.calls[-3:] == [
        ("suspend", "main", False),
        ("suspend", "stage-1", False),
        ("vars", "main", {"case_on_hold": False}),
    ]


def test_activate_case_clears_the_flag_first_and_sets_it_back_on_a_failure() -> None:
    engine = Suspending(fail_on="stage-1")
    instances = [{"id": "main", "suspended": True}, {"id": "stage-1", "suspended": True}]
    with pytest.raises(case_controls.ApiError):
        asyncio.run(case_controls.activate_case(engine, "main", instances))  # type: ignore[arg-type]
    assert engine.calls == [
        ("vars", "main", {"case_on_hold": False}),
        ("suspend", "main", False),
        ("suspend", "main", True),  # put back
        ("vars", "main", {"case_on_hold": True}),
    ]


def test_hold_case_and_the_sandbox_both_hold_through_suspend_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import inspect

    from zm_api import sandbox

    assert "case_controls.suspend_case(" in inspect.getsource(sandbox._Case.control)
    assert "suspend_case(" in inspect.getsource(case_controls.hold_case)
    assert "activate_case(" in inspect.getsource(case_controls.resume_case)
    assert case_controls.withdraw_values("r", "u") == {
        "withdraw_reason": "r",
        "withdrawn_by": "u",
        "case_on_hold": False,
    }


@pytest.fixture(autouse=True)
def unlocked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case's lock, on a fake database; no case is archived (#555)."""
    from zm_api import endings

    async def locked(_conn: Any, code: str) -> Any:
        return SimpleNamespace(code=code, archived_at=None)

    monkeypatch.setattr(endings, "locked", locked)
    lock_free(monkeypatch)

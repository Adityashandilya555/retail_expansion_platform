"""#394: `start_rules.offers`, the one evaluator behind the case page's offers and the start."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from zm_api import recheck
from zm_api.start_rules import CaseState, Offer, holds, offers
from zm_api.words import day_words, rule_words
from zm_schema.conditions import today_in

ME, OTHER = uuid4(), uuid4()
STAGE_RULE: dict[str, Any] = {
    "key": "legal_now",
    "label": "Start Legal now",
    "opens": {"stage": "legal"},
    "who": [{"department": "legal", "level": 2}],
    "while_pending": ["noc"],
}
STEP_RULE: dict[str, Any] = {
    "key": "visit",
    "label": "Second visit",
    "opens": {"step": "visit"},
    "who": [{"initiator": True}],
    "when": {"field": "amount", "op": "gt", "value": 100},
}


def workflow(*rules: dict[str, Any]) -> dict[str, Any]:
    return {
        "fields": {"amount": {"type": "number", "label": "Amount"}},
        "flows": [
            {
                "key": "launch",
                "stages": [{"key": "bd"}, {"key": "legal"}, {"key": "ops"}],
                "broadcasts": [
                    {"key": "visit", "stages": ["bd", "ops"], "step": {"id": "visit_step"}}
                ],
                "start_rules": list(rules),
            }
        ],
    }


def state(**change: Any) -> CaseState:
    base: dict[str, Any] = {
        "status": "open",
        "on_hold": False,
        "stages": {"bd": "open", "legal": "queued", "ops": "open"},
        "values": {"amount": 500},
        "open_steps": ["noc", "ops_task"],
    }
    return CaseState(**(base | change))


def offered(
    wf: dict[str, Any],
    case: CaseState,
    *,
    levels: dict[str, int] | None = None,
    admin: bool = False,
    initiator: Any = ME,
) -> list[Offer]:
    return offers(
        wf,
        "launch",
        case,
        user_id=ME,
        initiator=initiator,
        memberships=levels or {},
        roles=set(),
        admin=admin,
    )


def test_a_level_two_starts_a_held_up_stage_while_what_holds_it_is_pending() -> None:
    wf = workflow(STAGE_RULE)
    assert offered(wf, state(), levels={"legal": 2}) == [
        Offer("legal_now", "Start Legal now", "stage", ("legal",))
    ]
    assert offered(wf, state(), levels={"legal": 1}) == []  # below the level
    assert offered(wf, state(open_steps=["ops_task"]), levels={"legal": 2}) == []  # NOC done
    started = state(stages={"bd": "open", "legal": "open", "ops": "open"})
    assert offered(wf, started, levels={"legal": 2}) == []


def test_an_approval_chains_open_step_counts_as_its_task_pending() -> None:
    chain = state(open_steps=["noc__appr_legal_L2"])
    assert len(offered(workflow(STAGE_RULE), chain, levels={"legal": 2})) == 1


def test_client_admins_use_a_rule_unless_it_says_no() -> None:
    assert len(offered(workflow(STAGE_RULE), state(), admin=True)) == 1
    assert offered(workflow(STAGE_RULE | {"admins": False}), state(), admin=True) == []


@pytest.mark.parametrize(
    "case", [state(on_hold=True), state(status="closed"), state(values={"amount": 50})]
)
def test_nothing_is_offered_on_a_held_or_ended_case_or_when_the_condition_fails(
    case: CaseState,
) -> None:
    assert offered(workflow(STEP_RULE), case) == []


def test_a_step_opens_in_the_first_running_stage_or_in_each() -> None:
    assert offered(workflow(STEP_RULE), state()) == [
        Offer("visit", "Second visit", "step", ("bd",))
    ]
    each = workflow(STEP_RULE | {"where": "each"})
    assert offered(each, state())[0].stages == ("bd", "ops")
    assert offered(workflow(STEP_RULE), state(), initiator=OTHER) == []  # not the initiator


def test_a_step_already_open_as_often_as_the_rule_allows_isnt_offered() -> None:
    once = state(open_steps=["visit_step"])
    assert offered(workflow(STEP_RULE), once) == []
    assert len(offered(workflow(STEP_RULE | {"max_open": 2}), once)) == 1
    twice = state(open_steps=["visit_step", "visit_step"])
    assert offered(workflow(STEP_RULE | {"max_open": 2}), twice) == []


def test_a_step_with_none_of_its_stages_running_isnt_offered() -> None:
    idle = state(stages={"bd": "done", "legal": "open", "ops": "queued"})
    assert offered(workflow(STEP_RULE), idle) == []


# --- start: against a fake database and engine ------------------------------------------------

import asyncio  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from zm_api import cases, start_rules, tasks  # noqa: E402
from zm_api.errors import Conflict, Forbidden, NotFound  # noqa: E402
from zm_compiler import process_key, start_message  # noqa: E402
from zm_schema.semantics import broadcast_message  # noqa: E402

CASE = tasks.Case(
    id=uuid4(),
    code="MX-0001",
    flow="launch",
    release_version=1,
    process_instance_id="pi-1",
    created_at=None,  # type: ignore[arg-type]
)


class Db:
    def __init__(self, wf: dict[str, Any], admin: bool = False) -> None:
        self.workflow = wf
        self.admin = admin
        self.sql: list[str] = []
        self.writes: list[dict[str, Any]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
                sql = str(stmt)
                db.sql.append(sql)
                if "from app.cases c join app.releases" in sql:
                    return SimpleNamespace(one=lambda: (db.workflow, ME, db.admin))
                if "pg_advisory_xact_lock" in sql:
                    assert params == {"k": "MX-0001:" + db.rule}
                    return None
                if "insert into app.case_broadcasts" in sql:
                    db.writes.append(params)
                    return None
                raise AssertionError(sql)

        yield Conn()

    begin = connect
    rule = ""


class Engine:
    def __init__(self, takes: int = 1) -> None:
        self.takes = takes
        self.sent: list[str] = []

    async def correlate_all(self, message: str, key: str, values: dict) -> int:
        assert key == "MX-0001" and values == {}
        self.sent.append(message)
        return self.takes


def run(
    monkeypatch: pytest.MonkeyPatch,
    rule: dict[str, Any],
    *,
    case: CaseState | None = None,
    levels: dict[str, int] | None = None,
    engine: Engine | None = None,
    visible: bool = True,
    admin: bool = False,
) -> tuple[Any, Any]:
    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels=levels or {}, roles=frozenset())

    async def is_visible(*_: Any) -> bool:
        return visible

    async def case_state(*_: Any) -> CaseState:
        return case or state()

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases, "visible", is_visible)
    monkeypatch.setattr(start_rules, "case_state", case_state)
    db = Db(workflow(rule), admin=admin)
    db.rule = rule["key"]
    ctx = SimpleNamespace(db=db, operaton=engine or Engine(), client=SimpleNamespace(slug="acme"))
    return ctx, asyncio.run(start_rules.start(ctx, ME, "MX-0001", rule["key"]))  # type: ignore[arg-type]


def test_starting_a_stage_sends_its_message_under_a_lock_and_records_it(monkeypatch) -> None:
    ctx, out = run(monkeypatch, STAGE_RULE, levels={"legal": 2})
    assert out.model_dump() == {
        "rule": "legal_now",
        "label": "Start Legal now",
        "opens": "stage",
        "stages": ["legal"],
    }
    assert ctx.operaton.sent == [start_message(process_key("acme", "launch"), "legal")]
    assert any("pg_advisory_xact_lock" in s for s in ctx.db.sql)
    assert ctx.db.writes == [
        {"c": CASE.id, "b": "legal_now", "l": "Start Legal now", "s": "legal", "u": ME}
    ]


def test_starting_a_step_sends_its_broadcast_in_the_stage_it_opens_in(monkeypatch) -> None:
    ctx, out = run(monkeypatch, STEP_RULE | {"where": "each"})
    assert out.stages == ["bd", "ops"]
    assert ctx.operaton.sent == [broadcast_message("launch", "visit", s) for s in ("bd", "ops")]


def test_a_start_the_rule_doesnt_admit_or_cant_open_now_is_refused(monkeypatch) -> None:
    with pytest.raises(Forbidden):
        run(monkeypatch, STAGE_RULE, levels={"legal": 1})
    with pytest.raises(Conflict, match="already started"):
        started = state(stages={"bd": "open", "legal": "open", "ops": "open"})
        run(monkeypatch, STAGE_RULE, levels={"legal": 2}, case=started)
    with pytest.raises(Conflict, match="moved on meanwhile"):
        run(monkeypatch, STAGE_RULE, levels={"legal": 2}, engine=Engine(takes=0))
    with pytest.raises(NotFound):
        run(monkeypatch, STAGE_RULE, levels={"legal": 2}, visible=False)


def test_a_client_admin_outside_who_is_forbidden_when_the_rule_says_no_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 394: `admins: false` makes a client admin outside `who` a 403, not only "not
    offered"; with the default, the same admin may start it."""
    with pytest.raises(Forbidden):
        run(monkeypatch, STAGE_RULE | {"admins": False}, admin=True)
    _, out = run(monkeypatch, STAGE_RULE, admin=True)
    assert out.stages == ["legal"]


def test_two_starts_at_once_of_a_max_open_one_step_give_one_step_and_a_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 394: two starts run at once. The advisory lock holds the second until the first's
    transaction ends, and the case is read only once the lock is held, so the second sees the
    step the first opened and gets a 409: one step, one recorded opening."""
    opened: list[str] = []  # the step's open tasks on the case, as the engine has them
    reads: list[bool] = []  # whether each read of the case held the lock

    class Locking(Db):
        """Postgres's advisory transaction lock: held from the statement to the commit."""

        lock = asyncio.Lock()
        holder: object = None

        @asynccontextmanager
        async def begin(self) -> Any:
            mine = object()
            async with Db.connect(self) as conn:
                plain = conn.execute

                async def execute(stmt: Any, params: dict[str, Any]) -> Any:
                    if "pg_advisory_xact_lock" in str(stmt):
                        await self.lock.acquire()
                        self.holder = mine
                    return await plain(stmt, params)

                conn.execute = execute
                try:
                    yield conn
                finally:
                    if self.holder is mine:
                        self.holder = None
                        self.lock.release()

    class Opens(Engine):
        async def correlate_all(self, message: str, key: str, values: dict) -> int:
            await asyncio.sleep(0)  # the other start runs meanwhile
            opened.append("visit_step")
            return await super().correlate_all(message, key, values)

    async def case_state(*_: Any) -> CaseState:
        reads.append(db.holder is not None)
        await asyncio.sleep(0)
        return state(open_steps=["ops_task", *opened])

    async def both() -> list[Any]:
        Locking.lock = asyncio.Lock()
        go = [start_rules.start(ctx, ME, "MX-0001", "visit") for _ in range(2)]  # type: ignore[arg-type]
        return await asyncio.gather(*go, return_exceptions=True)

    ctx, _ = run(monkeypatch, STEP_RULE)  # patches the lookups; this start isn't counted
    db = Locking(workflow(STEP_RULE))
    db.rule = "visit"
    ctx.db, ctx.operaton = db, Opens()
    monkeypatch.setattr(start_rules, "case_state", case_state)
    first, second = asyncio.run(both())
    assert first.stages == ["bd"]
    assert isinstance(second, Conflict) and "already open" in str(second)
    assert opened == ["visit_step"] and len(db.writes) == 1
    assert reads == [True, True]  # each start read the case under the lock


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago"])
def test_a_rule_on_today_reads_the_clients_day(zone: str) -> None:
    """Issue 497: the two zones' dates always differ, so the server's own would be wrong in one.
    A moved case's changed rule is checked the same way (`recheck`)."""
    today = today_in(zone)
    wf = {
        "org": {"calendar": {"timezone": zone}},
        "fields": {"expiry": {"type": "date", "label": "Licence expiry"}},
    }
    rule = {"field": "expiry", "op": "on_or_before", "value": "today"}
    for away, want in ((0, True), (1, False)):
        values = {"expiry": (today + timedelta(days=away)).isoformat()}
        assert holds({"key": "r", "when": rule}, wf, values) is want
        facts = recheck.Facts(values, {"expiry": "date"}, {}, zone)
        assert facts.holds(rule) is want


def test_today_in_words() -> None:
    said = {"today": "today", "P30D": "today + 30 days", "-P1M": "today - 1 month",
            "P0D": "today", "2026-01-05": "2026-01-05"}  # fmt: skip
    assert {k: day_words(k) for k in said} == said
    fields = {"expiry": {"type": "date", "label": "Licence expiry"}, "note": {"type": "text"}}
    rule = {"field": "expiry", "op": "before", "value": "P1W"}
    assert rule_words(rule, fields) == "Licence expiry before today + 1 week"
    assert rule_words(rule, {}) == "expiry before today + 1 week"  # as the draft's diff asks
    assert rule_words({"field": "note", "op": "eq", "value": "P1W"}, fields) == "note is P1W"

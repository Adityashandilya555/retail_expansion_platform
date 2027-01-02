"""#232 without the stack: taking and releasing a step, asking a colleague, being away, leaving."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import delegation, handovers, reassign, releases, scope, tasks
from zm_api.errors import (
    Conflict,
    Forbidden,
    NotFound,
    Unauthorized,
    UnprocessableContent,
)
from zm_api.operaton import OperatonError

from .test_reassign_unit import finance

ASHA, BOB, CAT = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


# --- fakes ---------------------------------------------------------------------------------------


class Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def all(self) -> list[Any]:
        return self.rows

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    def scalar_one(self) -> Any:
        return self.rows[0]

    def __iter__(self) -> Any:
        return iter(self.rows)


class Conn:
    def __init__(self, db: "Db") -> None:
        self.db = db

    async def execute(self, sql: Any, params: Any = None) -> Result:
        text_ = str(sql)
        self.db.log.append((" ".join(text_.split()), params))
        return Result(next((r for k, r in self.db.answers.items() if k in text_), []))

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self


class Db:
    """Answers a statement by a fragment of its text, and keeps every one with its parameters."""

    def __init__(self, answers: dict[str, list[Any]] | None = None) -> None:
        # the case's lock is free, and nobody submitted anything (issue 506)
        self.answers = {"pg_try_advisory_lock": [True], **(answers or {})}
        self.log: list[tuple[str, Any]] = []

    def answer(self, fragment: str, rows: list[Any]) -> None:
        self.answers[fragment] = rows

    @asynccontextmanager
    async def connect(self) -> Any:
        yield Conn(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield Conn(self)

    def ran(self, fragment: str) -> list[Any]:
        return [p for s, p in self.log if fragment in s]


class Engine:
    """Records each call; `fail` names calls that raise, `links` are a task's identity links."""

    opened: dict[str, Any] = {}
    """The task `opens` shows: as it was looked at, unless a test changes it meanwhile."""

    def __init__(self, held: list[dict] | None = None, fail: dict[str, Exception] | None = None):
        self.calls: list[tuple] = []
        self.held = held or []
        self.fail = fail or {}
        self.links: list[dict] = [{"groupId": "finance__L1"}]
        self.local: dict[tuple[str, str], Any] = {}

    def _do(self, *call: Any) -> None:
        self.calls.append(call)
        if call[0] in self.fail:
            raise self.fail[call[0]]

    async def claim(self, task_id: str, user_id: str) -> None:
        self._do("claim", task_id, user_id)

    async def unclaim(self, task_id: str) -> None:
        self._do("unclaim", task_id)

    async def delegate(self, task_id: str, user_id: str) -> None:
        self._do("delegate", task_id, user_id)

    async def resolve(self, task_id: str) -> None:
        self._do("resolve", task_id)

    async def complete(self, task_id: str, values: Any) -> None:
        self._do("complete", task_id)

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        self._do("assignee", task_id, user_id)

    async def hand(self, task_id: str, user_id: str | None) -> None:
        # #553: a fresh hand-over; these tasks carry no owner, so it is the plain call
        if user_id is None:
            self._do("unclaim", task_id)
        else:
            self._do("assignee", task_id, user_id)

    async def set_owner(self, task_id: str, user_id: str) -> None:
        self._do("owner", task_id, user_id)

    async def get_task(self, task_id: str) -> dict:
        return next((t for t in self.held if t["id"] == task_id), self.opened)

    async def task_variable(self, task_id: str, name: str) -> Any:
        return self.local.get((task_id, name))

    async def set_task_local(self, task_id: str, values: dict[str, Any]) -> None:
        self.local |= {(task_id, k): v for k, v in values.items()}

    async def all_tasks(self, query: Any) -> list[dict]:
        return self.held

    async def identity_links(self, task_id: str) -> list[dict]:
        return self.links


def view(
    assignee: uuid.UUID | None = None,
    me: uuid.UUID = ASHA,
    key: str = "fin_check",
    levels: dict[str, int] | None = None,
    editable: bool = True,
    name: str | None = None,
    reason: str | None = None,
) -> Any:
    return SimpleNamespace(
        task={
            "id": "t1",
            "taskDefinitionKey": key,
            "assignee": str(assignee) if assignee else None,
        },
        item=SimpleNamespace(item_key=None, stage="pay"),
        case=SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend"),
        release=SimpleNamespace(
            workflow=approval_workflow(), forms={key: {"schema": {"properties": {"note": {}}}}}
        ),
        me=SimpleNamespace(id=me, levels=levels or {"finance": 1}, roles=frozenset()),
        editable=editable,
        read_only_reason=reason,
        assignee_name=name,
        form_key=key,
        form={"schema": {"properties": {"note": {}}}},
        hidden=frozenset(),
        offered=frozenset({("finance__L1", None)}),
    )


def approval_workflow() -> dict[str, Any]:
    doc = finance()
    tasks_ = doc["flows"][0]["stages"][0]["tasks"]
    tasks_.append(
        {
            "id": "fin_appr",
            "performer": {"department": "finance", "level": 1},
            "approval": {"chain": [{"approver": {"department": "finance", "level": 2}}]},
        }
    )
    tasks_.append(
        {"id": "fin_solo", "performer": {"department": "finance", "level": 1}, "delegable": False}
    )
    return doc


def ctx_of(db: Db, engine: Engine) -> Any:
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="x"))


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> dict[uuid.UUID, tasks.Person]:
    """Who `tasks.person` finds (anyone else is deactivated), and names for `names_of`."""
    found = {BOB: tasks.Person(BOB, {"finance": 1}), CAT: tasks.Person(CAT, {"finance": 2})}

    async def person(conn: Any, user_id: uuid.UUID) -> tasks.Person:
        if user_id not in found:
            raise Unauthorized()
        return found[user_id]

    async def names_of(conn: Any, ids: Any) -> dict[str, str]:
        known = {ASHA: "Asha", BOB: "Bob", CAT: "Cat"}
        return {str(i): known[i] for i in ids if i in known}

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "names_of", names_of)
    return found


def opens(monkeypatch: pytest.MonkeyPatch, shown: Any) -> None:
    async def open_task(ctx: Any, user_id: uuid.UUID, task_id: str) -> Any:
        return shown

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(Engine, "opened", shown.task)


def waiting(**changes: Any) -> Any:
    """A row of `pending`'s query, as SQLAlchemy gives it (`_mapping`)."""
    fields: dict[str, Any] = {
        "id": 7,
        "case_id": uuid.uuid4(),
        "task_def_key": "fin_check",
        "owner": ASHA,
        "delegate": BOB,
        "kind": "ask",
        "fields": None,
    } | changes
    return SimpleNamespace(**fields, _mapping=fields)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- take and release ----------------------------------------------------------------------------


def test_a_taken_step_reads_with_a_and_b_cannot_submit(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """AC3: the list names the holder; B's submit is 409 "With Asha" before anything else."""
    held = [
        {
            "id": "t1",
            "taskDefinitionKey": "fin_check",
            "processInstanceId": "p1",
            "assignee": str(ASHA),
            "created": "2026-12-01T09:00:00.000+0000",
        },
        {
            "id": "t2",
            "taskDefinitionKey": "fin_check",
            "processInstanceId": "p1",
            "created": "2026-12-01T09:00:00.000+0000",
        },
    ]
    case = SimpleNamespace(
        id=uuid.uuid4(), code="SP-0001", flow="spend", release_version=1, archived_at=None
    )

    async def instances(ids: Any) -> list[dict]:
        return [{"id": "p1", "businessKey": "SP-0001"}]

    async def cases_by_code(conn: Any, codes: Any) -> dict:
        return {"SP-0001": case}

    async def workflows(conn: Any, versions: Any) -> dict:
        return {1: finance()}

    monkeypatch.setattr(tasks, "_cases_by_code", cases_by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    ctx: Any = SimpleNamespace(db=Db(), operaton=SimpleNamespace(process_instances=instances))
    found = run(tasks._items(ctx, held, None))
    assert [(i.assignee_name, i.stage) for i, _, _ in found] == [("Asha", "pay"), (None, "pay")]

    async def no_prior(*_: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "_submission", no_prior)
    opens(monkeypatch, view(assignee=ASHA, me=BOB, editable=False, name="Asha"))
    with pytest.raises(Conflict, match="With Asha") as refused:
        run(tasks.submit(ctx, BOB, "t1", {}, idempotency_key="k"))
    assert refused.value.status == 409
    # the holder passes the guard, so does anyone when nobody holds it
    shown = view(assignee=ASHA, me=ASHA, name="Asha")
    tasks.refuse_if_with_another(shown, ASHA)
    tasks.refuse_if_with_another(view(), BOB)
    with pytest.raises(Conflict, match="With Unknown person"):
        tasks.refuse_if_with_another(view(assignee=ASHA), BOB)


def test_claim_takes_an_unassigned_step_and_records_it(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    opens(monkeypatch, view())
    done = run(delegation.claim(ctx_of(db, engine), ASHA, "t1"))
    assert engine.calls == [("claim", "t1", str(ASHA))]
    assert (done.assignee, done.assignee_name) == (str(ASHA), "Asha")
    row = db.ran("insert into app.task_reassignments")[0]
    assert row["k"] == "claim" and row["to"] == ASHA and row["by"] == ASHA


def test_taking_and_asking_read_nothing_from_the_pool_once_done(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """#749: a full pool then would say "Busy, try again" about a step that did change hands."""
    engine, name = Engine(), delegation._name

    async def reading(ctx: Any, user_id: uuid.UUID) -> str:
        if engine.calls:
            raise PoolTimeout("QueuePool limit of size 5")
        return await name(ctx, user_id)

    monkeypatch.setattr(delegation, "_name", reading)
    ctx = ctx_of(Db(), engine)
    opens(monkeypatch, view())
    assert run(delegation.claim(ctx, ASHA, "t1")).assignee_name == "Asha"
    opens(monkeypatch, view(assignee=ASHA))
    assert run(delegation.delegate(ctx, ASHA, "t1", BOB)).assignee_name == "Bob"


def test_claim_is_409_with_another_403_when_unable_and_a_no_op_for_the_holder(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    opens(monkeypatch, view(assignee=BOB, name="Bob"))
    with pytest.raises(Conflict, match="With Bob"):
        run(delegation.claim(ctx, ASHA, "t1"))
    opens(monkeypatch, view(editable=False))
    with pytest.raises(Forbidden):
        run(delegation.claim(ctx, ASHA, "t1"))
    opens(monkeypatch, view(assignee=ASHA, name="Asha"))
    assert run(delegation.claim(ctx, ASHA, "t1")).assignee == str(ASHA)
    assert engine.calls == [] and db.log == []


def test_a_barred_approver_cannot_claim_the_step(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """#217: read-only for them, with the separation-of-duties message; the engine is not called."""
    engine = Engine()
    opens(monkeypatch, view(editable=False, reason=tasks.SELF_APPROVAL))
    with pytest.raises(Forbidden, match="someone else must approve"):
        run(delegation.claim(ctx_of(Db(), engine), ASHA, "t1"))
    assert engine.calls == []


def test_a_claim_of_a_step_handed_over_meanwhile_is_409(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """Issue 506: Bob had the step open when an escalation took it from his group. His claim waits
    for the hand-over's lock, then finds it offered to others."""
    db, engine = Db(), Engine()
    engine.links = [{"groupId": "role__cfo"}]
    opens(monkeypatch, view(me=BOB))
    with pytest.raises(Conflict, match="changed hands"):
        run(delegation.claim(ctx_of(db, engine), BOB, "t1"))
    assert engine.calls == [] and db.ran("pg_try_advisory_lock") and not db.ran("insert into")


def test_a_claim_lost_to_someone_else_is_409(monkeypatch: pytest.MonkeyPatch, people: dict) -> None:
    taken = OperatonError("claim", 400, "TaskAlreadyClaimedException")
    engine = Engine(fail={"claim": taken})
    opens(monkeypatch, view())
    with pytest.raises(Conflict, match="Someone else"):
        run(delegation.claim(ctx_of(Db(), engine), ASHA, "t1"))
    other = Engine(fail={"claim": OperatonError("claim", 500, None)})
    with pytest.raises(OperatonError):
        run(delegation.claim(ctx_of(Db(), other), ASHA, "t1"))


def test_two_claims_at_once_lose_with_409_not_a_server_error(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """#553: the loser of a simultaneous claim gets Operaton's optimistic lock, not its "already
    claimed": it is the same answer to the person."""
    locked = OperatonError("claim", 500, "OptimisticLockingException")
    opens(monkeypatch, view())
    with pytest.raises(Conflict, match="Someone else has taken this step"):
        run(delegation.claim(ctx_of(Db(), Engine(fail={"claim": locked})), ASHA, "t1"))
    by_code = OperatonError("claim", 500, "RestException")
    by_code.upstream_code = 1  # OPTIMISTIC_LOCKING, as a RestException carries it
    with pytest.raises(Conflict):
        run(delegation.claim(ctx_of(Db(), Engine(fail={"claim": by_code})), ASHA, "t1"))


def test_asking_after_an_earlier_askers_release_makes_me_the_owner(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """#553: Asha asked and released; Cat (here ASHA's id holds it) asks again. The engine still
    names the old owner, so the owner is set first and the answer comes back to the asker."""
    shown = view(assignee=ASHA)
    shown.task["owner"] = str(CAT)
    shown.task["delegationState"] = "RESOLVED"
    db, engine = Db(), Engine()
    opens(monkeypatch, shown)
    run(delegation.delegate(ctx_of(db, engine), ASHA, "t1", BOB))
    assert engine.calls == [("owner", "t1", str(ASHA)), ("delegate", "t1", str(BOB))]


def test_releasing_withdraws_an_open_question_and_tells_the_colleague(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """#553: a supervisor releases a step while Bob is asked about it: the question ends (its
    answers stay in the row), Bob is told, and anyone may take and ask again."""
    db = Db()
    db.answer(
        "update app.task_delegations set resolved_at",
        [SimpleNamespace(operaton_task_id="t1", task_def_key="k", delegate=BOB, kind="ask")],
    )
    shown = view(assignee=BOB, me=CAT, levels={"finance": 3})
    shown.task |= {"owner": str(ASHA), "delegationState": "PENDING"}  # Asha asked him
    opens(monkeypatch, shown)
    run(delegation.unclaim(ctx_of(db, Engine()), CAT, "t1"))
    ended = db.ran("update app.task_delegations set resolved_at")
    assert ended == [{"ids": ["t1"]}]
    told = db.ran("insert into app.events")
    assert [e["kind"] for e in told] == [reassign.HELP_CANCELLED, "step_released"]
    assert told[0]["payload"] == {"user": str(BOB)} and told[0]["actor"] == CAT
    # issue 500: the step was Asha's, who asked, so she is the one who lost it
    assert told[1]["payload"] == {"user": str(ASHA), "to": None} and told[1]["actor"] == CAT
    assert db.ran("insert into app.task_reassignments")[0]["fr"] == ASHA


def test_an_away_cover_or_the_colleague_themselves_is_not_told(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db = Db()
    db.answer(
        "update app.task_delegations set resolved_at",
        [
            SimpleNamespace(operaton_task_id="t1", task_def_key="k", delegate=BOB, kind="away"),
            SimpleNamespace(operaton_task_id="t1", task_def_key="k", delegate=CAT, kind="ask"),
        ],
    )
    opens(monkeypatch, view(assignee=CAT, me=CAT, levels={"finance": 3}))
    run(delegation.unclaim(ctx_of(db, Engine()), CAT, "t1"))
    # her own release: the event is recorded, and the worker never tells whoever did it
    (event,) = db.ran("insert into app.events")
    assert (event["kind"], event["actor"], event["payload"]["user"]) == (
        "step_released",
        CAT,
        str(CAT),
    )


def test_a_claim_ends_no_question(monkeypatch: pytest.MonkeyPatch, people: dict) -> None:
    db = Db()
    opens(monkeypatch, view())
    run(delegation.claim(ctx_of(db, Engine()), ASHA, "t1"))
    assert db.ran("update app.task_delegations") == []
    (event,) = db.ran("insert into app.events")  # issue 500: nobody held it, so nobody lost it
    assert event["kind"] == "step_taken"
    assert event["payload"] == {"user": None, "to": str(ASHA)}


def test_unclaim_gives_the_step_back_to_its_group(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    opens(monkeypatch, view(assignee=ASHA))
    done = run(delegation.unclaim(ctx_of(db, engine), ASHA, "t1"))
    assert engine.calls == [("unclaim", "t1")] and done.assignee is None
    row = db.ran("insert into app.task_reassignments")[0]
    assert row["k"] == "unclaim" and row["fr"] == ASHA and row["g"] == "finance__L1"


def test_unclaim_by_a_supervisor_but_not_by_anyone_else(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    opens(monkeypatch, view(assignee=BOB, me=ASHA, levels={"finance": 3}))
    run(delegation.unclaim(ctx, ASHA, "t1"))  # level 3 is above a level-1 step
    assert engine.calls == [("unclaim", "t1")]
    opens(monkeypatch, view(assignee=BOB, me=ASHA, levels={"finance": 1}))
    with pytest.raises(Forbidden):
        run(delegation.unclaim(ctx, ASHA, "t1"))
    opens(monkeypatch, view())
    with pytest.raises(Conflict, match="Nobody"):
        run(delegation.unclaim(ctx, ASHA, "t1"))


# --- ask a colleague -----------------------------------------------------------------------------


def test_delegate_submit_resolves_and_owner_submit_completes(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """AC4: Asha asks Bob; Bob's answers wait with the delegation and the task goes back; Asha's
    submit is then the normal one (nothing about the delegation stops it)."""
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    opens(monkeypatch, view(assignee=ASHA, name="Asha"))
    asked = run(delegation.delegate(ctx, ASHA, "t1", BOB, " please check "))
    assert engine.calls == [("delegate", "t1", str(BOB))]
    assert (asked.assignee, asked.assignee_name) == (str(BOB), "Bob")
    row = db.ran("insert into app.task_delegations")[0]
    assert (row["o"], row["d"], row["kind"], row["r"]) == (ASHA, BOB, "ask", "please check")
    (event,) = db.ran("insert into app.events")  # issue 500: one notice, not task_assigned too
    assert (event["kind"], event["payload"]) == ("help_asked", {"user": str(BOB)})

    db.answer("insert into app.step_drafts", [SimpleNamespace(version=1)])

    # while it is with Bob, Asha is refused and Bob's submit is the delegate's
    pending = waiting()
    db.answer("resolved_at is null order by id", [pending])
    with pytest.raises(Conflict, match="With Bob"):
        tasks.refuse_if_with_another(view(assignee=BOB, me=ASHA, name="Bob"), ASHA)
    stored: list[Any] = []

    async def check(ctx_: Any, v: Any, uid: Any, values: Any, *_: Any, only: Any = None) -> tuple:
        stored.append(values)
        return {**values, "total": 3}, None, None, []

    monkeypatch.setattr(tasks, "check", check)
    opens(monkeypatch, view(assignee=BOB, me=BOB, name="Bob"))
    done = run(delegation.submit_as_delegate(ctx, BOB, "t1", {"note": "ok"}, key="k1"))
    assert done == delegation.Resolved("t1")
    assert engine.calls[-1] == ("resolve", "t1") and ("complete", "t1") not in engine.calls
    assert db.ran("update app.task_delegations set values")[0] == {
        "v": {"note": "ok"},  # what is Bob's: a computed value is the API's, again on the submit
        "key": "k1",
        "id": 7,
    }
    assert db.ran("set resolved_at = now()") == [{"id": 7}]
    (draft,) = db.ran("insert into app.step_drafts")  # issue 478: the next holder has it too
    assert draft["v"]["note"] == "ok" and draft["s"]["note"]["by"] == str(BOB)
    assert not db.ran("insert into app.case_values")  # nothing is booked
    told = db.ran("insert into app.events")[-1]  # issue 500: Asha hears that Bob answered
    assert (told["kind"], told["actor"], told["payload"], told["dedupe"]) == (
        "help_answered",
        BOB,
        {"user": str(ASHA)},
        "help_answered:7",
    )
    # the task is Asha's again: her submit meets no refusal
    tasks.refuse_if_with_another(view(assignee=ASHA, me=ASHA, name="Asha"), ASHA)


@pytest.mark.parametrize("sent", ["new", "again"])
def test_an_answer_leaves_a_long_line_before_its_page_sends_it_again(
    monkeypatch: pytest.MonkeyPatch, people: dict, sent: str
) -> None:
    """Issue 747: as any submit, or each time it is sent again one more waits in line."""
    db, engine = Db(), Engine()
    db.answer(
        "resolved_at is null order by id", [waiting(answer_key="k1" if sent == "again" else None)]
    )

    async def check(*_: Any, **__: Any) -> tuple:
        return {"note": "ok"}, None, None, []

    monkeypatch.setattr(tasks, "check", check)
    opens(monkeypatch, view(assignee=BOB, me=BOB))
    monkeypatch.setattr(reassign, "SUBMIT_IN_LINE", 0.05)

    async def submit() -> None:
        ctx = ctx_of(db, engine)
        for _ in range(reassign.AT_ONCE):
            await reassign._line(ctx.db).acquire()
        answer = delegation.submit_as_delegate(ctx, BOB, "t1", {"note": "ok"}, key="k1")
        await asyncio.wait_for(answer, 2)

    with pytest.raises(PoolTimeout):  # 503: the page sends it again with its key
        run(submit())
    assert engine.calls == [] and not db.ran("update app.task_delegations set values")


def test_an_answer_sent_again_has_one_wait_in_line_not_two(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """Issue 747: to see what became of the first, and then for its own."""
    db, engine, waits = Db(), Engine(), []
    db.answer("resolved_at is null order by id", [waiting(answer_key="k1")])
    db.answer("insert into app.step_drafts", [SimpleNamespace(version=1)])
    moving = reassign.moving

    def counted(ctx: Any, case_id: Any, in_line: float) -> Any:
        waits.append(in_line)
        return moving(ctx, case_id, in_line=in_line)

    async def check(*_: Any, **__: Any) -> tuple:
        await asyncio.sleep(0.05)
        return {"note": "ok"}, None, None, []

    monkeypatch.setattr(reassign, "moving", counted)
    monkeypatch.setattr(tasks, "check", check)
    opens(monkeypatch, view(assignee=BOB, me=BOB))
    run(delegation.submit_as_delegate(ctx_of(db, engine), BOB, "t1", {"note": "ok"}, key="k1"))
    first, second = waits
    assert second <= first - 0.05 < reassign.SUBMIT_IN_LINE


def test_a_submit_that_is_not_a_delegates_is_left_to_the_normal_one(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    opens(monkeypatch, view(assignee=ASHA))
    assert run(delegation.submit_as_delegate(ctx, ASHA, "t1", {})) is None  # nothing pending
    pending = waiting(id=1)
    db.answer("resolved_at is null order by id", [pending])
    assert run(delegation.submit_as_delegate(ctx, ASHA, "t1", {})) is None  # the owner's own
    assert engine.calls == []


def test_an_away_covers_submit_completes_the_step_as_a_normal_submit(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """The cover is doing the step, not answering the absent owner: the engine's `resolve` is not
    called, the normal submit (None) books the values, and only after it the row is closed."""
    db, engine = Db(), Engine()
    db.answer("resolved_at is null order by id", [waiting(kind="away")])
    opens(monkeypatch, view(assignee=BOB, me=BOB))
    assert run(delegation.submit_as_delegate(ctx_of(db, engine), BOB, "t1", {})) is None
    assert not db.ran("set resolved_at = now()")
    run(delegation.covered(ctx_of(db, engine), BOB, "t1"))
    assert db.ran("set resolved_at = now()") == [{"t": "t1", "me": BOB}]
    assert engine.calls == []
    assert not db.ran("update app.task_delegations set values")


def test_a_failed_resolve_keeps_the_answers_to_send_again(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    pending = waiting()
    db = Db()
    db.answer("resolved_at is null order by id", [pending])
    db.answer("insert into app.step_drafts", [SimpleNamespace(version=1)])
    engine = Engine(fail={"resolve": OperatonError("resolve", 500, None)})

    async def check(*_: Any, **__: Any) -> tuple:
        return {"note": "ok"}, None, None, []

    monkeypatch.setattr(tasks, "check", check)
    opens(monkeypatch, view(assignee=BOB, me=BOB))
    with pytest.raises(OperatonError):
        run(delegation.submit_as_delegate(ctx_of(db, engine), BOB, "t1", {}))
    assert db.ran("update app.task_delegations set values")
    assert not db.ran("set resolved_at = now()")


def test_an_l2_approval_cannot_go_to_l1(monkeypatch: pytest.MonkeyPatch, people: dict) -> None:
    """AC5: the approval step needs someone who could approve it (level 2 in finance)."""
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    key = "fin_appr__appr_finance_L2"
    opens(monkeypatch, view(assignee=ASHA, key=key))
    with pytest.raises(UnprocessableContent) as refused:
        run(delegation.delegate(ctx, ASHA, "t1", BOB))  # Bob is level 1
    assert refused.value.status == 422 and refused.value.errors[0].path == "/to"
    assert engine.calls == [] and not db.ran("insert into app.task_delegations")
    run(delegation.delegate(ctx, ASHA, "t1", CAT))  # Cat is level 2
    assert engine.calls == [("delegate", "t1", str(CAT))]


def test_not_delegable_is_422(monkeypatch: pytest.MonkeyPatch, people: dict) -> None:
    db, engine = Db(), Engine()
    opens(monkeypatch, view(assignee=ASHA, key="fin_solo"))
    with pytest.raises(UnprocessableContent, match="can't be delegated"):
        run(delegation.delegate(ctx_of(db, engine), ASHA, "t1", BOB))
    assert engine.calls == []


def test_delegating_needs_the_holder_and_no_chains(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    db, engine = Db(), Engine()
    ctx = ctx_of(db, engine)
    opens(monkeypatch, view())
    with pytest.raises(Conflict, match="Take this step"):
        run(delegation.delegate(ctx, ASHA, "t1", BOB))
    opens(monkeypatch, view(assignee=BOB))
    with pytest.raises(Forbidden):
        run(delegation.delegate(ctx, ASHA, "t1", CAT))
    opens(monkeypatch, view(assignee=ASHA))
    for to in (ASHA, uuid.uuid4()):  # myself, or someone who isn't active here
        with pytest.raises(UnprocessableContent):
            run(delegation.delegate(ctx, ASHA, "t1", to))
    pending = waiting()
    db.answer("resolved_at is null order by id", [pending])
    with pytest.raises(Conflict, match="With Bob"):  # a delegate asking a third person: 409
        run(delegation.delegate(ctx, ASHA, "t1", CAT))
    assert engine.calls == []


def test_a_row_that_cannot_be_written_takes_the_task_back(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    async def down(*_: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(delegation, "_insert", down)
    engine = Engine()
    opens(monkeypatch, view(assignee=ASHA))
    with pytest.raises(RuntimeError):
        run(delegation.delegate(ctx_of(Db(), engine), ASHA, "t1", BOB))
    assert engine.calls == [("delegate", "t1", str(BOB)), ("resolve", "t1")]
    stuck = Engine(fail={"resolve": RuntimeError("engine down")})  # the undo failing is logged
    with pytest.raises(RuntimeError, match="db down"):
        run(delegation.delegate(ctx_of(Db(), stuck), ASHA, "t1", BOB))


def test_the_task_shows_its_delegation_to_the_two_people_in_it() -> None:
    when = datetime(2026, 12, 5, tzinfo=UTC)
    row = SimpleNamespace(
        owner=ASHA,
        delegate=BOB,
        values={"note": "ok"},
        resolved_at=when,
        name="Bob",
        fields=["note"],
        kind="away",
    )
    db = Db({"from app.task_delegations d": [row]})
    ctx = ctx_of(db, Engine())
    found = run(delegation.for_task(ctx, ASHA, "t1"))
    assert found == delegation.Delegation("Bob", {"note": "ok"}, when, ["note"], "away")
    assert run(delegation.for_task(ctx, BOB, "t1")) == found
    assert run(delegation.for_task(ctx, CAT, "t1")) is None  # anyone else
    assert run(delegation.for_task(ctx_of(Db(), Engine()), ASHA, "t1")) is None
    row.name = None
    assert run(delegation.for_task(ctx, ASHA, "t1")).by_name == tasks.UNKNOWN_PERSON  # type: ignore[union-attr]


# --- away ----------------------------------------------------------------------------------------

TODAY = date(2026, 12, 5)
HERE = {
    "select 1 from app.users": [1],
    "select is_client_admin": [False],  # the caller is active, and no client admin
    "for share": [SimpleNamespace(id=i) for i in (ASHA, BOB, CAT)],
}


def test_an_away_window_is_for_the_person_or_a_client_admin(people: dict) -> None:
    db = Db(HERE)
    ctx = ctx_of(db, Engine())
    window = (TODAY, TODAY + timedelta(days=5), CAT)
    put = run(delegation.put_away(ctx, ASHA, ASHA, *window))  # myself
    assert (put.cover, put.cover_name) == (CAT, "Cat")
    assert db.ran("delete from app.away") == [{"id": ASHA}]  # one window at a time
    assert db.ran("insert into app.away")[0]["by"] == ASHA
    with pytest.raises(Forbidden):  # someone else's, and not an admin
        run(delegation.put_away(ctx, BOB, ASHA, *window))
    db.answer("select is_client_admin", [True])
    run(delegation.put_away(ctx, BOB, ASHA, *window))  # a client admin
    db.answer("select 1 from app.users", [])
    with pytest.raises(NotFound):
        run(delegation.put_away(ctx, BOB, ASHA, *window))


def test_an_away_window_must_make_sense(people: dict) -> None:
    ctx = ctx_of(Db(HERE), Engine())
    for args, path in (
        ((TODAY, TODAY - timedelta(days=1), CAT), "/ends_on"),
        ((TODAY, TODAY + timedelta(days=90), CAT), "/ends_on"),  # 91 days (issue 674)
        ((TODAY, TODAY, ASHA), "/cover"),  # covering myself
        ((TODAY, TODAY, uuid.uuid4()), "/cover"),  # not active here
    ):
        with pytest.raises(UnprocessableContent) as refused:
            run(delegation.put_away(ctx, ASHA, ASHA, *args))
        assert refused.value.errors[0].path == path


def test_a_window_lasts_at_most_90_days(people: dict) -> None:
    db = Db(HERE)
    run(delegation.put_away(ctx_of(db, Engine()), ASHA, ASHA, TODAY, TODAY + timedelta(89), CAT))
    assert len(db.ran("insert into app.away")) == 1


def test_only_an_active_caller_reads_sets_or_removes_a_window(people: dict) -> None:
    """Issue 674: 401 as anywhere else, for their own window and, once an admin, for another's."""
    db = Db({**HERE, "select is_client_admin": []})
    ctx = ctx_of(db, Engine())
    for person in (ASHA, BOB):
        for change in (
            delegation.get_away(ctx, ASHA, person),
            delegation.put_away(ctx, ASHA, person, TODAY, TODAY, CAT),
            delegation.delete_away(ctx, ASHA, person),
        ):
            with pytest.raises(Unauthorized):
                run(change)
    assert not any("app.away" in sql for sql, _ in db.log)
    ((sql, _), *_) = db.log
    assert "status = 'active' and not is_system" in sql


def test_a_window_needs_an_active_person(people: dict) -> None:
    active = [SimpleNamespace(id=i) for i in (BOB, CAT)]
    db = Db({**HERE, "select is_client_admin": [True], "for share": active})
    with pytest.raises(Conflict, match="They aren't active"):
        run(delegation.put_away(ctx_of(db, Engine()), BOB, ASHA, TODAY, TODAY, CAT))
    assert db.ran("insert into app.away") == []


def test_the_sweep_asks_for_active_people_only() -> None:
    """Issue 674: a window hands nothing over, and keeps nothing, without both of them."""
    db = Db()
    assert run(delegation.sweep_away(ctx_of(db, Engine()))) == {}
    windows, over = (sql for sql, _ in db.log if "app.away" in sql)
    for sql in (windows, over):
        assert "p.id = a.user_id and p.status = 'active'" in sql
        assert "c.id = a.cover and c.status = 'active'" in sql


def test_an_away_window_is_read_and_removed(people: dict) -> None:
    row = SimpleNamespace(starts_on=TODAY, ends_on=TODAY, cover=CAT, name="Cat")
    db = Db({**HERE, "from app.away a": [row]})
    ctx = ctx_of(db, Engine())
    assert run(delegation.get_away(ctx, ASHA, ASHA)) == delegation.Away(
        ASHA, TODAY, TODAY, CAT, "Cat"
    )
    run(delegation.delete_away(ctx, ASHA, ASHA))
    assert db.ran("delete from app.away") == [{"id": ASHA}]
    assert run(delegation.get_away(ctx_of(Db(HERE), Engine()), ASHA, ASHA)) is None


def task_row(task_id: str) -> dict[str, Any]:
    return {
        "id": task_id,
        "taskDefinitionKey": "fin_check",
        "assignee": str(ASHA),
        "processDefinitionId": "p1",
    }


BARRED: set[uuid.UUID] = set()
"""Who `sweep_world`'s steps bar (separation of duties, #217)."""


def sweep_world(monkeypatch: pytest.MonkeyPatch, db: Db, engine: Engine, ids: list[str]) -> Any:
    case = SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend")

    async def items(ctx: Any, found: list, flow: Any) -> list:
        return [(SimpleNamespace(id=t["id"]), case, None) for t in found]

    async def release_for_task(ctx: Any, definition: str) -> Any:
        return SimpleNamespace(workflow=approval_workflow())

    async def barred(*_: Any) -> set[uuid.UUID]:
        return set(BARRED)

    monkeypatch.setattr(tasks, "_items", items)
    monkeypatch.setattr(delegation.releases, "release_for_task", release_for_task)
    monkeypatch.setattr(tasks, "_barred", barred)
    BARRED.clear()
    engine.held = [task_row(i) for i in ids]
    return ctx_of(db, engine)


def test_away_sweep_delegates_then_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6: in the window, Asha's tasks without a delegation go to Cat (`away`); after it, the
    pending away delegation is resolved back."""
    window = SimpleNamespace(user_id=ASHA, cover=CAT, by_user=ASHA)
    db = Db({"select a.user_id, a.cover, a.by_user": [window]})
    engine = Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1", "t2"])
    # t2 was delegated before (asked, or resolved by the cover): left alone
    seen = {"t1": [], "t2": [1]}

    class Seen(Conn):
        async def execute(self, sql: Any, params: Any = None) -> Result:
            if "select 1 from app.task_delegations" in str(sql):
                return Result(seen[params["t"]])
            return await super().execute(sql, params)

    db.connect = lambda: _conn(Seen(db))  # type: ignore[method-assign]
    out = run(delegation.sweep_away(ctx))
    assert out == {"delegated": 1}
    assert engine.calls == [("delegate", "t1", str(CAT))]
    row = db.ran("insert into app.task_delegations")[0]
    assert (row["o"], row["d"], row["kind"], row["t"]) == (ASHA, CAT, "away", "t1")

    # the window is over: the away delegation still pending goes back
    db2 = Db({"d.kind = 'away'": [away_row(5, "t1")], **still_open(5)})
    engine2 = Engine([covered("t1")])
    out = run(delegation.sweep_away(ctx_of(db2, engine2)))
    assert out == {"returned": 1} and engine2.calls == [("resolve", "t1")]
    assert db2.ran("set resolved_at = now()") == [{"id": 5}]


def test_the_sweep_leaves_a_step_with_its_holder_when_the_cover_is_barred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#217: a cover who submitted what the step approves can't be handed it."""
    window = SimpleNamespace(user_id=ASHA, cover=CAT, by_user=ASHA)
    db = Db({"select a.user_id, a.cover, a.by_user": [window]})
    engine = Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1"])
    BARRED.add(CAT)

    class NoneSeen(Conn):
        async def execute(self, sql: Any, params: Any = None) -> Result:
            if "select 1 from app.task_delegations" in str(sql):
                return Result([])
            return await super().execute(sql, params)

    db.connect = lambda: _conn(NoneSeen(db))  # type: ignore[method-assign]
    assert run(delegation.sweep_away(ctx)) == {"skipped": 1}
    assert engine.calls == [] and db.ran("insert into app.task_delegations") == []


@asynccontextmanager
async def _conn(conn: Any) -> Any:
    yield conn


def away_row(id_: int, task_id: str) -> Any:
    return SimpleNamespace(id=id_, operaton_task_id=task_id, case_id=uuid.uuid4(), delegate=CAT)


def still_open(id_: int) -> dict[str, list[Any]]:
    """The delegation as it is read again within the case's lock."""
    return {"resolved_at is null order by id": [waiting(id=id_, kind="away", delegate=CAT)]}


def covered(task_id: str, assignee: uuid.UUID | None = CAT) -> dict[str, Any]:
    return task_row(task_id) | {"assignee": assignee and str(assignee)}


@pytest.mark.parametrize("by", ["a person", "a deadline", "busy"])
def test_the_sweep_takes_no_step_back_from_whom_it_was_handed_to_meanwhile(
    monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    """Greptile on #614: Asha is back, but her step was handed on since the sweep looked. The
    engine's `resolve` would give it to her whoever has it."""
    db = Db({"d.kind = 'away'": [away_row(5, "t1")]})
    engine = Engine([covered("t1", None)])
    if by == "a deadline":  # it leaves the question open, which is over all the same
        db.answers |= still_open(5)
    if by == "busy":
        monkeypatch.setattr(reassign, "LOCK_WAIT", 0.0)
        db.answer("pg_try_advisory_lock", [False])
    out = run(delegation.sweep_away(ctx_of(db, engine)))
    assert engine.calls == []
    assert out == ({"returned": 1} if by == "a deadline" else {"skipped": 1})
    assert db.ran("set resolved_at = now()") == ([{"id": 5}] if by == "a deadline" else [])


@pytest.mark.parametrize("by", ["a person", "a deadline"])
def test_a_colleagues_late_answer_takes_the_step_from_nobody(
    monkeypatch: pytest.MonkeyPatch, people: dict, by: str
) -> None:
    """Greptile on #614: the step was handed on while Bob's answer was being checked."""
    db, engine = Db({"resolved_at is null order by id": [waiting()]}), Engine()

    async def check(*_: Any, **__: Any) -> tuple:
        if by == "a person":  # who closes the question
            db.answer("resolved_at is null order by id", [])
        else:
            engine.held = [task_row("t1") | {"assignee": str(CAT)}]
        return {"note": "ok"}, None, None, []

    monkeypatch.setattr(tasks, "check", check)
    opens(monkeypatch, view(assignee=BOB, me=BOB))
    with pytest.raises(handovers.HandedOn, match="changed hands"):
        run(delegation.submit_as_delegate(ctx_of(db, engine), BOB, "t1", {"note": "ok"}))
    assert engine.calls == [] and not db.ran("update app.task_delegations")
    assert not db.ran("insert into")


def test_the_sweep_survives_a_task_done_meanwhile_and_counts_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    over, rows = [away_row(1, "gone"), away_row(1, "broken")], still_open(1)
    held = [covered("gone"), covered("broken")]
    engine = Engine(held, fail={"resolve": NotFound("No such task")})
    out = run(delegation.sweep_away(ctx_of(Db({"d.kind = 'away'": over, **rows}), engine)))
    assert out == {"returned": 2}  # gone meanwhile: nothing left to give back

    class Flaky(Engine):
        async def resolve(self, task_id: str) -> None:
            if task_id == "broken":
                raise RuntimeError("engine down")

    out = run(delegation.sweep_away(ctx_of(Db({"d.kind = 'away'": over, **rows}), Flaky(held))))
    assert out == {"returned": 1, "failed": 1}
    window = SimpleNamespace(user_id=ASHA, cover=CAT, by_user=ASHA)
    db = Db({"select a.user_id, a.cover, a.by_user": [window]})
    bad = Engine(fail={"delegate": RuntimeError("engine down")})
    ctx = sweep_world(monkeypatch, db, bad, ["t1"])
    assert run(delegation.sweep_away(ctx)) == {"failed": 1}
    assert not db.ran("insert into app.task_delegations")


def test_a_step_handed_on_since_it_was_looked_at_stays_where_it_is(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """Issue 506: Bob got Asha's step meanwhile. Her release or question, the away sweep and her
    leaving take it from nobody."""
    window = SimpleNamespace(user_id=ASHA, cover=CAT, by_user=ASHA)
    db, engine = Db({"select a.user_id, a.cover, a.by_user": [window]}), Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1"])
    opens(monkeypatch, view(assignee=ASHA))

    async def bobs(task_id: str) -> dict:
        return {"id": task_id, "assignee": str(BOB)}

    monkeypatch.setattr(engine, "get_task", bobs)
    for call in (
        delegation.unclaim(ctx, ASHA, "t1"),
        delegation.delegate(ctx, ASHA, "t1", CAT),
    ):
        with pytest.raises(Conflict, match="changed hands"):
            run(call)
    assert run(delegation.sweep_away(ctx)) == {"skipped": 1}
    assert run(delegation.hand_over(ctx, ASHA, CAT, CAT)) == 0
    assert engine.calls == [] and not db.ran("insert into")


# --- leaving -------------------------------------------------------------------------------------


def test_a_leavers_steps_go_back_to_their_group_or_to_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, engine = Db(), Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1", "t2"])
    assert run(delegation.hand_over(ctx, ASHA, None, CAT)) == 2
    assert engine.calls == [("unclaim", "t1"), ("unclaim", "t2")]
    rows = db.ran("insert into app.task_reassignments")
    assert [(r["k"], r["fr"], r["to"], r["g"], r["by"]) for r in rows] == [
        ("leave", ASHA, None, "finance__L1", CAT)
    ] * 2
    engine.calls.clear()
    assert run(delegation.hand_over(ctx, ASHA, BOB, CAT)) == 2
    assert engine.calls == [("assignee", "t1", str(BOB)), ("assignee", "t2", str(BOB))]
    assert db.ran("insert into app.task_reassignments")[-1]["to"] == BOB

    # Bob did what these steps must be kept apart from (issue 504): they go to their group instead
    async def barred(*_: Any) -> set[uuid.UUID]:
        return {BOB}

    with monkeypatch.context() as mp:
        apart = Engine()
        kept = sweep_world(mp, Db(), apart, ["t1"])
        mp.setattr(tasks, "_barred", barred)
        assert run(delegation.hand_over(kept, ASHA, BOB, CAT)) == 1
    assert apart.calls == [("unclaim", "t1")]
    # issue 500: Bob hears of each step; the leaver, gone, of none
    told = db.ran("insert into app.events")
    assert [e["kind"] for e in told] == ["step_released"] * 2 + [
        "step_reassigned",
        "task_assigned",
    ] * 2
    assert {e["payload"]["user"] for e in told} == {None, str(BOB)}
    assert run(delegation.hand_over(ctx_of(db, Engine()), ASHA, None, CAT)) == 0


def busy_case(monkeypatch: pytest.MonkeyPatch, busy: str) -> None:
    """Someone else is changing the case of step `busy` for longer than anyone waits."""
    handing = handovers.handing

    def one(ctx: Any, case_id: Any, task_ids: list[str]) -> Any:
        monkeypatch.setattr(reassign, "LOCK_WAIT", 0.0)
        ctx.db.answer("pg_try_advisory_lock", [task_ids != [busy]])
        return handing(ctx, case_id, task_ids)

    monkeypatch.setattr(handovers, "handing", one)


def test_a_leavers_step_on_a_busy_case_is_reported_and_the_others_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It isn't left with someone who is gone without a word: 409, and sent again it moves."""
    db, engine = Db(), Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1", "t2"])
    with monkeypatch.context() as m:
        busy_case(m, "t1")
        with pytest.raises(reassign.Busy, match="Try again"):
            run(delegation.hand_over(ctx, ASHA, None, CAT))
    assert engine.calls == [("unclaim", "t2")]
    db.answer("pg_try_advisory_lock", [True])
    assert run(delegation.hand_over(ctx, ASHA, None, CAT)) == 2


def test_the_sweep_leaves_a_busy_case_to_the_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    window = SimpleNamespace(user_id=ASHA, cover=CAT, by_user=ASHA)
    db, engine = Db({"select a.user_id, a.cover, a.by_user": [window]}), Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1"])
    with monkeypatch.context() as m:
        busy_case(m, "t1")
        assert run(delegation.sweep_away(ctx)) == {"skipped": 1}
    # nothing says it was delegated, so the next pass finds it again
    assert engine.calls == [] and not db.ran("insert into app.task_delegations")
    db.answer("pg_try_advisory_lock", [True])
    assert run(delegation.sweep_away(ctx)) == {"delegated": 1}


# --- the team's steps ----------------------------------------------------------------------------


def test_the_team_lists_the_steps_the_policy_lets_me_reassign(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    now = datetime.now(UTC)
    case = SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend", release_version=1)
    stage = finance()["flows"][0]["stages"][0]

    def found(key: str, holder: uuid.UUID | None, hours: int) -> tuple:
        item = tasks.TaskItem(
            id=key,
            name=key,
            flow="spend",
            case_code="SP-0001",
            stage="pay",
            created=now - timedelta(hours=hours, minutes=5),
            assignee=str(holder) if holder else None,
            form_key=f"zm:{key}",
            assignee_name="Bob" if holder else None,
        )
        return item, case, stage

    listed = [found("fin_check", None, 30), found("fin_cfo", BOB, 2), found("fin_pick", CAT, 1)]
    state = SimpleNamespace(me=tasks.Person(ASHA, {"finance": 3}))

    async def person(conn: Any, user_id: Any) -> tasks.Person:
        return state.me

    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=finance())

    async def items(ctx: Any, raw: Any, flow: Any) -> list:
        return listed

    async def workflows(conn: Any, versions: Any) -> dict:
        return {1: finance()}

    async def everything(conn: Any, *_: Any) -> scope.Viewer:
        return scope.Viewer("all")

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(tasks, "_items", items)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(scope, "viewer", everything)
    levels = {BOB: 3, CAT: 1}
    db = Db(
        {
            "select user_id, department, level from app.memberships": [
                SimpleNamespace(user_id=u, department="finance", level=n) for u, n in levels.items()
            ]
        }
    )
    raw = [
        {"id": i.id, "taskDefinitionKey": i.id, "created": i.created.isoformat()}
        for i, _, _ in listed
    ]
    ctx = ctx_of(db, Engine(held=raw))
    team = run(delegation.team_tasks(ctx, ASHA))
    # a level-3 viewer is above the level-1 step and a level-1 holder's field step, not a level-3's
    assert [(t.item.id, t.age_hours) for t in team] == [("fin_check", 30), ("fin_pick", 1)]
    assert not any(t.can_take for t in team)  # without a policy a lead hands steps on, as before
    state.me = tasks.Person(ASHA, {"finance": 1})
    with pytest.raises(Forbidden):
        run(delegation.team_tasks(ctx, ASHA))


def test_a_holder_may_ask_the_people_who_could_do_the_step(
    monkeypatch: pytest.MonkeyPatch, people: dict
) -> None:
    """Everyone else, active; an approval step only those at its level (no one else's sight)."""
    everyone = {
        ASHA: (tasks.Candidate(str(ASHA), "Asha", "a@x"), {"finance": 3}, set(), {}),
        BOB: (tasks.Candidate(str(BOB), "Bob", "b@x"), {"finance": 1}, set(), {}),
        CAT: (tasks.Candidate(str(CAT), "Cat", "c@x"), {"finance": 2}, set(), {}),
    }

    async def found(ctx: Any) -> dict:
        return everyone

    monkeypatch.setattr(reassign, "people", found)
    ctx = ctx_of(Db(), Engine())
    opens(monkeypatch, view(assignee=ASHA))
    assert [p.name for p in run(delegation.colleagues(ctx, ASHA, "t1"))] == ["Bob", "Cat"]
    opens(monkeypatch, view(assignee=ASHA, key="fin_appr__appr_finance_L2"))
    assert [p.name for p in run(delegation.colleagues(ctx, ASHA, "t1"))] == ["Cat"]
    opens(monkeypatch, view(assignee=BOB))
    with pytest.raises(Forbidden):
        run(delegation.colleagues(ctx, ASHA, "t1"))


def test_check_validates_a_submission_without_recording_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The submit's checks, shared with a delegate's answers: values the form takes come back
    , one it doesn't is a 422."""
    from zm_api.errors import FormInvalid

    from .test_tasks_unit import form, matrix_retail

    doc = matrix_retail()
    shown = SimpleNamespace(
        release=SimpleNamespace(workflow=doc, forms={"legal_dd_checklist": {"schema": {}}}),
        case=SimpleNamespace(id=uuid.uuid4(), flow="store_launch"),
        task={"id": "t1", "taskDefinitionKey": "legal_dd_checklist"},
        item=SimpleNamespace(item_key=None),
        form_key="legal_dd_checklist",
        hidden=frozenset(),
        form=form(doc, "legal_dd_checklist"),
    )
    shown.release.forms["legal_dd_checklist"] = form(doc, "legal_dd_checklist")

    async def documents(*_: Any) -> dict:
        return {}

    async def people_for(*_: Any) -> dict:
        return {}

    monkeypatch.setattr(tasks, "_documents", documents)
    monkeypatch.setattr(tasks, "people_for", people_for)
    ctx = ctx_of(Db(), Engine())
    merged, outcome, comment, uploads = run(
        tasks.check(ctx, shown, ASHA, {"dd_title_doc": True}, None, None, None)
    )
    assert merged == {"dd_title_doc": True} and (outcome, comment, uploads) == (None, None, [])
    with pytest.raises(FormInvalid):
        run(tasks.check(ctx, shown, ASHA, {"nope": 1}, None, None, None))
    assert tasks._person_uuid("not-an-id") is None and tasks._person_uuid(None) is None
    assert tasks._person_uuid(str(ASHA)) == ASHA


def test_a_held_case_refuses_a_submit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 220: a suspended task (its case on hold) is 409 before any write."""

    async def no_prior(*_: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "_submission", no_prior)
    held = view()
    held.task["suspended"] = True
    opens(monkeypatch, held)
    ctx: Any = SimpleNamespace(db=Db(), operaton=SimpleNamespace())
    with pytest.raises(Conflict, match="on hold") as refused:
        run(tasks.submit(ctx, ASHA, "t1", {}, idempotency_key="k"))
    assert refused.value.status == 409
    assert ctx.db.log == []


def test_a_leavers_step_a_colleague_has_comes_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Answered, it would go back to someone who has left. One whose question is over stays."""
    db, engine = Db(), Engine()
    ctx = sweep_world(monkeypatch, db, engine, ["t1", "t2"])
    asked = {"assignee": str(BOB), "owner": str(ASHA)}

    async def all_tasks(query: dict) -> list[dict]:
        if "assignee" in query:
            return []
        assert query == {"owner": str(ASHA)}
        return [
            {"id": "t1", "taskDefinitionKey": "k", **asked, "delegationState": "PENDING"},
            {"id": "t2", "taskDefinitionKey": "k", **asked, "delegationState": None},
        ]

    async def get_task(task_id: str) -> dict:
        return {"id": task_id, **asked, "delegationState": "PENDING"}

    async def hand(task_id: str, to: str | None) -> None:
        engine.calls.append(("hand", task_id, to))

    monkeypatch.setattr(engine, "all_tasks", all_tasks)
    monkeypatch.setattr(engine, "get_task", get_task)
    monkeypatch.setattr(engine, "hand", hand)
    assert run(delegation.hand_over(ctx, ASHA, None, CAT)) == 1
    assert engine.calls == [("hand", "t1", None)]
    [row] = db.ran("insert into app.task_reassignments")
    assert (row["k"], row["fr"], row["to"], row["g"]) == ("leave", ASHA, None, "finance__L1")
    # and only the steps held through some groups, when so asked
    assert run(delegation.hand_over(ctx, ASHA, None, CAT, lambda g: "legal__L1" in g)) == 0
    assert run(delegation.hand_over(ctx, ASHA, None, CAT, lambda g: "finance__L1" in g)) == 1

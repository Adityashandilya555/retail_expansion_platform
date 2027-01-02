"""#186 without the stack: which steps can be reassigned, and by whom."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from zm_api import reassign, tasks
from zm_api.errors import Conflict, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import OperatonClient

from .test_tasks_unit import matrix_retail


def test_only_a_step_assigned_from_a_field_is_reassignable_and_only_by_its_stage_l2() -> None:
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.assigned_from(flow, "design_recce") == "design_exec"
    assert reassign.assigned_from(flow, "design_recce_review") is None  # a group's step
    assert reassign.assigned_from(flow, "nowhere") is None
    assert reassign.may_reassign(doc, flow, "design_recce", {"design": 2})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"design": 1})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"legal": 2})  # another stage
    assert not reassign.may_reassign(doc, flow, "design_recce_review", {"design": 2})
    assert not reassign.may_reassign(doc, None, "design_recce", {"design": 2})


def test_the_field_changes_only_for_an_l2_of_every_department_it_assigns_steps_in() -> None:
    """project_exec assigns Project's steps and Management's fc_actuals: a Management L2 moving
    fc_actuals moves that step only, never who does the Project steps."""
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.field_departments(doc, flow, "project_exec") == {"project", "management"}
    assert reassign.field_departments(doc, flow, "design_exec") == {"design"}
    assert reassign.may_reassign(doc, flow, "fc_actuals", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"project": 2})
    assert reassign.changes_the_field(doc, flow, "project_exec", {"project": 2, "management": 3})
    assert reassign.changes_the_field(doc, flow, "design_exec", {"design": 2})


class FakeEngine:
    """Records the undo's calls; `fail` names calls that raise."""

    def __init__(self, fail: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.calls: list[tuple] = []
        self.fail = fail

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        self.calls.append(("assignee", task_id, user_id))
        if task_id in self.fail:
            raise RuntimeError("engine down")

    async def restore_holder(self, task: dict) -> None:
        await self.set_assignee(task["id"], task["assignee"])

    async def set_variables(self, instance_id: str, values: dict) -> None:
        self.calls.append(("variables", instance_id, values))
        if instance_id in self.fail:
            raise RuntimeError("engine down")


def test_the_undo_gives_steps_back_and_each_instance_its_own_value() -> None:
    """A later call failed: every step moved goes back to its holder, and each instance gets the
    value it had (the root's null, a stage's Asha), not the case's. One undo call failing doesn't
    stop the rest."""
    engine = FakeEngine(fail={"t1"})
    done = reassign._Done(
        moved=[{"id": "t1", "assignee": "asha"}, {"id": "t2", "assignee": "asha"}],
        changed=[("root", "design_exec", None), ("design", "design_exec", "asha")],
    )
    asyncio.run(reassign._undo(SimpleNamespace(operaton=engine), done))  # type: ignore[arg-type]
    assert engine.calls == [
        ("assignee", "t1", "asha"),
        ("assignee", "t2", "asha"),
        ("variables", "root", {"design_exec": None}),
        ("variables", "design", {"design_exec": "asha"}),
    ]


@respx.mock
def test_variable_reads_one_value_and_none_when_unset() -> None:
    base = "http://operaton.test/engine-rest"
    respx.get(f"{base}/process-instance/p1/variables/design_exec").mock(
        return_value=httpx.Response(200, json={"type": "String", "value": "asha"})
    )
    respx.get(f"{base}/process-instance/p2/variables/design_exec").mock(
        return_value=httpx.Response(404, json={"type": "InvalidRequestException", "message": "x"})
    )

    async def go() -> list:
        op = OperatonClient(base, auth=("zm-service", "pw"), client="pilot-local")
        try:
            return [await op.variable(p, "design_exec") for p in ("p1", "p2")]
        finally:
            await op.aclose()

    assert asyncio.run(go()) == ["asha", None]


# --- reassign() with a fake database and engine -------------------------------------------------

ASHA, BOB = str(uuid.uuid4()), str(uuid.uuid4())
DESIGN_STEPS = ("design_recce", "design_2d", "design_3d", "design_boq")  # all from design_exec


class FakeConn:
    """An async connection that knows whether a transaction is open (SQLAlchemy autobegins one
    on the first statement; `commit` and leaving `connect()` end it)."""

    def __init__(self, db: "FakeDb", transaction: bool = False) -> None:
        self.db, self.open = db, transaction

    def in_transaction(self) -> bool:
        return self.open

    async def execute(self, sql: Any, params: Any = None) -> Any:
        self.open = True
        text_ = str(sql)
        self.db.log.append(("sql", text_.split("(")[0].split(" from ")[0][:40], params))
        if text_.startswith("select status, values from app.submissions"):
            return self.db.on_the_way
        # `scalar_one`: the case's lock, free
        return SimpleNamespace(
            scalar_one_or_none=lambda: ASHA, scalar_one=lambda: True, all=lambda: []
        )

    async def commit(self) -> None:
        self.open = False

    async def rollback(self) -> None:
        self.open = False

    @asynccontextmanager
    async def begin(self) -> Any:
        assert not self.open, "begin() on a connection with a transaction open"
        self.open = True
        self.db.log.append(("begin",))
        try:
            yield self
        finally:
            self.open = False
            self.db.log.append(("commit",))


class FakeDb:
    def __init__(self) -> None:
        self.conns: list[FakeConn] = []
        self.log: list[tuple] = []
        self.on_the_way: list[Any] = []  # what the case's unsettled submissions write

    def _new(self, transaction: bool) -> FakeConn:
        self.conns.append(conn := FakeConn(self, transaction))
        return conn

    @asynccontextmanager
    async def connect(self) -> Any:
        conn = self._new(False)
        try:
            yield conn
        finally:
            conn.open = False  # closing rolls back

    def transaction_open(self) -> bool:
        return any(c.in_transaction() for c in self.conns)


class RecordingEngine:
    """Open steps and instances of one case; every call asserts no transaction is open."""

    def __init__(self, db: FakeDb, steps: dict[str, str | None], fail: str | None = None) -> None:
        self.db, self.fail = db, fail
        self.steps = steps  # task definition key -> assignee
        self.calls: list[tuple] = []
        self.asked: dict[str, str] = {}  # task definition key -> its owner, a colleague helping
        self.values = {"root": ASHA, "stage": ASHA}
        self.local: dict[tuple[str, str], Any] = {}  # (task, variable) -> value

    def _call(self, *call: Any) -> None:
        assert not self.db.transaction_open(), f"a transaction is open during {call}"
        self.calls.append(call)
        if self.fail == call[0]:
            raise RuntimeError("engine down")

    async def all_tasks(self, query: Any) -> list[dict]:
        self._call("all_tasks")
        return [{"id": f"t-{k}", "taskDefinitionKey": k} | self.shown(k) for k in self.steps]

    def shown(self, key: str) -> dict[str, Any]:
        asked = (
            {"owner": self.asked[key], "delegationState": "PENDING"} if key in self.asked else {}
        )
        return {"assignee": self.steps.get(key)} | asked

    async def identity_links(self, task_id: str) -> list[dict]:
        self._call("links", task_id)
        return []

    async def task_variable(self, task_id: str, name: str) -> Any:
        return self.local.get((task_id, name))

    async def set_task_local(self, task_id: str, values: dict) -> None:
        self._call("local", task_id, *values.values())
        self.local |= {(task_id, k): v for k, v in values.items()}

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        self._call("assignee", task_id, user_id)

    async def hand(self, task_id: str, user_id: str | None) -> None:
        await self.set_assignee(task_id, user_id)

    async def restore_holder(self, task: dict) -> None:
        if task.get("owner"):
            self._call("restore", task["id"], task["assignee"], task["owner"])
        else:
            await self.set_assignee(task["id"], task["assignee"])

    async def find_instances(self, query: Any) -> list[dict]:
        self._call("find_instances")
        return [{"id": "root"}, {"id": "stage"}]

    async def variable(self, instance_id: str, name: str) -> Any:
        self._call("variable", instance_id)
        return self.values[instance_id]

    async def set_variables(self, instance_id: str, values: dict) -> None:
        self._call("variables", instance_id, values)


def world(db: FakeDb, engine: RecordingEngine, key: str = "design_recce") -> tuple[Any, Any]:
    """A context and a `Reassignable` for a Design L2 holding `key`'s task."""
    workflow = matrix_retail()
    case = SimpleNamespace(
        id=uuid.uuid4(), code="MX-0001", flow="store_launch", release_version=1, started_version=1
    )
    view = SimpleNamespace(
        task={"id": f"t-{key}", "taskDefinitionKey": key} | engine.shown(key),
        offered=frozenset(),
        case=case,
        release=SimpleNamespace(workflow=workflow),
        me=SimpleNamespace(id=uuid.uuid4(), levels={"design": 2}, roles=frozenset()),
        hidden=frozenset(),
    )
    picked = tasks.Candidate(id=BOB, name="Bob", email="bob@x.test")
    found = reassign.Reassignable(view, "design_exec", tasks.Pickable("Design", [picked]))  # type: ignore[arg-type]
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="x")), found


def run(
    monkeypatch: pytest.MonkeyPatch,
    db: FakeDb,
    engine: RecordingEngine,
    key: str,
    later: bool = True,
) -> Any:
    ctx, found = world(db, engine, key)

    async def reassignable(*_: Any) -> Any:
        return found

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    return asyncio.run(
        reassign.reassign(
            ctx,
            uuid.uuid4(),
            f"t-{key}",
            uuid.UUID(BOB),
            reason="wrong person",
            later_steps=later,
        )
    )


def test_no_transaction_is_open_during_engine_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case's lock is a session lock on its own connection, taken and released around the
    work; the engine is called with no transaction open anywhere (the fake engine asserts it on
    every call), and the rows are written in one short transaction after the last engine call."""
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA})
    done = run(monkeypatch, db, engine, "design_recce")
    assert done.assignee == BOB
    assert [c[0] for c in engine.calls].count("variables") == 2  # the engine was called
    assert len(db.conns) == 1  # one pooled connection for the lock, the read and the write
    kinds = [e[1] if e[0] == "sql" else e[0] for e in db.log]
    assert kinds[0].startswith("select pg_try_advisory_lock")
    assert kinds[-1].startswith("select pg_advisory_unlock")
    assert kinds.index("begin") > 0 and kinds.count("begin") == 1  # one write transaction
    assert not db.transaction_open()


def test_whoever_waits_too_long_for_a_case_is_told_to_try_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 506: the lock is held across engine calls, so an engine that hangs would otherwise
    hang every claim and submission of the case."""
    tries: list[str] = []

    class Held:
        async def execute(self, sql: Any, params: Any = None) -> Any:
            tries.append(str(sql))
            return SimpleNamespace(scalar_one=lambda: False)

        async def commit(self) -> None: ...

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield Held()

    async def wait() -> None:
        ctx: Any = SimpleNamespace(db=Db())
        async with reassign.moving(ctx, uuid.UUID(int=1)):
            raise AssertionError("got a lock someone else holds")

    monkeypatch.setattr(reassign, "LOCK_WAIT", 0.1)
    with pytest.raises(Conflict, match="Someone else is changing this case") as e:
        asyncio.run(asyncio.wait_for(wait(), 5))
    assert e.value.status == 409
    assert len(tries) > 1 and all("pg_try_advisory_lock" in t for t in tries)  # nothing to unlock


def test_an_engine_failure_writes_nothing_and_puts_the_engine_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA}, fail="find_instances")
    with pytest.raises(RuntimeError):
        run(monkeypatch, db, engine, "design_recce")
    assert ("begin",) not in db.log  # no rows
    assert ("assignee", "t-design_recce", ASHA) in engine.calls  # the step went back
    assert db.log[-1][1].startswith("select pg_advisory_unlock")  # and the lock was released


@pytest.mark.parametrize("later", [False, True])
def test_only_the_picked_step_moves_and_the_field_only_on_request(
    monkeypatch: pytest.MonkeyPatch, later: bool
) -> None:
    """Issue 499, AC 1 and 2: Asha holds three steps design_exec assigned. The one picked goes to
    Bob and she keeps two; the field changes, with its value row, only with `later_steps`."""
    db = FakeDb()
    engine = RecordingEngine(db, dict.fromkeys(DESIGN_STEPS[:3], ASHA))
    done = run(monkeypatch, db, engine, "design_recce", later)
    assert done.moved == ["t-design_recce"] and done.not_moved == []
    moved = {c[1]: c[2] for c in engine.calls if c[0] == "assignee"}
    assert moved == {"t-design_recce": BOB}
    assert len([c for c in engine.calls if c[0] == "variables"]) == (2 if later else 0)
    values = [e for e in db.log if e[0] == "sql" and e[1].startswith("insert into app.case_values")]
    assert len(values) == (1 if later else 0)
    assert inserted(db)["f"] == "design_exec"


def test_a_parallel_stage_ending_later_keeps_the_new_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every running instance, the root and each stage's, gets the new value: a parallel stage
    that ends later copies its variables back to the root, and must not bring Asha back."""
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA})
    run(monkeypatch, db, engine, "design_recce")
    sets = {c[1]: c[2] for c in engine.calls if c[0] == "variables"}
    assert sets == {"root": {"design_exec": BOB}, "stage": {"design_exec": BOB}}


def test_a_field_hidden_from_the_caller_is_403_and_cannot_reassign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Who holds the step is the field's value: a Design L2 who can't see `design_exec` (its only
    section is for Legal) is refused before anything is read, and nothing moves."""
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA})
    ctx, found = world(db, engine)
    # the case's own release shows the field; a newer (active) one hides it from this viewer:
    # `open_task` reads both into `view.hidden`
    assert "design_exec" not in tasks.hidden_fields(found.view.release.workflow, {"design": 2})
    found.view.hidden, found.view.task["assignee"] = frozenset({"design_exec"}), None

    async def open_task(*_: Any) -> Any:
        return found.view

    monkeypatch.setattr(tasks, "open_task", open_task)
    with pytest.raises(Forbidden, match="can't see decides who"):
        asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t-design_recce"))
    with pytest.raises(Forbidden):
        asyncio.run(
            reassign.reassign(ctx, uuid.uuid4(), "t-design_recce", uuid.UUID(BOB), reason="x")
        )
    assert engine.calls == [] and db.log == []


# --- #232: the flow's policy and any kind of step ------------------------------------------------


def finance() -> dict[str, Any]:
    """Finance with three levels; a level-1 group step, a field step and a role step."""
    return {
        "org": {
            "departments": [
                {
                    "key": "finance",
                    "name": "Finance",
                    "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)],
                }
            ],
            "roles": [{"key": "cfo", "name": "CFO"}],
        },
        "flows": [
            {
                "key": "spend",
                "stages": [
                    {
                        "key": "pay",
                        "department": "finance",
                        "tasks": [
                            {"id": "fin_check", "performer": {"department": "finance", "level": 1}},
                            {"id": "fin_pick", "performer": {"from_field": "payer"}},
                            {"id": "fin_cfo", "performer": {"role": "cfo"}},
                            {"id": "fin_init", "performer": {"initiator": True}},
                        ],
                    }
                ],
            }
        ],
    }


def spend(**policy: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    doc = finance()
    flow = doc["flows"][0]
    if policy:
        flow["reassign"] = policy
    return doc, flow


def test_the_default_policy_is_a_member_above_the_steps_level() -> None:
    doc, flow = spend()
    assert reassign.may_reassign(doc, flow, "fin_check", {"finance": 3})
    assert reassign.may_reassign(doc, flow, "fin_check", {"finance": 2})
    assert not reassign.may_reassign(doc, flow, "fin_check", {"finance": 1})  # not above
    assert not reassign.may_reassign(doc, flow, "fin_check", {})  # not a member
    assert not reassign.may_reassign(doc, None, "fin_check", {"finance": 3})
    assert not reassign.may_reassign(doc, flow, "nowhere", {"finance": 3})
    assert reassign.reason_required(flow) and reassign.reason_required(None)


def test_a_field_step_has_its_holders_level_or_one() -> None:
    doc, flow = spend()
    assert reassign.step_level(doc, flow, "fin_pick") == 1  # nobody holds it
    assert reassign.step_level(doc, flow, "fin_pick", {"legal": 3}) == 1  # not a member here
    assert reassign.step_level(doc, flow, "fin_pick", {"finance": 3}) == 3
    two = {"finance": 2}
    assert reassign.may_reassign(doc, flow, "fin_pick", {"finance": 3}, holder_levels=two)
    assert not reassign.may_reassign(doc, flow, "fin_cfo", {"finance": 2}, holder_levels=two)
    same = spend(by="same_or_above")[1]
    assert reassign.may_reassign(
        doc, same, "fin_pick", {"finance": 3}, holder_levels={"finance": 3}
    )


def test_same_or_above_includes_the_steps_own_level() -> None:
    doc, flow = spend(by="same_or_above", reason_required=False)
    assert reassign.may_reassign(doc, flow, "fin_check", {"finance": 1})
    assert not reassign.may_reassign(doc, flow, "fin_check", {"legal": 3})
    assert not reassign.reason_required(flow)


def test_a_list_policy_with_a_role_allows_its_holder() -> None:
    doc, flow = spend(by=[{"role": "cfo"}, {"department": "finance", "level": 3}])
    assert reassign.may_reassign(doc, flow, "fin_check", {}, roles={"cfo"})
    assert not reassign.may_reassign(doc, flow, "fin_check", {}, roles=())
    assert not reassign.may_reassign(doc, flow, "fin_check", {"finance": 2}, roles={"coo"})
    assert reassign.may_reassign(doc, flow, "fin_check", {"finance": 3})  # a level entry
    # client admins and owners pass only by being named: levels and roles are all there is
    only_cfo = spend(by=[{"role": "cfo"}])[1]
    assert not reassign.may_reassign(doc, only_cfo, "fin_check", {"finance": 3})


def test_an_approval_step_takes_its_chain_links_level() -> None:
    doc, flow = spend()
    flow["stages"][0]["tasks"].append(
        {
            "id": "fin_appr",
            "performer": {"department": "finance", "level": 1},
            "approval": {"chain": [{"approver": {"department": "finance", "level": 2}}]},
        }
    )
    key = "fin_appr__appr_finance_L2"
    assert reassign.step_level(doc, flow, key) == 2
    assert reassign.may_reassign(doc, flow, key, {"finance": 3})
    assert not reassign.may_reassign(doc, flow, key, {"finance": 2})


def spend_world(db: FakeDb, engine: Any, levels: dict[str, int], **policy: Any) -> tuple[Any, Any]:
    doc, _ = spend(**policy)
    case = SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend", release_version=1)
    view = SimpleNamespace(
        task={"id": "t-fin_check", "taskDefinitionKey": "fin_check", "assignee": None}
        | engine.shown("fin_check"),
        offered=frozenset(),
        case=case,
        release=SimpleNamespace(workflow=doc),
        me=SimpleNamespace(levels=levels, roles=frozenset()),
        hidden=frozenset(),
    )
    bob = tasks.Candidate(id=BOB, name="Bob", email="bob@x.test")
    found = reassign.Reassignable(view, None, tasks.Pickable("Finance", [bob]))  # type: ignore[arg-type]
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="x")), found


def hand(
    monkeypatch: pytest.MonkeyPatch,
    db: FakeDb,
    engine: Any,
    levels: dict[str, int],
    policy: dict[str, Any] | None = None,
    to: Any = "bob",
    **call: Any,
) -> Any:
    ctx, found = spend_world(db, engine, levels, **(policy or {}))
    to = uuid.UUID(BOB) if to == "bob" else to

    async def reassignable(*_: Any) -> Any:
        return found

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    return asyncio.run(reassign.reassign(ctx, uuid.uuid4(), "t-fin_check", to, **call))


def inserted(db: FakeDb) -> dict[str, Any]:
    row = next(e for e in db.log if e[0] == "sql" and e[1].startswith("insert into app.task_rea"))
    return row[2]


def test_finance_l3_reassigns_an_l1_group_step_with_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1: the step goes to Bob through `set_assignee`, and the row records the reason."""
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": None})
    done = hand(monkeypatch, db, engine, {"finance": 3}, reason="  Asha is on leave ")
    assert (done.assignee, done.assignee_name) == (BOB, "Bob")
    assert [c for c in engine.calls if c[0] == "assignee"] == [("assignee", "t-fin_check", BOB)]
    row = inserted(db)
    assert row["k"] == "reassign" and row["r"] == "Asha is on leave"
    assert row["f"] == "" and row["to"] == uuid.UUID(BOB) and row["g"] is None
    assert not db.transaction_open()


def test_a_step_is_not_reassigned_to_someone_barred_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#217: separation of duties: 422, and the engine is not called."""

    async def barred(*_: Any) -> set[uuid.UUID]:
        return {uuid.UUID(BOB)}

    monkeypatch.setattr(tasks, "barred_approvers", barred)
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": None})
    with pytest.raises(UnprocessableContent, match="someone else must approve"):
        hand(monkeypatch, db, engine, {"finance": 3}, reason="cover")
    assert [c for c in engine.calls if c[0] == "assignee"] == []


def test_a_reason_is_required_unless_the_policy_waives_it(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": None})
    for reason in (None, "   "):
        with pytest.raises(UnprocessableContent) as refused:
            hand(monkeypatch, db, engine, {"finance": 3}, reason=reason)
        assert refused.value.errors[0].path == "/reason"
    assert engine.calls == [] and db.log == []
    waived = {"by": "level_above", "reason_required": False}
    hand(monkeypatch, db, engine, {"finance": 3}, policy=waived)
    assert ("assignee", "t-fin_check", BOB) in engine.calls


def test_a_person_who_could_not_do_the_step_is_422(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": None})
    with pytest.raises(UnprocessableContent) as refused:
        hand(monkeypatch, db, engine, {"finance": 3}, to=uuid.uuid4(), reason="x")
    assert refused.value.errors[0].path == "/user_id"
    with pytest.raises(UnprocessableContent):  # neither a person nor its group
        hand(monkeypatch, db, engine, {"finance": 3}, to=None, reason="x")
    assert engine.calls == []


def test_back_to_its_group_clears_the_assignee_and_records_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": ASHA})

    async def identity_links(task_id: str) -> list[dict]:
        return [{"groupId": "finance__L1"}, {"userId": "x"}]

    engine.identity_links = identity_links  # type: ignore[attr-defined]
    done = hand(monkeypatch, db, engine, {"finance": 3}, to=None, to_group=True, reason="back")
    assert (done.assignee, done.assignee_name) == (None, None)
    assert ("assignee", "t-fin_check", None) in engine.calls
    row = inserted(db)
    assert row["to"] is None and row["g"] == "finance__L1" and row["fr"] == uuid.UUID(ASHA)


def test_a_step_already_with_the_person_or_gone_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDb()
    already = RecordingEngine(db, {"fin_check": BOB})
    hand(monkeypatch, db, already, {"finance": 3}, reason="x")
    assert not [c for c in already.calls if c[0] == "assignee"] and ("begin",) not in db.log
    with pytest.raises(Conflict, match="isn't open any more"):
        hand(monkeypatch, db, RecordingEngine(db, {}), {"finance": 3}, reason="x")


def test_a_failed_row_puts_the_group_step_back(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": ASHA})
    real = FakeConn.execute

    async def failing(self: FakeConn, sql: Any, params: Any = None) -> Any:
        if "insert into app.task_reassignments" in str(sql):
            raise RuntimeError("db down")
        return await real(self, sql, params)

    monkeypatch.setattr(FakeConn, "execute", failing)
    with pytest.raises(RuntimeError):
        hand(monkeypatch, db, engine, {"finance": 3}, reason="x")
    assert [c for c in engine.calls if c[0] == "assignee"] == [
        ("assignee", "t-fin_check", BOB),
        ("assignee", "t-fin_check", ASHA),  # the undo
    ]


def test_reassigning_to_the_colleague_asked_makes_the_step_theirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#553: Asha asked Bob, so he is the engine's assignee already. Reassigned to him it is his:
    the owner goes, the question ends, and he isn't told his help is no longer needed."""
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": BOB})
    engine.asked["fin_check"] = ASHA
    real = FakeConn.execute

    async def ending(self: FakeConn, sql: Any, params: Any = None) -> Any:
        done = await real(self, sql, params)
        if "update app.task_delegations" in str(sql):
            row = SimpleNamespace(
                operaton_task_id="t-fin_check",
                task_def_key="fin_check",
                delegate=uuid.UUID(BOB),
                kind="ask",
            )
            done.all = lambda: [row]
        return done

    monkeypatch.setattr(FakeConn, "execute", ending)
    hand(monkeypatch, db, engine, {"finance": 3}, reason="his now")
    assert [c for c in engine.calls if c[0] == "assignee"] == [("assignee", "t-fin_check", BOB)]
    row = inserted(db)
    assert (row["fr"], row["to"]) == (uuid.UUID(ASHA), uuid.UUID(BOB))  # from its holder, Asha
    ended = [e[2] for e in db.log if e[0] == "sql" and "app.task_delegations" in e[1]]
    assert ended == [{"ids": ["t-fin_check"]}]
    told = [e[2]["kind"] for e in db.log if e[0] == "sql" and "app.events" in e[1]]
    assert told == [
        "step_reassigned",
        "task_assigned",
    ]  # no "no longer needed" for the person who has it now


def test_a_field_steps_colleague_counts_as_helping_its_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#553: Asha holds both steps of the field, Bob helping with one: picked, it is his. The
    other stays hers (issue 499)."""
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": BOB, "design_2d": ASHA})
    engine.asked["design_recce"] = ASHA
    run(monkeypatch, db, engine, "design_recce")
    moved = [c for c in engine.calls if c[0] == "assignee"]
    assert moved == [("assignee", "t-design_recce", BOB)]
    assert inserted(db)["fr"] == uuid.UUID(ASHA)


def test_a_failed_row_puts_the_question_back_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """#553: undone, the step is with Bob for Asha again: without the owner his answer would hand
    it to no one."""
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": BOB})
    engine.asked["fin_check"] = ASHA
    real = FakeConn.execute

    async def failing(self: FakeConn, sql: Any, params: Any = None) -> Any:
        if "insert into app.task_reassignments" in str(sql):
            raise RuntimeError("db down")
        return await real(self, sql, params)

    monkeypatch.setattr(FakeConn, "execute", failing)
    with pytest.raises(RuntimeError):
        hand(monkeypatch, db, engine, {"finance": 3}, reason="x")
    assert engine.calls[-1] == ("restore", "t-fin_check", BOB, ASHA)


@pytest.mark.parametrize("since", ["held", "offered"])
def test_a_step_handed_on_since_it_was_looked_at_isnt_moved(
    monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    """Issue 506: someone else has it, or it is offered to others than those Bob was picked from."""
    db = FakeDb()
    engine = RecordingEngine(db, {"fin_check": None})

    async def links(task_id: str) -> list[dict]:
        return [{"groupId": "legal__L1"}] if since == "offered" else []

    engine.identity_links = links  # type: ignore[method-assign]
    ask = reassign._check

    async def then_it_moves(*args: Any) -> Any:
        move = await ask(*args)
        engine.steps["fin_check"] = ASHA if since == "held" else None
        return move

    monkeypatch.setattr(reassign, "_check", then_it_moves)
    with pytest.raises(Conflict, match="changed hands"):
        hand(monkeypatch, db, engine, {"finance": 3}, reason="x")
    assert not [c for c in engine.calls if c[0] == "assignee"] and ("begin",) not in db.log


@pytest.mark.parametrize("fails", [False, True])
def test_given_to_a_person_the_hand_over_to_a_group_ends(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Issue 506: a later deadline treats the step as Bob's, not as the group's it was handed to;
    a reassignment that is put back leaves that as it was."""
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA}, fail="find_instances" if fails else None)
    engine.local["t-design_recce", "zm_granted"] = ",role__cfo,"
    if fails:
        with pytest.raises(RuntimeError):
            run(monkeypatch, db, engine, "design_recce")
    else:
        run(monkeypatch, db, engine, "design_recce")
    assert engine.local["t-design_recce", "zm_granted"] == (",role__cfo," if fails else None)


def test_to_group_on_a_field_step_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = FakeDb()
    engine = RecordingEngine(db, {"design_recce": ASHA})
    ctx, found = world(db, engine)

    async def reassignable(*_: Any) -> Any:
        return found

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    with pytest.raises(Conflict, match="no group"):
        asyncio.run(reassign.reassign(ctx, uuid.uuid4(), "t-x", None, to_group=True, reason="x"))


def open_view(levels: dict[str, int], key: str = "fin_check", assignee: str | None = None) -> Any:
    doc, _ = spend()
    return SimpleNamespace(
        task={"id": "t1", "taskDefinitionKey": key, "assignee": assignee},
        case=SimpleNamespace(id=uuid.uuid4(), code="SP-0001", flow="spend"),
        release=SimpleNamespace(workflow=doc),
        me=SimpleNamespace(levels=levels, roles=frozenset()),
        hidden=frozenset(),
    )


def test_finance_l1_reassigning_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: a level-1 member isn't above the step; the answer is 403 and nothing is read."""
    view = open_view({"finance": 1})

    async def open_task(*_: Any) -> Any:
        return view

    monkeypatch.setattr(tasks, "open_task", open_task)
    ctx: Any = SimpleNamespace(db=FakeDb(), operaton=RecordingEngine(FakeDb(), {}))
    with pytest.raises(Forbidden) as refused:
        asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1"))
    assert refused.value.status == 403
    with pytest.raises(Forbidden):
        asyncio.run(reassign.reassign(ctx, uuid.uuid4(), "t1", uuid.UUID(BOB), reason="x"))


def test_a_step_the_engine_already_moved_to_the_target_needs_no_supervisor_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry of a cut-short reassignment: the holder is already `to`, so the caller (now
    only level 1 over the new holder) isn't refused (403) but meets the no-op."""
    view = open_view({"finance": 1}, assignee=BOB)

    async def open_task(*_: Any) -> Any:
        return view

    async def eligible(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(reassign, "eligible", eligible)
    ctx: Any = SimpleNamespace(db=FakeDb(), operaton=RecordingEngine(FakeDb(), {}))
    with pytest.raises(Forbidden):
        asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1", uuid.UUID(ASHA)))
    found = asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1", uuid.UUID(BOB)))
    assert found.view is view


class Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows

    def __iter__(self) -> Any:
        return iter(self.rows)


class QueryConn:
    """Answers a query by a fragment of its text."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self.answers = answers

    async def execute(self, sql: Any, params: Any = None) -> Rows:
        text_ = str(sql)
        return Rows(next((r for k, r in self.answers.items() if k in text_), []))


class QueryDb:
    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self.answers = answers

    @asynccontextmanager
    async def connect(self) -> Any:
        yield QueryConn(self.answers)


async def _async(value: Any) -> Any:
    return value


def test_a_group_step_lists_the_people_in_its_candidate_groups() -> None:
    """A group step's people are the active ones holding a candidate group, by name; a step with
    none (the initiator's) takes its stage's department."""
    ana, ben, cat = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [
        SimpleNamespace(
            id=ana, name="Ana", email="a@x", department="finance", level=1, region=None, role=None
        ),
        SimpleNamespace(
            id=ben, name="Ben", email="b@x", department="finance", level=2, region=None, role=None
        ),
        SimpleNamespace(
            id=cat, name="Cat", email="c@x", department=None, level=None, region=None, role="cfo"
        ),
    ]

    def listed(groups: list[dict]) -> list[str]:
        engine = SimpleNamespace(identity_links=lambda t: _async(groups))
        ctx: Any = SimpleNamespace(db=QueryDb({"from app.users u": rows}), operaton=engine)
        return [p.name for p in asyncio.run(reassign.eligible(ctx, "t1", "finance"))]

    assert listed([{"groupId": "finance__L1"}]) == ["Ana"]
    assert listed([{"groupId": "role__cfo"}]) == ["Cat"]
    assert listed([]) == ["Ana", "Ben"]


def test_reassignable_lists_a_group_steps_people_and_a_field_steps_pickable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ben = tasks.Candidate("b1", "Ben", "b@x")
    view = open_view({"finance": 3})

    async def open_task(*_: Any) -> Any:
        return view

    async def eligible(ctx: Any, task_id: str, department: str | None) -> list:
        return [ben]

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(reassign, "eligible", eligible)
    ctx: Any = SimpleNamespace(db=FakeDb(), operaton=None)
    found = asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1"))
    assert found.field is None and found.pickable.people == [ben]
    assert found.pickable.department == "Finance"
    # a field step: who its field could pick, unless the field is hidden from the viewer
    view.task = {"id": "t1", "taskDefinitionKey": "fin_pick", "assignee": None}

    async def people_for(c: Any, flow: Any, form: Any, *_: Any) -> dict:
        return {"payer": {"b1": ben}}

    monkeypatch.setattr(tasks, "people_for", people_for)
    found = asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1"))
    assert found.field == "payer" and found.pickable.people == [ben]
    view.hidden = frozenset({"payer"})
    with pytest.raises(Forbidden, match="can't see decides who"):
        asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t1"))


def test_supervises_reads_the_holders_levels_for_a_role_step() -> None:
    holder = uuid.uuid4()
    view = open_view({"finance": 2}, key="fin_cfo", assignee=str(holder))
    three = QueryDb({"from app.memberships": [SimpleNamespace(department="finance", level=2)]})
    ctx: Any = SimpleNamespace(db=three)
    view.me.levels = {"finance": 2}
    assert asyncio.run(reassign.supervises(ctx, view)) is False  # a level-2 holder: not above
    ctx = SimpleNamespace(db=QueryDb({"from app.memberships": []}))
    assert asyncio.run(reassign.supervises(ctx, view)) is True  # no membership: level 1
    view.task["taskDefinitionKey"] = "fin_check"  # a level step needs no read at all
    assert asyncio.run(reassign.supervises(SimpleNamespace(db=None), view)) is True  # type: ignore[arg-type]


def test_candidates_say_whether_a_reason_and_a_group_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    view = open_view({"finance": 3})
    ben = tasks.Candidate("b1", "Ben", "b@x")

    async def reassignable(*_: Any) -> Any:
        return reassign.Reassignable(view, None, tasks.Pickable("Finance", [ben]))

    async def names_of(conn: Any, ids: Any) -> dict:
        return {}

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    monkeypatch.setattr(tasks, "names_of", names_of)
    ctx: Any = SimpleNamespace(db=FakeDb())
    found = asyncio.run(reassign.candidates(ctx, uuid.uuid4(), "t1"))
    assert (found.holder_name, found.moves_field, found.reason_required, found.has_group) == (
        None,
        False,
        True,
        True,
    )


def test_a_named_candidates_step_is_leveled_like_a_field_step() -> None:
    """#250 Decision 4: a `people_from_field` step has no level of its own, so it counts as its
    holder's level in the stage's department, or 1 while nobody holds it."""
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    step = next(t for t in tasks._flow_tasks(flow) if t["id"] == "design_recce")
    step["performer"] = {"people_from_field": "design_exec"}
    assert reassign.step_level(doc, flow, "design_recce") == 1
    assert reassign.step_level(doc, flow, "design_recce", {"design": 3}) == 3
    assert reassign.may_reassign(doc, flow, "design_recce", {"design": 2})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"design": 1})


# --- issue 499: several picked steps, of one case or more -----------------------------------------


class Site:
    """Finance's steps on several cases, `<case>:<step>` -> its holder, behind the real checks:
    `open_task`, the policy, who may be picked and the hand-over; only the reads are faked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, steps: dict[str, str | None]) -> None:
        self.db, self.steps = FakeDb(), dict(steps)
        self.doc, self.flow = spend()
        self.doc["org"]["departments"].append({"key": "ops", "name": "Ops", "levels": []})
        self.flow["stages"].append(
            {
                "key": "run",
                "department": "ops",
                "tasks": [{"id": "ops_do", "performer": {"department": "ops", "level": 1}}],
            }
        )
        self.levels = {"finance": 3}
        self.barred: dict[str, set[uuid.UUID]] = {}
        self.fail: dict[str, Exception] = {}  # a task whose hand-over raises
        self.handed: list[tuple[str, str | None]] = []
        self.variables: list[tuple[str, dict]] = []
        self.people = [tasks.Candidate(BOB, "Bob", "bob@x.test")]
        self.cases = {c: uuid.uuid4() for c in dict.fromkeys(k.split(":")[0] for k in steps)}
        self.ctx: Any = SimpleNamespace(db=self.db, operaton=self, client=None)

        async def nobody(*_: Any) -> dict:
            return {}

        async def pickable(*_: Any) -> list:
            return self.people

        async def barred(ctx: Any, view: Any) -> set:
            return self.barred.get(view.task["id"], set())

        async def for_field(*_: Any) -> dict:
            return {"payer": {p.id: p for p in self.people}}

        async def nothing(*_: Any) -> None:
            return None

        async def no_links(*_: Any) -> list:
            return []

        self.identity_links, self.task_variable = no_links, nothing
        monkeypatch.setattr(tasks, "open_task", self.open_task)
        monkeypatch.setattr(tasks, "barred_approvers", barred)
        monkeypatch.setattr(tasks, "people_for", for_field)
        monkeypatch.setattr(reassign, "eligible", pickable)
        monkeypatch.setattr(reassign, "_memberships", nobody)

    def task(self, task_id: str) -> dict[str, Any]:
        key = task_id.split(":")[1].split("#")[0]
        return {"id": task_id, "taskDefinitionKey": key, "assignee": self.steps[task_id]}

    async def open_task(self, ctx: Any, user_id: Any, task_id: str) -> Any:
        if task_id not in self.steps:
            raise NotFound("No such task")
        code, key = task_id.split(":")
        case = SimpleNamespace(id=self.cases[code], code=code, flow="spend", release_version=1)
        return SimpleNamespace(
            task=self.task(task_id),
            item=SimpleNamespace(name=key, item=None),
            case=case,
            release=SimpleNamespace(workflow=self.doc),
            me=SimpleNamespace(id=user_id, levels=self.levels, roles=frozenset()),
            hidden=frozenset(),
            offered=frozenset(),
        )

    async def all_tasks(self, query: dict) -> list[dict]:
        code = query["processInstanceBusinessKey"]
        return [self.task(t) for t in self.steps if t.startswith(f"{code}:")]

    async def hand(self, task_id: str, user_id: str | None) -> None:
        if task_id in self.fail:
            raise self.fail[task_id]
        self.steps[task_id] = user_id
        self.handed.append((task_id, user_id))

    async def restore_holder(self, task: dict) -> None:
        self.steps[task["id"]] = task["assignee"]

    async def find_instances(self, query: dict) -> list[dict]:
        return [{"id": query["businessKey"]}]

    async def variable(self, *_: Any) -> Any:
        return ASHA

    async def set_variables(self, instance_id: str, values: dict) -> None:
        self.variables.append((instance_id, values))

    def move(self, first: str, *others: str, **call: Any) -> Any:
        call = {"reason": "cover"} | call
        return asyncio.run(
            reassign.reassign(
                self.ctx, uuid.uuid4(), first, uuid.UUID(BOB), others=list(others), **call
            )
        )

    def rows(self, table: str) -> list[dict]:
        start = f"insert into app.{table}"
        return [e[2] for e in self.db.log if e[0] == "sql" and e[1].startswith(start)]


def test_every_picked_step_gets_its_own_line_and_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two of Asha's three steps, from a person field and from a group: a history row and a notice
    each, their open questions end, and the third stays hers."""
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "A:fin_check": ASHA, "A:fin_cfo": ASHA})
    done = site.move("A:fin_pick", "A:fin_check", "A:fin_pick")  # sent twice: once is enough
    assert done.moved == ["A:fin_pick", "A:fin_check"]
    assert site.steps == {"A:fin_pick": BOB, "A:fin_check": BOB, "A:fin_cfo": ASHA}
    rows = site.rows("task_reassignments")
    assert [(r["o"], r["f"], r["fr"], r["r"]) for r in rows] == [
        ("A:fin_pick", "payer", uuid.UUID(ASHA), "cover"),
        ("A:fin_check", "", uuid.UUID(ASHA), "cover"),
    ]
    # issue 500: for each step one event to Asha, who lost it, and one to Bob, who has it
    assert [(e["kind"], e["payload"]["user"]) for e in site.rows("events")] == [
        ("step_reassigned", ASHA),
        ("task_assigned", BOB),
    ] * 2
    ended = [e[2] for e in site.db.log if e[0] == "sql" and "app.task_delegations" in e[1]]
    assert ended == [{"ids": ["A:fin_pick"]}, {"ids": ["A:fin_check"]}]
    assert site.variables == [] and site.rows("case_values") == []


def test_one_step_that_cannot_move_holds_back_all_and_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Separation of duties on one, another department's on the next: both named, none moved."""
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "B:fin_check": ASHA, "B:ops_do": ASHA})
    site.barred["B:fin_check"] = {uuid.UUID(BOB)}
    with pytest.raises(UnprocessableContent) as refused:
        site.move("A:fin_pick", "B:fin_check", "B:ops_do")
    e = refused.value
    assert e.detail is not None and e.detail.startswith("Nothing was moved. fin_check on B: You ")
    assert "ops_do on B: You can't reassign this step" in e.detail and "fin_pick" not in e.detail
    assert [x.path for x in e.errors or []] == ["/task_ids/0", "/task_ids/1"]
    assert site.handed == [] and site.db.log == []


def test_a_step_the_person_may_not_see_is_a_404_that_names_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "A:ops_do": ASHA})
    with pytest.raises(NotFound) as refused:
        site.move("A:fin_pick", "A:ops_do", "B:secret")
    assert refused.value.detail == reassign.GONE  # nor the one that is refused and visible
    assert site.handed == []


def test_a_failure_inside_a_case_puts_its_steps_back(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "A:fin_check": None, "B:fin_check": ASHA})
    site.fail["A:fin_check"] = RuntimeError("engine down")
    with pytest.raises(RuntimeError):  # the opened step's own case: nothing at all moves
        site.move("A:fin_pick", "A:fin_check", "B:fin_check")
    assert site.steps == {"A:fin_pick": ASHA, "A:fin_check": None, "B:fin_check": ASHA}
    assert site.rows("task_reassignments") == []


def test_a_later_case_that_fails_is_reported_and_the_rest_still_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = Site(monkeypatch, {f"{c}:fin_check": ASHA for c in "ABC"} | {"B:fin_pick": ASHA})
    site.fail["B:fin_pick"] = NotFound("Not found")  # completed between the check and the move
    done = site.move("A:fin_check", "B:fin_check", "B:fin_pick", "C:fin_check")
    assert done.moved == ["A:fin_check", "C:fin_check"]
    assert [(n.task_id, n.case_code, n.reason) for n in done.not_moved] == [
        ("B:fin_check", "B", "It isn't open any more"),
        ("B:fin_pick", "B", "It isn't open any more"),
    ]
    assert site.steps["B:fin_check"] == ASHA  # B went back whole


def test_an_engine_that_stops_answering_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(monkeypatch, {f"{c}:fin_check": ASHA for c in "ABC"})
    site.fail["B:fin_check"] = RuntimeError("engine down")
    done = site.move("A:fin_check", "B:fin_check", "C:fin_check")
    assert done.moved == ["A:fin_check"]
    assert [(n.case_code, n.reason) for n in done.not_moved] == [
        ("B", "Something went wrong"),
        ("C", "Not tried, because an earlier case failed"),
    ]
    assert site.handed == [("A:fin_check", BOB)]


def test_later_steps_change_the_field_of_each_case_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "A:fin_check": ASHA, "B:fin_pick": ASHA})
    site.move("A:fin_pick", "A:fin_check", "B:fin_pick", later_steps=True)
    assert site.variables == [("A", {"payer": BOB}), ("B", {"payer": BOB})]
    assert [r["f"] for r in site.rows("case_values")] == ["payer", "payer"]
    assert len(site.rows("task_reassignments")) == 3


def test_later_steps_need_the_right_to_change_the_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """The field also assigns a step of Ops, where the caller has no level; and a list that covers
    one of its steps without naming them refuses it too."""
    site = Site(monkeypatch, {"A:fin_pick": ASHA, "A:fin_check": ASHA})
    ops_step = site.flow["stages"][1]["tasks"][0]
    ops_step["performer"] = {"from_field": "payer"}
    with pytest.raises(Forbidden, match="later steps"):
        site.move("A:fin_pick", later_steps=True)
    site.levels["ops"] = 2
    entry = {"step": "ops_do", "by": [{"role": "cfo"}]}
    site.flow["reassign"] = {"by": "level_above", "exceptions": [entry]}
    with pytest.raises(Forbidden, match="later steps"):
        site.move("A:fin_pick", later_steps=True)
    with pytest.raises(UnprocessableContent, match="person field"):
        site.move("A:fin_check", later_steps=True)
    with pytest.raises(UnprocessableContent, match="not to a group"):
        site.move("A:fin_pick", later_steps=True, to_group=True)
    assert site.handed == [] and site.variables == []
    site.move("A:fin_pick")  # the step alone still moves
    assert site.steps["A:fin_pick"] == BOB


def test_one_person_never_gets_two_votes_on_one_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 218: an approval two people decide has one task each; both to Bob couldn't finish."""
    votes = {"A:fin_check#1": ASHA, "A:fin_check#2": None}
    site = Site(monkeypatch, votes)
    monkeypatch.setattr(reassign, "_counted", lambda *_: True)
    with pytest.raises(UnprocessableContent, match="only one of this step's approvals"):
        site.move("A:fin_check#1", "A:fin_check#2")
    assert site.steps == votes
    site.steps["A:fin_check#2"] = BOB  # his already, not decided yet
    with pytest.raises(UnprocessableContent, match="only one of this step's approvals"):
        site.move("A:fin_check#1")
    assert site.steps["A:fin_check#1"] == ASHA


# --- issue 500: whoever lost the step is told ----------------------------------------------------


def test_reassigning_a_step_to_oneself_is_taking_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asha is told, once, and nobody tells the taker of their own act."""
    site = Site(monkeypatch, {"A:fin_check": ASHA})
    asyncio.run(
        reassign.reassign(site.ctx, uuid.UUID(BOB), "A:fin_check", uuid.UUID(BOB), reason="mine")
    )
    (event,) = site.rows("events")
    assert (event["kind"], event["actor"]) == ("step_taken", uuid.UUID(BOB))
    assert event["payload"] == {"user": ASHA, "to": BOB}


def test_whoever_only_the_field_named_lost_no_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """The step is Bob's already and only the field changes to him: history has the line, and no
    event says that the person the field named held it ("Taken by" reads these)."""
    site = Site(monkeypatch, {"A:fin_pick": BOB})
    monkeypatch.setattr(reassign, "changes_the_field", lambda *_: True)
    site.move("A:fin_pick", later_steps=True)
    assert [r["fr"] for r in site.rows("task_reassignments")] == [uuid.UUID(ASHA)]
    assert [e["kind"] for e in site.rows("events")] == ["task_assigned"]

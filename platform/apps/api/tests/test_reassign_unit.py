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
from zm_api.errors import Forbidden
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
        holder="asha",
        latest="asha",
        moved=["t1", "t2"],
        changed=[("root", None), ("design", "asha")],
    )
    asyncio.run(reassign._undo(SimpleNamespace(operaton=engine), "design_exec", done))  # type: ignore[arg-type]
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
        return SimpleNamespace(scalar_one_or_none=lambda: ASHA)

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
        self.values = {"root": ASHA, "stage": ASHA}

    def _call(self, *call: Any) -> None:
        assert not self.db.transaction_open(), f"a transaction is open during {call}"
        self.calls.append(call)
        if self.fail == call[0]:
            raise RuntimeError("engine down")

    async def all_tasks(self, query: Any) -> list[dict]:
        self._call("all_tasks")
        return [
            {"id": f"t-{k}", "taskDefinitionKey": k, "assignee": a} for k, a in self.steps.items()
        ]

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        self._call("assignee", task_id, user_id)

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
        task={"id": f"t-{key}", "taskDefinitionKey": key},
        case=case,
        release=SimpleNamespace(workflow=workflow),
        me=SimpleNamespace(levels={"design": 2}),
        hidden=frozenset(),
    )
    picked = tasks.Candidate(id=BOB, name="Bob", email="bob@x.test")
    found = reassign.Reassignable(view, "design_exec", tasks.Pickable("Design", [picked]))  # type: ignore[arg-type]
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="x")), found


def run(monkeypatch: pytest.MonkeyPatch, db: FakeDb, engine: RecordingEngine, key: str) -> Any:
    ctx, found = world(db, engine, key)

    async def reassignable(*_: Any) -> Any:
        return found

    monkeypatch.setattr(reassign, "reassignable", reassignable)
    return asyncio.run(reassign.reassign(ctx, uuid.uuid4(), f"t-{key}", uuid.UUID(BOB)))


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
    assert kinds[0].startswith("select pg_advisory_lock")
    assert kinds[-1].startswith("select pg_advisory_unlock")
    assert kinds.index("begin") > 0 and kinds.count("begin") == 1  # one write transaction
    assert not db.transaction_open()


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


def test_two_open_steps_from_one_field_move_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Design L2 reassigns one of two open steps Asha holds, both assigned from design_exec: the
    field is the person for the whole case, so both go to Bob. A third step held by someone else
    stays."""
    db = FakeDb()
    engine = RecordingEngine(
        db, {"design_recce": ASHA, "design_2d": ASHA, "design_3d": "someone-else"}
    )
    run(monkeypatch, db, engine, "design_recce")
    moved = {c[1]: c[2] for c in engine.calls if c[0] == "assignee"}
    assert moved == {"t-design_recce": BOB, "t-design_2d": BOB}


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
    found.view.hidden = frozenset({"design_exec"})

    async def open_task(*_: Any) -> Any:
        return found.view

    monkeypatch.setattr(tasks, "open_task", open_task)
    with pytest.raises(Forbidden, match="can't see who this step is for"):
        asyncio.run(reassign.reassignable(ctx, uuid.uuid4(), "t-design_recce"))
    with pytest.raises(Forbidden):
        asyncio.run(reassign.reassign(ctx, uuid.uuid4(), "t-design_recce", uuid.UUID(BOB)))
    assert engine.calls == [] and db.log == []

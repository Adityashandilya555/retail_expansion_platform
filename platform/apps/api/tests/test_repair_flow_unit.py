"""#243 repair.plan and repair.repair against a fake database and a fake engine."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import cases, repair, tasks
from zm_api.errors import Conflict, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import OperatonError
from zm_compiler import compile
from zm_schema import migrate

from .test_tasks_unit import matrix_retail

DOC = matrix_retail()
FLOW = DOC["flows"][0]["key"]
CASE = tasks.Case(
    id=uuid.uuid4(),
    code="MX-0001",
    flow=FLOW,
    release_version=1,
    process_instance_id="pi-1",
    created_at=None,  # type: ignore[arg-type]
)


LOCK_PARAMS: list[Any] = []
ROUTING = compile(migrate(DOC), "pilot-local").routing_vars


class Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def __iter__(self) -> Any:
        return iter(self.rows)

    def scalar_one(self) -> Any:
        return self.rows[0]


class FakeConn:
    def __init__(self, repairs: list[Any], log: list[str]) -> None:
        self.repairs, self.log = repairs, log

    @asynccontextmanager
    async def begin(self) -> Any:
        yield self

    async def rollback(self) -> None: ...

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Result:
        sql = str(stmt)
        if "routing_vars" in sql:
            return Result([ROUTING])
        if "from app.releases" in sql:
            return Result([SimpleNamespace(version=1, workflow=DOC)])
        if "select cancelled" in sql:
            return Result([SimpleNamespace(cancelled=c) for c in self.repairs])
        self.log.append(sql)
        if "pg_advisory" in sql:
            self.log.append(f"lock {params}")
            LOCK_PARAMS.append(params)
        if "insert into app.case_repairs" in sql:
            self.log.append(f"repair {params}")
            return Result([7])
        return Result([])


class FakeDb:
    def __init__(self, repairs: list[Any] | None = None) -> None:
        self.log: list[str] = []
        self.repairs = repairs or []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield FakeConn(self.repairs, self.log)

    begin = connect


class Engine:
    def __init__(
        self,
        *,
        status: str = "open",
        running: tuple[str, ...] = ("legal", "finance"),
        history: list[dict] | None = None,
    ) -> None:
        self.status, self.running, self.history = status, running, history or []
        self.calls: list[tuple] = []
        self.restarted = False

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[dict]:
        return [{"processInstanceId": ids[0], "name": "case_status", "value": self.status}]

    async def activity_instances(self, pid: str) -> dict:
        if pid.startswith("child-"):  # a stage's own process, at its open step
            return {
                "childActivityInstances": [{"id": f"{pid}:task", "activityId": "legal_dd"}],
                "childTransitionInstances": [{"id": f"{pid}:waiting", "activityId": "x"}],
            }
        kids = [{"id": f"call_{k}:1", "activityId": f"call_{k}"} for k in self.running]
        return {
            "childActivityInstances": [
                {"id": "x", "activityId": "other", "childActivityInstances": kids}
            ]
        }

    async def all_tasks(self, query: dict) -> list[dict]:
        return [
            {"id": "t-dd", "name": "DD checklist", "taskDefinitionKey": "legal_dd_checklist"},
            {"id": "t-ca", "name": "CA entry", "taskDefinitionKey": "fin_ca_entry"},
        ]

    async def history_activities(self, pid: str) -> list[dict]:
        return self.history

    async def history_instance(self, pid: str) -> dict:
        return {"id": pid, "processDefinitionId": "def-1"}

    async def modify(self, pid: str, instructions: list, annotation: str) -> None:
        self.calls.append(("modify", pid, instructions, annotation))

    async def restart(self, definition: str, ids: list[str], instructions: list) -> None:
        self.calls.append(("restart", definition, ids, instructions))
        self.restarted = True

    async def find_instances(self, query: dict) -> list[dict]:
        self.calls.append(("find", query))
        if "superProcessInstance" in query:
            return [
                {"id": f"child-{k}", "definitionKey": f"zm_pilot_local__{FLOW}__{k}"}
                for k in self.running
            ]
        return [{"id": "pi-2"}] if self.restarted else []  # the closed pi-1 isn't running

    async def variable_names(self, pid: str) -> set[str]:
        return {"initiator", "bd_review_draft_outcome"}  # kept by the restart; no lic_* among them

    async def set_variables(self, pid: str, values: dict) -> None:
        self.calls.append(("vars", pid, values))


def ctx(engine: Engine, repairs: list[Any] | None = None) -> Any:
    return SimpleNamespace(
        db=FakeDb(repairs), operaton=engine, client=SimpleNamespace(slug="pilot-local")
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def plan(
    engine: Engine,
    action: str,
    stage: str,
    branches: list[str] | None = None,
    restart: bool = False,
    **kw: Any,
):
    return run(
        repair.plan(ctx(engine, **kw), CASE, action, stage, branches, restart_running=restart)  # type: ignore[arg-type]
    )


def test_move_cancels_every_running_stage_and_starts_the_target() -> None:
    found = plan(Engine(), "move", "design")
    assert found.starts == ["design"]
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_design"},  # first: see repair.plan
        {"type": "cancel", "activityInstanceId": "call_legal:1"},
        {"type": "cancel", "activityInstanceId": "call_finance:1"},
    ]
    assert {(c.task_id, c.stage) for c in found.cancels} == {("t-dd", "legal"), ("t-ca", "finance")}
    assert found.cancelled[0]["task_ids"] == ["t-dd"]


def test_move_with_branches_cancels_only_those() -> None:
    found = plan(Engine(), "move", "design", ["legal"])
    assert [i.get("activityInstanceId") for i in found.instructions[1:]] == ["call_legal:1"]
    assert [c.stage for c in found.cancels] == ["legal"]


def test_move_guards() -> None:
    with pytest.raises(UnprocessableContent):
        plan(Engine(), "move", "nowhere")
    with pytest.raises(UnprocessableContent):
        plan(Engine(), "move", "design", ["closure"])  # not running
    with pytest.raises(Conflict):
        plan(Engine(running=("legal",)), "move", "legal")  # the only one: nothing changes
    with pytest.raises(Conflict):
        plan(Engine(running=()), "move", "design")
    with pytest.raises(Conflict):
        plan(Engine(), "move", "legal", ["finance"])  # running, and not cancelled
    with pytest.raises(Conflict):
        plan(Engine(status="closed"), "move", "design")


def test_a_move_to_a_running_stage_restarts_its_own_process_in_one_request() -> None:
    """#367: its call activity is never restarted (that would leave two of its process). Only
    the settle flow asks for it: the repair dialog's move keeps its behaviour (guards above)."""
    for running in [("legal",), ("legal", "finance")]:
        found = plan(Engine(running=running), "move", "legal", restart=True)
        assert found.instance_id == "child-legal"
        assert found.instructions == [
            {"type": "startBeforeActivity", "activityId": "start"},
            {"type": "cancel", "activityInstanceId": "child-legal:task"},
            {"type": "cancel", "transitionInstanceId": "child-legal:waiting"},
        ]
        assert found.cancelled == []  # no stage run ends
        assert [(c.task_id, c.stage) for c in found.cancels] == [("t-dd", "legal")]
        assert found.notes == (
            ["The other running stages keep running"] if len(running) > 1 else []
        )
    with pytest.raises(Conflict):  # the others go apart
        plan(Engine(), "move", "legal", ["legal", "finance"], restart=True)


def test_a_restart_takes_the_stage_by_its_whole_process_key() -> None:
    """Greptile on PR 381: a sub-flow named `legal` (used under another key) runs a process whose
    key ends in `__legal` too; reopening the Legal stage must not restart that one."""

    class WithSubflow(Engine):
        async def find_instances(self, query: dict) -> list[dict]:
            found = await super().find_instances(query)
            if "superProcessInstance" in query:
                return [{"id": "child-sub", "definitionKey": "zm_pilot_local__sub__legal"}, *found]
            return found

    assert plan(WithSubflow(running=("legal",)), "move", "legal", restart=True).instance_id == (
        "child-legal"
    )


def test_skip_cancels_the_stage_and_continues_after_it() -> None:
    found = plan(Engine(), "skip", "legal")
    assert found.instructions == [
        {
            "type": "startAfterActivity",
            "activityId": "call_legal",
            "variables": {
                "legal_result": {"value": "skipped", "type": "String"},
                "m_legal": {"value": "skipped", "type": "String"},
            },
        },
        {"type": "cancel", "activityInstanceId": "call_legal:1"},
    ]
    assert found.starts == ["design"]
    with pytest.raises(Conflict):
        plan(Engine(), "skip", "design")  # not running


def call(stage: str, i: str, canceled: bool = True) -> dict:
    return {
        "id": i,
        "activityId": f"call_{stage}",
        "canceled": canceled,
        "processDefinitionId": "def-0",  # the release it ran on, before the case moved
    }


CLOSED = [
    call("bd_qualification", "a0", False),
    call("bd_loi", "a1", False),
    call("legal", "a2"),
    call("finance", "a3"),
]


def test_reopen_restarts_at_the_stage_with_the_parallel_branches() -> None:
    found = plan(Engine(status="closed:legal", history=CLOSED), "reopen", "legal")
    assert found.definition_id == "def-1"
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "startBeforeActivity", "activityId": "call_finance"},
    ]
    assert found.starts == ["legal", "finance"]
    assert {c["activity_instance_id"] for c in found.cancelled} == {"a2", "a3"}
    # an earlier repair's cancelled run isn't the close's
    earlier = plan(
        Engine(status="closed:legal", history=CLOSED),
        "reopen",
        "legal",
        repairs=[[{"activity_instance_id": "a3", "stage": "finance", "task_ids": []}]],
    )
    assert earlier.starts == ["legal"]


def test_a_rejected_case_reopens_as_a_closed_one_does() -> None:
    """Issue 552: an approval's reject closed the case before, and a closed case can be reopened."""
    found = plan(Engine(status="rejected:legal", history=CLOSED), "reopen", "legal")
    assert found.starts == ["legal", "finance"]


def test_reopen_guards() -> None:
    with pytest.raises(Conflict):
        plan(Engine(status="open"), "reopen", "legal")
    with pytest.raises(Conflict):
        plan(Engine(status="closed:legal", history=[]), "reopen", "legal")


def body(action: str, stage: str, **kw: Any) -> repair.RepairIn:
    return repair.RepairIn(action=action, stage=stage, reason="because", **kw)  # type: ignore[arg-type]


def do(engine: Engine, action: str, stage: str, kind: str = "client") -> tuple[Any, Any]:
    c = ctx(engine)
    out = run(repair.repair(c, uuid.uuid4(), kind, "MX-0001", body(action, stage)))  # type: ignore[arg-type]
    return out, c


@pytest.fixture(autouse=True)
def case_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def by_code(conn: Any, codes: Any) -> dict:
        return {"MX-0001": CASE}

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels=LEVELS["now"], roles=ROLES["now"])

    async def visible(*_: Any) -> bool:
        return VISIBLE["now"]

    LEVELS["now"], VISIBLE["now"], ROLES["now"] = {"management": 1}, True, frozenset()
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases, "visible", visible)


LEVELS: dict[str, dict[str, int]] = {}
ROLES: dict[str, frozenset[str]] = {}
VISIBLE: dict[str, bool] = {}


def test_a_move_is_one_modification_and_is_recorded() -> None:
    engine = Engine()
    out, c = do(engine, "move", "design")
    assert out.id == 7 and out.process_instance_id == "pi-1"
    (name, pid, instructions, annotation) = engine.calls[0]
    assert (name, pid) == ("modify", "pi-1") and len(instructions) == 3 and "because" in annotation
    assert any("pg_advisory_xact_lock" in line for line in c.db.log)
    assert any("insert into app.case_repairs" in line for line in c.db.log)
    assert not any("insert into app.case_instances" in line for line in c.db.log)


def test_a_reopen_relinks_the_case_to_the_new_instance() -> None:
    engine = Engine(status="closed:legal", history=CLOSED)
    out, c = do(engine, "reopen", "legal")
    assert out.process_instance_id == "pi-2"
    assert [x[0] for x in engine.calls] == ["find", "restart", "find", "vars", "find", "vars"]
    assert engine.calls[3] == ("vars", "pi-2", {"case_status": "open"})
    # #243: the reopened instance gets the start's null seeds, but not over what it kept
    seeded = engine.calls[5][2]
    assert engine.calls[5][1] == "pi-2" and seeded["lic_fssai"] is None
    assert "bd_review_draft_outcome" not in seeded and set(seeded.values()) == {None}
    assert any("insert into app.case_instances" in line for line in c.db.log)
    assert any("update app.cases set process_instance_id" in line for line in c.db.log)


def test_a_reopen_whose_new_instance_cannot_be_found_is_422() -> None:
    engine = Engine(status="closed:legal", history=CLOSED)

    async def only_old(query: dict) -> list[dict]:
        return []

    engine.find_instances = only_old  # type: ignore[method-assign]
    with pytest.raises(UnprocessableContent):
        do(engine, "reopen", "legal")


def test_the_owner_path_skips_the_user_checks() -> None:
    LEVELS["now"], VISIBLE["now"] = {}, False  # nobody, out of scope: an owner is still allowed
    out, _ = do(Engine(), "skip", "legal", kind="owner")
    assert out.case_code == "MX-0001"
    previewed = run(
        repair.preview(ctx(Engine()), uuid.uuid4(), "owner", "MX-0001", "skip", "legal")  # type: ignore[arg-type]
    )
    assert previewed.starts == ["design"] and previewed.cancels[0].task_id == "t-dd"


def test_a_client_is_404_out_of_scope_before_403_and_403_without_the_right() -> None:
    VISIBLE["now"] = False
    with pytest.raises(NotFound):
        do(Engine(), "skip", "legal")
    VISIBLE["now"], LEVELS["now"] = True, {"bd": 2}
    with pytest.raises(Forbidden):
        do(Engine(), "skip", "legal")


def test_a_role_in_repair_by_lets_its_holder_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    """#511: a Business admin role named in repair_by repairs; the management level no longer
    does once it isn't named."""
    flow = DOC["flows"][0]
    monkeypatch.setitem(flow, "repair_by", [{"role": "business_admin"}])
    VISIBLE["now"], LEVELS["now"], ROLES["now"] = True, {"management": 1}, frozenset()
    with pytest.raises(Forbidden):
        do(Engine(), "move", "design")
    LEVELS["now"], ROLES["now"] = {}, frozenset({"business_admin"})
    out, _ = do(Engine(), "move", "design")
    assert out.id == 7


def test_an_unknown_case_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(conn: Any, codes: Any) -> dict:
        return {}

    monkeypatch.setattr(tasks, "_cases_by_code", none)
    with pytest.raises(NotFound):
        do(Engine(), "skip", "legal")


def test_repaired_states_map_each_cancelled_run() -> None:
    rows = [
        SimpleNamespace(action="skip", cancelled=[{"activity_instance_id": "a"}]),
        SimpleNamespace(action="move", cancelled=[{"activity_instance_id": "b"}]),
    ]
    assert repair.repaired_states(rows) == {"a": "skipped", "b": "queued"}


def test_a_case_lists_its_earlier_instances_before_the_current() -> None:
    class Conn(FakeConn):
        async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Result:
            return Result(
                [SimpleNamespace(instance_id="old-1"), SimpleNamespace(instance_id="old-2")]
            )

    found = run(cases.instances(Conn([], []), CASE))  # type: ignore[arg-type]
    assert found == ["old-1", "old-2", "pi-1"]


def start_join(k: str = "design") -> dict:
    return {"type": "startBeforeActivity", "activityId": f"join_{k}"}


def done(stage: str, i: str) -> dict:
    return call(stage, i, False) | {"endTime": "2026-12-01T10:00:00.000+0000"}


def test_a_move_back_gives_the_join_the_token_of_a_branch_that_is_done() -> None:
    """C1: design is `after: [legal, finance]`; finance finished, design is running. Moving to
    legal restarts legal only, so the join needs finance's token as well."""
    history = [done("bd_loi", "h0"), done("legal", "h1"), done("finance", "h2")]
    found = plan(Engine(running=("design",), history=history), "move", "legal")
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "cancel", "activityInstanceId": "call_design:1"},
        start_join(),
    ]
    # finance still running: it sends its own token
    open_finance = Engine(running=("legal", "finance"), history=[done("bd_loi", "h0")])
    assert start_join() not in plan(open_finance, "move", "design").instructions


def test_a_branch_its_run_if_skipped_still_gives_the_join_its_token() -> None:
    """issue 216: finance was skipped (`skip_finance`, no `call_finance`), design is running."""
    skipped = {"activityId": "skip_finance", "endTime": "2026-12-01T10:00:00.000+0000"}
    history = [done("bd_loi", "h0"), done("legal", "h1"), skipped]
    found = plan(Engine(running=("design",), history=history), "move", "legal")
    assert start_join() in found.instructions


def test_a_reopen_gives_the_join_the_token_of_a_branch_that_finished_before_the_close() -> None:
    history = [done("bd_loi", "a1"), done("finance", "a3"), call("legal", "a2")]
    found = plan(Engine(status="closed:legal", history=history), "reopen", "legal")
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        start_join(),
    ]
    assert found.starts == ["legal"]
    # finance was cut short with legal: it restarts, so no token for it
    cut = plan(Engine(status="closed:legal", history=CLOSED), "reopen", "legal")
    assert start_join() not in cut.instructions


def test_a_reopen_is_refused_while_the_case_has_a_running_instance() -> None:
    engine = Engine(status="closed:legal", history=CLOSED)
    engine.restarted = True  # an instance with the business key is running
    with pytest.raises(Conflict):
        plan(engine, "reopen", "legal")


def test_a_repair_takes_the_case_lock_and_reads_the_case_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I1: a double submit: the second plans from the case row as the first left it."""
    engine = Engine(status="closed:legal", history=CLOSED)
    c = ctx(engine)
    moved = SimpleNamespace(**{**CASE.__dict__, "process_instance_id": "pi-2"})

    async def by_code(conn: Any, codes: Any) -> dict:
        c.db.log.append("read case")
        return {"MX-0001": moved}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    seen: list[str] = []

    async def fake_plan(_: Any, case: Any, *a: Any, **kw: Any) -> repair.Plan:
        seen.append(case.process_instance_id)
        raise Conflict("Only a closed case can be reopened")

    monkeypatch.setattr(repair, "plan", fake_plan)
    with pytest.raises(Conflict):
        run(repair.repair(c, uuid.uuid4(), "owner", "MX-0001", body("reopen", "legal")))
    assert seen == ["pi-2"]
    lock = next(i for i, line in enumerate(c.db.log) if "pg_advisory_xact_lock" in line)
    assert lock < c.db.log.index("read case", lock)


def test_the_relink_is_written_before_the_variables_are_set() -> None:
    engine = Engine(status="closed:legal", history=CLOSED)

    async def failing(pid: str, values: dict) -> None:
        raise OperatonError("set_variables", 500, "X")

    engine.set_variables = failing  # type: ignore[method-assign]
    c = ctx(engine)
    with pytest.raises(UnprocessableContent):
        run(repair.repair(c, uuid.uuid4(), "client", "MX-0001", body("reopen", "legal")))
    assert any("update app.cases set process_instance_id" in line for line in c.db.log)
    assert not any("insert into app.case_repairs" in line for line in c.db.log)


class FullPool(FakeDb):
    """One connection is free, and none once a repair is saved (#749)."""

    held = 0

    @asynccontextmanager
    async def connect(self) -> Any:
        if self.held or any("insert into app.case_repairs" in line for line in self.log):
            raise PoolTimeout("QueuePool limit")
        self.held += 1
        try:
            yield FakeConn(self.repairs, self.log)
        finally:
            self.held -= 1

    begin = connect


def test_a_reopen_without_a_second_connection_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#749: else the engine runs a process the case doesn't point at, and a retry is refused."""

    async def take_back(ctx: Any, case: Any, names: Any, had: dict[str, Any]) -> None:
        had["pi-1"] = {"m_legal": "done"}

    monkeypatch.setattr(repair, "_take_back", take_back)
    engine = Engine(status="closed:legal", history=CLOSED)
    c = ctx(engine)
    c.db = FullPool()
    with pytest.raises(PoolTimeout):
        run(repair.repair(c, uuid.uuid4(), "client", "MX-0001", body("reopen", "legal")))
    assert "restart" not in [x[0] for x in engine.calls]
    assert ("vars", "pi-1", {"m_legal": "done"}) in engine.calls  # its marks are back
    c.db = FakeDb()
    out = run(repair.repair(c, uuid.uuid4(), "client", "MX-0001", body("reopen", "legal")))
    assert out.process_instance_id == "pi-2"


def test_a_saved_repair_needs_no_connection_to_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """#749: the waiting steps are woken with what was read before; a full pool can't say 503."""
    woken: list[Any] = []

    async def wake(operaton: Any, workflow: Any, *_: Any) -> None:
        woken.append(workflow)

    monkeypatch.setattr(repair.step_gates, "wake", wake)
    c = ctx(Engine())
    c.db = FullPool()
    assert run(repair.repair(c, uuid.uuid4(), "client", "MX-0001", body("skip", "legal"))).id == 7
    assert woken == [DOC]


def test_a_blank_reason_is_refused() -> None:
    for reason in ("", "   \n"):
        with pytest.raises(ValueError):
            repair.RepairIn(action="skip", stage="legal", reason=reason)
    assert repair.RepairIn(action="skip", stage="legal", reason="  why ").reason == "why"


def test_the_repair_lock_binds_the_case_id_as_text() -> None:
    LOCK_PARAMS.clear()
    do(Engine(), "skip", "legal")
    assert [type(p["c"]) for p in LOCK_PARAMS] == [str]


def test_a_stage_stuck_before_it_started_is_moved_by_its_transition_instance() -> None:
    """#261: a stage whose start is a job (waiting, or an incident) is a transition instance in
    the tree: the owner can still move the case off it, cancelling it by `transitionInstanceId`."""

    class Waiting(Engine):
        async def activity_instances(self, pid: str) -> dict:
            return {"childTransitionInstances": [{"id": "tr-1", "activityId": "call_legal"}]}

    found = plan(Waiting(), "move", "design")
    assert found.instructions[:2] == [
        {"type": "startBeforeActivity", "activityId": "call_design"},
        {"type": "cancel", "transitionInstanceId": "tr-1"},
    ]


def test_a_reopen_seeds_a_for_each_count_from_the_case_only_where_it_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 218: a for-each over a field filled before the close runs its items again, not
    none (a null count runs zero); an instance that kept its count keeps it."""

    async def counts(conn: Any, ids: list[Any], workflow: Any) -> dict[Any, dict[str, int]]:
        assert ids == [CASE.id] and workflow == DOC
        return {CASE.id: {"stores_count": 3}}

    monkeypatch.setattr(tasks, "case_counts", counts)
    engine = Engine()
    engine.restarted = True  # pi-2 runs
    run(repair._seed(ctx(engine), CASE, "pi-2"))
    [(_, pid, seeded)] = [c for c in engine.calls if c[0] == "vars"]
    assert pid == "pi-2" and seeded["stores_count"] == 3
    assert seeded["lic_fssai"] is None and "bd_review_draft_outcome" not in seeded

    async def kept(pid: str) -> set[str]:
        return {"stores_count"}

    engine = Engine()
    engine.restarted = True
    engine.variable_names = kept  # type: ignore[method-assign]
    run(repair._seed(ctx(engine), CASE, "pi-2"))
    [(_, _, again)] = [c for c in engine.calls if c[0] == "vars"]
    assert "stores_count" not in again


def test_the_preview_notes_what_a_repair_means_for_the_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 247: a stage moved back to after it finished gets its cleanup twice on a close; a
    reopen after a cleanup carries on with that stage's work undone."""
    legal = next(s for s in DOC["flows"][0]["stages"] if s["key"] == "legal")
    monkeypatch.setitem(legal, "cleanup", [{"id": "cancel_agreement"}])  # read by key only
    history = [done("bd_loi", "h0"), done("legal", "h1"), done("finance", "h2")]
    back = plan(Engine(running=("design",), history=history), "move", "legal")
    assert back.notes == [
        f"{legal['name']} finished before: its cleanup will run twice if the case closes"
    ]
    first = plan(
        Engine(running=("legal", "finance"), history=[done("bd_loi", "h0")]), "move", "design"
    )
    assert first.notes == []
    cleaned = [
        *CLOSED,
        {"id": "c1", "activityId": "cleanup-bd_loi", "processDefinitionId": "def-1"},
    ]
    reopened = plan(Engine(status="closed:legal", history=cleaned), "reopen", "legal")
    bd = next(s for s in DOC["flows"][0]["stages"] if s["key"] == "bd_loi")
    assert reopened.notes == [
        f"{bd['name']}'s cleanup ran when the case closed: its work stays undone"
    ]
    assert plan(Engine(status="closed:legal", history=CLOSED), "reopen", "legal").notes == []


def test_a_move_keeps_a_stage_beside_the_target_running() -> None:
    """Audit of issue 410: Legal and Finance run beside each other. Cancelling Finance on a move
    to Legal would leave Design's join waiting for it for ever: by default it keeps running."""
    found = plan(Engine(), "move", "legal")
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "cancel", "activityInstanceId": "call_legal:1"},
    ]
    assert [c.stage for c in found.cancels] == ["legal"]


def test_a_stage_beside_the_target_cancelled_by_name_starts_again() -> None:
    found = plan(Engine(), "move", "legal", ["legal", "finance"])
    assert found.starts == ["legal", "finance"]
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "startBeforeActivity", "activityId": "call_finance"},
        {"type": "cancel", "activityInstanceId": "call_legal:1"},
        {"type": "cancel", "activityInstanceId": "call_finance:1"},
    ]
    assert any(n.endswith("starts again from its beginning") for n in found.notes)


def test_a_gated_or_early_stage_is_apart_and_starts_again_at_its_gate() -> None:
    """Issue 409's gated stage and issue 394's early one start from the case's start, at a gate
    of their own: no stage leads to them, so a move never reaches them again."""
    ms = {"stage": "legal", "step": "sign_loi"}
    stages = [
        {"key": "bd"},
        {"key": "legal", "after": ["bd"]},
        {"key": "design", "after": ["bd"]},
        {"key": "fitout", "after": [ms]},
        {"key": "launch", "after": ["design"]},
        {"key": "handover", "after": ["fitout", "launch"]},
    ]
    assert repair._apart(stages, set(), "legal") == {"design", "launch", "fitout", "handover"}
    assert repair._apart(stages, set(), "bd") == {"fitout"}  # nothing leads to it
    assert repair._apart(stages, {"launch"}, "design") == {"legal", "fitout", "launch", "handover"}
    assert repair._entry(stages, set(), "fitout") == "after_fitout"
    assert repair._entry(stages, {"launch"}, "launch") == "early_launch"
    assert repair._entry(stages, set(), "design") == "call_design"


def test_a_move_to_a_stage_waiting_at_its_gate_leaves_no_gate_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 546: else the stage would start a second time once its triggers are met."""

    class Waiting(Engine):
        async def activity_instances(self, pid: str) -> dict:
            tree = await super().activity_instances(pid)
            gate = {"id": "after_design:1", "activityId": "after_design"}
            tree["childActivityInstances"].append(gate)
            return tree

    found = asyncio.run(repair.plan(ctx(Waiting()), CASE, "move", "design"))
    assert {"type": "cancel", "activityInstanceId": "after_design:1"} in found.instructions
    found = asyncio.run(repair.plan(ctx(Waiting()), CASE, "move", "pe_budget"))
    assert "after_design:1" not in str(found.instructions)


# --- issue 844: a case that waits for an approval it missed ---------------------------------------


class Waiting(Engine):
    """The case waits at these points, and the stages `running` run beside them."""

    def __init__(self, *points: str, **kw: Any) -> None:
        super().__init__(**{"running": (), **kw})
        self.points = points

    async def activity_instances(self, pid: str) -> dict:
        found = await super().activity_instances(pid)
        kids = found["childActivityInstances"][0]["childActivityInstances"]
        return {
            "childActivityInstances": kids
            + [{"id": f"{p}:1", "activityId": p} for p in self.points]
        }


@pytest.fixture
def design_needs_it(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Design needs the approval of Legal's step."""
    doc = json.loads(json.dumps(DOC))
    stage = next(s for s in doc["flows"][0]["stages"] if s["key"] == "legal")
    step = next(t for t in tasks.tasks_in(stage["tasks"]))
    step["approval"] = {
        "chain": [{"approver": {"department": "legal", "level": 1}, "needed_by": ["design"]}]
    }

    async def workflows(*_: Any) -> dict:
        return {1: doc}

    monkeypatch.setattr(tasks, "_workflows", workflows)
    return doc


def test_a_case_waiting_before_a_stage_can_be_moved_back(design_needs_it: dict) -> None:
    history = [done("bd_loi", "h0"), done("legal", "h1"), done("finance", "h2")]
    found = plan(Waiting("hold_design", history=history), "move", "legal")
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "cancel", "activityInstanceId": "hold_design:1"},
        start_join(),
    ]


def test_a_move_to_a_stage_stops_at_its_waiting_point(design_needs_it: dict) -> None:
    found = plan(Engine(), "move", "design")
    assert found.instructions[0] == {"type": "startBeforeActivity", "activityId": "hold_design"}
    assert found.starts == ["design"]


def test_a_case_waiting_at_its_end_can_be_moved_back(design_needs_it: dict) -> None:
    found = plan(Waiting("hold__end"), "move", "legal")
    assert found.instructions == [
        {"type": "startBeforeActivity", "activityId": "call_legal"},
        {"type": "cancel", "activityInstanceId": "hold__end:1"},
    ]
    assert found.cancelled == []  # no run of a stage ended


def test_a_stage_that_waits_is_skipped_as_a_running_one(design_needs_it: dict) -> None:
    found = plan(Waiting("hold_design"), "skip", "design")
    assert found.instructions[1:] == [{"type": "cancel", "activityInstanceId": "hold_design:1"}]


def test_a_branch_that_waited_when_the_case_was_closed_waits_again(design_needs_it: dict) -> None:
    wait = call("x", "a4") | {"activityId": "hold_design"}
    history = [*CLOSED[:2], done("legal", "a2"), done("finance", "a3"), wait]
    found = plan(Engine(status="closed:legal", history=history), "reopen", "design")
    assert found.instructions == [{"type": "startBeforeActivity", "activityId": "hold_design"}]
    # closed as it waited for its end: that is no stage
    end = [*CLOSED[:2], call("x", "a4") | {"activityId": "hold__end"}]
    again = plan(Engine(status="closed:legal", history=end), "reopen", "legal")
    assert (again.starts, again.cancelled) == (["legal"], [])

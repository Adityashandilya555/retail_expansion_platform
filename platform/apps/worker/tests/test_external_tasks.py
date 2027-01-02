"""Start-case steps (#223) against a mock engine and an in-memory case store: no docker. What the
engine and the database do for real runs in packages/compiler/tests/test_deploy.py (integration)."""

import asyncio
import copy
import json
import os
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api.errors import ApiError, FieldError, FormInvalid, NotFound
from zm_api.operaton import OperatonError
from zm_worker import external_tasks as ext
from zm_worker.logs import JsonFormatter

PARENT = ext.Parent(
    id=uuid.uuid4(),
    created_by=uuid.uuid4(),
    flow="site",
    workflow={
        "flows": [
            {
                "key": "site",
                "stages": [
                    {
                        "key": "bd",
                        "tasks": [
                            {
                                "id": "open_vendor",
                                "name": "Open",
                                "start_case": {
                                    "flow": "vendor",
                                    "map": {"vendor_name": "site_name"},
                                    "wait": True,
                                },
                            }
                        ],
                    }
                ],
            }
        ]
    },
)


class Engine:
    def __init__(self) -> None:
        self.completed: list[tuple[str, dict[str, Any]]] = []
        self.failures: list[tuple[str, str, int]] = []
        self.sent: list[tuple[str, str, dict[str, Any]]] = []
        self.receiver = False
        self.instances: dict[str, dict[str, Any]] = {}
        self.status: dict[str, str] = {}

    async def complete_external(self, task_id: str, worker: str, values: dict[str, Any]) -> None:
        self.completed.append((task_id, values))

    async def external_failure(
        self, task_id: str, worker: str, message: str, retries: int, retry_ms: int
    ) -> None:
        assert retry_ms == (60000 if retries else 0)  # the last one gives its lock back (#245)
        self.failures.append((task_id, message, retries))

    async def correlate(self, message: str, instance: str, values: dict[str, Any]) -> bool:
        if self.receiver:
            self.sent.append((message, instance, values))
        return self.receiver

    async def histories(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        return {i: self.instances[i] for i in ids if i in self.instances}

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[Any]:
        return [
            {"processInstanceId": i, "name": "case_status", "value": self.status[i]}
            for i in ids
            if i in self.status
        ]


class World:
    """The store's few statements, as in-memory state; `start_case` records each call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine = Engine()
        self.ctx = SimpleNamespace(
            operaton=self.engine, client=SimpleNamespace(slug="pilot"), db=Db()
        )
        self.links: dict[str, uuid.UUID] = {}
        self.starts: list[dict[str, Any]] = []
        self.children: dict[str, uuid.UUID] = {}  # start key -> child
        self.submitter: uuid.UUID | None = None
        self.fail: Exception | None = None
        self.chain = 0
        self.linked_as_saved: list[bool] = []

        async def linked(ctx: Any, task_id: str) -> uuid.UUID | None:
            return self.links.get(task_id)

        async def parent(ctx: Any, code: str) -> ext.Parent | None:
            return PARENT if code == "MX-0007" else None

        async def initiator(ctx: Any, p: ext.Parent) -> uuid.UUID:
            return self.submitter or p.created_by

        async def values(ctx: Any, p: ext.Parent, mapping: dict[str, str]) -> dict[str, Any]:
            return {k: "Indiranagar" for k in mapping}

        async def record(ctx: Any, p: Any, child: uuid.UUID | None, step: str, task: Any, w: bool):
            self.links.setdefault(task["id"], child or "deleted")

        async def in_chain(ctx: Any, p: Any, flow: str) -> int:
            assert flow == "vendor"
            return self.chain

        async def start_case(ctx: Any, user: uuid.UUID, flow: str, vals: Any, **kw: Any) -> Any:
            if self.fail:
                raise self.fail
            self.starts.append({"user": user, "flow": flow, "values": vals, **kw})
            new = kw["start_key"] not in self.children
            child = self.children.setdefault(kw["start_key"], uuid.uuid4())
            if new:  # in the transaction that saves the case
                await kw["record"](None, child)
                self.linked_as_saved.append(child in self.links.values())
            return SimpleNamespace(id=child), new

        for name, fn in {
            "_linked_child": linked,
            "_parent": parent,
            "_initiator": initiator,
            "_values": values,
            "_record": record,
            "_in_chain": in_chain,
        }.items():
            monkeypatch.setattr(ext, name, fn)
        monkeypatch.setattr(ext.tasks, "start_case", start_case)

    def handle(self, **task: Any) -> str:
        base = {
            "id": "t1",
            "activityId": "open_vendor",
            "businessKey": "MX-0007",
            "processInstanceId": "stage-1",
            "retries": None,
        }
        return asyncio.run(ext.handle_start_case(self.ctx, {**base, **task}))  # type: ignore[arg-type]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


def test_a_refetch_after_an_expired_lock_starts_one_child(world: World) -> None:
    assert world.handle() == "started"
    # the lock ran out before the worker could tell the engine; the same task comes back
    assert world.handle() == "resumed"
    assert len(world.starts) == 1
    assert world.starts[0]["start_key"] == "zm-link:t1"
    assert world.starts[0]["check_starter"] is False
    assert world.starts[0]["flow"] == "vendor"
    (first, second) = world.engine.completed
    assert first == second and first[1] == {"open_vendor_child": str(world.children["zm-link:t1"])}
    # a case saved without its link (by a worker from before #612): the start key still finds the
    # one child, and it is linked now
    world.links.clear()
    world.handle()
    assert len(world.children) == 1
    assert world.links == {"t1": world.children["zm-link:t1"]}


def test_a_case_is_never_saved_without_who_opened_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #612: the child runs at once, so its own steps count the chain before this one
    is done. The link is saved with it, and a crash right after leaves none out."""

    async def crash(*_: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(world.engine, "complete_external", crash)
    with pytest.raises(KeyboardInterrupt):
        world.handle()
    assert world.linked_as_saved == [True]


def test_at_its_limit_a_step_opens_no_case_and_the_case_goes_on(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 487: the chain holds as many vendor cases as the step allows."""
    workflow = copy.deepcopy(PARENT.workflow)
    workflow["flows"][0]["stages"][0]["tasks"][0]["start_case"]["limit"] = 3
    monkeypatch.setitem(PARENT.__dict__, "workflow", workflow)
    world.chain = 3
    assert world.handle() == "limited"
    assert world.handle() == "resumed"  # the worker stopped before it told the engine
    assert world.starts == [] and world.engine.failures == []
    assert [v for _, v in world.engine.completed] == [{"open_vendor_child": "deleted"}] * 2
    world.chain = 2
    assert world.handle(id="t2") == "started"


def test_the_initiator_is_the_latest_submitter_else_the_parent_initiator(world: World) -> None:
    world.handle(id="a")
    assert world.starts[-1]["user"] == PARENT.created_by
    world.submitter = uuid.uuid4()
    world.handle(id="b")
    assert world.starts[-1]["user"] == world.submitter


def test_a_refused_start_raises_an_incident_with_the_reason(world: World) -> None:
    world.fail = FormInvalid([FieldError(path="/city", message="Required")])
    assert world.handle() == "refused"
    ((task, message, retries),) = world.engine.failures
    assert (task, retries) == ("t1", 0) and "/city Required" in message
    world.fail = NotFound("No such flow")
    assert world.handle(id="t2") == "refused"
    assert world.engine.failures[-1][1:] == ("No such flow", 0)
    assert world.engine.completed == []
    # a case the step doesn't belong to is refused too
    assert world.handle(id="t3", businessKey="nope") == "refused"


def test_a_transient_error_counts_retries_down(world: World) -> None:
    world.fail = OperatonError("start", 502, None)
    assert world.handle() == "retry"
    assert world.handle(retries=2) == "retry"
    assert world.handle(retries=1) == "retry"
    assert [r for _, _, r in world.engine.failures] == [2, 1, 0]
    world.fail = OSError("no route to db.abc.supabase.co")
    world.handle(retries=3)
    _, message, retries = world.engine.failures[-1]
    assert retries == 2 and "OSError" in message
    assert "supabase" not in message  # client admins read it (#245)


def test_a_message_without_receiver_is_retried_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    link = {
        "id": 1,
        "step": "open_vendor",
        "wait": True,
        "parent_instance_id": "stage-1",
        "result": "completed",
        "failures": 0,
        "process_instance_id": "child-1",
    }
    marked: list[int] = []

    class Conn:
        def __init__(self, rows: list[Any]) -> None:
            self.rows = rows

        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, statement: Any, params: Any = None) -> Any:
            sql = str(statement)
            if "notified_at = now()" in sql:
                marked.append(params["i"])
            rows = self.rows if sql.lstrip().startswith("select") else []
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    engine = Engine()
    engine.instances["stage-1"] = {"state": "ACTIVE", "endTime": None}
    db = SimpleNamespace(connect=lambda: Conn([link]), begin=lambda: Conn([]))
    ctx = SimpleNamespace(operaton=engine, db=db, client=SimpleNamespace(slug="pilot"))
    out = asyncio.run(ext.notify_waiting(ctx))  # type: ignore[arg-type]
    assert out == Counter(unreceived=1) and marked == []  # notified_at stays null
    engine.receiver = True  # the stage reached its catch event
    out = asyncio.run(ext.notify_waiting(ctx))  # type: ignore[arg-type]
    assert out == Counter(notified=1) and marked == [1]
    assert engine.sent == [
        ("zm_child_done__open_vendor", "stage-1", {"open_vendor_result": "completed"})
    ]


def test_child_status_maps_to_completed_rejected_withdrawn() -> None:
    assert ext.child_result("ACTIVE", None) is None
    assert ext.child_result("COMPLETED", "completed") == "completed"
    assert ext.child_result("INTERNALLY_TERMINATED", "closed:legal") == "rejected"
    assert ext.child_result("COMPLETED", "rejected:legal") == "rejected"  # issue 552
    assert ext.child_result("EXTERNALLY_TERMINATED", "open") == "withdrawn"
    assert ext.child_result("EXTERNALLY_TERMINATED", None) == "withdrawn"
    assert ext.child_result("COMPLETED", "withdrawn") == "withdrawn"
    # closed by a person (#526), at once or after its clean-up
    assert ext.child_result("EXTERNALLY_TERMINATED", "closed") == "withdrawn"
    assert ext.child_result("COMPLETED", "closed") == "withdrawn"
    assert ext.child_result("INTERNALLY_TERMINATED", None) is None


# --- the store's statements, the result of a link and the pass ---------------------------------


class Rows:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    def mappings(self) -> "Rows":
        return self

    def one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    def all(self) -> list[Any]:
        return self.rows

    def __iter__(self) -> Any:
        return iter(self.rows)


class Db:
    """`connect()` and `begin()`: each statement is kept with its parameters; a select answers
    with `rows`, whatever else with none."""

    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rows = rows or []
        self.statements: list[tuple[str, dict[str, Any]]] = []

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, statement: Any, params: Any = None) -> Rows:
        sql = str(statement)
        self.statements.append((sql, params or {}))
        return Rows(self.rows if sql.lstrip().startswith("select") else [])


def _ctx(db: Db, engine: Engine | None = None) -> Any:
    return SimpleNamespace(db=db, operaton=engine or Engine(), client=SimpleNamespace(slug="pilot"))


def test_the_link_lookups_read_the_clients_store() -> None:
    child = str(uuid.uuid4())
    assert asyncio.run(ext._linked_child(_ctx(Db([child])), "t1")) == child
    assert asyncio.run(ext._linked_child(_ctx(Db()), "t1")) is None
    assert asyncio.run(ext._parent(_ctx(Db()), "MX-1")) is None
    row = {"id": PARENT.id, "created_by": PARENT.created_by, "flow_key": "site", "workflow": {}}
    assert asyncio.run(ext._parent(_ctx(Db([row])), "MX-1")) == ext.Parent(
        PARENT.id, PARENT.created_by, "site", {}
    )


def test_the_initiator_falls_back_to_who_started_the_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest: list[uuid.UUID | None] = [None]

    async def latest_submitter(conn: Any, case_id: uuid.UUID) -> uuid.UUID | None:
        return latest[0]

    monkeypatch.setattr(ext.tasks, "latest_submitter", latest_submitter)
    assert asyncio.run(ext._initiator(_ctx(Db()), PARENT)) == PARENT.created_by
    latest[0] = uuid.uuid4()
    assert asyncio.run(ext._initiator(_ctx(Db()), PARENT)) == latest[0]


def test_the_start_values_are_the_latest_value_of_each_mapped_field_set_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[Any] = []

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any, up_to: float) -> Any:
        assert case_id == PARENT.id
        yield ctx.db

    async def landed(ctx: Any, conn: Any, case_id: Any) -> None:
        assert checked == []  # issue 506: one the engine took late counts in the check
        checked.append("landed")

    async def none_on_the_way(conn: Any, case_id: Any, fields: Any) -> None:
        assert conn.statements == []  # issue 694: the values are read after this check
        checked.append((case_id, fields))

    monkeypatch.setattr(ext.reassign, "moving", moving)
    monkeypatch.setattr(ext.handovers, "landed", landed)
    monkeypatch.setattr(ext.tasks, "refuse_if_on_the_way", none_on_the_way)
    assert asyncio.run(ext._values(_ctx(Db()), PARENT, {})) == {}
    db = Db([SimpleNamespace(field="site_name", value="Indiranagar")])
    out = asyncio.run(ext._values(_ctx(db), PARENT, {"vendor_name": "site_name", "city": "city"}))
    assert out == {"vendor_name": "Indiranagar"}  # the unset city is left out
    assert db.statements[0][1]["f"] == ["site_name", "city"]
    assert checked == ["landed", (PARENT.id, ["site_name", "city"])]


def test_a_step_of_a_case_being_changed_is_put_off_untried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 694: the change may be the answer it reads. It asks for the case's lock for a moment
    only, as the client's other tasks wait. No try is used, also when the engine doesn't answer:
    the lock on the task runs out."""
    values = ext._values
    world = World(monkeypatch)
    put_off: list[tuple[str, int]] = []

    class Taken(Db):
        async def execute(self, statement: Any, params: Any = None) -> Any:
            assert "pg_try_advisory_lock" in str(statement)  # nothing is read
            return SimpleNamespace(scalar_one=lambda: False)

        async def commit(self) -> None: ...

    async def extend(task_id: str, worker: str, lock_ms: int) -> None:
        assert worker == ext.WORKER_ID
        put_off.append((task_id, lock_ms))
        if len(put_off) == 2:
            raise httpx.ConnectError("down")

    world.ctx.db = Taken()
    monkeypatch.setattr(ext, "_values", values)
    monkeypatch.setattr(ext.connectors, "LOCK_WAIT", 0.05)
    monkeypatch.setattr(world.engine, "extend_external", extend, raising=False)
    began = time.monotonic()
    assert [world.handle(), world.handle()] == ["waiting", "waiting"]
    assert time.monotonic() - began < 5  # not `reassign.LOCK_WAIT` each
    assert put_off == [("t1", 30_000)] * 2
    assert world.starts == [] and world.engine.failures == [] and world.engine.completed == []


def test_a_link_is_recorded_once_per_external_task() -> None:
    db = Db()
    child = uuid.uuid4()
    task = {"id": "t1", "processInstanceId": "stage-1"}
    asyncio.run(ext._record(db, PARENT, child, "open_vendor", task, True))
    (older, which), (sql, params) = db.statements
    assert "set notified_at = now()" in older  # what the step opened before ends no wait (724)
    assert which == {"i": "stage-1", "s": "open_vendor", "t": "t1"}
    assert "on conflict (external_task_id) do nothing" in sql
    assert params["c"] == child and params["t"] == "t1" and params["w"] is True


def test_a_step_is_found_in_the_flow_and_an_unknown_one_is_not() -> None:
    found = ext.find_step(PARENT.workflow, "site", "open_vendor")
    assert found and found["flow"] == "vendor"
    assert ext.find_step(PARENT.workflow, "site", "ghost") is None
    assert ext.find_step(PARENT.workflow, "nope", "open_vendor") is None


def test_a_step_missing_from_the_release_is_refused(world: World) -> None:
    assert world.handle(activityId="ghost") == "refused"
    assert "not in the case's release" in world.engine.failures[-1][1]


def test_a_failure_that_cannot_be_reported_is_logged_not_raised(world: World) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise OSError("engine down")

    world.engine.external_failure = down  # type: ignore[method-assign]
    world.fail = NotFound("No such flow")
    assert world.handle() == "refused"  # the lock runs out and the task comes back


def test_errors_are_transient_or_refusals() -> None:
    assert ext.transient(OperatonError("start", 502, None))
    assert not ext.transient(OperatonError("start", 400, None))
    assert ext.transient(OSError("x")) and ext.transient(RuntimeError("x"))
    assert not ext.transient(NotFound("x"))
    assert "RuntimeError" in ext.reason(RuntimeError())


def _link(**kw: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "step": "open_vendor",
        "wait": True,
        "parent_instance_id": "stage-1",
        "result": None,
        "failures": 0,
        "process_instance_id": "child-1",
        "parent": "MX-0007",
        **kw,
    }


def test_a_child_that_still_runs_is_left_for_the_next_pass() -> None:
    engine = Engine()
    engine.instances["child-1"] = {"state": "ACTIVE"}
    db = Db([_link()])
    assert asyncio.run(ext.notify_waiting(_ctx(db, engine))) == Counter()
    assert [s for s, _ in db.statements if "update" in s] == []


def test_a_waiting_link_records_its_result_then_messages_the_stage() -> None:
    engine = Engine()
    engine.receiver = True
    engine.instances["child-1"] = {"state": "COMPLETED"}
    engine.status["child-1"] = "closed:legal"
    db = Db([_link()])
    out = asyncio.run(ext.notify_waiting(_ctx(db, engine)))
    assert out == Counter(resulted=1, notified=1)
    assert ("update app.case_links set result", {"r": "rejected", "i": 1}) in [
        (s[: len("update app.case_links set result")], p) for s, p in db.statements
    ]
    assert engine.sent == [
        ("zm_child_done__open_vendor", "stage-1", {"open_vendor_result": "rejected"})
    ]


def test_a_link_that_does_not_wait_gets_its_result_and_no_message() -> None:
    engine = Engine()
    engine.receiver = True  # a receiver would take one: none is sent
    engine.instances["child-1"] = {"state": "EXTERNALLY_TERMINATED"}
    db = Db([_link(wait=False)])
    out = asyncio.run(ext.notify_waiting(_ctx(db, engine)))
    assert out == Counter(resulted=1)
    assert engine.sent == []
    updates = [p for s, p in db.statements if s.lstrip().startswith("update")]
    assert updates == [{"r": "withdrawn", "i": 1}]  # no notified_at


def test_the_pending_query_takes_every_unresulted_link_and_the_unsent_waiting_ones() -> None:
    db = Db()
    asyncio.run(ext.notify_waiting(_ctx(db)))
    sql = db.statements[0][0]
    assert "l.result is null and c.deleting_at is null" in sql
    assert "l.result is not null and l.wait and l.notified_at is null" in sql


def _told(wrong: ApiError, *links: dict[str, Any]) -> tuple[Any, Db, Engine]:
    """A pass over ended children where telling `stage-1` fails with `wrong`."""
    engine, db = Engine(), Db(list(links))
    engine.receiver = True
    real = engine.correlate

    async def correlate(message: str, instance: str, values: dict[str, Any]) -> bool:
        if instance == "stage-1":
            raise wrong
        return await real(message, instance, values)

    engine.correlate = correlate  # type: ignore[method-assign]
    return ext.notify_waiting(_ctx(db, engine)), db, engine


def test_a_waiting_case_the_engine_refuses_is_counted_and_the_others_hear(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Issue 724: with why and since when; logged only until it is on Needs attention."""
    wrong = OperatonError("correlate", 500, "ProcessEngineException")
    wrong.upstream_message = "Unknown property used in expression"
    behind = _link(id=2, parent_instance_id="stage-2", result="completed")
    run, db, engine = _told(wrong, _link(result="completed"), behind)
    assert asyncio.run(run) == Counter(error=1, notified=1)
    assert [i for _, i, _ in engine.sent] == ["stage-2"]
    [(sql, values)] = [(s, p) for s, p in db.statements if "failures + 1" in s]
    assert values == {"i": 1, "e": "Unknown property used in expression"}
    assert "failing_since = coalesce(failing_since, now())" in sql
    (line,) = [json.loads(JsonFormatter().format(r)) for r in caplog.records]  # as it is read
    assert "MX-0007" in line["msg"] and "open_vendor" in line["msg"]
    assert "Unknown property" in line["msg"], line["msg"]
    listed, _, _ = _told(wrong, _link(result="completed", failures=3))  # on Needs attention by now
    asyncio.run(listed)
    assert len(caplog.records) == 1


def test_an_error_about_a_missing_thing_is_a_refusal_too() -> None:
    """Issue 724: the client turns the engine's "execution x doesn't exist" into `NotFound`."""
    behind = _link(id=2, parent_instance_id="stage-2", result="completed")
    run, db, engine = _told(NotFound("Not found in the engine"), _link(result="completed"), behind)
    assert asyncio.run(run) == Counter(error=1, notified=1)
    assert [p["e"] for s, p in db.statements if "failures + 1" in s] == ["Not found in the engine"]


def test_an_engine_that_does_not_answer_ends_the_pass_and_counts_for_nobody() -> None:
    silent = OperatonError("correlate", None, None)
    behind = _link(id=2, parent_instance_id="stage-2", result="completed")
    run, db, engine = _told(silent, _link(result="completed"), behind)
    with pytest.raises(OperatonError):
        asyncio.run(run)
    assert engine.sent == [] and [s for s, _ in db.statements if "failures" in s[:40]] == []


def test_a_stage_that_is_over_is_not_told_again() -> None:
    """Issue 724: it ended, or the history no longer has it; one that runs is told next time."""
    engine, links = (
        Engine(),
        [_link(id=n, parent_instance_id=f"s{n}", result="completed") for n in (1, 2, 3)],
    )
    links[2]["failures"] = 2  # refused before, on hold now
    engine.instances = {"s1": {"endTime": "2026-12-31T10:00:00"}, "s3": {"endTime": None}}
    db = Db(links)
    assert asyncio.run(ext.notify_waiting(_ctx(db, engine))) == Counter(over=2, unreceived=1)
    assert [p["i"] for s, p in db.statements if "set notified_at = now()" in s] == [1, 2]
    assert [p["i"] for s, p in db.statements if "set failures = 0" in s] == [3]


def test_a_pass_runs_the_handler_of_each_task_then_the_waiting_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handled: list[str] = []

    async def handler(ctx: Any, task: Any) -> str:
        handled.append(task["id"])
        return "started"

    async def notify(ctx: Any) -> Counter[str]:
        return Counter(notified=1)

    class Fetching(Engine):
        async def fetch_and_lock(self, *args: Any) -> list[dict[str, Any]]:
            assert args[1] == list(ext.TOPICS)
            return [
                {"id": "a", "topicName": ext.START_CASE_TOPIC},
                {"id": "b", "topicName": "other-topic"},  # not asked for: left to its lock
            ]

    monkeypatch.setitem(ext.TOPICS, ext.START_CASE_TOPIC, handler)
    monkeypatch.setattr(ext, "notify_waiting", notify)
    out = asyncio.run(ext.run_client(_ctx(Db(), Fetching())))
    assert out == Counter(started=1, notified=1) and handled == ["a"]


def test_run_all_counts_per_client_and_one_failing_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .test_reconciler import FakeEngine, FakeResolver

    async def ready(conn: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(slug=s) for s in ("broken", "pilot", "quiet", "down")]

    async def run_client(ctx: SimpleNamespace) -> Counter[str]:
        if ctx.slug == "down":
            raise OSError("engine down")
        return Counter(started=1) if ctx.slug == "pilot" else Counter()

    monkeypatch.setattr(ext, "PlatformRegistry", lambda: SimpleNamespace(engine=FakeEngine))
    monkeypatch.setattr(ext, "Resolver", FakeResolver)
    monkeypatch.setattr(ext, "ready_clients", ready)
    monkeypatch.setattr(ext, "run_client", run_client)
    assert asyncio.run(ext.run_all()) == {
        "broken": Counter(error=1),
        "pilot": Counter(started=1),
        "quiet": Counter(),
        "down": Counter(error=1),
    }
    assert FakeResolver.closed


def test_a_slow_system_holds_up_neither_the_pass_nor_the_other_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After `PASS_S` the tasks not started go back, unlocked, for the next pass."""
    from .test_reconciler import FakeEngine, FakeResolver

    given_back: list[str] = []
    order: list[str] = []

    async def slow(ctx: Any, task: Any) -> str:
        await asyncio.sleep(0.05)
        order.append("slow")
        return "retry"

    async def notify(ctx: Any) -> Counter[str]:
        return Counter()

    class Fetching(Engine):
        async def fetch_and_lock(self, *args: Any) -> list[dict[str, Any]]:
            return [{"id": i, "topicName": ext.START_CASE_TOPIC} for i in "abc"]

        async def unlock_external(self, task: str) -> None:
            given_back.append(task)

    monkeypatch.setitem(ext.TOPICS, ext.START_CASE_TOPIC, slow)
    monkeypatch.setattr(ext, "notify_waiting", notify)
    monkeypatch.setattr(ext, "PASS_S", 0.01)
    real = ext.run_client
    assert asyncio.run(real(_ctx(Db(), Fetching()))) == Counter(retry=1)
    assert given_back == ["b", "c"]

    async def ready(conn: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(slug=s) for s in ("pilot", "quiet")]

    async def run_client(ctx: SimpleNamespace) -> Counter[str]:
        if ctx.slug == "pilot":
            return await real(_ctx(Db(), Fetching()))
        order.append("quiet")
        return Counter()

    order.clear()
    monkeypatch.setattr(ext, "PlatformRegistry", lambda: SimpleNamespace(engine=FakeEngine))
    monkeypatch.setattr(ext, "Resolver", FakeResolver)
    monkeypatch.setattr(ext, "ready_clients", ready)
    monkeypatch.setattr(ext, "run_client", run_client)
    asyncio.run(ext.run_all())
    assert order == ["quiet", "slow"]


class FillEngine(Engine):
    down = False

    async def complete_external(self, task_id: str, worker: str, values: dict[str, Any]) -> None:
        if self.down:
            raise httpx.ConnectError("down")
        await super().complete_external(task_id, worker, values)


def test_what_a_rule_table_collected_goes_in_its_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 557: the rows the engine found give the value; a lost answer is tried again, and a case
    that isn't there is an incident."""
    then = [{"when": [], "then": {"points": n}} for n in (3, 8, 5)]
    step = {"id": "score_it", "name": "Score", "rule": "risk"}
    workflow = {
        "flows": [{"key": "f", "stages": [{"key": "s", "tasks": [step]}]}],
        "rules": {"risk": {"hit": "sum", "into": "score", "rows": then}},
    }
    saved: list[tuple[Any, ...]] = []
    case = ext.tasks.Case(uuid.uuid4(), "MX-1", "f", 1, "pi-1", datetime.now(UTC))
    cases: dict[str, Any] = {"MX-1": case}
    by = uuid.uuid4()

    async def release(ctx: Any, definition: str) -> Any:
        return SimpleNamespace(version=1, workflow=workflow)

    async def by_code(conn: Any, codes: list[str]) -> dict[str, Any]:
        return {c: cases[c] for c in codes if c in cases}

    async def system(conn: Any) -> uuid.UUID:
        return by

    async def save(ctx: Any, case: Any, *args: Any) -> dict[str, Any]:
        saved.append(args)
        return {"score": args[3]}

    monkeypatch.setattr(ext.releases, "release_for_task", release)
    monkeypatch.setattr(ext.tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(ext.hooks, "_system_user", system)
    held: list[Any] = []

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any) -> Any:
        held.append(case_id)
        yield None

    async def current(ctx: Any, case_id: Any, version: int, names: Any) -> Any:
        return names  # nothing newer was saved

    monkeypatch.setattr(ext.one_value, "current", current)

    async def shared_of(ctx: Any, version: int, values: Any) -> tuple[dict[str, Any], bool]:
        return {}, False  # test_one_value.py has the fields two steps fill

    monkeypatch.setattr(ext.one_value, "shared_of", shared_of)
    monkeypatch.setattr(ext.connections, "save_rule", save)
    monkeypatch.setattr(ext.reassign, "moving", moving)
    engine = FillEngine()
    task = {
        "id": "x1",
        "activityId": "score_it__fill",
        "processInstanceId": "pi-2",
        "processDefinitionId": "p",
        "businessKey": "MX-1",
        "retries": None,
        "variables": {"zm_found__score_it": {"value": "[1, 2, 3]"}},
    }
    run = lambda **more: asyncio.run(ext.handle_rule_result(_ctx(Db(), engine), {**task, **more}))  # noqa: E731
    assert run() == "filled"
    assert saved == [("score_it", "x1", "score", 16, by)]
    assert held == [cases["MX-1"].id]  # one change of the case at a time (issue 477)
    assert engine.completed == [("x1", {"score": 16})]
    engine.down = True
    assert run() == "retry"
    assert run(businessKey="MX-9") == "refused"


@pytest.mark.integration
def test_the_chain_counts_every_way_a_case_was_opened() -> None:
    """Issue 487, on the isolation client's vault: site -> vendor by a step, -> site by a date
    rule, -> site by a schedule. A limit reached is recorded once, with its result."""
    where = f"localhost:{os.environ.get('PG_ISO_PORT', 5434)}/postgres"
    password = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")
    tag = uuid.uuid4().hex[:8]

    async def ask(parents: list[uuid.UUID], user: uuid.UUID) -> tuple[list[int], str | None]:
        db = create_async_engine(f"postgresql+asyncpg://zm_api:{password}@{where}")
        ctx: Any = SimpleNamespace(db=db)
        try:
            cases = [ext.Parent(p, user, "", {}) for p in parents]
            task = {"id": f"t-{tag}", "processInstanceId": "s"}
            async with db.begin() as conn:
                await ext._record(conn, cases[-1], None, "open_vendor", task, True)
            counts = [await ext._in_chain(ctx, c, "site") for c in cases]
            return counts, await ext._linked_child(ctx, f"t-{tag}")
        finally:
            await db.dispose()

    with psycopg.connect(f"postgresql://postgres:postgres@{where}", autocommit=True) as vault:

        def one(sql: str, *params: Any) -> Any:
            return vault.execute(sql, params).fetchone()[0]  # type: ignore[index]

        user = one(
            "insert into app.users (email, name, status) values (%s, 'Ana', 'active') returning id",
            f"{tag}@x.test",
        )
        try:
            release = one(
                "insert into app.releases (version, deployment_id, workflow, forms, ui,"
                " routing_vars, process_keys, sha256) select coalesce(max(version), 0) + 1, %s,"
                " '{}', '{}', '{}', '{}', '{}', 'x' from app.releases returning version",
                tag,
            )
            a, b, c, d = (
                one(
                    "insert into app.cases (flow_key, code, release_version, process_instance_id,"
                    " created_by) values (%s, %s, %s, %s, %s) returning id",
                    flow, f"{tag}-{i}", release, f"{tag}-{i}", user,
                )
                for i, flow in enumerate(["site", "vendor", "site", "site"])
            )  # fmt: skip
            vault.execute(
                "insert into app.case_links (parent_case_id, child_case_id, step,"
                " parent_instance_id, external_task_id, wait) values (%s, %s, 'x', 'x', %s, false)",
                [a, b, tag],
            )
            vault.execute(
                "insert into app.date_rule_runs (rule, source_case_id, due_date, started_case_id)"
                " values ('r', %s, '2026-12-24', %s)",
                [b, c],
            )
            vault.execute(
                "insert into app.schedule_runs (flow, cycle_start, source_case_id, started_case_id)"
                " values (%s, '2026-12-24', %s, %s)",
                [tag, c, d],
            )
            assert asyncio.run(ask([a, b, c, d], user)) == ([1, 1, 2, 3], "deleted")
            assert one(
                "select result from app.case_links where external_task_id = %s", f"t-{tag}"
            ) == ("withdrawn")
        finally:
            vault.execute("delete from app.cases where created_by = %s", [user])
            vault.execute("delete from app.releases where deployment_id = %s", [tag])
            vault.execute("delete from app.users where id = %s", [user])

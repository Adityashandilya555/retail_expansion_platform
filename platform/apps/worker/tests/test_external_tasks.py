"""Start-case steps (#223) against a mock engine and an in-memory case store: no docker. What the
engine and the database do for real runs in packages/compiler/tests/test_deploy.py (integration)."""

import asyncio
import uuid
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api.errors import FieldError, FormInvalid, NotFound
from zm_api.operaton import OperatonError
from zm_worker import external_tasks as ext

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
        assert retry_ms == 60000
        self.failures.append((task_id, message, retries))

    async def correlate(self, message: str, instance: str, values: dict[str, Any]) -> bool:
        if self.receiver:
            self.sent.append((message, instance, values))
        return self.receiver

    async def history_instance(self, instance_id: str) -> dict[str, Any]:
        return self.instances[instance_id]

    async def history_variables(self, ids: list[str], names: list[str], **_: Any) -> list[Any]:
        status = self.status.get(ids[0])
        return [] if status is None else [{"name": "case_status", "value": status}]


class World:
    """The store's few statements, as in-memory state; `start_case` records each call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine = Engine()
        self.ctx = SimpleNamespace(operaton=self.engine, client=SimpleNamespace(slug="pilot"))
        self.links: dict[str, uuid.UUID] = {}
        self.starts: list[dict[str, Any]] = []
        self.children: dict[str, uuid.UUID] = {}  # start key -> child
        self.submitter: uuid.UUID | None = None
        self.fail: Exception | None = None

        async def linked(ctx: Any, task_id: str) -> uuid.UUID | None:
            return self.links.get(task_id)

        async def parent(ctx: Any, code: str) -> ext.Parent | None:
            return PARENT if code == "MX-0007" else None

        async def initiator(ctx: Any, p: ext.Parent) -> uuid.UUID:
            return self.submitter or p.created_by

        async def values(ctx: Any, p: ext.Parent, mapping: dict[str, str]) -> dict[str, Any]:
            return {k: "Indiranagar" for k in mapping}

        async def record(ctx: Any, p: Any, child: uuid.UUID, step: str, task: Any, wait: bool):
            self.links.setdefault(task["id"], child)

        async def start_case(ctx: Any, user: uuid.UUID, flow: str, vals: Any, **kw: Any) -> Any:
            if self.fail:
                raise self.fail
            self.starts.append({"user": user, "flow": flow, "values": vals, **kw})
            child = self.children.setdefault(kw["start_key"], uuid.uuid4())
            return SimpleNamespace(id=child), len(self.starts) == len(self.children)

        for name, fn in {
            "_linked_child": linked,
            "_parent": parent,
            "_initiator": initiator,
            "_values": values,
            "_record": record,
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
    # a crash between the start and the link: the start key still finds the one child
    world.links.clear()
    world.handle()
    assert len(world.children) == 1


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
    world.fail = OSError("vault down")
    world.handle(retries=3)
    assert world.engine.failures[-1][2] == 2


def test_a_message_without_receiver_is_retried_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    link = {
        "id": 1,
        "step": "open_vendor",
        "parent_instance_id": "stage-1",
        "result": "completed",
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
    assert ext.child_result("EXTERNALLY_TERMINATED", "open") == "withdrawn"
    assert ext.child_result("EXTERNALLY_TERMINATED", None) == "withdrawn"
    assert ext.child_result("INTERNALLY_TERMINATED", None) is None

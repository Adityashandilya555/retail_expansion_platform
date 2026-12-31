"""#687: what `migration.start` gives the cases before the engine moves them, and `refresh` before
their new gates open."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, reassign, repair, tasks
from zm_api.errors import Conflict
from zm_api.operaton import OperatonError

from .conftest import lock_free
from .test_auto_move_unit import Mappings as Rows

NOW = datetime.now(UTC)
CODES = ("MX-1", "MX-2")


class Mappings(Rows):
    one = scalar_one_or_none = Rows.one_or_none


class World:
    """MX-1 and MX-2 on v1, each with its main process and v2 the active release."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[Any] = []
        self.unsaved: set[uuid.UUID] = set()
        self.cases = {
            c: tasks.Case(uuid.uuid4(), c, "f", 1, f"i-{c}", NOW, started_version=1) for c in CODES
        }
        self.running = [
            migration.Running(c, "f", instances={f"i-{c}": "p"}, counts={"rows_count": 1})
            for c in CODES
        ]
        self.moved: list[str] = []
        self.fail: Exception | None = None

        async def idle(*_: Any) -> bool:
            return False

        async def impact(*_: Any, codes: list[str], **__: Any) -> migration.Impact:
            cases = [r for r in self.running if r.code in codes]
            return migration.Impact(2, [migration.FromRelease(1, cases)])

        async def release(_conn: Any, version: int) -> Any:
            return SimpleNamespace(version=version, workflow={}, process_keys={"f": "p"})

        async def between(*_: Any) -> Any:
            return self

        async def by_code(_conn: Any, codes: list[str]) -> Any:
            return {c: self.cases[c] for c in codes}

        async def counts(_conn: Any, ids: list[uuid.UUID], _doc: Any) -> Any:
            return {i: {"rows_count": 3} for i in ids}

        async def unsaved(_ctx: Any, case_id: uuid.UUID, _task: str, *, alone: bool) -> bool:
            assert alone
            return case_id in self.unsaved

        async def seed(_ctx: Any, case: Any, root: str, since: Any = None) -> Any:
            self.log.append(("seed", case.code, case.release_version, root))
            return set(), set()

        lock_free(monkeypatch)
        monkeypatch.setattr(migration, "settle", idle)
        monkeypatch.setattr(migration, "impact", impact)
        monkeypatch.setattr(migration, "_release", release)
        monkeypatch.setattr(migration.Plans, "between", between)
        monkeypatch.setattr(tasks, "_cases_by_code", by_code)
        monkeypatch.setattr(tasks, "case_counts", counts)
        monkeypatch.setattr(tasks, "unsaved", unsaved)
        monkeypatch.setattr(repair, "_seed", seed)
        self.ctx: Any = SimpleNamespace(
            db=self, operaton=self, client=SimpleNamespace(slug="pilot-local")
        )

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    begin = connect

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        if "join app.release_changes" in sql:
            return Mappings(2)
        if sql.startswith("select id from app.cases"):
            ids = [self.cases[c].id for c in params["c"]]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: ids))
        if sql.startswith("insert into app.case_migrations"):
            return Mappings(
                {
                    "id": uuid.uuid4(),
                    "from_version": 1,
                    "to_version": 2,
                    "case_ids": params["ids"],
                    "batches": [],
                    "status": "running",
                    "moved": None,
                    "started_at": NOW,
                    "finished_at": None,
                    "started_by": None,
                    "skipped": {},
                    "rechecks": None,
                }
            )
        return Mappings(None)

    async def of(self, _key: str) -> Any:
        return SimpleNamespace(body={})

    async def set_variables(self, instance: str, values: dict[str, Any]) -> None:
        self.log.append(("set", instance, values))

    async def migrate_async(self, _body: Any, instances: list[str]) -> Any:
        if self.fail:
            raise self.fail
        self.moved = instances
        return {"id": "b1", "totalJobs": len(instances)}

    def start(self, change: bool = False) -> migration.Move:
        more: Any = {"to_version": 2, "change_id": uuid.uuid4()} if change else {}
        return asyncio.run(migration.start(self.ctx, 1, list(CODES), None, **more))


def test_the_counts_are_read_again_under_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch)
    world.running[1].saved = {"i-MX-2": {"rows_count"}}  # this one keeps its own
    assert world.start().cases == 2
    assert world.log == [
        ("set", "i-MX-1", {"rows_count": 3}),
        ("seed", "MX-1", 2, "i-MX-1"),
        ("seed", "MX-2", 2, "i-MX-2"),
    ]
    assert world.moved == ["i-MX-1", "i-MX-2"]


def test_a_move_given_up_half_way_gives_every_case_its_answers_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch)
    world.unsaved = {world.cases["MX-2"].id}
    with pytest.raises(Conflict, match=f"MX-2: {tasks.UNSAVED}"):
        world.start()  # the owner's own: they hear which case
    assert [e[1] for e in world.log if e[0] == "seed"] == ["MX-1"] and world.moved == []
    world.unsaved, world.fail = set(), OSError("engine down")
    with pytest.raises(OSError):
        world.start()
    world.log, world.fail = [], None
    world.start()
    assert [e[1] for e in world.log if e[0] == "seed"] == ["MX-1", "MX-2"]


@pytest.mark.parametrize("busy", [True, False])
def test_the_workers_move_leaves_a_case_that_isnt_ready_for_its_next_pass(
    monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    world = World(monkeypatch)
    first = world.cases["MX-1"].id
    if busy:

        @asynccontextmanager
        async def moving(_ctx: Any, case_id: uuid.UUID) -> Any:
            if case_id == first:
                raise reassign.Busy
            yield None

        monkeypatch.setattr(reassign, "moving", moving)
    else:
        world.unsaved = {first}
    assert world.start(change=True).cases == 1
    assert world.moved == ["i-MX-2"]
    world.unsaved = {c.id for c in world.cases.values()}
    if not busy:
        with pytest.raises(Conflict, match="MX-1.*MX-2"):  # none is ready
            world.start(change=True)


@pytest.mark.parametrize(("minutes", "opened"), [(0, False), (11, True)])
def test_new_gates_wait_for_the_answers_given_during_the_move(
    monkeypatch: pytest.MonkeyPatch, minutes: int, opened: bool
) -> None:
    """Saved: the case has them before its gate opens. Not yet: the move waits, but not for ever."""
    world = World(monkeypatch)
    case, new = world.cases["MX-1"], SimpleNamespace(version=2, workflow={}, deployment_id="d")

    async def open_gates(*_: Any) -> list[str]:
        world.log.append("open")
        return []

    async def nothing(*_: Any) -> list[Any]:
        return []

    async def release(*_: Any) -> Any:
        return new

    monkeypatch.setattr(migration, "open_gates", open_gates)
    asyncio.run(migration._answered_gates(world.ctx, new, new, case, NOW))  # type: ignore[arg-type]
    assert world.log == [("seed", "MX-1", 1, "i-MX-1"), "open"]

    async def refused(*_: Any) -> Any:
        raise OperatonError("set_variables", 500, "ProcessEngineException")

    world.log = []
    with monkeypatch.context() as m:
        m.setattr(repair, "_seed", refused)  # a watch would end its stage on the answer
        asyncio.run(migration._answered_gates(world.ctx, new, new, case, NOW))  # type: ignore[arg-type]
    assert world.log == ["open"]

    world.log, world.unsaved = [], {case.id}
    monkeypatch.setattr(migration, "_release", release)
    monkeypatch.setattr(migration, "new_triggers", lambda *_: {"two": []})
    monkeypatch.setattr(migration, "keep_undoable", nothing)
    monkeypatch.setattr(migration.missing_details, "to_open", nothing)
    row = SimpleNamespace(
        id=case.id,
        code=case.code,
        process_instance_id=case.process_instance_id,
        flow_key="f",
        started_version=1,
    )

    class Recorded(Exception):
        pass

    async def execute(statement: Any, _params: Any = None) -> Any:
        sql = str(statement)
        if sql.startswith("select c.id, c.code"):
            return SimpleNamespace(all=lambda: [row])
        if sql.startswith("update"):
            raise Recorded
        return Mappings(True)

    async def definitions(_: str) -> list[Any]:
        return [{"id": "def"}]

    async def instances(_: list[str]) -> list[Any]:
        return [{"id": case.process_instance_id, "definitionId": "def"}]

    world.execute = execute  # type: ignore[method-assign]
    world.definitions_in, world.process_instances = definitions, instances  # type: ignore[attr-defined]
    move = migration.Move(
        uuid.uuid4(),
        1,
        2,
        1,
        "running",
        [],
        None,
        datetime.now(UTC) - timedelta(minutes=minutes),
        None,
    )
    if opened:
        with pytest.raises(Recorded):
            asyncio.run(migration.refresh(world.ctx, move))
        assert world.log == ["open"]
    else:
        assert asyncio.run(migration.refresh(world.ctx, move)).status == "running"
        assert world.log == []

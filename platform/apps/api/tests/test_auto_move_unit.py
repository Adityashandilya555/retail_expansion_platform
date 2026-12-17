"""Running sites follow a publish (issue 333), without a stack: the steps a moved case skips, the
worker's move on publish (`migration.auto_move`) against stand-ins for the vault and the impact,
and publish recording the owner's choice. `test_migration.py` runs the moves on the stack."""

import asyncio
import copy
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import migration, publish
from zm_api.errors import Conflict
from zm_api.registry import Client

from .conftest import bearer, token
from .test_draft import live
from .test_migration_unit import STAGE, FakeOperaton, act, assess, release, tree
from .test_org_moves_unit import Platform, Result, publishing  # noqa: F401 - the fixture
from .test_publish_unit import api, matrix_retail  # noqa: F401 - the fixture

FLOW = "store_launch"


def v1() -> dict[str, Any]:
    return live(matrix_retail())


def stage(doc: dict[str, Any], key: str) -> dict[str, Any]:
    flow = next(f for f in doc["flows"] if f["key"] == FLOW)
    return next(s for s in flow["stages"] if s["key"] == key)


def task(id_: str, name: str) -> dict[str, Any]:
    v2 = live(matrix_retail())
    template = copy.deepcopy(stage(v2, "legal")["tasks"][0])
    return {**template, "id": id_, "name": name}


def skipped(old: dict[str, Any], new: dict[str, Any], **kw: Any) -> list[tuple[str, str]]:
    found = migration.skipped_steps(old, new, FLOW, kw.get("finished", set()), kw.get("at", {}))
    return [(s.stage, s.name) for s in found]


# --- the steps a moved case skips ---------------------------------------------------------------


def test_a_step_added_to_a_finished_stage_is_skipped() -> None:
    old, new = v1(), v1()
    stage(new, "legal")["tasks"].append(task("legal_fire_noc", "Fire NOC upload"))
    at = {"design": {"design_recce"}}
    assert skipped(old, new, finished={"legal"}, at=at) == [("legal", "Fire NOC upload")]
    assert skipped(old, new, finished=set(), at=at) == []  # Legal not finished: it reaches it
    found = migration.skipped_steps(old, new, FLOW, {"legal"}, at)
    assert found == [
        migration.Skipped("legal", "Legal - Due diligence", "legal_fire_noc", "Fire NOC upload")
    ]


def test_a_step_inserted_before_the_open_step_of_the_current_stage_is_skipped() -> None:
    old, new = v1(), v1()
    design = stage(new, "design")["tasks"]
    design.insert(1, task("design_site_survey", "Site survey"))  # before design_recce
    design.append(task("design_handover", "Hand over"))  # after: still reached
    # the third step of Design on v1 is design_recce_review, the fourth position on v2
    at = {"design": {"design_recce_review"}}
    assert skipped(old, new, at=at) == [("design", "Site survey")]
    # its approval step names the task it belongs to
    assert skipped(old, new, at={"design": {"design_recce_review__appr_design_L2"}}) == [
        ("design", "Site survey")
    ]
    assert skipped(old, new, at={"design": {"design_allocate"}}) == []  # before the insert


def test_a_parallel_group_counts_as_one_position() -> None:
    old, new = v1(), v1()
    items = stage(new, "nso")["tasks"]
    block = next(i for i, x in enumerate(items) if isinstance(x, dict) and "lanes" in x)
    items[block]["lanes"][0].insert(0, task("nso_fire_drill", "Fire drill"))
    items.insert(block, task("nso_permits", "Permits"))
    lane_step = items[block + 1]["lanes"][1][0]["id"]
    # in the other lane of the group: the group's new step is at its own position, not before
    assert skipped(old, new, at={"nso": {lane_step}}) == [("nso", "Permits")]
    # at the group's join, too: the block's own nodes are its position
    key = items[block + 1]["key"]
    assert skipped(old, new, at={"nso": {f"{key}__join"}}) == [("nso", "Permits")]
    # past the group: both are before
    last = items[-1]["id"]
    assert skipped(old, new, at={"nso": {last}}) == [("nso", "Permits"), ("nso", "Fire drill")]


def test_a_step_in_both_releases_is_never_skipped() -> None:
    old, new = v1(), v1()
    assert skipped(old, new, finished={"bd_qualification", "bd_loi", "legal"}) == []
    assert skipped(old, new, at={"design": {"design_final"}}) == []
    # moved to another place on v2, it is still the step the case did
    design = stage(new, "design")["tasks"]
    design.insert(0, design.pop())
    assert skipped(old, new, at={"design": {"design_boq_review"}}) == []


def test_a_new_stage_before_the_current_one_is_skipped_whole() -> None:
    old, new = v1(), v1()
    flow = next(f for f in new["flows"] if f["key"] == FLOW)
    fresh = {**copy.deepcopy(stage(new, "pe_budget")), "key": "fire_safety", "name": "Fire safety"}
    fresh["after"] = ["design"]
    fresh["tasks"] = [task("fire_audit", "Fire audit")]
    stage(new, "pe_budget")["after"] = ["fire_safety"]
    flow["stages"].insert(flow["stages"].index(stage(new, "pe_budget")), fresh)
    assert skipped(old, new, at={"pe_budget": set()}) == [("fire_safety", "Fire audit")]
    assert skipped(old, new, at={"design": set()}) == []  # still ahead of it


class SkippingOperaton(FakeOperaton):
    """MX-1 is at Save agreement (the fifth step of Legal) and finished BD - LOI; v2 adds a step
    to BD - LOI and one before Save agreement. Each `m_<stage>` read is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.read: list[tuple[str, str]] = []

    async def generate_migration(self, source: str, target: str) -> dict[str, Any]:
        plan = await super().generate_migration(source, target)
        if source.startswith(STAGE + ":"):
            plan["instructions"] = [
                {"sourceActivityIds": ["legal_agreement"], "targetActivityIds": ["legal_agreement"]}
            ]
        return plan

    async def activity_instances(self, instance: str) -> dict[str, Any]:
        if instance == "p1":
            return tree(act("call_legal", "callActivity", "Legal"))
        return tree(act("legal_agreement", "userTask", "Save agreement"))

    async def variable(self, instance: str, name: str) -> Any:
        self.read.append((instance, name))
        return "done" if name == "m_bd_loi" else None


def test_the_impact_lists_the_steps_a_case_would_skip() -> None:
    doc = v1()
    stage(doc, "bd_loi")["tasks"].append(task("bd_fire_noc", "Fire NOC upload"))
    stage(doc, "legal")["tasks"].insert(0, task("legal_kyc", "KYC check"))
    stage(doc, "design")["tasks"].insert(0, task("design_brief", "Design brief"))  # ahead of it
    operaton = SkippingOperaton()
    found = assess(operaton, release(2, doc))
    assert found.moves
    assert [(s.stage, s.task, s.name) for s in found.skipped] == [
        ("bd_loi", "bd_fire_noc", "Fire NOC upload"),
        ("legal", "legal_kyc", "KYC check"),
    ]
    # only the stages with a new step it isn't in were asked about
    assert operaton.read == [("p1", "m_bd_loi"), ("p1", "m_design")]
    out = migration._impact_out(migration.Impact(2, [migration.FromRelease(1, [found])]))
    [step, _] = out.releases[0].cases[0].skipped
    assert step.model_dump() == {
        "stage": "bd_loi",
        "stage_name": "BD - LOI",
        "task": "bd_fire_noc",
        "name": "Fire NOC upload",
        "would_run": True,
    }


def test_nothing_is_read_when_the_new_release_adds_no_step() -> None:
    operaton = SkippingOperaton()
    assert assess(operaton).skipped == []
    assert operaton.read == []


def test_a_move_keeps_the_skipped_steps_per_case_and_who_started_it() -> None:
    step = migration.Skipped("legal", "Legal", "legal_fire_noc", "Fire NOC upload")
    clean = migration.Running("MX-1", FLOW, skipped=[step])
    other = migration.Running("MX-2", FLOW)
    stored = migration.skipped_of([clean, other])
    assert stored == {
        "MX-1": [
            {
                "stage": "legal",
                "stage_name": "Legal",
                "task": "legal_fire_noc",
                "name": "Fire NOC upload",
                "would_run": True,
            }
        ]
    }
    row = {
        "id": uuid.uuid4(),
        "from_version": 1,
        "to_version": 2,
        "case_ids": [uuid.uuid4(), uuid.uuid4()],
        "batches": [],
        "status": "running",
        "moved": None,
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "started_by": None,
        "skipped": stored,
    }
    move = migration._move(row)
    assert move.started_by is None and move.skipped == {"MX-1": [step]}
    out = migration._move_out(move).model_dump()
    assert out["started_by"] is None
    assert out["skipped"]["MX-1"][0]["name"] == "Fire NOC upload"
    assert migration._move({**row, "skipped": None}).skipped == {}  # moves before 0038


# --- the worker's move on publish ---------------------------------------------------------------


class Rows:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one_or_none(self) -> Any:
        return self.value

    def first(self) -> Any:
        return self.value

    def scalars(self) -> list[Any]:
        return self.value or []


class Vault:
    """The client database as `auto_move` reads it: the active release with its flag, failed
    moves on publish, the releases cases were last on. Every statement is recorded."""

    def __init__(self, active: int | None, older: list[int], failed: bool = False) -> None:
        self.active, self.older, self.failed = active, older, failed
        self.sql: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Rows:
        sql = str(statement)
        self.sql.append((sql, params or {}))
        if "where active and move_running" in sql:
            return Rows(self.active)
        if "from app.case_migrations" in sql:
            return Rows((1,) if self.failed else None)
        if "distinct release_version" in sql:
            return Rows(self.older)
        if sql.startswith("update app.releases set move_running = false"):
            self.active = None
            return Rows(None)
        raise AssertionError(sql)

    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield self

    begin = connect


def running(code: str, moves: bool = True) -> migration.Running:
    return migration.Running(code, FLOW, problems=[] if moves else ["Step X isn't in v3"])


def moving(
    monkeypatch: pytest.MonkeyPatch,
    by_version: dict[int, list[migration.Running]],
    to: int = 3,
    refuse: bool = False,
) -> list[tuple[int, list[str], Any]]:
    """`impact` answers `by_version`; each `start` is recorded (or refused)."""
    started: list[tuple[int, list[str], Any]] = []

    async def impact(ctx: Any, *, from_version: int | None = None, codes: Any = None) -> Any:
        cases = by_version.get(from_version or 0, [])
        groups = [migration.FromRelease(from_version, cases)] if cases else []
        return migration.Impact(to, groups)  # type: ignore[arg-type]

    async def start(
        ctx: Any, version: int, codes: list[str], by: Any, *, to_version: Any = None
    ) -> Any:
        if refuse:
            raise Conflict("A move is still running; wait for it to finish")
        assert to_version == to  # the worker names the release it moves to
        started.append((version, codes, by))
        by_version[version] = [c for c in by_version[version] if c.code not in codes]
        return SimpleNamespace(cases=len(codes))

    monkeypatch.setattr(migration, "impact", impact)
    monkeypatch.setattr(migration, "start", start)
    return started


def test_nothing_moves_without_the_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    started = moving(monkeypatch, {1: [running("MX-1")]})
    vault = Vault(active=None, older=[1])
    assert asyncio.run(migration.auto_move(SimpleNamespace(db=vault))) == Counter()  # type: ignore[arg-type]
    assert started == [] and len(vault.sql) == 1


def test_the_oldest_releases_clean_cases_move_first_one_move_per_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sites on v1 and v2, v3 published with the box checked: v1's clean sites, then v2's, then
    the flag is cleared and later passes compute no impact."""
    cases = {1: [running("MX-1"), running("MX-2", moves=False)], 2: [running("MX-3")]}
    started = moving(monkeypatch, cases)
    vault = Vault(active=3, older=[1, 2])
    ctx: Any = SimpleNamespace(db=vault)
    assert asyncio.run(migration.auto_move(ctx)) == Counter(auto_moving=1)
    assert started == [(1, ["MX-1"], None)]  # by nobody: "Moved automatically on publish"
    assert asyncio.run(migration.auto_move(ctx)) == Counter(auto_moving=1)
    assert started[-1] == (2, ["MX-3"], None)  # MX-2 can't move: it stays on v1
    assert asyncio.run(migration.auto_move(ctx)) == Counter(auto_move_done=1)
    assert vault.sql[-1][1] == {"v": 3}  # only the release it moved to
    assert vault.active is None
    asked = len(vault.sql)
    assert asyncio.run(migration.auto_move(ctx)) == Counter()
    assert len(vault.sql) == asked + 1  # one read of the flag; no impact
    assert len(started) == 2


def test_a_move_on_publish_that_operaton_stopped_isnt_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = moving(monkeypatch, {1: [running("MX-1")]})
    vault = Vault(active=3, older=[1], failed=True)
    assert asyncio.run(migration.auto_move(SimpleNamespace(db=vault))) == Counter(auto_move_done=1)  # type: ignore[arg-type]
    assert started == [] and vault.active is None


def test_a_refused_start_waits_for_the_next_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    moving(monkeypatch, {1: [running("MX-1")]}, refuse=True)
    vault = Vault(active=3, older=[1])
    out = asyncio.run(migration.auto_move(SimpleNamespace(db=vault)))  # type: ignore[arg-type]
    assert out == Counter(auto_move_waiting=1)
    assert vault.active == 3  # still on: the next pass tries again


def test_a_publish_meanwhile_leaves_the_flag_to_its_own_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = moving(monkeypatch, {1: [running("MX-1")]}, to=4)
    vault = Vault(active=3, older=[1])
    assert asyncio.run(migration.auto_move(SimpleNamespace(db=vault))) == Counter()  # type: ignore[arg-type]
    assert started == [] and vault.active == 3


class LockVault:
    """`start`'s lock connection: the advisory locks it takes, and the release that moves
    running sites now (None: a publish since chose not to)."""

    def __init__(self, chosen: int | None) -> None:
        self.chosen = chosen
        self.locks: list[str] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Rows:
        sql = str(statement)
        if "pg_advisory_xact_lock" in sql:
            self.locks.append((params or {})["k"])
            return Rows(None)
        if "where active and move_running" in sql:
            return Rows(self.chosen)
        raise AssertionError(sql)

    @asynccontextmanager
    async def begin(self):  # noqa: ANN202
        yield self


@pytest.mark.parametrize("chosen", [None, 4])
def test_the_workers_move_checks_its_release_under_publishs_lock(
    monkeypatch: pytest.MonkeyPatch, chosen: int | None
) -> None:
    """v3 was chosen to move running sites; v4 is published (unchecked: None; checked: 4)
    between `auto_move`'s look and `start`: nothing moves to v3, nor to v4 on v3's say."""

    async def never(*_: Any, **__: Any) -> Any:
        raise AssertionError("nothing is looked at once the choice is gone")

    monkeypatch.setattr(migration, "settle", never)
    monkeypatch.setattr(migration, "impact", never)
    vault = LockVault(chosen)
    ctx: Any = SimpleNamespace(db=vault, client=SimpleNamespace(slug="pilot-local"))
    with pytest.raises(Conflict, match="v3 no longer moves running sites"):
        asyncio.run(migration.start(ctx, 1, ["MX-1"], None, to_version=3))
    assert vault.locks == ["zm_migrate:pilot-local", "zm_publish:pilot-local"]


def test_an_owners_move_takes_only_the_move_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    async def busy(*_: Any) -> bool:
        return True

    monkeypatch.setattr(migration, "settle", busy)
    vault = LockVault(None)
    ctx: Any = SimpleNamespace(db=vault, client=SimpleNamespace(slug="pilot-local"))
    with pytest.raises(Conflict, match="still running"):
        asyncio.run(migration.start(ctx, 1, ["MX-1"], uuid.uuid4()))
    assert vault.locks == ["zm_migrate:pilot-local"]


class Mappings:
    def __init__(self, row: Any) -> None:
        self.row = row

    def mappings(self) -> "Mappings":
        return self

    def one_or_none(self) -> Any:
        return self.row

    def all(self) -> Any:
        return self.row

    def scalar_one(self) -> Any:
        return self.row


class FinishingVault:
    """`refresh` once Operaton finished: the move's cases, and the row it writes back."""

    def __init__(self, cases: list[Any], row: dict[str, Any]) -> None:
        self.cases, self.row = cases, row
        self.written: dict[str, Any] = {}

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Mappings:
        sql = str(statement)
        if sql.startswith("select c.id, c.code"):
            return Mappings(self.cases)
        if "pg_advisory_xact_lock" in sql or sql.startswith("select status = 'running'"):
            return Mappings(True)  # #410: one reader finishes the move, and it still runs
        if sql.startswith("update app.cases set release_version"):
            return Mappings(None)
        if sql.startswith("update app.case_migrations set status"):
            self.written = dict(params or {})
            return Mappings(
                {
                    **self.row,
                    "status": "done",
                    "skipped": json.loads(params["sk"]),
                    "rechecks": json.loads(params["r"]),
                }
            )
        raise AssertionError(sql)

    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield self

    begin = connect


async def no_follow(_ctx: Any, codes: list[str]) -> Counter[str]:
    """#422's follow-up for the moved cases (`org_moves.follow`, its own tests)."""
    return Counter()


def test_a_finished_move_keeps_the_skipped_steps_of_the_cases_that_moved_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = {"stage": "legal", "stage_name": "Legal", "task": "fire_noc", "name": "Fire NOC upload"}
    row = {
        "id": uuid.uuid4(),
        "from_version": 1,
        "to_version": 2,
        "case_ids": [uuid.uuid4(), uuid.uuid4()],
        "batches": [{"id": "b1", "process": "p", "total": 2, "completed": 2, "finished": True}],
        "status": "running",
        "moved": None,
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "started_by": None,
        "skipped": {"MX-1": [step], "MX-2": [step]},
    }
    cases = [
        SimpleNamespace(
            id=row["case_ids"][0],
            code="MX-1",
            flow_key="store_launch",
            process_instance_id="i1",
            started_version=1,
        ),
        SimpleNamespace(
            id=row["case_ids"][1],
            code="MX-2",
            flow_key="store_launch",
            process_instance_id="i2",
            started_version=1,
        ),
    ]

    async def release_of(conn: Any, version: int) -> Any:
        return SimpleNamespace(deployment_id="d2", workflow={}, version=version)

    class Engine:
        async def definitions_in(self, deployment: str) -> list[dict[str, Any]]:
            return [{"id": "def-v2"}]

        async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
            # MX-2's instance stayed on v1: Operaton didn't move it
            return [{"id": "i1", "definitionId": "def-v2"}, {"id": "i2", "definitionId": "def-v1"}]

    monkeypatch.setattr(migration, "_release", release_of)
    monkeypatch.setattr(migration.missing_details, "to_open", no_missing)  # #424: none
    monkeypatch.setattr(migration.org_moves, "follow", no_follow)
    vault = FinishingVault(cases, row)
    ctx: Any = SimpleNamespace(db=vault, operaton=Engine())
    done = asyncio.run(migration.refresh(ctx, migration._move(row)))
    assert set(done.skipped) == {"MX-1"}
    assert vault.written["m"] == 1


def test_a_site_that_moved_then_closed_before_the_pass_keeps_its_skipped_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running instances only come back while they run: one that moved and then ended is read
    from the history, by the definition it ended on."""
    step = {"stage": "legal", "stage_name": "Legal", "task": "fire_noc", "name": "Fire NOC upload"}
    ids = [uuid.uuid4(), uuid.uuid4(), uuid.uuid4()]
    row = {
        "id": uuid.uuid4(),
        "from_version": 1,
        "to_version": 2,
        "case_ids": ids,
        "batches": [{"id": "b1", "process": "p", "total": 3, "completed": 3, "finished": True}],
        "status": "running",
        "moved": None,
        "started_at": datetime.now(UTC),
        "finished_at": None,
        "started_by": None,
        "skipped": {"MX-1": [step], "MX-2": [step], "MX-3": [step]},
    }
    cases = [
        SimpleNamespace(
            id=ids[0],
            code="MX-1",
            flow_key="store_launch",
            process_instance_id="i1",
            started_version=1,
        ),
        SimpleNamespace(
            id=ids[1],
            code="MX-2",
            flow_key="store_launch",
            process_instance_id="i2",
            started_version=1,
        ),
        SimpleNamespace(
            id=ids[2],
            code="MX-3",
            flow_key="store_launch",
            process_instance_id="i3",
            started_version=1,
        ),
    ]

    async def release_of(conn: Any, version: int) -> Any:
        return SimpleNamespace(deployment_id="d2", workflow={}, version=version)

    asked: list[str] = []

    class Engine:
        async def definitions_in(self, deployment: str) -> list[dict[str, Any]]:
            return [{"id": "def-v2"}]

        async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
            return [{"id": "i1", "definitionId": "def-v2"}]  # MX-2 and MX-3 have ended

        async def history_instance(self, instance_id: str) -> dict[str, Any]:
            asked.append(instance_id)
            # MX-2 moved, then closed; MX-3 ended on v1 before Operaton moved it
            return {"processDefinitionId": "def-v2" if instance_id == "i2" else "def-v1"}

    monkeypatch.setattr(migration, "_release", release_of)
    monkeypatch.setattr(migration.missing_details, "to_open", no_missing)  # #424: none
    monkeypatch.setattr(migration.org_moves, "follow", no_follow)
    vault = FinishingVault(cases, row)
    ctx: Any = SimpleNamespace(db=vault, operaton=Engine())
    done = asyncio.run(migration.refresh(ctx, migration._move(row)))
    assert asked == ["i2", "i3"]  # only the ended ones are read from the history
    assert set(done.skipped) == {"MX-1", "MX-2"}
    assert vault.written["m"] == 2


# --- publish records the choice -----------------------------------------------------------------


class Recording:
    def __init__(self) -> None:
        self.sql: list[tuple[str, Any]] = []

    @asynccontextmanager
    async def begin(self):  # noqa: ANN202
        outer = self

        class Conn:
            async def execute(self, statement: Any, params: Any = None) -> Result:
                outer.sql.append((str(statement), params))
                return Result()

        yield Conn()


@pytest.mark.parametrize("choice", [True, False])
def test_publish_stores_the_choice_on_the_release(
    publishing: dict[str, Any],  # noqa: F811 - the fixture
    choice: bool,
) -> None:
    db = publishing["ctx"].db = Recording()
    result = asyncio.run(publish.publish(publishing["ctx"], Platform(), None, choice))  # type: ignore[arg-type]
    written = [p for sql, p in db.sql if "set move_running" in sql]
    assert written == [{"m": choice, "v": result.version}]
    db.sql.clear()
    asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert [p for sql, p in db.sql if "set move_running" in sql] == [{"m": False, "v": 2}]


def test_the_publish_route_passes_the_box_and_no_body_means_false(
    api: TestClient,  # noqa: F811 - the fixture
    rows: dict[str, Client],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[bool] = []

    async def fake_publish(ctx: Any, platform: Any, by: Any, move_running: bool = False) -> Any:
        seen.append(move_running)
        return publish.PublishResult(2, "dep-2", True, "s", ())

    async def context(_row: Client) -> Any:
        return SimpleNamespace()

    monkeypatch.setattr(publish, "publish", fake_publish)
    monkeypatch.setattr(api.app.state.resolver, "context", context)  # type: ignore[attr-defined]
    url = f"/owner/clients/{rows['pilot-local'].id}/publish"
    owner = bearer(token("owner", client=None))
    for body in ({"move_running": True}, {"move_running": False}, {}, None):
        response = api.post(url, headers=owner, json=body)
        assert response.status_code == 200, response.text
    assert seen == [True, False, False, False]


async def no_missing(*_: Any) -> list[Any]:
    return []

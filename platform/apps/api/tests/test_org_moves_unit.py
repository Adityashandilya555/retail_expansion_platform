"""Org moves without the stack (#332): the level map, membership merges, task group plans,
idempotent task moves, the publish guards and result, People's and sign-in's flags. The flow on
a real vault and engine runs in test_org_moves_integration.py (`-m integration`)."""

import asyncio
import copy
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from zm_api import org_moves, people, publish, releases
from zm_api.auth import Membership, access_pending
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.org_moves import Change, MemberRow
from zm_api.templates import load_templates

ASHA, RAVI, MEERA, KIRAN = (uuid.UUID(int=n) for n in range(1, 5))


def dept(key: str, *levels: int) -> dict[str, Any]:
    return {"key": key, "name": key.title(), "levels": [{"n": n} for n in levels]}


def move(src: str, dst: str, a: int | None = None, b: int | None = None) -> dict[str, Any]:
    return {"from": {"department": src, "level": a}, "to": {"department": dst, "level": b}}


# --- the level map -------------------------------------------------------------------------------


def test_a_level_move_maps_one_level_and_a_department_move_every_level() -> None:
    live = [dept("legal", 1, 2, 3), dept("audit", 1, 2)]
    draft = [dept("legal", 1, 2), dept("compliance", 1, 2)]
    levels, stops = org_moves.move_map(
        [move("legal", "compliance", 3, 2), move("audit", "legal")], live, draft
    )
    assert stops == []
    assert levels == {
        ("legal", 3): ("compliance", 2),
        ("audit", 1): ("legal", 1),
        ("audit", 2): ("legal", 2),
    }


def test_a_department_move_takes_held_levels_too_and_says_what_has_nowhere_to_go() -> None:
    """Older data: someone still holds audit L3, which the live release no longer has."""
    live = [dept("audit", 1, 2)]
    draft = [dept("legal", 1, 2)]
    levels, stops = org_moves.move_map([move("audit", "legal")], live, draft, {"audit": {2, 3}})
    assert levels == {("audit", 1): ("legal", 1), ("audit", 2): ("legal", 2)}
    assert stops == [
        "audit L3 has nowhere to go: legal has no level 3 (move_department with the levels"
        " says where it goes)"
    ]


def test_a_move_to_the_same_place_is_left_out() -> None:
    levels, _ = org_moves.move_map(
        [move("legal", "legal", 1, 1), move("legal", "legal")],
        [dept("legal", 1, 2)],
        [dept("legal", 1, 2)],
    )
    assert levels == {}


def test_problems_reads_both_orgs_from_their_workflows() -> None:
    live = {"org": {"departments": [dept("legal", 1, 2)]}}
    draft = {"org": {"departments": [dept("management", 1)]}}
    (stop,) = org_moves.problems([move("legal", "management")], live, draft, {})
    assert stop.startswith("legal L2 has nowhere to go")


def test_moves_of_skips_malformed_moves() -> None:
    good = move("legal", "audit")
    doc = {"org": {"moves": [good, {"from": "legal"}, {"from": {}, "to": {}}, 3]}}
    assert org_moves.moves_of(doc) == [good]
    assert org_moves.moves_of({"org": {}}) == org_moves.moves_of(None) == []


# --- groups -------------------------------------------------------------------------------------


def test_groups_map_with_their_region_and_a_swap_changes_nothing() -> None:
    swap = {("legal", 1): ("legal", 2), ("legal", 2): ("legal", 1)}
    assert org_moves.parse_group("legal__L2__r_west") == ("legal", 2, "west")
    assert org_moves.parse_group("legal") is None
    assert org_moves.parse_group("ops__Lx") is None
    assert org_moves.map_group("legal__L1__r_west", swap) == "legal__L2__r_west"
    assert org_moves.map_group("design__L1", swap) == "design__L1"
    assert org_moves.plan_task(["legal__L1", "legal__L2"], swap) == ([], [])
    assert org_moves.plan_task(["legal__L1", "design__L1"], swap) == (["legal__L2"], ["legal__L1"])
    assert org_moves.from_groups({("legal", 3): ("compliance", 2)}, ["west"]) == [
        "legal__L3",
        "legal__L3__r_west",
    ]


# --- memberships --------------------------------------------------------------------------------


def test_asha_moves_with_her_renumbered_level_keeping_scope_and_region() -> None:
    rows = [MemberRow(ASHA, "legal", 3, "department", "west"), MemberRow(KIRAN, "design", 1)]
    after, changes = org_moves.plan_memberships(rows, {("legal", 3): ("legal", 2)})
    assert after == {ASHA: [MemberRow(ASHA, "legal", 2, "department", "west")]}  # Kiran untouched
    assert changes == [Change(ASHA, "legal", 3, "legal", 2)]


def test_two_memberships_landing_on_one_department_keep_the_higher_level() -> None:
    """Ravi: Legal L1 and Audit L2; Audit merges into Legal → Legal L2."""
    levels = {("audit", 1): ("legal", 1), ("audit", 2): ("legal", 2)}
    rows = [
        MemberRow(RAVI, "audit", 2, "own"),
        MemberRow(RAVI, "legal", 1, "all"),
        MemberRow(MEERA, "audit", 1, "own"),
        MemberRow(MEERA, "legal", 1, "department"),
    ]
    after, changes = org_moves.plan_memberships(rows, levels)
    assert after[RAVI] == [MemberRow(RAVI, "legal", 2, "own")]
    ravi = [c for c in changes if c.user_id == RAVI]
    assert sorted(ravi, key=lambda c: c.from_department) == [
        Change(RAVI, "audit", 2, "legal", 2),
        Change(RAVI, "legal", 1, "legal", 2),
    ]
    # a tie keeps the membership that didn't move, with its scope; only Audit's is recorded
    assert after[MEERA] == [MemberRow(MEERA, "legal", 1, "department")]
    assert [c for c in changes if c.user_id == MEERA] == [Change(MEERA, "audit", 1, "legal", 1)]


def test_a_swap_moves_both_people() -> None:
    swap = {("legal", 1): ("legal", 2), ("legal", 2): ("legal", 1)}
    rows = [MemberRow(ASHA, "legal", 1), MemberRow(RAVI, "legal", 2)]
    after, changes = org_moves.plan_memberships(rows, swap)
    assert after == {ASHA: [MemberRow(ASHA, "legal", 2)], RAVI: [MemberRow(RAVI, "legal", 1)]}
    assert len(changes) == 2


# --- apply, in publish's transaction ------------------------------------------------------------


class Result(list):
    def all(self) -> list[Any]:
        return list(self)

    def scalars(self) -> list[Any]:
        return [r[0] for r in self]


class FakeConn:
    def __init__(
        self,
        members: list[tuple[Any, ...]] = (),
        groups: list[tuple] = (),
        free: bool = True,
        releases: list[tuple[int, dict[str, Any]]] = (),
        older: bool = True,
    ) -> None:
        self.members = list(members)
        self.groups = list(groups)  # (release_version, task_id, add, remove[, done])
        self.free = free  # whether `finish`'s (or publish's) lock is free
        self.releases = list(releases)  # (version, org) of the releases that carry moves
        self.older = older  # whether a case started before the newest of them
        self.sql: list[tuple[str, dict[str, Any]]] = []

    async def scalar(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        self.sql.append((str(stmt), params or {}))
        return self.older if str(stmt).startswith("select exists") else self.free

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Result:
        sql = str(stmt)
        self.sql.append((sql, params or {}))
        if sql.startswith("select distinct department, level from app.memberships"):
            return Result({(r[1], r[2]) for r in self.members})
        if sql.startswith("select user_id, department, level, scope, region"):
            touched = {r[0] for r in self.members if r[1] in params["d"]}
            return Result(sorted(r for r in self.members if r[0] in touched))
        if sql.startswith("select distinct task_id from app.task_group_moves"):
            return Result((g[1],) for g in self.groups if g[0] < params["v"] and not done(g))
        if sql.startswith("select release_version, task_id, add_groups, remove_groups, done_at"):
            return Result((*g[:4], done(g)) for g in self.groups if g[1] in params["ids"])
        if sql.startswith("select version, workflow -> 'org' from app.releases"):
            return Result(r for r in self.releases if r[0] <= params["v"])
        if "from app.task_group_moves where done_at is null" in sql:
            return Result(g[:4] for g in self.groups if not done(g))
        return Result()

    def ran(self, start: str) -> list[dict[str, Any]]:
        return [p for s, p in self.sql if s.startswith(start)]


def done(group_move: tuple) -> bool:
    return len(group_move) > 4 and bool(group_move[4])


class FakeEngine:
    """Open tasks and their candidate groups, as Operaton keeps them (a link per add); `defs`:
    a task's process definition now, `marks`: the one that created it (#422's `zm_def`)."""

    def __init__(
        self,
        links: dict[str, list[str]],
        down: set[str] = frozenset(),
        defs: dict[str, str] | None = None,
        marks: dict[str, str] | None = None,
        cases: dict[str, str] | None = None,
    ) -> None:
        self.links = links
        self.down = down
        self.defs = defs or {}
        self.marks = marks or {}
        self.cases = cases or {}  # task → its case's code (the business key)
        self.writes: list[tuple[str, str, str]] = []
        self.reads: list[str] = []

    def _task(self, task_id: str) -> dict[str, Any]:
        return {
            "id": task_id,
            **({"processDefinitionId": self.defs[task_id]} if task_id in self.defs else {}),
        }

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads.append("all_tasks")
        if not query:  # every open task (`follow`)
            return [self._task(t) for t in self.links]
        if "processInstanceBusinessKeyIn" in query:  # the tasks of some cases (`follow(codes)`)
            codes = set(query["processInstanceBusinessKeyIn"])
            return [self._task(t) for t in self.links if self.cases.get(t) in codes]
        assert query["includeAssignedTasks"] is True
        wanted = set(query["candidateGroups"])
        return [self._task(t) for t, gs in self.links.items() if wanted & set(gs)]

    async def variable_instances(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        assert body["variableName"] == "zm_def"
        return [{"taskId": t, "value": self.marks[t]} for t in body["taskIdIn"] if t in self.marks]

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        self.reads.append(f"links:{task_id}")
        if task_id in self.down:
            raise OperatonError("identity_links", 503, None)
        if task_id not in self.links:
            raise NotFound("Task not found")
        return [{"groupId": g, "userId": None, "type": "candidate"} for g in self.links[task_id]]

    async def add_candidate_group(self, task_id: str, group: str) -> None:
        self.writes.append(("add", task_id, group))
        self.links[task_id].append(group)

    async def delete_candidate_group(self, task_id: str, group: str) -> None:
        self.writes.append(("delete", task_id, group))
        self.links[task_id] = [g for g in self.links[task_id] if g != group]


def ctx_of(engine: FakeEngine, conn: FakeConn | None = None) -> Any:
    conn = conn or FakeConn()

    class Db:
        @asynccontextmanager
        async def connect(self):  # noqa: ANN202
            yield conn

        begin = connect

    return SimpleNamespace(operaton=engine, db=Db(), client=SimpleNamespace(slug="pilot-local"))


LIVE = {"org": {"departments": [dept("legal", 1, 2, 3), dept("audit", 1, 2)]}}
DRAFT = {
    "org": {
        "departments": [dept("legal", 1, 2)],
        "moves": [move("legal", "legal", 3, 2), move("audit", "legal")],
    }
}


def test_apply_moves_the_memberships_records_them_and_plans_the_open_tasks() -> None:
    conn = FakeConn(
        [
            (ASHA, "legal", 3, "own", None),
            (RAVI, "audit", 2, "own", None),
            (RAVI, "legal", 1, "all", None),
            (KIRAN, "legal", 1, "own", None),
        ]
    )
    engine = FakeEngine(
        {"t1": ["legal__L3"], "t2": ["audit__L1", "legal__L1"], "t3": ["legal__L1"]}
    )
    applied = asyncio.run(org_moves.apply(ctx_of(engine), conn, 7, DRAFT, LIVE))
    assert applied == org_moves.Applied(sorted([ASHA, RAVI]), 2)
    assert {p["u"] for p in conn.ran("delete from app.memberships")} == {ASHA, RAVI}
    assert sorted(
        (p["u"], p["d"], p["l"]) for p in conn.ran("insert into app.memberships")
    ) == sorted([(ASHA, "legal", 2), (RAVI, "legal", 2)])
    history = conn.ran("insert into app.membership_moves")
    assert {(p["u"], p["fd"], p["fl"], p["td"], p["tl"]) for p in history} == {
        (ASHA, "legal", 3, "legal", 2),
        (RAVI, "audit", 2, "legal", 2),
        (RAVI, "legal", 1, "legal", 2),
    }
    assert all(p["v"] == 7 for p in history)
    (unsynced,) = conn.ran("update app.users set unsynced_since")
    assert unsynced["ids"] == sorted([ASHA, RAVI])
    planned = {p["t"]: (p["a"], p["r"]) for p in conn.ran("insert into app.task_group_moves")}
    # t2: audit L1 merges into legal L1, which it already names; t3 names no moved level
    assert planned == {"t1": (["legal__L2"], ["legal__L3"]), "t2": ([], ["audit__L1"])}
    assert engine.writes == []  # the engine changes only after the commit (`finish`)


def test_apply_locks_the_people_it_moves_before_reading_their_memberships() -> None:
    conn = FakeConn([(ASHA, "legal", 3, "own", None)])
    asyncio.run(org_moves.apply(ctx_of(FakeEngine({})), conn, 7, DRAFT, LIVE))
    sql = [s for s, _ in conn.sql]
    lock = next(i for i, s in enumerate(sql) if s.startswith("select id from app.users"))
    read = next(i for i, s in enumerate(sql) if s.startswith("select user_id, department, level"))
    assert lock < read and sql[lock].endswith("order by id for update")
    assert conn.sql[lock][1] == {"d": ["audit", "legal"]}


def test_a_task_an_earlier_release_has_yet_to_move_follows_the_next_move_too() -> None:
    # v2 planned Audit L1 → Compliance L1 for t9 and the engine refused; v3 moves Compliance into
    # Legal: t9 is planned from where v2 leaves it, and `finish` applies v2's plan, then v3's
    live = {"org": {"departments": [dept("compliance", 1), dept("legal", 1)]}}
    draft = {"org": {"departments": [dept("legal", 1)], "moves": [move("compliance", "legal")]}}
    conn = FakeConn(
        [(ASHA, "compliance", 1, "own", None)],
        groups=[(2, "t9", ["compliance__L1"], ["audit__L1"])],
    )
    engine = FakeEngine({"t9": ["audit__L1"], "t5": ["legal__L1"]})
    asyncio.run(org_moves.apply(ctx_of(engine), conn, 3, draft, live))
    planned = {p["t"]: (p["a"], p["r"]) for p in conn.ran("insert into app.task_group_moves")}
    assert planned == {"t9": (["legal__L1"], ["compliance__L1"])}
    assert org_moves.pending_groups(["audit__L1"], [(["compliance__L1"], ["audit__L1"])]) == {
        "compliance__L1"
    }


def test_apply_with_nowhere_to_go_is_422_and_writes_nothing() -> None:
    conn = FakeConn([(ASHA, "audit", 3, "own", None)])
    with pytest.raises(UnprocessableContent, match="audit L3 has nowhere to go"):
        asyncio.run(org_moves.apply(ctx_of(FakeEngine({})), conn, 7, DRAFT, LIVE))
    assert not [s for s, _ in conn.sql if not s.startswith("select")]


def test_apply_before_the_first_release_or_without_moves_does_nothing() -> None:
    conn = FakeConn([(ASHA, "legal", 3, "own", None)])
    nothing = org_moves.Applied()
    assert asyncio.run(org_moves.apply(ctx_of(FakeEngine({})), conn, 1, DRAFT, None)) == nothing
    bare = {"org": {"departments": DRAFT["org"]["departments"], "moves": []}}
    assert asyncio.run(org_moves.apply(ctx_of(FakeEngine({})), conn, 2, bare, LIVE)) == nothing
    assert conn.sql == []


# --- the open tasks, after the commit -----------------------------------------------------------


def test_finish_moves_each_task_once_and_running_again_adds_nothing() -> None:
    plan = [
        (7, "t1", ["legal__L2"], ["legal__L3"]),
        (7, "gone", ["legal__L2"], ["legal__L3"]),
        (7, "t2", ["legal__L2"], ["legal__L3"]),
    ]
    engine = FakeEngine({"t1": ["legal__L3"], "t2": ["legal__L3"]}, down={"t2"})
    conn = FakeConn(groups=plan)
    counts = asyncio.run(org_moves.finish(ctx_of(engine, conn)))
    assert counts == Counter(tasks_moved=2, task_move_failed=1)  # a task gone since is done
    assert engine.links["t1"] == ["legal__L2"]
    assert [p["t"] for p in conn.ran("update app.task_group_moves")] == ["t1", "gone"]
    # the reconciler's retry, or a publish again, before the done mark landed: no duplicate link
    engine.writes.clear()
    asyncio.run(org_moves.move_task(ctx_of(engine), "t1", ["legal__L2"], ["legal__L3"]))
    assert engine.writes == []
    assert engine.links["t1"] == ["legal__L2"]


def test_finish_runs_one_at_a_time_and_leaves_the_work_to_the_run_going() -> None:
    engine = FakeEngine({"t1": ["legal__L3"]})
    conn = FakeConn(groups=[(7, "t1", ["legal__L2"], ["legal__L3"])], free=False)
    assert asyncio.run(org_moves.finish(ctx_of(engine, conn))) == Counter()
    assert engine.writes == [] and conn.ran("update app.task_group_moves") == []
    (lock,) = [s for s, _ in conn.sql if "advisory" in s]
    assert "pg_try_advisory_xact_lock" in lock


def test_a_failed_plan_holds_the_tasks_later_plans_for_the_next_run() -> None:
    plan = [
        (2, "t9", ["compliance__L1"], ["audit__L1"]),
        (3, "t9", ["legal__L1"], ["compliance__L1"]),
    ]
    engine = FakeEngine({"t9": ["audit__L1"]}, down={"t9"})
    conn = FakeConn(groups=plan)
    assert asyncio.run(org_moves.finish(ctx_of(engine, conn))) == Counter(task_move_failed=1)
    assert conn.ran("update app.task_group_moves") == []


def test_a_task_someone_already_added_the_group_to_only_loses_the_old_one() -> None:
    engine = FakeEngine({"t1": ["legal__L3", "legal__L2"]})
    asyncio.run(org_moves.move_task(ctx_of(engine), "t1", ["legal__L2"], ["legal__L3"]))
    assert engine.writes == [("delete", "t1", "legal__L3")]


BASE = "http://operaton.test:8080/engine-rest"


@respx.mock
def test_candidate_groups_are_added_and_deleted_over_identity_links() -> None:
    op = OperatonClient(BASE, auth=("zm-service", "pw"), client="pilot-local")
    add = respx.post(f"{BASE}/task/t1/identity-links").respond(204)
    delete = respx.post(f"{BASE}/task/t1/identity-links/delete").respond(204)
    asyncio.run(op.add_candidate_group("t1", "legal__L2"))
    asyncio.run(op.delete_candidate_group("t1", "legal__L3"))
    assert json.loads(add.calls[0].request.content) == {"groupId": "legal__L2", "type": "candidate"}
    assert json.loads(delete.calls[0].request.content) == {
        "groupId": "legal__L3",
        "type": "candidate",
    }
    respx.post(f"{BASE}/task/gone/identity-links").respond(
        404, json={"type": "NullValueException", "message": "Cannot find task with id gone"}
    )
    with pytest.raises(NotFound):
        asyncio.run(op.add_candidate_group("gone", "legal__L2"))
    asyncio.run(op.aclose())


# --- the draft's moves are cleared once a release carries them ----------------------------------


def test_the_clear_patch_empties_the_moves_and_undoes_nothing() -> None:
    assert org_moves.clear_patch(DRAFT) == (
        [{"op": "replace", "path": "/org/moves", "value": []}],
        [],
    )
    assert org_moves.clear_patch({"org": {"moves": []}}) is None


def test_the_unplaced_warning_names_up_to_ten_people() -> None:
    assert org_moves.unplaced_warning(["Asha"], 4) == (
        "1 person is in a department or level v4 doesn't have (Asha): they keep their older"
        " groups; give them a department on People"
    )
    many = org_moves.unplaced_warning([f"P{n}" for n in range(12)], 4)
    assert many.startswith("12 people are") and "P9 and 2 more" in many


# --- publish ------------------------------------------------------------------------------------


def matrix_retail() -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "matrix-retail"))


class PublishConn:
    async def execute(self, *_: Any) -> Result:
        return Result()


class PublishDb:
    @asynccontextmanager
    async def begin(self):  # noqa: ANN202
        yield PublishConn()


class Platform:
    @asynccontextmanager
    async def begin(self):  # noqa: ANN202
        yield PublishConn()


class Deployer:
    async def deploy(self, name: str, files: dict[str, str], source: str) -> dict[str, Any]:
        return {"id": "dep-2"}


def release_row(version: int, workflow: dict[str, Any], **kw: Any) -> releases.ReleaseRow:
    values = {
        "version": version,
        "deployment_id": f"dep-{version}",
        "workflow": workflow,
        "sha256": "s",
        "published_by": None,
        "active": True,
    }
    found = {f: values.get(f) for f in releases.ReleaseRow.__dataclass_fields__}  # rest: None
    return releases.ReleaseRow(**(found | kw))


@pytest.fixture
def publishing(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`publish()` with the vault, the sandbox, the engine and the control plane stood in for;
    the draft moves Legal L2 to L1 against a live matrix-retail."""
    live = matrix_retail()
    draft = matrix_retail()
    draft["org"]["moves"] = [move("legal", "legal", 2, 1)]
    state: dict[str, Any] = {"draft": draft, "existing": None, "calls": []}

    async def none(*_: Any, **__: Any) -> Any:
        return None

    async def empty(*_: Any, **__: Any) -> Any:
        return []

    async def get_draft(*_: Any, **__: Any) -> dict[str, Any]:
        return state["draft"]

    async def existing(*_: Any) -> Any:
        return state["existing"]

    async def insert(conn: Any, values: dict[str, Any]) -> releases.ReleaseRow:
        return release_row(2, values["workflow"])

    async def apply(ctx: Any, conn: Any, version: int, workflow: Any, live_wf: Any) -> Any:
        state["calls"].append(("apply", version, workflow["org"]["moves"], live_wf is live))
        return org_moves.Applied([ASHA], 1)

    async def clear(conn: Any, draft: Any, version: int, by: Any) -> None:
        state["calls"].append(("clear", version))

    async def sync(ctx: Any, user: Any) -> None:
        state["calls"].append(("sync", user))

    async def finish(ctx: Any) -> Counter[str]:
        state["calls"].append(("finish",))
        return Counter(tasks_moved=1)

    monkeypatch.setattr(releases, "get_draft", get_draft)
    monkeypatch.setattr(releases, "published_fields", empty)
    monkeypatch.setattr(
        releases, "active_release", lambda _c: asyncio.sleep(0, release_row(1, live))
    )
    monkeypatch.setattr(releases, "release_by_deployment", existing)
    monkeypatch.setattr(releases, "next_version", lambda _c: asyncio.sleep(0, 2))
    monkeypatch.setattr(releases, "insert_release", insert)
    monkeypatch.setattr(publish.decisions, "load", lambda _c: asyncio.sleep(0, {}))
    monkeypatch.setattr(publish.decisions, "clear", none)
    monkeypatch.setattr(publish.sandbox, "check_release", empty)
    monkeypatch.setattr(publish, "_ensure_groups", none)
    monkeypatch.setattr(publish, "_refuse_dropped_flows_with_open_cases", none)
    monkeypatch.setattr(publish, "_clear_moves", clear)
    monkeypatch.setattr(publish.cr_review, "carried", lambda _c: asyncio.sleep(0, {}))
    monkeypatch.setattr(publish.cr_review, "ship", none)
    monkeypatch.setattr(org_moves, "held_levels", lambda _c: asyncio.sleep(0, {"legal": {1, 2}}))
    monkeypatch.setattr(org_moves, "apply", apply)
    monkeypatch.setattr(org_moves, "unplaced", lambda _c, _w: asyncio.sleep(0, ["Kiran"]))
    monkeypatch.setattr(org_moves, "finish", finish)
    monkeypatch.setattr(publish.users, "sync_user", sync)
    state["ctx"] = SimpleNamespace(
        db=PublishDb(),
        operaton=Deployer(),
        client=SimpleNamespace(slug="pilot-local", id=uuid.uuid4(), stage="live"),
    )
    return state


def test_publish_moves_the_people_follows_up_and_reports_it(publishing: dict[str, Any]) -> None:
    result = asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert result.created and result.version == 2
    assert result.moved == publish.Moved(people=1, unplaced=1)
    assert publishing["calls"] == [
        ("apply", 2, [move("legal", "legal", 2, 1)], True),  # the release carries its moves
        ("clear", 2),
        ("sync", ASHA),
        ("finish",),
    ]
    assert result.warnings[-1].startswith("1 person is in a department or level v2")
    assert "moved" in publish.PublishOut.model_fields


def test_a_draft_whose_only_change_is_its_moves_is_refused(publishing: dict[str, Any]) -> None:
    publishing["existing"] = release_row(1, matrix_retail())
    with pytest.raises(Conflict, match="org moves"):
        asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert publishing["calls"] == []


def test_a_change_that_makes_no_new_version_is_said_not_to_be_live(
    publishing: dict[str, Any],
) -> None:
    """Review of #579: the diff promised it, so Publish may not just say that nothing changed."""
    publishing["draft"]["org"]["moves"] = []
    publishing["existing"] = release_row(1, matrix_retail())
    same = asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert not same.created and not any(w.startswith("Not live") for w in same.warnings)
    publishing["draft"]["flows"][0]["reassign"] = {"by": "same_or_above"}
    told = asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert not told.created and told.warnings[0].startswith("Not live: v1 stays as it was")


def test_a_move_with_nowhere_to_go_stops_publish_before_anything_deploys(
    publishing: dict[str, Any],
) -> None:
    publishing["draft"]["org"]["moves"] = [move("legal", "management")]  # management: L1 only

    class NoDeploy:
        async def deploy(self, *_: Any) -> Any:
            raise AssertionError("deployed")

    publishing["ctx"].operaton = NoDeploy()
    with pytest.raises(UnprocessableContent, match="legal L2 has nowhere to go"):
        asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]


def test_a_failed_mirror_or_task_move_is_a_warning_not_a_failure(
    publishing: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any) -> Any:
        raise OperatonError("sync", 503, None)

    async def failed(ctx: Any) -> Counter[str]:
        return Counter(task_move_failed=2)

    monkeypatch.setattr(publish.users, "sync_user", down)
    monkeypatch.setattr(org_moves, "finish", failed)
    result = asyncio.run(publish.publish(publishing["ctx"], Platform(), None))  # type: ignore[arg-type]
    assert result.created
    assert any("aren't in their new groups yet" in w for w in result.warnings)
    assert any("open tasks haven't followed" in w for w in result.warnings)


# --- People and sign-in -------------------------------------------------------------------------


def person(*memberships: tuple[str, int]) -> people.UserOut:
    return people.UserOut.model_validate(
        {
            "id": uuid.uuid4(),
            "email": "p@example.com",
            "name": "P",
            "status": "active",
            "is_client_admin": False,
            "created_at": "2026-12-01T00:00:00Z",
            "memberships": [{"department": d, "level": n, "scope": "own"} for d, n in memberships],
            "roles": [],
        }
    )


def test_people_flags_retired_memberships_unassigned_people_and_their_last_move() -> None:
    live = {"org": {"departments": [dept("legal", 1, 2)]}}
    placed_one, moved_one, nowhere, nobody = (
        person(("legal", 2)),
        person(("legal", 1)),
        person(("audit", 1), ("legal", 3)),
        person(),
    )
    out = people.placed([placed_one, moved_one, nowhere, nobody], live, {moved_one.id: 3})
    assert [u.unassigned for u in out] == [False, False, True, True]
    assert [m.retired for m in out[2].memberships] == [True, True]
    assert [u.moved_in for u in out] == [None, 3, None, None]
    # before the first release nothing is retired and nobody is unassigned
    assert not any(u.unassigned for u in people.placed([nowhere, nobody], None, {}))


def test_sign_in_is_never_blocked_and_says_when_access_is_still_being_set_up() -> None:
    live = {"org": {"departments": [dept("legal", 1, 2)], "roles": [{"key": "cfo"}]}}

    def m(d: str, n: int) -> Membership:
        return Membership(department=d, level=n, scope="own")

    assert access_pending(live, [m("audit", 1)], []) is True
    assert access_pending(live, [], []) is True
    assert access_pending(live, [m("legal", 2)], []) is False
    assert access_pending(live, [m("audit", 1)], ["cfo"]) is False
    assert access_pending(None, [], []) is False


def test_the_draft_moves_route_is_in_the_api() -> None:
    from zm_api.main import create_app

    paths = create_app().openapi()["paths"]
    assert "get" in paths["/owner/clients/{client_id}/draft/moves"]
    assert httpx  # imported for respx's mocks


# --- #422: steps an older release names follow later moves ---------------------------------------

V2_MERGE = {"departments": [dept("legal", 1, 2)], "moves": [move("audit", "legal")]}
V3_SWAP = {
    "departments": [dept("legal", 1, 2)],
    "moves": [move("legal", "legal", 1, 2), move("legal", "legal", 2, 1)],
}


@pytest.fixture
def versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Process definition `d<n>` belongs to release n; anything else to no release."""

    async def release_for_task(_ctx: Any, definition: str) -> Any:
        if not definition.startswith("d"):
            raise NotFound("No release for this process")
        return SimpleNamespace(version=int(definition[1:]))

    monkeypatch.setattr(releases, "release_for_task", release_for_task)


def planned_of(conn: FakeConn) -> dict[tuple[int, str], tuple[list[str], list[str], bool]]:
    return {
        (p["v"], p["t"]): (p["a"], p["r"], p["d"])
        for p in conn.ran("insert into app.task_group_moves")
    }


def test_a_release_s_level_map_is_read_back_from_its_moves() -> None:
    assert org_moves.release_levels({"org": V2_MERGE}) == {
        ("audit", 1): ("legal", 1),
        ("audit", 2): ("legal", 2),
    }
    assert org_moves.release_levels({"org": V3_SWAP}) == {
        ("legal", 1): ("legal", 2),
        ("legal", 2): ("legal", 1),
    }
    assert org_moves.release_levels({"org": {"departments": []}}) == {}


def test_a_step_an_older_release_named_follows_each_later_move_in_order_once(
    versions: None,
) -> None:
    # v2 merges Audit into Legal, v3 swaps Legal's levels. A step v1 created for Audit L1 goes
    # to Legal L1 (v2), then to L2 (v3); a step v2 created for Legal L1 only takes the swap; v3's
    # own step, and a standalone task, nothing
    engine = FakeEngine(
        {"a1": ["audit__L1"], "l1": ["legal__L1"], "new": ["legal__L2"], "solo": ["audit__L1"]},
        defs={"a1": "d1", "l1": "d2", "new": "d3"},
    )
    conn = FakeConn(releases=[(2, V2_MERGE), (3, V3_SWAP)])
    counts = asyncio.run(org_moves.follow(ctx_of(engine, conn)))
    assert planned_of(conn) == {
        (2, "a1"): (["legal__L1"], ["audit__L1"], False),
        (3, "a1"): (["legal__L2"], ["legal__L1"], False),
        (3, "l1"): (["legal__L2"], ["legal__L1"], False),
    }
    assert counts["tasks_followed"] == 2
    assert "links:new" not in engine.reads and "links:solo" not in engine.reads
    # the next pass finds every plan made: nothing is read or planned again, a swap never twice
    again = FakeConn(
        groups=[(v, t, a, r) for (v, t), (a, r, _) in planned_of(conn).items()],
        releases=conn.releases,
    )
    engine.reads.clear()
    assert asyncio.run(org_moves.follow(ctx_of(engine, again)))["tasks_followed"] == 0
    assert planned_of(again) == {} and not [r for r in engine.reads if r.startswith("links:")]


def test_the_definition_that_created_a_step_wins_over_the_one_a_move_gave_it(
    versions: None,
) -> None:
    # created under v1 for Audit L1, then the case moved to v3: the engine says v3's definition,
    # the marker says v1's, and v1's names are the ones it carries
    engine = FakeEngine({"a1": ["audit__L1"]}, defs={"a1": "d3"}, marks={"a1": "d1"})
    conn = FakeConn(releases=[(2, V2_MERGE), (3, V3_SWAP)])
    asyncio.run(org_moves.follow(ctx_of(engine, conn)))
    assert planned_of(conn) == {
        (2, "a1"): (["legal__L1"], ["audit__L1"], False),
        (3, "a1"): (["legal__L2"], ["legal__L1"], False),
    }


def test_a_move_that_changes_nothing_for_a_step_is_recorded_done(versions: None) -> None:
    engine = FakeEngine({"bd": ["bd__L1"]}, defs={"bd": "d1"})
    conn = FakeConn(releases=[(2, V2_MERGE)])
    assert asyncio.run(org_moves.follow(ctx_of(engine, conn)))["tasks_followed"] == 0
    assert planned_of(conn) == {(2, "bd"): ([], [], True)}


@pytest.mark.parametrize(
    "conn",
    [
        FakeConn(),  # no release carries moves
        FakeConn(releases=[(2, V2_MERGE)], older=False),  # every case started on v2 or later
        FakeConn(releases=[(2, V2_MERGE)], free=False),  # a publish is running
    ],
)
def test_follow_reads_no_task_without_work_or_beside_a_publish(
    conn: FakeConn, versions: None
) -> None:
    engine = FakeEngine({"a1": ["audit__L1"]}, defs={"a1": "d1"})
    assert asyncio.run(org_moves.follow(ctx_of(engine, conn))) == Counter()
    assert engine.reads == [] and planned_of(conn) == {}


def test_publish_plans_the_releases_a_step_missed_before_its_own(versions: None) -> None:
    # v2 swapped Legal's levels; v3 moves Legal L1 into Compliance. A step v1 created for Legal L1
    # (v1's juniors, Legal L2 since v2) must not go to Compliance: v2's swap is planned first,
    # and v3 then has nothing to move
    v3 = {
        "org": {
            "departments": [dept("legal", 1, 2), dept("compliance", 1)],
            "moves": [move("legal", "compliance", 1, 1)],
        }
    }
    live = {"org": {"departments": [dept("legal", 1, 2), dept("compliance", 1)]}}
    engine = FakeEngine({"j": ["legal__L1"], "s": ["legal__L1"]}, defs={"j": "d1", "s": "d2"})
    conn = FakeConn([(ASHA, "legal", 1, "own", None)], releases=[(2, V3_SWAP)])
    asyncio.run(org_moves.apply(ctx_of(engine), conn, 3, v3, live))
    assert planned_of(conn) == {
        (2, "j"): (["legal__L2"], ["legal__L1"], False),
        (3, "j"): ([], [], True),
        (3, "s"): (["compliance__L1"], ["legal__L1"], False),  # v2's own Legal L1: v3 moves it
    }


def test_follow_checks_only_for_running_cases_on_an_older_release(versions: None) -> None:
    # a case moved to the newest release, or one that ended, keeps no pass reading the engine
    conn = FakeConn(releases=[(2, V2_MERGE)], older=False)
    engine = FakeEngine({"a1": ["audit__L1"]}, defs={"a1": "d1"})
    asyncio.run(org_moves.follow(ctx_of(engine, conn)))
    ((sql, params),) = [(s, p) for s, p in conn.sql if s.startswith("select exists")]
    assert "c.release_version < :v" in sql and "operaton.act_ru_execution" in sql
    assert params == {"v": 2} and engine.reads == []


def test_follow_for_moved_cases_reads_only_their_tasks_and_waits_for_a_publish(
    versions: None,
) -> None:
    # the move just took ZM-1 and ZM-2 to v2: the pass's check would skip them now. Their step
    # created under v1 still follows v2's merge; ZM-3's isn't read
    engine = FakeEngine(
        {"a1": ["audit__L1"], "a2": ["legal__L1"], "a3": ["audit__L1"]},
        defs={"a1": "d2", "a2": "d2", "a3": "d1"},
        marks={"a1": "d1", "a2": "d2"},
        cases={"a1": "ZM-1", "a2": "ZM-2", "a3": "ZM-3"},
    )
    conn = FakeConn(releases=[(2, V2_MERGE)], older=False, free=False)
    counts = asyncio.run(org_moves.follow(ctx_of(engine, conn), ["ZM-1", "ZM-2"]))
    assert planned_of(conn) == {(2, "a1"): (["legal__L1"], ["audit__L1"], False)}
    assert counts["tasks_followed"] == 1
    assert "links:a3" not in engine.reads
    # no "is a case older" check; the publish lock is waited for (bounded), not tried
    assert not conn.ran("select exists") and not conn.ran("select pg_try_advisory")
    assert conn.ran("set local lock_timeout") and conn.ran("select pg_advisory_xact_lock")
    nobody = ctx_of(engine, FakeConn(releases=[(2, V2_MERGE)]))
    assert asyncio.run(org_moves.follow(nobody, [])) == Counter()


def test_a_task_the_engine_cant_read_is_counted_and_left_for_the_next_pass(
    versions: None, caplog: pytest.LogCaptureFixture
) -> None:
    engine = FakeEngine(
        {"a1": ["audit__L1"], "a2": ["audit__L2"]}, down={"a1"}, defs={"a1": "d1", "a2": "d1"}
    )
    conn = FakeConn(releases=[(2, V2_MERGE)])
    with caplog.at_level("INFO", logger="zm_api.org_moves"):
        counts = asyncio.run(org_moves.follow(ctx_of(engine, conn)))
    assert counts == Counter(tasks_followed=1, task_follow_failed=1)
    assert planned_of(conn) == {(2, "a2"): (["legal__L2"], ["audit__L2"], False)}
    (line,) = [r for r in caplog.records if r.getMessage().startswith("followed org moves")]
    assert line.getMessage().endswith('{"tasks": 2, "planned": 1, "failed": 1}')
    assert line.client == "pilot-local"

"""#423 without the stack: steps no one can take, by cause; give to a person; offer to a team."""

import asyncio
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import attention, handovers, notifications, people, reassign, releases, tasks
from zm_api import unreachable as u
from zm_api.errors import BUSY, NotFound, UnprocessableContent

from .test_delegation_unit import Conn, Db

ASHA, BOB, CAT = (str(uuid.UUID(int=n)) for n in (1, 2, 3))
T0 = datetime(2026, 12, 1, tzinfo=UTC)
WF: dict[str, Any] = {
    "org": {
        "departments": [
            {"key": "audit", "name": "Audit", "levels": [{"n": 1}]},
            {"key": "legal", "name": "Legal", "levels": [{"n": 1}, {"n": 2}]},
            {"key": "compliance", "name": "Compliance", "levels": [{"n": 1}]},
        ],
        "roles": [{"key": "store_manager", "name": "Store manager"}],
        "regions": [{"key": "west", "name": "West"}],
    }
}


def people_db(**extra: list[Any]) -> Db:
    """Asha: active, Legal L1 in the West; Bob: deactivated, Audit L1 and Store manager; Cat:
    active, Compliance L1."""
    return Db(
        {
            "left join app.memberships m": [
                (ASHA, "active", "legal", 1, "west"),
                (BOB, "deactivated", "audit", 1, None),
                (CAT, "active", "compliance", 1, None),
            ],
            "from app.role_holders": [(BOB, "store_manager")],
            **extra,
        }
    )


class Engine:
    """Open tasks (`case`: its case code, `groups`/`users`: its candidates) as the engine keeps
    them; records what it was asked and told."""

    def __init__(self, *found: dict[str, Any]) -> None:
        self.tasks = {t["id"]: t for t in found}
        self.read: list[str] = []
        self.calls: list[tuple[Any, ...]] = []
        self.local: dict[tuple[str, str], Any] = {}

    async def task_variable(self, task_id: str, name: str) -> Any:
        return self.local.get((task_id, name))

    async def set_task_local(self, task_id: str, values: dict[str, Any]) -> None:
        self.local |= {(task_id, k): v for k, v in values.items()}

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        if "assigneeIn" in query:
            return [t for t in self.tasks.values() if t.get("assignee") in query["assigneeIn"]]
        free = [t for t in self.tasks.values() if not t.get("assignee")]
        if "candidateGroups" in query:
            return [t for t in free if set(t.get("groups", ())) & set(query["candidateGroups"])]
        return free

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        self.read.append(task_id)
        t = self.tasks[task_id]
        return [{"type": "candidate", "groupId": g} for g in t.get("groups", ())] + [
            {"type": "candidate", "userId": x} for x in t.get("users", ())
        ]

    async def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.tasks:
            raise NotFound("No such task")
        return self.tasks[task_id]

    async def set_assignee(self, task_id: str, user: str | None) -> None:
        self.calls.append(("assignee", task_id, user))

    async def hand(self, task_id: str, user: str | None) -> None:  # #553: no owner here
        await self.set_assignee(task_id, user)

    async def add_candidate_group(self, task_id: str, group: str) -> None:
        self.calls.append(("add", task_id, group))

    async def delete_candidate_group(self, task_id: str, group: str) -> None:
        self.calls.append(("remove", task_id, group))


def task(id_: str, case: str, hours: int, **kw: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "case": case,
        "created": T0 + timedelta(hours=hours),
        "taskDefinitionKey": f"step_{id_}",
        "processDefinitionId": "d1",
        **kw,
    }


@pytest.fixture(autouse=True)
def cases(monkeypatch: pytest.MonkeyPatch) -> None:
    async def items(_ctx: Any, found: list[dict[str, Any]], _flow: Any) -> list[Any]:
        out = []
        for t in found:
            if t.get("case") is None:  # a step of no case of ours
                continue
            item = tasks.TaskItem(
                id=t["id"],
                name=f"Step {t['id']}",
                flow="store_launch",
                case_code=t["case"],
                stage="audit",
                created=t["created"],
                assignee=t.get("assignee"),
                form_key=None,
            )
            case = SimpleNamespace(id=uuid.uuid5(uuid.NAMESPACE_DNS, t["case"]), code=t["case"])
            out.append(
                (
                    item,
                    SimpleNamespace(**vars(case), flow="store_launch", release_version=1),
                    {"name": "Audit"},
                )
            )
        return out

    async def workflows(_conn: Any, versions: Any) -> dict[int, Any]:
        return {v: WF for v in versions}

    async def names_of(_conn: Any, ids: Any) -> dict[str, str]:
        return {str(i): {ASHA: "Asha", BOB: "Bob", CAT: "Cat"}[str(i)] for i in ids}

    monkeypatch.setattr(tasks, "_items", items)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(tasks, "names_of", names_of)


def ctx_of(db: Db, engine: Engine) -> Any:
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="pilot"))


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- what's held ---------------------------------------------------------------------------------


def test_held_groups_are_what_sync_user_mirrors_for_active_people_only() -> None:
    groups, active, gone = run(u.held(Conn(people_db())))
    assert groups == {"legal__L1", "legal__L1__r_west", "compliance__L1"}  # Bob's role isn't held
    assert groups == u.users.groups_for([("legal", 1, "west")], []) | {"compliance__L1"}
    assert (active, gone) == ({ASHA, CAT}, {BOB})


# --- by cause ------------------------------------------------------------------------------------


def world() -> Engine:
    return Engine(
        task("a1", "S-1", 3, groups=["audit__L1"]),  # Bob, its only holder, left
        task("a2", "S-2", 1, groups=["audit__L1"]),
        task("ok", "S-3", 0, groups=["legal__L1"]),  # Asha holds it
        task("asha", "S-3", 0, groups=["audit__L1"], users=[ASHA]),  # Asha is named
        task("named", "S-4", 2, users=[BOB]),  # only Bob was named
        task("held", "S-5", 4, assignee=BOB),  # Bob held it when he left
        task("role", "S-6", 5, groups=["role__store_manager"]),  # no active holder
        task("none", "S-7", 6),  # offered to nobody at all
        task("solo", None, 0, groups=["audit__L1"]),  # no case of ours
    )


def test_steps_no_one_can_take_are_grouped_by_cause_the_longest_wait_first() -> None:
    engine = world()
    found = run(u.causes(ctx_of(people_db(), engine)))
    assert [(c.key, c.label, c.sites, len(c.steps)) for c in found] == [
        ("group:audit__L1", "Audit · L1", 2, 2),
        (f"candidate:{BOB}", "Bob (not active)", 1, 1),
        (f"assignee:{BOB}", "Bob, who has left", 1, 1),
        ("group:role__store_manager", "Role: Store manager", 1, 1),
        ("none", "Nobody is named", 1, 1),
    ]
    audit = found[0]
    assert (audit.kind, audit.department, audit.level) == ("group", "audit", 1)  # Fix in People
    assert [s.task_id for s in audit.steps] == ["a2", "a1"]  # the oldest first
    assert audit.since == T0 + timedelta(hours=1)
    assert (found[3].department, found[3].level) == (None, None)
    # a step a held group reaches is never read again
    assert "ok" not in engine.read


def test_nothing_out_of_reach_is_an_empty_list() -> None:
    engine = Engine(task("ok", "S-3", 0, groups=["legal__L1"]))
    assert run(u.causes(ctx_of(people_db(), engine))) == []


# --- give ----------------------------------------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def record(_conn: Any, view: Any, key: str, task_id: str, by: Any, **kw: Any) -> None:
        rows.append({"case": view.case.code, "key": key, "task": task_id, "by": by, **kw})

    async def release_for_task(_ctx: Any, _definition: str) -> Any:
        return SimpleNamespace(workflow=WF)

    monkeypatch.setattr(reassign, "record", record)
    monkeypatch.setattr(releases, "release_for_task", release_for_task)
    return rows


def test_give_assigns_each_step_but_one_the_person_may_not_approve(
    monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]
) -> None:
    async def barred(_ctx: Any, _wf: Any, key: str, _case: Any) -> set[uuid.UUID]:
        return {uuid.UUID(CAT)} if key == "step_a1" else set()

    async def deciders(_ctx: Any, _wf: Any, key: str, _case: Any) -> Counter[uuid.UUID]:
        return Counter({uuid.UUID(CAT): 1} if key == "step_role" else {})

    monkeypatch.setattr(tasks, "_barred", barred)
    monkeypatch.setattr(tasks, "_deciders", deciders)
    engine = world()
    db = people_db(**{"select name from app.users": ["Cat"]})
    by = uuid.uuid4()
    ids = ["a1", "a2", "held", "role", "ok"]
    done = run(u.give(ctx_of(db, engine), ids, uuid.UUID(CAT), " cover ", by, "client"))
    assert done.done == ["a2", "held"]
    assert {r.task_id: r.reason for r in done.refused} == {
        "ok": u.NOT_LISTED,  # someone can take it
        "a1": "Cat filled in, helped with or corrected this, or approved an earlier step;"
        " someone else must approve",
        "role": "Cat already decided this step",
    }
    assert engine.calls == [("assignee", "a2", CAT), ("assignee", "held", CAT)]
    assert [
        (r["task"], r["kind"], r["reason"], r["to_user"], r["from_user"]) for r in recorded
    ] == [
        ("a2", "admin", "cover", uuid.UUID(CAT), None),
        ("held", "admin", "cover", uuid.UUID(CAT), uuid.UUID(BOB)),
    ]
    assert {r["by"] for r in recorded} == {by} and {r["by_kind"] for r in recorded} == {"client"}


def test_give_needs_a_reason_and_an_active_person_and_is_404_for_a_step_not_here(
    recorded: list[dict[str, Any]],
) -> None:
    ctx = ctx_of(people_db(**{"select name from app.users": ["Cat"]}), world())
    with pytest.raises(UnprocessableContent):
        run(u.give(ctx, ["a1"], uuid.UUID(CAT), "  ", uuid.uuid4(), "client"))
    with pytest.raises(UnprocessableContent):
        run(
            u.give(
                ctx_of(people_db(), world()), ["a1"], uuid.UUID(BOB), "x", uuid.uuid4(), "client"
            )
        )
    with pytest.raises(NotFound):  # another client's step doesn't exist on this engine
        run(u.give(ctx, ["elsewhere"], uuid.UUID(CAT), "x", uuid.uuid4(), "client"))
    assert recorded == []


# --- offer ---------------------------------------------------------------------------------------


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> None:
    async def active_release(_conn: Any) -> Any:
        return SimpleNamespace(workflow=WF)

    monkeypatch.setattr(releases, "active_release", active_release)


def test_offer_adds_the_team_drops_the_dead_groups_and_a_leavers_hold(
    live: None, recorded: list[dict[str, Any]]
) -> None:
    engine = world()
    by = uuid.uuid4()
    done = run(u.offer(ctx_of(people_db(), engine), ["a1", "held"], "compliance", 1, by, "owner"))
    assert done.done == ["a1", "held"] and done.refused == []
    assert engine.calls == [
        ("add", "a1", "compliance__L1"),
        ("remove", "a1", "audit__L1"),
        ("add", "held", "compliance__L1"),
        ("assignee", "held", None),
    ]
    assert [(r["task"], r["to_group"], r["from_user"], r["by_kind"]) for r in recorded] == [
        ("a1", "compliance__L1", None, "owner"),
        ("held", "compliance__L1", uuid.UUID(BOB), "owner"),
    ]


def test_a_step_offered_to_others_meanwhile_is_left_to_them(
    live: None, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 506: someone handed it on between the list and the case's lock."""
    engine = world()

    async def nobody(*_: Any) -> Counter[Any]:
        return Counter()

    monkeypatch.setattr(tasks, "_barred", nobody)
    monkeypatch.setattr(tasks, "_deciders", nobody)
    listed = u._listed

    async def then_it_moves(*args: Any) -> Any:
        found = await listed(*args)
        engine.tasks["a1"] = engine.tasks["a1"] | {"groups": ["legal__L1"]}
        return found

    monkeypatch.setattr(u, "_listed", then_it_moves)
    ctx = ctx_of(people_db(**{"select name from app.users": ["Cat"]}), engine)
    given = run(u.give(ctx, ["a1"], uuid.UUID(CAT), "cover", uuid.uuid4(), "client"))
    engine.tasks["a1"]["groups"] = ["audit__L1"]
    offered = run(u.offer(ctx, ["a1"], "compliance", 1, uuid.uuid4(), "client"))
    for done in (given, offered):
        assert done.done == [] and "changed hands" in done.refused[0].reason
    assert engine.calls == [] and recorded == []


@pytest.mark.parametrize("giving", [True, False])
def test_what_moved_before_it_got_busy_is_reported(
    live: None, recorded: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, giving: bool
) -> None:
    """Issue 747: no connection came free for the second step, and the third isn't tried."""

    async def nobody(*_: Any) -> Counter[Any]:
        return Counter()

    monkeypatch.setattr(tasks, "_barred", nobody)
    monkeypatch.setattr(tasks, "_deciders", nobody)
    handing, tried = handovers.handing, []

    def one(ctx: Any, case_id: Any, task_ids: list[str]) -> Any:
        tried.extend(task_ids)
        if len(tried) == 2:
            raise PoolTimeout("QueuePool limit of size 5")
        return handing(ctx, case_id, task_ids)

    monkeypatch.setattr(handovers, "handing", one)
    ctx, by = ctx_of(people_db(**{"select name from app.users": ["Cat"]}), world()), uuid.uuid4()
    ids = ["a1", "a2", "held"]
    if giving:
        done = run(u.give(ctx, ids, uuid.UUID(CAT), "cover", by, "client"))
    else:
        done = run(u.offer(ctx, ids, "compliance", 1, by, "client"))
    assert done.done == ["a1"] and [r["task"] for r in recorded] == ["a1"]
    assert [(r.task_id, r.reason) for r in done.refused] == [("a2", BUSY), ("held", BUSY)]
    assert tried == ["a1", "a2"]


@pytest.mark.parametrize(
    ("department", "level"), [("audit", 2), ("finance", 1), ("audit", 1)]
)  # no such level; no such department; a level nobody holds
def test_offer_only_to_a_live_level_someone_holds(
    live: None, recorded: list[dict[str, Any]], department: str, level: int
) -> None:
    with pytest.raises(UnprocessableContent):
        run(
            u.offer(ctx_of(people_db(), world()), ["a1"], department, level, uuid.uuid4(), "client")
        )
    assert recorded == []


# --- the daily event, and who may ----------------------------------------------------------------


def test_one_event_per_cause_a_day_for_the_client_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, dict[str, Any]] = {}

    async def emit(_conn: Any, kind: str, case_id: Any, dedupe: str, **kw: Any) -> bool:
        new = dedupe not in seen
        seen.setdefault(dedupe, {"kind": kind, "case": case_id, **kw})
        return new

    async def by_code(_conn: Any, codes: Any) -> dict[str, Any]:
        return {c: SimpleNamespace(id=c) for c in codes}

    monkeypatch.setattr(notifications, "emit", emit)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    ctx = ctx_of(people_db(), world())
    assert run(u.announce(ctx)) == Counter({u.KIND: 5})
    assert run(u.announce(ctx)) == Counter()  # the same day: nothing new
    day = datetime.now(UTC).date().isoformat()
    audit = seen[f"{u.KIND}:group:audit__L1:{day}"]
    assert audit["case"] == "S-2"  # its longest-waiting step's case
    assert audit["payload"] == {"label": "Audit · L1", "steps": 2, "sites": 2}


def test_the_routes_are_the_client_admins() -> None:
    paths = {r.path for r in attention.routes.routes}  # type: ignore[attr-defined]
    for path in ("unreachable", "unreachable/give", "unreachable/offer"):
        assert f"/app/admin/attention/{path}" in paths
    assert people.client_admin in [d.dependency for d in attention.routes.dependencies]


@pytest.mark.parametrize(
    ("group", "words"),
    [
        ("audit__L1", "Audit · L1"),
        ("legal__L2__r_west", "Legal · L2 · West"),
        ("role__store_manager", "Role: Store manager"),
        ("retired__L3", "retired · L3"),  # a department the release no longer has
        ("operaton-admin", "operaton-admin"),
    ],
)
def test_a_group_in_words(group: str, words: str) -> None:
    assert u.escalate.group_label(WF, group) == words

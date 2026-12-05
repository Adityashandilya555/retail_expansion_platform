"""#56: which cases a user sees, by their level's scope."""

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import scope


def org(**scopes: dict[int, str]) -> dict[str, Any]:
    return {
        "org": {
            "departments": [
                {
                    "key": d,
                    "name": d,
                    "levels": [
                        {"n": n, "name": f"L{n}", **({"scope": sc} if sc else {})}
                        for n, sc in lv.items()
                    ],
                }
                for d, lv in scopes.items()
            ]
        }
    }


@pytest.mark.parametrize(
    ("levels", "admin", "want"),
    [
        ({"legal": 1}, False, "own"),
        ({"legal": 2}, False, "department"),
        ({"bd": 1}, False, "all"),  # a level with no scope set: all
        ({"legal": 1, "bd": 1}, False, "all"),  # the widest of their levels
        ({"legal": 1}, True, "all"),  # a client admin sees every case
        ({}, False, "own"),  # no membership, once any level restricts
    ],
)
def test_scope_of(levels: dict[str, int], admin: bool, want: str) -> None:
    wf = org(legal={1: "own", 2: "department"}, bd={1: None})
    assert scope.scope_of(wf, levels, admin) == want


def test_a_release_that_restricts_nothing_keeps_v1() -> None:
    wf = org(legal={1: None, 2: "all"})
    assert scope.scope_of(wf, {}, False) == "all"
    assert scope.scope_of(None, {"legal": 1}, False) == "all"  # nothing published


class S:
    def __init__(self, department: str, state: str) -> None:
        self.department, self.state = department, state


def test_admits() -> None:
    reached = scope.reached([S("bd", "done"), S("legal", "open"), S("design", "queued")])
    assert reached == {"bd", "legal"}
    # `own` never admits the department's reach, even when it was computed
    own = scope.Viewer("own", frozenset({"legal"}), frozenset({"MX-0001"}), frozenset({"MX-0002"}))
    assert own.admits("MX-0001") and not own.admits("MX-0002")
    dept = scope.Viewer("department", frozenset({"legal"}), frozenset(), frozenset({"MX-0002"}))
    assert dept.admits("MX-0002") and not dept.admits("MX-0003")
    assert scope.Viewer("all").admits("MX-0009")


def test_a_level_the_ladder_lost_is_own_not_all() -> None:
    wf = org(legal={1: "own"})  # Legal shrank to one level; someone is still at L2
    assert scope.scope_of(wf, {"legal": 2}, False) == "own"
    assert scope.level_scopes(wf, {"legal": 2}) == {"legal": "own"}


def test_department_reach_only_where_the_level_has_it() -> None:
    """Legal L1 (`own`) and Ops L2 (`department`): department-wide in Ops, not in Legal."""
    wf = org(legal={1: "own", 2: "department"}, ops={1: "own", 2: "department"})
    levels = {"legal": 1, "ops": 2}
    assert scope.scope_of(wf, levels, False) == "department"
    wide = {d for d, sc in scope.level_scopes(wf, levels).items() if sc != "own"}
    assert wide == {"ops"}


def test_a_submitted_step_counts_as_reached() -> None:
    """A stage a close forced back to `queued` still reached its department if a step there
    was submitted."""
    assert scope.reached([S("legal", "queued")], {"legal"}) == {"legal"}


class FakeConn:
    """Answers `scope.viewer`'s queries and keeps their text."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def execute(self, sql: Any, params: Any = None) -> Any:
        text = str(sql)
        self.sql.append(text)
        if "is_client_admin" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: False)
        return []


def test_own_counts_committed_submissions_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """#194: `own` is the cases a user started, committed a step in, or has an open task in. A
    pending, completed or failed submission is not a step that took, the rule `cases._reached`
    uses for a department's reach: one rule."""
    import asyncio
    import uuid

    from zm_api import releases

    conn = FakeConn()
    wf = org(legal={1: "own"})
    release = SimpleNamespace(workflow=wf)

    async def active(_: Any) -> Any:
        return release

    monkeypatch.setattr(releases, "active_release", active)
    who = asyncio.run(scope.viewer(conn, uuid.uuid4(), {"legal": 1}, {"MX-0001"}))  # type: ignore[arg-type]
    assert who.scope == "own" and who.own == {"MX-0001"}
    [own_query] = [q for q in conn.sql if "app.submissions" in q]
    assert "s.status = 'committed'" in own_query
    assert "failed" not in own_query


def test_team_list_of_a_lead_with_mixed_levels() -> None:
    """A lead (L2) in Legal who is L1 in Ops: the team list covers every Legal level group, and
    none of Ops, where they only do their own tasks."""
    from uuid import uuid4

    from zm_api import tasks

    wf = org(legal={1: "own", 2: "department"}, ops={1: "own", 2: "department"})
    wf["org"]["departments"][0]["levels"].append({"n": 3, "name": "L3", "scope": "all"})
    me = tasks.Person(uuid4(), {"legal": 2, "ops": 1})
    assert tasks.team_groups(wf, me) == {"legal__L1", "legal__L2", "legal__L3"}
    assert scope.scope_of(wf, me.levels, False) == "department"
    assert {d for d, sc in scope.level_scopes(wf, me.levels).items() if sc != "own"} == {"legal"}


def test_renaming_levels_in_place_keeps_scopes() -> None:
    """Renaming a ladder's levels (same numbers) changes no one's scope: scopes follow `n`, not
    the name. (Inserting a level below is #225's job, not tested here.)"""
    wf = org(legal={1: "own", 2: "department", 3: "all"})
    renamed = copy.deepcopy(wf)
    for lv, name in zip(
        renamed["org"]["departments"][0]["levels"], ("Trainee", "Lead", "Head"), strict=True
    ):
        lv["name"] = name
    for levels in ({"legal": 1}, {"legal": 2}, {"legal": 3}):
        assert scope.scope_of(renamed, levels, False) == scope.scope_of(wf, levels, False)
        assert scope.level_scopes(renamed, levels) == scope.level_scopes(wf, levels)
    assert scope.level_scopes(renamed, {"legal": 2}) == {"legal": "department"}

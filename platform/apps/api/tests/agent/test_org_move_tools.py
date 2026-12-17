# ruff: noqa: F811 (the tests take the imported `held` fixture)
"""#332: the agent writes org moves (`renumber_levels`, `move_department`), and refuses to drop a
department or level people are in unless a move takes them (`remove_department`, `set_levels`).
The vault's draft and log are held in memory (`held`); people per department are `db.people`."""

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import releases
from zm_api.agent import tools
from zm_schema import validate

from ..test_publish_unit import matrix_retail
from .test_tools import Doc, call, dept, held, refused, sent  # noqa: F401 (held: the fixture)

SWAP = [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]
LEGAL_SWAP = {"department": "legal", "mapping": SWAP}


def place(department: str, level: int | None = None) -> Doc:
    return {"department": department, **({} if level is None else {"level": level})}


def live(monkeypatch: pytest.MonkeyPatch, workflow: Doc | None = None) -> None:
    """The live release is Matrix Retail as published (or `workflow`)."""
    row = SimpleNamespace(workflow=workflow or matrix_retail(), version=1)

    async def active(_conn: Any) -> Any:
        return row

    monkeypatch.setattr(releases, "active_release", active)


def compliance(state: SimpleNamespace) -> None:
    """A department to move people into: Compliance, three levels."""
    args = {"key": "compliance", "name": "Compliance", "levels": ["Analyst", "Lead", "Head"]}
    assert call(state, "add_department", sent("add_department", args))["ok"]


# --- renumber_levels ------------------------------------------------------------------------------


def test_renumber_writes_one_move_per_renumbered_level_and_back_again_none(
    held: SimpleNamespace,
) -> None:
    assert call(held, "renumber_levels", sent("renumber_levels", LEGAL_SWAP))["ok"]
    assert held.doc["org"]["moves"] == [
        {"from": place("legal", 1), "to": place("legal", 2)},
        {"from": place("legal", 2), "to": place("legal", 1)},
    ]
    assert validate(held.doc) == []
    # swapped back: the people stay where they are, so no move is left
    assert call(held, "renumber_levels", sent("renumber_levels", LEGAL_SWAP))["ok"]
    assert held.doc["org"]["moves"] == []


def test_a_second_renumber_follows_the_first_from_the_live_numbers(held: SimpleNamespace) -> None:
    """Live L1 → L2 → L3: one move from the live number to the last one."""
    ladder = [{"name": n, "scope": None} for n in ("Legal Executive", "Legal Head", "Legal VP")]
    assert call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": ladder}))[
        "ok"
    ]
    up = [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]
    assert call(
        held, "renumber_levels", sent("renumber_levels", {"department": "legal", "mapping": up})
    )["ok"]
    again = [{"from_n": 2, "to_n": 3}, {"from_n": 3, "to_n": 2}]
    assert call(
        held, "renumber_levels", sent("renumber_levels", {"department": "legal", "mapping": again})
    )["ok"]
    moves = {
        (m["from"]["level"], m["to"]["level"])
        for m in held.doc["org"]["moves"]
        if m["from"]["department"] == "legal"
    }
    # live L1 went to 2 then 3; live L2 went to 1; live L3 (new in the draft) went to 2
    assert moves == {(1, 3), (2, 1), (3, 2)}
    assert validate(held.doc) == []


def test_renumber_refuses_a_department_another_moves_into_level_for_level(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    held.ctx.db.people = {"pe": [1, 2]}
    whole = {"from": "pe", "to": "project", "levels": None}
    assert call(held, "move_department", sent("move_department", whole))["ok"]
    swap = {"department": "project", "mapping": LEGAL_SWAP["mapping"]}
    said = refused(held, "renumber_levels", swap)
    assert "give the levels with move_department first" in said


# --- move_department ------------------------------------------------------------------------------


def test_move_department_merges_every_level_and_counts_the_people(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    held.ctx.db.people = {"pe": [1, 1, 1, 2]}
    whole = {"from": "pe", "to": "project", "levels": None}
    result = call(held, "move_department", sent("move_department", whole))
    assert result["ok"], result
    assert "4 people move when the owner publishes (3 at L1, 1 at L2)" in result["summary"]
    assert result["summary"].startswith("People of pe move to project")
    assert held.doc["org"]["moves"] == [{"from": place("pe"), "to": place("project")}]
    assert [c["tool"] for c in held.log] == ["move_department"]


def test_move_department_with_levels_splits_and_replaces_an_earlier_move(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    compliance(held)
    held.ctx.db.people = {"legal": [1, 2]}
    split = {
        "from": "legal",
        "to": "compliance",
        "levels": [{"from_n": 2, "to_n": 3}],
    }
    assert call(held, "move_department", sent("move_department", split))["ok"]
    assert held.doc["org"]["moves"] == [{"from": place("legal", 2), "to": place("compliance", 3)}]
    again = {**split, "levels": [{"from_n": 1, "to_n": 1}, {"from_n": 2, "to_n": 2}]}
    assert call(held, "move_department", sent("move_department", again))["ok"]
    assert held.doc["org"]["moves"] == [
        {"from": place("legal", 1), "to": place("compliance", 1)},
        {"from": place("legal", 2), "to": place("compliance", 2)},
    ]
    assert validate(held.doc) == []


@pytest.mark.parametrize(
    ("args", "said"),
    [
        ({"from": "pe", "to": "ops", "levels": None}, "No department 'ops'"),
        ({"from": "pe", "to": "pe", "levels": None}, "Nothing moves"),
        ({"from": "pe", "to": "management", "levels": None}, "management has no level 2"),
        (
            {"from": "pe", "to": "project", "levels": [{"from_n": 1, "to_n": 9}]},
            "project has no level 9",
        ),
        (
            {"from": "pe", "to": "project", "levels": [{"from_n": 7, "to_n": 1}]},
            "'pe' has no level 7",
        ),
        ({"from": "ghost", "to": "project", "levels": None}, "Nobody is in 'ghost'"),
    ],
)
def test_move_department_refusals(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, args: Doc, said: str
) -> None:
    live(monkeypatch)
    held.ctx.db.people = {"pe": [1]}
    assert said in refused(held, "move_department", args)


def test_a_department_only_older_data_holds_can_still_be_moved(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """People left in a department an earlier release dropped (no live release has it)."""
    live(monkeypatch)
    held.ctx.db.people = {"audit": [1, 2]}
    args = {"from": "audit", "to": "legal", "levels": None}
    result = call(held, "move_department", sent("move_department", args))
    assert result["ok"] and "2 people move" in result["summary"], result


# --- remove_department and set_levels refuse while people would be left behind -----------------


def test_remove_department_is_refused_with_the_people_per_level_until_a_move_takes_them(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    held.doc["org"]["departments"].append(
        {
            "key": "audit",
            "name": "Audit",
            "levels": [{"n": 1, "name": "Auditor"}, {"n": 2, "name": "Head"}],
        }
    )
    held.ctx.db.people = {"audit": [1, 1, 1, 2]}
    said = refused(held, "remove_department", {"key": "audit"})
    assert "Department 'audit' still has 4 people (3 at L1, 1 at L2)" in said
    assert "move_department" in said and "renumber_levels" in said
    # a move for L1 only still leaves L2's person behind
    part = {"from": "audit", "to": "legal", "levels": [{"from_n": 1, "to_n": 1}]}
    assert call(held, "move_department", sent("move_department", part))["ok"]
    assert "still has 1 people (1 at L2)" in refused(held, "remove_department", {"key": "audit"})
    whole = {"from": "audit", "to": "legal", "levels": None}
    assert call(held, "move_department", sent("move_department", whole))["ok"]
    result = call(held, "remove_department", sent("remove_department", {"key": "audit"}))
    assert result["ok"], result
    assert "Its 4 people move as the org moves say" in result["summary"]
    assert "audit" not in [d["key"] for d in held.doc["org"]["departments"]]
    assert held.doc["org"]["moves"] == [{"from": place("audit"), "to": place("legal")}]
    assert validate(held.doc) == []


def test_remove_department_nobody_is_in_needs_no_move(held: SimpleNamespace) -> None:
    held.doc["org"]["departments"].append(
        {"key": "ops", "name": "Operations", "levels": [{"n": 1, "name": "Ops Executive"}]}
    )
    held.ctx.db.people = {"legal": [1]}
    assert call(held, "remove_department", sent("remove_department", {"key": "ops"}))["ok"]


def test_set_levels_with_fewer_levels_is_refused_while_people_hold_one_that_goes(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    compliance(held)
    held.ctx.db.people = {"compliance": [1, 3, 3]}
    ladder = [{"name": "Analyst", "scope": None}, {"name": "Lead", "scope": None}]
    two = {"department": "compliance", "levels": ladder}
    said = refused(held, "set_levels", two)
    assert "compliance L3 still have people (2 at L3)" in said
    assert "renumber_levels or move_department" in said
    # moving L3's people to L2 first lets the ladder shrink
    down = {"from": "compliance", "to": "compliance", "levels": [{"from_n": 3, "to_n": 2}]}
    assert call(held, "move_department", sent("move_department", down))["ok"]
    assert call(held, "set_levels", sent("set_levels", two))["ok"]
    assert [lv["n"] for lv in dept(held.doc, "compliance")["levels"]] == [1, 2]


def test_set_levels_that_keeps_every_level_reads_no_people(held: SimpleNamespace) -> None:
    held.ctx.db.people = {"legal": [1, 2]}
    same = {
        "department": "legal",
        "levels": [{"name": lv["name"], "scope": None} for lv in dept(held.doc, "legal")["levels"]],
    }
    same["levels"][0]["name"] = "Legal Associate"
    assert call(held, "set_levels", sent("set_levels", same))["ok"]


def test_the_overview_lists_the_org_moves(held: SimpleNamespace) -> None:
    assert call(held, "renumber_levels", sent("renumber_levels", LEGAL_SWAP))["ok"]
    data = call(held, "get_overview", {})["data"]
    assert data["org_moves"] == held.doc["org"]["moves"]


def test_move_department_is_listed_not_strict_and_names_from_to_levels() -> None:
    by_name = {d["name"]: d for d in tools.definitions()}
    d = by_name["move_department"]
    assert d["strict"] is False and not tools.TOOLS["move_department"].strict
    assert set(d["input_schema"]["properties"]) == {"from", "to", "levels", "draft_sha256"}


def test_move_department_patch_is_pure() -> None:
    doc = matrix_retail()
    before = copy.deepcopy(doc)
    a = tools.DepartmentMove.model_validate(
        {"from": "pe", "to": "project", "levels": None, "draft_sha256": "x"}
    )
    patch = tools.move_department(doc, a)
    assert doc == before
    assert patch == [
        {
            "op": "add",
            "path": "/org/moves",
            "value": [{"from": place("pe"), "to": place("project")}],
        }
    ]

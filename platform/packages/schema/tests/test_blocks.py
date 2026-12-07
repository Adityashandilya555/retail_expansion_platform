"""Decision blocks and parallel lanes in a stage (#215)."""

import copy
from typing import Any

import pytest

from zm_schema import validate
from zm_schema.versioning import upgrade

BD = {"department": "bd", "level": 1}
BIG = {"field": "monthly_rent", "op": "gt", "value": 100}


def step(task_id: str, **more: Any) -> dict[str, Any]:
    return {"id": task_id, "name": task_id.title(), "performer": BD, **more}


def with_items(minimal: dict[str, Any], *items: dict[str, Any]) -> dict[str, Any]:
    """minimal with `bd_qualify` (which fills monthly_rent), then `items`."""
    doc = copy.deepcopy(minimal)
    stage = doc["flows"][0]["stages"][0]
    stage["tasks"] = [stage["tasks"][0], *items]
    return doc


def decision(mode: str = "first", **more: Any) -> dict[str, Any]:
    return {
        "key": "spend",
        "name": "Spend",
        "mode": mode,
        "branches": [{"label": "Big", "when": BIG, "steps": [step("cfo_review")]}],
        **more,
    }


AT = "flows[0].stages[0].tasks"


@pytest.mark.parametrize("mode", ["first", "all"])
def test_a_decision_after_the_field_it_reads_is_valid(minimal: dict[str, Any], mode: str) -> None:
    assert validate(with_items(minimal, decision(mode, otherwise=[step("note")]))) == []


def test_a_branch_rule_reads_only_what_came_before(minimal: dict[str, Any]) -> None:
    doc = with_items(minimal, decision())
    doc["flows"][0]["stages"][0]["tasks"].reverse()  # the decision first, before bd_qualify
    errors = validate(doc)
    assert [e.path for e in errors] == [f"{AT}[0].branches[0].when.field"]


def test_after_a_decision_only_what_every_way_filled_counts(minimal: dict[str, Any]) -> None:
    filler = step("rent", form="qualify")
    doc = with_items(minimal, decision(), step("after", show=["monthly_rent"]))
    doc["flows"][0]["stages"][0]["tasks"][0].pop("form")  # only the branch fills it now
    doc["flows"][0]["stages"][0]["tasks"][1]["branches"][0]["steps"] = [filler]
    doc["flows"][0]["stages"][0]["tasks"][1]["branches"][0]["when"] = {
        "field": "site_name",
        "op": "is_set",
    }
    paths = [e.path for e in validate(doc)]
    assert paths == [f"{AT}[2].show[0]"]


def test_lanes_may_branch_and_approve(minimal: dict[str, Any]) -> None:
    approval = {"chain": [{"approver": BD}], "allow_self": True}
    lanes = {
        "key": "both",
        "lanes": [
            [step("draft"), step("legal_ok", approval=approval)],
            [
                step("setup"),
                step("check", outcomes=[{"id": "redo", "label": "Redo", "to": "setup"}]),
            ],
        ],
    }
    assert validate(with_items(minimal, lanes)) == []


def test_a_jump_into_another_lane_or_branch_is_refused(minimal: dict[str, Any]) -> None:
    into_lane = {
        "key": "both",
        "lanes": [
            [step("a", outcomes=[{"id": "x", "label": "X", "to": "b"}])],
            [step("b")],
        ],
    }
    errors = validate(with_items(minimal, into_lane))
    assert [e.path for e in errors] == [f"{AT}[1].lanes[0][0].outcomes[0].to"]
    into_branch = step("jump", outcomes=[{"id": "x", "label": "X", "to": "cfo_review"}])
    errors = validate(with_items(minimal, into_branch, decision()))
    assert [e.path for e in errors] == [f"{AT}[1].outcomes[0].to"]
    assert "another lane or branch" in errors[0].message


def test_a_branch_may_loop_back_out_of_itself(minimal: dict[str, Any]) -> None:
    d = decision()
    d["branches"][0]["steps"] = [
        step("cfo_review", outcomes=[{"id": "redo", "label": "Redo", "to": "bd_qualify"}])
    ]
    assert validate(with_items(minimal, d)) == []
    d["mode"] = "all"  # a branch of `all` runs beside the others: leaving it is a lane's exit
    errors = validate(with_items(minimal, d))
    assert [e.path for e in errors] == [f"{AT}[1].branches[0].steps[0].outcomes[0].to"]


def test_a_block_key_is_not_a_step_id(minimal: dict[str, Any]) -> None:
    d = decision()
    d["key"] = "bd_qualify"
    errors = validate(with_items(minimal, d))
    assert [e.path for e in errors] == [f"{AT}[1].key"]


STOP = [{"id": "ok", "label": "OK"}, {"id": "stop", "label": "Stop", "to": "@end"}]


def test_end_inside_a_lane_is_refused(minimal: dict[str, Any]) -> None:
    lanes = {"key": "both", "lanes": [[step("x", outcomes=STOP)], [step("y")]]}
    errors = validate(with_items(minimal, lanes))
    assert [e.path for e in errors] == [f"{AT}[1].lanes[0][0].outcomes[1].to"]
    assert "can't end the stage" in errors[0].message
    assert "wait forever" in errors[0].message


def test_end_inside_a_lane_is_refused_in_a_nested_decision(minimal: dict[str, Any]) -> None:
    inner = decision()
    inner["branches"][0]["steps"] = [step("cfo_review", outcomes=STOP)]
    lanes = {"key": "both", "lanes": [[inner], [step("y")]]}
    errors = validate(with_items(minimal, lanes))
    assert [e.path for e in errors] == [f"{AT}[1].lanes[0][0].branches[0].steps[0].outcomes[1].to"]


def test_end_inside_a_branch_of_an_all_decision_is_refused(minimal: dict[str, Any]) -> None:
    d = decision("all")
    d["branches"][0]["steps"] = [step("cfo_review", outcomes=STOP)]
    errors = validate(with_items(minimal, d))
    assert [e.path for e in errors] == [f"{AT}[1].branches[0].steps[0].outcomes[1].to"]
    d["otherwise"] = [step("note", outcomes=STOP)]
    errors = validate(with_items(minimal, d))
    assert len(errors) == 2


def test_end_in_the_sequence_or_a_first_branch_is_valid(minimal: dict[str, Any]) -> None:
    d = decision()  # `first`: one way only, so ending there leaves nothing waiting
    d["branches"][0]["steps"] = [step("cfo_review", outcomes=STOP)]
    assert validate(with_items(minimal, step("x", outcomes=STOP), d)) == []


@pytest.mark.parametrize(
    "key",
    ["done", "start", "a_gw", "x_skip", "q_gw", "b__split", "b__join", "c__appr_1", "d__lane"],
)
def test_a_block_key_the_compiler_uses_for_its_nodes_is_refused(
    minimal: dict[str, Any], key: str
) -> None:
    d = decision()
    d["key"] = key
    errors = validate(with_items(minimal, step("a"), step("x"), d))
    assert [e.path for e in errors] == [f"{AT}[3].key"]
    assert "reserved" in errors[0].message
    lanes = {"key": key, "lanes": [[step("p")], [step("q")]]}
    assert [e.path for e in validate(with_items(minimal, lanes))] == [f"{AT}[1].key"]


def test_a_block_key_equal_to_a_tasks_gateway_id_is_refused(minimal: dict[str, Any]) -> None:
    d = decision()
    d["key"] = "bd_qualify_skip"
    errors = validate(with_items(minimal, d))
    assert [e.path for e in errors] == [f"{AT}[1].key"]
    d["key"] = "bd_qualify_gate"
    assert validate(with_items(minimal, d)) == []


def test_a_parallel_group_becomes_lanes() -> None:
    doc = {
        "schema_version": 3,
        "flows": [
            {"stages": [{"tasks": [step("one"), {"parallel": [step("two"), step("three")]}]}]}
        ],
    }
    tasks = upgrade(doc)["flows"][0]["stages"][0]["tasks"]
    assert tasks[1] == {"key": "two_lanes", "lanes": [[step("two")], [step("three")]]}


def test_a_start_case_step_in_a_lane_reads_only_what_came_before_its_block(
    two_flows: dict[str, Any],
) -> None:
    """#215 with #223: a start-case step may sit in a lane; its map reads what is filled before
    the block (not a field the other lane fills), and a block key can't take its wait's name."""
    step = {
        "id": "open_closure",
        "name": "Open a closure",
        "start_case": {"flow": "store_closure", "map": {"site_name": "site_name"}, "wait": True},
    }
    stage = two_flows["flows"][0]["stages"][0]
    stage["tasks"] = [{"key": "side", "lanes": [[step], [stage["tasks"][0]]]}]
    assert validate(two_flows) == []
    late = copy.deepcopy(two_flows)
    late["flows"][0]["stages"][0]["tasks"][0]["lanes"][0][0]["start_case"]["map"] = {
        "site_name": "monthly_rent"
    }
    assert [e.path for e in validate(late)] == [
        "flows[0].stages[0].tasks[0].lanes[0][0].start_case.map.site_name"
    ]
    clash = copy.deepcopy(two_flows)
    clash["flows"][0]["stages"][0]["tasks"][0]["key"] = "open_closure_wait"
    assert [e.path for e in validate(clash)] == ["flows[0].stages[0].tasks[0].key"]

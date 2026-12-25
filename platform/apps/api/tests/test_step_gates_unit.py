"""Issue 548: what a move needs to know of a stage whose steps wait."""

from types import SimpleNamespace
from typing import Any

from zm_api import migration, step_gates


def stage(**b2: Any) -> dict[str, Any]:
    who = {"department": "legal", "level": 1}
    first = [{"id": k, "name": k, "performer": who} for k in ("b1", "b1x")]
    second = [{"id": "b2", "name": "b2", "performer": who} | b2]
    lanes = [{"key": "both", "lanes": [first, second]}]
    return {"key": "b", "name": "B", "department": "legal", "tasks": lanes}


WAITS = {"after": [{"stage": "b", "step": "b1"}], "if_not_met": "skip"}


def test_a_lane_a_waiting_step_reads_has_ended_once_nothing_is_open_in_it() -> None:
    over = ["zm_over_both_0"]
    assert step_gates.ended_lanes(stage(**WAITS), {"b2__after", "both__join"}) == over
    for open_at in ("b1", "b1x", "b1x__appr_legal_L2"):
        found = step_gates.ended_lanes(stage(**WAITS), {"b2__after", open_at})
        assert found == [], open_at
    assert step_gates.ended_lanes(stage(), {"both__join"}) == []  # nobody reads it


def test_only_a_stage_the_move_changes_has_new_step_gates() -> None:
    def release(b: dict[str, Any]) -> Any:
        return SimpleNamespace(workflow={"flows": [{"key": "f", "stages": [b]}]})

    plain, waits = release(stage()), release(stage(**WAITS))
    [(key, [step])] = migration.new_step_gates(plain, waits, "f").items()
    assert (key, step["id"]) == ("b", "b2")
    assert migration.new_step_gates(waits, waits, "f") == {}
    assert migration.new_step_gates(waits, plain, "f") == {}

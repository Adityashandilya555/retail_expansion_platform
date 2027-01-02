"""Issue 775: whom the case page offers to go on without a late step, and what it is told of.
The press itself is `test_go_on_integration`."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from zm_api import go_on, tasks

MAIN, GATE = "main-1", "cost__go_on:1"
HEAD = {"department": "legal", "level": 2}


def workflow(**more: Any) -> dict[str, Any]:
    def step(key: str, **own: Any) -> dict[str, Any]:
        return {
            "id": key,
            "name": key.upper(),
            "performer": {"department": "fin", "level": 1},
        } | own

    lanes = [[step("a1")], [step("cost", go_on_without=[HEAD, {"role": "ceo"}], **more)]]
    return {
        "org": {
            "departments": [{"key": "legal", "name": "Legal"}, {"key": "fin", "name": "Finance"}],
            "roles": [{"key": "cfo", "name": "CFO"}],
        },
        "flows": [
            {
                "key": "site",
                "stages": [
                    {"key": "s", "department": "legal", "tasks": [{"key": "p", "lanes": lanes}]}
                ],
            }
        ],
    }


CASE = tasks.Case(
    id=uuid.uuid4(),
    code="S-1",
    flow="site",
    release_version=1,
    process_instance_id=MAIN,
    created_at=datetime(2027, 1, 3, tzinfo=UTC),
)


@pytest.mark.parametrize(
    ("open_steps", "running", "went", "levels", "roles", "offers"),
    [
        (["a1", "cost"], {"s"}, None, {"legal": 2}, [], True),
        (["cost"], {"s"}, None, {"legal": 3}, [], True),  # a level admits those above it
        (["cost"], {"s"}, None, {}, ["ceo"], True),
        (["cost__appr_fin_L2"], {"s"}, None, {"legal": 2}, [], True),  # its approval is late
        # the engine's answer was lost and nothing recorded: pressed again, it is
        (["cost"], set(), "cost__go_on:0", {"legal": 2}, [], True),
        (["cost"], {"s"}, None, {"legal": 1, "fin": 5}, [], False),
        (["a1"], {"s"}, None, {"legal": 2}, [], False),  # done in time
        (["cost"], set(), None, {"legal": 2}, [], False),  # its stage is over
        (["cost"], {"s"}, GATE, {"legal": 2}, [], False),  # gone on without already
    ],
)
def test_who_is_offered_it_and_when(
    open_steps: list[str],
    running: set[str],
    went: str | None,
    levels: dict[str, int],
    roles: list[str],
    offers: bool,
) -> None:
    wf = workflow()
    assert go_on.flags(wf["flows"][0]) == ["zm_went_on_cost"]
    held = {"zm_went_on_cost": went}
    found = go_on.offered(wf, CASE, open_steps, running, held, {GATE}, levels, roles)
    assert found == ([go_on.Offer("cost", "COST", "Finance")] if offers else [])


def test_a_role_is_named_as_the_team() -> None:
    wf = workflow(performer={"role": "cfo"})
    [found] = go_on.offered(wf, CASE, ["cost"], {"s"}, {}, set(), {"legal": 2}, [])
    assert found.team == "CFO"
    # the activity too, where the approval of the step was late
    assert go_on.team_of(wf, "site", "cost__appr_fin_L2") == "CFO"

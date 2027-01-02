"""Issue 644: the report's names; its counting is in test_overwritten_integration.py."""

import copy

from zm_api.overwritten import called

from .test_ui import matrix_retail


def test_a_step_is_named_by_its_own_flow() -> None:
    """The first flow has a decision keyed as the second one's step."""
    doc = matrix_retail()
    [flow] = doc["flows"]
    other = copy.deepcopy(flow) | {"key": "upkeep"}
    first = other["stages"][0]["tasks"][0]
    stage = flow["stages"][0]
    stage["tasks"] = [
        {"key": "review", "name": "Which way", "branches": [], "otherwise": stage["tasks"]}
    ]
    first |= {"id": "review", "name": "Yearly review"}
    doc["flows"].append(other)
    assert called(doc, "upkeep", "review") == "Yearly review"
    assert called(doc, "store_launch", "review") == "Which way"
    assert called(doc, "upkeep", "start") == "Start form"
    assert called(doc, "gone", "old_step") == "old_step"  # a flow it no longer has

"""Moving a patch from the workflow it was made for onto another one."""

import copy

import pytest

from zm_api.rebase import Moved, rebased

BASE = {
    "fields": {"city": {"type": "text", "label": "City"}},
    "flows": [
        {
            "key": "launch",
            "stages": [
                {"key": "legal", "tasks": [{"id": "a", "name": "A"}]},
                {"key": "fit", "tasks": []},
            ],
        },
        {"key": "audit", "stages": []},
    ],
}
RENAME = [{"op": "replace", "path": "/flows/0/stages/0/tasks/0/name", "value": "AA"}]
ADD = [
    {"op": "add", "path": "/flows/0/stages/-", "value": {"key": "env", "tasks": []}},
    {"op": "add", "path": "/flows/0/stages/2/tasks/-", "value": {"id": "v", "name": "Visit"}},
]


def onto(change) -> dict:
    doc = copy.deepcopy(BASE)
    change(doc)
    return doc


def test_edits_elsewhere_are_kept_the_same_flow_included() -> None:
    def theirs(d: dict) -> None:
        d["flows"][0]["stages"][1]["tasks"].append({"id": "b"})
        d["fields"]["state"] = {"type": "text"}
        d["flows"][0]["name"] = "Site launch"

    after = rebased(RENAME, BASE, onto(theirs))
    assert after["flows"][0]["stages"][0]["tasks"][0]["name"] == "AA"
    assert after["flows"][0]["stages"][1]["tasks"] == [{"id": "b"}] and "state" in after["fields"]


@pytest.mark.parametrize(
    "theirs",
    [
        lambda d: d["flows"][0]["stages"][0]["tasks"][0].update(name="Z"),  # the same value
        lambda d: d["flows"][0]["stages"][0]["tasks"].insert(0, {"id": "new"}),  # position 0 moved
        lambda d: d["flows"].reverse(),  # another flow is first now
        lambda d: d["flows"][0]["stages"].pop(0),  # the stage is gone
    ],
)
def test_a_change_in_the_same_place_is_refused(theirs) -> None:
    with pytest.raises(Moved):
        rebased(RENAME, BASE, onto(theirs))


def test_a_stage_drawn_in_two_edits_lands_whole_and_the_patch_is_left_alone() -> None:
    before = copy.deepcopy(ADD)
    for doc in (BASE, onto(lambda d: d["flows"][1]["stages"].append({"key": "x"}))):
        after = rebased(ADD, BASE, doc)
        assert after["flows"][0]["stages"][2]["tasks"] == [{"id": "v", "name": "Visit"}]
        assert before == ADD  # the same patch is applied again later
    with pytest.raises(Moved):  # their own new stage took position 2
        rebased(ADD, BASE, onto(lambda d: d["flows"][0]["stages"].append({"key": "x"})))


def test_a_key_both_added_is_refused_unless_it_is_the_same() -> None:
    state = [{"op": "add", "path": "/fields/state", "value": {"type": "text"}}]
    with pytest.raises(Moved):
        rebased(state, BASE, onto(lambda d: d["fields"].update(state={"type": "number"})))
    assert rebased(state, BASE, BASE)["fields"]["state"] == {"type": "text"}
    assert "state" not in BASE["fields"]

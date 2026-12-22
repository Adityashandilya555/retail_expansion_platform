"""Who may move a case to Junk and who may delete it for good (issue 556): what the settings may
say."""

import copy
from typing import Any

import pytest

from zm_schema import validate

from .test_uniques import DRAFT

HEADS = [{"department": "bd", "level": 2, "or_above": True}]


def problems(**controls: Any) -> list[tuple[str, str]]:
    doc = copy.deepcopy(DRAFT)
    doc["flows"][0]["controls"] = controls
    return [(i.path, i.message) for i in validate(doc) if "controls" in i.path]


def test_the_defaults_and_every_setting_are_valid() -> None:
    assert problems(junk={}) == []
    assert problems(junk={"who": HEADS, "admins": False}, delete={"who": HEADS}) == []
    assert problems(delete={"who": HEADS, "second_person": True}) == []
    assert problems(delete={"who": HEADS, "after_days": 30}) == []


@pytest.mark.parametrize(
    ("controls", "path", "said"),
    [
        ({"junk": {"admins": False}}, "junk.who", "name who may move"),
        ({"delete": {}}, "delete.who", "required"),
        ({"delete": {"who": []}}, "delete.who", "at least 1"),
        ({"delete": {"after_days": 30}}, "delete.who", "required"),
        ({"delete": {"who": [{"role": "ghost"}]}}, "delete.who[0]", "ghost"),
        ({"delete": {"who": HEADS, "admins": True}}, "delete.admins", "Extra"),
        (
            {"delete": {"who": HEADS, "after_days": 30, "second_person": True}},
            "delete.after_days",
            "second person",
        ),
    ],
)
def test_what_is_refused(controls: dict[str, Any], path: str, said: str) -> None:
    [(at, message)] = problems(**controls)
    assert at.startswith(f"flows[0].controls.{path}") and said.lower() in message.lower()


def test_whoever_started_the_case_cant_be_named_to_delete_it() -> None:
    assert problems(delete={"who": [{"initiator": True}]})

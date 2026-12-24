"""Who may archive a case and who may restore it (issue 555): what the settings may say."""

import copy
from typing import Any

import pytest

from zm_schema import validate

from .test_uniques import DRAFT


def problems(**controls: Any) -> list[tuple[str, str]]:
    doc = copy.deepcopy(DRAFT)
    doc["flows"][0]["controls"] = controls
    return [(i.path, i.message) for i in validate(doc) if "controls" in i.path]


def test_the_defaults_and_every_setting_are_valid() -> None:
    lead = [{"department": "bd", "level": 2, "or_above": True}]
    when = {"field": "city", "op": "eq", "value": "Pune"}
    assert problems(archive={}, restore={}) == []
    full = {"who": lead, "admins": False, "when": when, "open": True, "after_days": 90}
    assert problems(archive={**full, "in_kpis": False}, restore={"who": lead, "when": when}) == []


@pytest.mark.parametrize(
    ("controls", "path", "said"),
    [
        ({"archive": {"who": [{"department": "ops", "level": 1}]}}, "archive.who[0]", "ops"),
        ({"restore": {"admins": False}}, "restore.who", "name who may bring"),
        ({"archive": {"when": {"field": "nope", "op": "eq", "value": 1}}}, "archive.when", "nope"),
        ({"archive": {"after_days": 0}}, "archive.after_days", "1"),
    ],
)
def test_what_is_refused(controls: dict[str, Any], path: str, said: str) -> None:
    [(at, message)] = problems(**controls)
    assert at.startswith(f"flows[0].controls.{path}") and said in message

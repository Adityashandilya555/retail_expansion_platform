"""Issue 552: a step that ends its stage while other teams work in it. The others stop, or they
finish their open steps first. What the engine makes of it: `test_stage_end_engine.py`."""

import re
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import validate

from .conftest import doc, four_teams

CHECK = "zm_t__store_launch__check.bpmn"
HOWS = ("approval", "button", "route", "deadline")


def xml(data: dict[str, Any]) -> str:
    assert validate(data) == []
    return compile(doc(data), "t").bpmn[CHECK].decode()


@pytest.mark.parametrize("how", HOWS)
def test_the_others_stop_by_default(how: str) -> None:
    unsaid, stop = xml(four_teams(how)), xml(four_teams(how, "stop"))
    assert unsaid == stop  # nobody asked yet: as every draft before issue 552
    assert "<bpmn:terminateEventDefinition />" in stop
    assert "setVariable('check_result', 'rejected')" in stop
    assert "zm_no_" not in stop and "-go" not in stop


@pytest.mark.parametrize("how", HOWS)
def test_the_others_finish_first(how: str) -> None:
    out = xml(four_teams(how, "finish"))
    assert "terminateEventDefinition" not in out
    assert "setVariable('zm_no_legal_check', 'true')" in out
    # its lane ends, so the join gets a token of every lane
    assert 'sourceRef="legal_check-no" targetRef="teams__lane0"' in out
    # every step and block can be skipped, and the end says how the stage ended
    for step in ("teams", "legal_check", "legal_sign", "fin_budget", "fin_po", "projects", "it"):
        assert f'id="{step}-go"' in out
    end = "? execution.setVariable('check_result', 'rejected') : null}"
    assert out.index(end) < out.index("removeVariable('zm_no_legal_check')")


def test_only_the_stage_that_says_so_changes() -> None:
    stop = compile(doc(four_teams("approval")), "t").bpmn
    finish = compile(doc(four_teams("approval", "finish")), "t").bpmn
    assert {k for k in stop if stop[k] != finish[k]} == {CHECK}


def test_the_reason_is_asked_as_for_any_rejection() -> None:
    data = four_teams("button", "finish")
    no = data["flows"][0]["stages"][1]["tasks"][0]["lanes"][0][0]["outcomes"][1]
    no["reject_reasons"] = [{"id": "title", "label": "Title not clear"}]
    release = compile(doc(data), "t")
    assert "Title not clear" in str(release.forms)
    assert re.search(r"legal_check-no", release.bpmn[CHECK].decode())


def test_a_watchs_gateway_and_event_clash_with_no_other_watch() -> None:
    """A name may end in `__go` or `__no`: what is built around one watch is no other's."""
    data = four_teams("button", "finish")
    step = data["flows"][0]["stages"][1]["tasks"][0]["lanes"][3][0]
    rule = {"field": "budget", "op": "gt", "value": 100}
    adds = {"then": {"add_step": {**step, "id": "extra", "name": "Extra"}}}
    ends: dict[str, Any] = {"then": {"end_stage": True, "others": "finish"}}
    data["flows"][0]["stages"][1]["watch"] = [
        {"key": "a", "when": rule, **adds},
        {"key": "a__go", "when": rule, **ends},
        {
            "key": "a__go__no",
            "when": rule,
            "then": {"notify": [{"to": "initiator", "channel": "in_app"}]},
        },
    ]
    assert xml(data)

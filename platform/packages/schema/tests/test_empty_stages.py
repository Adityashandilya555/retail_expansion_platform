"""Issue 536: a draft may hold a flow with no stage or a stage with no step; nothing else may."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from zm_schema import coverage, current_phase, migrate, validate

VALID = Path(__file__).parent / "valid"
SAMPLES = sorted(VALID.glob("*.json"))


def template(key: str) -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "templates" / key / "workflow.json"
    return json.loads(path.read_text())


def test_an_empty_stage_is_an_error_but_in_a_draft() -> None:
    doc = template("blank")
    doc["flows"][0]["stages"].append(
        {"key": "fit", "name": "Fit", "department": "admin", "tasks": []}
    )
    at = len(doc["flows"][0]["stages"]) - 1
    assert [(e.path, e.message) for e in validate(doc)] == [
        (f"flows[0].stages[{at}].tasks", "stage 'fit' has no steps: add at least one")
    ]
    assert validate(doc, draft=True) == []
    with pytest.raises(ValidationError, match="stage 'fit' has no steps"):
        migrate(doc)
    migrate(doc, draft=True)
    gaps = coverage(doc)
    assert [(g.rule, g.severity, g.path, g.tool) for g in gaps if g.phase == 3] == [
        ("empty_stage", "error", f"flows[0].stages[{at}]", "add_task")
    ]
    assert current_phase(gaps) == 3


def test_a_flow_with_no_stage_is_an_error_but_in_a_draft() -> None:
    doc = template("blank")
    doc["flows"][0]["stages"] = []
    assert ("flows[0].stages", "flow 'main' has no stages: add at least one") in [
        (e.path, e.message) for e in validate(doc)
    ]
    assert "flows[0].stages" not in [e.path for e in validate(doc, draft=True)]
    assert [g.tool for g in coverage(doc) if g.rule == "empty_stage"] == ["add_stage"]


def test_an_empty_stage_of_a_sub_flow_is_filled_with_update_subflow() -> None:
    doc = template("blank")
    st = {"key": "kyc", "name": "KYC", "department": "admin", "tasks": []}
    doc["subflows"] = {"checks": {"name": "Checks", "stages": [st]}}
    doc["flows"][0]["stages"].append({"use": "checks", "key": "checked"})
    assert [e.path for e in validate(doc)] == ["subflows.checks.stages[0].tasks"]
    assert validate(doc, draft=True) == []
    [gap] = [g for g in coverage(doc) if g.rule == "empty_stage"]
    assert (gap.path, gap.tool) == ("subflows.checks.stages[0]", "update_subflow")


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_no_check_trips_over_an_empty_stage(path: Path) -> None:
    """Every sample with each stage emptied in turn, and each flow: problems, never a crash."""
    whole = json.loads(path.read_text())
    for fi, flow in enumerate(whole["flows"]):
        for si, st in enumerate(flow["stages"]):
            if "use" in st:
                continue
            doc = copy.deepcopy(whole)
            doc["flows"][fi]["stages"][si]["tasks"] = []
            validate(doc, draft=True)
            assert "empty_stage" in [g.rule for g in coverage(doc, proved=())]
        doc = copy.deepcopy(whole)
        doc["flows"][fi]["stages"] = []
        validate(doc, draft=True)
        assert "empty_stage" in [g.rule for g in coverage(doc, proved=())]

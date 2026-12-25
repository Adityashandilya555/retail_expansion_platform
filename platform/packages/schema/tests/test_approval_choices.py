"""#52: several send-back targets and reject reasons on an approval."""

import json
from pathlib import Path
from typing import Any

from zm_schema import validate

QSR = Path(__file__).resolve().parents[2] / "templates" / "qsr" / "workflow.json"


def qsr() -> tuple[dict[str, Any], dict[str, Any], str]:
    wf = json.loads(QSR.read_text())
    for fi, f in enumerate(wf["flows"]):
        for si, s in enumerate(f["stages"]):
            for ti, t in enumerate(s["tasks"]):
                if t.get("approval") and t["approval"].get("allow_reject"):
                    return wf, t, f"flows[{fi}].stages[{si}].tasks[{ti}].approval"
    raise AssertionError("no approval that allows reject in qsr")


def test_targets_and_reasons_validate() -> None:
    wf, t, _ = qsr()
    t["approval"]["send_back_to"] = [t["id"]]
    t["approval"]["reject_reasons"] = [{"id": "title", "label": "Title not clear"}]
    assert validate(wf) == []


def test_each_target_is_checked_and_listed_once() -> None:
    wf, t, at = qsr()
    t["approval"]["send_back_to"] = [t["id"], "nowhere", t["id"]]
    errors = {e.path: e.message for e in validate(wf)}
    assert "is not a task in stage" in errors[f"{at}.send_back_to[1]"]
    assert errors[f"{at}.send_back_to[2]"] == f"'{t['id']}' is listed twice"


def test_an_empty_target_list_is_refused() -> None:
    wf, t, at = qsr()
    t["approval"]["send_back_to"] = []
    assert [e.path for e in validate(wf)] == [f"{at}.send_back_to"]


def test_reasons_need_reject_and_unique_ids() -> None:
    wf, t, at = qsr()
    t["approval"]["reject_reasons"] = [
        {"id": "title", "label": "Title"},
        {"id": "title", "label": "Title again"},
    ]
    errors = {e.path: e.message for e in validate(wf)}
    assert errors[f"{at}.reject_reasons[1].id"] == "duplicate reason id 'title'"
    t["approval"]["allow_reject"] = False
    errors = {e.path: e.message for e in validate(wf)}
    assert errors[f"{at}.reject_reasons"] == "reasons need allow_reject"


def test_a_button_may_reject_the_case_with_reasons() -> None:
    """Issue 552: `@reject` on a button, with reasons to pick one of; nothing else takes them."""
    wf, t, at = qsr()
    at = at.removesuffix(".approval")
    del t["approval"]
    title = {"id": "title", "label": "Title not clear"}
    failed = {"id": "failed", "label": "Failed", "to": "@reject", "reject_reasons": [title]}
    t["outcomes"] = [{"id": "clear", "label": "Clear"}, failed]
    assert validate(wf) == []
    # issue 496: a route follows a button; this one always rejects
    field = next(k for k, f in wf["fields"].items() if f["type"] == "currency")
    route = {"when": {"field": field, "op": "gt", "value": 5}, "to": t["id"], "label": "Big"}
    t["route"] = [route | {"outcome": "failed"}]
    errors = {e.path: e.message for e in validate(wf)}
    assert "always rejects the case" in errors[f"{at}.route[0].outcome"]
    del t["route"]
    failed["reject_reasons"] = [title, title]
    errors = {e.path: e.message for e in validate(wf)}
    assert errors[f"{at}.outcomes[1].reject_reasons[1].id"] == "duplicate reason id 'title'"
    failed.update(reject_reasons=[title], to="@close")
    errors = {e.path: e.message for e in validate(wf)}
    assert "`to: @reject`" in errors[f"{at}.outcomes[1].reject_reasons"]


def test_a_cleanup_step_cant_reject_the_case() -> None:
    wf, t, _ = qsr()
    stage = next(s for f in wf["flows"] for s in f["stages"] if t in s["tasks"])
    outcomes = [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No", "to": "@reject"}]
    who = {"department": stage["department"], "level": 1}
    stage["cleanup"] = [{"id": "undo", "name": "Undo", "performer": who, "outcomes": outcomes}]
    assert any("A cleanup step can't close the case" in e.message for e in validate(wf))


def test_a_target_too_long_for_its_outcome_id_is_refused() -> None:
    """`send_back__<task>` is an outcome id: 64 characters at most, so a target of 54+ can't be
    one of several (the compiler would fail on it)."""
    wf, t, at = qsr()
    t["id"] = "t" * 54
    t["approval"]["send_back_to"] = [t["id"]]
    errors = {e.path: e.message for e in validate(wf)}
    assert errors[f"{at}.send_back_to[0]"].endswith("53 characters at most")

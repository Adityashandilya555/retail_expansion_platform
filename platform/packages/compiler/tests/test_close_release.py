"""Who may close a case (#526) isn't in the BPMN, but a change to it alone must make a new release:
the live release's setting is the one that counts."""

import copy

from zm_compiler import compile

from .conftest import TWO_STAGE, doc


def test_a_change_to_who_may_close_alone_is_a_new_release() -> None:
    raw = copy.deepcopy(TWO_STAGE)
    plain = compile(doc(raw), "t")
    raw["flows"][0]["controls"] = {"close": {"who": [{"initiator": True}]}}
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    assert "close" not in plain.canonical()


def test_a_change_to_archiving_alone_is_a_new_release() -> None:
    """Issue 555, for the same reason."""
    raw = copy.deepcopy(TWO_STAGE)
    plain = compile(doc(raw), "t")
    raw["flows"][0]["controls"] = {"archive": {"after_days": 90}}
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    assert "archive" not in plain.canonical()


def test_a_change_to_who_may_delete_alone_is_a_new_release() -> None:
    """Issue 556, for the same reason."""
    raw = copy.deepcopy(TWO_STAGE)
    plain = compile(doc(raw), "t")
    raw["flows"][0]["controls"] = {"junk": {"admins": True}}
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    assert "junk" not in plain.canonical()


def test_a_change_to_who_approves_when_all_are_barred_alone_is_a_new_release() -> None:
    """Issue 503, for the same reason."""
    raw = copy.deepcopy(TWO_STAGE)
    step = raw["flows"][0]["stages"][0]["tasks"][0]
    step["approval"] = {"chain": [{"approver": {"department": "legal", "level": 1}}]}
    plain = compile(doc(raw), "t")
    step["approval"]["if_all_barred"] = "allow_with_reason"
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    assert "if_all_barred" not in plain.canonical()


def test_a_change_to_who_a_step_is_kept_from_alone_is_a_new_release() -> None:
    """Issue 504, for the same reason."""
    raw = copy.deepcopy(TWO_STAGE)
    tasks = raw["flows"][0]["stages"][0]["tasks"]
    tasks.append({**copy.deepcopy(tasks[0]), "id": "verdict", "name": "Verdict"})
    tasks[-1]["performer"] = {"department": "bd", "level": 1}
    plain = compile(doc(raw), "t")
    tasks[-1]["not_done_by"] = [tasks[0]["id"]]
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    assert "not_done_by" not in plain.canonical()


def test_a_change_to_the_business_code_alone_is_a_new_release() -> None:
    """Issue 482, for the same reason."""
    raw = copy.deepcopy(TWO_STAGE)
    raw["flows"][0]["unique"] = [{"key": "site", "fields": ["site_name"]}]
    plain = compile(doc(raw), "t")
    raw["flows"][0]["case_code"]["field"] = "site_name"
    named = compile(doc(raw), "t")
    assert named.digest() != plain.digest() and named.bpmn == plain.bpmn
    assert "business_code" not in plain.canonical()

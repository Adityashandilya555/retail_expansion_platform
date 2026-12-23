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

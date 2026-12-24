"""Unique rules (#481) aren't in the BPMN, but a change to them alone must make a new release: the
live release's rules are the ones that bind."""

import copy

from zm_compiler import compile

from .conftest import TWO_STAGE, doc


def test_a_change_to_the_unique_rules_alone_is_a_new_release() -> None:
    raw = copy.deepcopy(TWO_STAGE)
    plain = compile(doc(raw), "t")
    field = next(iter(raw["fields"]))
    raw["flows"][0]["unique"] = [{"key": "site", "fields": [field]}]
    ruled = compile(doc(raw), "t")
    assert ruled.digest() != plain.digest() and ruled.bpmn == plain.bpmn
    raw["flows"][0]["unique"][0]["counts"] = ["open"]
    assert compile(doc(raw), "t").digest() != ruled.digest()
    # a flow without rules keeps the digest it had before there were any
    raw["flows"][0]["unique"] = []
    assert compile(doc(raw), "t").digest() == plain.digest()
    assert "unique" not in plain.canonical()

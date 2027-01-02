"""Issue 548: a step inside a stage may have a trigger of its own."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.missing import missing_values
from zm_schema.paths import paths

from .test_milestones import DRAFT
from .test_session import asked

APPROVAL = {
    "chain": [{"approver": {"department": "legal", "level": 1}}],
    "allow_self": True,
    "on_reject": "end_stage",
}
SKIP = {"field": "site_name", "op": "is_empty"}


def step(key: str, *after: Any, **more: Any) -> dict[str, Any]:
    out = {"id": key, "name": key.upper(), "performer": {"department": "legal", "level": 1}}
    return out | ({"after": list(after)} if after else {}) | more


def of(stage: str, key: str, **more: Any) -> dict[str, Any]:
    return {"stage": stage, "step": key} | more


def stage(key: str, *lanes: Any, **more: Any) -> dict[str, Any]:
    """One step per lane; a list is a lane of several."""
    seqs = [x if isinstance(x, list) else [x] for x in lanes]
    tasks = [{"key": f"{key}_all", "lanes": seqs}] if len(seqs) > 1 else seqs[0]
    return {"key": key, "name": key.upper(), "department": "legal", "tasks": tasks} | more


def draft(*stages: Any) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["flows"][0]["stages"] = list(stages)
    return doc


def errors(*stages: Any) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(draft(*stages))]


A = stage("a", step("a1"), step("a2"), step("a3"))


def test_each_step_of_a_stage_has_its_own_trigger() -> None:
    b = stage(
        "b",
        step("b1", of("a", "a1"), of("a", "a2")),
        step("b2", of("a", "a3")),
        step("b3", of("b", "b1")),
        step("b4", {"any": [of("a", "a1"), of("a", "a3")]}),
        step("b5", "a"),
    )
    assert errors(A, b) == []


def test_departments_may_take_turns() -> None:
    """A step of A waits for one of B, which waits for an earlier one of A."""
    a = stage("a", step("a1"), step("a2", of("b", "b1")))
    assert errors(a, stage("b", step("b1", of("a", "a1")))) == []


@pytest.mark.parametrize(
    ("stages", "names"),
    [
        ([A, stage("b", step("b1", of("b", "b2")), step("b2", of("b", "b1")))], "b1, step b2"),
        # a later step of its own lane
        ([A, stage("b", [step("b1", of("b", "b2")), step("b2")])], "b1, step b2"),
        # a stage that waits for the step's own stage
        (
            [stage("a", step("a1", "b")), stage("b", step("b1"), after=["a"])],
            "stage b, step a1, step b1",
        ),
        (
            [stage("a", step("a1", of("b", "b1"))), stage("b", step("b1"), after=["a"])],
            "stage b, step a1, step b1",
        ),
        (
            [stage("a", step("a1", of("b", "b1"))), stage("b", step("b1", of("a", "a1")))],
            "a1, step b1",
        ),
    ],
)
def test_steps_that_wait_for_each_other_are_a_loop(stages: list[Any], names: str) -> None:
    [found] = errors(*stages)
    assert "in a loop" in found
    assert found.endswith(names)


def test_a_loop_only_a_skipped_step_makes() -> None:
    """A learns that A1 was skipped when it ends, but A2 waits for B1, which waits for A1."""
    a = stage("a", step("a1", skip_if=SKIP), step("a2", of("b", "b1"), if_not_met="start"))
    [found] = errors(a, stage("b", step("b1", of("a", "a1"), if_not_met="skip")))
    assert "once a step they wait for is skipped" in found


def test_an_any_that_is_met_without_the_circle_is_no_loop() -> None:
    """A2 after A1 or B1, B1 after A2 (or C1): the case goes A1, A2, B1."""

    def flow(a1: Any, *b1: Any, at_least: int = 1, **more: Any) -> list[str]:
        some = {"any": [of("a", "a1"), of("b", "b1")], "at_least": at_least}
        a = stage("a", a1, step("a2", some, **more))
        return errors(a, stage("b", step("b1", *b1, **more)), stage("c", step("c1")))

    each = {"any": [of("a", "a2"), of("c", "c1")]}
    assert flow(step("a1"), of("a", "a2")) == []
    assert flow(step("a1"), each) == []
    [found] = flow(step("a1"), of("a", "a2"), at_least=2)
    assert found.endswith("in a loop: step a2, step b1")
    # A1 skipped, only B1 is left, which waits for A2
    [found] = flow(step("a1", skip_if=SKIP), of("a", "a2"), if_not_met="skip")
    assert "once a step they wait for is skipped" in found
    assert flow(step("a1", skip_if=SKIP), each, if_not_met="skip") == []


@pytest.mark.parametrize(
    ("b", "found"),
    [
        (stage("b", step("b1", "b")), "can't wait for its own stage"),
        (stage("b", step("b1", of("b", "b1"))), "can't wait for itself"),
        (stage("b", step("b1", of("a", "nope"))), "has no step 'nope'"),
        (stage("b", step("b1", "nope")), "unknown stage 'nope'"),
        (stage("b", step("b1", "a", of("a", "a1"))), "in `after` already"),
        (stage("b", step("b1", of("a", "a1") | {"if_reopened": "pause"})), "keeps going"),
        (stage("b", step("b1", of("a", "a1") | {"if_reopened": "restart"})), "keeps going"),
        (stage("b", step("b1"), cleanup=[step("b2", "a")]), "a cleanup step"),
        (
            stage(
                "b",
                {
                    "key": "pick",
                    "name": "Pick",
                    "branches": [{"label": "One", "when": SKIP, "steps": [step("b1")]}],
                    "otherwise": [step("b2", of("b", "b1"))],
                },
            ),
            "another branch of the same decision",
        ),
    ],
)
def test_what_a_step_cannot_wait_for(b: dict[str, Any], found: str) -> None:
    assert any(found in e for e in errors(A, b)), errors(A, b)


def test_a_step_in_a_for_each_or_a_sub_flow_has_no_trigger() -> None:
    doc = draft(A, stage("b", {"key": "per", "for_each": "many", "steps": [step("b1", "a")]}))
    doc["fields"]["many"] = {
        "type": "multi_select",
        "label": "Many",
        "options": [{"id": "x", "label": "X"}],
    }
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "many"}])
    assert any("in a for-each" in e.message for e in validate(doc))
    doc = draft({"use": "shared", "key": "shared"})
    doc["subflows"] = {"shared": {"name": "S", "stages": [A, stage("b", step("b1", "a"))]}}
    assert any("a step of a sub-flow" in e.message for e in validate(doc))


def test_a_trigger_that_can_fail_needs_an_answer() -> None:
    a = stage("a", step("a1", approval=APPROVAL), step("a2"))
    [found] = errors(a, stage("b", step("b1", of("a", "a1"))))
    assert found.startswith("flows[0].stages[1].tasks[0].after[0]: step 'B1' waits for step 'A1'")
    assert "set `if_not_met` on step 'b1'" in found
    assert errors(a, stage("b", step("b1", of("a", "a1"), if_not_met="wait"))) == []


def test_a_step_of_the_same_stage_fails_only_by_its_own_lane() -> None:
    """A reject that ends the stage ends its waiting steps too; a skip leaves them waiting."""
    ends = stage("b", step("b1", approval=APPROVAL), step("b2", of("b", "b1")))
    assert errors(ends) == []
    [found] = errors(stage("b", step("b1", skip_if=SKIP), step("b2", of("b", "b1"))))
    assert "step 'B2' waits for step 'B1'" in found
    # skipped for its own trigger, it fails the next one's
    b = stage(
        "b",
        step("b1", of("a", "a1"), if_not_met="skip"),
        step("b2", of("b", "b1")),
        [step("b3"), step("b4", of("b", "b3"))],
    )
    a = stage("a", step("a1", skip_if=SKIP), step("a2"))
    [found] = errors(a, b)
    assert "step 'B2' waits for step 'B1'" in found


def test_a_step_reads_what_its_triggers_filled_and_decided() -> None:
    """As a stage does (issue 483), in whichever order the stages stand; the steps after it too."""
    ok = {"id": "ok", "label": "OK"}, {"id": "maybe", "label": "Maybe"}
    a = stage("a", step("a1", form="loi", outcomes=list(ok)), step("a2"))
    reads = {"show": ["loi_no"], "skip_if": {"outcome": {"task": "a1", "is": "maybe"}}}
    b = stage("b", [step("b1", of("a", "a1"), **reads), step("b2", show=["loi_no"])], step("b3"))
    assert errors(a, b) == [] and errors(b, a) == []
    whole = stage("b", step("b1", "a", **reads), step("b2"))
    assert errors(a, whole) == [] and errors(whole, a) == []
    # B2 learns it from B1, which waits for A1
    chain = stage("b", step("b1", of("a", "a1")), step("b2", of("c", "c1"), show=["loi_no"]))
    c = stage("c", step("c1", of("b", "b1")), step("c2"))
    assert errors(a, chain, c) == [] and errors(chain, c, a) == []


def test_a_step_reads_nothing_of_a_trigger_it_may_start_without() -> None:
    a = stage("a", step("a1", form="loi", approval=APPROVAL), step("a2"))
    b1 = step("b1", of("a", "a1"), show=["loi_no"])
    for how in ("start", "wait"):
        [found] = errors(a, stage("b", b1 | {"if_not_met": how}, step("b2")))
        assert "'loi_no' is not filled by an earlier step" in found
        assert "show_unfilled" in found
    some = step("b1", {"any": [of("a", "a1"), of("a", "a2")]}, show=["loi_no"])
    assert "is not filled by an earlier step" in errors(a, stage("b", some, step("b2")))[0]
    # a step beside the waiting one knows nothing of it
    beside = stage("b", step("b1", of("a", "a2")), step("b2", show=["loi_no"]))
    assert "is not filled by an earlier step" in errors(a, beside)[0]


def test_a_steps_form_takes_what_its_triggers_filled() -> None:
    """Issues 475 and 480: a formula, a starting value and a limit read a step beside theirs only
    once they wait for it."""
    b1, b2 = step("b1", form="first"), step("b2", form="second")
    doc = draft(stage("b", b1, b2))
    number = {"type": "number", "label": "N"}
    doc["fields"] |= {
        "rent": number | {"required": True},
        "rent_now": number | {"default_from": {"field": "rent"}},
        "twice": {"type": "computed", "label": "Twice", "formula": "rent * 2"},
        "fee": number | {"validate": {"max": {"field": "rent"}}},
    }
    for key, *fields in (("first", "rent"), ("second", "rent_now", "twice", "fee")):
        rows = [[{"field": f}] for f in fields]
        doc["forms"][key] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    found = [e.message for e in validate(doc)]
    assert len(found) == 3 and all("no earlier step fills" in m for m in found)
    b2["after"] = [of("b", "b1")]
    assert validate(doc) == []


def test_the_paths_of_a_steps_trigger_are_told_apart_from_a_stages() -> None:
    """Both ways its wait on another stage's step can end; a step beside it has its own ways."""
    b = stage("b", step("b1", of("a", "a1"), if_not_met="skip"), step("b2", of("b", "b1")))
    a = stage("a", step("a1", approval=APPROVAL), step("a2"))
    doc = draft(a, b)
    flow = doc["flows"][0]["key"]
    found = {p.id: p for p in paths(doc) if p.id.startswith("trigger:")}
    tid = f"trigger:{flow}:b/b1:a:a1"
    assert list(found) == [f"{tid}:open", f"{tid}:not_met"]
    assert found[f"{tid}:open"].where == "flows[0].stages[1].tasks[0].lanes[0][0].after[0]"
    assert "step 'b1' starts" in found[f"{tid}:open"].hint


@pytest.mark.parametrize(
    ("how", "said"),
    [
        ("skip", "'B1' is skipped"),
        ("wait", "'B1' doesn't start by itself: someone has to start it"),
        ({"reason": "No title"}, 'the case is rejected ("No title")'),
    ],
)
def test_the_setup_question_of_a_step_reads_its_own_trigger(how: Any, said: str) -> None:
    a = stage("a", step("a1", approval=APPROVAL), step("a2"))
    b = stage("b", step("b1", of("a", "a1"), if_not_met=how), step("b2"))
    of_step = {q.id: q.default for q in asked(draft(a, b)).values()}
    assert "It starts when 'A1' is" in of_step["step_b1"]
    assert said in of_step["step_b1"]
    assert "A1" not in of_step["step_b2"]


def test_a_step_that_may_be_skipped_fills_nothing_for_sure() -> None:
    """What a later step reads of a step its failed trigger skips may be missing."""
    doc = draft(
        stage("a", step("a1", approval=APPROVAL), step("a2")),
        stage("b", [step("b1", of("a", "a1"), form="title"), step("b2", show=["title_no"])]),
    )
    doc["fields"]["title_no"] = {"type": "text", "label": "Title no", "required": True}
    rows = [[{"field": "title_no"}]]
    doc["forms"]["title"] = {"sections": [{"key": "s", "title": "Title", "rows": rows}]}
    b1 = doc["flows"][0]["stages"][1]["tasks"][0]
    warned = {}
    for how in ("start", "skip"):
        b1["if_not_met"] = how
        warned[how] = [e.message for e in missing_values(WorkflowV1.model_validate(doc))]
    assert warned["start"] == [] and len(warned["skip"]) == 1


def test_what_a_steps_trigger_left_empty_may_be_missing() -> None:
    """The LOI number is optional: B1 shows it, and the warning names the step that may not fill
    it, whichever stage is looked at first."""
    a = stage("a", step("a1", form="loi"), step("a2"))
    b = stage("b", step("b1", of("a", "a1"), show=["loi_no"]), step("b2"))
    for stages in ((a, b), (b, a)):
        doc = draft(*stages)
        [warned] = missing_values(WorkflowV1.model_validate(doc))
        assert "it is optional in step 'a1'" in warned.message
        doc["fields"]["loi_no"]["required"] = True
        assert missing_values(WorkflowV1.model_validate(doc)) == []

"""Milestones (#409): a stage's `after` may name one step of another stage (`StepRef`)."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.models import Stage, after_keys, after_words, gated
from zm_schema.reach import ancestors_ended

DRAFT: dict[str, Any] = {
    "schema_version": 9,
    "org": {
        "departments": [
            {"key": "bd", "name": "BD", "levels": [{"n": 1, "name": "Exec"}]},
            {"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "Exec"}]},
            {"key": "proj", "name": "Projects", "levels": [{"n": 1, "name": "Exec"}]},
        ]
    },
    "flows": [
        {
            "key": "launch",
            "name": "Launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
            "stages": [
                {"key": "bd", "name": "BD", "department": "bd",
                 "tasks": [{"id": "bd_task", "name": "BD task", "performer": {"initiator": True},
                            "form": "bd"}]},
                {"key": "legal", "name": "Legal", "department": "legal", "after": ["bd"],
                 "tasks": [
                     {"id": "sign_loi", "name": "Sign LOI",
                      "performer": {"department": "legal", "level": 1}, "form": "loi",
                      "outcomes": [{"id": "signed", "label": "Signed"},
                                   {"id": "redo", "label": "Redo", "to": "sign_loi"}]},
                     {"id": "register", "name": "Register", "form": "reg",
                      "performer": {"department": "legal", "level": 1}},
                 ]},
                {"key": "fitout", "name": "Fit-out", "department": "proj",
                 "after": [{"stage": "legal", "step": "sign_loi"}],
                 "tasks": [{"id": "build", "name": "Build",
                            "performer": {"department": "proj", "level": 1}}]},
            ],
        }
    ],
    "fields": {
        "site_name": {"type": "text", "label": "Site name"},
        "bd_note": {"type": "text", "label": "BD note"},
        "loi_no": {"type": "text", "label": "LOI number"},
        "reg_no": {"type": "text", "label": "Registration number"},
    },
    "forms": {
        "start": {"sections": [{"key": "s", "title": "Site", "rows": [[{"field": "site_name"}]]}]},
        "bd": {"sections": [{"key": "b", "title": "BD", "rows": [[{"field": "bd_note"}]]}]},
        "loi": {"sections": [{"key": "l", "title": "LOI", "rows": [[{"field": "loi_no"}]]}]},
        "reg": {"sections": [{"key": "r", "title": "Reg", "rows": [[{"field": "reg_no"}]]}]},
    },
}  # fmt: skip


def draft() -> dict[str, Any]:
    return copy.deepcopy(DRAFT)


def fitout(doc: dict[str, Any]) -> dict[str, Any]:
    stage: dict[str, Any] = doc["flows"][0]["stages"][2]
    return stage


def errors(doc: dict[str, Any]) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(doc)]


def test_a_stage_may_wait_for_a_step_or_one_of_its_outcomes() -> None:
    assert errors(draft()) == []
    doc = draft()
    fitout(doc)["after"] = ["bd", {"stage": "legal", "step": "sign_loi", "outcome": "signed"}]
    assert errors(doc) == []
    model = WorkflowV1.model_validate(doc)
    ref = model.flows[0].stages[2].after[1]
    assert not isinstance(ref, str) and (ref.stage, ref.step, ref.outcome) == (
        "legal",
        "sign_loi",
        "signed",
    )


@pytest.mark.parametrize(
    ("ref", "found"),
    [
        ({"stage": "ghost", "step": "x"}, "after[0].stage: 'ghost' is not one of the flow's own"),
        ({"stage": "fitout", "step": "build"}, "after[0].stage: a stage can't wait for a step of"),
        ({"stage": "legal", "step": "ghost"}, "after[0].step: stage 'legal' has no step 'ghost'"),
        ({"stage": "legal", "step": "bd_task"}, "stage 'legal' has no step 'bd_task'"),
        (
            {"stage": "legal", "step": "sign_loi", "outcome": "nope"},
            "after[0].outcome: step 'sign_loi' has no outcome 'nope'",
        ),
        (
            {"stage": "legal", "step": "sign_loi", "outcome": "redo"},
            "outcome 'redo' goes to 'sign_loi', not on its normal way",
        ),
    ],
)
def test_a_milestone_names_a_step_of_another_stage(ref: dict[str, Any], found: str) -> None:
    doc = draft()
    fitout(doc)["after"] = [ref]
    found_errors = errors(doc)
    assert any(found in e for e in found_errors), found_errors


def test_a_stage_named_both_whole_and_by_a_step_is_refused() -> None:
    doc = draft()
    fitout(doc)["after"] = ["legal", {"stage": "legal", "step": "sign_loi"}]
    assert any("'legal' is in `after` already" in e for e in errors(doc))


def test_a_milestone_counts_in_the_stage_order() -> None:
    doc = draft()
    doc["flows"][0]["stages"][1]["after"] = ["bd", "fitout"]
    assert any("stage order has a cycle" in e for e in errors(doc))


def test_what_a_step_fills_counts_once_it_has_gone_on() -> None:
    """Issue 483: B1 starts after A1 and shows its field, while a later step's isn't there yet."""
    doc = draft()
    build = fitout(doc)["tasks"][0]
    build["show"] = ["bd_note", "site_name", "loi_no"]
    assert errors(doc) == []
    build["show"].append("reg_no")  # Register is no trigger
    [found] = errors(doc)
    assert found.startswith("flows[0].stages[2].tasks[0].show[3]") and "`show_unfilled`" in found
    build["show_unfilled"] = ["reg_no"]
    assert errors(doc) == []


def test_only_a_field_some_step_fills_can_be_shown_unfilled() -> None:
    doc = draft()
    doc["fields"]["nowhere"] = {"type": "text", "label": "Nowhere"}
    fitout(doc)["tasks"][0] |= {"show": ["nowhere"], "show_unfilled": ["nowhere", "reg_no"]}
    found = errors(doc)
    assert any("no step of the flow fills field 'nowhere'" in e for e in found), found
    assert any("show_unfilled[1]: 'reg_no' is not in `show`" in e for e in found), found


def test_a_rule_reads_what_the_trigger_filled_and_decided() -> None:
    doc = draft()
    signed = {"outcome": {"task": "sign_loi", "is": "signed"}}
    loi = {"field": "loi_no", "op": "is_set"}
    fitout(doc)["run_if"] = {"all": [signed, loi]}
    fitout(doc)["tasks"][0]["skip_if"] = {"not": signed}
    assert errors(doc) == []
    fitout(doc)["run_if"] = {"field": "reg_no", "op": "is_set"}
    assert any("run_if.field: 'reg_no' is filled after this point" in e for e in errors(doc))


@pytest.mark.parametrize(
    "stage",
    [
        {"after": [{"stage": "legal", "step": "sign_loi", "needs": "ended"}]},
        {"if_not_met": "start"},
        {"if_not_met": "wait"},
    ],
)
def test_a_stage_that_may_start_without_the_step_cant_count_on_it(stage: dict[str, Any]) -> None:
    doc = draft()
    fitout(doc).update(stage)
    fitout(doc)["tasks"][0]["show"] = ["loi_no"]
    assert any("'loi_no' is not filled by an earlier step" in e for e in errors(doc))
    fitout(doc)["tasks"][0]["show_unfilled"] = ["loi_no"]
    assert errors(doc) == []


def test_the_rule_of_a_stage_that_waits_may_read_the_trigger() -> None:
    """Started by hand, it doesn't ask its rule."""
    doc = draft()
    fitout(doc).update({"if_not_met": "wait", "run_if": {"field": "loi_no", "op": "is_set"}})
    assert errors(doc) == []
    fitout(doc)["if_not_met"] = "start"
    assert any("run_if.field: 'loi_no' is filled after" in e for e in errors(doc))


def test_a_stage_after_that_one_reads_it_too_wherever_it_is_listed() -> None:
    doc = draft()
    snag = {"key": "snag", "name": "Snag", "department": "proj", "after": ["fitout"],
            "tasks": [{"id": "snags", "name": "Snags", "show": ["loi_no"],
                       "performer": {"department": "proj", "level": 1}}]}  # fmt: skip
    doc["flows"][0]["stages"].insert(0, snag)
    assert errors(doc) == []
    snag["tasks"][0]["show"] = ["reg_no"]
    assert any("'reg_no' is not filled by an earlier step" in e for e in errors(doc))


def test_a_trigger_in_a_for_each_counts_only_what_was_filled_before_the_block() -> None:
    doc = draft()
    doc["fields"]["markets"] = {"type": "multi_select", "label": "Markets", "required": True,
                                "options": [{"id": "n", "label": "N"}]}  # fmt: skip
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "markets"}])
    legal = doc["flows"][0]["stages"][1]
    first = {"id": "draw", "name": "Draw", "form": "reg",
             "performer": {"department": "legal", "level": 1}}  # fmt: skip
    legal["tasks"] = [first, {"key": "each", "for_each": "markets", "steps": legal["tasks"][:1]}]
    fitout(doc)["if_not_met"] = "skip"
    build = fitout(doc)["tasks"][0]
    build["show"] = ["reg_no"]
    assert errors(doc) == []
    build["show"] = ["loi_no"]  # one per market
    assert any("'loi_no' is not filled by an earlier step" in e for e in errors(doc))


def test_a_dependent_stage_cant_read_the_milestone_stages_result() -> None:
    doc = draft()
    fitout(doc)["run_if"] = {"stage": "legal", "is": "completed"}
    assert any(e.startswith("flows[0].stages[2].run_if") for e in errors(doc))
    fitout(doc)["run_if"] = {"stage": "bd", "is": "completed"}
    assert errors(doc) == []


def test_a_stage_waiting_for_a_step_cant_be_started_early() -> None:
    doc = draft()
    doc["flows"][0]["start_rules"] = [
        {"key": "now", "label": "Now", "opens": {"stage": "fitout"}, "who": [{"initiator": True}]}
    ]
    assert any("waits for a step (a milestone)" in e for e in errors(doc))


def test_a_sub_flows_stage_waits_for_whole_stages() -> None:
    doc = draft()
    stages = doc["flows"][0]["stages"]
    doc["subflows"] = {"ops": {"name": "Ops", "stages": copy.deepcopy(stages[1:])}}
    doc["subflows"]["ops"]["stages"][0]["after"] = []
    doc["flows"][0]["stages"] = [stages[0], {"use": "ops", "key": "ops_use", "after": ["bd"]}]
    assert any("a sub-flow's stages wait for whole stages" in e for e in errors(doc))


# --- #546: what a trigger needs, and what happens when it can't have it --------------------------

SKIP = {"field": "site_name", "op": "is_set"}
STEP = {"stage": "legal", "step": "sign_loi"}


def unanswered(doc: dict[str, Any]) -> list[str]:
    found = errors(doc)
    assert all("set `if_not_met` on stage" in e for e in found), found
    return [e.split(":")[0] for e in found]


def test_a_trigger_that_can_be_skipped_needs_an_answer_that_names_both_steps() -> None:
    doc = draft()
    legal = doc["flows"][0]["stages"][1]
    legal["tasks"][0]["skip_if"] = SKIP
    [said] = errors(doc)
    assert said.startswith("flows[0].stages[2].after[0]: 'Build' (stage 'fitout')")
    assert "step 'Sign LOI' of stage 'legal'" in said and "if_not_met" in said
    for answer in ("skip", "start", "wait", {"reason": "No LOI"}):
        fitout(doc)["if_not_met"] = answer
        assert errors(doc) == [], answer
    del fitout(doc)["if_not_met"]
    fitout(doc)["after"] = [STEP | {"needs": "ended"}]
    assert errors(doc) == []


def test_every_way_a_trigger_fails_needs_an_answer() -> None:
    at = "flows[0].stages[2].after[0]"
    ends = {"chain": [{"approver": {"department": "legal", "level": 1}}], "allow_self": True}

    def says(change: Any, after: Any = STEP) -> list[str]:
        doc = draft()
        stages = doc["flows"][0]["stages"]
        change(stages[1])
        fitout(doc)["after"] = [after]
        return unanswered(doc)

    def reject(how: Any) -> Any:
        return lambda s: s["tasks"][0].update(approval=ends | {"on_reject": how}, outcomes=[])

    def late(do: str, **more: Any) -> Any:
        sla = {"due": "P1D", "on_breach": {"after": "P1D", "do": do, **more}}
        return lambda s: s["tasks"][0].update(sla=sla)

    def skip_last(stage: dict[str, Any]) -> None:
        stage["tasks"][1]["skip_if"] = SKIP

    assert says(lambda s: None) == []
    assert says(reject("end_stage")) == [at] == says(reject("end_stage"), "legal")
    assert says(late("end_stage")) == [at] == says(late("end_stage"), "legal")  # issue 516
    assert says(late("outcome", outcome="signed")) == []  # as if someone pressed it
    assert says(reject("reject_case")) == []  # the case is over: nothing waits
    assert says(reject({"to": "sign_loi"})) == []  # redone until it is approved
    assert says(lambda s: s.update(run_if=SKIP)) == [at]
    assert says(lambda s: s.update(run_if=SKIP), "legal") == [at]
    assert says(skip_last) == [] == says(skip_last, "legal")  # a skipped step ends no stage
    assert says(lambda s: None, STEP | {"outcome": "signed"}) == []  # Redo comes back to it


def test_a_stage_that_is_skipped_for_its_trigger_can_fail_the_next_one() -> None:
    doc = draft()
    stages = doc["flows"][0]["stages"]
    stages[1]["tasks"][0]["skip_if"] = SKIP
    fitout(doc)["if_not_met"] = "skip"
    last = {"id": "open", "name": "Open", "performer": {"department": "proj", "level": 1}}
    stages.append({"key": "launch_day", "name": "Launch", "department": "proj",
                   "after": ["fitout"], "tasks": [last]})  # fmt: skip
    assert unanswered(doc) == ["flows[0].stages[3].after[0]"]
    fitout(doc)["if_not_met"] = "start"
    assert errors(doc) == []


def test_the_status_a_failed_trigger_sets_is_one_of_the_flows() -> None:
    doc = draft()
    doc["flows"][0]["stages"][1]["tasks"][0]["skip_if"] = SKIP
    fitout(doc)["if_not_met"] = {"reason": "No LOI", "sets_status": "dropped"}
    assert any("if_not_met.sets_status" in e for e in errors(doc))
    doc["flows"][0]["statuses"] = [
        {"key": "open", "label": "Open", "tone": "neutral", "initial": True},
        {"key": "dropped", "label": "Dropped", "tone": "danger"},
    ]
    assert not any("sets_status" in e for e in errors(doc)), errors(doc)


# --- issue 547: any one, or at least a number, of several triggers ------------------------------


def with_design(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with a third stage beside Legal: Design, one step."""
    who = {"department": "proj", "level": 1}
    tasks = [{"id": "layout", "name": "Layout", "performer": who}]
    doc["flows"][0]["stages"].insert(
        2,
        {"key": "design", "name": "Design", "department": "proj", "after": ["bd"], "tasks": tasks},
    )
    return doc


def test_a_stage_may_start_after_some_of_several() -> None:
    doc = with_design(draft())
    stage = doc["flows"][0]["stages"][3]
    for after in (
        [{"any": [STEP, "design"]}],
        [{"any": [STEP, {"stage": "legal", "step": "register"}, "design"], "at_least": 2}],
        ["design", {"any": [STEP, {"stage": "legal", "step": "register"}]}],
    ):
        stage["after"] = after
        assert errors(doc) == [], after
    assert after_words(stage["after"][1]) == "any of (legal's sign_loi, legal's register)"
    assert after_keys(stage["after"]) == ["design", "legal", "legal"]


@pytest.mark.parametrize(
    ("after", "at", "found"),
    [
        ([{"any": [STEP, "design"], "at_least": 3}], "after[0]", "at_least"),
        ([{"any": [STEP, "design"], "at_least": 0}], "after[0]", "at_least"),
        ([{"any": []}], "after[0]", ""),
        ([{"any": [{"any": ["design"]}]}], "after[0]", ""),  # one level of nesting
        ([{"any": [STEP, "nowhere"]}], "after[0].any[1]", "unknown stage 'nowhere'"),
        ([{"any": ["design", {"stage": "legal", "step": "no"}]}], "after[0].any[1].step", "'no'"),
        ([{"any": ["design", "design"]}], "after[0].any[1]", "already"),
        (["design", {"any": [STEP, "design"]}], "after[1].any[1]", "already"),
        (["legal", {"any": [STEP, "design"]}], "after[1].any[0]", "'legal' is in `after` already"),
        ([{"any": ["design", "fitout"]}], "", "fitout"),  # itself: a cycle
    ],
)
def test_some_of_several_is_checked_one_by_one(after: Any, at: str, found: str) -> None:
    doc = with_design(draft())
    doc["flows"][0]["stages"][3]["after"] = after
    said = errors(doc)
    assert any(at in e.split(": ")[0] and found in e for e in said), said


def test_some_of_several_needs_an_answer_only_when_too_few_may_be_left() -> None:
    doc = with_design(draft())
    stages = doc["flows"][0]["stages"]
    stages[3]["after"] = [{"any": [STEP, "design"]}]
    stages[1]["tasks"][0]["skip_if"] = SKIP
    assert errors(doc) == []  # Design is left
    stages[3]["after"][0]["at_least"] = 2
    assert unanswered(doc) == ["flows[0].stages[3].after[0]"]
    del stages[3]["after"][0]["at_least"]
    stages[2]["run_if"] = SKIP
    [said] = errors(doc)
    assert "any of step 'Sign LOI' of stage 'legal', stage 'design'" in said
    assert "too few of which may succeed" in said
    stages[3]["if_not_met"] = "skip"
    assert errors(doc) == []


def test_what_is_over_once_enough_of_several_are_met() -> None:
    stages = {
        k: Stage.model_validate(
            {
                "key": k,
                "name": k,
                "department": "bd",
                "after": after,
                "tasks": DRAFT["flows"][0]["stages"][0]["tasks"],
            }
        )
        for k, after in {
            "a": [],
            "b": ["a"],
            "c": ["a"],
            "d": [],
            "one": [{"any": ["b", "c"]}],
            "two": [{"any": ["b", "c", "d"], "at_least": 2}],
            "all": [{"any": ["b", "c"], "at_least": 2}, "d"],
        }.items()
    }
    # `all` may also start or go on once one of b and c failed: only what both have behind them
    ended = {k: ancestors_ended(stages, k, ()) for k in ("one", "two", "all")}
    assert ended == {"one": {"a"}, "two": {"a"}, "all": {"a", "d"}}


def test_a_step_may_be_needed_beside_a_choice_of_whole_stages() -> None:
    """Issue 547: Sign LOI, and any one of Legal and Design as a whole."""
    doc = with_design(draft())
    fit = doc["flows"][0]["stages"][3]
    legal = {"any": ["legal", "design"]}
    for after in ([legal, STEP], [STEP, legal], [legal, {"any": [STEP, "bd"]}]):
        fit["after"] = after
        assert errors(doc) == [], after
    fit["tasks"][0]["show"] = ["loi_no"]  # Legal may be over: it may be there
    assert errors(doc) == []
    for after in ([{"any": ["legal", STEP]}], ["legal", {"any": [STEP, "design"]}]):
        fit["after"] = after
        assert any("'legal' is in `after` already" in e for e in errors(doc)), after


def test_what_a_repair_does_to_work_started_on_the_step() -> None:
    """Issue 550: `if_reopened` on a trigger; not where a repair can't move back."""
    doc = draft()
    for how in ("keep_going", "pause", "restart"):
        fitout(doc)["after"] = [STEP | {"if_reopened": how}]
        assert errors(doc) == [], how
    assert after_words(STEP | {"if_reopened": "pause"}) == "legal's sign_loi (pause if reopened)"
    # a plain trigger with it waits at a gate of its own
    assert gated({"key": "x", "after": [{"stage": "legal", "if_reopened": "restart"}]})
    assert not gated({"key": "x", "after": [{"stage": "legal"}]})
    fitout(doc)["after"] = [STEP | {"if_reopened": "stop"}]
    assert errors(doc)
    doc = draft()
    stages = doc["flows"][0]["stages"]
    inner = copy.deepcopy(stages[1:])
    inner[0]["after"], inner[1]["after"] = [], [{"stage": "legal", "if_reopened": "pause"}]
    doc["subflows"] = {"ops": {"name": "Ops", "stages": inner}}
    doc["flows"][0]["stages"] = [stages[0], {"use": "ops", "key": "ops_use", "after": ["bd"]}]
    assert any("leave `if_reopened` out" in e for e in errors(doc))

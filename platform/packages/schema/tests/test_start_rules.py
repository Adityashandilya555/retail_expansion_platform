"""Start rules (#394): who may start an on-demand step, or a held-up stage early, on one case."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.semantics import start_rule_warnings

WHO = [{"department": "legal", "level": 2}]
DRAFT: dict[str, Any] = {
    "schema_version": 9,
    "org": {
        "departments": [
            {"key": "bd", "name": "BD", "levels": [{"n": 1, "name": "Exec"}]},
            {"key": "legal", "name": "Legal",
             "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Sup"}]},
        ]
    },  # fmt: skip
    "flows": [
        {
            "key": "launch",
            "name": "Launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
            "stages": [
                {
                    "key": "bd",
                    "name": "BD",
                    "department": "bd",
                    "tasks": [
                        {"id": "bd_task", "name": "BD task", "performer": {"initiator": True},
                         "form": "noc"},
                        {"id": "noc", "name": "NOC", "performer": {"initiator": True}},
                    ],
                },
                {
                    "key": "legal",
                    "name": "Legal",
                    "department": "legal",
                    "after": ["bd"],
                    "tasks": [{"id": "legal_review", "name": "Legal review",
                               "performer": {"department": "legal", "level": 1}}],
                },
            ],
            "broadcasts": [
                {
                    "key": "visit",
                    "label": "Second site visit",
                    "stages": ["legal"],
                    "step": {"id": "visit_step", "name": "Second visit",
                             "performer": {"department": "legal", "level": 1}},
                }
            ],
        }
    ],
    "fields": {
        "site_name": {"type": "text", "label": "Site name"},
        "amount": {"type": "currency", "label": "Amount"},
        "noc_no": {"type": "text", "label": "NOC number"},
    },
    "forms": {
        "start": {"sections": [{"key": "s", "title": "Site",
                                "rows": [[{"field": "site_name"}], [{"field": "amount"}]]}]},
        "noc": {"sections": [{"key": "n", "title": "NOC", "rows": [[{"field": "noc_no"}]]}]},
    },
}  # fmt: skip
STAGE_RULE = {
    "key": "legal_now",
    "label": "Start Legal now",
    "opens": {"stage": "legal"},
    "who": WHO,
    "while_pending": ["noc"],
}
STEP_RULE = {
    "key": "visit_now",
    "label": "Second site visit",
    "opens": {"step": "visit"},
    "who": WHO,
    "when": {"field": "amount", "op": "gt", "value": 1000000},
    "where": "each",
    "max_open": 1,
}


def draft(*rules: dict[str, Any]) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["flows"][0]["start_rules"] = [copy.deepcopy(r) for r in rules]
    return doc


def errors(doc: dict[str, Any]) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(doc)]


def test_a_stage_rule_and_a_step_rule_are_valid() -> None:
    assert errors(draft()) == []
    assert errors(draft(STAGE_RULE, STEP_RULE)) == []
    WorkflowV1.model_validate(draft(STAGE_RULE, STEP_RULE))


@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({"opens": {"step": "nope"}}, "opens.step: 'nope' is not a broadcast of the flow"),
        ({"opens": {"stage": "nope"}}, "opens.stage: 'nope' is not one of the flow's own stages"),
        ({"opens": {"stage": "bd"}}, "stage 'bd' has no `after`"),
        ({"while_pending": ["ghost"]}, "while_pending[0]: 'ghost' is not a task of the flow"),
        ({"who": [{"department": "ops", "level": 1}]}, "who[0].department"),
        ({"max_open": 2}, "max_open: only a step's start rule takes it"),
        ({"where": "each"}, "where: only a step's start rule takes it"),
        ({"when": {"stage": "bd", "is": "completed"}}, "a start rule reads only fields"),
        ({"when": {"field": "ghost", "op": "is_set"}}, "when.field"),
    ],
)
def test_a_start_rule_names_what_the_flow_has(change: dict[str, Any], found: str) -> None:
    found_errors = errors(draft(STAGE_RULE | change))
    assert any(found in e for e in found_errors), found_errors


def test_a_stage_with_run_if_cant_start_early_and_keys_are_unique() -> None:
    doc = draft(STAGE_RULE, STAGE_RULE | {"label": "Again"})
    assert any("start rule key 'legal_now' already used" in e for e in errors(doc))
    doc = draft(STAGE_RULE)
    doc["flows"][0]["stages"][1]["run_if"] = {"field": "amount", "op": "gt", "value": 1}
    assert any("has a run_if" in e for e in errors(doc))


def test_a_stage_that_reads_what_the_stages_before_it_fill_is_warned() -> None:
    doc = draft(STAGE_RULE)
    assert start_rule_warnings(WorkflowV1.model_validate(doc)) == []
    doc["flows"][0]["stages"][1]["tasks"][0]["show"] = ["noc_no", "site_name"]
    [warning] = start_rule_warnings(WorkflowV1.model_validate(doc))
    assert warning.path == "flows[0].start_rules[0].opens.stage"
    assert "'noc_no' is filled" in warning.message


def test_while_pending_takes_a_broadcasts_step_but_not_a_rule_step() -> None:
    assert errors(draft(STAGE_RULE | {"while_pending": ["visit_step"]})) == []
    doc = draft(STAGE_RULE | {"while_pending": ["rule:legal"]})
    assert any("'rule:legal' is not a task of the flow" in e for e in errors(doc))


def test_the_early_read_warning_sees_a_rule_tables_inputs_and_a_from_field_performer() -> None:
    doc = draft(STAGE_RULE)
    doc["fields"]["owner"] = {"type": "user", "label": "Owner", "required": True}
    doc["forms"]["noc"]["sections"][0]["rows"].append([{"field": "owner"}])
    doc["rules"] = {
        "tier": {
            "name": "Tier",
            "inputs": ["noc_no"],
            "outputs": [{"key": "tier", "type": "text"}],
            "rows": [{"when": [{"op": "any"}], "then": {"tier": "a"}}],
        }
    }
    legal = doc["flows"][0]["stages"][1]
    legal["tasks"].insert(0, {"id": "look_up", "name": "Look up", "rule": "tier"})
    legal["tasks"][1]["performer"] = {"from_field": "owner"}
    model = WorkflowV1.model_validate(doc)
    warned = sorted(w.message.split("'")[3] for w in start_rule_warnings(model))
    assert warned == ["noc_no", "owner"]


def after(
    early: list[str],
    steps: dict[str, dict[str, Any]] | None = None,
    more: dict[str, list[Any]] | None = None,
    **stages: list[Any],
) -> list[str]:
    """The warnings of a flow of one-step stages, each with its `after`; those in `early` have a
    start rule. `steps`: more of a stage's step; `more`: what comes after it."""
    doc = draft(*(STAGE_RULE | {"key": f"{s}_now", "opens": {"stage": s}} for s in early))
    flow = doc["flows"][0]
    flow["broadcasts"] = []
    flow["stages"] = [
        {"key": key, "name": key, "department": "bd", "after": waits, "tasks": [
            {"id": f"{key}_step", "name": key, "performer": {"department": "bd", "level": 1},
             **(steps or {}).get(key, {})}, *(more or {}).get(key, [])]}
        for key, waits in stages.items()
    ]  # fmt: skip
    for rule in flow["start_rules"]:
        rule["while_pending"] = []
    assert errors(doc) == []
    return [f"{w.path}: {w.message}" for w in start_rule_warnings(WorkflowV1.model_validate(doc))]


def test_an_early_start_that_lets_a_later_stage_open_too_soon_is_warned() -> None:
    """Issue 551: c waits only for b, so b started early opens c while a is still open."""
    assert after(["b"], a=[], b=["a"], c=["b"]) == [
        "flows[0].start_rules[0].opens.stage: started early, stage 'b' lets 'c' open without"
        " waiting for 'a': if that is too soon, add 'a' to the `after` of 'c'"
    ]


@pytest.mark.parametrize(
    "stages",
    [
        {"a": [], "b": ["a"], "c": ["a", "b"]},  # it names both
        {"a": [], "b": ["a"], "x": ["a"], "c": ["b", "x"]},  # through a third stage
        {"a": [], "b": ["a"], "c": ["b", {"stage": "a", "step": "a_step"}]},  # its author's choice
        {"a": [], "b": ["a"], "c": ["a"]},  # not after b at all
    ],
)
def test_a_later_stage_that_waits_for_the_held_up_work_itself_isnt_warned(
    stages: dict[str, list[Any]],
) -> None:
    assert after(["b"], **stages) == []


def test_the_warning_names_every_later_stage_and_only_the_work_each_misses() -> None:
    [warning] = after(["b"], z=[], a=["z"], x=["z"], b=["a", "x"], c=["b", "x"], d=["c"])
    assert "stage 'b' lets 'c', 'd' open without waiting for 'a':" in warning


def test_two_early_starts_that_open_a_later_stage_together_are_both_warned() -> None:
    """Each alone leaves d closed: the other of its two stages still waits for a."""
    found = after(["b", "c"], a=[], b=["a"], c=["a"], d=["b", "c"])
    assert ["stage 'b' lets 'd'" in found[0], "stage 'c' lets 'd'" in found[1]] == [True, True]


def test_the_advice_counts_on_no_stage_that_may_start_early_itself() -> None:
    """b and c may both start early: a wait added to c alone holds nothing back from d, which c
    opens however early it started."""
    found = after(["b", "c"], a=[], b=["a"], c=["b"], d=["c"])
    assert "stage 'b' lets 'c', 'd' open without waiting for 'a'" in found[0]
    assert found[0].endswith("add 'a' to the `after` of 'c', 'd'")
    # a may be done before x is: waiting for a is no wait for x
    found = after(["a", "b"], x=[], a=["x"], b=["a"], c=["b"])
    assert "stage 'b' lets 'c' open without waiting for 'x', 'a'" in found[1]
    assert found[1].endswith("add 'x', 'a' to the `after` of 'c'")


def some(*of: Any, at_least: int = 1) -> dict[str, Any]:
    return {"any": list(of), "at_least": at_least}


@pytest.mark.parametrize(
    "stages",
    [
        {"b": ["a"], "c": ["b", some("a", "x")]},  # x is enough: no wait for a
        {"b": ["a"], "c": ["b", some("a", "x", "y", at_least=2)]},
        {"b": ["a"], "c": [some("b", "y")], "y": ["a"]},  # either was behind a
        {"b": ["a"], "c": [some("b", "x", "y", at_least=2)], "y": ["a"]},  # two of three were
        {"b": ["a"], "c": ["b"], "y": [some("a", "x")]},
    ],
)
def test_an_any_that_may_go_without_the_held_up_work_is_warned(stages: dict[str, Any]) -> None:
    """0advia on #610: an `any` (issue 547) crashed this, and it isn't a wait for each of it."""
    [warning] = after(["b"], **{"a": [], "x": [], "y": [], **stages})
    assert "stage 'b' lets 'c' open without waiting for 'a':" in warning


@pytest.mark.parametrize(
    "stages",
    [
        {"b": ["a"], "c": ["b", some("a", "x", at_least=2)]},  # all of them
        {"b": ["a"], "c": ["b", some("a", "y")], "y": ["a"]},  # whichever is met, a is done
        {"b": ["a"], "c": ["b", some("a", "x", "y", at_least=2)], "x": ["a"]},  # any two
        {"b": ["a"], "c": [some("b", "x")]},  # it could always open without a
        {"b": [some("a", "x")], "c": ["b"]},  # b itself waits for neither
        {"b": ["a"], "c": ["y", some("b", "x")], "y": ["a"]},  # a is behind y anyway
    ],
)
def test_an_any_whose_ways_all_wait_or_never_did_isnt_warned(stages: dict[str, Any]) -> None:
    assert after(["b"], **{"a": [], "x": [], "y": [], **stages}) == []


def test_a_stage_that_only_may_come_after_an_early_one_blames_the_one_that_matters() -> None:
    """d waits for a only through c: whether b starts early changes nothing for it."""
    found = after(["b", "c"], a=[], x=[], b=["a"], c=["a"], d=["c", some("b", "x")])
    assert len(found) == 1 and "start_rules[1]" in found[0] and "'c' lets 'd'" in found[0]


def test_a_step_that_waits_itself_holds_the_later_stage_back() -> None:
    """Issue 548: b started early still can't end before a, or c's own step waits for a."""
    waits = {"after": ["a"]}
    assert after(["b"], {"b": waits}, a=[], b=["a"], c=["b"]) == []
    assert after(["b"], {"c": waits}, a=[], b=["a"], c=["b"]) == []
    assert after(["b"], {"x": waits}, a=[], b=["a"], x=["b"], c=["x", "b"]) == []
    # not one that may go on without a
    [warning] = after(["b"], {"b": {"after": [some("a", "x")]}}, a=[], x=[], b=["a"], c=["b"])
    assert "lets 'c' open" in warning


def at(stage: str, step: str, **how: Any) -> dict[str, Any]:
    return {"stage": stage, "step": step, **how}


def then(id: str, *waits: Any, **more: Any) -> dict[str, Any]:
    step = {"id": id, "name": id, "performer": {"department": "bd", "level": 1}, **more}
    return step | ({"after": list(waits)} if waits else {})


RULE = {"field": "amount", "op": "gt", "value": 5}


def choice(*steps: Any, otherwise: tuple[Any, ...] = (), **more: Any) -> dict[str, Any]:
    branch = {"label": "Big", "when": RULE, "steps": list(steps)}
    return {
        "key": "size",
        "name": "Size",
        "branches": [branch],
        "otherwise": list(otherwise),
    } | more


def both(*lanes: list[Any]) -> dict[str, Any]:
    return {"key": f"both_{lanes[0][0].get('id', 'x')}", "lanes": list(lanes)}


@pytest.mark.parametrize(
    ("stage", "warned"),
    [
        ([choice(then("c2", "a"))], True),  # the other branch goes round it
        ([choice(then("c2", "a"), mode="all")], True),
        ([choice(then("c2", "a"), otherwise=(then("c3"),))], True),
        ([choice(then("c2", "a"), otherwise=(then("c3", "a"),))], False),  # both wait
        ([choice(then("c2", "a"), otherwise=(then("c3", "x"),))], True),  # not for one
        ([{"key": "both", "lanes": [[then("c2", "a")], [then("c3")]]}], False),
        ([{"key": "both", "lanes": [[choice(then("c2", "a"))], [then("c3")]]}], True),
        # an optional wait in each lane: a case may go round both
        ([{"key": "both", "lanes": [
            [choice(then("c2", "a"))], [choice(then("c3", "a"), key="size2")]]}], True),
        # the same work at different depths: each branch's wait is in other lanes, or in none
        ([choice(then("c2", "a"), otherwise=(both([then("c3", "a")], [then("c4")]),))], False),
        ([choice(then("c2", "a"), otherwise=(both([then("c3")], [then("c4")]),))], True),
        ([choice(both([both([then("c2", "a")], [then("c5")])], [then("c6")]),
                 otherwise=(both([then("c3")], [then("c4", "a")]),))], False),
        # one lane whose every branch waits, beside one that doesn't
        ([both([choice(then("c2", "a"), otherwise=(both([then("c3", "a")], [then("c4")]),))],
               [then("c5")])], False),
        ([both([choice(then("c2", "a"), otherwise=(then("c3"),))], [then("c5")])], True),
        ([then("c2", "a", skip_if=RULE)], False),  # it waits, then asks its rule
        ([then("c2", "a", if_not_met="skip")], False),
        # a button that ends the stage before the step that waits
        ([then("c2", outcomes=[{"id": "on", "label": "On"},
                                       {"id": "end", "label": "End", "to": "@end"}]),
                  then("c3", "a")], True),
    ],
)  # fmt: skip
def test_only_a_wait_the_later_stage_surely_reaches_hides_the_warning(
    stage: list[Any], warned: bool
) -> None:
    """Greptile on #610: c's step that waits for a may be on a branch the case never takes."""
    found = after(["b"], None, {"c": stage}, a=[], x=[], b=["a"], c=["b"])
    assert len(found) == warned
    assert all("stage 'b' lets 'c' open without waiting for 'a':" in w for w in found)


def test_a_stage_after_one_whose_every_branch_waits_waits_too() -> None:
    """d opens once c is done, and no way through c goes round a: neither is too soon."""
    lanes = both([then("c3", "a")], [then("c4")])
    stage = [choice(then("c2", "a"), otherwise=(lanes,))]
    order: dict[str, Any] = {"a": [], "b": ["a"], "c": ["b"], "d": ["c"]}
    assert after(["b"], None, {"c": stage}, **order) == []
    assert len(after(["b"], None, {"c": [choice(then("c2", "a"))]}, **order)) == 1


def test_a_milestone_counts_only_the_waits_before_it() -> None:
    """Greptile on #610: b's second step waits for a, so its first opens c with a still open."""
    more = {"b": [then("b2", "a"), then("b3")]}
    for step, warned in (("b_step", 1), ("b2", 0), ("b3", 0)):
        found = after(["b"], None, more, a=[], b=["a"], c=[at("b", step)])
        assert len(found) == warned, step
        # the same one stage on, and for a step of c that waits
        assert len(after(["b"], None, more, a=[], b=["a"], c=[at("b", step)], d=["c"])) == warned
        assert len(after(["b"], None, more, a=[], b=["a"], c=[some(at("b", step))])) == warned
    assert (
        "stage 'b' lets 'c' open without waiting for 'a':"
        in after(["b"], None, more, a=[], b=["a"], c=[at("b", "b_step")])[0]
    )
    assert after(["b"], None, more, a=[], b=["a"], c=["b"]) == []  # the whole stage


def test_what_a_milestones_stage_waited_for_still_counts() -> None:
    """Only b starts early: x can't, so its milestone comes after a."""
    more = {"x": [then("x2")]}
    assert after(["b"], None, more, a=[], b=["a"], x=["a"], c=["b", at("x", "x_step")]) == []
    [warning] = after(["b"], None, more, a=[], b=["a"], x=["b"], c=[at("x", "x_step")])
    assert "lets 'x', 'c' open" in warning


def test_a_milestone_past_a_wait_only_some_cases_take_is_warned() -> None:
    """The wait must be on every way to the step: not in one branch, or in a lane beside it."""
    branch = {"when": {"initiator_at_least": {"department": "bd", "level": 1}}, "label": "Yes"}
    choice = {"key": "d", "name": "D", "branches": [{**branch, "steps": [then("b2", "a")]}]}
    lanes = {"key": "p", "lanes": [[then("b2", "a")], [then("b3")]]}
    for block, step, warned in (
        (choice, "b4", 1),
        (choice, "b2", 0),
        (lanes, "b3", 1),
        (lanes, "b2", 0),
        (lanes, "b4", 0),  # the lanes join first
    ):
        found = after(["b"], None, {"b": [block, then("b4")]}, a=[], b=["a"], c=[at("b", step)])
        assert len(found) == warned, (block["key"], step)


def test_a_milestone_that_its_stages_end_also_meets_counts_no_wait_the_stage_may_miss() -> None:
    """b may end by its first step's button, before b2 waited for a."""
    out = {"outcomes": [{"id": "ok", "label": "OK"}, {"id": "x", "label": "X", "to": "@end"}]}
    more = {"b": [then("b2", "a")]}

    def found(**how: Any) -> int:
        return len(after(["b"], {"b": out}, more, a=[], b=["a"], c=[at("b", "b2", **how)]))

    assert found(needs="ended") == 1


def test_a_field_a_stage_of_an_any_fills_is_still_named() -> None:
    doc = draft(STAGE_RULE)
    doc["flows"][0]["stages"][1]["after"] = [some("bd")]
    doc["flows"][0]["stages"][1]["tasks"][0]["show"] = ["noc_no"]
    [warning] = start_rule_warnings(WorkflowV1.model_validate(doc))
    assert "can start before 'noc_no' is filled" in warning.message

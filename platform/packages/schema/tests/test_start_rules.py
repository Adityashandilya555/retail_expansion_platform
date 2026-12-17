"""Start rules (#394): who may start an on-demand step, or a held-up stage early, on one case."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.semantics import start_rule_warnings

WHO = [{"department": "legal", "level": 2}]
DRAFT: dict[str, Any] = {
    "schema_version": 6,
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

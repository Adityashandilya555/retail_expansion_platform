"""Rule tables (issue 228): the validator's checks of a table, its rule steps and their readers."""

import copy
from typing import Any

import pytest

from zm_schema import migrate, validate
from zm_schema.conditions import evaluate
from zm_schema.models import RuleOutputRule, RuleTable, WorkflowV1
from zm_schema.rules import table_problems, uses

from .conftest import load_valid


@pytest.fixture
def doc() -> dict[str, Any]:
    return load_valid("rule_tables")


def table(d: dict[str, Any]) -> dict[str, Any]:
    return d["rules"]["approver_matrix"]


def stage(d: dict[str, Any]) -> list[Any]:
    return d["flows"][0]["stages"][0]["tasks"]


def messages(d: dict[str, Any]) -> list[str]:
    return [str(e) for e in validate(d)]


def test_unique_overlapping_rows_are_an_error_naming_both(doc: dict[str, Any]) -> None:
    """North/IT/12 L matches row 1 and the catch-all: with `unique` that is an error."""
    table(doc)["hit"] = "unique"
    found = messages(doc)
    assert "rules.approver_matrix.rows[1]: rows 1 and 2 overlap" in found[0]
    assert any(m.startswith("rules.approver_matrix.rows[2]: rows 1 and 3 overlap") for m in found)
    assert any(m.startswith("rules.approver_matrix.rows[2]: rows 2 and 3 overlap") for m in found)


def test_unique_rows_that_meet_only_at_an_open_bound_do_not_overlap(doc: dict[str, Any]) -> None:
    t = table(doc)
    t["hit"] = "unique"
    # no default row below: confirm's approval goes to a fixed level instead
    stage(doc)[1]["approval"]["chain"][0]["approver"] = {"department": "finance", "level": 2}
    t["rows"] = [
        {
            "when": [{"op": "any"}, {"op": "any"}, {"op": "gt", "value": 10}],
            "then": {"level": "finance__L3"},
        },
        {
            "when": [{"op": "any"}, {"op": "any"}, {"op": "lte", "value": 10}],
            "then": {"level": "finance__L2"},
        },
        {
            "when": [{"op": "eq", "value": "north"}, {"op": "in", "value": ["it"]}, {"op": "any"}],
            "then": {"level": "finance__L1"},
        },
    ]
    found = messages(doc)
    # row 3 (north, it, any amount) meets both others; 1 and 2 never meet
    assert found == [
        "rules.approver_matrix.rows[2]: rows 1 and 3 overlap: a case can match both (hit unique)",
        "rules.approver_matrix.rows[2]: rows 2 and 3 overlap: a case can match both (hit unique)",
    ]
    t["rows"][2]["when"][1] = {
        "op": "not_in",
        "value": ["it", "retail"],
    }  # a select's options: none left
    assert messages(doc) == []


def test_a_shadowed_row_in_a_first_table_is_a_warning_not_an_error(doc: dict[str, Any]) -> None:
    t = table(doc)
    t["rows"] = [t["rows"][2], t["rows"][0]]  # the catch-all first: row 2 is never reached
    assert validate(doc) == []
    model = RuleTable.model_validate(t)
    fields = migrate(doc).fields
    [problem] = table_problems(model, fields, {"finance__L2", "finance__L3"})
    assert problem.warning and problem.path == "rows[1]"
    assert problem.message == "row 2 is never reached: row 1 matches every case it does"


def test_inputs_must_be_filled_before_the_rule_step(doc: dict[str, Any]) -> None:
    doc["fields"]["budget"] = {"type": "number", "label": "Budget"}
    doc["forms"]["confirm"] = {
        "sections": [{"key": "c", "title": "C", "rows": [[{"field": "budget"}]]}]
    }
    stage(doc)[1]["form"] = "confirm"  # budget is filled by the task after the rule step
    table(doc)["inputs"].append("budget")
    for row in table(doc)["rows"]:
        row["when"].append({"op": "any"})
    assert messages(doc) == [
        "flows[0].stages[0].tasks[0].rule: input 'budget' of 'approver_matrix' is filled after"
        " this step"
    ]


def test_a_reader_needs_the_rule_step_before_it(doc: dict[str, Any]) -> None:
    rule_step = stage(doc).pop(0)
    stage(doc).insert(1, rule_step)  # after the approval, before the decision
    assert messages(doc) == [
        "flows[0].stages[0].tasks[0].approval.chain[0].approver.rule: no step looks up rule"
        " table 'approver_matrix' before this approval"
    ]
    stage(doc).append(stage(doc).pop(1))  # and after the decision too
    assert messages(doc)[1] == (
        "flows[0].stages[0].tasks[1].branches[0].when.rule: no step looks up rule table"
        " 'approver_matrix' before this point"
    )


def test_a_rule_approver_needs_a_group_output_and_a_reader_a_value_it_can_give(
    doc: dict[str, Any],
) -> None:
    approval = stage(doc)[1]["approval"]["chain"][0]["approver"]
    approval["output"] = "nope"
    branch = stage(doc)[2]["branches"][0]["when"]
    branch["is"] = "finance__L9"
    assert messages(doc) == [
        "flows[0].stages[0].tasks[1].approval.chain[0].approver.output: 'nope' is not a group"
        " output of 'approver_matrix'",
        "flows[0].stages[0].tasks[2].branches[0].when.is: 'finance__L9' is not a department"
        " level or role group, e.g. finance__L3",
    ]


def test_cells_and_outputs_are_typed_and_feel_safe(doc: dict[str, Any]) -> None:
    rows = table(doc)["rows"]
    rows[0]["when"][0] = {"op": "gt", "value": 3}  # region is a select
    rows[0]["when"][2] = {"op": "eq", "value": "lots"}  # amount is a number
    rows[1]["then"] = {"level": "nobody__L1"}
    rows[2]["then"] = {}
    found = messages(doc)
    assert found == [
        "rules.approver_matrix.rows[0].when[0]: 'gt' doesn't suit a select field: use any, eq,"
        " ne, in, not_in",
        "rules.approver_matrix.rows[0].when[2]: 'eq' on a number field needs a number",
        "rules.approver_matrix.rows[1].then.level: 'nobody__L1' is not a department level or role"
        " group, e.g. finance__L3",
        "rules.approver_matrix.rows[2].then: give every output: level",
    ]
    doc["fields"]["note"] = {"type": "text", "label": "Note"}
    doc["forms"]["request"]["sections"][0]["rows"].append([{"field": "note"}])
    table(doc)["inputs"].append("note")
    for row in rows:
        row["when"].append({"op": "any"})
    rows[0]["when"][3] = {"op": "eq", "value": 'say "hi"'}
    rows[1]["then"] = {"level": "finance__L2"}
    rows[2]["then"] = {"level": "finance__L2"}
    rows[0]["when"][0] = {"op": "any"}
    rows[0]["when"][2] = {"op": "any"}
    assert messages(doc) == ["rules.approver_matrix.rows[0].when[3]: a value can't hold \" or \\"]


def test_an_input_named_like_a_feel_word_or_an_unknown_field_is_refused(
    doc: dict[str, Any],
) -> None:
    doc["fields"]["between"] = {"type": "number", "label": "Between"}
    doc["forms"]["request"]["sections"][0]["rows"].append([{"field": "between"}])
    table(doc)["inputs"][2] = "between"
    assert messages(doc) == [
        "rules.approver_matrix.inputs[2]: 'between' is a FEEL word: rename the field"
    ]
    table(doc)["inputs"][2] = "nope"
    assert messages(doc) == ["rules.approver_matrix.inputs[2]: unknown field 'nope'"]


def test_an_unknown_table_and_a_rule_step_id_taken_are_refused(doc: dict[str, Any]) -> None:
    stage(doc)[0]["id"] = "confirm"
    stage(doc).insert(0, {"id": "other", "name": "Other", "rule": "nope"})
    found = messages(doc)
    assert "flows[0].stages[0].tasks[0].rule: unknown rule table 'nope'" in found
    assert any(m.startswith("flows[0].stages[0].tasks[2].id: task id 'confirm'") for m in found)


def test_a_document_without_rules_dumps_as_before(doc: dict[str, Any]) -> None:
    """Additive: no `rules` key, no change to the document (no schema version bump)."""
    minimal = load_valid("minimal")
    assert "rules" not in migrate(minimal).model_dump(mode="json", exclude_unset=True)
    assert isinstance(migrate(doc), WorkflowV1)


def test_evaluate_reads_the_variable_the_rule_step_sets() -> None:
    cond = RuleOutputRule.model_validate(
        {"rule": "approver_matrix", "output": "level", "is": "finance__L3"}
    )
    assert evaluate(cond, {"approver_matrix__level": "finance__L3"}, {})
    assert not evaluate(cond, {"approver_matrix__level": "finance__L2"}, {})
    assert not evaluate(cond, {}, {})


def test_uses_lists_every_reader_but_the_table_itself(doc: dict[str, Any]) -> None:
    assert uses(doc, "approver_matrix") == [
        "/flows/0/stages/0/tasks/0",
        "/flows/0/stages/0/tasks/1/approval/chain/0/approver",
        "/flows/0/stages/0/tasks/2/branches/0/when",
    ]
    assert uses(copy.deepcopy(doc), "nope") == []


def test_an_input_of_a_type_no_cell_tests_is_an_error_not_a_crash(doc: dict[str, Any]) -> None:
    """A date input is reported once; its cells aren't checked against ops it has none of."""
    doc["fields"]["start"] = {"type": "date", "label": "Start"}
    t = table(doc)
    t["inputs"].append("start")
    for row in t["rows"]:
        row["when"].append({"op": "gt", "value": 1})
    assert "rules.approver_matrix.inputs[3]: a rule table can't test a date field" in messages(doc)


def test_a_table_that_picks_an_approver_needs_a_default_row(doc: dict[str, Any]) -> None:
    """Its group is the engine's candidate groups, which can't be empty: no match falls back to
    the row whose every cell is `any`."""
    table(doc)["rows"].pop()
    assert messages(doc) == [
        "flows[0].stages[0].tasks[1].approval.chain[0].approver.rule: 'approver_matrix' picks an"
        " approver: give it a default row, every cell 'any'"
    ]


def test_zm_row_is_reserved_for_the_matched_row(doc: dict[str, Any]) -> None:
    t = table(doc)
    t["outputs"].append({"key": "zm_row", "type": "number"})
    for row in t["rows"]:
        row["then"]["zm_row"] = 42
    assert "rules.approver_matrix.outputs[1].key: 'zm_row' is reserved for the matched row" in (
        messages(doc)
    )

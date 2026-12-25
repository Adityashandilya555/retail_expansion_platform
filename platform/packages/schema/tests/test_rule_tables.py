"""Rule tables (issue 228): the validator's checks of a table, its rule steps and their readers."""

import copy
import itertools
import random
import warnings
from typing import Any

import pytest

from zm_schema import migrate, validate
from zm_schema.conditions import evaluate
from zm_schema.missing import missing_values
from zm_schema.models import RuleOutputRule, RuleTable, WorkflowV1
from zm_schema.paths import _hits
from zm_schema.rules import collected, gaps, places, table_problems, uses
from zm_schema.semantics import table_warnings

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
    wf = migrate(doc)
    [problem] = table_problems(model, wf.fields, wf.org)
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
    """A date range is reported once; its cells aren't checked against ops it has none of."""
    doc["fields"]["start"] = {"type": "date_range", "label": "Start"}
    t = table(doc)
    t["inputs"].append("start")
    for row in t["rows"]:
        row["when"].append({"op": "gt", "value": 1})
    assert "rules.approver_matrix.inputs[3]: a rule table can't test a date_range field" in (
        messages(doc)
    )


def test_a_table_that_picks_an_approver_needs_a_default_row(doc: dict[str, Any]) -> None:
    """Its group is the engine's candidate groups, which can't be empty: no match falls back to
    the row whose every cell is `any`."""
    table(doc)["rows"].pop()
    assert messages(doc) == [
        "flows[0].stages[0].tasks[1].approval.chain[0].approver.rule: 'approver_matrix' picks an"
        " approver: give it a default row, every cell 'any', or who to ask (`ask`)"
    ]


def test_zm_row_is_reserved_for_the_matched_row(doc: dict[str, Any]) -> None:
    t = table(doc)
    t["outputs"].append({"key": "zm_row", "type": "number"})
    for row in t["rows"]:
        row["then"]["zm_row"] = 42
    assert "rules.approver_matrix.outputs[1].key: 'zm_row' is reserved for the matched row" in (
        messages(doc)
    )


# --- issue 498: dates, people, what no row covers, who is asked ----------------------------------


def gaps_in(doc: dict[str, Any]) -> list[str]:
    assert messages(doc) == []
    fix = ": add a row, a default row (every cell 'any') or who to ask (`ask`)"
    found = [e for e in table_warnings(migrate(doc)) if e.path == "rules.t.rows"]
    assert all(e.message.startswith("no row covers ") and e.message.endswith(fix) for e in found)
    return [e.message.removeprefix("no row covers ").removesuffix(fix) for e in found]


def lone(doc: dict[str, Any], inputs: list[str], *whens: list[Any], **more: Any) -> dict[str, Any]:
    """The fixture with a second table `t` nothing reads, a row per `whens`."""
    rows = [{"when": w, "then": {"band": f"b{i}"}} for i, w in enumerate(whens)]
    outputs = [{"key": "band", "type": "text"}]
    doc["rules"]["t"] = {"name": "T", "inputs": inputs, "outputs": outputs, "rows": rows} | more
    return doc["rules"]["t"]


def c(op: str = "any", value: Any = None) -> dict[str, Any]:
    return {"op": op} if value is None else {"op": op, "value": value}


def test_the_draft_names_the_combination_no_row_covers(doc: dict[str, Any]) -> None:
    """The acceptance criterion: region × amount with no row for North above 50 L."""
    lakh50 = c("lte", 5_000_000)
    t = lone(doc, ["region", "amount"], [c("eq", "south"), c()], [c("eq", "north"), lakh50])
    assert gaps_in(doc) == ["Region North, Amount (INR) above 5,000,000"]
    # somebody to ask, or a default row, settles it
    t["ask"] = {"department": "finance", "level": 2}
    assert gaps_in(doc) == []
    del t["ask"]
    t["rows"].append({"when": [c(), c()], "then": {"band": "rest"}})
    assert gaps_in(doc) == []


def test_dates_are_an_input_and_days_have_no_gap_between_them(doc: dict[str, Any]) -> None:
    doc["fields"]["signed"] = {"type": "date", "label": "Signed on"}
    t = lone(
        doc,
        ["signed"],
        [c("between", ["2026-04-01", "2027-03-31"])],
        [c("on_or_after", "2027-04-01")],  # the day after: nothing in between
    )
    assert gaps_in(doc) == ["Signed on up to 2026-03-31"]
    t["rows"][0]["when"] = [c("before", "2027-03-31")]
    assert gaps_in(doc) == ["Signed on 2027-03-31"]
    t["rows"][0]["when"] = [c("between", ["2027-03-31", "2026-04-01"])]
    t["rows"][1]["when"] = [c("after", "31/03/2027")]
    assert messages(doc) == [
        "rules.t.rows[0].when[0]: 'between' needs low <= high",
        "rules.t.rows[1].when[0]: 'after' on a date field needs a date as YYYY-MM-DD",
    ]


def test_whoever_started_the_case_or_a_picked_person_is_an_input(doc: dict[str, Any]) -> None:
    doc["fields"]["owner"] = {"type": "user", "label": "Site owner"}
    finance_up = {"department": "finance", "level": 2, "or_above": True}
    t = lone(
        doc,
        ["initiator", "owner"],
        [c("is", finance_up), c()],
        [c("is", {"department": "bd"}), c()],
        [c(), c("is", {"level": 1})],
    )
    assert gaps_in(doc) == [
        "whoever started it in Finance L1 or Management, Site owner in Finance L2 or Finance L3"
        " or Management L2"
    ]
    t["hit"] = "unique"  # someone in Finance and BD would match two rows
    assert messages(doc) == [
        "rules.t.hit: someone in two departments can match two rows: use hit first"
    ]
    t["hit"] = "first"
    for wrong, why in (
        (c("is", {"department": "legal"}), "no such department, level or region"),
        (c("is", {}), "'is' needs a department, a level or a region"),
        (c("eq", "finance"), "'eq' doesn't suit a user field"),
    ):
        t["rows"][0]["when"][0] = wrong
        assert len(messages(doc)) == 1 and why in messages(doc)[0], messages(doc)
    t["rows"][0]["when"][0] = c()
    doc["fields"]["owner"]["multiple"] = True
    assert "'owner' can hold several" in messages(doc)[0]


def test_regions_are_part_of_a_membership_only_when_a_row_asks(doc: dict[str, Any]) -> None:
    doc["org"]["regions"] = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    lone(
        doc,
        ["initiator"],
        [c("is", {"department": "finance"})],
        [c("is", {"department": "management"})],
        [c("is", {"department": "bd", "region": "west"})],
    )
    assert gaps_in(doc) == [
        "whoever started it in Business development L1 (no region) or Business development L1"
        " (East)"
    ]


def test_who_is_asked_exists_and_stands_in_for_an_approver_tables_default_row(
    doc: dict[str, Any],
) -> None:
    table(doc)["rows"].pop()
    table(doc)["ask"] = {"department": "finance", "level": 9}
    assert messages(doc) == ["rules.approver_matrix.ask.level: department 'finance' has no level 9"]
    table(doc)["ask"]["level"] = 2
    assert messages(doc) == []


@pytest.mark.parametrize("seed", range(40))
def test_a_combination_is_named_exactly_when_no_row_matches_it(
    doc: dict[str, Any], seed: int
) -> None:
    """Against brute force: over every value a small table can hold, one is in a leftover piece
    exactly when no row matches it."""
    rng = random.Random(seed)
    cells = {
        "region": [c(), c("eq", "north"), c("ne", "north"), c("in", ["north", "south"])],
        "stars": [c(), c("lte", 2), c("gt", 2), c("between", [2, 4]), c("eq", 5)],
        "initiator": [
            c(),
            c("is", {"department": "finance"}),
            c("is", {"level": 2, "or_above": True}),
        ],
    }
    doc["fields"]["stars"] = {"type": "rating", "label": "Stars"}
    rows = [[rng.choice(v) for v in cells.values()] for _ in range(rng.randint(1, 6))]
    t = lone(doc, list(cells), *rows)
    model = migrate(doc)
    table_, people = model.rules["t"], places(model.org)
    found = 0
    for region, stars, who in itertools.product(("north", "south"), range(1, 6), people):
        value = (region, stars, {"department": who[0], "level": who[1]})
        found += not any(all(map(_hits, r["when"], value)) for r in t["rows"])
    default = any(all(x["op"] == "any" for x in r) for r in rows)
    said = gaps(table_, model.fields, model.org)
    assert bool(said) == (found > 0), (rows, said)
    assert not (default and said)


def crowded(doc: dict[str, Any], *last: list[Any]) -> dict[str, Any]:
    """Table `t`: 60 random rows on four amounts, then `last`; more pieces than the check
    keeps when it takes them in order."""
    rng = random.Random(1)
    keys = [f"n{i}" for i in range(4)]
    doc["fields"] |= {k: {"type": "number", "label": k.upper()} for k in keys}

    def wide() -> dict[str, Any]:
        low = rng.randint(0, 300)
        return c("between", [low, low + rng.randint(200, 700)])

    return lone(doc, keys, *([wide() for _ in keys] for _ in range(60)), *last)


def test_a_large_table_whose_last_rows_cover_everything_has_no_gaps(doc: dict[str, Any]) -> None:
    """The review of issue 498: the check gave up on it halfway and said it had gaps."""
    rest = [c()] * 3
    t = crowded(doc, [c("lt", 500), *rest], [c("gte", 500), *rest])
    assert gaps_in(doc) == []
    t["rows"][-1]["when"][0] = c("gt", 500)  # the 60 rows leave most of 500 itself
    model = migrate(doc)
    found = gaps(model.rules["t"], model.fields, model.org)
    assert found and all(g.startswith("N0 500") for g in found[:5])


def test_a_table_too_large_to_check_is_not_said_to_have_gaps(doc: dict[str, Any]) -> None:
    t = crowded(doc)
    model = migrate(doc)
    assert gaps(model.rules["t"], model.fields, model.org) is None
    assert messages(doc) == []
    [said] = [e.message for e in table_warnings(model) if e.path == "rules.t.rows"]
    assert said.startswith("the table is too large to check") and "no row covers " not in said
    t["ask"] = {"department": "finance", "level": 2}
    assert not [e for e in table_warnings(migrate(doc)) if e.path == "rules.t.rows"]


def test_a_limit_that_is_not_a_number_is_left_out_of_what_an_input_can_hold(
    doc: dict[str, Any],
) -> None:
    """Issue 480 lets `min` and `max` name another field, whose value isn't known here."""
    limits = {"min": 0, "max": 100}
    doc["fields"]["area"] = {"type": "number", "label": "Area", "validate": limits}
    doc["fields"]["share"] = {"type": "percent", "label": "Share", "validate": limits}
    lone(doc, ["area", "share"], [c("lte", 50), c()])
    model = migrate(doc)
    assert gaps(model.rules["t"], model.fields, model.org) == ["Area above 50 up to 100"]
    for key in ("area", "share"):
        checks = model.fields[key].validate_
        assert checks is not None
        object.__setattr__(checks, "max", {"field": "amount"})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # pydantic: not a number
        assert gaps(model.rules["t"], model.fields, model.org) == ["Area above 50"]


def test_a_draft_that_reads_an_output_its_table_lost_is_still_checked(doc: dict[str, Any]) -> None:
    """Greptile on #620: with `ask` too, the bad reference is told, and nothing breaks on it."""
    from zm_schema.paths import paths

    t = table(doc)
    t["outputs"].append({"key": "fast", "type": "yes_no"})
    for row in t["rows"]:
        row["then"]["fast"] = True
    t["ask"] = {"department": "finance", "level": 2}
    reads = {"rule": "approver_matrix", "output": "fast", "is": True}
    stage(doc)[1]["skip_if"] = reads
    assert messages(doc) == [] and paths(doc)
    t["outputs"][-1]["key"] = "quick"
    assert any("fast" in m for m in messages(doc))
    assert paths(doc)


def test_a_fractional_bound_on_a_rating_ends_on_the_next_whole_star(doc: dict[str, Any]) -> None:
    doc["fields"]["stars"] = {"type": "rating", "label": "Stars"}
    t = lone(doc, ["stars"], [c("lte", 3)], [c("gt", 2.5)], hit="unique")
    overlap = ["rules.t.rows[1]: rows 1 and 2 overlap: a case can match both (hit unique)"]
    assert messages(doc) == overlap  # 3 matches both
    t["rows"][1]["when"] = [c("gte", 2.5)]
    assert messages(doc) == overlap
    t["rows"][0]["when"] = [c("lt", 2.5)]
    assert gaps_in(doc) == []  # up to 2, and from 3
    t["rows"][0]["when"] = [c("lte", 1.5)]
    assert gaps_in(doc) == ["Stars 2"]


def test_the_calendars_ends_are_days_like_any_other(doc: dict[str, Any]) -> None:
    doc["fields"]["signed"] = {"type": "date", "label": "Signed on"}
    t = lone(doc, ["signed"], [c("on_or_before", "9999-12-31")])
    assert gaps_in(doc) == []  # there is no day after it to name
    t["rows"][0]["when"] = [c("on_or_after", "0001-01-01")]
    assert gaps_in(doc) == []


@pytest.mark.parametrize("taken", ["pick_approver__ask", "pick_approver_gw"])
def test_a_steps_id_cant_be_one_an_asking_rule_step_adds(doc: dict[str, Any], taken: str) -> None:
    task = next(t for s in doc["flows"][0]["stages"] for t in s["tasks"] if "rule" not in t)
    task["id"] = taken
    assert not any("reserved" in m for m in messages(doc))  # the table asks nobody
    table(doc)["ask"] = {"department": "finance", "level": 2}
    assert any(
        m.endswith(f"'{taken}' is reserved for rule step 'pick_approver': pick another id")
        for m in messages(doc)
    )


# ── tables that collect every matching row (issue 557) ──


def licences(doc: dict[str, Any], hit: str = "collect", **more: Any) -> dict[str, Any]:
    """`doc` with a table over the start form's region and amount that fills `papers`, then a
    step that asks for those documents."""
    pdf = {"accept": ["pdf"], "max_mb": 5}
    names = ("fssai", "fire", "lift")
    doc["fields"] |= {n: {"type": "document", "label": n, "document": pdf} for n in names}
    doc["fields"] |= {
        "papers": {
            "type": "multi_select",
            "label": "Papers",
            "options": [{"id": n, "label": n} for n in names],
        },
        "score": {"type": "number", "label": "Score"},
    }
    rows = [[{"field": n}] for n in names]
    doc["forms"]["licences"] = {"sections": [{"key": "l", "title": "Licences", "rows": rows}]}
    whens = [[c(), c()], [c("eq", "north"), c()], [c(), c("gt", 5000)]]
    if hit == "collect":
        out, into, given = {"key": "paper", "type": "text"}, "papers", names
    else:
        out, into, given = {"key": "points", "type": "number"}, "score", (3, 8, 5)
    doc["rules"]["found"] = {
        "name": "Found",
        "inputs": ["region", "amount"],
        "outputs": [out],
        "hit": hit,
        "into": into,
        "rows": [{"when": w, "then": {out["key"]: x}} for w, x in zip(whens, given, strict=True)],
        **more,
    }
    finance = {"department": "finance", "level": 1}
    steps = [{"id": "find", "name": "Find", "rule": "found"}]
    if hit == "collect":
        steps.append({"id": "licences", "name": "Licences", "performer": finance,
                      "form": "licences", "documents_from": "papers"})  # fmt: skip
    doc["flows"][0]["stages"][0]["tasks"][:0] = steps
    return doc


@pytest.mark.parametrize("hit", ["collect", "sum", "highest", "lowest", "count"])
def test_a_collecting_table_fills_a_field_later_steps_read(doc: dict[str, Any], hit: str) -> None:
    assert messages(licences(doc, hit)) == []
    into = "papers" if hit == "collect" else "score"
    stage(doc)[-2]["show"] = [into]  # filled by the rule step, so it can be shown
    assert messages(doc) == []


def test_what_the_matched_rows_give() -> None:
    def give(hit: str, *values: Any) -> Any:
        table = {"hit": hit, "rows": [{"then": {"x": v}} for v in values]}
        return collected(table, range(1, len(values) + 1))

    assert give("collect", "b", "a", "b") == ["b", "a"]  # row order, each once
    assert give("sum", 3, 8, 5) == 16
    assert give("sum", 0.1, 0.2) == 0.3
    assert (give("highest", 3, 8, 5), give("lowest", 3, 8, 5), give("count", 3, 8)) == (8, 3, 2)
    assert [give(h) for h in ("collect", "sum", "count", "highest", "lowest")] == [
        [], 0, 0, None, None,
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("hit", "change", "said"),
    [
        ("collect", {"into": None}, "into: hit collect needs `into`"),
        ("collect", {"into": "nope"}, "into: unknown field 'nope'"),
        ("sum", {"into": "papers"}, "into: hit sum fills a number or currency or percent field"),
        ("sum", {"into": "amount"}, "into: 'amount' is an input of this table too"),
        ("sum", {"hit": "first"}, "into: hit first gives its outputs"),
        ("sum", {"hit": "collect", "into": "papers"}, "outputs[0].type: hit collect needs a text"),
        (
            "collect",
            {"hit": "highest", "into": "score"},
            "outputs[0].type: hit highest needs a num",
        ),
    ],
)
def test_a_collecting_table_names_a_field_its_result_fits(
    doc: dict[str, Any], hit: str, change: dict[str, Any], said: str
) -> None:
    licences(doc, hit)["rules"]["found"] |= change
    assert any(m.startswith(f"rules.found.{said}") for m in messages(doc)), messages(doc)


def test_a_collecting_table_has_one_output_and_gives_the_fields_options(
    doc: dict[str, Any],
) -> None:
    found = licences(doc)["rules"]["found"]
    found["rows"][1]["then"]["paper"] = "noc"
    assert messages(doc) == ["rules.found.rows[1].then.paper: 'noc' is not an option of 'papers'"]
    found["rows"][1]["then"]["paper"] = "fire"
    found["outputs"].append({"key": "more", "type": "text"})
    for row in found["rows"]:
        row["then"]["more"] = "x"
    assert messages(doc) == [
        "rules.found.outputs: hit collect takes one output: use a table for each"
    ]


def test_readers_take_the_field_not_the_output_and_each_item_cant_fill_it(
    doc: dict[str, Any],
) -> None:
    licences(doc)
    doc["fields"]["regions"] = doc["fields"]["papers"]
    doc["forms"][doc["flows"][0]["start"]["form"]]["sections"][0]["rows"] += [
        [{"field": "regions"}]
    ]
    steps = stage(doc)
    steps[1]["skip_if"] = {"rule": "found", "output": "paper", "is": "fire"}
    steps[1]["approval"] = {"chain": [{"approver": {"rule": "found", "output": "paper"}}]}
    again = {"id": "again", "name": "Again", "rule": "found"}
    steps.append({"key": "each", "for_each": "regions", "steps": [again]})
    found = "\n".join(messages(doc))
    assert "skip_if.rule: 'found' puts its result in the field 'papers': test that field" in found
    assert "'found' gives a list, not one approver" in found
    assert "a rule table that fills a field can't run inside a for-each" in found


def test_only_what_has_no_result_without_a_match_warns_of_gaps(doc: dict[str, Any]) -> None:
    """Issue 498's warnings: an empty list, 0 and a count of 0 are answers."""
    for hit, warns in (("collect", 0), ("sum", 0), ("count", 0), ("highest", 1), ("lowest", 1)):
        d = licences(copy.deepcopy(doc), hit)
        d["rules"]["found"]["rows"].pop(0)  # the row that always matches
        found = [w for w in table_warnings(migrate(d)) if "found" in w.path]
        assert bool(found) == bool(warns), (hit, found)
    # rows that overlap are the point: none is a problem
    assert table_warnings(migrate(licences(doc, "sum"))) == []


def test_documents_from_names_documents_of_the_steps_own_form(doc: dict[str, Any]) -> None:
    at = "flows[0].stages[0].tasks[1].documents_from"
    licences(doc)["forms"]["licences"]["sections"][0]["rows"].pop()
    assert messages(doc) == [
        f"{at}: option 'lift' of 'papers' is not a document field on this form"
    ]
    stage(doc)[1]["documents_from"] = "region"
    assert messages(doc) == [f"{at}: 'region' is not a multi_select field with its own options"]


def test_a_document_the_list_may_not_name_may_be_missing_later(doc: dict[str, Any]) -> None:
    """Issue 488's check: a later step that shows it is told, one that runs only for it isn't."""
    licences(doc)["rules"]["found"]["rows"].pop(0)
    last = {"id": "last", "name": "Last", "performer": {"department": "finance", "level": 1}}
    stage(doc).append(last | {"show": ["fire", "papers"]})
    found = [e for e in missing_values(migrate(doc)) if "show" in e.path]
    assert [e.path.rsplit(".", 1)[1] for e in found] == ["show[0]"]
    assert "'papers' doesn't name it" in found[0].message
    stage(doc)[-1]["skip_if"] = {"not": {"field": "papers", "op": "contains", "value": "fire"}}
    assert [e for e in missing_values(migrate(doc)) if "show" in e.path] == []


def test_the_highest_of_nothing_may_be_missing(doc: dict[str, Any]) -> None:
    licences(doc, "highest")["rules"]["found"]["rows"].pop(0)
    last = {"id": "last", "name": "Last", "performer": {"department": "finance", "level": 1}}
    stage(doc).append(last | {"show": ["score"]})
    (found,) = [e for e in missing_values(migrate(doc)) if "show" in e.path]
    assert "no row of rule table 'found' may match" in found.message
    doc["rules"]["found"]["hit"] = "sum"
    assert [e for e in missing_values(migrate(doc)) if "show" in e.path] == []

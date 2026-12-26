"""Typed rule conditions (#214): validation, the Python evaluator against the shared vectors, the
engine encoding of list values, and the v1 → v2 rule migration."""

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from zm_schema import migrate, validate
from zm_schema.conditions import certain, engine_value, evaluate, from_v1, today_in
from zm_schema.models import Condition
from zm_schema.versioning import upgrade

HERE = Path(__file__).parent
VECTORS = json.loads((HERE / "condition_vectors.json").read_text())
TODAY = json.loads((HERE / "today_vectors.json").read_text())["vectors"]
TYPES = {k: f["type"] for k, f in VECTORS["fields"].items()}
CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)


@pytest.mark.parametrize("v", VECTORS["vectors"], ids=lambda v: v["name"])
def test_the_evaluator_matches_every_vector(v: dict[str, Any]) -> None:
    cond = CONDITION.validate_python(v["condition"])
    assert evaluate(cond, v["values"], TYPES, VECTORS["levels"]) is v["expected"]
    # the same values as the engine holds them (comma-wrapped lists, a document's key), but for
    # line_items rows: the engine holds only their `_sum` and `_count` (test_deploy.py)
    engine = {
        k: x if TYPES.get(k) == "line_items" else engine_value(x) for k, x in v["values"].items()
    }
    assert evaluate(cond, engine, TYPES, VECTORS["levels"]) is v["expected"]


@pytest.mark.parametrize("v", TODAY, ids=lambda v: v["name"])
def test_a_date_is_compared_with_today_where_the_client_is(v: dict[str, Any]) -> None:
    """Issue 497; conditions.test.ts holds the browser to the same moments."""
    cond = CONDITION.validate_python(v["condition"])
    today = today_in(v["zone"], datetime.fromisoformat(v["now"]))
    assert evaluate(cond, v["values"], {"expiry": "date"}, None, today) is v["expected"]


def test_a_rule_on_today_is_never_answered_without_the_date() -> None:
    rule = CONDITION.validate_python({"field": "expiry", "op": "before", "value": "today"})
    types = {"expiry": "date"}
    with pytest.raises(ValueError, match="today's date"):
        evaluate(rule, {"expiry": "2026-01-01"}, types)
    assert certain(rule, {"expiry": "2026-01-01"}, types) is None  # never widens access
    # a text field that says "today" is only that
    text = CONDITION.validate_python({"field": "note", "op": "eq", "value": "today"})
    assert evaluate(text, {"note": "today"}, {"note": "text"}) is True


def test_lists_and_documents_reach_the_engine_as_strings() -> None:
    doc = {"key": "c/k.pdf", "sha256": "0" * 64, "name": "k.pdf"}
    assert engine_value(["a", "b"]) == ",a,b,"
    assert engine_value([]) == ",,"
    assert engine_value({"gst": "yes", "pan": "no", "cin": "yes"}) == ",cin,gst,"
    assert engine_value(doc) == "c/k.pdf"
    # line_items and an address stay with us: the engine knows only that there is one (issue 492)
    assert engine_value([{"label": "Rent", "amount": 1}]) == "filled"
    assert engine_value({"text": "Andheri", "lat": 1.0}) == "filled"
    assert engine_value({"text": ""}) is None
    assert engine_value(5) == 5


# ── validation ──────────────────────────────────────────────────────────────


def _with_rule(minimal: dict[str, Any], *, skip_if: Any = None, when: Any = None) -> list[Any]:
    doc = copy.deepcopy(minimal)
    doc["fields"]["city"] = {
        "type": "select",
        "label": "City",
        "options": [{"id": "mumbai", "label": "Mumbai"}, {"id": "a,b", "label": "Odd"}],
    }
    doc["fields"]["tags"] = {
        "type": "multi_select",
        "label": "Tags",
        "options": [{"id": "x", "label": "X"}, {"id": "y", "label": "Y"}],
    }
    doc["fields"]["area"] = {"type": "number", "label": "Area"}
    doc["fields"]["opened"] = {"type": "date", "label": "Opened"}
    doc["fields"]["capex"] = {"type": "line_items", "label": "Capex"}
    doc["fields"]["fees"] = {"type": "line_items", "label": "Fees"}
    doc["fields"]["fees_sum"] = {"type": "number", "label": "Fees total"}
    doc["forms"]["site_start"]["sections"][0]["rows"] += [
        [{"field": "city"}],
        [{"field": "tags"}],
        [{"field": "area"}],
        [{"field": "opened"}],
        [{"field": "capex"}],
        [{"field": "fees"}],
    ]
    task = doc["flows"][0]["stages"][0]["tasks"][0]
    if skip_if is not None:
        task["skip_if"] = skip_if
    if when is not None:
        task["route"] = [{"when": when, "to": "bd_qualify", "label": "Again"}]
    return [(e.path, e.message) for e in validate(doc)]


AT = "flows[0].stages[0].tasks[0].skip_if"


@pytest.mark.parametrize(
    ("rule", "path", "message"),
    [
        ({"field": "nope", "op": "is_set"}, f"{AT}.field", "unknown field 'nope'"),
        ({"field": "site_name", "op": "gt", "value": 1}, f"{AT}.op", "doesn't suit a text"),
        ({"field": "area", "op": "gt", "value": "1"}, f"{AT}.value", "needs a number"),
        ({"field": "area", "op": "between", "value": [5, 1]}, f"{AT}.value", "low <="),
        ({"field": "site_name", "op": "is_set", "value": "x"}, f"{AT}.value", "takes no value"),
        ({"field": "city", "op": "eq", "value": "delhi"}, f"{AT}.value", "not an option"),
        ({"field": "site_name", "op": "eq", "value": ""}, f"{AT}.value", "isn't empty"),
        ({"field": "site_name", "op": "eq", "value": "a\nb"}, f"{AT}.value", "control"),
        ({"field": "site_name", "op": "eq", "value": "a\uffff"}, f"{AT}.value", "control"),
        ({"field": "opened", "op": "before", "value": "2026-13-45"}, f"{AT}.value", "a date"),
        ({"field": "city", "op": "in", "value": []}, f"{AT}.value", "list of options"),
        (
            {"field": "city", "op": "eq", "value": {"field": "site_name"}},
            f"{AT}.value.field",
            "is a text field",
        ),
        ({"initiator_in": "legal"}, f"{AT}.initiator_in", "unknown department 'legal'"),
        ({"outcome": {"task": "ghost", "is": "x"}}, f"{AT}.outcome.task", "unknown task"),
        ({"legacy": "area > 1"}, AT, "rewrite it as a condition"),
        ({"sum": "nope", "op": "gt", "value": 1}, f"{AT}.sum", "unknown field 'nope'"),
        ({"count": "tags", "op": "gt", "value": 1}, f"{AT}.count", "takes a line_items field"),
        ({"sum": "capex", "op": "gt", "value": [1, 2]}, f"{AT}.value", "needs a number"),
        ({"sum": "capex", "op": "gt", "value": {"field": "site_name"}}, f"{AT}.value.field", "te"),
        ({"field": "capex", "op": "gt", "value": 1}, f"{AT}.op", "or {sum} or {count}"),
        # issue 492
        (
            {"field": "city", "op": "is_set", "if_empty": "match"},
            f"{AT}.if_empty",
            "leave if_empty",
        ),
        # `fees_sum` is a field: the engine can't hold the total under that name too
        ({"sum": "fees", "op": "gt", "value": 1}, f"{AT}.sum", "'fees_sum', which is taken"),
        # the task's own form is filled after its skip rule runs
        ({"field": "monthly_rent", "op": "gt", "value": 1}, f"{AT}.field", "filled after"),
        (
            {"all": [{"field": "site_name", "op": "is_set"}, {"field": "nope", "op": "is_set"}]},
            f"{AT}.all[1].field",
            "unknown field",
        ),
    ],
)
def test_a_rule_is_checked_against_its_fields(
    minimal: dict[str, Any], rule: Any, path: str, message: str
) -> None:
    found = _with_rule(minimal, skip_if=rule)
    assert [p for p, _ in found] == [path], found
    assert message in found[0][1]


@pytest.mark.parametrize("value", ["today", "P30D", "+P2W", "-P1M", "P100Y"])
def test_a_rule_read_as_the_case_comes_to_it_may_compare_with_today(
    minimal: dict[str, Any], value: str
) -> None:
    """Issue 497."""
    rule = {"field": "opened", "op": "before", "value": value}
    assert _with_rule(minimal, skip_if=rule) == []
    # a route back: before today stays so for good, the other way the day comes
    assert _with_rule(minimal, when={**rule, "op": "after"}) == []
    [(_, said)] = _with_rule(minimal, when=rule)
    assert "sent back every time" in said


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("tomorrow", "`today` or an offset"),
        ("P30", "`today` or an offset"),
        ("P1DT4H", "`today` or an offset"),
        ("P101Y", "more than 100 years"),
        ("-P9999W", "more than 100 years"),
    ],
)
def test_an_offset_from_today_is_whole_days_or_more(
    minimal: dict[str, Any], value: str, why: str
) -> None:
    [(path, said)] = _with_rule(minimal, skip_if={"field": "opened", "op": "after", "value": value})
    assert path == f"{AT}.value" and why in said


SOON = {"field": "opened", "op": "before", "value": "P30D"}


def test_a_rule_no_day_would_wake_cannot_compare_with_today(minimal: dict[str, Any]) -> None:
    """Issue 497: a watch, a stage that waits for its rule, who may see a case, a rule table."""
    doc = copy.deepcopy(minimal)
    doc["fields"]["opened"] = {"type": "date", "label": "Opened"}
    doc["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "opened"}])
    flow = doc["flows"][0]
    first = flow["stages"][0]
    task = {"id": "later_do", "name": "Do", "performer": {"initiator": True}}
    later = {
        "key": "later", "name": "Later", "department": first["department"],
        "after": [first["key"]], "run_if": SOON, "tasks": [task],
    }  # fmt: skip
    flow["stages"].append(later)
    assert validate(doc) == []
    later["if_not_met"] = "wait"
    assert [(e.path, "isn't started by a day" in e.message) for e in validate(doc)] == [
        ("flows[0].stages[1].run_if", True)
    ]
    later["if_not_met"] = "skip"
    tell = {"to": "initiator", "channel": "in_app"}
    first["watch"] = [{"key": "w", "when": SOON, "then": {"notify": [tell]}}]
    doc["org"]["roles"] = [{"key": "auditor", "name": "Auditor", "sees": {"when": SOON}}]
    doc["rules"] = {
        "who": {
            "name": "Who", "inputs": ["opened"], "outputs": [{"key": "say", "type": "text"}],
            "rows": [
                {"when": [{"op": "before", "value": "today"}], "then": {"say": "x"}},
                {"when": [{"op": "any"}], "then": {"say": "y"}},
            ],
        }
    }  # fmt: skip
    found = {e.path: e.message for e in validate(doc)}
    assert set(found) == {
        "flows[0].stages[0].watch[0].when",
        "org.roles[0].sees.when",
        "rules.who.rows[0].when[0]",
    }, found
    assert "calendar dates" in found["rules.who.rows[0].when[0]"]


def _two_choices(minimal: dict[str, Any], rule: Any, model: Any, loi: Any) -> list[Any]:
    """A rule on the "Rent model" field against the LOI's, the two fields as given."""
    doc = copy.deepcopy(minimal)
    doc["lists"] = [
        {"key": k, "label": k, "columns": [{"key": c, "label": c, "type": "text"} for c in "xy"]}
        for k in ("models", "others")
    ]
    doc["fields"]["model"] = {"label": "Rent model", **model}
    doc["fields"]["loi_model"] = {"label": "LOI rent model", **loi}
    doc["forms"]["site_start"]["sections"][0]["rows"] += [
        [{"field": "model"}],
        [{"field": "loi_model"}],
    ]
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = rule
    return [(e.path, e.message) for e in validate(doc)]


def _choice(*ids: str, **more: Any) -> dict[str, Any]:
    return {"type": "select", "options": [{"id": i, "label": i.title()} for i in ids], **more}


def _listed(name: str, label: str = "x") -> dict[str, Any]:
    return {"type": "select", "options_from": {"list": name, "label": label}}


CHANGED = {"field": "model", "op": "ne", "value": {"field": "loi_model"}}


@pytest.mark.parametrize(
    ("model", "loi"),
    [
        (_choice("fixed", "share"), _choice("fixed", "share")),
        (_choice("fixed", "share"), _choice("share", "fixed")),  # in any order
        (_listed("models"), _listed("models")),
    ],
)
def test_two_choice_fields_with_the_same_options_can_be_compared(
    minimal: dict[str, Any], model: Any, loi: Any
) -> None:
    """Issue 491: "rent model changed" is one rule, not one pair per option."""
    for rule in (CHANGED, {**CHANGED, "op": "eq"}, {**CHANGED, "if_empty": "match"}):
        assert _two_choices(minimal, rule, model, loi) == []


@pytest.mark.parametrize(
    ("rule", "model", "loi", "path", "why"),
    [
        (CHANGED, _choice("a", "b"), _choice("a", "c"), ".value.field", "lacks b and has c, which"),
        (
            CHANGED,
            _choice("a"),
            _choice("a", "b"),
            ".value.field",
            "has b, which the field compared",
        ),
        (CHANGED, _choice("a"), _listed("models"), ".value.field", "same list"),
        (CHANGED, _listed("models"), _listed("others"), ".value.field", "same list"),
        (CHANGED, _listed("models"), _listed("models", "y"), ".value.field", "same list"),
        (
            CHANGED,
            _choice("a"),
            _choice("a", type="multi_select"),
            ".value.field",
            "a multi_select field",
        ),
        ({**CHANGED, "op": "in"}, _choice("a"), _choice("a"), ".value", "takes a literal"),
        (
            {**CHANGED, "op": "contains"},
            _choice("a", type="multi_select"),
            _choice("a"),
            ".value",
            "takes a literal",
        ),
    ],
)
def test_choice_fields_whose_picks_can_not_match_are_refused(
    minimal: dict[str, Any], rule: Any, model: Any, loi: Any, path: str, why: str
) -> None:
    [(at, message)] = _two_choices(minimal, rule, model, loi)
    assert at == AT + path
    assert why in message


def test_a_rule_tests_a_line_items_field_by_its_total_or_rows(minimal: dict[str, Any]) -> None:
    total = {"sum": "capex", "op": "gt", "value": {"field": "area"}}
    assert _with_rule(minimal, skip_if=total) == []
    assert _with_rule(minimal, skip_if={"count": "fees", "op": "between", "value": [1, 3]}) == []


def test_a_sum_filled_later_is_filled_after_this_point(minimal: dict[str, Any]) -> None:
    doc = copy.deepcopy(minimal)
    doc["fields"]["capex"] = {"type": "line_items", "label": "Capex"}
    flow = doc["flows"][0]
    form = flow["stages"][0]["tasks"][0]["form"]
    doc["forms"][form]["sections"][0]["rows"].append([{"field": "capex"}])
    flow["stages"][0]["tasks"][0]["skip_if"] = {"sum": "capex", "op": "gt", "value": 1}
    assert [(e.path, e.message) for e in validate(doc)] == [
        (f"{AT}.sum", "'capex' is filled after this point")
    ]


def test_a_route_runs_after_its_task_so_it_reads_the_tasks_own_form(minimal: dict) -> None:
    assert _with_rule(minimal, when={"field": "monthly_rent", "op": "gt", "value": 1}) == []


def test_a_field_filled_in_a_later_stage_is_filled_after_this_point(minimal: dict) -> None:
    """Acceptance: `{field: spend, op: gt, value: 1000000}` with spend filled later errors."""
    doc = copy.deepcopy(minimal)
    doc["fields"]["spend"] = {"type": "currency", "label": "Spend"}
    doc["forms"]["capex"] = {
        "sections": [{"key": "c", "title": "Capex", "rows": [[{"field": "spend"}]]}]
    }
    flow = doc["flows"][0]
    flow["stages"].append(
        {
            "key": "finance",
            "name": "Finance",
            "department": "bd",
            "after": ["bd_qualification"],
            "tasks": [
                {"id": "fin", "name": "Capex", "performer": {"initiator": True}, "form": "capex"}
            ],
        }
    )
    flow["stages"][0]["tasks"][0]["skip_if"] = {"field": "spend", "op": "gt", "value": 1000000}
    assert [(e.path, e.message) for e in validate(doc)] == [
        (f"{AT}.field", "'spend' is filled after this point")
    ]
    # in the later stage it was filled earlier: fine
    flow["stages"][0]["tasks"][0].pop("skip_if")
    flow["stages"][1]["tasks"].insert(
        0,
        {
            "id": "fin_check",
            "name": "Check",
            "performer": {"initiator": True},
            "skip_if": {"field": "monthly_rent", "op": "gt", "value": 1},
        },
    )
    assert validate(doc) == []


def test_an_outcome_rule_reads_a_task_decided_earlier(minimal: dict[str, Any]) -> None:
    doc = copy.deepcopy(minimal)
    stage = doc["flows"][0]["stages"][0]
    stage["tasks"][0]["outcomes"] = [
        {"id": "go", "label": "Go"},
        {"id": "stop", "label": "Stop", "to": "@close"},
    ]
    later = {"id": "bd_next", "name": "Next", "performer": {"initiator": True}}
    stage["tasks"].append(later)
    later["skip_if"] = {"outcome": {"task": "bd_qualify", "is": "go"}}
    assert validate(doc) == []
    later["skip_if"] = {"outcome": {"task": "bd_qualify", "is": "maybe"}}
    assert [e.path for e in validate(doc)] == ["flows[0].stages[0].tasks[1].skip_if.outcome.is"]
    stage["tasks"][0]["skip_if"] = {"outcome": {"task": "bd_next", "is": "go"}}
    assert "not decided before" in validate(doc)[0].message


def test_a_rule_nests_four_deep_and_holds_twenty_conditions_at_most(minimal: dict) -> None:
    leaf = {"field": "site_name", "op": "is_set"}
    deep = {"not": {"not": {"not": {"not": leaf}}}}
    assert [p for p, _ in _with_rule(minimal, skip_if=deep)] == [AT]
    wide = {"all": [leaf] * 21}
    assert "21 conditions" in _with_rule(minimal, skip_if=wide)[0][1]
    assert _with_rule(minimal, skip_if={"not": {"not": {"not": leaf}}}) == []


def test_a_legacy_rule_passes_only_for_a_live_release(minimal: dict[str, Any]) -> None:
    doc = copy.deepcopy(minimal)
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = {"legacy": "not empty vendor_code"}
    assert [e.path for e in validate(doc)] == [AT]
    assert validate(doc, rules=False) == []
    migrate(doc, rules=False)


def test_the_deploy_gate_checks_only_what_the_compiler_needs(minimal: dict[str, Any]) -> None:
    """A live v1 rule that read a field filled later just read null: the gate (`rules=False`)
    lets it, and a deep or wide one, through; a draft or Publish refuses them."""
    doc = copy.deepcopy(minimal)
    later = {"field": "monthly_rent", "op": "gt", "value": 100}
    leaf = {"field": "site_name", "op": "is_set"}
    for rule in (later, {"not": {"not": {"not": {"not": leaf}}}}, {"all": [leaf] * 21}):
        doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = rule
        assert [e.path for e in validate(doc)] != []
        assert validate(doc, rules=False) == []


def test_a_field_a_rule_could_not_read_is_refused_only_when_a_rule_reads_it(
    minimal: dict[str, Any],
) -> None:
    doc = copy.deepcopy(minimal)
    doc["fields"]["empty"] = {"type": "number", "label": "Empty"}
    doc["fields"]["tags"] = {
        "type": "multi_select",
        "label": "Tags",
        "options": [{"id": "Delhi, NCR", "label": "Delhi NCR"}],
    }
    doc["forms"]["site_start"]["sections"][0]["rows"] += [[{"field": "empty"}], [{"field": "tags"}]]
    assert validate(doc) == []  # no rule reads them: they never reach the engine
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = {
        "all": [{"field": "empty", "op": "is_set"}, {"field": "tags", "op": "is_empty"}]
    }
    assert [(e.path, e.message) for e in validate(doc)] == [
        (
            f"{AT}.all[0].field",
            "'empty' is an EL word or a name the engine sets: rename the field to test it",
        ),
        (
            f"{AT}.all[1].field",
            "option 'Delhi, NCR' of 'tags' has a comma: a rule can't test this field",
        ),
    ]


def test_a_performer_field_named_as_an_el_word_is_refused(minimal: dict[str, Any]) -> None:
    """The assignee compiles to `${<from_field>}`: `${null}` or `${empty}` can't name anyone."""
    doc = copy.deepcopy(minimal)
    doc["fields"]["null"] = {"type": "user", "label": "Owner"}
    doc["forms"]["site_start"]["sections"][0]["rows"] += [[{"field": "null"}]]
    task = doc["flows"][0]["stages"][0]["tasks"][0]
    task["performer"] = {"from_field": "null"}
    path = "flows[0].stages[0].tasks[0].performer.from_field"
    assert [e.path for e in validate(doc)] == [path]
    assert validate(doc, rules=False) == []  # a live release that had it deployed before


def test_a_live_v1_doc_with_list_rules_and_comma_options_passes_the_gate(
    minimal: dict[str, Any],
) -> None:
    doc = copy.deepcopy(minimal)
    doc["schema_version"] = 1
    doc["fields"]["tags"] = {
        "type": "multi_select",
        "label": "Tags",
        "options": [{"id": "Delhi, NCR", "label": "Delhi NCR"}],
    }
    doc["forms"]["site_start"]["sections"][0]["rows"] += [[{"field": "tags"}]]
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = "empty tags"
    up = upgrade(doc)
    assert up["flows"][0]["stages"][0]["tasks"][0]["skip_if"] == {"legacy": "empty tags"}
    assert validate(up, rules=False) == []


@pytest.mark.parametrize("key", ["execution", "task", "stage", "initiator", "m_bd_qualification"])
def test_a_rule_on_a_field_the_engine_names_itself_is_refused(
    minimal: dict[str, Any], key: str
) -> None:
    """Operaton resolves `execution` and `task` to its own objects before variables, and the
    compiler's listeners set `stage`, `m_<stage>`…: a field so named never reads its value."""
    doc = copy.deepcopy(minimal)
    doc["fields"][key] = {"type": "text", "label": "X"}
    doc["forms"]["site_start"]["sections"][0]["rows"] += [[{"field": key}]]
    assert validate(doc) == []  # no rule reads it
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = {"field": key, "op": "is_set"}
    assert [e.path for e in validate(doc)] == [f"{AT}.field"]
    assert validate(doc, rules=False) == []  # a live release ran so before
    assert from_v1(f"{key} != null", {key: {"type": "text"}}) == {"legacy": f"{key} != null"}


def test_a_rule_number_fits_a_java_long(minimal: dict[str, Any]) -> None:
    for value in (2**63, -(2**63), [0, 2**63]):
        op = "between" if isinstance(value, list) else "gt"
        found = _with_rule(minimal, skip_if={"field": "area", "op": op, "value": value})
        assert [p for p, _ in found] == [f"{AT}.value"] and "64 bits" in found[0][1]
    assert _with_rule(minimal, skip_if={"field": "area", "op": "gt", "value": 2**63 - 1}) == []
    assert from_v1("a > 9223372036854775808", FIELDS) == {"legacy": "a > 9223372036854775808"}


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
def test_a_rule_number_is_finite(bad: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        CONDITION.validate_python({"field": "area", "op": "gt", "value": bad})


def test_a_rule_must_be_a_condition_in_v2(minimal: dict[str, Any]) -> None:
    doc = copy.deepcopy(minimal)
    doc["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = "site_name != null"
    assert [e.path for e in validate(doc)] == [AT]


# ── v1 → v2 ────────────────────────────────────────────────────────────────

FIELDS = {
    "a": {"type": "number"},
    "b": {"type": "currency"},
    "y": {"type": "yes_no"},
    "t": {"type": "text"},
    "s": {"type": "select", "options": [{"id": "x", "label": "X"}]},
    "d": {"type": "document"},
    "dt": {"type": "date"},
    "dt2": {"type": "date"},
    "div": {"type": "number"},
    "tags": {"type": "multi_select", "options": [{"id": "x", "label": "X"}]},
}


@pytest.mark.parametrize(
    ("rule", "cond"),
    [
        ("a > 100", {"field": "a", "op": "gt", "value": 100}),
        ("100 < a", {"field": "a", "op": "gt", "value": 100}),
        ("a gt -1.5", {"field": "a", "op": "gt", "value": -1.5}),
        ("a != 5", {"not": {"field": "a", "op": "eq", "value": 5}}),  # JUEL: true when unset
        ("a > b", {"field": "a", "op": "gt", "value": {"field": "b"}}),
        ("y", {"field": "y", "op": "is_true"}),
        ("!y", {"not": {"field": "y", "op": "is_true"}}),
        ("y == false", {"field": "y", "op": "is_false"}),
        ("a == null", {"not": {"field": "a", "op": "is_set"}}),
        ("a != null", {"field": "a", "op": "is_set"}),
        ("dt < dt2", {"field": "dt", "op": "before", "value": {"field": "dt2"}}),
        ("empty t", {"field": "t", "op": "is_empty"}),
        ("s == 'x'", {"field": "s", "op": "eq", "value": "x"}),
        ("dt >= '2026-01-01'", {"field": "dt", "op": "on_or_after", "value": "2026-01-01"}),
        (
            "a > 1 or (b <= 2 && !y)",
            {
                "any": [
                    {"field": "a", "op": "gt", "value": 1},
                    {
                        "all": [
                            {"field": "b", "op": "lte", "value": 2},
                            {"not": {"field": "y", "op": "is_true"}},
                        ]
                    },
                ]
            },
        ),
    ],
)
def test_a_v1_rule_in_the_typed_subset_becomes_a_condition(rule: str, cond: Any) -> None:
    assert from_v1(rule, FIELDS) == cond


@pytest.mark.parametrize(
    "rule",
    [
        "!d",  # a document's truthiness isn't a typed op
        "s == 'z'",  # not an option
        "not empty vendor_code",  # an unknown field
        "a + 1 > 2",
        "a.getClass()",
        "t > 'x'",
        "(a > 1",
        "a > 1)",
        # EL reads these otherwise than a condition would:
        "t == null",  # false for "" in EL, a condition counts "" as unset
        "t == ''",
        "a == b",  # true in EL when both are null
        "a <= b",
        "dt >= dt2",
        "!y == false",  # EL: (!y) == false
        "!a > 1",
        "dt > '2026-13-45'",  # not a date
        "div > 1",  # an EL word as a field key
        "empty tags",  # nothing picked reaches EL as ",,": `empty` says false
        "!" * 300 + "y",  # deeper than the model's recursion guard takes
        "!" * 5000 + "y",  # nested past Python's stack
    ],
)
def test_any_other_v1_rule_is_kept_as_legacy(rule: str) -> None:
    assert from_v1(rule, FIELDS) == {"legacy": rule}


def test_matrix_retail_v1_migrates_its_rules_and_validates() -> None:
    v1 = json.loads((HERE.parents[2] / "tests/compat/two-flows-hidden-section.json").read_text())
    assert v1["schema_version"] == 1
    before = copy.deepcopy(v1)
    doc = upgrade(dict(v1))
    assert v1 == before  # the stored document is never changed
    assert doc["schema_version"] == 9
    tasks = {t["id"]: t for f in doc["flows"] for s in f["stages"] for t in s["tasks"] if "id" in t}
    assert tasks["bd_review_draft"]["skip_if"] == {
        "initiator_at_least": {"department": "bd", "level": 2}
    }
    licences = ["lic_fssai", "lic_health_trade", "lic_shops_estab", "lic_fire_noc", "lic_storage"]
    assert tasks["legal_licensing"]["route"][0]["when"] == {
        "not": {"all": [{"field": k, "op": "is_true"} for k in licences]}
    }
    assert validate(v1) == []


def test_a_slots_files_reach_the_engine_and_read_as_uploaded() -> None:
    """#221: a document field with file counts holds a list of files."""
    docs = [{"key": f"c/{n}.jpg", "sha256": "0" * 64, "name": f"{n}.jpg"} for n in "ab"]
    assert engine_value(docs) == "c/a.jpg,c/b.jpg"
    rule = CONDITION.validate_python({"field": "photos", "op": "is_uploaded"})
    types = {"photos": "document"}
    assert evaluate(rule, {"photos": docs}, types)
    assert not evaluate(rule, {"photos": []}, types)
    assert evaluate(rule, {"photos": engine_value(docs)}, types)


def test_a_stage_rule_reads_the_stage_result() -> None:
    """#216: `{stage, is}` holds when `<stage>_result` is that result; unset, it doesn't."""
    rule = TypeAdapter(Condition).validate_python({"stage": "kyc", "is": "completed"})
    assert evaluate(rule, {"kyc_result": "completed"}, {})
    assert not evaluate(rule, {"kyc_result": "rejected"}, {})
    assert not evaluate(rule, {}, {})


# --- issue 501: a condition that decides who gets access ------------------------------------------


@pytest.mark.parametrize(
    ("cond", "values", "found"),
    [
        ({"field": "amount", "op": "gt", "value": 10}, {"amount": 11}, True),
        ({"field": "amount", "op": "gt", "value": 10}, {"amount": 9}, False),
        ({"field": "amount", "op": "gt", "value": 10}, {}, None),
        ({"not": {"field": "amount", "op": "gt", "value": 10}}, {"amount": 9}, True),
        # `evaluate` calls these true; nobody gets access from a value that isn't there
        ({"not": {"field": "amount", "op": "gt", "value": 10}}, {}, None),
        ({"not": {"field": "gone", "op": "eq", "value": "x"}}, {"gone": "y"}, None),
        ({"field": "amount", "op": "ne", "value": 10}, {"amount": "ten"}, None),
        ({"not": {"field": "region", "op": "eq", "value": "west"}}, {"region": ""}, None),
        ({"field": "region", "op": "is_empty"}, {}, True),  # it asks for exactly that
        ({"field": "amount", "op": "gt", "value": {"field": "limit"}}, {"amount": 5}, None),
        ({"not": {"count": "rows", "op": "gt", "value": 2}}, {}, None),
        ({"not": {"sum": "rows", "op": "gt", "value": 2}}, {"rows": [{"item": "a"}]}, None),
        ({"not": {"outcome": {"task": "t", "is": "approve"}}}, {}, None),
        # one part decides on its own, whatever isn't known
        (
            {
                "any": [
                    {"field": "region", "op": "eq", "value": "west"},
                    {"field": "amount", "op": "gt", "value": 10},
                ]
            },
            {"region": "west"},
            True,
        ),
        (
            {
                "all": [
                    {"field": "region", "op": "eq", "value": "west"},
                    {"field": "amount", "op": "gt", "value": 10},
                ]
            },
            {"region": "west"},
            None,
        ),
        (
            {
                "not": {
                    "all": [
                        {"field": "region", "op": "eq", "value": "west"},
                        {"field": "amount", "op": "gt", "value": 10},
                    ]
                }
            },
            {"region": "east"},
            True,
        ),
    ],
)
def test_access_is_never_given_by_what_cannot_be_read(cond: Any, values: Any, found: Any) -> None:
    types = {"amount": "currency", "limit": "number", "region": "select", "rows": "line_items"}
    assert certain(TypeAdapter(Condition).validate_python(cond), values, types) is found


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ({"licensed": "no", "insured": "na"}, True),  # answered, with nothing checked
        ({"licensed": "yes"}, False),
        ({}, None),
        ({"licensed": "perhaps"}, None),
        (None, None),
    ],
)
def test_a_checklist_answered_no_throughout_is_readable(value: Any, found: Any) -> None:
    cond = {"not": {"field": "checks", "op": "contains", "value": "licensed"}}
    read = TypeAdapter(Condition).validate_python(cond)
    assert certain(read, {"checks": value}, {"checks": "checklist"}) is found

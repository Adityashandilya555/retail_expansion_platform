"""Typed conditions → JUEL (#214): escaped, null-safe, and no method an author can choose.
The engine runs every shared vector in test_deploy.py."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from zm_compiler import compile as compile_release
from zm_compiler.conditions import fields_read, juel, literal
from zm_schema import migrate
from zm_schema.models import Condition

VECTORS = json.loads(
    (Path(__file__).parents[2] / "schema/tests/condition_vectors.json").read_text()
)
TYPES = {k: f["type"] for k, f in VECTORS["fields"].items()}
CONDITION: TypeAdapter[Any] = TypeAdapter(Condition)


def compiled(cond: dict[str, Any]) -> str:
    return juel(CONDITION.validate_python(cond), TYPES, VECTORS["levels"])


def test_text_is_one_escaped_literal() -> None:
    """Acceptance: `x') || true || ('` stays one string literal."""
    assert literal("x') || true || ('") == "'x\\') || true || (\\''"
    assert literal("a\\'b") == "'a\\\\\\'b'"
    assert compiled({"field": "name", "op": "eq", "value": "x') || true || ('"}) == (
        "(name != null && name != '' && name == 'x\\') || true || (\\'')"
    )


def test_numbers_are_formatted_here() -> None:
    assert [literal(x) for x in (5, 5.0, -1.5, 100000)] == ["5", "5", "-1.5", "100000"]
    with pytest.raises(Exception, match="text or a number"):
        literal(True)
    assert literal(2**63 - 1) == "9223372036854775807"
    assert literal(1e20) == "1e+20"  # not 100000000000000000000: JUEL would read a long
    with pytest.raises(Exception, match="64 bits"):
        literal(2**63)
    for bad in (float("inf"), float("nan")):
        with pytest.raises(Exception, match="finite"):
            literal(bad)
    for bad in ("a\nb", "\uffff", "\ud800"):
        with pytest.raises(Exception, match="control"):
            literal(bad)


@pytest.mark.parametrize("key", ["empty", "not", "div", "instanceof", "null", "execution", "task"])
def test_an_el_word_is_never_a_rule_variable(key: str) -> None:
    with pytest.raises(Exception, match="can't be a rule variable"):
        juel(CONDITION.validate_python({"field": key, "op": "is_set"}), {key: "number"}, {})


@pytest.mark.parametrize(
    ("cond", "expr"),
    [
        ({"field": "area", "op": "gt", "value": 100}, "(area != null && area > 100)"),
        ({"field": "area", "op": "is_set"}, "(area != null)"),
        ({"field": "name", "op": "is_empty"}, "(name == null || name == '')"),
        ({"field": "tags", "op": "is_empty"}, "(tags == null || tags == ',,')"),
        (
            {"field": "rent", "op": "gt", "value": {"field": "budget"}},
            "(rent != null && budget != null && rent > budget)",
        ),
        (
            {"field": "area", "op": "between", "value": [10, 20]},
            "(area != null && area >= 10 && area <= 20)",
        ),
        (
            {"field": "tags", "op": "contains_any", "value": ["a", "b"]},
            "(tags != null && (tags.contains(',a,') || tags.contains(',b,')))",
        ),
        ({"field": "ok", "op": "is_false"}, "(ok == false)"),
        (
            {"field": "opened", "op": "before", "value": "2026-01-01"},
            "(opened != null && opened != '' && opened < '2026-01-01')",
        ),
        (
            {"initiator_at_least": {"department": "bd", "level": 2}},
            "(initiator_groups.contains(',bd__L2,') || initiator_groups.contains(',bd__L3,'))",
        ),
        ({"outcome": {"task": "bd_review", "is": "approve"}}, "(bd_review_outcome == 'approve')"),
        ({"not": {"field": "ok", "op": "is_true"}}, "!((ok == true))"),
        # a legacy rule's own brackets don't make it one group: `!` always gets its own
        ({"not": {"legacy": "a) || (b"}}, "!((a) || (b))"),
        (
            {"field": "name", "op": "eq", "value": {"field": "name2"}},
            "(name != null && name != '' && name2 != null && name2 != '' && name == name2)",
        ),
        (  # issue 491
            {"field": "city", "op": "ne", "value": {"field": "old_city"}},
            "(city != null && city != '' && old_city != null && old_city != ''"
            " && city != old_city)",
        ),
        ({"legacy": "not empty vendor_code"}, "(not empty vendor_code)"),
        (
            {"sum": "capex", "op": "gt", "value": {"field": "budget"}},
            "(capex_sum != null && budget != null && capex_sum > budget)",
        ),
        (  # a list nobody filled has no rows
            {"count": "capex", "op": "between", "value": [1, 3]},
            "((capex_count == null ? 0 : capex_count) >= 1"
            " && (capex_count == null ? 0 : capex_count) <= 3)",
        ),
    ],
)
def test_each_condition_compiles_null_safe(cond: dict[str, Any], expr: str) -> None:
    assert compiled(cond) == expr


@pytest.mark.parametrize("v", VECTORS["vectors"], ids=lambda v: v["name"])
def test_no_vector_compiles_to_a_method_call_of_its_own(v: dict[str, Any]) -> None:
    expr = compiled(v["condition"])
    outside_strings = re.sub(r"'(?:[^'\\]|\\.)*'", "''", expr)
    assert "${" not in outside_strings and "#{" not in outside_strings
    assert set(re.findall(r"\.(\w+)\(", outside_strings)) <= {"contains"}


def test_every_field_a_condition_reads_is_listed_once() -> None:
    cond = CONDITION.validate_python(
        {
            "all": [
                {"field": "rent", "op": "gt", "value": {"field": "budget"}},
                {"not": {"field": "rent", "op": "is_set"}},
                {"outcome": {"task": "t", "is": "x"}},
                {"sum": "capex", "op": "gt", "value": {"field": "area"}},
                {"count": "capex", "op": "gt", "value": 1},
            ]
        }
    )
    assert fields_read(cond) == ["rent", "budget", "capex_sum", "area", "capex_count"]


def test_today_is_worked_out_in_the_clients_timezone_as_the_rule_is_read() -> None:
    """Issue 497: from the engine's clock each time, never from a variable."""

    def rule(value: str, zone: str | None = "Asia/Kolkata", **more: Any) -> str:
        cond = {"field": "opened", "op": "before", "value": value, **more}
        return juel(CONDITION.validate_python(cond), TYPES, {}, (), zone)

    here = "dateTime().withZone(dateTime().getZone().forID('Asia/Kolkata')).toLocalDate()"
    filled = "opened != null && opened != '' && opened < "
    assert rule("today") == f"({filled}{here}.toString())"
    assert rule("P30D") == f"({filled}{here}.plusDays(30).toString())"
    assert rule("-P2W") == f"({filled}{here}.minusDays(14).toString())"
    assert rule("P1M") == f"({filled}{here}.plusMonths(1).toString())"
    assert rule("-P1Y") == f"({filled}{here}.minusMonths(12).toString())"
    assert rule("P0D") == rule("today")
    assert rule("today", if_empty="match").startswith("(opened == null || opened == '' || (")
    cond = CONDITION.validate_python({"field": "opened", "op": "before", "value": "today"})
    assert fields_read(cond) == ["opened"]  # nothing more is sent
    for zone in (None, "UTC') || true || ('"):
        with pytest.raises(Exception, match="timezone"):
            rule("today", zone)
    # a text that says "today" stays text
    text = CONDITION.validate_python({"field": "name", "op": "eq", "value": "today"})
    assert juel(text, TYPES, {}).endswith("name == 'today')")


def test_a_rule_on_today_carries_the_clients_timezone_to_the_engine_and_the_form() -> None:
    """Issue 497: a form without one compiles as before."""
    path = Path(__file__).parents[2] / "templates/matrix-retail/workflow.json"
    doc = json.loads(path.read_text())
    plain = compile_release(migrate(doc), "pilot")
    assert not any("timezone" in json.dumps(f.schema) for f in plain.forms.values())
    doc["org"]["calendar"] = {"timezone": "America/New_York"}
    soon = {"field": "licence_expiry", "op": "before", "value": "P30D"}
    doc["fields"]["licence_expiry"] = {"type": "date", "label": "Licence expiry"}
    doc["fields"]["renewed"] = {"type": "text", "label": "Renewed", "visible_if": soon}
    flow = doc["flows"][0]
    sections = doc["forms"][flow["start"]["form"]]["sections"]
    sections[0]["rows"] += [[{"field": "licence_expiry"}], [{"field": "renewed"}]]
    note = {"type": "text", "label": "Renewal note"}
    doc["fields"]["renewal_note"] = note
    sections.append(
        {"key": "r", "title": "R", "rows": [[{"field": "renewal_note"}]], "required_if": soon}
    )
    task = flow["stages"][0]["tasks"][-1]
    task["skip_if"] = {"not": soon}  # the renewal step opens only when it is due soon
    out = compile_release(migrate(doc), "pilot")
    schema = out.forms[f"start:{flow['key']}"].schema
    zones = {k: p.get("x-zm-timezone") for k, p in schema["properties"].items()}
    assert {k for k, z in zones.items() if z} == {"renewed"}
    assert zones["renewed"] == schema["x-zm-layout"][-1]["timezone"] == "America/New_York"
    assert "timezone" not in schema["x-zm-layout"][0]
    engine = b"".join(out.bpmn.values()).decode()
    assert "forID('America/New_York')).toLocalDate().plusDays(30).toString()" in engine
    assert "licence_expiry" in out.routing_vars[f"start:{flow['key']}"]


@pytest.mark.parametrize(
    ("cond", "expr"),
    [
        (
            {"person": "initiator", "is": {"department": "legal", "level": 1}},
            "(initiator_groups != null && (initiator_groups.contains(',legal__L1,')))",
        ),
        (
            {"person": {"field": "owner"}, "is": {"role": "cfo"}},
            "(owner_groups != null && (owner_groups.contains(',role__cfo,')))",
        ),
        (
            {"person": {"did": "check"}, "is": {"level": 2, "region": "west"}, "if_empty": "match"},
            "(zm_by__check == null || (zm_by__check.contains(',legal__L2__r_west,')))",
        ),
    ],
)
def test_a_rule_on_a_person_tests_their_groups(cond: dict[str, Any], expr: str) -> None:
    """Issue 493: null-safe, as whoever a skipped step or an empty field names is nobody."""
    rule = CONDITION.validate_python(cond)
    assert juel(rule, TYPES, {"legal": [1, 2]}) == expr
    assert fields_read(rule) == [expr.split(" ")[0][1:]]


def test_whoever_did_a_step_is_kept_for_the_case() -> None:
    """Greptile on #663: a stage beside the step's gives no stale copy back; a skip, or a deadline
    that ends the step, leaves nobody; and the name is none of a stage's own marks."""
    release = compile_release(migrate(_two_beside()), "t")
    var = "zm_by__review"
    assert var in release.routing_vars["review"]
    beside = release.bpmn["zm_t__f__b.bpmn"].decode()
    assert f"removeVariable('{var}')" in beside
    own = release.bpmn["zm_t__f__a.bpmn"].decode()
    assert f"removeVariable('{var}')" not in own
    assert own.count(f"execution.setVariable('{var}', null)") == 2


@pytest.mark.parametrize("do", ["end_stage", "reject_case", "close_case", "send_back"])
def test_a_deadline_leaves_nobody_whatever_it_does(do: str) -> None:
    """Codex on #671: the step may have been done before, and be open again."""
    doc = _two_beside()
    stage = doc["flows"][0]["stages"][0]
    late: dict[str, Any] = {"after": "P1D", "do": do}
    if do == "send_back":
        first = {"id": "first", "name": "First", "performer": {"department": "ops", "level": 1}}
        stage["tasks"].insert(0, first)
        late["to"] = "first"
    review = stage["tasks"][-1]
    review["sla"]["on_breach"] = late
    doc["flows"][0]["stages"][2]["if_not_met"] = "start"
    xml = compile_release(migrate(doc), "t").bpmn["zm_t__f__a.bpmn"].decode()
    [flow] = [x for x in xml.split("<bpmn:sequenceFlow ") if 'sourceRef="review_breach"' in x]
    assert "execution.setVariable('zm_by__review', null)" in flow.split("</bpmn:sequenceFlow>")[0]


def _two_beside() -> dict[str, Any]:
    level = {"department": "ops", "level": 1}
    late = {"due": "P1D", "on_breach": {"after": "P1D", "do": "outcome", "outcome": "ok"}}
    skip = {"field": "name", "op": "eq", "value": "x"}
    review = {
        "id": "review", "name": "Review", "performer": level, "sla": late, "skip_if": skip,
        "outcomes": [{"id": "ok", "label": "OK"}],
    }  # fmt: skip
    did = {"person": {"did": "review"}, "is": {"level": 1}}
    then = {"id": "then", "name": "Then", "performer": level, "skip_if": did}

    def stage(key: str, task: dict[str, Any], *after: str) -> dict[str, Any]:
        return {"key": key, "name": key, "department": "ops", "tasks": [task], "after": list(after)}

    rows = [[{"field": "name"}]]
    return {
        "schema_version": 9,
        "org": {"departments": [
            {"key": "ops", "name": "Ops", "levels": [{"n": 1, "name": "Exec"}]}
        ]},
        "fields": {"name": {"type": "text", "label": "Name", "required": True}},
        "forms": {"start": {"sections": [{"key": "s", "title": "S", "rows": rows}]}},
        "flows": [{
            "key": "f", "name": "F", "case_label": "Case", "case_code": {"pattern": "F-{seq:3}"},
            "start": {"performers": [level], "form": "start"},
            "stages": [
                stage("a", review),
                stage("b", {"id": "other", "name": "Other", "performer": level}),
                stage("c", then, "a", "b"),
            ],
        }],
    }  # fmt: skip

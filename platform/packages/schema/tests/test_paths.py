"""The paths a draft's cases can take (#354): enumerated, proved by a run, and `paths_proved`."""

import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage
from zm_schema.approvals import step_ids
from zm_schema.paths import Run, paths, taken

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
ME = {"department": "ops", "level": 1}
AMOUNT = {"field": "amount", "op": "gt", "value": 100}


def task(tid: str, **more: Any) -> dict[str, Any]:
    return {"id": tid, "name": tid, "performer": ME, **more}


def draft() -> dict[str, Any]:
    """One flow with every kind of path: a decision with an otherwise, a parallel block, a wait,
    connectors with and without `on_error`, an approval with a conditional step."""
    chain = [{"approver": ME}, {"approver": {"department": "ops", "level": 2}, "when": AMOUNT}]
    return {
        "flows": [
            {
                "key": "buy",
                "start": {"form": "start"},
                "stages": [
                    {
                        "key": "s1",
                        "department": "ops",
                        "tasks": [
                            task("ask", approval={"chain": chain, "on_reject": "end_stage"}),
                            {
                                "key": "pick",
                                "name": "Pick",
                                "branches": [
                                    {"label": "Big", "when": AMOUNT, "steps": [task("big")]},
                                    {"label": "Odd", "when": AMOUNT, "steps": [task("odd")]},
                                ],
                                "otherwise": [task("small")],
                            },
                            {"key": "both", "lanes": [[task("left")], [task("right")]]},
                            {"id": "pause", "name": "Pause", "wait": {"after": "P2D"}},
                            {"id": "erp", "name": "ERP", "integration": {"connector": "http_post"}},
                            {
                                "id": "mail",
                                "name": "Mail",
                                "integration": {"connector": "email", "on_error": {"to": "ask"}},
                            },
                        ],
                    }
                ],
            }
        ],
        "forms": {"start": {"sections": [{"rows": [[{"field": "amount"}], [{"field": "who"}]]}]}},
    }


def ids(doc: dict[str, Any]) -> list[str]:
    return [p.id for p in paths(doc)]


def test_every_kind_of_path_is_listed_once() -> None:
    assert ids(draft()) == [
        "flow:buy:normal",
        "reject:ask:end_stage",
        "send_back:ask:ask",
        "approval:ask:1:above",
        "approval:ask:1:below",
        "decision:buy:s1:pick:0",
        "decision:buy:s1:pick:1",
        "decision:buy:s1:pick:otherwise",
        "lane:buy:s1:both:0",
        "lane:buy:s1:both:1",
        "wait:pause",
        "connector:erp:done",
        "connector:mail:done",
        "connector:mail:refused",
    ]


def test_a_connector_without_on_error_never_asks_for_refused() -> None:
    assert "connector:erp:refused" not in ids(draft())


def test_an_approval_that_cant_reject_has_no_reject_path() -> None:
    doc = draft()
    doc["flows"][0]["stages"][0]["tasks"][0]["approval"]["allow_reject"] = False
    assert not [i for i in ids(doc) if i.startswith("reject:")]


def test_the_templates_paths() -> None:
    def of(key: str) -> list[str]:
        return ids(json.loads((TEMPLATES / key / "workflow.json").read_text()))

    assert of("blank") == ["flow:main:normal"]
    assert of("qsr") == [
        "flow:store_launch:normal",
        "outcome:qsr_site_signoff:send_back",
        "outcome:qsr_site_signoff:reject",
        "reject:qsr_licences:reject_case",
        "send_back:qsr_licences:qsr_licences",
        "outcome:qsr_layout_review:send_back",
        "send_back:qsr_capex:qsr_capex",
    ]
    matrix = of("matrix-retail")
    assert len(matrix) == 38
    assert [i for i in matrix if not i.startswith("outcome:")] == [
        "flow:store_launch:normal",
        "skip:bd_review_draft:skipped",
        "skip:bd_review_draft:done",
        "route:legal_licensing:0",
        "route:legal_licensing:otherwise",
        "lane:store_launch:nso:nso_signoff_lanes:0",
        "lane:store_launch:nso:nso_signoff_lanes:1",
    ]


def test_a_run_proves_what_it_passed() -> None:
    doc = draft()
    chain = doc["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    first, second = step_ids("ask", chain)
    run = Run(
        flow="buy",
        activities={"ask", first, f"{second}_when", "small", "left", "right", "pause", "erp"},
        outcomes=[("ask", None), (first, "approve"), ("erp", None), ("mail", "refused")],
        case_status="completed",
        ended={"pause"},  # #391: the wait's timer fired, not merely reached
    )
    assert taken(doc, run) == [
        "flow:buy:normal",
        "approval:ask:1:below",  # its gateway ran and the step didn't
        "decision:buy:s1:pick:otherwise",
        "lane:buy:s1:both:0",
        "lane:buy:s1:both:1",
        "wait:pause",
        "connector:erp:done",
        "connector:mail:refused",
    ]
    rejected = Run(flow="buy", activities={second}, outcomes=[(second, "reject")])
    assert taken(doc, rejected) == ["reject:ask:end_stage", "approval:ask:1:above"]
    assert "flow:buy:normal" not in taken(
        doc, Run(flow="other", activities=(), case_status="completed")
    )


def test_paths_proved_lists_what_no_run_took_as_warnings() -> None:
    doc = json.loads((TEMPLATES / "qsr" / "workflow.json").read_text())
    assert not [g for g in coverage(doc) if g.rule == "paths_proved"]  # no record asked for
    found = [g for g in coverage(doc, set()) if g.rule == "paths_proved"]
    assert [(g.severity, g.tool) for g in found] == [("warning", "simulate_case")] * 7
    assert "flow:store_launch:normal" in found[0].message and found[0].path == "flows[0]"
    proved = set(ids(doc)) - {"reject:qsr_licences:reject_case"}
    left = [g for g in coverage(doc, proved) if g.rule == "paths_proved"]
    assert [g.message for g in left] == [
        "path reject:qsr_licences:reject_case isn't simulated on this draft"
    ]


def test_each_path_has_a_skeleton_script_the_tool_takes() -> None:
    for p in paths(draft()):
        assert set(p.script) == {"start", "initiator_groups", "steps"}
        assert p.script["start"] == {"amount": None, "who": None}
        for step in p.script["steps"]:
            assert set(step) == {
                "task", "values", "outcome", "auto", "advance", "event", "broadcast", "stage",
                "control", "by",
            }  # fmt: skip
        assert p.hint
    by_id = {p.id: p for p in paths(draft())}
    assert by_id["wait:pause"].script["steps"][1]["advance"] == "P2D"
    assert by_id["connector:mail:refused"].script["steps"] == [
        {"task": "mail", "values": {}, "outcome": "refused", "auto": False, "advance": None,
         "event": None, "broadcast": None, "stage": None, "control": None, "by": None}
    ]  # fmt: skip


@pytest.mark.parametrize(
    "doc",
    [
        {},
        {"flows": "x"},
        {"flows": [{"key": []}]},
        {"flows": [{"key": "f", "stages": "x"}]},
        {
            "flows": [
                {"key": "f", "stages": [{"tasks": [{"id": "t", "performer": 1, "approval": 3}]}]}
            ]
        },
        {"flows": [{"key": "f", "stages": [{"use": "nope"}]}]},
        {"flows": [{"key": "f", "stages": [{"tasks": [{"key": "d", "branches": "x"}]}]}]},
    ],
)
def test_a_malformed_draft_never_raises(doc: dict[str, Any]) -> None:
    paths(doc)
    coverage(doc, set())


# --- #372 review ---------------------------------------------------------------------------------


def test_an_event_wait_with_a_timeout_has_an_event_path_and_a_timer_path() -> None:
    """#391: the compiler names the event gateway (or the `remind` sub-process) after the step;
    its message catch `<id>__event` ending proves `event:`, its timer `<id>__timeout` firing
    proves `wait:`. Reaching the wait proves neither (#372 review read it as reached)."""
    doc = draft()
    doc["events"] = [
        {"key": "signed", "label": "Signed", "sets": [{"from": "$.on", "field": "amount"}]}
    ]
    doc["flows"][0]["stages"][0]["tasks"] = [
        {"id": "wait", "name": "Wait", "wait": {"event": "signed", "timeout": "P3D"}},
    ]
    assert {"event:wait", "wait:wait"} <= set(ids(doc))
    reached = Run("buy", ["wait__event", "wait__timeout"], [], "active")
    assert not {"event:wait", "wait:wait"} & set(taken(doc, reached))
    got = Run("buy", ["wait__event"], [], "active", ended=["wait__event"])
    assert {"event:wait", "wait:wait"} & set(taken(doc, got)) == {"event:wait"}
    late = Run("buy", ["wait__timeout"], [], "active", ended=["wait__timeout"])
    assert {"event:wait", "wait:wait"} & set(taken(doc, late)) == {"wait:wait"}
    by_id = {p.id: p for p in paths(doc)}
    assert by_id["event:wait"].script["steps"][1] | {"values": None} == {
        "task": None, "values": None, "outcome": None, "auto": False, "advance": None,
        "event": "signed", "broadcast": None, "stage": None, "control": None, "by": None,
    }  # fmt: skip
    assert by_id["event:wait"].script["steps"][1]["values"] == {"amount": None}
    assert by_id["wait:wait"].script["steps"][1]["advance"] == "P3D"


def test_an_event_wait_without_a_timeout_has_only_an_event_path() -> None:
    doc = draft()
    doc["flows"][0]["stages"][0]["tasks"] = [
        {"id": "wait", "name": "Wait", "wait": {"event": "signed"}},
    ]
    found = [i for i in ids(doc) if i.endswith(":wait")]
    assert found == ["event:wait"]
    assert taken(doc, Run("buy", ["wait"], [], "active", ended=["wait"])) == ["event:wait"]
    assert taken(doc, Run("buy", ["wait"], [], "active")) == []


def test_a_stage_watch_a_flow_watch_and_a_broadcast_are_paths() -> None:
    doc = draft()
    flow = doc["flows"][0]
    stage = flow["stages"][0]
    stage["watch"] = [{"key": "big", "when": {"field": "amount", "op": "gt", "value": 5}}]
    flow["watch"] = [
        {"key": "seen", "when": {"field": "amount", "op": "gt", "value": 9}},  # the start fills it
        {"key": "nowhere", "when": {"field": "who", "op": "is_set"}},
    ]
    flow["broadcasts"] = [{"key": "recheck", "label": "Re-check", "stages": ["s1"], "step": {}}]
    found = ids(doc)
    assert "watch:big" in found and "broadcast:buy:recheck:s1" in found
    assert "watch:nowhere" not in found  # no stage's form fills what it reads
    run = Run("buy", ["watch__big-start"], [], "active", broadcasts=["recheck:s1"])
    proved = taken(doc, run)
    assert "watch:big" in proved and "broadcast:buy:recheck:s1" in proved
    # a run of another flow passing an activity of the same id proves nothing here
    other = Run("other", ["watch__big-start"], [], "active")
    assert "watch:big" not in taken(doc, other)
    bc = {p.id: p for p in paths(doc)}["broadcast:buy:recheck:s1"]
    assert (
        bc.script["steps"][0]["broadcast"] == "recheck" and bc.script["steps"][0]["stage"] == "s1"
    )


def test_a_run_on_an_older_draft_proves_the_paths_its_upgrade_lists() -> None:
    """`next_steps` and Publish list the upgraded draft's paths: a v3 `parallel` group is `lanes`
    there, so a run on the stored v3 draft must prove them by the same ids."""
    tpl = json.loads((TEMPLATES / "blank" / "workflow.json").read_text())
    stage = tpl["flows"][0]["stages"][0]
    stage["tasks"] = [{"parallel": [task("left"), task("right")]}]
    v3 = {**tpl, "schema_version": 3}
    from zm_schema.versioning import upgrade

    listed = [p.id for p in paths(upgrade(dict(v3))) if p.id.startswith("lane:")]
    assert listed == ["lane:main:work:left_lanes:0", "lane:main:work:left_lanes:1"]
    run = Run(flow=tpl["flows"][0]["key"], activities=["left"], outcomes=[], case_status="active")
    assert "lane:main:work:left_lanes:0" in taken(v3, run)


# --- #389: a rule table's rows ----------------------------------------------------------------

RULE_FIELDS = {
    "region": {"type": "select", "label": "Region",
               "options": [{"id": "north", "label": "North"}, {"id": "south", "label": "South"}]},
    "amount": {"type": "currency", "label": "Amount"},
    "urgent": {"type": "yes_no", "label": "Urgent"},
}  # fmt: skip


def cell(op: str = "any", value: Any = None) -> dict[str, Any]:
    return {"op": op} if value is None else {"op": op, "value": value}


def rule_draft(hit: str = "first", used: bool = True) -> dict[str, Any]:
    """A `first` table whose row 2 is partly covered by row 1, row 4 wholly (never reached)."""
    rows = [
        ([cell("eq", "north"), cell("lt", 500000), cell()], "a"),
        ([cell("eq", "north"), cell("between", [0, 1000000]), cell()], "b"),
        ([cell("ne", "north"), cell(), cell("is_true")], "c"),
        ([cell("eq", "north"), cell("lt", 100), cell()], "d"),
        ([cell(), cell(), cell()], "e"),
    ]
    doc = draft()
    doc["fields"] = RULE_FIELDS
    doc["rules"] = {
        "approver": {
            "name": "Approver",
            "inputs": ["region", "amount", "urgent"],
            "outputs": [{"key": "who", "type": "text"}],
            "hit": hit,
            "rows": [{"when": when, "then": {"who": who}} for when, who in rows],
        }
    }
    if used:  # inside the decision's branch: a nested rule step counts
        branch = doc["flows"][0]["stages"][0]["tasks"][1]["branches"][0]
        branch["steps"].insert(0, {"id": "look", "name": "Look", "rule": "approver"})
    return doc


def rows(doc: dict[str, Any]) -> dict[str, Any]:
    return {p.id: p for p in paths(doc) if p.id.startswith("rule:")}


def test_each_row_a_rule_step_uses_is_a_path_but_one_never_reached() -> None:
    found = rows(rule_draft())
    assert list(found) == ["rule:approver:1", "rule:approver:2", "rule:approver:3",
                           "rule:approver:5"]  # fmt: skip
    one = found["rule:approver:1"]
    assert one.tool == "test_rule_table" and one.flow == "buy"
    assert one.where == "rules.approver.rows[0]"
    assert one.as_dict()["tool"] == "test_rule_table"
    assert rows(rule_draft(used=False)) == {}


def test_each_rows_values_match_it_and_no_earlier_row() -> None:
    values = {k: p.script for k, p in rows(rule_draft()).items()}
    assert values["rule:approver:1"] == {
        "key": "approver", "values": {"region": "north", "amount": 499999, "urgent": None}
    }  # fmt: skip
    # row 2's low end (0) would match row 1 first: a bound past row 1's is taken
    assert values["rule:approver:2"]["values"] == {"region": "north", "amount": 500000,
                                                   "urgent": None}  # fmt: skip
    assert values["rule:approver:3"]["values"] == {"region": "south", "amount": None,
                                                   "urgent": True}  # fmt: skip
    assert values["rule:approver:5"]["values"] == {"region": None, "amount": None,
                                                   "urgent": None}  # fmt: skip
    assert "choose values" not in rows(rule_draft())["rule:approver:2"].hint


def test_a_unique_table_takes_each_rows_plain_values() -> None:
    doc = rule_draft("unique")
    doc["rules"]["approver"]["rows"] = doc["rules"]["approver"]["rows"][2:3]
    [only] = rows(doc).values()
    assert only.script["values"] == {"region": "south", "amount": None, "urgent": True}


def test_a_row_no_values_can_reach_says_so() -> None:
    doc = rule_draft()
    table = doc["rules"]["approver"]
    # rows 1 and 2 together hide row 3, which neither hides alone (the table's check sees one)
    table["rows"] = [
        {"when": [cell("eq", "north"), cell(), cell()], "then": {"who": "a"}},
        {"when": [cell("eq", "south"), cell(), cell()], "then": {"who": "b"}},
        {"when": [cell("in", ["north", "south"]), cell(), cell()], "then": {"who": "c"}},
    ]
    found = rows(doc)
    assert "rows before 3 match these values" in found["rule:approver:3"].hint
    assert "choose values" not in found["rule:approver:2"].hint


def test_a_case_run_never_proves_a_row_and_its_gap_names_test_rule_table() -> None:
    doc = rule_draft()
    run = Run(flow="buy", activities={"look", "big"}, case_status="completed")
    assert not [i for i in taken(doc, run) if i.startswith("rule:")]
    proved = {p.id for p in paths(doc)} - {"rule:approver:3"}
    [gap] = [g for g in coverage(doc, proved) if g.rule == "paths_proved"]
    assert gap.tool == "test_rule_table" and gap.path == "rules.approver.rows[2]"
    assert gap.message == "row 3 of rule table 'approver' isn't tested on this draft"


def test_a_malformed_rule_table_never_raises() -> None:
    doc = rule_draft()
    doc["rules"]["approver"]["rows"] = [{"when": "x"}, 3, {"when": [cell("between", "x"), 1]}]
    paths(doc)
    doc["rules"] = {"approver": None}
    assert rows(doc) == {}


@pytest.mark.parametrize(("op", "bound"), [("gt", 1e16), ("lt", -1e16), ("gt", 5), ("lt", 0.5)])
def test_a_value_past_a_bound_matches_its_cell_even_where_adding_1_rounds_back(
    op: str, bound: float
) -> None:
    """A float beyond 2**53 plus 1 is itself: the script value must still pass `gt` / `lt`."""
    from zm_schema.paths import _candidates, _hits

    cell = {"op": op, "value": bound}
    found = _candidates(cell, "number", None, [cell])
    assert found and all(_hits(cell, v) for v in found)


def test_a_flow_that_can_withdraw_has_a_withdraw_path() -> None:
    """Issue 405: proved when the withdraw event subprocess started; hold has no path."""
    doc = draft()
    assert not [i for i in ids(doc) if i.startswith("withdraw:")]
    doc["flows"][0]["controls"] = {"withdraw": {"who": []}, "hold": {"who": []}}
    found = [i for i in ids(doc) if i.startswith(("withdraw:", "hold:"))]
    assert found == ["withdraw:buy"]
    assert "withdraw:buy" in taken(doc, Run("buy", ["withdraw_start"]))
    assert "withdraw:buy" not in taken(doc, Run("buy", ["ask"]))
    assert "withdraw:buy" not in taken(doc, Run("other", ["withdraw_start"]))
    p = {p.id: p for p in paths(doc)}["withdraw:buy"]
    # withdrawn at its first open task: an `auto` before it would end a case of tasks only first
    assert [s["control"] for s in p.script["steps"]] == ["withdraw", None]


def test_two_flows_broadcasting_to_same_named_stages_have_a_path_each() -> None:
    """Greptile on #403 and #407: stage and broadcast keys are unique only within a flow, so the
    flow is part of the path, and only a run of that flow proves it."""
    doc = draft()
    first = doc["flows"][0]
    first["broadcasts"] = [{"key": "recheck", "label": "Re-check", "stages": ["s1"], "step": {}}]
    doc["flows"].append({**first, "key": "sell"})
    found = [i for i in ids(doc) if i.startswith("broadcast:")]
    assert found == ["broadcast:buy:recheck:s1", "broadcast:sell:recheck:s1"]
    run = Run("sell", [], [], "active", broadcasts=["recheck:s1"])
    assert [i for i in taken(doc, run) if i.startswith("broadcast:")] == [
        "broadcast:sell:recheck:s1"
    ]


def _split(p: str, *, lanes: bool = True) -> list[dict[str, Any]]:
    """A `route` decision on the amount, then (with `lanes`) a `both` lane block: steps `<p>_…`."""
    route = {
        "key": "route",
        "name": "Route",
        "branches": [{"label": "Big", "when": AMOUNT, "steps": [task(f"{p}_big")]}],
        "otherwise": [task(f"{p}_small")],
    }
    both = {"key": "both", "lanes": [[task(f"{p}_left")], [task(f"{p}_right")]]}
    return [route, both] if lanes else [route]


def test_same_named_decisions_and_lanes_in_two_stages_have_paths_each() -> None:
    """Block keys are unique only within a stage: Finance and Legal can both split cases at a
    `route` decision. Each one's branches and lanes are paths of their own, named by the flow and
    the stage, and proved by their own steps only."""
    finance = {"key": "finance", "department": "ops", "tasks": _split("fin")}
    legal = {"key": "legal", "department": "ops", "after": ["finance"], "tasks": _split("leg")}
    flow = {"key": "launch", "start": {"form": "start"}, "stages": [finance, legal]}
    doc = {"flows": [flow], "forms": draft()["forms"]}
    blocks = ("decision:", "lane:")
    assert [i for i in ids(doc) if i.startswith(blocks)] == [
        "decision:launch:finance:route:0",
        "decision:launch:finance:route:otherwise",
        "lane:launch:finance:both:0",
        "lane:launch:finance:both:1",
        "decision:launch:legal:route:0",
        "decision:launch:legal:route:otherwise",
        "lane:launch:legal:both:0",
        "lane:launch:legal:both:1",
    ]
    run = Run("launch", ["fin_big", "fin_left", "leg_small", "leg_right"], [], "completed")
    assert [i for i in taken(doc, run) if i.startswith(blocks)] == [
        "decision:launch:finance:route:0",
        "lane:launch:finance:both:0",
        "decision:launch:legal:route:otherwise",
        "lane:launch:legal:both:1",
    ]


def test_a_subflows_decision_is_listed_once_under_the_subflow() -> None:
    """A sub-flow two flows use is one process: its decision's paths are listed once, named by
    `subflows.<key>`, which no flow key can be (keys have no dot)."""
    checks = {"key": "checks", "department": "ops", "tasks": _split("sub", lanes=False)}
    flows = [
        {"key": k, "start": {"form": "start"}, "stages": [{"key": "do_checks", "use": "vetting"}]}
        for k in ("launch", "refit")
    ]
    doc = {
        "subflows": {"vetting": {"name": "Vetting", "stages": [checks]}},
        "flows": flows,
        "forms": draft()["forms"],
    }
    assert [i for i in ids(doc) if i.startswith("decision:")] == [
        "decision:subflows.vetting:checks:route:0",
        "decision:subflows.vetting:checks:route:otherwise",
    ]


def test_a_rows_values_name_a_day_or_a_person_that_matches_it() -> None:
    """Issue 498: what `next_steps` offers for a table over a date and whoever started the case."""
    doc = rule_draft()
    levels = [{"n": 1, "name": "Junior"}, {"n": 2, "name": "Lead"}]
    doc["org"] = {"departments": [{"key": "ops", "name": "Ops", "levels": levels}]}
    doc["fields"]["signed"] = {"type": "date", "label": "Signed"}
    lead, early = {"op": "is", "value": {"level": 2}}, {"op": "before", "value": "2027-01-01"}
    doc["rules"]["approver"] |= {
        "inputs": ["signed", "initiator"],
        "rows": [
            {"when": [early, {"op": "any"}], "then": {"who": "a"}},
            {"when": [{"op": "any"}, lead], "then": {"who": "b"}},
            {"when": [{"op": "on_or_after", "value": "2026-06-01"}, lead], "then": {"who": "c"}},
        ],
    }
    found = [p.script["values"] for p in rows(doc).values()]
    assert found[0] == {"signed": "2026-12-31", "initiator": None}
    # the third row is hidden by the second, so it's no path
    assert found[1:] == [{"signed": None, "initiator": {"department": "ops", "level": 2}}]


@pytest.mark.parametrize(
    ("op", "bound"),
    [
        ("on_or_after", "0001-01-01"),
        ("on_or_before", "9999-12-31"),
        ("after", "0001-01-01"),
        ("before", "9999-12-31"),
    ],
)
def test_the_calendars_first_and_last_day_are_bounds_too(op: str, bound: str) -> None:
    doc = rule_draft()
    doc["fields"]["signed"] = {"type": "date", "label": "Signed"}
    doc["rules"]["approver"] |= {
        "inputs": ["signed"],
        "rows": [{"when": [{"op": op, "value": bound}], "then": {"who": "a"}}],
    }
    [found] = [p.script["values"]["signed"] for p in rows(doc).values()]
    assert found == {"after": "0001-01-02", "before": "9999-12-30"}.get(op, bound)

"""Coverage (#350): what a draft is missing, each gap naming the agent tool that closes it.

Validation checks that what exists is consistent; coverage checks that nothing is missing: each
flow's list page, case page and nav item, department pages, Home's hero, statuses, lists."""

import copy
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from zm_schema import WorkflowV1, coverage
from zm_schema.coverage import RULES, Gap, reaches_nobody
from zm_schema.models import Checks

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


def template(key: str) -> dict[str, Any]:
    return json.loads((TEMPLATES / key / "workflow.json").read_text())


def rules(doc: dict[str, Any], severity: str | None = None) -> list[str]:
    return [g.rule for g in coverage(doc) if severity is None or g.severity == severity]


def gaps(doc: dict[str, Any], rule: str) -> list[Gap]:
    return [g for g in coverage(doc) if g.rule == rule]


@pytest.fixture
def full() -> dict[str, Any]:
    """The blank template made complete: a department page, a hero on Home, statuses set."""
    doc = template("blank")
    for item in doc["brief"]["items"]:
        item["state"] = "answered"
    doc["apps"]["pages"].append(
        {
            "key": "admin",
            "layout": "standard",
            "department": "admin",
            "regions": {"main": [{"block": "task_inbox"}]},
        }
    )
    doc["apps"]["nav"].append({"page": "admin", "label": "Admin", "visible_to": ["admin"]})
    home = doc["apps"]["pages"][0]
    assert home["key"] == "home"
    home["regions"]["hero"] = [{"block": "welcome_hero"}]
    doc["apps"]["pages"][1]["regions"]["aside"] = [{"block": "activity_feed"}]  # no lone table
    flow = doc["flows"][0]
    flow["statuses"] = [{"key": "open", "label": "Open"}]
    flow["stages"][0]["sets_status"] = {"start": "open"}
    flow["controls"] = {"close": {"who": [{"initiator": True}]}}
    flow["repair_by"] = [{"department": "admin", "level": 1}]
    WorkflowV1.model_validate(doc)
    assert coverage(doc) == [], coverage(doc)
    return doc


@pytest.mark.parametrize("key", ["blank", "qsr", "matrix-retail"])
def test_the_templates_have_no_error_gap(key: str) -> None:
    assert rules(template(key), "error") == []


def test_a_model_is_read_as_its_document() -> None:
    doc = template("matrix-retail")
    assert coverage(WorkflowV1.model_validate(doc)) == coverage(doc)


def test_gaps_are_errors_first_and_name_their_tool(full: dict[str, Any]) -> None:
    del full["apps"]["pages"][0]["regions"]["hero"]  # a warning
    full["apps"]["pages"] = [p for p in full["apps"]["pages"] if p["layout"] != "case"]
    found = coverage(full)
    assert [g.severity for g in found] == ["error", "warning"]
    assert all(g.tool and g.message and g.path for g in found)
    assert found[0].as_dict() == {
        "rule": "flow_case_page",
        "severity": "error",
        "path": "flows[0]",
        "message": found[0].message,
        "tool": found[0].tool,
        "phase": 6,  # Views (#353)
    }


# --- flow_list_page --------------------------------------------------------------------------


def test_flow_list_page_missing_names_the_flow_and_the_tool() -> None:
    doc = template("matrix-retail")
    doc["apps"]["pages"] = [p for p in doc["apps"]["pages"] if p["key"] != "sites"]
    doc["apps"]["nav"] = [n for n in doc["apps"]["nav"] if n["page"] != "sites"]
    # the department pages' tables show each department's share: they don't count
    (gap,) = gaps(doc, "flow_list_page")
    assert gap.severity == "error"
    assert gap.path == "flows[0]"
    assert "store_launch" in gap.message
    assert gap.tool == "add_object_views"


def test_flow_list_page_without_a_nav_item_is_an_error(full: dict[str, Any]) -> None:
    full["apps"]["nav"] = [n for n in full["apps"]["nav"] if n["page"] != "list"]
    (gap,) = gaps(full, "flow_list_page")
    assert gap.severity == "error"
    assert "'list'" in gap.message and "nav" in gap.message
    assert gap.tool == "add_object_views"


def test_a_case_table_without_a_flow_lists_the_first_flow(full: dict[str, Any]) -> None:
    table = full["apps"]["pages"][1]["regions"]["main"][0]
    assert table["block"] == "case_table"
    table["props"] = {}
    assert gaps(full, "flow_list_page") == []


def test_a_table_of_some_stages_or_on_a_department_page_is_no_list_page(
    full: dict[str, Any],
) -> None:
    lists = full["apps"]["pages"][1]
    lists["regions"]["main"][0]["props"]["stages"] = ["s1"]
    assert [g.rule for g in gaps(full, "flow_list_page")] == ["flow_list_page"]
    del lists["regions"]["main"][0]["props"]["stages"]
    lists["department"] = "admin"
    assert [g.rule for g in gaps(full, "flow_list_page")] == ["flow_list_page"]


def test_each_flow_needs_its_own_list_page(two_flows: dict[str, Any]) -> None:
    doc = copy.deepcopy(two_flows)
    first, second = (f["key"] for f in doc["flows"])
    doc["apps"] = {
        "nav": [{"page": "list", "label": "Cases", "visible_to": ["*"]}],
        "pages": [
            {
                "key": "list",
                "layout": "standard",
                "regions": {"main": [{"block": "case_table", "props": {"flow": first}}]},
            },
            *(
                {"key": f"case_{f}", "layout": "case", "flow": f, "regions": {}}
                for f in (first, second)
            ),
        ],
    }
    found = gaps(doc, "flow_list_page")
    assert [g.path for g in found] == ["flows[1]"]
    assert second in found[0].message


# --- flow_case_page --------------------------------------------------------------------------


def test_flow_case_page(full: dict[str, Any]) -> None:
    assert gaps(full, "flow_case_page") == []
    full["apps"]["pages"] = [p for p in full["apps"]["pages"] if p["layout"] != "case"]
    (gap,) = gaps(full, "flow_case_page")
    assert gap.severity == "error"
    assert gap.path == "flows[0]" and "main" in gap.message


def test_a_case_page_of_another_flow_does_not_count(full: dict[str, Any]) -> None:
    case = next(p for p in full["apps"]["pages"] if p["layout"] == "case")
    case["flow"] = "other"
    assert rules(full, "error") == ["flow_case_page"]


# --- department_page -------------------------------------------------------------------------


def test_department_page(full: dict[str, Any]) -> None:
    assert gaps(full, "department_page") == []
    full["apps"]["nav"] = [n for n in full["apps"]["nav"] if n["page"] != "admin"]
    (gap,) = gaps(full, "department_page")
    assert gap.severity == "warning"
    assert gap.tool == "add_department_page"
    assert "admin" in gap.message
    full["apps"]["pages"] = [p for p in full["apps"]["pages"] if p["key"] != "admin"]
    (gap,) = gaps(full, "department_page")
    assert gap.path == "org.departments[0]"


def test_a_department_owning_no_stage_needs_no_page(full: dict[str, Any]) -> None:
    full["org"]["departments"].append(
        {"key": "audit", "name": "Audit", "levels": [{"n": 1, "name": "Auditor"}]}
    )
    assert gaps(full, "department_page") == []


# --- home_hero -------------------------------------------------------------------------------


def test_home_hero(full: dict[str, Any]) -> None:
    assert gaps(full, "home_hero") == []
    del full["apps"]["pages"][0]["regions"]["hero"]
    (gap,) = gaps(full, "home_hero")
    assert gap.severity == "warning" and gap.tool == "place_block"
    assert gap.path == "apps.pages[0]"


def test_every_kpi_is_shown_by_a_tile() -> None:
    doc = template("matrix-retail")
    shown = gaps(doc, "home_hero")
    kpis = {k["key"] for k in doc["kpis"]}
    hidden = {g.message.split("'")[1] for g in shown}
    assert hidden < kpis  # the template places some KPIs, not every one
    doc["apps"]["pages"][1]["regions"].setdefault("hero", []).append(
        {
            "block": "kpi_strip",
            "props": {"tiles": [{"kind": "kpi", "kpi": k} for k in sorted(hidden)]},
        }
    )
    assert gaps(doc, "home_hero") == []


def test_a_trend_chart_shows_its_kpi(full: dict[str, Any]) -> None:
    full["kpis"] = [{"key": "done", "label": "Done", "type": "count", "to": "s1"}]
    (gap,) = gaps(full, "home_hero")
    assert gap.path == "kpis[0]"
    full["apps"]["pages"][0]["regions"]["main"].append(
        {"block": "trend_chart", "props": {"measure": {"kpi": "done"}}}
    )
    assert gaps(full, "home_hero") == []


# --- repair_by -------------------------------------------------------------------------------


def test_repair_by_unset_says_only_platform_owners_repair(full: dict[str, Any]) -> None:
    """#511: unset, nobody in the client may repair; the gap says so, as a hint."""
    del full["flows"][0]["repair_by"]
    (gap,) = gaps(full, "repair_by")
    assert (gap.severity, gap.path, gap.tool, gap.phase) == (
        "warning",
        "flows[0]",
        "set_flow_policy",
        4,
    )
    assert "platform owners" in gap.message
    full["flows"][0]["repair_by"] = [{"role": "anyone"}]
    assert gaps(full, "repair_by") == []


def test_a_management_department_is_nothing_special() -> None:
    """#511: the template that had relied on a department called `management` now names it."""
    doc = template("matrix-retail")
    assert gaps(doc, "repair_by") == []
    del doc["flows"][0]["repair_by"]
    assert [g.rule for g in gaps(doc, "repair_by")] == ["repair_by"]


# --- policy_reach ----------------------------------------------------------------------------


def test_a_policy_role_that_sees_no_case_is_pointed_out() -> None:
    """Issue 501: matrix-retail limits who sees which cases, so a role with no `sees` never meets
    the steps the policy names it for."""
    doc = template("matrix-retail")
    assert gaps(doc, "policy_reach") == []  # no policy
    role = {"key": "business_admin", "name": "Business admin"}
    doc["org"]["roles"] = [role]
    by = [{"role": "business_admin"}]
    doc["flows"][0]["reassign"] = {"exceptions": [{"only": "approvals", "by": by}]}
    (gap,) = gaps(doc, "policy_reach")
    assert (gap.severity, gap.path, gap.tool) == ("warning", "flows[0].reassign", "update_role")
    role["sees"] = "all"
    assert gaps(doc, "policy_reach") == []
    del role["sees"]
    for d in doc["org"]["departments"]:
        for level in d["levels"]:
            level.pop("scope", None)
    assert gaps(doc, "policy_reach") == []  # everyone sees every case


# --- flow_statuses ---------------------------------------------------------------------------


def test_flow_statuses(full: dict[str, Any]) -> None:
    assert gaps(full, "flow_statuses") == []
    del full["flows"][0]["stages"][0]["sets_status"]
    (gap,) = gaps(full, "flow_statuses")
    assert gap.severity == "warning" and gap.tool == "set_sets_status"
    full["flows"][0]["statuses"] = []
    (gap,) = gaps(full, "flow_statuses")
    assert gap.tool == "set_statuses"


def test_an_outcome_sets_a_status(full: dict[str, Any]) -> None:
    flow = full["flows"][0]
    del flow["stages"][0]["sets_status"]
    task = flow["stages"][0]["tasks"][0]
    task["outcomes"] = [{"id": "done", "label": "Done", "sets_status": "open"}]
    assert gaps(full, "flow_statuses") == []


# --- list_sources ----------------------------------------------------------------------------


def test_list_sources(full: dict[str, Any]) -> None:
    columns = [{"key": "name", "label": "Name"}]
    full["lists"] = [{"key": "cities", "label": "Cities", "columns": columns}]
    full["fields"]["city"] = {
        "type": "select",
        "label": "City",
        "options_from": {"list": "cities", "label": "name"},
    }
    full["fields"]["vendor"] = {"type": "text", "label": "Vendor", "source": {"list": "cities"}}
    assert gaps(full, "list_sources") == []
    full["lists"] = []
    found = gaps(full, "list_sources")
    assert [g.path for g in found] == ["fields.city.options_from.list", "fields.vendor.source.list"]
    assert all(g.severity == "error" and g.tool == "add_list" for g in found)


def test_a_draft_that_isnt_valid_still_gets_its_gaps() -> None:
    assert rules({"flows": "nope"}) == ["brief_empty"]
    want = ["flow_list_page", "flow_case_page", "brief_empty"]
    assert rules({"flows": [{"key": "f"}]}, "error") == want


def test_a_table_with_an_empty_stages_filter_lists_nothing(full: dict[str, Any]) -> None:
    """The browser's inTableScope keeps no case for `stages: []`: it is no list page."""
    full["apps"]["pages"][1]["regions"]["main"][0]["props"]["stages"] = []
    assert [g.rule for g in gaps(full, "flow_list_page")] == ["flow_list_page"]


MALFORMED: list[Any] = [
    {"schema_version": 9, "flows": [{"key": []}]},
    {"flows": [{"key": {"a": 1}, "stages": "nope", "statuses": [1]}]},
    {"flows": [{"key": "f", "stages": [1, "x", {"use": []}, {"use": "missing"}]}]},
    {"flows": [{"key": "f", "stages": [{"department": ["d"]}]}], "subflows": []},
    {"flows": [{"key": "f", "stages": [{"use": "s"}]}], "subflows": {"s": {"stages": [7]}}},
    {"flows": [{"key": "f"}], "apps": {"pages": [{"key": [], "regions": "r"}], "nav": "n"}},
    {"flows": [{"key": "f"}], "apps": {"pages": [{"key": "p", "regions": {"main": "x"}}]}},
    {"flows": [{"key": "f"}], "apps": {"pages": [{"key": "p", "regions": {"main": [1]}}]}},
    {
        "flows": [{"key": "f"}],
        "apps": {
            "pages": [
                {"key": "p", "department": {}, "flow": [], "layout": "case"},
                {"key": "q", "regions": {"m": [{"block": "case_table", "props": {"flow": []}}]}},
                {"key": "r", "regions": {"m": [{"block": "kpi_strip", "props": "x"}]}},
                {
                    "key": "s",
                    "regions": {"m": [{"block": "x", "props": {"tiles": [1, {"kpi": []}]}}]},
                },
                {"key": "t", "regions": {"m": [{"block": "x", "props": {"measure": {"kpi": {}}}}]}},
            ],
            "nav": [1, {"page": []}, {"page": "p"}],
        },
    },
    {"flows": [{"key": "f"}], "org": {"departments": [{"key": []}, 3, {"key": "d"}]}},
    {"flows": [{"key": "f"}], "kpis": [{"key": []}, "k", {"key": "k"}]},
    {"flows": [{"key": "f"}], "fields": [{"options_from": {"list": []}}]},
    {"flows": [{"key": "f"}], "fields": {"a": {"options_from": {"list": []}}, "b": 3}},
    {"flows": [{"key": "f"}], "lists": [{"key": []}, 2], "fields": {"a": {"source": "x"}}},
    {"flows": [1, None, []], "apps": [], "org": [], "kpis": {}, "lists": {}},
    {"flows": None},
    {},
]


@pytest.mark.parametrize("doc", MALFORMED)
def test_a_malformed_draft_never_raises(doc: dict[str, Any]) -> None:
    for gap in coverage(doc):
        assert gap.severity in ("error", "warning") and isinstance(gap.message, str)


def test_a_flow_key_that_isnt_a_string_has_no_pages() -> None:
    doc: dict[str, Any] = {"schema_version": 9, "flows": [{"key": []}]}
    assert rules(doc, "error") == ["flow_list_page", "flow_case_page", "brief_empty"]


# --- #353: phases ------------------------------------------------------------------------------


def test_who_a_case_that_skips_stages_would_reach() -> None:
    """Issue 526: a step's field is there when the case holds it or a step still ahead asks."""
    doc = template("blank")
    dept = doc["org"]["departments"][0]
    me = {"department": dept["key"], "level": dept["levels"][0]["n"]}
    people = ("lead", "boss", "helper")
    doc["fields"] |= {k: {"type": "user", "label": k.title(), "required": True} for k in people}
    doc["forms"] |= {
        k: {"sections": [{"key": "s", "title": "S", "rows": [[{"field": k}]]}]} for k in people
    }

    def task(tid: str, form: str | None = None, **more: Any) -> dict[str, Any]:
        out = {"id": tid, "name": tid.title(), "performer": me, **more}
        return out | ({"form": form} if form else {})

    def stage(key: str, *tasks: Any, after: Sequence[str] = ()) -> dict[str, Any]:
        base = {"key": key, "name": key, "department": dept["key"], "after": list(after)}
        return {**base, "tasks": list(tasks)}

    by = {k: {"performer": {"from_field": k}} for k in people}
    approval = {"chain": [{"approver": {"from_field": "boss"}}]}
    lanes = [[task("ask_boss", "boss")], [task("helped", **by["helper"])]]
    doc["subflows"] = {"sub": {"name": "Sub", "stages": [stage("inner", task("do", **by["lead"]))]}}
    doc["flows"][0]["stages"] = [
        stage("one", task("ask_lead", "lead"), task("ask_helper", "helper")),
        stage("two", {"key": "both", "lanes": lanes}, task("sign", approval=approval))
        | {"after": ["one"]},
        {"key": "three", "use": "sub", "after": ["two"]},
    ]
    WorkflowV1.model_validate(doc)
    key = doc["flows"][0]["key"]
    assert reaches_nobody(doc, key, [], []) == []
    assert reaches_nobody(doc, key, ["one"], []) == [("Helped", "helper"), ("Do", "lead")]
    assert reaches_nobody(doc, key, ["one"], ["lead", "helper"]) == []
    assert reaches_nobody(doc, key, ["one", "two"], []) == [("Do", "lead")]
    assert reaches_nobody(doc, key, ["one", "two", "three"], []) == []
    # a fallback's group has the step then (issue 488)
    kept = copy.deepcopy(doc)
    kept["flows"][0]["stages"][1]["tasks"][0]["lanes"][1][0]["performer"]["fallback"] = me
    assert reaches_nobody(kept, key, ["one"], []) == [("Do", "lead")]
    # a step done per item, one a watch adds, and one that cleans up after a stage behind it
    doc["fields"]["helpers"] = {"type": "user", "label": "Helpers", "multiple": True}
    doc["fields"]["fee"] = {"type": "number", "label": "Fee"}
    one, two, _ = doc["flows"][0]["stages"]
    refund = task("refund", **by["boss"])
    each = {"key": "each", "for_each": "helpers", "steps": [task("ring", **by["lead"])]}
    alert = {"add_step": task("warn", **by["helper"])}
    watch = {"key": "dear", "when": {"field": "fee", "op": "gt", "value": 5}, "then": alert}
    many = {**two, "tasks": [each], "watch": [watch]}
    doc["flows"][0]["stages"] = [{**one, "cleanup": [refund]}, many]
    lost = [("Ring", "lead"), ("Warn", "helper"), ("Refund", "boss")]
    assert sorted(reaches_nobody(doc, key, ["one"], [])) == sorted(lost)
    assert reaches_nobody(doc, key, ["one"], people) == []
    doc["flows"][0]["stages"] = [one, two]
    # an approver its own task's form names is known by then
    doc["flows"][0]["stages"][1]["tasks"] = [task("sign", "boss", approval=approval)]
    assert reaches_nobody(doc, key, ["one"], ["lead"]) == []


def test_every_rule_and_brief_part_has_one_phase() -> None:
    import re
    import sys
    from typing import get_args

    from zm_schema import PHASES
    from zm_schema.models import BriefPart

    module = sys.modules["zm_schema.coverage"]  # the package's `coverage` is the function
    emitted = set(re.findall(r'Gap\(\s*"(\w+)"', Path(module.__file__).read_text()))
    assert emitted <= set(module.RULE_PHASE), emitted - set(module.RULE_PHASE)
    assert set(module.PART_PHASE) == set(get_args(BriefPart))
    assert all(1 <= n <= len(PHASES) for n in module.RULE_PHASE.values())
    assert all(1 < n < module.BEFORE_PUBLISH for n in module.PART_PHASE.values())
    assert len(PHASES) == 9 and PHASES[module.BEFORE_PUBLISH - 1] == "Proof"


def test_an_open_brief_item_is_phase_1_and_a_missing_page_phase_6() -> None:
    from zm_schema import current_phase, phases

    doc = template("blank")
    doc["brief"] = {"items": [{"id": "capex", "part": "approvals", "ask": "Who?", "state": "open"}]}
    found = coverage(doc)
    assert current_phase(found) == 1
    listed = phases(found)
    assert [p["phase"] for p in listed] == list(range(1, 10))
    assert listed[0]["gaps"] == 1  # the open item
    assert "approvals" in listed[3]["parts"] and listed[3]["name"] == "Rules"
    doc["brief"]["items"][0]["state"] = "answered"
    assert current_phase(coverage(doc)) is None
    doc["apps"]["pages"] = [p for p in doc["apps"]["pages"] if p.get("layout") != "case"]
    found = coverage(doc)
    assert current_phase(found) == 6
    assert phases(found)[5]["gaps"] == sum(g.phase == 6 for g in found) > 0


# --- issue 350 comment (Shrey): a case page with no blocks --------------------------------------


@pytest.mark.parametrize("key", ["blank", "qsr", "matrix-retail"])
def test_a_flow_whose_case_page_has_every_region_empty_is_an_error(key: str) -> None:
    """Seen on test-client v2: the agent made the case page with every region empty, Publish took
    it, and `/app/cases/<code>` drew a blank page (the app's own page is used only with none)."""
    doc = template(key)
    pages = doc["apps"]["pages"]
    at = next(i for i, p in enumerate(pages) if p.get("layout") == "case")
    assert not [g for g in coverage(doc) if g.rule == "flow_case_page"]
    pages[at]["regions"] = {region: [] for region in pages[at]["regions"]}
    [gap] = [g for g in coverage(doc) if g.rule == "flow_case_page"]
    assert (gap.severity, gap.path, gap.tool) == ("error", f"apps.pages[{at}]", "add_object_views")
    assert "no case_header" in gap.message and "empty page" in gap.message


def test_a_case_page_without_case_header_is_an_error_and_with_it_isnt() -> None:
    doc = template("matrix-retail")
    page = next(p for p in doc["apps"]["pages"] if p.get("layout") == "case")
    page["regions"]["header"] = [{"block": "case_fields", "props": {}}]
    assert [g.rule for g in coverage(doc) if g.severity == "error"] == ["flow_case_page"]
    page["regions"]["header"] = [{"block": "case_header", "props": {}}]
    assert not [g for g in coverage(doc) if g.severity == "error"]


def test_the_first_case_page_of_a_flow_is_the_one_judged() -> None:
    """The app opens the first `layout: case` page for its flow: a later full one doesn't help."""
    doc = template("blank")
    pages = doc["apps"]["pages"]
    at = next(i for i, p in enumerate(pages) if p.get("layout") == "case")
    full = copy.deepcopy(pages[at]) | {"key": "case_full"}
    pages[at]["regions"] = {}
    pages.append(full)
    assert [g.path for g in coverage(doc) if g.rule == "flow_case_page"] == [f"apps.pages[{at}]"]


# --- #388: condition_matrix --------------------------------------------------------------------

MATRIX_FIELDS = {
    "region": {"type": "select", "label": "Region", "options": [
        {"id": r, "label": r.title()} for r in ("north", "south", "west")]},
    "category": {"type": "select", "label": "Category", "options": [
        {"id": c, "label": c.title()} for c in ("fitout", "it")]},
    "amount": {"type": "currency", "label": "Amount"},
    "urgent": {"type": "yes_no", "label": "Urgent"},
    "total": {"type": "line_items", "label": "Lines"},
    "site": {"type": "text", "label": "Site"},
}  # fmt: skip
CELLS = [
    {
        "all": [
            {"field": "region", "op": "eq", "value": r},
            {"field": "amount", "op": op, "value": v},
        ]
    }  # fmt: skip
    for r in ("north", "south", "west")
    for op, v in (("lte", 1000000), ("gt", 1000000))
]
"""6 conditions over region and amount: a matrix."""


def task(tid: str, **more: Any) -> dict[str, Any]:
    return {"id": tid, "name": tid, "performer": {"department": "admin", "level": 1}, **more}


def decision(whens: list[Any], **more: Any) -> dict[str, Any]:
    branches = [
        {"label": f"b{i}", "when": w, "steps": [task(f"t{i}")]} for i, w in enumerate(whens)
    ]
    return {"key": "approver", "name": "Approver", "branches": branches, **more}


def with_items(full: dict[str, Any], *items: Any) -> dict[str, Any]:
    doc = copy.deepcopy(full)
    doc["fields"].update(copy.deepcopy(MATRIX_FIELDS))
    doc["flows"][0]["stages"][0]["tasks"] = [task("raise"), *items]
    return doc


def test_a_decision_over_two_fields_with_six_branches_is_a_matrix(full: dict[str, Any]) -> None:
    [gap] = gaps(with_items(full, decision(CELLS)), "condition_matrix")
    assert gap.severity == "warning" and gap.tool == "set_rule_table" and gap.phase == 4
    assert gap.path == "flows[0].stages[0].tasks[1]"
    assert "decision 'approver' has 6 branches over 'region', 'amount'" in gap.message
    assert "set_rule_table" in gap.message


def test_routes_and_an_approval_chain_are_matrices_too(full: dict[str, Any]) -> None:
    routes = [{"when": w, "to": "raise", "label": f"r{i}"} for i, w in enumerate(CELLS)]
    chain = [{"approver": {"department": "admin", "level": 1}, "when": w} for w in CELLS[:4]]
    doc = with_items(full, task("route_me", route=routes), task("ok", approval={"chain": chain}))
    found = gaps(doc, "condition_matrix")
    assert [g.path for g in found] == [
        "flows[0].stages[0].tasks[1].route",
        "flows[0].stages[0].tasks[2].approval.chain",
    ]  # one warning each, in order: a duplicate fails
    assert "{rule, output}" in found[1].message


def test_the_routes_of_each_button_are_a_lookup_of_their_own(full: dict[str, Any]) -> None:
    """Issue 496: 3 after Yes and 3 after No are no matrix; 6 after Yes are."""
    buttons = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]

    def found(*picked: str) -> list[str]:
        routes = [
            {"when": w, "to": "raise", "label": f"r{i}", "outcome": o}
            for i, (w, o) in enumerate(zip(CELLS, picked, strict=True))
        ]
        doc = with_items(full, task("ask", outcomes=buttons, route=routes))
        return [g.path for g in gaps(doc, "condition_matrix")]

    assert found("yes", "yes", "yes", "no", "no", "no") == []
    assert found(*["yes"] * 6) == ["flows[0].stages[0].tasks[1].route"]


def test_a_nested_decision_and_a_shared_subflow_warn_once_at_their_path(
    full: dict[str, Any],
) -> None:
    lanes = {"key": "both", "lanes": [[decision(CELLS)], [task("other")]]}
    doc = with_items(full, lanes)
    assert [g.path for g in gaps(doc, "condition_matrix")] == [
        "flows[0].stages[0].tasks[1].lanes[0][0]"
    ]
    doc = with_items(full)
    doc["subflows"] = {
        "approve": {
            "stages": [
                {"key": "check", "name": "Check", "department": "admin", "tasks": [decision(CELLS)]}
            ]
        }
    }
    second = copy.deepcopy(doc["flows"][0]) | {"key": "second"}
    doc["flows"].append(second)
    for flow in doc["flows"]:
        flow["stages"].append({"use": "approve"})
    assert [g.path for g in gaps(doc, "condition_matrix")] == [
        "subflows.approve.stages[0].tasks[0]"
    ]  # fmt: skip


@pytest.mark.parametrize(
    "whens, more",
    [
        (CELLS[:3], {}),  # 3 branches
        ([{"field": "amount", "op": "gt", "value": n} for n in range(6)], {}),  # 1 field
        (CELLS, {"mode": "all"}),  # every branch that holds runs: not one lookup
    ],
)
def test_too_few_rows_one_field_or_mode_all_is_no_matrix(
    full: dict[str, Any], whens: list[Any], more: dict[str, Any]
) -> None:
    assert gaps(with_items(full, decision(whens, **more)), "condition_matrix") == []


@pytest.mark.parametrize(
    "leaf",
    [
        {"sum": "total", "op": "gt", "value": 5},
        {"field": "amount", "op": "gt", "value": {"field": "region"}},
        {"not": {"field": "region", "op": "eq", "value": "north"}},
        {"rule": "approver", "output": "level", "is": 2},
    ],
)
def test_a_leaf_that_cant_be_a_cell_is_no_matrix(full: dict[str, Any], leaf: Any) -> None:
    whens = [*CELLS[:5], {"all": [{"field": "urgent", "op": "is_true"}, leaf]}]
    assert gaps(with_items(full, decision(whens)), "condition_matrix") == []


def test_a_value_a_table_cell_refuses_is_no_matrix(full: dict[str, Any]) -> None:
    """A text value with a double quote is a valid condition but not a valid cell: moving these
    branches into a table would only give the owner a table that's refused."""
    whens = [
        {"all": [{"field": "site", "op": "eq", "value": f'Mall "{i}"'},
                 {"field": "amount", "op": "gt", "value": i}]}
        for i in range(6)
    ]  # fmt: skip
    assert gaps(with_items(full, decision(whens)), "condition_matrix") == []
    plain = [{"all": [{"field": "site", "op": "eq", "value": f"Mall {i}"},
                      {"field": "amount", "op": "gt", "value": i}]} for i in range(6)]  # fmt: skip
    assert len(gaps(with_items(full, decision(plain)), "condition_matrix")) == 1


def test_a_yes_no_and_an_any_can_be_cells(full: dict[str, Any]) -> None:
    whens = [*CELLS[:5], {"any": [{"field": "urgent", "op": "is_true"},
                                  {"field": "category", "op": "in", "value": ["it"]}]}]  # fmt: skip
    assert len(gaps(with_items(full, decision(whens)), "condition_matrix")) == 1


def test_branches_on_a_rule_tables_output_are_no_matrix(full: dict[str, Any]) -> None:
    whens = [{"rule": "approver", "output": "who", "is": w} for w in "abcdef"]
    doc = with_items(full, {"id": "look", "name": "Look", "rule": "approver"}, decision(whens))
    assert gaps(doc, "condition_matrix") == []


@pytest.mark.parametrize("key", ["blank", "qsr", "matrix-retail"])
def test_no_template_has_a_matrix(key: str) -> None:
    assert gaps(template(key), "condition_matrix") == []


@pytest.mark.parametrize(
    ("setting", "warns"),
    [
        ({"min_conditions": 7}, False),
        ({"min_conditions": 6, "min_fields": 3}, False),
        ({"min_conditions": 6, "min_fields": 2}, True),
        ({"enabled": False}, False),
    ],
)
def test_a_client_sets_its_own_matrix_thresholds(
    full: dict[str, Any], setting: dict[str, Any], warns: bool
) -> None:
    doc = with_items(full, decision(CELLS))
    doc["checks"] = {"condition_matrix": setting}
    Checks.model_validate(doc["checks"])  # the setting itself is valid
    assert bool(gaps(doc, "condition_matrix")) is warns


def test_a_flow_nobody_can_withdraw_or_close_a_case_of_warns(full: dict[str, Any]) -> None:
    """Issue 526: either control is a way out; hold alone isn't."""
    who = {"who": [{"initiator": True}]}
    full["flows"][0]["controls"] = {"withdraw": who}
    assert gaps(full, "flow_exits") == []
    full["flows"][0]["controls"] = {"hold": who}
    [gap] = gaps(full, "flow_exits")
    assert (gap.severity, gap.path, gap.tool) == ("warning", "flows[0]", "set_flow_controls")
    del full["flows"][0]["controls"]
    assert len(gaps(full, "flow_exits")) == 1


# --- issue 539: a case that names nothing, reaches nobody or has no place ----------------------


def test_every_rule_has_a_title_and_what_nobody_can_pass() -> None:
    from zm_schema.coverage import RULES

    assert all(rule.title and 1 <= rule.phase <= 9 for rule in RULES.values())
    fixed = {k for k, rule in RULES.items() if not rule.passable}
    draft = {"invalid", "page_name", "owner_decision", "unique_clash", "empty_stage"}
    assert fixed == draft | {"not_published"}


def test_an_empty_brief_is_phase_1(full: dict[str, Any]) -> None:
    from zm_schema import current_phase

    full["brief"] = {"items": []}
    assert rules(full, "error") == ["brief_empty"] and current_phase(coverage(full)) == 1


def test_a_start_that_asks_nothing_has_no_central_object(full: dict[str, Any]) -> None:
    form = full["forms"][full["flows"][0]["start"]["form"]]
    form["sections"] = []
    (gap,) = gaps(full, "central_object")
    assert (gap.path, gap.severity, gap.tool) == ("flows[0].start.form", "error", "arrange_form")
    full["flows"][0]["schedule"] = {"every": "month"}  # the platform makes its cases
    assert gaps(full, "central_object") == []
    full["flows"] = []
    assert [g.message for g in gaps(full, "central_object")] == ["there is no flow yet"]


def test_a_step_whose_field_may_be_empty_may_reach_nobody(full: dict[str, Any]) -> None:
    start, task = full["flows"][0]["start"]["form"], full["flows"][0]["stages"][0]["tasks"][0]
    full["fields"]["owner"] = {"type": "user", "label": "Owner"}
    task["performer"] = {"from_field": "owner"}
    (gap,) = gaps(full, "step_holder")
    assert gap.path.endswith("tasks[0].performer") and "no form asks for 'owner'" in gap.message
    full["forms"][start]["sections"][0]["rows"].append([{"field": "owner"}])
    assert gaps(full, "step_holder") == []  # the start form refuses it empty
    section = full["forms"][start]["sections"][0]
    section["hidden_below_level"] = {"department": "admin", "level": 2}  # not on everyone's form
    assert "make it required" in gaps(full, "step_holder")[0].message
    del section["hidden_below_level"]
    task["performer"] = {"initiator": True}
    task["sla"] = {"due": "P1D", "escalate": [{"after": "P2D", "to": {"from_field": "owner"}}]}
    assert gaps(full, "step_holder") == []
    (gap,) = gaps(full, "deadline_nobody")  # no form asks for it on an escalation's behalf
    assert gap.severity == "warning" and "make it required" in gap.message
    task["approval"] = {"chain": [{"approver": {"from_field": "owner"}}]}
    assert gaps(full, "deadline_nobody") == gaps(full, "approver_holder") == []
    full["fields"]["owner"]["hidden"] = True
    (gap,) = gaps(full, "approver_holder")
    assert gap.severity == "error" and "approval 1" in gap.message


def test_a_step_reads_only_a_field_asked_for_before_it() -> None:
    """A later form, one in a lane beside it, or one no step uses fills nothing in time."""

    def step(key: str, form: str | None = None, **more: Any) -> dict[str, Any]:
        who = {"performer": {"initiator": True}} | more
        return {"id": key, "name": key.title(), **who} | ({"form": form} if form else {})

    own = {"performer": {"from_field": "owner"}}
    ask, do = step("ask", "pick"), step("act", **own)
    doc = template("blank")
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    doc["forms"]["pick"] = {"sections": [
        {"key": "who", "title": "Who", "rows": [[{"field": "owner"}]]}]}  # fmt: skip
    first, department = doc["flows"][0]["stages"], doc["org"]["departments"][0]["key"]

    def stage(key: str, *tasks: Any, after: Sequence[Any] = ()) -> dict[str, Any]:
        return {"key": key, "name": key.title(), "department": department, "after": [*after],
                "tasks": [*tasks]}  # fmt: skip

    def late(*stages: Any, sub: Any = None) -> bool:
        first[:] = stages
        doc["subflows"] = {"shared": {"name": "Shared", "stages": sub}} if sub else {}
        WorkflowV1.model_validate(doc, context={"structural_only": True})
        found = gaps(doc, "step_holder")
        assert all("no form asks for 'owner' before it" in g.message for g in found)
        return bool(found)

    assert late(stage("one", do))  # nothing uses the form
    assert late(stage("one", do, ask))
    assert not late(stage("one", ask, do))
    assert late(stage("one", {"key": "both", "lanes": [[ask], [do]]}))
    assert not late(stage("one", {"key": "both", "lanes": [[ask], [step("x")]]}, do))
    assert late(stage("one", ask), stage("two", do))  # at the same time
    assert not late(stage("one", ask), stage("two", do, after=["one"]))
    shared = {"use": "shared", "key": "us"}
    assert late(stage("one", ask), shared, sub=[stage("two", do)])
    assert not late(stage("one", ask), shared | {"after": ["one"]}, sub=[stage("two", do)])


def test_a_case_page_has_a_place_for_what_people_do(full: dict[str, Any]) -> None:
    page = next(p for p in full["apps"]["pages"] if p["layout"] == "case")
    page["regions"] = {"header": [{"block": "case_header"}]}
    found = gaps(full, "feature_place")
    assert ["case_tasks" in g.message or "case_comments" in g.message for g in found] == [True] * 2
    full["flows"][0]["correct_by"] = {"who": []}
    assert "correct a value" in gaps(full, "feature_place")[2].message


def test_an_unproved_path_is_a_new_problem_once_the_process_changes() -> None:
    doc = template("blank")

    def ids(d: dict[str, Any]) -> list[str]:
        return [g.id for g in coverage(d, ()) if g.rule == "paths_proved"]

    before = ids(doc)
    looks = copy.deepcopy(doc)
    looks["apps"]["nav"][0]["label"] = "Start here"
    looks["flows"][0]["stages"][0]["name"] = "Another stage"
    assert before and ids(looks) == before
    moved = copy.deepcopy(doc)
    moved["flows"][0]["stages"][0]["key"] = "another"
    assert not set(ids(moved)) & set(before)


# --- issue 730: pages that won't work, named before Publish -------------------------------------

SEARCH = {"block": "case_search", "props": {"layout": "filter_rail", "filters": ["stage"]}}


def test_a_search_of_every_case_is_the_flows_list_page(full: dict[str, Any]) -> None:
    """The guide says to use one as the main list, and Publish refused the page."""
    listing = full["apps"]["pages"][1]
    search = copy.deepcopy(SEARCH)
    listing["regions"] = {"main": [search]}
    assert gaps(full, "flow_list_page") == []
    search["props"]["stages"] = [full["flows"][0]["stages"][0]["key"]]  # not every case
    assert [g.rule for g in gaps(full, "flow_list_page")] == ["flow_list_page"]
    del search["props"]["stages"]
    listing["department"] = "admin"  # nor a department's share
    assert [g.rule for g in gaps(full, "flow_list_page")] == ["flow_list_page"]


def second_flow(doc: dict[str, Any]) -> None:
    flow = copy.deepcopy(doc["flows"][0])
    doc["flows"].append({**flow, "key": "vendor", "name": "Vendors"})


@pytest.mark.parametrize(
    ("block", "props"),
    [
        ("case_table", {}),
        ("case_search", SEARCH["props"]),
        ("case_chart", {"design": "ranked", "by": "stage"}),
        ("trend_chart", {"measure": {"started": True}}),
        ("flow_map", {}),
        ("stage_pipeline", {}),
        ("kpi_strip", {"tiles": [{"kind": "kpi", "kpi": "k"}, {"kind": "open_cases"}]}),
        ("welcome_hero", {"start": True}),
    ],
)
def test_with_several_flows_a_block_says_which_it_shows(
    full: dict[str, Any], block: str, props: dict[str, Any]
) -> None:
    page = {"key": "p", "layout": "standard", "regions": {"main": [{"block": block}]}}
    placed = page["regions"]["main"][0]
    placed["props"] = props
    full["apps"]["pages"].append(page)
    assert gaps(full, "block_flow") == []  # one flow: nothing to mistake it for
    second_flow(full)
    [gap] = [g for g in gaps(full, "block_flow") if "page 'p'" in g.message]
    at = len(full["apps"]["pages"]) - 1
    assert gap.path == f"apps.pages[{at}].regions.main[0].props.flow" and gap.severity == "error"
    assert f"block '{block}'" in gap.message and gap.tool == "update_block"
    assert RULES["block_flow"].stop == "publish"
    placed["props"] = {**props, "flow": "vendor"}
    assert not [g for g in gaps(full, "block_flow") if "page 'p'" in g.message]


@pytest.mark.parametrize("bad", [3, "x", None, [3], [None], {"kpi": 3}, {}])
def test_a_draft_whose_props_make_no_sense_is_still_read(full: dict[str, Any], bad: Any) -> None:
    """`coverage` reads a draft that isn't valid yet: its problems are named, not a crash."""
    second_flow(full)
    props = dict.fromkeys(("tiles", "measure", "start", "stages", "behind", "by"), bad)
    blocks = ("welcome_hero", "kpi_strip", "case_chart", "trend_chart", "case_search")
    odd: list[Any] = [{"block": b, "props": props} for b in blocks]
    odd += [{"block": "case_chart", "props": bad}, {"block": bad}, bad]
    full["apps"]["pages"].append({"key": "p", "layout": "standard", "regions": {"main": odd}})
    coverage(full)


def test_a_block_that_needs_no_flow_or_takes_its_pages_isnt_stopped(full: dict[str, Any]) -> None:
    second_flow(full)
    regions = {
        "main": [
            {"block": "task_inbox"},
            {"block": "activity_feed"},
            {"block": "kpi_strip", "props": {"tiles": [{"kind": "kpi", "kpi": "k"}]}},
            {"block": "welcome_hero", "props": {"summary": "tasks"}},
            {"block": "trend_chart", "props": {"measure": {"kpi": "k"}}},
            {"block": "stage_pipeline"},
            {"block": "flow_map"},
        ]
    }
    full["apps"]["pages"].append(
        {"key": "p", "layout": "standard", "flow": "vendor", "regions": regions}
    )
    assert not [g for g in gaps(full, "block_flow") if "page 'p'" in g.message]


def test_a_page_that_doesnt_work_well_is_a_gap_that_stops_nothing(full: dict[str, Any]) -> None:
    """So the console, `next_steps` and Publish list what `validate_draft` says of a page."""
    full["apps"]["pages"][1]["regions"] = {"hero": [SEARCH], "main": [copy.deepcopy(SEARCH)]}
    [gap] = gaps(full, "page_design")
    assert gap.path == "apps.pages[1].regions.main[0]" and gap.severity == "warning"
    assert "page 'list'" in gap.message and "block 'case_search'" in gap.message
    assert RULES["page_design"].stop is None


def test_a_problem_that_got_worse_is_a_new_one() -> None:
    """Greptile on #735's PR: only a path goes by its id; the headcount is in the message."""

    def gap(rule: str, message: str) -> Gap:
        return Gap(rule, "warning", "flows", message, "", "Legal L2", "same steps")

    three, one = "Legal L2 has 3 people and needs 4", "Legal L2 has 1 person and needs 4"
    assert gap("approver_alone", three).id != gap("approver_alone", one).id
    assert gap("paths_proved", "step 'A'").id == gap("paths_proved", "step 'B'").id

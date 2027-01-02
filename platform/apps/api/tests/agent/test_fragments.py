"""`import_fragment` (#227): a flow or one stage copied with what it needs, from this draft, a
template or another client's published release."""

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import drafts
from zm_api.agent import fragments
from zm_compiler import compile as compile_release
from zm_schema import migrate

from .test_tools import WATCH, FakeSources, call, held, qsr, stage, vendors  # noqa: F401

Doc = dict[str, Any]


def args(source: Doc, pick: Doc, into: Doc, prefix: str | None = None) -> Doc:
    return {
        "source": {"draft": False, "template": None, "client": None, "version": None, **source},
        "pick": {"flow": None, "stage": None, **pick},
        "into": {"after": [], **into},
        "prefix": prefix,
        "draft_sha256": None,
    }


def stage_of(key: str, into: str = "store_launch", **more: Any) -> Doc:
    return args(
        {"template": "qsr"}, {"stage": {"flow": "store_launch", "key": key}}, {"flow": into}, **more
    )


def keys(doc: Doc) -> list[str]:
    return [s["key"] for s in doc["flows"][0]["stages"]]


def test_import_stage_adds_fields_forms_and_missing_departments(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc["org"]["departments"] = [
        d for d in held.doc["org"]["departments"] if d["key"] != "design"
    ]
    for s in held.doc["flows"][0]["stages"]:  # nothing of the draft uses design now
        if s["department"] == "design":
            s["department"] = "bd"
    result = call(
        held,
        "import_fragment",
        args(
            {"template": "qsr"},
            {"stage": {"flow": "store_launch", "key": "store_design"}},
            {"flow": "store_launch", "after": ["bd_qualification"]},
        ),
    )
    assert result["ok"], result
    assert keys(held.doc)[-1] == "store_design"
    imported = stage(held.doc, "store_design")
    assert imported["after"] == ["bd_qualification"]
    assert "layout_file" in held.doc["fields"] and "qsr_layout" in held.doc["forms"]
    assert any(d["key"] == "design" for d in held.doc["org"]["departments"])
    assert result["summary"].startswith(
        "Imported stage store_design from template qsr into store_launch: added "
    )
    assert "department design" in result["summary"] and "renamed" not in result["summary"]
    assert held.log[-1]["tool"] == "import_fragment"


def test_collisions_need_a_prefix_and_are_renamed_everywhere(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc["fields"]["layout_file"] = {"type": "text", "label": "Layout notes"}
    before = copy.deepcopy(held.doc)
    refused = call(held, "import_fragment", stage_of("store_design"))
    assert refused["ok"] is False
    assert refused["summary"] == "These ids exist already: layout_file. Pass a prefix"
    assert held.doc == before
    done = call(held, "import_fragment", stage_of("store_design", prefix="q"))
    assert done["ok"], done
    assert "renamed layout_file→q_layout_file" in done["summary"]
    review = stage(held.doc, "store_design")["tasks"][1]
    assert review["show"] == ["q_layout_file"]
    cells = held.doc["forms"]["qsr_layout"]["sections"][0]["rows"][0]
    assert cells == [{"field": "q_layout_file"}]
    assert held.doc["fields"]["q_layout_file"]["type"] == "document"
    assert held.doc["fields"]["layout_file"] == before["fields"]["layout_file"]


def test_ids_inside_the_stage_are_renamed_with_their_references() -> None:
    src = {
        "org": {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]},
        "flows": [
            {
                "key": "f",
                "stages": [
                    {
                        "key": "s",
                        "department": "d",
                        "tasks": [
                            {
                                "id": "a",
                                "performer": {"from_field": "who"},
                                "form": "frm",
                                "show": ["amt"],
                                "route": [
                                    {"when": "amt > 5 and amt < who", "to": "b", "label": "x"}
                                ],
                                "skip_if": "amt == 0",
                            },
                            {
                                "id": "b",
                                "performer": {"initiator": True},
                                "outcomes": [{"id": "o", "to": "a"}],
                                "approval": {"chain": [], "send_back_to": ["a"]},
                                "sla": {"on_breach": {"do": "send_back", "to": "a"}},
                            },
                        ],
                    }
                ],
            }
        ],
        "fields": {"amt": {"type": "number"}, "who": {"type": "user"}},
        "forms": {"frm": {"sections": [{"rows": [[{"field": "amt"}]]}]}},
    }
    doc = copy.deepcopy(src)
    doc["fields"]["amt"] = {"type": "currency"}
    doc["forms"]["frm"] = {"sections": []}
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    into = SimpleNamespace(flow="f", after=[])
    with pytest.raises(
        Exception, match="These ids exist already: amt, frm, s, a, b. Pass a prefix"
    ):
        fragments.plan(doc, src, pick, into, None)
    out = fragments.plan(doc, src, pick, into, "p")
    new = out.patch[-1]["value"]
    assert new["key"] == "p_s"
    a, b = new["tasks"]
    assert (a["id"], a["form"], "show" in a) == ("p_a", "p_frm", False)  # nothing fills amt first
    assert a["route"] == [{"when": "p_amt > 5 and p_amt < who", "to": "p_b", "label": "x"}]
    assert a["skip_if"] == "p_amt == 0"
    assert b["outcomes"][0]["to"] == "p_a" and b["approval"]["send_back_to"] == ["p_a"]
    assert b["sla"]["on_breach"]["to"] == "p_a"  # issue 516
    assert out.remaps == {"amt": "p_amt", "frm": "p_frm", "s": "p_s", "a": "p_a", "b": "p_b"}


def test_same_definition_field_is_reused(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc["fields"]["layout_file"] = copy.deepcopy(qsr()["fields"]["layout_file"])
    done = call(held, "import_fragment", stage_of("store_design"))  # no prefix needed
    assert done["ok"], done
    assert "field layout_file" not in done["summary"] and "renamed" not in done["summary"]
    assert "form qsr_layout" in done["summary"]


def test_stage_inside_a_subflow_is_refused(held: SimpleNamespace) -> None:  # noqa: F811
    inner = copy.deepcopy(stage(qsr_doc := {"flows": [held.doc["flows"][0]]}, "bd_qualification"))
    inner["key"], inner["after"] = "id_check", []
    for t in inner["tasks"]:
        t["id"] = f"kyc_{t['id']}"
    src = copy.deepcopy(held.doc)
    src["subflows"] = {"kyc": {"name": "KYC", "stages": [inner]}}
    src["flows"][0]["stages"].append({"use": "kyc", "key": "kyc_step", "after": []})
    held.ctx.sources = FakeSources({("shop", 1): src})
    result = call(
        held,
        "import_fragment",
        args(
            {"client": "shop", "version": 1},
            {"stage": {"flow": "store_launch", "key": "id_check"}},
            {"flow": "store_launch"},
        ),
    )
    assert result["ok"] is False
    assert result["summary"] == "Stage 'id_check' is inside sub-flow 'kyc_step': pick 'kyc_step'"
    assert qsr_doc


def test_import_fragment_from_another_client_validates_and_compiles(
    held: SimpleNamespace,  # noqa: F811
) -> None:
    held.ctx.sources = FakeSources({("shop", 2): qsr()})
    done = call(
        held,
        "import_fragment",
        args(
            {"client": "shop", "version": 2},
            {"stage": {"flow": "store_launch", "key": "store_design"}},
            {"flow": "store_launch", "after": ["launch"]},
        ),
    )
    assert done["ok"], done
    assert "from shop v2 into store_launch" in done["summary"]
    # #226: check_publish
    import asyncio

    assert asyncio.run(drafts.validate_draft(held.ctx)) == []
    assert compile_release(migrate(held.doc), "held")


def test_import_a_flow_from_this_draft(held: SimpleNamespace) -> None:  # noqa: F811
    done = call(
        held,
        "import_fragment",
        args(
            {"draft": True},
            {"flow": "store_launch"},
            {"flow": "second"},
            "two",
        ),
    )
    assert done["ok"], done
    assert [f["key"] for f in held.doc["flows"]] == ["store_launch", "second"]
    second = held.doc["flows"][1]
    assert "two_" + keys(held.doc)[0] in [s["key"] for s in second["stages"]]
    taken = call(
        held, "import_fragment", args({"draft": True}, {"flow": "second"}, {"flow": "second"}, "x")
    )
    assert taken["ok"] is False and "exists already" in taken["summary"]
    after = call(
        held,
        "import_fragment",
        args({"draft": True}, {"flow": "second"}, {"flow": "t", "after": ["a"]}, "x"),
    )
    assert after["ok"] is False


def test_a_pick_names_exactly_one(held: SimpleNamespace) -> None:  # noqa: F811
    both = args(
        {"draft": True}, {"flow": "store_launch", "stage": {"flow": "a", "key": "b"}}, {"flow": "x"}
    )
    assert call(held, "import_fragment", both)["ok"] is False
    neither = args({"draft": True}, {}, {"flow": "x"})
    assert call(held, "import_fragment", neither)["ok"] is False


def test_a_generated_name_that_exists_is_refused(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc["fields"]["layout_file"] = {"type": "text", "label": "Layout notes"}
    held.doc["fields"]["q_layout_file"] = {"type": "text", "label": "Mine"}
    before = copy.deepcopy(held.doc)
    result = call(held, "import_fragment", stage_of("store_design", prefix="q"))
    assert result["ok"] is False
    assert result["summary"] == "These names exist already: q_layout_file. Pass another prefix"
    assert held.doc == before


def blank_doc() -> Doc:
    from .test_tools import blank

    return blank()


def test_a_stage_showing_earlier_fields_drops_them_and_says_so(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc = blank_doc()
    result = call(
        held,
        "import_fragment",
        args(
            {"template": "qsr"},
            {"stage": {"flow": "store_launch", "key": "statutory"}},
            {"flow": "main", "after": ["work"]},
        ),
    )
    assert result["ok"], result
    (t,) = stage(held.doc["flows"][0] and {"flows": held.doc["flows"]}, "statutory")["tasks"]
    assert "show" not in t
    assert result["summary"].endswith("dropped: store_name")
    assert "store_name" not in held.doc["fields"]


def test_a_show_key_the_target_fills_is_kept(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc = blank_doc()
    held.doc["fields"]["store_name"] = copy.deepcopy(qsr()["fields"]["store_name"])
    held.doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "store_name"}])
    result = call(
        held,
        "import_fragment",
        args(
            {"template": "qsr"},
            {"stage": {"flow": "store_launch", "key": "statutory"}},
            {"flow": "main", "after": ["work"]},
        ),
    )
    assert result["ok"], result
    (t,) = stage({"flows": held.doc["flows"]}, "statutory")["tasks"]
    assert t["show"] == ["store_name"] and "dropped" not in result["summary"]


def test_rule_rewrite_skips_string_literals() -> None:
    assert fragments._sub("region == 'north' and north > 1", {"north": "p_north"}) == (
        "region == 'north' and p_north > 1"
    )
    assert fragments._sub('x == "north"', {"north": "p_north"}) == 'x == "north"'
    assert fragments._idents("region == 'north'") == ["region"]


def test_a_reused_department_missing_a_needed_level_is_refused(held: SimpleNamespace) -> None:  # noqa: F811
    held.doc["org"]["departments"] = [
        d for d in held.doc["org"]["departments"] if d["key"] != "legal"
    ] + [{"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "Executive"}]}]
    result = call(
        held,
        "import_fragment",
        args(
            {"template": "qsr"},
            {"stage": {"flow": "store_launch", "key": "statutory"}},  # needs legal L2 and L3
            {"flow": "store_launch"},
            "q",
        ),
    )
    assert result["ok"] is False
    assert result["summary"] == "Department legal here has no level 2; add it first"


def _capex() -> Doc:
    import json
    from pathlib import Path

    here = Path(__file__).resolve().parents[4] / "packages/schema/tests/valid/rule_tables.json"
    return json.loads(here.read_text())


def test_a_flow_comes_with_the_rule_tables_it_reads_and_their_inputs() -> None:
    """#228: the rule step, approver and branch name `approver_matrix`: it comes along, with
    its input fields."""
    src = _capex()
    doc = {"org": copy.deepcopy(src["org"]), "flows": []}
    pick = SimpleNamespace(flow="capex", stage=None)
    out = fragments.plan(doc, src, pick, SimpleNamespace(flow="capex", after=[]), None)
    for what in ("rule table approver_matrix", "field region", "field category", "field amount"):
        assert what in out.added
    assert {"op": "add", "path": "/rules", "value": src["rules"]} in out.patch


def test_a_rule_table_the_draft_has_otherwise_is_renamed_with_its_readers() -> None:
    import jsonpatch

    from zm_schema import validate

    src = _capex()
    doc = copy.deepcopy(src)
    doc["rules"]["approver_matrix"]["rows"][2]["then"]["level"] = "finance__L1"
    pick = SimpleNamespace(flow="capex", stage=None)
    into = SimpleNamespace(flow="capex2", after=[])
    with pytest.raises(Exception, match="approver_matrix"):
        fragments.plan(doc, src, pick, into, None)
    out = fragments.plan(doc, src, pick, into, "p")
    assert out.remaps["approver_matrix"] == "p_approver_matrix"
    merged = jsonpatch.apply_patch(doc, out.patch)
    assert merged["rules"]["p_approver_matrix"] == src["rules"]["approver_matrix"]
    pick_step, confirm, decision = merged["flows"][1]["stages"][0]["tasks"]
    assert pick_step["rule"] == "p_approver_matrix"
    assert confirm["approval"]["chain"][0]["approver"]["rule"] == "p_approver_matrix"
    assert decision["branches"][0]["when"]["rule"] == "p_approver_matrix"
    assert validate(merged) == []


def test_a_copied_watchs_typed_rule_reads_the_renamed_fields() -> None:
    """Review of issue 249: a watch's `when` is a typed rule, so a watched field the import
    renames is renamed in it too (nested, and as a `{field}` value), as in a notice's
    `from_field`, a route's typed `when` and the fields the copy brings."""
    d = {"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}
    when = {
        "all": [
            {"field": "amt", "op": "gt", "value": 1},
            {"not": {"field": "amt", "op": "gt", "value": {"field": "lim"}}},
        ]
    }
    src = {
        "org": {"departments": [d]},
        "flows": [
            {
                "key": "f",
                "stages": [
                    {
                        "key": "s",
                        "department": "d",
                        "tasks": [
                            {
                                "id": "a",
                                "performer": {"initiator": True},
                                "form": "frm",
                                "route": [{"when": {"field": "amt", "op": "is_set"}, "to": "a"}],
                            }
                        ],
                        "watch": [
                            {
                                "key": "w",
                                "when": when,
                                "then": {
                                    "notify": [{"to": {"from_field": "who"}, "channel": "email"}]
                                },
                            }
                        ],
                    }
                ],
            }
        ],
        "fields": {
            "amt": {"type": "number"},
            "lim": {"type": "number"},
            "who": {"type": "user"},
        },
        "forms": {"frm": {"sections": [{"rows": [[{"field": "amt"}]]}]}},
    }
    doc = {
        "org": {"departments": [d]},
        "flows": [{"key": "g", "stages": []}],
        "fields": {"amt": {"type": "currency"}, "who": {"type": "text"}},
    }
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    out = fragments.plan(doc, src, pick, SimpleNamespace(flow="g", after=[]), "b")
    new = out.patch[-1]["value"]
    watch = new["watch"][0]
    assert watch["when"] == {
        "all": [
            {"field": "b_amt", "op": "gt", "value": 1},
            {"not": {"field": "b_amt", "op": "gt", "value": {"field": "lim"}}},
        ]
    }
    assert watch["then"]["notify"][0]["to"] == {"from_field": "b_who"}
    assert new["tasks"][0]["route"][0]["when"] == {"field": "b_amt", "op": "is_set"}
    added = {p["path"] for p in out.patch}
    assert {"/fields/b_amt", "/fields/lim", "/fields/b_who"} <= added
    assert src["flows"][0]["stages"][0]["watch"][0]["when"] == when  # the source is untouched


def test_a_copied_watch_gets_the_prefix_and_brings_whom_it_notifies(held: SimpleNamespace) -> None:  # noqa: F811
    """Issue 249: watch keys are unique in the document, so a copy's are renamed with its step;
    the roles, levels and fields a watch reads or notifies come with it."""
    stage(held.doc, "pe_budget")["watch"] = [copy.deepcopy(WATCH)]
    done = call(
        held,
        "import_fragment",
        args(
            {"draft": True},
            {"stage": {"flow": "store_launch", "key": "pe_budget"}},
            {"flow": "store_launch", "after": []},
            "b",
        ),
    )
    assert done["ok"], done
    copied = held.doc["flows"][0]["stages"][-1]["watch"][0]
    assert (copied["key"], copied["then"]["add_step"]["id"]) == ("b_civil_high", "b_cfo_ok")
    needs = fragments._Needs(held.doc)
    needs.watch(
        {
            "key": "k",
            "when": {"all": [{"field": "bud_civil", "op": "gt", "value": 1}]},
            "then": {"notify": [{"to": {"department": "legal", "level": 2}, "channel": "email"}]},
        }
    )
    assert needs.fields == ["bud_civil"] and needs.levels == [("legal", 2)]


def test_a_for_each_brings_its_list_field_and_follows_its_rename() -> None:
    """Issue 218: the block's field is needed, and renamed with it on a collision."""
    task = {"id": "a", "performer": {"initiator": True}}
    each = {
        "key": "e",
        "for_each": "stores",
        "steps": [{"id": "b", "performer": {"initiator": True}}],
    }
    src = {
        "org": {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]},
        "flows": [{"key": "f", "stages": [{"key": "s", "department": "d", "tasks": [task, each]}]}],
        "fields": {"stores": {"type": "multi_select", "options": [{"id": "x", "label": "X"}]}},
        "forms": {},
    }
    doc = copy.deepcopy(src)
    doc["fields"]["stores"] = {"type": "text"}  # another field of the same key
    doc["flows"][0]["stages"] = []
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    into = SimpleNamespace(flow="f", after=[])
    out = fragments.plan(doc, src, pick, into, "p")
    assert out.remaps["stores"] == "p_stores"
    assert out.patch[-1]["value"]["tasks"][1]["for_each"] == "p_stores"
    # issue 262: its early stop's field is needed and renamed too
    each["until"] = {"field": "ok", "op": "is_true"}
    src["fields"]["ok"] = {"type": "yes_no"}
    doc["fields"]["ok"] = {"type": "text"}
    out = fragments.plan(doc, src, pick, into, "p")
    assert out.patch[-1]["value"]["tasks"][1]["until"] == {"field": "p_ok", "op": "is_true"}
    # and an outcome it reads follows its task's rename
    each["until"] = {"any": [each["until"], {"outcome": {"task": "b", "is": "good"}}]}
    doc["flows"][0]["stages"] = [{"key": "o", "department": "d", "tasks": [{"id": "b"}]}]
    out = fragments.plan(doc, src, pick, into, "p")
    until = out.patch[-1]["value"]["tasks"][1]["until"]
    assert until["any"][1] == {"outcome": {"task": "p_b", "is": "good"}}


def test_a_copied_wait_steps_id_is_renamed_on_a_collision() -> None:
    """Issues 220 and 228 together: a wait's id is a step id like a rule step's, so a copy whose
    wait id the draft has already gets the prefix."""
    wait = {"id": "w", "name": "Wait", "wait": {"after": "P1D"}}
    task = {"id": "a", "performer": {"initiator": True}}
    src = {
        "org": {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]},
        "flows": [{"key": "f", "stages": [{"key": "s", "department": "d", "tasks": [wait, task]}]}],
        "fields": {},
        "forms": {},
    }
    doc = copy.deepcopy(src)
    doc["flows"][0]["stages"][0]["key"] = "other"
    doc["flows"][0]["stages"][0]["tasks"] = [copy.deepcopy(wait)]
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    out = fragments.plan(doc, src, pick, SimpleNamespace(flow="f", after=[]), "p")
    assert [t["id"] for t in out.patch[-1]["value"]["tasks"]] == ["p_w", "a"]


def test_a_connectors_fields_come_along_and_follow_the_rename() -> None:
    """#245: what it reads (in a text too) and fills, and the step its `on_error` goes to."""
    task = {"id": "fix", "performer": {"initiator": True}, "show": ["code"]}
    erp = {
        "id": "erp",
        "name": "Create vendor",
        "integration": {
            "connector": "http_post",
            "connection": "books",
            "inputs": {"name": {"field": "site"}, "line": "{{ site }} in {{city}}", "n": 1},
            "outputs": {"code": "code"},
            "on_error": {"to": "fix"},
        },
    }
    src = {
        "org": {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]},
        "flows": [{"key": "f", "stages": [{"key": "s", "department": "d", "tasks": [erp, task]}]}],
        "fields": {k: {"type": "text"} for k in ("site", "city", "code")},
        "forms": {},
    }
    doc = copy.deepcopy(src)
    doc["fields"] = {"site": {"type": "number"}}
    doc["flows"][0]["stages"] = [{"key": "o", "department": "d", "tasks": [{"id": "fix"}]}]
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    out = fragments.plan(doc, src, pick, SimpleNamespace(flow="f", after=[]), "p")
    step, fix = out.patch[-1]["value"]["tasks"]
    assert step["integration"] == {
        "connector": "http_post",
        "connection": "books",
        "inputs": {"name": {"field": "p_site"}, "line": "{{p_site}} in {{city}}", "n": 1},
        "outputs": {"code": "code"},
        "on_error": {"to": "p_fix"},
    }
    assert fix["show"] == ["code"]  # the connector fills it before the task
    added = {op["path"] for op in out.patch if op["path"].startswith("/fields/")}
    assert added == {"/fields/p_site", "/fields/city", "/fields/code"}


def test_a_rule_on_a_lists_total_and_an_outcome_follows_the_renames() -> None:
    rule = {
        "any": [
            {"sum": "capex", "op": "gt", "value": {"field": "budget"}},
            {"count": "capex", "op": "gt", "value": 2},
            {"outcome": {"task": "a", "is": "ok"}},
        ]
    }
    assert fragments._rule_fields(rule) == ["capex", "budget", "capex"]
    maps = SimpleNamespace(
        fields={"capex": "p_capex"}, tasks={"a": "p_a"}, forms={}
    )  # what _rename_task reads
    step = {
        "id": "b",
        "performer": {"initiator": True},
        "skip_if": copy.deepcopy(rule),
        "route": [{"when": copy.deepcopy(rule), "to": "a", "label": "x"}],
    }
    fragments._rename_task(step, maps)  # type: ignore[arg-type]
    want = {
        "any": [
            {"sum": "p_capex", "op": "gt", "value": {"field": "budget"}},
            {"count": "p_capex", "op": "gt", "value": 2},
            {"outcome": {"task": "p_a", "is": "ok"}},
        ]
    }
    assert step["skip_if"] == want
    assert step["route"] == [{"when": want, "to": "p_a", "label": "x"}]


def test_a_steps_fallback_brings_its_role_along() -> None:
    """Issue 488."""
    source = _capex()
    source["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    first = source["flows"][0]["stages"][0]
    first["tasks"][1]["performer"] = {"from_field": "owner", "fallback": {"role": "cfo"}}
    need = fragments._Needs(source)
    need.stage(first)
    assert "cfo" in need.roles


def test_an_imported_flow_keeps_its_unique_rules_on_its_renamed_fields(
    held: SimpleNamespace,  # noqa: F811
) -> None:
    """#481: the rule follows its field; flows it covered in the source didn't come along."""
    held.doc["flows"][0]["unique"] = [{"key": "site", "fields": ["site_name"], "across": ["x"]}]
    held.doc["flows"][0]["case_code"]["field"] = "site_name"  # issue 482: it follows too
    done = call(
        held,
        "import_fragment",
        args({"draft": True}, {"flow": "store_launch"}, {"flow": "second"}, "two"),
    )
    assert done["ok"], done
    [rule] = held.doc["flows"][1]["unique"]
    assert rule["key"] == "site" and "across" not in rule
    assert rule["fields"][0] in held.doc["fields"]
    assert held.doc["flows"][1]["case_code"]["field"] == rule["fields"][0]
    form = held.doc["forms"][held.doc["flows"][1]["start"]["form"]]
    assert rule["fields"][0] in str(form)


def test_an_imported_flow_still_belongs_by_its_renamed_field(
    vendors: SimpleNamespace,  # noqa: F811
) -> None:
    """Issue 728."""
    vendors.doc["flows"][0]["belongs_to"] = {"field": "vendor"}
    given = args({"draft": True}, {"flow": "store_launch"}, {"flow": "second"}, "two")
    done = call(vendors, "import_fragment", given)
    assert done["ok"], done
    copy = next(f for f in vendors.doc["flows"] if f["key"] == "second")
    field = copy["belongs_to"]["field"]
    form = vendors.doc["forms"][copy["start"]["form"]]
    assert field in [c["field"] for s in form["sections"] for row in s["rows"] for c in row]


def test_a_person_fields_limit_brings_what_it_names_and_follows_the_rename() -> None:
    """Issue 508: the level, role and region field of a copied field's `pick_from`."""
    src = {
        "org": {
            "departments": [{"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "L"}]}],
            "roles": [{"key": "cfo", "name": "CFO"}],
        },
        "fields": {
            "zone": {"type": "select", "label": "Zone"},
            "lead": {
                "type": "user",
                "label": "Lead",
                "pick_from": [{"department": "legal", "region_from": "zone"}, {"role": "cfo"}],
            },
        },
    }
    needs = fragments._Needs(src)
    needs.field("lead")
    needs.close_fields()
    assert (needs.fields, needs.roles) == (["lead", "zone"], ["cfo"])
    assert needs.levels == [("legal", 1)]
    maps = fragments._Maps({"zone": "x_zone"}, {}, {}, {}, {}, {}, {})
    renamed = fragments._rename_field(src["fields"]["lead"], maps)
    assert renamed["pick_from"][0]["region_from"] == "x_zone"
    assert src["fields"]["lead"]["pick_from"][0]["region_from"] == "zone"


def test_a_fields_limits_bring_the_fields_they_read_and_follow_the_rename() -> None:
    """Greptile on #622: a number's or a date's limit another field gives (issue 480)."""
    cost = {"type": "currency", "label": "Cost"}
    ends = {"type": "date", "label": "Ends"}
    src: Doc = {
        "org": {"departments": []},
        "fields": {
            "floor": {"type": "currency", "label": "Floor"},
            "budget": {"type": "currency", "label": "Budget"},
            "starts": {"type": "date", "label": "Starts"},
            "until": {"type": "date", "label": "Until"},
            "cost": cost | {"validate": {"min": {"field": "floor"}, "max": {"field": "budget"}}},
            "ends": ends
            | {"validate": {"min_date": {"field": "starts"}, "max_date": {"field": "until"}}},
            "fixed": cost | {"validate": {"min": 1, "max": {"field": "budget"}}},
        },
    }
    needs = fragments._Needs(src)
    for key in ("cost", "ends"):
        needs.field(key)
    needs.close_fields()
    read = ["floor", "budget", "starts", "until"]
    assert needs.fields == ["cost", "ends", *read]
    maps = fragments._Maps({k: f"copy_{k}" for k in read}, {}, {}, {}, {}, {}, {})
    now = {k: fragments._rename_field(src["fields"][k], maps)["validate"] for k in src["fields"]
           if k in ("cost", "ends", "fixed")}  # fmt: skip
    assert now == {
        "cost": {"min": {"field": "copy_floor"}, "max": {"field": "copy_budget"}},
        "ends": {"min_date": {"field": "copy_starts"}, "max_date": {"field": "copy_until"}},
        "fixed": {"min": 1, "max": {"field": "copy_budget"}},
    }
    assert src["fields"]["cost"]["validate"]["max"] == {"field": "budget"}


def test_a_flow_that_reads_a_region_brings_the_regions(held: SimpleNamespace) -> None:  # noqa: F811
    """Issue 508: with none here they come along; other ones here are named, not guessed at."""
    src = copy.deepcopy(held.doc)
    regions = [{"key": k, "name": k.title()} for k in ("north", "south")]
    src["org"]["regions"] = regions
    src["fields"]["zone"] = {
        "type": "select",
        "label": "Zone",
        "required": True,
        "options": [{"id": r["key"], "label": r["name"]} for r in regions],
    }
    dept = src["org"]["departments"][0]["key"]
    limit = [{"department": dept, "level": 1, "region_from": "zone"}]
    src["fields"]["lead"] = {"type": "user", "label": "Lead", "pick_from": limit}
    flow = src["flows"][0]
    task = next(t for t in fragments._tasks(flow["stages"][0]) if t.get("form"))
    task["approval"] = {"chain": [{"approver": {**limit[0]}}]}
    rows = src["forms"][flow["start"]["form"]]["sections"][0]["rows"]
    rows += [[{"field": "zone"}], [{"field": "lead"}]]
    held.ctx.sources = FakeSources({("shop", 1): src})
    shop = args({"client": "shop", "version": 1}, {"flow": "store_launch"}, {"flow": "second"}, "x")
    before = copy.deepcopy(held.doc)
    done = call(held, "import_fragment", shop)
    assert done["ok"], done
    assert held.doc["org"]["regions"] == regions
    assert "region north, region south" in done["summary"]

    held.doc.clear()
    held.doc.update(copy.deepcopy(before))
    held.doc["org"]["regions"] = [{"key": "east", "name": "East"}]
    # the draft's own `zone`: the copy's is renamed, wherever it is read
    held.doc["fields"]["zone"] = {"type": "text", "label": "Something else"}
    with_east = copy.deepcopy(held.doc)
    refused = call(held, "import_fragment", shop)
    assert refused["ok"] is False and held.doc == with_east
    assert "x_zone" in refused["summary"] and "(north, south)" in refused["summary"]
    assert "this draft's are east" in refused["summary"]
    held.doc["org"]["regions"] = regions[::-1]
    done = call(held, "import_fragment", shop)
    assert done["ok"], done
    copied = next(t for s in held.doc["flows"][1]["stages"] for t in fragments._tasks(s)
                  if t.get("approval"))  # fmt: skip
    assert copied["approval"]["chain"][0]["approver"]["region_from"] == "x_zone"
    assert held.doc["org"]["regions"] == regions[::-1]


def test_a_copied_role_brings_the_fields_its_reach_reads() -> None:
    """Issue 510: a role that sees by region or by a condition comes with those fields, under the
    draft's names; one the draft has already stays as it is and brings nothing."""
    level = {"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}
    src = {
        "org": {
            "departments": [level],
            "roles": [
                {"key": "biz", "name": "Business admin", "sees": {"region_from": "zone"}},
                {
                    "key": "flag",
                    "name": "Flagship lead",
                    "sees": {"when": {"all": [{"field": "format", "op": "is_set"}]}},
                },
            ],
        },
        "fields": {
            "zone": {"type": "select", "label": "Zone"},
            "format": {"type": "select", "label": "Format"},
        },
        "forms": {},
        "flows": [
            {
                "key": "f",
                "stages": [
                    {
                        "key": "s",
                        "department": "d",
                        "tasks": [
                            {"id": "a", "performer": {"role": "biz"}},
                            {"id": "b", "performer": {"role": "flag"}},
                        ],
                    }
                ],
            }
        ],
    }
    doc: dict = {
        "org": {"departments": [level]},
        "fields": {"zone": {"type": "text", "label": "Something else"}},
        "forms": {},
        "flows": [{"key": "g", "stages": []}],
    }
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    into = SimpleNamespace(flow="g", after=[])
    out = fragments.plan(doc, src, pick, into, "p")
    assert {"field p_zone", "field format"} <= set(out.added)
    [roles] = [p["value"] for p in out.patch if p["path"] == "/org/roles"]
    assert [r["sees"] for r in roles] == [
        {"region_from": "p_zone"},
        {"when": {"all": [{"field": "format", "op": "is_set"}]}},
    ]
    doc["org"]["roles"] = copy.deepcopy(src["org"]["roles"])
    again = fragments.plan(doc, src, pick, into, None)
    assert not [a for a in again.added if a.startswith(("field", "role"))]


def test_a_copied_flows_step_policy_reads_the_renamed_fields_stages_and_steps() -> None:
    """Issue 501: whom the policy names and the fields its conditions read come along, and its
    exceptions point at the copy's own stage and step."""
    policy = {
        "by": [{"role": "cfo", "when": {"field": "amount", "op": "gt", "value": 5}}],
        "exceptions": [
            {"stage": "legal", "by": [{"department": "legal", "level": 2}]},
            {"step": "sign", "by": "level_above"},
        ],
    }
    only = {"fields": ["amount"], "forms": ["pay"], "departments": ["finance"]}
    time = {
        "rungs": [{"who": "level_above", "max_days": 3}, {"who": {"role": "coo"}}],
        "exceptions": [{"step": "sign", "rungs": [{"who": {"department": "legal", "level": 1}}]}],
    }
    flow = {"key": "f", "reassign": policy, "correct_by": [{"role": "cfo", "only": only}]}
    flow["extend_by"] = time  # issue 720
    src: Doc = {
        "org": {
            "departments": [{"key": "legal", "levels": [{"n": 1}, {"n": 2}]}, {"key": "finance"}],
            "roles": [{"key": "cfo", "name": "CFO"}, {"key": "coo", "name": "COO"}],
        },
        "fields": {"amount": {"type": "currency"}},
        "forms": {"pay": {"sections": []}},
    }
    needs = fragments._Needs(src)
    needs.flow_policy(flow)
    assert (needs.forms, needs.departments) == (["pay"], ["finance", "legal"])  # issue 476
    assert (needs.fields, needs.roles) == (["amount"], ["cfo", "coo"])
    assert sorted(needs.levels) == [("legal", 1), ("legal", 2)]
    maps = SimpleNamespace(
        fields={"amount": "x_amount"},
        forms={"pay": "x_pay"},
        stages={"legal": "x_legal"},
        tasks={"sign": "x_sign"},
    )
    fragments._rename_policy(flow, maps)  # type: ignore[arg-type]
    assert policy["by"][0]["when"]["field"] == "x_amount"
    assert (only["fields"], only["forms"]) == (["x_amount"], ["x_pay"])
    assert [x.get("stage") or x.get("step") for x in policy["exceptions"]] == ["x_legal", "x_sign"]
    assert time["exceptions"][0]["step"] == "x_sign"


def test_the_triggers_of_an_any_are_renamed_too() -> None:
    """Issue 547."""
    maps = SimpleNamespace(stages={"a": "a_2"}, tasks={"sign": "sign_2"})
    entry = {"any": ["a", {"stage": "a", "step": "sign"}, "b"], "at_least": 2}
    assert fragments._rename_after(entry, maps) == {
        "any": ["a_2", {"stage": "a_2", "step": "sign_2"}, "b"],
        "at_least": 2,
    }


def test_a_stage_copied_alone_keeps_only_the_triggers_on_its_own_steps() -> None:
    """Issue 548: what its steps waited for in other stages doesn't come along."""
    own, other = {"stage": "b", "step": "b1"}, {"stage": "a", "step": "a1"}
    stage = {"key": "b", "tasks": [
        {"id": "b1", "after": [other], "if_not_met": "skip"},
        {"id": "b2", "after": [own, "a"], "if_not_met": "skip"},
        {"id": "b3", "after": [own]},
    ]}  # fmt: skip
    assert fragments._own_triggers(stage) == ["b1", "b2"]
    assert stage["tasks"] == [
        {"id": "b1"},
        {"id": "b2", "after": [own], "if_not_met": "skip"},
        {"id": "b3", "after": [own]},
    ]


def test_a_table_that_collects_brings_the_field_it_fills() -> None:
    """Issue 557: `into` and `documents_from` come along, renamed with their field, and what the
    table fills counts as filled for the steps after it."""
    src = _capex()
    table = src["rules"]["approver_matrix"]
    table |= {
        "outputs": [{"key": "n", "type": "number"}],
        "hit": "sum",
        "into": "score",
        "rows": [{"when": r["when"], "then": {"n": 1}} for r in table["rows"]],
    }
    src["fields"]["score"] = {"type": "number", "label": "Score"}
    needs = fragments._Needs(src)
    needs.rule_table("approver_matrix")
    assert "score" in needs.fields
    maps = fragments._Maps({"score": "p_score", "papers": "p_papers"}, {}, {}, {}, {}, {}, {})
    assert fragments._rename_table(table, maps)["into"] == "p_score"
    task = {"id": "a", "performer": {"initiator": True}, "documents_from": "papers"}
    fragments._rename_task(task, maps)
    assert task["documents_from"] == "p_papers"
    step = {"id": "r", "name": "R", "rule": "approver_matrix"}
    assert fragments._filled_by(src, {"key": "s", "tasks": [step]}) == {"score"}


def test_an_import_never_takes_the_name_of_a_field_the_draft_has(held: SimpleNamespace) -> None:  # noqa: F811
    """Issue 485: the engine names variables after a stage's and a step's key."""
    held.doc["fields"]["store_design_result"] = {"type": "text", "label": "Finding"}
    held.doc["fields"]["q_store_design_result"] = {"type": "text", "label": "Finding"}
    before = copy.deepcopy(held.doc)
    refused = call(held, "import_fragment", stage_of("store_design"))
    assert refused["ok"] is False and held.doc == before
    assert refused["summary"].endswith("with these ids: store_design. Pass a prefix"), refused
    refused = call(held, "import_fragment", stage_of("store_design", prefix="q"))
    assert refused["ok"] is False and held.doc == before
    assert "'q_store_design'" in refused["summary"] and "another prefix" in refused["summary"]
    done = call(held, "import_fragment", stage_of("store_design", prefix="r"))
    assert done["ok"] and "renamed store_design→r_store_design" in done["summary"], done


def test_an_imported_field_with_a_name_the_engine_uses_is_renamed(held: SimpleNamespace) -> None:  # noqa: F811
    src = qsr()
    flow = src["flows"][0]
    legal = next(s for s in held.doc["flows"][0]["stages"])["key"]
    pick = next(s for s in flow["stages"] if s["key"] == "store_design")
    form = next(t["form"] for t in pick["tasks"] if t.get("form"))
    name = f"{legal}_result"
    src["fields"][name] = {"type": "text", "label": "Finding"}
    src["forms"][form]["sections"][0]["rows"].append([{"field": name}])
    where = SimpleNamespace(flow="store_launch", after=[])
    what = SimpleNamespace(flow=None, stage=SimpleNamespace(flow=flow["key"], key="store_design"))
    with pytest.raises(drafts.Conflict, match=f"with these ids: {name}. Pass a prefix"):
        fragments.plan(held.doc, src, what, where, None, {name})
    assert fragments.plan(held.doc, src, what, where, "q", {name}).remaps[name] == f"q_{name}"


def test_a_prefix_never_makes_one_field_of_two(held: SimpleNamespace) -> None:  # noqa: F811
    """Greptile on #651: `empty` comes as `q_empty`, which comes too."""
    src = qsr()
    flow = src["flows"][0]
    pick = next(s for s in flow["stages"] if s["key"] == "store_design")
    form = next(t["form"] for t in pick["tasks"] if t.get("form"))
    rows = src["forms"][form]["sections"][0]["rows"]
    for name, kind in (("empty", "text"), ("q_empty", "date"), ("spend", "line_items")):
        src["fields"][name] = {"type": kind, "label": name}
        rows.append([{"field": name}])
    where = SimpleNamespace(flow="store_launch", after=[])
    what = SimpleNamespace(flow=None, stage=SimpleNamespace(flow=flow["key"], key="store_design"))
    with pytest.raises(drafts.Conflict, match="q_empty. Pass another prefix"):
        fragments.plan(held.doc, src, what, where, "q", {"empty"})
    # a list whose total would take the name of a field the draft has is renamed too
    held.doc["fields"]["spend_sum"] = {"type": "number", "label": "Spend"}
    with pytest.raises(drafts.Conflict, match="with these ids: spend. Pass a prefix"):
        fragments.plan(held.doc, src, what, where, None)
    found = fragments.plan(held.doc, src, what, where, "r", {"empty"}).remaps
    assert (found["empty"], found["spend"]) == ("r_empty", "r_spend")


def test_a_stage_copied_alone_drops_what_its_steps_were_kept_apart_from(
    held: SimpleNamespace,  # noqa: F811
) -> None:
    """Issue 504: refused, or worse, kept from an unrelated step of the draft with that id."""
    src = qsr()
    tasks = next(s for s in src["flows"][0]["stages"] if s["key"] == "store_design")["tasks"]
    first, second = tasks[0]["id"], tasks[1]["id"]
    tasks[0]["not_done_by"] = ["bd_submit_loi"]
    tasks[1]["not_done_by"] = ["elsewhere", first]
    where = SimpleNamespace(flow="store_launch", after=[])
    key = SimpleNamespace(flow=src["flows"][0]["key"], key="store_design")
    found = fragments.plan(held.doc, src, SimpleNamespace(flow=None, stage=key), where, None)
    said = [f"{first} (not done by bd_submit_loi)", f"{second} (not done by elsewhere)"]
    assert [x for x in found.dropped or [] if "not done by" in x] == said
    after = drafts._apply(held.doc, found.patch)
    copied = stage(after, "store_design")["tasks"]
    assert "not_done_by" not in copied[0] and copied[1]["not_done_by"] == [first]


def limited(value: int) -> Doc:
    above = {"field": "amt", "op": "gt", "value": {"limit": "cfo"}}
    task = {"id": "a", "performer": {"department": "d", "level": 1}, "skip_if": {"not": above}}
    entry = {"key": "s", "department": "d", "tasks": [task], "run_if": above}
    return {
        "org": {"departments": [{"key": "d", "name": "D", "levels": [{"n": 1, "name": "L"}]}]},
        "flows": [{"key": "f", "stages": [entry]}],
        "fields": {"amt": {"type": "number"}},
        "forms": {},
        "limits": {"cfo": {"label": "CFO above", "value": value}, "other": {"value": 1}},
    }


def test_a_copy_brings_the_limits_its_rules_read() -> None:
    """Greptile on #671: else it is refused, or reads another limit of the same key."""
    src = limited(100)
    pick = SimpleNamespace(flow=None, stage=SimpleNamespace(flow="f", key="s"))
    into = SimpleNamespace(flow="g", after=[])

    def plan(limits: Doc | None, prefix: str | None = None, **fields: Doc) -> fragments.Imported:
        doc = {**src, "flows": [{"key": "g", "stages": []}], "fields": fields}
        doc = {k: v for k, v in doc.items() if k != "limits"}
        return fragments.plan(
            doc if limits is None else doc | {"limits": limits}, src, pick, into, prefix
        )

    def brought(found: fragments.Imported) -> list[Doc]:
        return [p for p in found.patch if p["path"].startswith("/limits")]

    cfo = src["limits"]["cfo"]
    out = plan(None)
    assert brought(out) == [{"op": "add", "path": "/limits", "value": {"cfo": cfo}}]
    assert "limit cfo" in out.added
    assert brought(plan({"cfo": cfo})) == []  # the same one: reused
    mine = {"cfo": {"label": "CFO above", "value": 5}}
    with pytest.raises(drafts.Conflict, match="These ids exist already: cfo. Pass a prefix"):
        plan(mine)
    out = plan(mine, "p")
    assert brought(out) == [{"op": "add", "path": "/limits/p_cfo", "value": cfo}]
    assert out.remaps == {"cfo": "p_cfo"}
    new = out.patch[-1]["value"]
    assert new["run_if"]["value"] == {"limit": "p_cfo"}
    assert new["tasks"][0]["skip_if"]["not"]["value"] == {"limit": "p_cfo"}
    # a field of the draft that has the name a case keeps the limit under
    with pytest.raises(drafts.Conflict, match="with these ids: cfo"):
        plan(None, zm_limit__cfo={"type": "number"})


def test_a_copied_flow_renames_the_limits_of_its_own_rules() -> None:
    src = limited(100)
    above = {"field": "amt", "op": "gt", "value": {"limit": "cfo"}}
    src["flows"][0] |= {
        "start": {"form": "x", "performers": []}, "case_code": {},
        "priority": {"rules": [{"when": above, "level": "high"}]},
    }  # fmt: skip
    doc = {**src, "limits": {"cfo": {"value": 5}}}
    pick = SimpleNamespace(flow="f", stage=None)
    out = fragments.plan(doc, src, pick, SimpleNamespace(flow="g", after=[]), "p")
    new = out.patch[-1]["value"]
    assert new["priority"]["rules"][0]["when"]["value"] == {"limit": "p_cfo"}
    assert new["stages"][0]["run_if"]["value"] == {"limit": "p_cfo"}
    assert above["value"] == {"limit": "cfo"}  # the source is left as it was


def test_a_stage_brings_who_may_go_on_without_its_step() -> None:
    """Issue 775: a role only that setting names."""
    who = {"department": "bd", "level": 1}
    step = {"id": "cost", "name": "Cost", "performer": who, "go_on_without": [{"role": "ceo"}]}
    lanes = [[step], [{"id": "a1", "name": "A1", "performer": who}]]
    src = {"org": {"departments": [{"key": "bd"}], "roles": [{"key": "ceo"}]}}
    needs = fragments._Needs(src)
    needs.stage({"key": "s", "department": "bd", "tasks": [{"key": "p", "lanes": lanes}]})
    assert needs.roles == ["ceo"]

# ruff: noqa: F811 (the tests take the imported `held` fixture)
"""Issue 536: one batch sets up an organisation and its forms. Every edit tool goes in a batch,
what a removal leaves behind is checked once on the end result, a draft may hold a stage or a
flow that is still empty, and a call that doesn't fit is answered with the right shape."""

import copy
from types import SimpleNamespace

import pytest

from zm_api import drafts, flow_requests, preview, publish
from zm_api.agent import tools
from zm_api.errors import UnprocessableContent
from zm_compiler import CompileError
from zm_compiler import compile as compile_release
from zm_schema import WorkflowV1, coverage, current_phase, validate
from zm_schema.paths import paths
from zm_schema.versioning import upgrade

from .test_org_move_tools import live, place
from .test_tools import (  # noqa: F401 (held: the fixture)
    MANAGER,
    Doc,
    batch,
    call,
    dept,
    held,
    own_brief,
    refused,
    sent,
    sha,
    stage,
    task,
    undoable,
)

FLOW = "store_launch"


def op(tool: str, **args: object) -> Doc:
    return {"tool": tool, "args": args}


def run(state: SimpleNamespace, *ops: Doc, label: str = "Set up") -> Doc:
    return call(state, "apply_batch", batch(list(ops), label))


def ladder(*names: str) -> list[Doc]:
    return [{"name": n} for n in names]


def audit(state: SimpleNamespace, *people: int) -> None:
    """A department nothing uses, with people at these levels."""
    levels = [{"n": 1, "name": "Auditor"}, {"n": 2, "name": "Lead"}, {"n": 3, "name": "Head"}]
    state.doc["org"]["departments"].append({"key": "audit", "name": "Audit", "levels": levels})
    state.ctx.db.people = {"audit": list(people)}


# --- one batch, one undo ------------------------------------------------------------------------


def test_one_batch_creates_five_departments_levels_roles_and_a_form_and_one_undo_takes_them(
    held: SimpleNamespace,
) -> None:
    before = sha(held.doc)
    keys = ["stores", "procurement", "quality", "security", "training"]
    ops = [op("add_department", key=k, name=k.title(), levels=["Executive"]) for k in keys]
    ops += [op("set_levels", department=k, levels=ladder("Executive", "Head")) for k in keys]
    rest: Doc = {"sees": None, "may": [], "read_only": False}
    ops += [
        op("add_role", key=f"{k}_lead", name=f"{k.title()} lead", department=k, **rest)
        for k in keys
    ]
    ops += [
        op(
            "add_stage",
            **{"flow": FLOW, "key": "checks", "name": "Checks", "department": "quality"},
            icon="flag",
            after=["bd_loi"],
        ),
        op(
            "add_task",
            flow=FLOW,
            stage="checks",
            task={
                "id": "check_site",
                "name": "Check the site",
                "performer": {"role": keys[2] + "_lead"},
            },
        ),
        op(
            "add_document_slot",
            task_id="check_site",
            key="check_photos",
            label="Site photos",
            accept=["jpg"],
            max_mb=25,
            required=True,
            keep_versions=False,
        ),
    ]
    result = run(held, *ops, label="Set up the organisation")
    assert result["ok"], result
    assert [(c["tool"], c["summary"].partition(" (")[0]) for c in held.log] == [
        ("apply_batch", "Set up the organisation")
    ]
    assert [[lv["name"] for lv in dept(held.doc, k)["levels"]] for k in keys] == [
        ["Executive", "Head"]
    ] * 5
    assert {f"{k}_lead" for k in keys} <= {r["key"] for r in held.doc["org"]["roles"]}
    assert validate(held.doc) == []
    undoable(held)
    assert call(held, "undo_change", {})["ok"]
    assert sha(held.doc) == before


def test_a_batch_that_removes_a_level_someone_holds_is_refused_and_nothing_changes(
    held: SimpleNamespace,
) -> None:
    audit(held, 1, 3, 3)
    before = copy.deepcopy(held.doc)
    result = run(
        held,
        op("add_role", key="auditor", name="Auditor", sees=None, may=[], read_only=False),
        op("set_levels", department="audit", levels=ladder("Auditor", "Lead")),
    )
    assert result["ok"] is False
    assert result["summary"].startswith("op 1 (set_levels): audit L3 still have people (2 at L3)")
    assert held.doc == before and held.log == []


@pytest.mark.parametrize("last", [True, False], ids=["move first", "move last"])
def test_a_move_anywhere_in_the_batch_lets_a_level_or_department_go_and_undo_brings_it_back(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, last: bool
) -> None:
    live(monkeypatch)
    audit(held, 1, 3)
    before = sha(held.doc)
    levels = [{"from_n": 1, "to_n": 1}, {"from_n": 3, "to_n": 2}]
    move = op("move_department", **{"from": "audit", "to": "legal", "levels": levels})
    gone = op("remove_department", key="audit")
    result = run(held, *([move, gone] if last else [gone, move]))
    assert result["ok"], result
    assert "2 people move when the owner publishes" in result["summary"]
    assert "audit" not in [d["key"] for d in held.doc["org"]["departments"]]
    assert held.doc["org"]["moves"][0] == {"from": place("audit", 1), "to": place("legal", 1)}
    undoable(held)
    assert call(held, "undo_change", {})["ok"]
    assert sha(held.doc) == before


def test_a_department_put_back_with_fewer_levels_still_counts_its_people(
    held: SimpleNamespace,
) -> None:
    """Removed and added again in one batch: the check reads the end result, not the ops."""
    audit(held, 1, 3)
    again = op("add_department", key="audit", name="Audit", levels=["Auditor", "Lead"])
    gone = op("remove_department", key="audit")
    said = run(held, gone, again)
    assert said["ok"] is False and "1 at L3" in said["summary"], said
    held.ctx.db.people = {"audit": [1, 2]}
    assert run(held, gone, again)["ok"]


def test_a_move_a_later_op_undoes_doesnt_count(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    live(monkeypatch)
    audit(held, 1, 3)
    whole = op("move_department", **{"from": "audit", "to": "legal", "levels": [
        {"from_n": 1, "to_n": 1}, {"from_n": 3, "to_n": 2}]})  # fmt: skip
    part = op("move_department", **{"from": "audit", "to": "legal", "levels": [
        {"from_n": 1, "to_n": 1}]})  # fmt: skip
    result = run(held, whole, op("remove_department", key="audit"), part)
    assert result["ok"] is False and "1 at L3" in result["summary"], result


@pytest.mark.parametrize("first", [True, False], ids=["use goes first", "use goes last"])
def test_what_a_removal_leaves_in_use_is_checked_on_the_end_result(
    held: SimpleNamespace, first: bool
) -> None:
    held.doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    task(held.doc, "bd_upload_loi")["performer"] = {"role": "cfo"}
    gone = op("remove_role", role="cfo")
    free = op("set_performer", task_id="bd_upload_loi", performer=MANAGER)
    said = refused(held, "apply_batch", {"label": "x", "ops": [gone]})
    assert said == "op 0 (remove_role): Role 'cfo' is used by: task bd_upload_loi"
    assert run(held, *([free, gone] if first else [gone, free]))["ok"]
    assert held.doc["org"]["roles"] == []


def test_a_batch_that_drops_a_flow_tells_of_its_open_cases_unless_it_comes_back(
    held: SimpleNamespace,
) -> None:
    """Publish asks what happens to them (issue 526); a flow that comes back keeps them."""
    second = {
        **{"key": "vendor", "name": "Vendors", "case_label": "Vendor", "icon": "flag"},
        **{"case_label_plural": "Vendors", "case_code": "VN-{seq:4}", "start_form": "vendor"},
        "start_performers": [MANAGER],
    }
    assert run(held, op("add_flow", **second))["ok"]
    held.open = {tools.process_key("held", "vendor"): 2}
    gone = op("remove_flow", flow="vendor")
    back = run(held, gone, op("add_flow", **{**second, "name": "Suppliers"}))
    assert back["ok"] and "open case" not in back["summary"]
    dropped = run(held, gone)
    assert dropped["ok"] and "2 open cases of it still run" in dropped["summary"]


def test_every_edit_tool_goes_in_a_batch_and_nothing_else() -> None:
    a = {"label": "x", "draft_sha256": "x"}
    for name, tool in tools.TOOLS.items():
        one = tools.Batch.model_validate({**a, "ops": [{"tool": name, "args": {"zz": 1}}]})
        with pytest.raises(UnprocessableContent) as e:
            tools.apply_batch({}, one)
        taken = tool.edit is not None and name != "apply_batch"
        want = "the arguments don't fit" if taken else "can't be part of a batch"
        assert want in str(e.value.detail), name


@pytest.mark.parametrize("last", [True, False])
def test_an_op_that_leaves_what_another_cant_read_is_refused_not_a_crash(
    held: SimpleNamespace, last: bool
) -> None:
    held.doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    nobody = op("add_step", flow=FLOW, stage="nso", step={"id": "who", "name": "Nobody's"})
    other = op("remove_role", role="cfo")
    ops = [nobody, other] if last else [other, nobody]
    said = refused(held, "apply_batch", {"label": "x", "ops": ops})
    assert (
        f"op {int(last)} (remove_role): can't be done on what the batch's other ops leave" in said
    )


# --- an empty stage or flow ----------------------------------------------------------------------


def empty_stage(state: SimpleNamespace) -> None:
    args = {"flow": FLOW, "key": "fitout", "name": "Fit-out", "department": "bd", "icon": "flag"}
    assert call(state, "add_stage", sent("add_stage", args))["ok"]


def test_an_empty_stage_is_saved_and_next_steps_stops_at_the_steps_phase(
    held: SimpleNamespace,
) -> None:
    own_brief(held)
    empty_stage(held)
    assert stage(held.doc, "fitout")["tasks"] == []
    found = call(held, "next_steps", {})
    assert found["phase"] == 3
    [gap] = [g for g in found["gaps"] if g["rule"] == "empty_stage"]
    assert gap["severity"] == "error" and gap["tool"] == "add_task"
    assert gap["message"] == "stage 'fitout' has no steps yet"
    checked = call(held, "validate_draft", {})
    assert checked["ok"] is False
    assert [e["message"] for e in checked["errors"]] == [
        "stage 'fitout' has no steps: add at least one"
    ]
    step = {"id": "paint", "name": "Paint", "performer": MANAGER}
    added = call(
        held, "add_task", sent("add_task", {"flow": FLOW, "stage": "fitout", "task": step})
    )
    assert added["ok"] and call(held, "validate_draft", {})["ok"]


def test_a_flow_with_no_stage_is_saved_and_stops_the_steps_phase(held: SimpleNamespace) -> None:
    own_brief(held)
    args = {
        **{"key": "vendor", "name": "Vendors", "case_label": "Vendor", "icon": "flag"},
        **{"case_label_plural": "Vendors", "case_code": "VN-{seq:4}", "start_form": "vendor"},
        "start_performers": [MANAGER],
    }
    assert call(held, "add_flow", sent("add_flow", args))["ok"]
    assert held.doc["flows"][1]["stages"] == []
    found = call(held, "next_steps", {})
    assert found["phase"] == 3
    assert ["flow 'vendor' has no stages yet", "add_stage"] in [
        [g["message"], g["tool"]] for g in found["gaps"]
    ]


def test_nothing_runs_a_draft_with_an_empty_stage(held: SimpleNamespace) -> None:
    """Publish, preview, the sandbox and the compiler refuse it in words."""
    empty_stage(held)
    want = "stage 'fitout' has no steps: add at least one"
    with pytest.raises(UnprocessableContent, match=want) as e:
        publish._compile("held", held.doc)
    assert e.value.errors and e.value.errors[0].path == "flows[0].stages[10].tasks"
    with pytest.raises(UnprocessableContent, match=want):
        preview.build("held", held.doc)
    for tool, args in (
        ("check_publish", {}),
        (
            "simulate_case",
            {"flow": FLOW, "script": {"start": {}, "initiator_groups": [], "steps": []}},
        ),
    ):
        assert want in refused(held, tool, args)
    wf = WorkflowV1.model_validate(upgrade(held.doc), context={"structural_only": True})
    with pytest.raises(CompileError, match=want):
        compile_release(wf, "held")


def test_the_last_step_of_a_stage_and_the_last_stage_of_a_flow_can_go(
    held: SimpleNamespace,
) -> None:
    empty_stage(held)
    step = {"id": "paint", "name": "Paint", "performer": MANAGER}
    assert run(held, op("add_task", flow=FLOW, stage="fitout", task=step))["ok"]
    assert call(held, "remove_task", sent("remove_task", {"task_id": "paint"}))["ok"]
    assert stage(held.doc, "fitout")["tasks"] == []
    assert call(held, "remove_stage", sent("remove_stage", {"flow": FLOW, "stage": "fitout"}))["ok"]


def emptied(doc: Doc) -> list[Doc]:
    """`doc` with one stage emptied at a time, then all of them, then the flow itself."""
    out = []
    for i in range(len(doc["flows"][0]["stages"])):
        out.append(copy.deepcopy(doc))
        out[-1]["flows"][0]["stages"][i]["tasks"] = []
    out.append(copy.deepcopy(doc))
    for st in out[-1]["flows"][0]["stages"]:
        st["tasks"] = []
    out.append(copy.deepcopy(doc))
    out[-1]["flows"][0]["stages"] = []
    return out


def test_every_read_of_a_draft_takes_an_empty_stage_or_flow(held: SimpleNamespace) -> None:
    whole = held.doc
    for doc in emptied(whole):
        held.doc = doc
        validate(doc, draft=True)
        paths(doc)
        assert current_phase(coverage(doc)) == 3
        drafts.diff(whole, doc)
        drafts.diff(doc, whole)
        tools.object_views(doc, FLOW)
        for tool in ("get_overview", "next_steps", "validate_draft"):
            assert "summary" in call(held, tool, {})
        # words only when the rest of the draft holds without the steps
        assert "summary" in call(held, "explain_flow", {"flow": FLOW})
        assert "summary" in call(
            held, "add_department_page", sent("add_department_page", {"key": "bd"})
        )


def test_a_client_admins_request_cant_carry_an_empty_stage(held: SimpleNamespace) -> None:
    at = SimpleNamespace(doc=copy.deepcopy(held.doc), published=[])
    empty_stage(held)
    patch = drafts.inverse(held.doc, at.doc)
    state = SimpleNamespace(live=at, doc=held.doc, patch=patch)
    [found] = flow_requests.problems(state)  # type: ignore[arg-type]
    assert found.message == "stage 'fitout' has no steps: add at least one"


def test_no_tool_of_a_client_admin_needs_the_clients_people() -> None:
    """Their edits go on a working copy, where such a check has no transaction to run in."""
    assert not [n for n in flow_requests.TOOLS if tools.TOOLS[n].check is not None]


# --- a document slot on a task with no form ------------------------------------------------------


SLOT = {"key": "noc", "label": "NOC", "accept": ["pdf"], "max_mb": 25, "required": True}


def test_a_document_slot_makes_the_form_a_task_lacks(held: SimpleNamespace) -> None:
    task(held.doc, "nso_comms").pop("form", None)
    held.doc["forms"]["nso_comms"] = copy.deepcopy(held.doc["forms"]["start"])  # the key is taken
    args = {"task_id": "nso_comms", "keep_versions": True, **SLOT}
    result = call(held, "add_document_slot", sent("add_document_slot", args))
    assert result["ok"], result
    assert "in section Documents of a new form nso_comms_2" in result["summary"]
    assert task(held.doc, "nso_comms")["form"] == "nso_comms_2"
    assert held.doc["forms"]["nso_comms_2"] == {
        "sections": [{"key": "documents", "title": "Documents", "rows": [[{"field": "noc"}]]}]
    }
    # the next one goes to the same form
    more = {**args, "key": "photos", "label": "Photos"}
    assert call(held, "add_document_slot", sent("add_document_slot", more))["ok"]
    [section] = held.doc["forms"]["nso_comms_2"]["sections"]
    assert section["rows"] == [[{"field": "noc"}], [{"field": "photos"}]]


def test_a_section_named_on_a_task_with_no_form_is_refused(held: SimpleNamespace) -> None:
    task(held.doc, "nso_comms").pop("form", None)
    args = {"task_id": "nso_comms", "keep_versions": True, **SLOT, "section": "papers"}
    assert "leave section out" in refused(held, "add_document_slot", args)


# --- the shape of the arguments ------------------------------------------------------------------


def test_a_call_that_doesnt_fit_is_answered_with_the_shape(held: SimpleNamespace) -> None:
    args = {"department": "legal", "levels": ["Executive", "Head"]}
    scope = '"own" | "department" | "all" | null'
    shape = f"{{department: string, levels: [{{name: string, scope?: {scope}}}]}}"
    alone = call(held, "set_levels", sent("set_levels", args))
    assert alone["ok"] is False and alone["shape"] == shape
    inside = run(held, op("set_levels", **args))
    assert inside["ok"] is False and inside["shape"] == shape
    assert [e["path"] for e in inside["errors"]] == [
        "ops[0].args.levels[0]",
        "ops[0].args.levels[1]",
    ]
    assert "shape" not in call(held, "set_levels", sent("set_levels", {**args, "levels": []}))


def test_an_argument_that_would_clear_something_is_never_optional() -> None:
    """Left out, it would take away a form, a rule or who may see a page without anybody asking."""
    for tool, args in {
        "update_kpi": {"from", "to", "visible_to", "scope"},
        "add_kpi": {"visible_to"},
        "update_event": {"sets"},
        "update_task": {"form", "show"},
        "set_page": {"visible_to", "department", "tabs", "backdrop"},
        "add_nav_item": {"visible_to"},
        "set_skip_if": {"condition"},
        "set_flow_controls": {"withdraw", "hold"},
        "move_department": {"levels"},
    }.items():
        found = next(d for d in tools.definitions() if d["name"] == tool)
        assert args <= set(found["input_schema"]["required"]), tool

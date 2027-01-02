"""Lists, cards and the case header take any field of the flow (issue 462), without the stack:
which fields a row carries, their masking, the one query, `/app/ui` and the preview. The CA code is
the example: Finance's `fin_ca_entry` fills it, the start form doesn't have it. On a real engine:
test_list_fields_integration.py."""

import asyncio
import copy
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, holders, preview, preview_mock, releases, scope, tasks, ui
from zm_api.context import Preview
from zm_schema import WorkflowV1, catalogue, validate

from .test_ui import matrix_retail, release

ME = uuid.uuid4()
AT = datetime(2026, 12, 1, tzinfo=UTC)
FLOW = "store_launch"
HIDDEN = ["ca_amount", "ca_code"]


def with_ca_code(only: list[str] | None = None) -> dict[str, Any]:
    """The template with the CA code on Sites (column, card, filter) and in the case header; the
    section holding it (and the CA amount) is shown to `only`."""
    doc = matrix_retail()
    pages = {p["key"]: p for p in doc["apps"]["pages"]}
    table = next(b for b in pages["sites"]["regions"]["main"] if b["block"] == "case_table")
    table["props"]["columns"] = ["code", "site_name", "ca_code", "status"]
    table["props"]["subtitle_fields"] = ["city", "ca_amount"]
    table["props"]["filters"] = ["ca_code"]
    pages["site"]["regions"]["header"][0]["props"]["fields"] = ["city", "ca_code"]
    if only is not None:
        for form in doc["forms"].values():
            for s in form["sections"]:
                if any(c["field"] == "ca_code" for row in s["rows"] for c in row):
                    s["visible_to"] = only
    return doc


def paged(doc: dict[str, Any], flow: str = FLOW) -> list[str]:
    return cases.page_fields(doc["apps"], doc, flow)


def test_a_field_called_case_priority_is_a_column_of_its_own_flow_only() -> None:
    """Issue 558: elsewhere the name is the built-in column, so the shell isn't sent the field."""
    doc = with_ca_code()
    table = next(
        b
        for p in doc["apps"]["pages"]
        for b in p["regions"].get("main", [])
        if b["block"] == "case_table"
    )
    table["props"]["columns"] = ["code", "case_priority"]
    doc["fields"]["case_priority"] = {"type": "text", "label": "Landlord's priority"}

    def sent() -> list[str]:
        assert validate(doc) == []
        wf = WorkflowV1.model_validate(doc)
        row = release(workflow=doc)
        return [f.key for f in ui.step_fields(wf, row, wf.flows[0])]

    assert "case_priority" not in sent()
    [form] = [
        f
        for f in doc["forms"].values()
        if any(c["field"] == "ca_code" for s in f["sections"] for r in s["rows"] for c in r)
    ]
    form["sections"][0]["rows"].append([{"field": "case_priority"}])
    assert "case_priority" in sent()


def test_a_page_may_name_a_field_only_a_later_step_fills() -> None:
    assert validate(with_ca_code()) == []


def test_the_pages_name_the_fields_a_row_carries() -> None:
    doc = with_ca_code()
    assert "ca_code" not in cases.start_fields(doc, doc["flows"][0])
    # in page order, each once, without the built-in columns (code, status)
    assert set(paged(doc)) >= {"site_name", "ca_code", "city", "ca_amount"}
    assert len(paged(doc)) == len(set(paged(doc))) and "code" not in paged(doc)


def test_a_block_without_a_flow_shows_the_first_flow_as_the_shell_does() -> None:
    fields = {k: {"type": "text", "label": k} for k in "abcd"}
    blocks = [
        {"block": "case_table", "props": {"columns": ["code", "a"]}},
        {"block": "case_table", "props": {"flow": "two", "subtitle_fields": ["b"]}},
        {"block": "task_inbox"},
    ]
    header = {"block": "case_header", "props": {"title_field": "c", "fields": ["d"]}}
    pages = [{"regions": {"main": blocks}}, {"flow": "two", "regions": {"header": [header]}}]
    doc = {"fields": fields, "flows": [{"key": "one"}, {"key": "two"}]}
    assert cases.page_fields({"pages": pages}, doc, "one") == ["a"]
    assert cases.page_fields({"pages": pages}, doc, "two") == ["b", "c", "d"]
    assert cases.page_fields({}, doc, "one") == []


def test_every_block_prop_that_names_a_field_reaches_the_row() -> None:
    """A block left out of PAGE_FIELDS draws a later step's field as empty, and nothing says why."""

    def named(schema: dict[str, Any]) -> bool:
        return "field" in (schema.get("x-zm-holds"), schema.get("items", {}).get("x-zm-holds"))

    declared: dict[str, set[str]] = {}
    for block, versions in catalogue.load()["blocks"].items():
        for manifest in versions.values():
            props = manifest["props"].get("properties", {})
            if found := {p for p, schema in props.items() if named(schema)}:
                declared.setdefault(block, set()).update(found)
    assert declared == {block: set(props) for block, props in cases.PAGE_FIELDS.items()}


def test_the_search_and_the_chart_name_fields_of_a_later_step() -> None:
    fields = {k: {"type": "text", "label": k} for k in "abcde"}
    search = {"layout": "one_line", "filters": ["a", "stage"], "range": "b"}
    search |= {"subtitle_fields": ["c"], "detail_fields": ["d"]}
    blocks = [
        {"block": "case_search", "props": search},
        {"block": "case_chart", "props": {"design": "ranked", "by": "e"}},
        {"block": "case_chart", "props": {"design": "ranked", "by": "status"}},
    ]
    doc = {"fields": fields, "flows": [{"key": "one"}]}
    pages = [{"regions": {"main": blocks}}]
    assert cases.page_fields({"pages": pages}, doc, "one") == ["a", "b", "c", "d", "e"]


def test_a_hidden_step_field_is_named_hidden_and_never_carried() -> None:
    doc = with_ca_code(only=["bd", "legal:2"])
    start = release(workflow=doc).forms[f"start:{FLOW}"]

    def row(levels: dict[str, int], active: Any = None) -> tuple[set[str], list[str]]:
        unseen = cases.unseen_fields(FLOW, start, doc, active, levels)
        return cases.row_fields(start, unseen, paged(doc))

    seen, hidden = row({"legal": 1})
    assert "ca_code" not in seen and hidden == HIDDEN
    seen, hidden = row({"legal": 2})
    assert "ca_code" in seen and hidden == []
    # a rule only the live release has protects a case on an older one
    seen, hidden = row({"legal": 2}, release(workflow=with_ca_code(only=["bd"])))
    assert "ca_code" not in seen and hidden == HIDDEN


# --- the list and the case page -----------------------------------------------------------------


class Conn:
    """Answers the case list's queries; `values`: case number → its latest values."""

    def __init__(self, found: list[dict[str, Any]], values: dict[int, dict[str, Any]]) -> None:
        self.rows, self.values = found, values
        self.reads: list[dict[str, Any]] = []

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        if "operaton.act_hi_actinst" in sql:  # when stages ended (issue 710)
            return []
        if "from app.case_values" in sql:
            assert "order by case_id, field, at desc, id desc" in sql  # the latest one
            self.reads.append(params)
            return [
                SimpleNamespace(case_id=r["id"], field=f, value=v)
                for i, r in enumerate(self.rows)
                for f, v in self.values.get(i, {}).items()
                if r["id"] in params["ids"] and f in params["fields"]
            ]
        if "from app.cases" in sql:
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.rows))
        if "from app.case_stage_imports" in sql or "from app.case_statuses" in sql:
            return []
        raise AssertionError(sql)


def listed(
    monkeypatch: pytest.MonkeyPatch,
    doc: dict[str, Any],
    levels: dict[str, int],
    values: dict[int, dict[str, Any]],
    n: int = 2,
    asked: list[list[str]] | None = None,
    **which: bool,
) -> tuple[list[cases.CaseRow], Conn]:
    live = release(workflow=doc)
    found = [
        {
            "id": uuid.uuid4(),
            "code": f"MX-{i:04d}",
            "flow": FLOW,
            "release_version": 1,
            "process_instance_id": f"p{i}",
            "created_at": AT,
            "started_version": 1,
        }
        for i in range(n)
    ]
    conn = Conn(found, values)

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield conn

    def answer(value: Any) -> Any:
        async def fake(*_: Any, **__: Any) -> Any:
            return value

        return fake

    async def history(ctx: Any, ids: list[str], names: Any) -> list[dict[str, Any]]:
        return [{"processInstanceId": i, "name": "case_status", "value": "open"} for i in ids]

    monkeypatch.setattr(tasks, "list_tasks", answer([]))
    monkeypatch.setattr(tasks, "person", answer(SimpleNamespace(levels=levels)))
    monkeypatch.setattr(tasks, "_workflows", answer({1: doc}))
    monkeypatch.setattr(tasks, "names_of", answer({}))
    monkeypatch.setattr(releases, "active_release", answer(live))
    monkeypatch.setattr(cases, "viewer", answer(scope.Viewer("all")))
    monkeypatch.setattr(cases, "_start_forms", answer({(1, FLOW): live.forms[f"start:{FLOW}"]}))
    monkeypatch.setattr(cases, "history_variables", history)

    async def open_steps(_: Any, codes: list[str]) -> list[Any]:  # test_holders.py
        if asked is not None:
            asked.append(codes)
        return []

    monkeypatch.setattr(holders, "open_steps", open_steps)
    monkeypatch.setattr(cases, "_cleaning_up", answer(set()))
    monkeypatch.setattr(cases.pauses, "of_cases", answer({}))
    ctx: Any = SimpleNamespace(db=Db(), operaton=None, client=SimpleNamespace(slug="pilot-local"))
    return asyncio.run(cases.list_cases(ctx, ME, **which))[0], conn


def test_an_archived_case_has_no_open_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 555: they wait until it is restored, and no list shows them."""
    asked: list[list[str]] = []
    listed(monkeypatch, with_ca_code(), {"bd": 1}, {}, 1, asked)
    listed(monkeypatch, with_ca_code(), {"bd": 1}, {}, 1, asked, archived=True)
    assert asked == [["MX-0000"], []]


def test_the_list_carries_the_steps_field_from_one_query_for_every_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {
        0: {"site_name": "Indiranagar", "ca_code": "CA-7", "ca_amount": 5, "carpet_area": 900},
        1: {"site_name": "HSR"},
    }
    found, conn = listed(monkeypatch, with_ca_code(), {"bd": 1}, values, n=60)
    assert len(found) == 60 and len(conn.reads) == 1
    # a field no page names (the carpet area) isn't even read
    assert found[0].fields == {"site_name": "Indiranagar", "ca_code": "CA-7", "ca_amount": 5}
    assert "carpet_area" not in conn.reads[0]["fields"]
    assert found[1].fields == {"site_name": "HSR"} and found[1].title == "HSR"
    assert found[0].hidden == []


def test_a_level_that_may_not_see_the_field_cant_tell_who_has_a_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = with_ca_code(only=["bd"])
    found, conn = listed(monkeypatch, doc, {"legal": 1}, {0: {"ca_code": "CA-7"}, 1: {}})
    assert [r.fields for r in found] == [{}, {}]
    assert [r.hidden for r in found] == [HIDDEN, HIDDEN]  # the same with and without
    assert "ca_code" not in conn.reads[0]["fields"]  # it never leaves the database


def with_unique(only: list[str] | None = None) -> dict[str, Any]:
    """The template, whose pages don't show the CA code, with a rule that it is unique."""
    doc = with_ca_code(only)
    doc["apps"] = matrix_retail()["apps"]
    doc["flows"][0]["unique"] = [{"key": "ca", "fields": ["ca_code"]}]
    return doc


def test_a_unique_field_no_page_shows_travels_with_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = with_unique()
    assert validate(doc) == [] and "ca_code" not in paged(doc)
    values = {0: {"ca_code": "CA-7", "ca_amount": 5}}
    found, conn = listed(monkeypatch, doc, {"bd": 1}, values)
    assert found[0].fields == {"ca_code": "CA-7"} and len(conn.reads) == 1
    (flow,) = ui.visible_ui("M", release(workflow=doc), {"bd": 1}).flows
    assert [f.key for f in flow.unique_fields] == ["ca_code"] and flow.step_fields == []


def test_a_unique_field_hidden_from_the_user_is_neither_sent_nor_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No page shows it, so nothing reads Hidden either."""
    doc = with_unique(only=["bd"])
    found, conn = listed(monkeypatch, doc, {"legal": 1}, {0: {"ca_code": "CA-7"}})
    assert found[0].fields == {} and found[0].hidden == []
    assert "ca_code" not in conn.reads[0]["fields"]
    (flow,) = ui.visible_ui("M", release(workflow=doc), {"legal": 1}).flows
    assert flow.unique_fields == []
    legal = preview.list_cases(view(doc, Preview.of("legal", 2, "Legal L2")), FLOW, None)
    assert legal and all("ca_code" not in r.fields and r.hidden == [] for r in legal)


def test_a_business_code_shows_beside_the_case_code_once_it_is_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 482; null, so the case code is used, while it is empty or hidden from the user."""
    doc = with_unique(only=["bd"])
    doc["flows"][0]["case_code"]["field"] = "ca_code"
    assert validate(doc) == []
    found, _ = listed(monkeypatch, doc, {"bd": 1}, {0: {"ca_code": "CA-7"}, 1: {}})
    assert [(r.code, r.business_code) for r in found] == [("MX-0000", "CA-7"), ("MX-0001", None)]
    found, _ = listed(monkeypatch, doc, {"legal": 1}, {0: {"ca_code": "CA-7"}}, 1)
    assert found[0].business_code is None
    bd = preview.list_cases(view(doc, Preview.of("bd", 2, "BD L2")), FLOW, None)
    assert {r.business_code for r in bd} == {r.fields.get("ca_code") for r in bd} != {None}


def test_a_rule_that_covers_another_flow_makes_its_cases_searchable_too() -> None:
    fields = {k: {"type": "text", "label": k} for k in "ab"}
    rule = {"key": "k", "fields": ["a", "b"], "across": ["two"]}
    flows = [{"key": "one", "unique": [rule]}, {"key": "two"}, {"key": "three"}]
    doc = {"fields": fields, "flows": flows}
    assert cases.unique_fields(doc, "one") == cases.unique_fields(doc, "two") == ["a", "b"]
    assert cases.unique_fields(doc, "three") == []


# --- `/app/ui` and the preview --------------------------------------------------------------------


def test_the_shell_gets_the_label_and_type_of_the_step_fields_its_pages_name() -> None:
    (flow,) = ui.visible_ui("M", release(workflow=with_ca_code()), {"legal": 1}).flows
    assert [(f.key, f.type) for f in flow.step_fields] == [
        ("ca_code", "text"),
        ("ca_amount", "number"),
    ]
    assert not {f.key for f in flow.step_fields} & {f.key for f in flow.start_fields}
    (plain,) = ui.visible_ui("M", release(), {"legal": 1}).flows
    assert plain.step_fields == []


def view(doc: dict[str, Any], who: Preview) -> preview.View:
    built = preview.build("pilot-local", doc)
    data = preview_mock.dataset("pilot-local", built.workflow, who.seed, date(2026, 12, 1))
    return preview.View("pilot-local", built, preview.persona(built.workflow, who), data)


def test_the_preview_masks_the_field_and_shows_it_only_once_its_step_is_done() -> None:
    doc = with_ca_code(only=["bd"])
    bd = view(copy.deepcopy(doc), Preview.of("bd", 2, "BD L2"))
    by_code = {c.code: c for c in bd.data.cases}
    rows = preview.list_cases(bd, FLOW, None)
    filled = {r.code for r in rows if "ca_code" in r.fields}
    done = {
        c for c in by_code if any(e.task == "fin_ca_entry" and e.kind == "submitted"
                                  for e in by_code[c].events)
    }  # fmt: skip
    assert filled == done & {r.code for r in rows} and 0 < len(filled) < len(rows)
    code = min(filled)
    detail = preview.get_case(bd, code)
    assert detail.row.fields["ca_code"] == by_code[code].values["ca_code"]
    # the start form's sections stay its own: the header has the CA code, not "Other details"
    assert "_other" not in {s.key for s in detail.sections}
    legal = preview.list_cases(view(doc, Preview.of("legal", 2, "Legal L2")), FLOW, None)
    assert legal and all(r.hidden == HIDDEN and "ca_code" not in r.fields for r in legal)

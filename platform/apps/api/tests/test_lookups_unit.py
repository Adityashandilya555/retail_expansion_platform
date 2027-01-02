"""S3-56 without the stack: a lookup's source from the release, what a submit's pick becomes and
what it fills, the picker's pages, and the checks on a list row's values."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, field_history, lists, lookups, tasks
from zm_api.errors import Forbidden, FormInvalid, NotFound

ROW, OLD = str(uuid.uuid4()), str(uuid.uuid4())
WORKFLOW: dict[str, Any] = {
    "fields": {
        "cc": {
            "type": "lookup",
            "label": "Cost centre",
            "source": {"list": "cost_centres"},
            "show": ["name"],
            "fills": [{"from": "owner", "to": "owner"}, {"from": "budget", "to": "hidden_budget"}],
        },
        "owner": {"type": "text", "label": "Owner"},
        "vendor": {
            "type": "lookup",
            "label": "Vendor",
            "source": {"flow": "vendor", "where": {"field": "gstin", "op": "is_set"}},
            "show": ["vendor_name", "code"],
            "fills": [{"from": "gstin", "to": "gstin"}],
        },
        "gstin": {"type": "text", "label": "GSTIN"},
        "city": {
            "type": "select",
            "label": "City",
            "options_from": {"list": "cities", "label": "name"},
        },
        "towns": {
            "type": "multi_select",
            "label": "Towns",
            "options_from": {"list": "cities", "label": "name"},
        },
        "plain": {"type": "text", "label": "Plain"},
        "bank": {
            "type": "lookup",
            "label": "Vendor bank",
            "source": {"list": "vendors"},
            "show": ["name", "bank_account"],
        },
    }
}
PROPS = {k: {} for k in ("cc", "owner", "vendor", "gstin", "city", "towns", "plain")}
FORM = {
    "schema": {"properties": {**PROPS, "bank": {}}},
    "layout": [
        {"key": "main", "title": "Main", "rows": [[{"field": k}] for k in PROPS]},
        {
            "key": "finance",
            "title": "Finance",
            "rows": [[{"field": "bank"}]],
            "hidden_below_level": {"department": "finance", "level": 2},
        },
    ],
}
BD1 = tasks.Person(uuid.uuid4(), {"bd": 1})
FINANCE2 = tasks.Person(uuid.uuid4(), {"bd": 1, "finance": 2})
LEGAL1 = tasks.Person(uuid.uuid4(), {"legal": 1})
ROWS = {
    ROW: {
        "id": ROW,
        "values": {"name": "CC-104 Ops", "owner": "Priya", "budget": 9},
        "label": "cc-104 ops priya 9",
    },
}
CASES = {"VN-0012": {"vendor_name": "Acme", "gstin": "29ABCDE1234F1Z5", "code": "VN-0012"}}


class Conn:
    """Answers `_options`' query: the cities list's active labels among those wanted."""

    def __init__(self) -> None:
        self.sql: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, sql: Any, params: dict[str, Any]) -> Any:
        self.sql.append((str(sql), params))
        offered = {"Mysuru"} if params.get("k") == "cities" and params.get("c") == "name" else set()
        return SimpleNamespace(scalars=lambda: [w for w in params["w"] if w in offered])


SEARCHED: list[Any] = []


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> Any:
    conn = Conn()
    people = {p.id: p for p in (BD1, FINANCE2, LEGAL1)}

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield conn

    async def list_rows(conn: Any, key: str, **kw: Any) -> list[dict[str, Any]]:
        SEARCHED.append(kw.get("search"))
        ids = kw.get("ids")
        rows = [r for r in ROWS.values() if ids is None or r["id"] in ids]
        if key == "vendors":
            rows = [{"id": "v1", "values": {"name": "Acme", "bank_account": "50100"}, "label": "x"}]
        if key == "cities":
            rows = [{"id": "c1", "values": {"name": "Mysuru"}, "label": "mysuru"}]
            rows = [r for r in rows if ids is None or r["id"] in ids]
        return rows

    async def flow_cases(conn: Any, src: Any, wf: Any, **kw: Any) -> list[lookups.Found]:
        codes = kw.get("codes") or list(CASES)
        return [lookups._found(c, CASES[c], src.show, c) for c in codes if c in CASES]

    async def latest(conn: Any, ids: list[Any]) -> dict[Any, dict[str, Any]]:
        return {
            i: {"cc": {"source": "list:cost_centres", "id": OLD, "label": "CC-090"}} for i in ids
        }

    async def active(conn: Any) -> Any:
        return SimpleNamespace(workflow=WORKFLOW, forms={"start:f": FORM, "start:g": FORM})

    async def person(conn: Any, user_id: Any) -> tasks.Person:
        return people[user_id]

    def startable_flow(release: Any, flow: str, groups: set[str]) -> dict[str, Any]:
        if flow == "nope":
            raise NotFound("No such flow")
        if not groups & {"bd__L1", "finance__L2"}:  # f and g: BD and Finance start them
            raise Forbidden("You can't start this flow")
        return {}

    monkeypatch.setattr(lookups, "list_rows", list_rows)
    monkeypatch.setattr(lookups, "flow_cases", flow_cases)
    monkeypatch.setattr(lookups, "_latest", latest)
    monkeypatch.setattr(tasks, "_active", active)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "startable_flow", startable_flow)
    SEARCHED.clear()
    return SimpleNamespace(db=Db(), conn=conn)


def test_the_source_of_a_lookup_and_of_a_list_backed_select() -> None:
    cc = lookups.source_of(WORKFLOW, "cc")
    assert cc is not None and (cc.name, cc.show, cc.fills) == (
        "list:cost_centres",
        ("name",),
        (("owner", "owner"), ("budget", "hidden_budget")),
    )
    vendor = lookups.source_of(WORKFLOW, "vendor")
    assert vendor is not None and (vendor.name, vendor.status) == (
        "flow:vendor",
        ("open", "completed"),
    )
    city = lookups.source_of(WORKFLOW, "city")
    assert city is not None and (city.name, city.show) == ("list:cities", ("name",))
    assert (
        lookups.source_of(WORKFLOW, "plain") is None and lookups.source_of(WORKFLOW, "nope") is None
    )


def test_a_pick_gets_its_label_from_the_source_and_fills_only_shown_fields(ctx: Any) -> None:
    sent = {
        "cc": {"id": ROW, "label": "forged"},
        "vendor": {"id": "VN-0012"},
        "owner": "typed",
        "city": "Mysuru",
        "towns": ["Mysuru"],
    }
    out = asyncio.run(lookups.apply(ctx, WORKFLOW, PROPS, sent))
    assert out["cc"] == {"source": "list:cost_centres", "id": ROW, "label": "CC-104 Ops"}
    assert out["owner"] == "Priya" and "hidden_budget" not in out  # not on the sender's form
    assert out["vendor"] == {"source": "flow:vendor", "id": "VN-0012", "label": "Acme"}
    assert out["gstin"] == "29ABCDE1234F1Z5" and out["city"] == "Mysuru"


def test_a_pick_the_source_doesnt_offer_is_refused_unless_the_case_holds_it(ctx: Any) -> None:
    with pytest.raises(FormInvalid) as e:
        asyncio.run(
            lookups.apply(
                ctx, WORKFLOW, PROPS, {"cc": {"id": OLD}, "city": "c9", "vendor": {"id": "VN-1"}}
            )
        )
    assert sorted(x.path for x in e.value.errors) == ["/cc", "/city", "/vendor"]
    kept = asyncio.run(lookups.apply(ctx, WORKFLOW, PROPS, {"cc": {"id": OLD}}, uuid.uuid4()))
    assert kept["cc"]["label"] == "CC-090"  # the case's own earlier pick, deactivated since


def test_blank_and_malformed_picks_are_left_for_the_schema(ctx: Any) -> None:
    sent = {"cc": None, "vendor": "VN-0012", "city": "", "plain": "x"}
    assert asyncio.run(lookups.apply(ctx, WORKFLOW, PROPS, sent)) == sent
    assert asyncio.run(lookups.apply(ctx, WORKFLOW, {"plain": {}}, {"plain": "x"})) == {
        "plain": "x"
    }


def test_the_picker_answers_show_columns_and_a_cursor_for_more(
    ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    picks = asyncio.run(lookups.search(ctx, BD1.id, "start:f", "cc", q="ops"))
    assert [p.model_dump() for p in picks.items] == [
        {"id": ROW, "label": "CC-104 Ops", "columns": {"name": "CC-104 Ops"}}
    ]
    assert picks.next_cursor is None
    assert SEARCHED == [("name",)]  # `q` searches the shown column only (S3-56 review)
    monkeypatch.setattr(lookups, "PICK", 1)
    monkeypatch.setitem(CASES, "VN-0013", {"vendor_name": "Bolt", "gstin": "x", "code": "VN-0013"})
    more = asyncio.run(lookups.search(ctx, BD1.id, "start:f", "vendor", q="a"))
    assert [p.id for p in more.items] == ["VN-0012"] and more.next_cursor is not None
    assert lookups._after(more.next_cursor) == ("VN-0012", "VN-0012")
    assert lookups._after("not base64!") is None and lookups._after(None) is None
    for form, field in (("start:nope", "cc"), ("start:f", "missing"), ("start:f", "plain")):
        with pytest.raises(NotFound):
            asyncio.run(lookups.search(ctx, BD1.id, form, field))


def test_the_picker_answers_only_on_a_form_the_user_may_fill(
    ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3-56 review: no picking from a flow one may not start, a section hidden below one's
    level (#56), or a task form one has no open task for; a task's form reads its own release."""
    search = lambda user, form, field, task=None: asyncio.run(  # noqa: E731
        lookups.search(ctx, user, form, field, task_id=task)
    )
    assert search(FINANCE2.id, "start:f", "bank").items  # Finance L2 sees the Finance section
    with pytest.raises(NotFound):
        search(BD1.id, "start:f", "bank")  # below the section's level
    with pytest.raises(NotFound):
        search(LEGAL1.id, "start:f", "cc")  # not a starter of the flow
    with pytest.raises(NotFound):
        search(BD1.id, "check", "cc")  # a task's form, with no task named

    # v3's task form picks cost centres from another list than the active release's
    old = {
        "fields": {
            **WORKFLOW["fields"],
            "cc": {**WORKFLOW["fields"]["cc"], "source": {"list": "old_cc"}},
        }
    }
    views = {
        "t-mine": SimpleNamespace(
            editable=True,
            form_key="check",
            release=SimpleNamespace(workflow=old),
            form={"schema": {"properties": {"cc": {}}}},
        ),
        "t-read": SimpleNamespace(editable=False, form_key="check"),
    }

    async def open_task(ctx: Any, user_id: Any, task_id: str) -> Any:
        if task_id not in views:
            raise NotFound("No such task")
        return views[task_id]

    keys: list[str] = []

    async def list_rows(conn: Any, key: str, **kw: Any) -> list[dict[str, Any]]:
        keys.append(key)
        return []

    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(lookups, "list_rows", list_rows)
    assert search(BD1.id, "check", "cc", "t-mine").items == [] and keys == ["old_cc"]
    for form, task in (("check", "t-read"), ("check", "t-gone"), ("other", "t-mine")):
        with pytest.raises(NotFound):
            search(BD1.id, form, "cc", task)
    with pytest.raises(NotFound):
        search(BD1.id, "check", "owner", "t-mine")  # not a field of that task's form


def test_a_list_backed_select_checks_its_values_in_the_database(ctx: Any) -> None:
    """S3-56 review: past the picker's 500 options, the database says which values are offered."""
    src = lookups.source_of(WORKFLOW, "city")
    assert src is not None
    found = asyncio.run(lookups._options(ctx.conn, src, ["Mysuru", "Atlantis"]))
    assert found == {"Mysuru"}
    sql, params = ctx.conn.sql[-1]
    assert "= any(:w)" in sql and params == {
        "k": "cities",
        "c": "name",
        "w": ["Atlantis", "Mysuru"],
    }
    assert asyncio.run(lookups._options(ctx.conn, src, [])) == set()


def _current_world(monkeypatch: pytest.MonkeyPatch, *, hidden: set[str], visible: bool) -> None:
    holder = tasks.Case(uuid.uuid4(), "AU-001", "audit", 3, "p1", None)  # type: ignore[arg-type]

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {c: holder for c in codes if c == holder.code}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {3: WORKFLOW}

    async def starts(*_: Any) -> dict[Any, Any]:
        return {}

    async def hidden_for(*_: Any) -> set[str]:
        return hidden

    async def latest(conn: Any, ids: list[Any]) -> dict[Any, dict[str, Any]]:
        return {
            i: {"cc": {"source": "list:cost_centres", "id": ROW, "label": "CC-104"}} for i in ids
        }

    async def sees(ctx: Any, user_id: Any, case: Any, levels: Any) -> bool:
        return visible

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(cases, "_start_forms", starts)
    monkeypatch.setattr(field_history, "hidden_for", hidden_for)
    monkeypatch.setattr(lookups, "_latest", latest)
    monkeypatch.setattr(cases, "visible", sees)


def test_current_values_answer_only_for_a_pick_a_visible_case_holds(
    ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3-56 review: "Current values" names the holding case; another record, another case, a
    field hidden from the viewer or a case they may not see is 404, so codes can't be guessed."""
    current = lambda record, code="AU-001": asyncio.run(  # noqa: E731
        lookups.current(ctx, BD1.id, "cc", record, code)
    )
    _current_world(monkeypatch, hidden=set(), visible=True)
    assert current(ROW).columns == {"name": "CC-104 Ops"}
    for record, code in ((OLD, "AU-001"), (ROW, "AU-404")):
        with pytest.raises(NotFound):
            current(record, code)
    _current_world(monkeypatch, hidden={"cc"}, visible=True)
    with pytest.raises(NotFound):
        current(ROW)
    _current_world(monkeypatch, hidden=set(), visible=False)
    with pytest.raises(NotFound):
        current(ROW)


def test_values_are_shown_as_text() -> None:
    assert [lookups._text(v) for v in (None, True, False, {"label": "A"}, {"text": "B"}, 5)] == [
        "",
        "Yes",
        "No",
        "A",
        "B",
        "5",
    ]
    assert lookups._like("50%_off\\") == "50\\%\\_off\\\\"
    assert lookups._ids({"id": "x"}, False) == ["x"] and lookups._ids(["a", 1], True) == ["a"]
    assert lookups._ids({"id": 5}, False) == [] and lookups._ids("", True) == []


def test_a_where_filters_a_flows_cases() -> None:
    src = lookups.source_of(WORKFLOW, "vendor")
    assert src is not None
    assert lookups._passes(src, {"gstin": "x"}, WORKFLOW)
    assert not lookups._passes(src, {}, WORKFLOW)
    broken = lookups.Source("flow", "vendor", ("code",), where={"nope": True})
    assert not lookups._passes(broken, {}, WORKFLOW)


COLUMNS = [
    {"key": "name", "label": "Name"},
    {"key": "budget", "label": "Budget", "type": "currency"},
    {"key": "open", "label": "Open", "type": "yes_no"},
    {"key": "since", "label": "Since", "type": "date"},
    {"key": "owner", "label": "Owner", "type": "user"},
]


def test_a_rows_values_fit_their_columns_and_make_its_search_text() -> None:
    owner = str(uuid.uuid4())
    sent = {"name": "CC-104", "budget": 5000, "open": True, "since": "2026-04-01", "owner": owner}
    values, label = lists.checked(COLUMNS, sent)
    assert values["budget"] == 5000 and label == f"CC-104 5000 True 2026-04-01 {owner}"


@pytest.mark.parametrize(
    ("values", "paths"),
    [
        ({"name": 5}, ["/values/name"]),
        ({"budget": "lots"}, ["/values/budget"]),
        ({"budget": True}, ["/values/budget"]),
        ({"open": "yes"}, ["/values/open"]),
        ({"since": "1 April"}, ["/values/since"]),
        ({"owner": "Priya"}, ["/values/owner"]),
        ({"zip": "x"}, ["/values/zip"]),
        ({"name": ""}, ["/values"]),
    ],
)
def test_a_value_that_doesnt_fit_is_named(values: dict[str, Any], paths: list[str]) -> None:
    with pytest.raises(FormInvalid) as e:
        lists.checked(COLUMNS, values)
    assert [x.path for x in e.value.errors] == paths


def test_the_fills_run_before_the_rules_that_read_them(ctx: Any) -> None:
    """S3-56 review: a field a rule over a filled value shows keeps its fill; a pick a rule hides
    fills nothing (`tasks.filled`, run by both the start and a task's submit)."""
    owner_set = {"field": "owner", "op": "is_set"}
    form = {
        "schema": {
            "properties": {
                "cc": {"x-zm-type": "lookup"},
                "owner": {"x-zm-type": "text"},
                "hidden_budget": {"x-zm-type": "number", "x-zm-visible-if": owner_set},
            }
        }
    }
    out = asyncio.run(tasks.filled(ctx, WORKFLOW, form, {"cc": {"id": ROW}}))
    assert tasks._shown(form, out) == {
        "cc": {"source": "list:cost_centres", "id": ROW, "label": "CC-104 Ops"},
        "owner": "Priya",
        "hidden_budget": 9,
    }
    # the pick itself is hidden by a rule (`plain` is empty): its fills are dropped with it
    form["schema"]["properties"]["cc"]["x-zm-visible-if"] = {"field": "plain", "op": "is_set"}
    out = asyncio.run(tasks.filled(ctx, WORKFLOW, form, {"cc": {"id": ROW}, "owner": "typed"}))
    assert tasks._shown(form, out) == {"owner": "typed"}

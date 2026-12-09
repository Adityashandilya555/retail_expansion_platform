"""S3-56 without the stack: a lookup's source from the release, what a submit's pick becomes and
what it fills, the picker's pages, and the checks on a list row's values."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import lists, lookups, tasks
from zm_api.errors import FormInvalid, NotFound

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
    }
}
PROPS = {k: {} for k in ("cc", "owner", "vendor", "gstin", "city", "towns", "plain")}
ROWS = {
    ROW: {
        "id": ROW,
        "values": {"name": "CC-104 Ops", "owner": "Priya", "budget": 9},
        "label": "cc-104 ops priya 9",
    },
}
CASES = {"VN-0012": {"vendor_name": "Acme", "gstin": "29ABCDE1234F1Z5", "code": "VN-0012"}}


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> Any:
    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield object()

    async def list_rows(conn: Any, key: str, **kw: Any) -> list[dict[str, Any]]:
        ids = kw.get("ids")
        rows = [r for r in ROWS.values() if ids is None or r["id"] in ids]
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
        return SimpleNamespace(
            workflow=WORKFLOW, forms={"start:f": {"schema": {"properties": PROPS}}}
        )

    monkeypatch.setattr(lookups, "list_rows", list_rows)
    monkeypatch.setattr(lookups, "flow_cases", flow_cases)
    monkeypatch.setattr(lookups, "_latest", latest)
    monkeypatch.setattr(tasks, "_active", active)
    return SimpleNamespace(db=Db())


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
    picks = asyncio.run(lookups.search(ctx, "start:f", "cc"))
    assert [p.model_dump() for p in picks.items] == [
        {"id": ROW, "label": "CC-104 Ops", "columns": {"name": "CC-104 Ops"}}
    ]
    assert picks.next_cursor is None
    monkeypatch.setattr(lookups, "PICK", 1)
    monkeypatch.setitem(CASES, "VN-0013", {"vendor_name": "Bolt", "gstin": "x", "code": "VN-0013"})
    more = asyncio.run(lookups.search(ctx, "start:f", "vendor", q="a"))
    assert [p.id for p in more.items] == ["VN-0012"] and more.next_cursor is not None
    assert lookups._after(more.next_cursor) == ("VN-0012", "VN-0012")
    assert lookups._after("not base64!") is None and lookups._after(None) is None
    for form, field in (("start:nope", "cc"), ("start:f", "missing"), ("start:f", "plain")):
        with pytest.raises(NotFound):
            asyncio.run(lookups.search(ctx, form, field))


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

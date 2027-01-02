"""The search on Home (`GET /app/search`): what matches, and that it reads only the cases the person
may see and never a field their level hides."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from zm_api import cases, releases, search, tasks

NOW = datetime(2026, 12, 27, tzinfo=UTC)
ME = uuid4()


def workflow(loi: dict[str, Any], name_from: int = 1) -> dict[str, Any]:
    """`name_from`: the legal level that sees the site's name."""
    rows = [[{"field": "site_name"}], [{"field": "area_name"}]]
    who = {"departments": [{"department": "legal", "min_level": name_from}]}
    sections = [
        {"key": "a", "title": "A", "rows": rows[:1], "visible_to": who},
        {"key": "b", "title": "B", "rows": rows[1:]},
    ]
    return {
        "fields": {
            "site_name": {"type": "text", "label": "Site"},
            "area_name": {"type": "text", "label": "Area"},
            "loi": {"type": "file", "label": "Signed LOI", **loi},
            "pay": {"type": "file", "label": "Token receipt"},
            "ca": {"type": "text", "label": "CA code"},
        },
        "forms": {"start": {"sections": sections}},
        "flows": [
            {"key": k, "start": {"form": "start"}, "stages": [], "case_code": {"field": "ca"}}
            for k in ("site", "refit")
        ],
    }


# release 1 hid the site's name from Legal L1, and kept every version of the LOI
RELEASES = {1: workflow({"document": {"keep_versions": True}}, name_from=2), 2: workflow({})}


@pytest.fixture
def find(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], search.SearchOut]:
    def case(code: str, flow: str, version: int, days: int) -> SimpleNamespace:
        at = NOW + timedelta(days=days)
        return SimpleNamespace(
            id=uuid4(), code=code, flow=flow, release_version=version, created_at=at
        )

    old, new = case("MX-1", "site", 1, 0), case("MX-2", "refit", 2, 1)
    values = {
        old.id: {"site_name": "Secret Plaza", "area_name": "Indiranagar", "ca": "CA-77"},
        new.id: {"site_name": "Orion Mall", "area_name": "Rajajinagar"},
    }

    def file(of: SimpleNamespace, field: str, name: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid4(), name=name, field=field, at=NOW, case_id=of.id, current=False
        )

    files = [
        *(file(old, "loi", f"loi-{n}.pdf") for n in (2, 1)),
        file(old, "pay", "paid.pdf"),
        *(file(new, "loi", f"loi-{n}.pdf") for n in (4, 3)),
    ]
    who = SimpleNamespace(id=uuid4(), name="Asha Rao", at=NOW, case_id=old.id)

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def execute(self, sql: Any, p: dict[str, Any]) -> Any:
            if "from app.cases" in str(sql):
                assert p == {"every": False, "codes": ["MX-1", "MX-2"]}
                return SimpleNamespace(all=lambda: [old, new])
            assert p == {"ids": [old.id, new.id]}  # nobody else's
            return SimpleNamespace(all=lambda: [who]) if "submissions" in str(sql) else files

    def answers(value: Any) -> Any:
        async def answer(*_: object) -> Any:
            return value

        return answer

    async def latest(_: Any, ids: Any, fields: Any) -> dict[UUID, dict[str, Any]]:
        return {i: {k: v for k, v in values[i].items() if k in fields} for i in ids}

    monkeypatch.setattr(tasks, "person", answers(SimpleNamespace(levels={"legal": 1})))
    monkeypatch.setattr(releases, "active_release", answers(SimpleNamespace(workflow=RELEASES[2])))
    monkeypatch.setattr(search, "_mine", answers({"MX-2", "MX-1"}))
    monkeypatch.setattr(tasks, "_workflows", answers(RELEASES))
    monkeypatch.setattr(cases, "_start_forms", answers({}))
    monkeypatch.setattr(cases, "_latest_values", latest)
    monkeypatch.setattr(
        tasks,
        "hidden_fields",
        lambda wf, _: {"pay", "site_name"} if wf is RELEASES[1] else {"pay"},
    )
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=Conn))
    return lambda q: asyncio.run(search.search(ctx, ME, q))


def test_every_word_is_found_in_any_order_whatever_its_case() -> None:
    assert search.matches(["loi", "indira"], "scan.pdf", "Signed LOI", "MX-1", "Indiranagar")
    assert not search.matches(["loi", "pune"], "scan.pdf", "Signed LOI", "MX-1", None)


def test_a_case_of_any_flow_is_found_by_its_name_or_a_code(find: Any) -> None:
    def told(q: str) -> list[tuple[Any, ...]]:
        return [(c.code, c.flow, c.title, c.business_code) for c in find(q).cases]

    assert told("orion") == [("MX-2", "refit", "Orion Mall", None)]
    assert told("ca-77") == [("MX-1", "site", "Indiranagar", "CA-77")]
    assert [code for code, *_ in told("mx-")] == ["MX-2", "MX-1"]  # the latest first


def test_a_name_the_cases_own_release_hides_is_neither_matched_nor_told(find: Any) -> None:
    out = find("secret")
    assert (out.cases, out.people, out.documents) == ([], [], [])
    assert {d.case_title for d in find("mx-1 loi").documents} == {"Indiranagar"}
    [asha] = find("asha").people
    assert (asha.name, asha.case_title) == ("Asha Rao", "Indiranagar")


def test_documents_are_those_the_case_page_lists(find: Any) -> None:
    assert {d.name for d in find("mx-1 loi").documents} == {"loi-1.pdf", "loi-2.pdf"}  # kept
    assert [d.name for d in find("mx-2 loi").documents] == ["loi-4.pdf"]  # only the newest
    assert find("receipt").documents == []  # hidden from this level
    assert {d.business_code for d in find("ca-77").documents} == {"CA-77"}  # by its case's code

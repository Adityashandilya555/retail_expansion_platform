"""The search on Home (`GET /app/search`): what matches, and that it reads only the cases the person
may see and never a field their level hides."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from zm_api import releases, search, tasks

NOW = datetime(2026, 12, 27, tzinfo=UTC)
WF = {
    "fields": {"loi": {"type": "file", "label": "Signed LOI"}, "pay": {"label": "Token receipt"}},
    "flows": [],
}


def test_every_word_is_found_in_any_order_whatever_its_case() -> None:
    assert search.matches(["loi", "indira"], "scan.pdf", "Signed LOI", "MX-1", "Indiranagar")
    assert not search.matches(["loi", "pune"], "scan.pdf", "Signed LOI", "MX-1", None)


def test_a_hidden_document_is_not_found_and_only_seen_cases_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[dict[str, Any]] = []

    def file(field: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=uuid4(),
            name="scan.pdf",
            field=field,
            at=NOW,
            code="MX-1",
            title="Indiranagar",
            release_version=1,
        )

    who = SimpleNamespace(id=uuid4(), name="Asha Rao", at=NOW, code="MX-1", title=None)

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None: ...

        async def execute(self, sql: Any, p: dict[str, Any]) -> SimpleNamespace:
            given.append(p)
            found = [who] if "app.submissions" in str(sql) else [file("loi"), file("pay")]
            return SimpleNamespace(all=lambda: found)

    async def person(*_: object) -> SimpleNamespace:
        return SimpleNamespace(levels={"legal": 1})

    async def live(*_: object) -> SimpleNamespace:
        return SimpleNamespace(workflow=WF)

    async def mine(*_: object) -> set[str]:
        return {"MX-1"}

    async def workflows(*_: object) -> dict[int, Any]:
        return {1: WF}

    async def hidden(*_: object) -> set[str]:
        return {"pay"}

    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(releases, "active_release", live)
    monkeypatch.setattr(search, "_mine", mine)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(tasks, "hidden_now", hidden)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=Conn))
    find = lambda q: asyncio.run(search.search(ctx, uuid4(), q))  # noqa: E731
    out = find("indiranagar")
    assert [d.label for d in out.documents] == ["Signed LOI"] and out.people == []
    assert [p.name for p in find("asha").people] == ["Asha Rao"]
    assert all((p["every"], p["codes"]) == (False, ["MX-1"]) for p in given)

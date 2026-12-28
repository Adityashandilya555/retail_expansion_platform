"""Junk and deleting for good (#556): who may, the counts reports keep, and what other cases keep of
one. `test_junk_integration.py` runs it against a real engine."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest

from zm_api import archives, junk, kpis
from zm_api.archives import Actor
from zm_api.errors import Forbidden
from zm_api.kpis import CaseSpan, Counted, Facts, Run

ASHA = uuid.uuid4()
NOW = datetime(2026, 12, 20, 9, tzinfo=UTC)
THEN = datetime(2026, 12, 19, 9, tzinfo=UTC)


def person(admin: bool = False, held: set[str] | None = None, **levels: int) -> Actor:
    return Actor(ASHA, admin, levels, {"cfo", *(held or set())}, held or set())


def doc(**controls: Any) -> dict[str, Any]:
    return {
        "fields": {},
        "flows": [{"key": "f", "case_label": "Site", "stages": [], "controls": controls}],
    }


@pytest.mark.parametrize("workflow", [doc(), {"flows": [{"key": "f"}]}, {"flows": []}])
def test_nobody_deletes_until_the_flow_says_who(workflow: dict[str, Any]) -> None:
    for who in (person(admin=True), person(bd=9), person(held={"cfo"})):
        assert not junk.may_delete(workflow, "f", who)


def test_only_those_named_delete_a_client_admin_included() -> None:
    wf = doc(delete={"who": [{"role": "cfo"}, {"department": "bd", "level": 2}]})
    assert junk.may_delete(wf, "f", person(held={"cfo"}))
    assert junk.may_delete(wf, "f", person(bd=2))
    assert not junk.may_delete(wf, "f", person(bd=1))
    # Publish says "BD L2", so a higher level may only where it says "or above" (review of #587)
    assert not junk.may_delete(wf, "f", person(bd=3))
    above = doc(delete={"who": [{"department": "bd", "level": 2, "or_above": True}]})
    assert junk.may_delete(above, "f", person(bd=3))
    assert not junk.may_delete(above, "f", person(bd=1))
    assert not junk.may_delete(wf, "f", person(admin=True))  # `cfo` only as someone's cover
    flows = [("f", wf)]
    assert archives.ever(flows, person(held={"cfo"})) and not archives.ever(flows, person(bd=1))


def test_nobody_gives_themselves_the_right_to_delete(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Review of #587: a client admin sets everyone's roles and levels, their own too."""
    now = {("f", "its rule")}

    async def rights(*_: Any) -> frozenset[tuple[str, str]]:
        return frozenset(now)

    monkeypatch.setattr(junk, "rights", rights)
    ctx: Any = SimpleNamespace(client=SimpleNamespace(slug="pilot"))

    def granted(to: uuid.UUID, before: set[tuple[str, str]]) -> None:
        asyncio.run(junk.granted(ctx, None, to, ASHA, frozenset(before)))  # type: ignore[arg-type]

    with pytest.raises(Forbidden, match="ask another client admin"):
        granted(ASHA, set())
    granted(ASHA, now)  # had it already: any other change of theirs is fine
    assert caplog.records == []
    other = uuid.uuid4()
    granted(other, set())
    [line] = caplog.records
    assert (line.by, line.to, line.flows) == (str(ASHA), str(other), ["f"])  # type: ignore[attr-defined]


def test_who_moves_to_junk_is_its_own_setting() -> None:
    wf = doc(archive={"who": [{"department": "bd", "level": 1}]})
    assert archives.may(wf, "f", "archive", person(bd=1), None, {})
    assert not archives.may(wf, "f", "junk", person(bd=1), None, {})
    assert archives.may(wf, "f", "junk", person(admin=True), None, {})


def test_reports_count_a_deleted_case_in_the_view_of_every_case_only() -> None:
    facts = Facts(
        [CaseSpan("x", "f", NOW, None)],
        [Run("x", "f", "a", THEN, THEN, "completed")],
        deleted=[Counted("f", "a", THEN, 2), Counted("g", "a", THEN, 5)],
    )
    kpi = [{"key": "k", "label": "K", "type": "count", "to": "a", "flow": "f"}]
    figure = lambda found: kpis.compute(doc(), kpi, found, NOW)[0].value  # noqa: E731
    assert figure(facts) == 3
    assert figure(facts.only({"x"})) == 1
    assert figure(facts.kept(doc(archive={"in_kpis": False}))) == 1
    # nor in the own view of someone who sees every case (a cut of None)
    every = {"mine": None, "department": None}
    shown = lambda view: kpis.answer(  # noqa: E731
        doc() | {"kpi_scope": "switchable"}, kpi, facts, every, view, NOW
    )[0]
    assert [shown(v).value for v in ("client", "department", "mine")] == [3, 1, 1]
    assert shown("mine").scope == "mine"


def test_a_deleted_case_stays_in_its_month_in_every_time_zone() -> None:
    kpi = [{"key": "k", "label": "K", "type": "count", "to": "a", "per": "month", "flow": "f"}]
    at = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)
    here = Facts([CaseSpan("x", "f", THEN, None)], [Run("x", "f", "a", at, at, "completed")])
    gone = Facts([], [], deleted=[Counted("f", "a", at, 1)])
    for zone, months in (("UTC", [0, 1]), ("America/Los_Angeles", [1, 0])):
        for facts in (here, gone):
            found = kpis.compute(doc(), kpi, facts, NOW, "2m", ZoneInfo(zone))[0]
            assert [p.value for p in found.series] == months


def test_another_cases_pick_keeps_the_code_alone() -> None:
    pick = {"source": "flow:f", "id": "F-1", "label": "Secret"}
    other = {**pick, "id": "F-2"}
    row = {"source": "list:x", "id": "F-1", "label": "A list's row"}
    value = {"a": pick, "rows": [{"b": pick}, other], "c": row, "d": "F-1"}
    bare = {**pick, "label": "F-1"}
    want = {"a": bare, "rows": [{"b": bare}, other], "c": row, "d": "F-1"}
    assert junk._unlabel(value, "F-1") == want


@pytest.mark.parametrize(
    ("status", "result"),
    [("rejected:legal", "rejected"), ("closed:legal", "rejected"), ("completed", "completed"),
     ("closed", "withdrawn"), ("withdrawn", "withdrawn")],
)  # fmt: skip
def test_a_waiting_stage_is_told_how_the_junked_case_ended(
    monkeypatch: pytest.MonkeyPatch, status: str, result: str
) -> None:
    class Db:
        async def __aenter__(self) -> "Db":
            return self

        async def __aexit__(self, *_: Any) -> None: ...

        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(first=lambda: (1,))

    monkeypatch.setattr(junk.endings, "_status", lambda *_: asyncio.sleep(0, status))
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=Db))
    assert asyncio.run(junk._result(ctx, cast(Any, SimpleNamespace(id=uuid.uuid4())))) == result

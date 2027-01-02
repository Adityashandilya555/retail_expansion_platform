"""Archive and restore (#555): who may, how a due date moves on, and the time KPIs leave out.
`test_archive_integration.py` runs it against a real engine."""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import approvals, archives, kpis, releases, tasks, uniques
from zm_api.archives import Actor, dated, ever, may, moved
from zm_api.errors import Conflict
from zm_api.kpis import CaseSpan, Facts, Run
from zm_api.operaton import OperatonError
from zm_api.pauses import Pause, paused
from zm_schema.uniques import Rule

NOW = datetime(2026, 12, 20, 9, tzinfo=UTC)
ASHA, BOSS = uuid.uuid4(), uuid.uuid4()
DAY = timedelta(days=1)


def person(who: uuid.UUID = ASHA, admin: bool = False, **levels: int) -> Actor:
    return Actor(who, admin, levels, frozenset())


def doc(**controls: Any) -> dict[str, Any]:
    fields = {"rent": {"type": "number", "label": "Rent"}}
    return {"fields": fields, "flows": [{"key": "f", "stages": [], "controls": controls}]}


def allowed(workflow: dict[str, Any], kind: str, who: Actor, **values: Any) -> bool:
    return may(workflow, "f", kind, who, ASHA, values)


@pytest.mark.parametrize("workflow", [doc(), {"fields": {}, "flows": [{"key": "f"}]}])
@pytest.mark.parametrize("kind", ["archive", "restore"])
def test_a_flow_that_says_nothing_lets_client_admins_only(
    workflow: dict[str, Any], kind: str
) -> None:
    assert allowed(workflow, kind, person(BOSS, admin=True))
    assert not allowed(workflow, kind, person(bd=3))
    flows = [("f", workflow)]
    assert ever(flows, person(BOSS, admin=True)) and not ever(flows, person(bd=3))


def test_who_archives_and_who_restores_are_two_settings() -> None:
    lead = [{"department": "bd", "level": 2, "or_above": True}]
    wf = doc(archive={"who": lead}, restore={"who": [{"role": "cfo"}], "admins": False})
    assert allowed(wf, "archive", person(bd=3)) and not allowed(wf, "archive", person(bd=1))
    assert not allowed(wf, "restore", person(bd=3))
    assert not allowed(wf, "restore", person(BOSS, admin=True))
    assert allowed(wf, "restore", Actor(BOSS, False, {}, {"cfo"}))


def test_a_condition_also_binds_client_admins() -> None:
    wf = doc(archive={"when": {"field": "rent", "op": "lt", "value": 100}})
    assert allowed(wf, "archive", person(BOSS, admin=True), rent=50)
    assert not allowed(wf, "archive", person(BOSS, admin=True), rent=500)
    assert not allowed(wf, "archive", person(bd=3), rent=50)


def test_the_starter_may_be_named() -> None:
    wf = doc(archive={"who": [{"initiator": True}]})
    assert allowed(wf, "archive", person()) and not allowed(wf, "archive", person(BOSS))
    assert ever([("f", wf)], person(BOSS))  # of the cases they started


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def test_a_due_date_moves_on_by_the_time_the_case_was_away() -> None:
    archived = NOW - 10 * DAY
    due, made = stamp(archived + DAY), stamp(archived - DAY)
    assert moved(due, due, made, archived, NOW) == NOW + DAY
    # counted from the date written down, so a second try after half a restore moves it no further
    assert moved(due, stamp(NOW + DAY), made, archived, NOW) == NOW + DAY
    # overdue before stays as overdue as it was
    assert moved(stamp(archived - DAY), None, made, archived, NOW) == NOW - DAY


def test_a_timer_made_while_the_case_was_away_moves_by_its_own_share() -> None:
    archived, made = NOW - 10 * DAY, NOW - 4 * DAY
    assert moved(None, stamp(made + DAY), stamp(made), archived, NOW) == NOW + DAY


def test_a_working_day_date_not_worked_out_yet_stays() -> None:
    dormant = stamp(NOW + timedelta(days=36500))
    assert moved(dormant, dormant, stamp(NOW), NOW - DAY, NOW) is None
    assert moved(None, None, None, NOW - DAY, NOW) is None


def test_the_steps_due_on_a_real_date_are_known_approvals_too() -> None:
    on = {"due": {"field": "lease_start"}}
    cfo = {"approver": {"role": "cfo"}}
    lease = {"id": "lease", "sla": on, "approval": {"chain": [cfo], "sla": {"due": "P2D"}}}
    visit = {"id": "visit", "sla": {"due": "P2D"}, "approval": {"chain": [cfo], "sla": on}}
    lanes = {"key": "both", "lanes": [[lease], [visit]]}
    wf = {"flows": [{"key": "f", "stages": [{"key": "s", "tasks": [lanes]}]}]}
    assert dated(wf) == {"lease", *approvals.step_ids(visit)}


def test_only_the_overlap_of_a_pause_counts() -> None:
    pauses = [Pause(NOW - 10 * DAY, NOW - 8 * DAY), Pause(NOW - 3 * DAY, NOW - DAY)]
    assert paused(pauses, NOW - 9 * DAY, NOW - 2 * DAY) == 2 * DAY
    assert paused(pauses, NOW - DAY, NOW) == timedelta(0) == paused([], NOW - DAY, NOW)


def test_a_write_on_an_archived_case_is_refused() -> None:
    tasks.refuse_archived(SimpleNamespace(archived_at=None))  # type: ignore[arg-type]
    with pytest.raises(Conflict, match="restore it first"):
        tasks.refuse_archived(SimpleNamespace(archived_at=NOW))  # type: ignore[arg-type]


def test_an_archived_case_holds_its_unique_value_while_the_rule_counts_it() -> None:
    def counts(state: str, archived: bool, *counted: str, deleting: bool = False) -> bool:
        rule = Rule("r", "f", ("f",), "Site", ("name",), frozenset(counted), "text", "refuse")
        gone = NOW if deleting else None
        row = SimpleNamespace(state=state, archived_at=NOW if archived else None, deleting_at=gone)
        return uniques._counts(rule, row)

    every = ("open", "completed", "closed", "withdrawn", "archived")
    assert counts("completed", True, *every)
    assert not counts("completed", True, *every[:-1])
    assert not counts("closed", True, "open", "archived")  # it held nothing before either
    assert counts("open", False, "open")
    assert counts("open", True, "completed", "archived", deleting=True)  # until its row goes


# --- KPIs ----------------------------------------------------------------------------------------

START = NOW - 20 * DAY
FLOW = {"key": "f", "case_label": "Case", "stages": [{"key": "a", "name": "A", "sla_days": 5}]}
KPI_DOC = {"flows": [FLOW], "kpis": []}


def measured(kind: str, facts: Facts, **kpi: Any) -> float | None:
    spec = {"key": "k", "label": "K", "type": kind, "flow": "f", **kpi}
    [found] = kpis.compute({**KPI_DOC, "kpis": [spec]}, [spec], facts, NOW)
    return found.value


def test_a_case_archived_while_it_ran_is_not_open() -> None:
    runs = [Run("x", "f", "a", START, None, None)]
    gone = Facts([CaseSpan("x", "f", START, None, NOW - DAY)], runs)
    here = Facts([CaseSpan("x", "f", START, None)], runs)
    assert (measured("open", here), measured("open", gone)) == (1, 0)
    assert (measured("overdue", here), measured("overdue", gone)) == (1, 0)
    # restored since: it was away then all the same, and is open again after
    for pause, was in ((Pause(NOW - DAY, NOW + DAY), 0), (Pause(NOW - 2 * DAY, NOW - DAY), 1)):
        back = Facts([CaseSpan("x", "f", START, None)], runs, {"x": [pause]}, {"x": [pause]})
        assert (measured("open", back), measured("overdue", back)) == (was, was)


def test_the_time_a_case_was_away_is_not_in_its_durations() -> None:
    away = {"x": [Pause(START + 2 * DAY, START + 12 * DAY)]}
    cases = [CaseSpan("x", "f", START, START + 14 * DAY)]
    runs = [Run("x", "f", "a", START, START + 14 * DAY, "completed")]
    assert measured("duration", Facts(cases, runs, away), **{"from": "a", "to": "a"}) == 4
    assert measured("stage_duration", Facts(cases, runs, away)) == 4
    running = [Run("x", "f", "a", NOW - 14 * DAY, None, None)]
    still = {"x": [Pause(NOW - 12 * DAY, NOW - 2 * DAY)]}
    assert measured("overdue", Facts([CaseSpan("x", "f", START, None)], running, still)) == 0


def test_a_flow_can_leave_archived_cases_out_of_every_figure() -> None:
    ended = START + DAY
    facts = Facts(
        [CaseSpan("x", "f", START, ended, NOW), CaseSpan("y", "f", START, ended)],
        [Run(c, "f", "a", START, ended, "completed") for c in "xy"],
    )
    assert facts.kept(doc()) is facts
    kept = facts.kept(doc(archive={"in_kpis": False}))
    assert [c.case for c in kept.cases] == ["y"] == [r.case for r in kept.runs]


AWAY = OperatonError("find_instances", 500, None)
REOPENED = Conflict("The case is closing")


def swept(
    monkeypatch: pytest.MonkeyPatch, ended: dict[str, list[str]], fails: dict[str, Exception]
) -> tuple[int, list[str]]:
    """One automatic pass over the `ended` cases of each flow: how many it archived, and every one
    it tried. Those in `fails` raise (issue 801)."""
    tried: list[str] = []
    rule = {"controls": {"archive": {"after_days": 1}}}
    live = SimpleNamespace(workflow={"flows": [{"key": f, **rule} for f in ended]})

    async def active(_conn: object) -> Any:
        return live

    async def found(_ctx: object, flow: str, *_: object) -> dict[str, dict[str, Any]]:
        return {code: {} for code in ended[flow]}

    async def archive(_ctx: object, code: str, *_: object, **__: object) -> None:
        tried.append(code)
        if code in fails:
            raise fails[code]

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(archives, "_ended", found)
    monkeypatch.setattr(archives, "archive_case", archive)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))
    return asyncio.run(archives.sweep(ctx, NOW)), tried


def test_the_automatic_archive_goes_past_a_case_that_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, "zm_api.archives"):
        done, tried = swept(monkeypatch, {"f": ["A1", "A2"], "g": ["B1"]}, {"A1": AWAY})
    assert (done, tried) == (2, ["A1", "A2", "B1"])
    [line] = caplog.records
    assert "A1" in line.getMessage() and line.exc_info


def test_the_automatic_archive_stops_after_three_errors_in_a_row_over_all_flows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended = {"f": ["A1", "A2"], "g": ["B1", "B2"], "h": ["C1"]}
    everyone = dict.fromkeys(["A1", "A2", "B1", "B2", "C1"], AWAY)
    assert swept(monkeypatch, ended, everyone) == (0, ["A1", "A2", "B1"])


def test_only_a_case_archived_starts_the_count_of_errors_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codes = ["1", "2", "3", "4", "5", "6"]
    bad = dict.fromkeys(["1", "2", "4", "5"], AWAY)
    assert swept(monkeypatch, {"f": codes}, bad) == (2, codes)
    # a case reopened meanwhile is no error, nor a sign that the engine is back
    skipped: dict[str, Exception] = {"1": AWAY, "2": REOPENED, "3": AWAY, "4": AWAY}
    assert swept(monkeypatch, {"f": codes}, skipped) == (0, codes[:4])
    only: dict[str, Exception] = dict.fromkeys(codes[:5], REOPENED)
    assert swept(monkeypatch, {"f": codes}, only) == (1, codes)

"""Working-day SLAs (issue 257): the arithmetic, and the pass that wakes dormant timers, against a
mock engine and a stand-in database."""

import asyncio
import copy
import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from zm_api import deadlines, pauses, reassign, releases, workdays
from zm_api.errors import NotFound
from zm_schema import WorkflowV1
from zm_schema.approvals import step_ids
from zm_schema.models import Calendar, Reminder, Sla
from zm_schema.versioning import upgrade
from zm_worker import working_days as wd

IST = ZoneInfo("Asia/Kolkata")
SAT_SUN = Calendar(weekly_off=["sat", "sun"])


def ist(*args: int) -> datetime:
    return datetime(*args, tzinfo=IST)  # type: ignore[misc]


def cal(holidays: list[tuple[date, str | None]] = (), region: str | None = None, **kw: Any):  # type: ignore[assignment]
    return workdays.WorkCalendar.of(Calendar(**kw) if kw else SAT_SUN, holidays, region)


# ── arithmetic ──


def test_two_working_days_from_friday_evening_is_tuesday_evening() -> None:
    friday = ist(2026, 12, 11, 17, 0)
    assert workdays.add(friday, "P2D", cal()) == ist(2026, 12, 15, 17, 0)
    # the default calendar: Asia/Kolkata, only Sunday off
    assert workdays.add(friday, "P2D", workdays.WorkCalendar.of(None)) == ist(2026, 12, 14, 17, 0)
    # calendar time would have been Sunday
    assert friday + timedelta(days=2) == ist(2026, 12, 13, 17, 0)


def test_a_monday_holiday_moves_it_to_wednesday() -> None:
    off = [(date(2026, 12, 14), None)]
    assert workdays.add(ist(2026, 12, 11, 17, 0), "P2D", cal(off)) == ist(2026, 12, 16, 17, 0)


def test_a_regional_holiday_moves_only_its_regions_cases() -> None:
    off = [(date(2026, 12, 14), "ka")]
    friday = ist(2026, 12, 11, 17, 0)
    assert workdays.add(friday, "P2D", cal(off, "ka")) == ist(2026, 12, 16, 17, 0)
    assert workdays.add(friday, "P2D", cal(off, "mh")) == ist(2026, 12, 15, 17, 0)
    assert workdays.add(friday, "P2D", cal(off)) == ist(2026, 12, 15, 17, 0)


def test_the_timezone_decides_the_day() -> None:
    """23:30 UTC on Friday is 05:00 Saturday in India: counting starts from Saturday."""
    late = datetime(2026, 12, 11, 23, 30, tzinfo=UTC)
    assert workdays.add(late, "P1D", cal()) == ist(2026, 12, 14, 5, 0)
    # in London it's still Friday
    london = workdays.WorkCalendar.of(Calendar(timezone="Europe/London", weekly_off=["sat", "sun"]))
    assert workdays.add(late, "P1D", london) == datetime(2026, 12, 14, 23, 30, tzinfo=UTC)


def test_month_and_year_ends_and_hours() -> None:
    off = [(date(2027, 1, 1), None)]
    assert workdays.add(ist(2026, 12, 31, 10, 0), "P1D", cal(off)) == ist(2027, 1, 4, 10, 0)
    assert workdays.add(ist(2026, 11, 30, 10, 0), "P1D", cal()) == ist(2026, 12, 1, 10, 0)
    # hours are clock time; landing on a day off moves to the next working day
    assert workdays.add(ist(2026, 12, 11, 20, 0), "PT6H", cal()) == ist(2026, 12, 14, 2, 0)
    assert workdays.add(ist(2026, 12, 10, 9, 0), "P1DT2H", cal()) == ist(2026, 12, 11, 11, 0)
    # from a day off, the next working day is the first one counted
    assert workdays.add(ist(2026, 12, 12, 9, 0), "P1D", cal()) == ist(2026, 12, 14, 9, 0)


def test_subtract_is_the_reverse_for_reminders() -> None:
    assert workdays.subtract(ist(2026, 12, 15, 17, 0), "P2D", cal()) == ist(2026, 12, 11, 17, 0)
    assert workdays.subtract(ist(2026, 12, 15, 17, 0), "PT4H", cal()) == ist(2026, 12, 15, 13, 0)
    # 12 hours before Monday 10:00 is Sunday night: back to Friday, same time
    assert workdays.subtract(ist(2026, 12, 14, 10, 0), "PT12H", cal()) == ist(2026, 12, 11, 22, 0)


def test_a_year_of_holidays_is_refused() -> None:
    every = [(date(2026, 1, 1) + timedelta(days=i), None) for i in range(800)]
    with pytest.raises(ValueError, match="no working day"):
        workdays.add(ist(2026, 1, 1, 9, 0), "P1D", cal(every))


# ── issue 515: a deadline that is a date ──


def test_a_date_is_due_when_its_day_ends_in_the_clients_timezone() -> None:
    thursday, sunday = date(2026, 12, 17), date(2026, 12, 13)
    assert workdays.date_due(thursday, "calendar", cal()) == ist(2026, 12, 17, 23, 59)
    assert workdays.date_due(sunday, "calendar", cal()) == ist(2026, 12, 13, 23, 59)
    london = cal(timezone="Europe/London", day_end="18:00")
    for month, utc_hour in ((1, 18), (7, 17)):  # winter and summer time
        due = workdays.date_due(date(2027, month, 14), "working", london)
        assert due == datetime(2027, month, 14, utc_hour, tzinfo=UTC)


@pytest.mark.parametrize(("where", "day"), [("next", 15), ("previous", 11), ("keep", 13)])
def test_a_date_on_a_day_off_goes_where_the_calendar_says(where: str, day: int) -> None:
    """Sunday the 13th, with the weekend off and Monday a holiday."""
    off = [(date(2026, 12, 14), None)]
    calendar = cal(off, weekly_off=["sat", "sun"], day_end="18:00", date_on_day_off=where)
    due = workdays.date_due(date(2026, 12, 13), "working", calendar)
    assert due == ist(2026, 12, day, 18, 0)


def test_a_reminder_before_a_moved_date_counts_working_days() -> None:
    """Due on Sunday, so Monday: a day before that is Friday."""
    due = workdays.date_due(date(2026, 12, 13), "working", cal())
    assert due == ist(2026, 12, 14, 23, 59)
    assert workdays.subtract(due, "P1D", cal()) == ist(2026, 12, 11, 23, 59)


@pytest.mark.parametrize("zero", [{"after": "PT0S"}, {"before": "P0D"}])
@pytest.mark.parametrize(("where", "day"), [("next", 14), ("previous", 11), ("keep", 13)])
def test_what_happens_as_the_step_falls_due_does_so_on_a_day_off_too(
    zero: dict[str, str], where: str, day: int
) -> None:
    """No time from the due date is the due date: on the kept Sunday, not the Monday after."""
    calendar = cal(weekly_off=["sat", "sun"], date_on_day_off=where)
    due = workdays.date_due(date(2026, 12, 13), "working", calendar)
    sla = Sla.model_validate({"due": {"field": "d"}, "count": "working"})
    assert deadlines.moment(sla, Reminder.model_validate(zero), None, due, calendar) == due
    assert due == ist(2026, 12, day, 23, 59)


# ── what the compiler made dormant ──


def doc(raw: dict[str, Any]) -> WorkflowV1:
    return WorkflowV1.model_validate(upgrade(copy.deepcopy(raw)))


WORKFLOW: dict[str, Any] = {
    "schema_version": 2,
    "org": {
        "departments": [
            {"key": "bd", "name": "BD", "levels": [{"n": 1, "name": "E"}, {"n": 2, "name": "M"}]}
        ],
        "calendar": {"timezone": "Asia/Kolkata", "weekly_off": ["sat", "sun"]},
    },
    "flows": [
        {
            "key": "f",
            "name": "F",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"initiator": True}], "form": "start"},
            "stages": [
                {
                    "key": "s",
                    "name": "S",
                    "department": "bd",
                    "tasks": [
                        {
                            "id": "check",
                            "name": "Check",
                            "performer": {"department": "bd", "level": 1},
                            "sla": {
                                "due": "P2D",
                                "remind": ["PT4H"],
                                "count": "working",
                                "escalate": [
                                    {"after": "P1D", "to": "holders_manager"},
                                    {"after": "P1D", "to": "next_level"},
                                ],
                                "on_breach": {"after": "P3D", "do": "close_case"},
                            },
                        },
                        {
                            "id": "plain",
                            "name": "Plain",
                            "performer": {"department": "bd", "level": 1},
                            "sla": {"due": "P2D"},
                        },
                    ],
                }
            ],
        }
    ],
    "fields": {"site": {"type": "text", "label": "Site"}},
    "forms": {"start": {"sections": [{"key": "a", "title": "A", "rows": [[{"field": "site"}]]}]}},
}


def test_plan_names_the_compilers_ids() -> None:
    found = deadlines.plan(doc(WORKFLOW))
    assert {k: s.count for k, s in found.slas.items()} == {"check": "working", "plain": "calendar"}
    # holders_manager is the worker's: next_level is the compiled `_esc0`
    timers = {k: (key, x.after, x.from_) for k, (key, x) in found.timers.items()}
    assert timers == {  # a release from before v7 counts from the step's opening
        "check_esc0": ("check", "P1D", "created"),
        "check_breach": ("check", "P3D", "created"),
    }


def test_plan_of_an_approvals_steps() -> None:
    wf = copy.deepcopy(WORKFLOW)
    task = wf["flows"][0]["stages"][0]["tasks"][1]
    task["approval"] = {
        "chain": [{"approver": {"department": "bd", "level": 1}}],
        "sla": {"count": "working", "escalate": [{"after": "P1D", "to": "next_level"}]},
    }
    found = deadlines.plan(doc(wf))
    (aid,) = [k for k in found.timers if k != "check_esc0" and k != "check_breach"]
    assert aid.startswith("plain__appr") and aid.endswith("_esc0")


def test_timer_key_reads_the_job_definition() -> None:
    """As the engine gives them (test_working_days_engine.py): the timer's own text."""
    listener = {"activityId": "check", "jobConfiguration": "DURATION: P3650DT1S"}
    assert deadlines.timer_key(listener) == "check_esc1"
    breach = {"activityId": "check_breach", "jobConfiguration": "DURATION: P3650D"}
    assert deadlines.timer_key(breach) == "check_breach"


# ── the pass ──

FRIDAY = ist(2026, 12, 11, 17, 0)
STAMP = "%Y-%m-%dT%H:%M:%S.000+0000"


def stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime(STAMP)


class Db:
    def __init__(self, holidays: list[tuple[date, str | None]] = ()) -> None:  # type: ignore[assignment]
        self.holidays, self.adjusted = list(holidays), {}
        self.rows: dict[tuple[str, str], SimpleNamespace] = {}
        """`app.sla_adjusted`; `adjusted` keeps what was first recorded."""

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(query), params or {}
        if "from app.holidays" in sql:
            return SimpleNamespace(all=lambda: self.holidays)
        if "app.sla_notices" in sql or "update app.events" in sql:  # test_moved_dates.py
            return SimpleNamespace()
        if "app.case_pauses" in sql:  # issue 555: no case was ever archived
            return SimpleNamespace(all=list)
        if "from app.cases where code" in sql:  # test_working_days_engine.py: a step of no case
            return SimpleNamespace(mappings=lambda: iter([]))
        if "from app.sla_adjusted" in sql:
            found = [r for r in self.rows.values() if "ids" not in p or r.operaton_id in p["ids"]]
            if "ids" in p:
                found = [r for r in found if r.kind == "due"]
            else:
                found = [r for r in found if r.holidays != json.loads(p["h"])]
            return SimpleNamespace(all=lambda: found)
        if "update app.sla_adjusted" in sql:
            for r in self.rows.values():
                if r.operaton_id in p["ids"]:
                    r.holidays = json.loads(p["h"])
            return SimpleNamespace()
        assert "insert into app.sla_adjusted" in sql
        self.adjusted.setdefault((p["i"], p["k"]), p["d"])
        self.rows[p["i"], p["k"]] = SimpleNamespace(
            operaton_id=p["i"], kind=p["k"], due_at=p["d"], holidays=json.loads(p["h"])
        )
        return SimpleNamespace()


class Engine:
    """Timer jobs and tasks; a job or task is dormant until its due date is set."""

    def __init__(self, created: datetime, region: str | None = None) -> None:
        dormant = stamp(created + timedelta(days=3650))
        base = {"processDefinitionId": "def1", "processInstanceId": "p1"}
        self.jobs = {
            "j_esc": {**base, "id": "j_esc", "jobDefinitionId": "d_esc", "dueDate": dormant},
            "j_breach": {**base, "id": "j_breach", "jobDefinitionId": "d_br", "dueDate": dormant},
            "j_other": {**base, "id": "j_other", "jobDefinitionId": "d_x", "dueDate": dormant},
        }
        for j in self.jobs.values():
            j |= {"createTime": stamp(created), "executionId": "e1"}
        self.definitions = {
            "d_esc": {"activityId": "check", "jobConfiguration": "DURATION: P3650DT0S"},
            "d_br": {"activityId": "check_breach", "jobConfiguration": "DURATION: P3650D"},
            "d_x": {"activityId": "elsewhere", "jobConfiguration": "DURATION: P3650D"},
        }
        self.tasks = {
            "t1": {
                **base,
                "id": "t1",
                "executionId": "e1",
                "taskDefinitionKey": "check",
                "created": stamp(created),
                "due": dormant,
            }
        }
        self.region, self.queries, self.fail = region, [], 0

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append(query)
        after = query.get("dueDates", "").removeprefix("gt_")
        return [j for j in self.jobs.values() if j["dueDate"] > after]

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return [t for t in self.tasks.values() if t["due"] > query.get("dueAfter", "")]

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return self.tasks[task_id]

    async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": i, "businessKey": "T-1"} for i in ids]

    async def job_definition(self, definition_id: str) -> dict[str, Any]:
        return self.definitions[definition_id]

    async def variable(self, instance: str, name: str) -> Any:
        assert name == "state"
        return self.region

    async def set_job_due(self, job_id: str, at: datetime) -> None:
        if self.fail:
            self.fail -= 1
            raise RuntimeError("engine down")
        self.jobs[job_id]["dueDate"] = stamp(at)

    async def set_task_due(self, task_id: str, at: datetime) -> None:
        self.tasks[task_id]["due"] = stamp(at)


def release_of(workflow: dict[str, Any]) -> Any:
    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        if definition != "def1":
            raise NotFound("no release")
        return SimpleNamespace(version=1, workflow=workflow)

    return lookup


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(releases, "release_for_task", release_of(WORKFLOW))


def run(db: Db, engine: Engine, now: datetime) -> Counter[str]:
    ctx = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))
    return asyncio.run(wd.adjust(ctx, now=now))


def test_the_pass_sets_each_timer_and_the_due_once() -> None:
    db, engine = Db(), Engine(FRIDAY)
    now = FRIDAY + timedelta(minutes=1)
    assert run(db, engine, now) == Counter(timer_adjusted=2, due_adjusted=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 15, 17, 0))  # Tuesday 17:00 IST
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 14, 17, 0))  # P1D: Monday
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 16, 17, 0))  # P3D
    assert engine.jobs["j_other"]["dueDate"] > stamp(FRIDAY + timedelta(days=3000))  # not ours
    assert set(db.adjusted) == {
        ("j_esc", "check_esc0"),
        ("j_breach", "check_breach"),
        ("t1", "due"),
    }
    # idempotent: what's set is no longer dormant, so the next pass finds nothing to do
    assert run(db, engine, now) == Counter()


def test_holidays_and_regions_in_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = copy.deepcopy(WORKFLOW)
    wf["org"]["regions"] = [{"key": "ka", "name": "Karnataka"}, {"key": "mh", "name": "MH"}]
    wf["org"]["calendar"]["region_field"] = "state"
    wf["fields"]["state"] = {
        "type": "select",
        "label": "State",
        "options": [{"id": "ka", "label": "Karnataka"}, {"id": "mh", "label": "MH"}],
    }
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "state"}])
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    monday_in_ka = [(date(2026, 12, 14), "ka")]
    engine = Engine(FRIDAY, region="mh")
    run(Db(monday_in_ka), engine, FRIDAY)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 15, 17, 0))  # Maharashtra: as is
    engine = Engine(FRIDAY, region="ka")
    run(Db(monday_in_ka), engine, FRIDAY)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 16, 17, 0))  # Karnataka: Wednesday


def test_with_the_worker_down_nothing_fires_early_and_it_catches_up() -> None:
    """The timers stay dormant while no pass runs; the first pass after the due time sets past
    due dates, which the engine's job executor runs at once."""
    db, engine = Db(), Engine(FRIDAY)
    later = ist(2026, 12, 20, 9, 0)  # the worker is back days after every deadline
    for job in engine.jobs.values():  # still dormant: nothing fires on Monday or Tuesday
        assert job["dueDate"] > stamp(later + timedelta(days=3000))
    assert run(db, engine, later) == Counter(timer_adjusted=2, due_adjusted=1)
    assert engine.jobs["j_esc"]["dueDate"] < stamp(later)
    assert engine.jobs["j_breach"]["dueDate"] < stamp(later)


def test_an_engine_failure_is_retried_next_pass() -> None:
    db, engine = Db(), Engine(FRIDAY)
    engine.fail = 1
    first = run(db, engine, FRIDAY)
    assert first["adjust_failed"] == 1 and first["timer_adjusted"] == 1
    assert run(db, engine, FRIDAY) == Counter(timer_adjusted=1)


def test_a_busy_case_holds_up_no_other_and_no_lock_is_taken_for_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 858: somebody is handing on a step of the first case."""
    db, engine, free = Db(), Engine(FRIDAY), reassign.moving
    engine.tasks["t2"] = engine.tasks["t1"] | {"id": "t2", "processInstanceId": "p2"}
    asked, busy = list[tuple[str, float]](), {"p1"}

    def moving(ctx: Any, case: Any, up_to: float) -> Any:
        asked.append((case, up_to))
        if case in busy:
            raise reassign.Busy
        return free(ctx, case)

    monkeypatch.setattr(reassign, "moving", moving)
    dormant, due = engine.tasks["t1"]["due"], stamp(ist(2026, 12, 15, 17, 0))
    assert run(db, engine, FRIDAY) == Counter(timer_adjusted=2, due_adjusted=1, busy=1)
    assert [engine.tasks[t]["due"] for t in ("t1", "t2")] == [dormant, due]
    busy.clear()
    assert run(db, engine, FRIDAY) == Counter(due_adjusted=1)
    assert engine.tasks["t1"]["due"] == due
    assert asked == [("p1", 0), ("p2", 0), ("p1", 0)]  # it never waits
    ctx: Any = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))
    for again in (wd.follow_dates, wd.adjust, wd.follow_holidays):
        assert asyncio.run(again(ctx)) == Counter()
    db.holidays = [(date(2027, 1, 26), None)]  # it changes neither
    asyncio.run(wd.follow_holidays(ctx, FRIDAY))
    assert len(asked) == 3


def test_nothing_dormant_reads_no_holidays() -> None:
    engine = Engine(FRIDAY)
    engine.jobs.clear()
    engine.tasks.clear()
    assert run(Db(), engine, FRIDAY) == Counter()


def test_a_job_of_another_release_is_left_alone() -> None:
    engine = Engine(FRIDAY)
    for j in engine.jobs.values():
        j["processDefinitionId"] = "elsewhere"
    engine.tasks.clear()
    assert run(Db(), engine, FRIDAY) == Counter()


def test_a_date_worked_out_after_a_restore_leaves_the_time_away_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 555: the case was archived before its dates were worked out, for a week."""
    back = FRIDAY + timedelta(days=7)

    async def still(*_: Any) -> dict[str, list[pauses.Pause]]:
        return {i: [pauses.Pause(FRIDAY, back)] for i in ("p1", "pi", "pi1", "i1")}

    monkeypatch.setattr(pauses, "of_instances", still)
    engine = Engine(FRIDAY)
    run(Db(), engine, back)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 22, 17, 0))


# ── issue 514: from the due date, and dates that move ──


def from_due(count: str, due: Any = "P2D") -> dict[str, Any]:
    """WORKFLOW at v7: `check` escalates 1 day after due; `on_breach` 3 days from its opening."""
    wf = upgrade(copy.deepcopy(WORKFLOW))
    wf["fields"]["inspection_date"] = {"type": "date", "label": "Inspection"}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "inspection_date"}])
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"] = {
        "due": due,
        "count": count,
        "escalate": [{"after": "P1D", "to": "next_level"}],
        "on_breach": {"after": "P3D", "from": "created", "do": "close_case"},
    }
    return wf


def test_working_day_escalations_count_from_the_due(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(releases, "release_for_task", release_of(from_due("working")))
    engine = Engine(FRIDAY)
    run(Db(), engine, FRIDAY)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 15, 17, 0))  # Friday + 2: Tuesday
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 16, 17, 0))  # + 1: Wednesday
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 16, 17, 0))  # Friday + 3


class Dated(Engine):
    """`check` is due on `inspection_date`; a recalculated working-day timer is dormant again."""

    def __init__(self, created: datetime, day: str | None) -> None:
        super().__init__(created)
        self.day, self.recalculated = day, []
        self.tasks["t1"]["due"] = day and f"{day}T18:29:00.000+0000"  # 23:59 in India

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        after = query.get("dueAfter", "")
        return [t for t in self.tasks.values() if (t["due"] or "") >= after]

    async def variable(self, instance: str, name: str) -> Any:
        assert name == "inspection_date"
        return self.day

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        if "activityId" not in query:
            return await super().all_jobs(query)
        assert query["processInstanceId"] == "p1" and query["timers"] == "true"
        of = {k for k, d in self.definitions.items() if d["activityId"] == query["activityId"]}
        return [j for j in self.jobs.values() if j["jobDefinitionId"] in of]

    async def recalculate_due(self, job_id: str, *, from_creation: bool = False) -> None:
        assert from_creation  # else a timer counted from the opening would start over
        if self.fail:
            self.fail -= 1
            raise RuntimeError("engine down")
        self.recalculated.append(job_id)
        self.jobs[job_id]["dueDate"] = stamp(FRIDAY + timedelta(days=3650))

    async def set_task_due(self, task_id: str, at: datetime | None) -> None:
        self.tasks[task_id]["due"] = at and stamp(at)


def follow(engine: Dated) -> Counter[str]:
    ctx = SimpleNamespace(db=Db(), operaton=engine, client=SimpleNamespace(slug="p"))
    return asyncio.run(wd.follow_dates(ctx))


def dated(monkeypatch: pytest.MonkeyPatch, day: str | None) -> Dated:
    wf = from_due("working", {"field": "inspection_date"})
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    return Dated(FRIDAY, day)


def test_moving_the_date_a_week_moves_the_due_and_its_timers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = dated(monkeypatch, "2026-12-17")  # a Thursday
    run(Db(), engine, FRIDAY)
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 18, 23, 59))
    breach = engine.jobs["j_breach"]["dueDate"]
    assert follow(engine) == Counter()  # nothing moved: nothing touched
    engine.day = "2026-12-24"
    assert follow(engine) == Counter(date_followed=1)
    assert sorted(engine.recalculated) == ["j_breach", "j_esc"]
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 24, 23, 59))
    run(Db(), engine, FRIDAY)
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 25, 23, 59))
    assert engine.jobs["j_breach"]["dueDate"] == breach  # counted from the opening: as it was
    assert follow(engine) == Counter()


def test_a_date_written_down_that_the_engine_never_got_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 858: a holiday's pass recorded the corrected date before this one had set it."""
    engine, db = dated(monkeypatch, "2026-12-17"), Db()
    ctx: Any = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))
    assert asyncio.run(wd.follow_dates(ctx)) == Counter()
    engine.day = "2026-12-24"
    db.rows["t1", "due"].due_at = ist(2026, 12, 24, 23, 59)
    assert asyncio.run(wd.follow_dates(ctx)) == Counter(date_followed=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 24, 23, 59))
    assert asyncio.run(wd.follow_dates(ctx)) == Counter()


def test_the_pass_moves_a_date_on_a_sunday_to_monday(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = dated(monkeypatch, "2026-12-20")
    assert follow(engine) == Counter(date_followed=1)
    run(Db(), engine, FRIDAY)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 21, 23, 59))
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 22, 23, 59))
    assert follow(engine) == Counter()  # settled


def test_a_release_from_before_day_ends_has_its_timers_moved_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its expressions read midnight UTC: recalculating would fire them before the due date."""
    wf = from_due("calendar", {"field": "inspection_date"})
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    engine = Dated(FRIDAY, "2026-12-17")
    engine.tasks["t1"]["due"] = "2026-12-17T00:00:00.000+0000"
    old = "${empty d ? 'P3650D' : dateTime().parse(d).plusSeconds(86400).toDate()}"
    engine.definitions[engine.jobs["j_esc"]["jobDefinitionId"]]["jobConfiguration"] = f"DATE: {old}"
    assert follow(engine) == Counter(date_followed=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 23, 59))
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 18, 23, 59))
    assert "j_esc" not in engine.recalculated


def test_a_date_that_could_not_be_followed_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = dated(monkeypatch, "2026-12-17")
    engine.day, engine.fail = "2026-12-24", 1
    assert follow(engine) == Counter(date_failed=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 23, 59))  # moved last, so retried
    assert follow(engine) == Counter(date_followed=1)


def test_a_step_with_no_date_yet_stays_dormant(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = dated(monkeypatch, None)
    assert follow(engine) == Counter()
    assert run(Db(), engine, FRIDAY) == Counter(timer_adjusted=1)  # the one from its opening
    assert engine.jobs["j_esc"]["dueDate"] > stamp(FRIDAY + timedelta(days=3000))
    engine.day = "2026-12-17"  # filled in later
    assert follow(engine) == Counter(date_followed=1)


# ── issue 521: a hold that paused the clock ──


def on_hold(monkeypatch: pytest.MonkeyPatch, *spans: tuple[datetime, datetime | None]) -> None:
    async def still(*_: Any) -> dict[str, list[pauses.Pause]]:
        return {"p1": [pauses.Pause(*s) for s in spans]}

    monkeypatch.setattr(pauses, "of_instances", still)


def test_working_time_and_forward_keep_the_time_left() -> None:
    fri, mon = ist(2026, 12, 11, 17, 0), ist(2026, 12, 14, 17, 0)
    assert workdays.working_time(fri, mon, cal()) == timedelta(
        days=1
    )  # 7 h of Friday, 17 h of Monday
    assert workdays.working_time(ist(2026, 12, 12), ist(2026, 12, 14), cal()) == timedelta()
    assert workdays.forward(mon, timedelta(days=1), cal()) == ist(2026, 12, 15, 17, 0)
    assert workdays.forward(mon, timedelta(), cal()) == mon


def test_working_day_deadlines_move_by_the_working_time_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opened on Friday 17:00, held from Monday 17:00 to Thursday 17:00 (3 working days): the due
    Tuesday 17:00 had one working day left, so it is Friday 17:00."""
    held = (ist(2026, 12, 14, 17, 0), ist(2026, 12, 17, 17, 0))
    engine = Engine(FRIDAY)
    on_hold(monkeypatch, held)
    assert run(Db(), engine, held[1]) == Counter(timer_adjusted=2, due_adjusted=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 18, 17, 0))
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 21, 17, 0))  # one more


def test_two_holds_add_up_and_one_before_the_step_opened_doesnt_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = (ist(2026, 12, 1), ist(2026, 12, 9))
    one = (ist(2026, 12, 14, 9, 0), ist(2026, 12, 15, 9, 0))
    two = (ist(2026, 12, 15, 12, 0), ist(2026, 12, 16, 12, 0))
    engine = Engine(FRIDAY)
    on_hold(monkeypatch, before, one, two)
    run(Db(), engine, two[1])
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 17, 0))  # Tuesday + 2


def test_a_case_whose_resume_isnt_recorded_yet_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Engine(FRIDAY)
    db = Db()
    on_hold(monkeypatch, (FRIDAY, None))
    assert run(db, engine, FRIDAY) == Counter() and db.adjusted == {}


def test_a_real_date_stays_after_an_archive_and_the_rest_moves_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 555 with 514: a week away moves what counts from the opening, not from the date."""
    engine = dated(monkeypatch, "2026-12-24")
    on_hold(monkeypatch, (FRIDAY, FRIDAY + timedelta(days=7)))
    run(Db(), engine, FRIDAY + timedelta(days=7))
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 25, 23, 59))
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 23, 17, 0))  # was the 16th


def test_a_case_that_is_away_waits_for_its_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    on_hold(monkeypatch, (FRIDAY, None))
    engine = Engine(FRIDAY)
    assert run(Db(), engine, FRIDAY + timedelta(days=1)) == Counter()


def test_following_a_date_leaves_a_timer_a_restore_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = dated(monkeypatch, "2026-12-17")
    engine.definitions["d_br"]["jobConfiguration"] = "DURATION: P3D"  # counted from its opening
    engine.day = "2026-12-24"
    assert follow(engine) == Counter(date_followed=1)
    assert engine.recalculated == ["j_esc"]


def test_each_approval_step_has_its_own_deadline() -> None:
    """Issue 519: its reminders, timers and escalations; at the top `next_level` is
    `top_level_to`, here the worker's own to do, so the engine times nothing for it."""
    raw = upgrade(copy.deepcopy(WORKFLOW))
    task = raw["flows"][0]["stages"][0]["tasks"][1]
    up = {"after": "P1D", "to": "next_level", "top_level_to": "holders_manager"}
    level = {"department": "bd", "level": 1}
    task["approval"] = {
        "chain": [
            {"approver": level},
            {"approver": level | {"level": 2}, "sla": {"due": "P5D", "escalate": [up]}},
            {"approver": level, "sla": {}},
        ],
        "sla": {"due": "P1D", "count": "working", "escalate": [up]},
    }
    found = deadlines.plan(WorkflowV1.model_validate(raw))
    first, top, none = step_ids("plain", task["approval"]["chain"])
    assert [found.slas[k].due for k in (first, top, none)] == ["P1D", "P5D", None]
    assert [found.slas[k].count for k in (first, top)] == ["working", "calendar"]
    assert found.slas[first].escalate[0].to == "next_level"
    assert found.slas[top].escalate[0].by_worker
    assert [k for k in found.timers if k.startswith("plain__appr")] == [f"{first}_esc0"]

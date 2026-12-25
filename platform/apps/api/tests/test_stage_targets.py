"""Issue 520: when an open stage is overdue, its target counted as a step's deadline is."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from zm_api import cases, preview, preview_mock, sandbox, workdays
from zm_api.pauses import Pause
from zm_schema.models import Calendar

from .test_publish_unit import matrix_retail

FRIDAY = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
CAL = workdays.WorkCalendar.of(Calendar(weekly_off=["sat", "sun"]))
WORKING = {"key": "a", "sla_days": 2, "sla_count": "working"}


def test_a_target_counts_working_days_or_every_day() -> None:
    def due(stage: dict[str, Any], *still: Pause, now: datetime = FRIDAY) -> datetime | None:
        return workdays.stage_due(FRIDAY, stage, CAL, still, now)

    assert due({"key": "a", "sla_days": 2}) == FRIDAY + 2 * DAY
    assert due(WORKING) == FRIDAY + 4 * DAY  # Tuesday
    assert due({"key": "a"}) is None
    # held from Saturday to Tuesday, 17:30 in India: Monday and 17.5 hours of its working time
    held = Pause(FRIDAY + DAY, FRIDAY + 4 * DAY)
    assert due(WORKING, held, now=FRIDAY + 6 * DAY) == FRIDAY + 5 * DAY + timedelta(hours=17.5)
    assert due({"key": "a", "sla_days": 2}, held, now=FRIDAY + 6 * DAY) == FRIDAY + 5 * DAY
    never = workdays.WorkCalendar(holidays=frozenset(FRIDAY.date() + n * DAY for n in range(400)))
    assert workdays.stage_due(FRIDAY, WORKING, never, (), FRIDAY) is None


class Holidays:
    """A connection that has only holidays."""

    async def execute(self, statement: Any, *_: Any) -> Any:
        assert "app.holidays" in str(statement)
        return [(date(2026, 12, 14), "ka")]


@pytest.mark.parametrize(("region", "days"), [("ka", 5), ("mh", 4), (None, 4)])
def test_a_case_skips_its_own_regions_holidays(region: str | None, days: int) -> None:
    workflow = {
        "org": {"calendar": {"weekly_off": ["sat", "sun"], "region_field": "where"}},
        "flows": [{"key": "f", "stages": [WORKING, {"key": "b"}]}],
    }
    targets = asyncio.run(cases.Targets.read(Holidays(), workflow))  # type: ignore[arg-type]
    assert targets.region == "where"
    stages = [
        cases.Stage("a", "A", "ops", "open", started_at=FRIDAY),
        cases.Stage("a", "A", "ops", "done", started_at=FRIDAY, ended_at=FRIDAY + DAY),
        cases.Stage("b", "B", "ops", "open", started_at=FRIDAY),
        cases.Stage("gone", "Gone", "ops", "open", started_at=FRIDAY),
    ]
    found = targets.on(stages, "f", [], {"where": region})
    assert [s.due_at for s in found] == [FRIDAY + days * DAY, None, None, None]


def test_holidays_are_read_only_for_a_target_in_working_days() -> None:
    workflow = {"flows": [{"key": "f", "stages": [{"key": "a", "sla_days": 2}]}]}
    assert asyncio.run(cases.Targets.read(None, workflow)).region is None  # type: ignore[arg-type]


def test_a_preview_and_the_words_know_working_days() -> None:
    draft = matrix_retail()
    for stage in draft["flows"][0]["stages"]:
        stage |= {"sla_days": 6, "sla_count": "working"}
    release = preview.build("pilot-local", draft)
    data = preview_mock.dataset("pilot-local", release.workflow, 0, date(2026, 12, 11), 200)
    open_ = [c for c in data.cases if c.status == "open"]
    late = [c for c in open_ if any(s.due_at and s.due_at < data.now for s in c.stages)]
    assert 0.05 <= len(late) / len(open_) <= 0.25
    assert "due in 6 working days" in sandbox.explain(release.workflow, "store_launch")

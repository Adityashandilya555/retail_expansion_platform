"""KPIs (S3-41): values, previous, series and the per-stage breakdown on seeded fact rows
(`wh_v2_stages` and `wh_v1_cases` rows, as the client's database answers them), `GET /app/kpis`
with `visible_to`, the 5-minute cache and the preview's made-up history, and the default pack."""

import copy
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from zm_api import cases, kpis, kpis_routes, preview, preview_mock, scope, tasks, ui
from zm_api.context import Preview
from zm_api.kpis import CaseSpan, Facts, Run
from zm_api.pauses import Pause
from zm_api.templates import load_templates
from zm_schema import migrate

from .conftest import bearer, token
from .test_preview import LEGAL_L1, preview_token
from .test_preview import api as preview_api  # noqa: F401
from .test_preview import state as preview_state  # noqa: F401
from .test_ui import api, matrix_retail, release, vault  # noqa: F401

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
DAY = timedelta(days=1)


def at(y: int, m: int, d: int) -> datetime:
    return datetime(y, m, d, 9, tzinfo=UTC)


def kpi(key: str, workflow: dict[str, Any] | None = None) -> dict[str, Any]:
    return next(k for k in (workflow or matrix_retail())["kpis"] if k["key"] == key)


def run(
    case: str,
    stage: str,
    start: datetime,
    end: datetime | None,
    state: str | None = "completed",
    flow: str = "store_launch",
) -> Run:
    return Run(case, flow, stage, start, end, state)


# 6 sites through launch in this year's 12 months, 2 in the 12 before (the issue's criterion), a
# launch run twice (counted once, at its first), a rejected one and one still running
LAUNCHED = {
    "a": at(2026, 1, 15),
    "b": at(2026, 3, 10),
    "c": at(2026, 3, 20),
    "d": at(2026, 7, 1),
    "e": at(2026, 11, 30),
    "f": at(2026, 12, 5),
    "old1": at(2025, 2, 1),
    "old2": at(2025, 12, 1),  # before 7 December: in the same part of last year
}
LOI_DAYS = {"a": 30, "b": 40, "c": 50, "d": 60, "e": 70, "f": 80, "old1": 10, "old2": 20}


def facts() -> Facts:
    runs = []
    cases = []
    for case, done in LAUNCHED.items():
        loi = done - timedelta(days=LOI_DAYS[case])
        runs.append(run(case, "bd_loi", loi, loi + timedelta(days=4)))
        runs.append(run(case, "launch", done - timedelta(days=2), done))
        cases.append(CaseSpan(case, "store_launch", loi - timedelta(days=1), done))
    runs.append(run("b", "launch", at(2026, 7, 30), at(2026, 8, 1)))  # moved back, launched again
    runs += [
        run("g", "bd_loi", at(2026, 5, 1), at(2026, 5, 2)),
        run("g", "launch", at(2026, 6, 1), at(2026, 6, 3), "rejected"),
        run("h", "bd_loi", at(2026, 10, 1), None, None),  # open since Oct 1: 7 days late by now
        run("i", "bd_loi", at(2026, 12, 6), None, None),  # open, inside its SLA
        run("j", "bd_loi", at(2026, 11, 1), at(2026, 11, 2), "skipped"),
        run("vendor", "bd_loi", at(2026, 4, 1), at(2026, 4, 2), flow="vendor_onboarding"),
    ]
    cases += [
        CaseSpan("g", "store_launch", at(2026, 5, 1), None),
        CaseSpan("h", "store_launch", at(2026, 10, 1), None),
        CaseSpan("i", "store_launch", at(2026, 12, 6), None),
        CaseSpan("j", "store_launch", at(2026, 11, 1), None),
        CaseSpan("vendor", "vendor_onboarding", at(2026, 4, 1), None),
    ]
    return Facts(cases, runs)


def compute(*keys: str, workflow: dict[str, Any] | None = None, **change: Any) -> kpis.Value:
    wf = workflow or matrix_retail()
    [found] = kpis.compute(wf, [{**kpi(k, wf), **change} for k in keys], facts(), NOW)
    return found


# --- the issue's criterion: value, previous and 12 monthly points by hand ------------------------


def test_sites_launched_is_6_against_2_with_12_monthly_points_counted_by_hand() -> None:
    out = compute("sites_launched")
    assert (out.value, out.previous, out.unit) == (6, 2, "count")
    by_hand = [1, 0, 2, 0, 0, 0, 1, 0, 0, 0, 1, 1]  # Jan .. Dec 2026; b's second launch not again
    assert [p.period for p in out.series] == [date(2026, m, 1) for m in range(1, 13)]
    assert [p.value for p in out.series] == by_hand


def test_a_kpi_without_compare_or_per_has_no_previous_and_no_series() -> None:
    out = compute("sites_launched", compare=None, per=None)
    assert (out.value, out.previous, out.series) == (6, None, [])


def test_weekly_points_cover_the_range_and_empty_weeks_are_0() -> None:
    [out] = kpis.compute(
        matrix_retail(), [{**kpi("sites_launched"), "per": "week"}], facts(), NOW, "4w"
    )
    # this week (from Monday 7 Dec) and the 3 before: e's launch on Mon 30 Nov, f's Sat 5 Dec
    assert [(p.period, p.value) for p in out.series] == [
        (date(2026, 11, 16), 0),
        (date(2026, 11, 23), 0),
        (date(2026, 11, 30), 2),
        (date(2026, 12, 7), 0),
    ]
    assert (out.value, out.previous) == (2, 0)


def test_loi_to_launch_is_the_median_or_mean_days_per_site_launched() -> None:
    out = compute("loi_to_launch")
    # the six of this year: 30..80 days LOI start to launch end; median of six = (50 + 60) / 2
    assert (out.value, out.previous, out.unit) == (55, 15, "days")
    assert compute("loi_to_launch", stat="mean").value == 55
    march = next(p for p in out.series if p.period == date(2026, 3, 1))
    assert march.value == 45  # b (40) and c (50)
    assert next(p for p in out.series if p.period == date(2026, 2, 1)).value == 0


def test_open_sites_now_and_at_the_end_of_each_month() -> None:
    out = compute("open_sites")
    assert out.value == 4  # g, h, i, j; the vendor case is another flow's
    assert out.previous == 0  # at 12:00 on 7 Dec 2025, as far into its month: a began on the 15th
    assert (
        next(p for p in out.series if p.period == date(2026, 10, 1)).value == 4
    )  # g, h, and e and f (their LOI began in September)


def test_open_with_a_status_counts_the_cases_that_had_it_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 465: the main status or a department's, now and at the end of each month."""
    given = {
        ("g", None): [(at(2026, 9, 1), "drawings"), (at(2026, 11, 5), "token")],
        ("h", None): [(at(2026, 11, 5), "drawings")],
        ("i", "design"): [(at(2026, 12, 6), "concept"), (at(2026, 12, 7), "drawings")],
        ("a", None): [(at(2026, 1, 2), "drawings")],  # it ended
    }
    dated = replace(facts(), statuses=given)
    monkeypatch.setattr(sys.modules[__name__], "facts", lambda: dated)
    out = compute("open_sites", status="drawings")
    assert out.value == 1  # h
    ends = {p.period.month: p.value for p in out.series[-4:]}
    assert ends == {9: 1, 10: 1, 11: 1, 12: 1}  # g, g, h, h
    assert compute("open_sites", status="drawings", status_of="design").value == 1  # i
    assert compute("open_sites", status="concept", status_of="design").value == 0


def test_overdue_counts_cases_longer_in_an_open_stage_than_its_sla() -> None:
    wf = matrix_retail()
    for s in wf["flows"][0]["stages"]:
        if s["key"] == "bd_loi":
            s["sla_days"] = 30
    out = compute("overdue_sites", workflow=wf)
    assert (out.value, out.previous) == (1, 0)  # h: open in bd_loi since Oct 1
    assert compute("overdue_sites").value == 0  # no stage has an SLA in the template


def test_a_target_in_working_days_skips_the_days_off_and_the_holidays_of_the_cases_region() -> None:
    """Issue 520: one working day from a Saturday afternoon is Monday afternoon."""
    wf = matrix_retail()
    [stage] = [s for s in wf["flows"][0]["stages"] if s["key"] == "bd_loi"]
    stage["sla_days"] = 1
    began = at(2026, 12, 5)  # a Saturday, 14:30 in India
    one = Facts(
        [CaseSpan("k", "store_launch", began, None)], [run("k", "bd_loi", began, None, None)]
    )
    assert overdue(wf, one, began + 0.9 * DAY) == 0
    assert overdue(wf, one, began + 1.5 * DAY) == 1
    stage["sla_count"] = "working"
    assert overdue(wf, one, began + 1.5 * DAY) == 0
    assert overdue(wf, one, began + 2.5 * DAY) == 1
    monday_off = replace(one, days_off=[(date(2026, 12, 7), "ka")])
    assert overdue(wf, monday_off, began + 2.5 * DAY) == 1  # another region's holiday
    assert overdue(wf, replace(monday_off, regions={"k": "ka"}), began + 2.5 * DAY) == 0


def test_overdue_over_all_flows_counts_each_by_its_own_flows_target() -> None:
    """Greptile on #635: two flows with a stage of the same key count its days differently."""
    wf = matrix_retail()
    [flow] = [f for f in wf["flows"] if f["key"] == "store_launch"]
    [stage] = [s for s in flow["stages"] if s["key"] == "bd_loi"]
    stage["sla_days"] = 2
    other = copy.deepcopy(flow) | {"key": "other"}
    [theirs] = [s for s in other["stages"] if s["key"] == "bd_loi"]
    theirs["sla_count"] = "working"
    began = at(2026, 12, 5)  # a Saturday: two working days end on Tuesday
    found = Facts(
        [CaseSpan(f, f, began, None) for f in ("store_launch", "other")],
        [Run(f, f, "bd_loi", began, None, None) for f in ("store_launch", "other")],
    )
    every = {k: v for k, v in kpi("overdue_sites", wf).items() if k != "flow"}
    for flows in ([flow, other], [other, flow]):
        both = wf | {"flows": flows}
        [value] = kpis.compute(both, [every], found, began + 2.5 * DAY)
        assert value.cases == {"store_launch"}


def overdue(wf: dict[str, Any], found: Facts, now: datetime) -> float:
    return kpis.compute(wf, [kpi("overdue_sites", wf)], found, now)[0].value


def test_days_per_stage_and_overdue_leave_out_the_time_on_hold() -> None:
    """Issue 521: h, open in bd_loi since Oct 1, was on hold for 40 of its 67 days."""
    wf = matrix_retail()
    for s in wf["flows"][0]["stages"]:
        if s["key"] == "bd_loi":
            s["sla_days"] = 30
    paused = {
        "h": [Pause(at(2026, 10, 10), at(2026, 11, 19))],
        **{
            c: [Pause(at(2020, 1, 1), at(2020, 1, 2)), Pause(LAUNCHED[c] - DAY, LAUNCHED[c])]
            for c in "bcdef"
        },
    }
    keys = ("overdue_sites", "stage_days")
    late, days = kpis.compute(wf, [kpi(k, wf) for k in keys], replace(facts(), pauses=paused), NOW)
    assert late.value == 0
    by_stage = {s.stage: s.value for s in days.stages}
    assert (by_stage["bd_loi"], by_stage["launch"]) == (4, 1)  # held for the last day of launch


def test_a_site_on_hold_now_is_still_counted_open_and_an_archived_one_is_not() -> None:
    """h is on hold with no resume yet (no end), g was archived for a day."""
    away = {"g": [Pause(at(2026, 11, 1), at(2026, 11, 2))]}
    found = replace(facts(), pauses={"h": [Pause(at(2026, 11, 20), None)], **away}, away=away)
    keys = ("open_sites", "overdue_sites")
    now, late = kpis.compute(matrix_retail(), [kpi(k) for k in keys], found, NOW)
    before = compute("open_sites")
    assert (now.value, now.cases) == (before.value, before.cases)
    # nor does the hold take it out of the months behind it, as it did once it had an end
    held = replace(found, pauses={"h": [Pause(at(2026, 11, 20), at(2026, 12, 5))]}, away={})
    [again] = kpis.compute(matrix_retail(), [kpi("open_sites")], held, NOW)
    assert [p.value for p in again.series] == [p.value for p in before.series]
    archived = replace(facts(), away={"h": [Pause(at(2026, 11, 20), at(2026, 12, 5))]})
    [gone] = kpis.compute(matrix_retail(), [kpi("open_sites")], archived, NOW)
    assert gone.series[-2].value == before.series[-2].value - 1  # type: ignore[operator]


def test_a_figure_says_what_it_measures_and_over_which_cases() -> None:
    out = compute("sites_launched")
    said = "Sites that finished Launch validation in the last 12 months"
    assert (out.definition, out.counted, out.planned) == (f"{said}.", 6, None)
    days = compute("loi_to_launch")
    assert days.definition == (
        "Median days from BD - LOI starting to Launch validation ending, over the sites that"
        " finished Launch validation in the last 12 months."
    )
    # the sites it was measured over, for a list of them; none to measure is not "0 days"
    assert (days.cases, days.counted) == (frozenset("abcdef"), 6)
    [none] = kpis.compute(matrix_retail(), [kpi("loi_to_launch")], Facts([], []), NOW)
    assert (none.value, none.counted, none.cases) == (0, 0, frozenset())


def test_a_count_against_plan_counts_the_dates_due_by_now_in_its_period() -> None:
    planned = {
        "a": "2026-12-01",
        "f": "2026-12-05",
        "h": "2026-12-07",  # today, still open: due
        "i": "2026-12-20",  # later this month: not yet
        "g": "2026-11-30",  # last month
    }
    values = {(c, "launch_date"): [(at(2026, 1, 1), d)] for c, d in planned.items()}
    values["f", "launch_date"].append((at(2026, 12, 4), "2027-01-10"))  # moved out since
    wf = matrix_retail()
    k = {**kpi("sites_launched", wf), "plan": "launch_date", "range": "1m"}
    assert "launch_date" in kpis.reads([k])
    [out] = kpis.compute(wf, [k], replace(facts(), values=values), NOW)
    assert (out.value, out.planned) == (1, 2)  # f launched; a and h were due
    assert out.definition.endswith("fell in the same time.")


def test_a_figure_says_what_it_is_narrowed_by_in_the_labels_people_know() -> None:
    wf = matrix_retail()
    [flow] = wf["flows"]
    flow["statuses"] = [{"key": "signed", "label": "LOI signed"}]
    step = flow["stages"][0]["tasks"][0]
    step["outcomes"] = [
        {"id": "no", "label": "No", "reject_reasons": [{"id": "r1", "label": "Rent"}]}
    ]
    legal = next(d["name"] for d in wf["org"]["departments"] if d["key"] == "legal")
    said = [
        kpis.definition(wf, {"key": "k", "label": "K", **k})
        for k in (
            {"type": "open", "status": "signed"},
            {"type": "open", "status": "signed", "status_of": "legal"},
            {"type": "rejected", "status": "signed", "reason": "r1"},
        )
    ]
    assert said == [
        "Sites open now, only where the status is LOI signed.",
        f"Sites open now, only where {legal}'s status is LOI signed.",
        "Sites rejected in the last 12 months and not reopened, only where the status is LOI signed"
        " and the reason is Rent.",
    ]


def test_closed_withdrawn_and_in_cleanup_are_figures_of_their_own() -> None:
    """Issue 709: k closed and l withdrawn, both cleaned up; m rejected last month and n withdrawn
    this one, their clean-up open. A `closed` figure from before counts withdrawn sites too."""
    began, this, last = at(2026, 10, 1), at(2026, 12, 2), at(2026, 11, 20)

    def end(case: str, day: datetime, how: str, cleaned: datetime | None) -> CaseSpan:
        return CaseSpan(case, "store_launch", began, day, end_state=how, cleaned_at=cleaned)

    found = Facts(
        [
            CaseSpan("j", "store_launch", began, None),
            end("k", this, "closed", at(2026, 12, 4)),
            end("l", this, "withdrawn", this),
            end("m", last, "rejected", None),
            end("n", this, "withdrawn", None),
        ],
        [],
    )
    wf = matrix_retail()

    def figure(kind: str, **more: Any) -> tuple[set[str], list[float | None], str]:
        k = {"key": "k", "label": "K", "type": kind, "per": "month", **more}
        [out] = kpis.compute(wf, [k], found, NOW)
        return set(out.cases or ()), [p.value for p in out.series][-2:], out.definition

    when = "in the last 12 months"
    assert figure("closed", with_withdrawn=False) == (
        {"k"},
        [0, 1],
        f"Sites closed {when} and not reopened.",
    )
    assert figure("closed") == (
        {"k", "l", "n"},
        [0, 3],
        f"Sites closed or withdrawn {when} and not reopened.",
    )
    assert figure("withdrawn") == ({"l", "n"}, [0, 2], f"Sites withdrawn {when}.")
    assert figure("in_cleanup") == (
        {"m", "n"},
        [1, 2],
        "Sites rejected, closed or withdrawn whose clean-up is still open.",
    )
    assert figure("rejected")[:2] == ({"m"}, [1, 0])
    assert figure("open")[:2] == ({"j"}, [4, 1])


def test_stage_duration_overall_and_per_stage_in_flow_order() -> None:
    out = compute("stage_days")
    assert out.unit == "days"
    by_stage = {s.stage: s.value for s in out.stages}
    assert [s.stage for s in out.stages][:2] == ["bd_qualification", "bd_loi"]
    assert (
        by_stage["bd_loi"] == 4
    )  # b to f took 4 days, g 1 (a ended in 2025; h, i open; j skipped)
    assert by_stage["launch"] == 2  # the rejected run took 2 days too
    assert by_stage["legal"] == 0  # no run: 0


def test_a_count_from_before_s3_41_naming_only_from_counts_that_stage() -> None:
    wf = matrix_retail()
    [out] = kpis.compute(
        wf, [{"key": "k", "label": "K", "type": "count", "from": "launch"}], facts(), NOW
    )
    assert out.value == 6


@pytest.mark.parametrize("bad", ["0m", "12", "12d", "100m", "m", "-1m"])
def test_a_range_is_1_to_99_months_or_weeks(bad: str) -> None:
    with pytest.raises(ValueError, match="range"):
        kpis.parse_range(bad)


def midnight(y: int, m: int, d: int, tz: tzinfo = UTC) -> datetime:
    return datetime(y, m, d, tzinfo=tz)


def test_the_window_is_the_current_month_and_the_ones_before() -> None:
    # the previous period ends as far into its last month as now is into this one
    assert kpis.window(NOW, 12, "m") == kpis.Window(
        midnight(2026, 1, 1), midnight(2025, 1, 1), midnight(2025, 12, 7) + timedelta(hours=12)
    )
    assert kpis.window(NOW, 1, "w") == kpis.Window(
        midnight(2026, 12, 7), midnight(2026, 11, 30), midnight(2026, 11, 30) + timedelta(hours=12)
    )


def test_a_partial_month_is_compared_with_the_same_part_of_a_month() -> None:
    """One launch a day: this month so far against the same days of last month, not all of it."""
    days = [NOW - timedelta(days=d, hours=1) for d in range(90)]
    steady = Facts(
        [CaseSpan(f"s{i}", "store_launch", t - timedelta(days=1), t) for i, t in enumerate(days)],
        [run(f"s{i}", "launch", t - timedelta(hours=1), t) for i, t in enumerate(days)],
    )
    [out] = kpis.compute(matrix_retail(), [kpi("sites_launched")], steady, NOW, "1m")
    assert (out.value, out.previous) == (7, 7)  # 1 to 7 December 11:00, 1 to 7 November 11:00


def test_months_are_counted_in_the_readers_time_zone() -> None:
    """A launch at 02:00 IST on 1 December is 20:30 UTC on 30 November."""
    ist = ZoneInfo("Asia/Kolkata")
    late = datetime(2026, 12, 1, 2, tzinfo=ist)
    one = Facts([CaseSpan("x", "store_launch", late - timedelta(days=3), late)], [
        run("x", "launch", late - timedelta(days=1), late)
    ])  # fmt: skip
    month = {**kpi("sites_launched"), "compare": None}
    [utc] = kpis.compute(matrix_retail(), [month], one, NOW, "2m")
    [local] = kpis.compute(matrix_retail(), [month], one, NOW, "2m", ist)
    assert [(p.period.month, p.value) for p in utc.series] == [(11, 1), (12, 0)]
    assert [(p.period.month, p.value) for p in local.series] == [(11, 0), (12, 1)]


def test_stage_duration_leaves_out_a_subflow_uses_own_run() -> None:
    """A use's `call_<use>` spans its stages: it is no stage, so it neither skews the overall
    value nor shows as one."""
    wf = matrix_retail()
    inner = {**copy.deepcopy(wf["flows"][0]["stages"][0]), "key": "id_check", "after": []}
    wf["subflows"] = {"kyc": {"name": "KYC", "stages": [inner]}}
    wf["flows"][0]["stages"].append({"use": "kyc", "key": "kyc_step", "after": ["launch"]})
    t = at(2026, 6, 1)
    found = Facts(
        [CaseSpan("k", "store_launch", t - timedelta(days=40), None)],
        [
            run("k", "launch", t - timedelta(days=22), t - timedelta(days=20)),  # 2 days
            run("k", "kyc_step", t - timedelta(days=20), t),  # the use: 20 days
            run("k", "id_check", t - timedelta(days=20), t - timedelta(days=10)),  # 10 days
        ],
    )
    [out] = kpis.compute(wf, [{**kpi("stage_days"), "stat": "mean"}], found, NOW)
    assert out.value == 6  # (2 + 10) / 2, not (2 + 20 + 10) / 3
    by_stage = {s.stage: s.value for s in out.stages}
    assert (by_stage["launch"], by_stage["id_check"]) == (2, 10) and "kyc_step" not in by_stage


# --- issue 457: sums and averages of a field ------------------------------------------------------

LAKH = 100_000
TOKEN: dict[str, Any] = {
    "key": "token_outstanding",
    "label": "Token outstanding",
    "type": "sum",
    "field": "token",
    "flow": "store_launch",
}


def with_token(**kpi_: Any) -> dict[str, Any]:
    wf = matrix_retail()
    wf["fields"]["token"] = {"type": "currency", "label": "Token paid"}
    wf["flows"][0]["statuses"] = [
        {"key": "scouting", "label": "Scouting"},
        {"key": "signed", "label": "Signed"},
    ]
    wf["kpis"].append({**TOKEN, **kpi_})
    return wf


def tokens() -> Facts:
    """Open: g (1 L, BD), h (2 L, BD and Legal at once), i (3 L; 5 L until 6 Dec, Legal). a, done,
    had 9 L; j is open with none."""
    model = {"g": "btc_cafe", "h": "btc_cafe", "i": "kiosk"}
    cases = [
        replace(c, status=label and label.lower(), status_label=label)
        for c in facts().cases
        for label in [{"g": "Scouting", "h": "Signed", "i": "Signed"}.get(c.case)]
    ]
    runs = [
        *(r for r in facts().runs if r.case not in "ghij"),
        run("g", "bd_loi", at(2026, 5, 1), None, None),
        run("h", "bd_loi", at(2026, 10, 1), None, None),
        run("h", "legal", at(2026, 10, 2), None, None),
        run("i", "bd_loi", at(2026, 11, 1), at(2026, 12, 6)),
        run("i", "legal", at(2026, 12, 6), None, None),
    ]
    amounts = {("a", "token"): [(at(2026, 1, 1), 9 * LAKH)]}
    amounts |= {
        ("g", "token"): [(at(2026, 5, 2), 1 * LAKH)],
        ("h", "token"): [(at(2026, 10, 2), 2 * LAKH)],
        ("i", "token"): [(at(2026, 11, 2), 5 * LAKH), (at(2026, 12, 6), 3 * LAKH)],
    }
    cases = [replace(c, started_at=at(2026, 11, 1)) if c.case == "i" else c for c in cases]
    picked = {(c, "store_model"): [(at(2026, 5, 1), v)] for c, v in model.items()}
    return Facts(cases, runs, values=amounts | picked)


def token_kpi(**change: Any) -> kpis.Value:
    wf = with_token(**change)
    [found] = kpis.compute(wf, [kpi("token_outstanding", wf)], tokens(), NOW)
    return found


def test_token_outstanding_adds_up_the_open_sites() -> None:
    """The acceptance criterion: 1 L, 2 L and 3 L are 6 L; a site that is done isn't in it."""
    out = token_kpi()
    assert (out.value, out.unit, out.previous, out.groups) == (6 * LAKH, "currency", None, [])
    assert token_kpi(type="average").value == 2 * LAKH  # j, open without a token, isn't averaged


def test_a_sums_points_are_the_amounts_as_they_were() -> None:
    out = token_kpi(per="month", compare="previous_period")
    by_month = {p.period.month: p.value / LAKH for p in out.series}
    assert [by_month[m] for m in (5, 9, 10, 11, 12)] == [1, 1, 3, 8, 6]
    assert out.previous == 0  # a year ago: none


def test_an_average_of_nothing_is_null_and_a_sum_of_nothing_is_0() -> None:
    """Not 0: the tile would say ₹0, and the trend a fall that never happened."""
    out = token_kpi(type="average", per="month", compare="previous_period")
    by_month = {p.period.month: p.value for p in out.series}
    assert [by_month[m] for m in (1, 4, 5)] == [None, None, 1 * LAKH]
    assert out.previous is None
    wf = with_token(type="average", per="month", by="status")
    empty = replace(tokens(), values={})
    [none] = kpis.compute(wf, [kpi("token_outstanding", wf)], empty, NOW)
    assert none.value is None and none.groups == []
    assert {p.value for p in none.series} == {None}
    [total] = kpis.compute(wf, [kpi("token_outstanding", wf) | {"type": "sum"}], empty, NOW)
    assert total.value == 0 and {p.value for p in total.series} == {0}


def test_a_sum_with_to_is_over_the_cases_that_reached_it_in_the_range() -> None:
    assert token_kpi(to="launch").value == 9 * LAKH
    assert token_kpi(to="launch", type="average").value == 9 * LAKH


@pytest.mark.parametrize(
    ("by", "groups"),
    [
        ("department", [("Legal", 5), ("Business development", 3)]),  # h is in both
        ("status", [("Signed", 5), ("Scouting", 1)]),
        ({"field": "store_model"}, [("BTC Cafe", 3), ("Kiosk", 3)]),
    ],
)
def test_a_sum_is_split_by_department_status_or_a_select_field(by: Any, groups: Any) -> None:
    out = token_kpi(by=by)
    assert out.value == 6 * LAKH
    assert [(g.label, g.value / LAKH) for g in out.groups] == groups


def test_two_flows_with_the_same_keys_keep_their_own_departments_and_statuses() -> None:
    """A stage's and a status's key are its flow's own."""
    wf = with_token(flow=None)
    vendors = copy.deepcopy(wf["flows"][0]) | {"key": "vendors"}
    vendors["statuses"] = [{"key": "signed", "label": "Contract signed"}]
    for s in vendors["stages"]:
        s["department"] = "management"
    wf["flows"].append(vendors)
    found = tokens()
    found = replace(
        found,
        cases=[
            replace(c, flow="vendors", status_label="Contract signed") if c.case == "i" else c
            for c in found.cases
        ],
        runs=[replace(r, flow="vendors") if r.case == "i" else r for r in found.runs],
    )

    def groups(by: str) -> dict[str, float]:
        [out] = kpis.compute(wf, [kpi("token_outstanding", wf) | {"by": by}], found, NOW)
        return {g.label: g.value / LAKH for g in out.groups}

    assert groups("department") == {"Business development": 3, "Legal": 2, "Management": 3}
    assert groups("status") == {"Scouting": 1, "Signed": 2, "Contract signed": 3}


def test_a_case_keeps_the_status_label_it_got_after_a_release_renames_or_drops_it() -> None:
    """Greptile on #632: grouped as the case list shows them, not by the live release's labels."""
    wf = with_token(by="status")
    wf["flows"][0]["statuses"] = [{"key": "signed", "label": "LOI signed"}]  # no "scouting" now
    found = tokens()
    renamed = [replace(c, status_label="LOI signed") if c.case == "i" else c for c in found.cases]
    [out] = kpis.compute(wf, [kpi("token_outstanding", wf)], replace(found, cases=renamed), NOW)
    assert [(g.label, g.value / LAKH) for g in out.groups] == [
        ("LOI signed", 3),
        ("Signed", 2),
        ("Scouting", 1),
    ]


def test_the_cases_of_no_group_come_last() -> None:
    found = tokens()
    values = {k: v for k, v in found.values.items() if k != ("i", "store_model")}
    wf = with_token(by={"field": "store_model"})
    [out] = kpis.compute(wf, [kpi("token_outstanding", wf)], replace(found, values=values), NOW)
    assert [(g.key is None, g.label, g.value / LAKH) for g in out.groups] == [
        (False, "BTC Cafe", 3),
        (True, "Not filled in", 3),
    ]


# --- issue 458: counts by status, by a field's value and by reason --------------------------------

REJECTED: dict[str, Any] = {
    "key": "dropped",
    "label": "Rejected for Legal",
    "type": "rejected",
    "reason": "legal",
    "flow": "store_launch",
    "range": "1m",
    "per": "month",
    "compare": "previous_period",
}


def ended() -> Facts:
    """`tokens()`, with k and l rejected for Legal this month, m for its cost; n rejected for Legal
    early last month and o late in it; p closed this month, with no reason."""

    def end(case: str, day: datetime, how: str, stage: str | None, *why: str) -> CaseSpan:
        began = at(2026, 10, 1)
        span = CaseSpan(case, "store_launch", began, day, end_state=how, ended_in=stage)
        return replace(span, reason=why[0], reason_label=why[1]) if why else span

    found = tokens()
    legal = ("legal", "Legal")
    cases = [
        end("k", at(2026, 12, 2), "rejected", "legal", *legal),
        end("l", at(2026, 12, 4), "rejected", "legal", *legal),
        end("m", at(2026, 12, 5), "rejected", "bd_loi", "cost", "Too expensive"),
        end("n", at(2026, 11, 3), "rejected", "legal", *legal),
        end("o", at(2026, 11, 28), "rejected", "legal", *legal),
        end("p", at(2026, 12, 3), "closed", None),
    ]
    model = {"k": "kiosk", "l": "btc_cafe", "m": "kiosk", "a": "kiosk", "f": "kiosk"}
    picked = {(c, "store_model"): [(at(2025, 10, 1), v)] for c, v in model.items()}
    return replace(found, cases=[*found.cases, *cases], values={**found.values, **picked})


def counted(**change: Any) -> kpis.Value:
    wf = with_token()
    next(s for s in wf["flows"][0]["stages"] if s["key"] == "bd_loi")["sla_days"] = 60
    kpi_ = {k: v for k, v in {**REJECTED, **change}.items() if v is not None}
    [found] = kpis.compute(wf, [kpi_], ended(), NOW)
    return found


def test_two_sites_rejected_for_legal_this_month_are_2_against_last_month() -> None:
    """The acceptance criterion, with the trend and the comparison the other KPIs have: last
    month up to the 7th had one, and the points go on over the year."""
    out = counted()
    assert (out.value, out.previous, out.unit) == (2, 1, "count")
    assert out.cases == {"k", "l"}
    assert len(out.series) == 12 and [p.value for p in out.series][-3:] == [0, 2, 2]


def test_a_range_of_its_own_wins_over_the_one_asked_for() -> None:
    assert counted(range=None).value == 4  # the 12 months asked for
    assert counted(range="2m").value == 4
    assert counted(type="open", reason=None).previous == 11  # on 7 November: e to m, o and p


@pytest.mark.parametrize(
    ("change", "value", "groups"),
    [
        ({"by": "reason"}, 3, [("Legal", 2), ("Too expensive", 1)]),
        ({"by": "department"}, 3, [("Legal", 2), ("Business development", 1)]),
        ({"type": "closed", "by": "reason"}, 1, [("No reason", 1)]),
        ({"type": "open", "by": "status"}, 4, [("Signed", 2), ("Scouting", 1), ("No status", 1)]),
        ({"type": "open", "where": {"field": "store_model", "value": "kiosk"}}, 1, []),
        ({"where": {"field": "store_model", "value": "kiosk"}}, 2, []),
        ({"type": "overdue", "where": {"field": "store_model", "value": "btc_cafe"}}, 2, []),
        (
            {"type": "count", "to": "launch", "range": None, "by": {"field": "store_model"}},
            6,
            [("Kiosk", 2), ("Not filled in", 4)],
        ),
        (
            {
                "type": "sum",
                "field": "token",
                "where": {"field": "store_model", "value": "btc_cafe"},
            },
            3 * LAKH,
            [],
        ),
    ],
)
def test_a_count_by_reason_status_department_or_a_fields_value(
    change: dict[str, Any], value: float, groups: list[tuple[str, float]]
) -> None:
    out = counted(reason=None, **change)
    assert out.value == value
    assert [(g.label, g.value) for g in out.groups] == groups


def test_reasons_are_split_by_label_as_an_id_is_one_decisions_own() -> None:
    """Two decisions' `other` with their own labels are two reasons; one label is one group,
    whatever its ids; a reason without a label shows its id."""
    why = {
        "k": ("other", "Other legal issue"),
        "l": ("other", "Other cost issue"),
        "m": ("cost", "Too expensive"),
        "n": ("price", "Too expensive"),
        "o": ("gone", None),
    }
    found = ended()
    cases = [
        replace(c, reason=why[c.case][0], reason_label=why[c.case][1]) if c.case in why else c
        for c in found.cases
    ]
    kpi_ = {**REJECTED, "by": "reason", "range": "2m"}
    del kpi_["reason"]
    [out] = kpis.compute(with_token(), [kpi_], replace(found, cases=cases), NOW)
    assert [(g.label, g.value) for g in out.groups] == [
        ("Too expensive", 2),
        ("Other cost issue", 1),
        ("Other legal issue", 1),
        ("gone", 1),
    ]
    assert len({g.key for g in out.groups}) == 4
    assert out.value == 5 and out.cases == set(why)


def test_a_deleted_case_counts_only_where_nothing_narrows_the_count() -> None:
    """What is kept of a deleted case is its flow, stage and time: no field's value."""
    gone = replace(ended(), deleted=[kpis.Counted("store_launch", "launch", at(2026, 12, 1), 1)])
    wf = with_token()
    launched = {"key": "x", "label": "X", "type": "count", "to": "launch"}
    kiosks = {**launched, "where": {"field": "store_model", "value": "kiosk"}}
    assert [v.value for v in kpis.compute(wf, [launched, kiosks], gone, NOW)] == [7, 2]


# --- GET /app/kpis -------------------------------------------------------------------------------


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch, vault: dict[str, Any]) -> list[int]:  # noqa: F811
    """The client's facts (`facts()`, case codes a to j), counting the loads; the user's scope by
    the release's rule, their own cases in `vault["own"]` (none by default). The clock stands at
    `NOW`, as the facts are of 2026: "this year" is another one since."""
    reads: list[int] = []
    monkeypatch.setattr(kpis_routes, "_now", lambda: NOW)
    vault["own"] = set()

    async def load(_conn: Any, fields: Any = (), decisions: bool = False, *_: Any) -> Facts:
        reads.append(1)
        found = replace(tokens(), cases=facts().cases, runs=facts().runs)
        return replace(found, values={k: v for k, v in found.values.items() if k[1] in fields})

    async def user_scope(_conn: Any, _uid: Any, levels: Any) -> tuple[Any, Any]:
        workflow = vault["release"].workflow
        return scope.scope_of(workflow, levels, admin=False), workflow

    async def viewer(_conn: Any, _uid: Any, levels: Any, open_codes: Any) -> scope.Viewer:
        sc, _ = await user_scope(None, None, levels)
        return scope.Viewer(sc, own=frozenset(vault["own"]) | frozenset(open_codes))

    async def no_tasks(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(kpis, "load_facts", load)
    monkeypatch.setattr(kpis, "_CACHE", type(kpis._CACHE)())
    monkeypatch.setattr(scope, "user_scope", user_scope)
    monkeypatch.setattr(scope, "viewer", viewer)
    monkeypatch.setattr(tasks, "list_tasks", no_tasks)
    return reads


def values(api: TestClient, query: str = "") -> dict[str, Any]:  # noqa: F811
    out = api.get(f"/app/kpis{query}", headers=bearer(token()))
    assert out.status_code == 200, out.text
    return {k["key"]: k["value"] for k in out.json()}


def test_a_release_with_another_region_field_reads_the_regions_again(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 520: the KPIs would else count the old regions' holidays until the cache ran out,
    while the case list counts the new ones'."""
    asked_: list[str | None] = []

    async def load(_conn: Any, _fields: Any, _decided: bool, region: str | None) -> Facts:
        asked_.append(region)
        return facts()

    monkeypatch.setattr(kpis, "load_facts", load)
    vault["levels"] = {"bd": 1}
    for region in (None, "zone", "zone", "city"):
        wf = matrix_retail()
        calendar = wf["org"].get("calendar") or {}
        wf["org"]["calendar"] = {k: v for k, v in calendar.items() if k != "region_field"}
        if region:
            wf["org"]["regions"] = [{"key": "south", "name": "South"}]
            south = [{"id": "south", "label": "South"}]
            wf["fields"][region] = {"type": "select", "label": "Region", "options": south}
            wf["org"]["calendar"]["region_field"] = region
        vault["release"] = release(workflow=wf)
        values(api)
    assert asked_ == [None, "zone", "city"]


def test_a_legal_user_doesnt_get_a_management_kpi(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    vault["levels"] = {"bd": 1}
    assert list(values(api)) == ["sites_launched", "loi_to_launch", "open_sites", "overdue_sites"]
    vault["levels"] = {"legal": 1}
    asked = api.get("/app/kpis?keys=stage_days,open_sites", headers=bearer(token())).json()
    assert [k["key"] for k in asked] == ["open_sites"]  # stage_days is management's

    vault["levels"] = {"management": 1}
    asked = api.get("/app/kpis?keys=stage_days,nope", headers=bearer(token())).json()
    assert [k["key"] for k in asked] == ["stage_days"]  # an unknown key is left out
    assert [s["stage"] for s in asked[0]["stages"]][:1] == ["bd_qualification"]


@pytest.mark.parametrize("read", [{}, {"field": "carpet_area", "by": {"field": "store_model"}}])
def test_a_sum_is_only_for_those_who_see_its_field(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    read: dict[str, Any],
) -> None:
    """Issue 457: in a section Management alone sees, the field's total, and a total split by it, is
    Management's alone; anyone else gets no such KPI."""
    wf = with_token(**read)
    secret = "store_model" if read else "token"
    wf["fields"][secret]["required"] = False
    only = "?keys=token_outstanding"
    for form in wf["forms"].values():
        for s in form["sections"]:
            s["rows"] = [r for r in s["rows"] if all(c["field"] != secret for c in r)] or [
                [{"field": "site_note"}]
            ]
    section = {"key": "money", "title": "Money", "rows": [[{"field": secret}]]}
    next(iter(wf["forms"].values()))["sections"].append({**section, "visible_to": ["management"]})
    vault["release"] = release(workflow=wf)
    vault["levels"] = {"management": 1}
    assert list(values(api, only)) == ["token_outstanding"]
    if not read:
        vault["levels"] = {"management": 1, "bd": 1}  # every case: BD's scope
        assert values(api, only) == {"token_outstanding": 6 * LAKH}
    vault["levels"] = {"bd": 1}
    assert values(api, only) == {}
    vault["release"] = release(
        workflow=with_token(field="monthly_rent")
    )  # published within the 5 minutes
    values(api)
    assert len(loaded) == 2  # read again, for the field it names


def test_a_value_an_older_release_hides_is_in_no_figure_of_theirs(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 457: as on the case's own page. g runs on release 1, where Management alone sees the
    token; BD sees it since release 2, so of h and i only."""
    wf = with_token(by="status")
    section = {"key": "money", "title": "Money", "rows": [[{"field": "token"}]]}
    next(iter(wf["forms"].values()))["sections"].append(section)
    vault["release"] = replace(release(workflow=wf), version=2)
    old = copy.deepcopy(wf)
    next(iter(old["forms"].values()))["sections"][-1]["visible_to"] = ["management"]
    load = kpis.load_facts

    async def on_releases(*args: Any) -> Facts:
        found = await load(*args)
        on = [replace(c, release=1 if c.case == "g" else 2) for c in found.cases]
        return replace(found, cases=on)

    async def workflows(_conn: Any, versions: Any) -> dict[int, Any]:
        assert set(versions) == {1}  # the live release's rules are applied already
        return {1: old}

    async def no_start_forms(*_: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(kpis, "load_facts", on_releases)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(cases, "_start_forms", no_start_forms)
    only = "?keys=token_outstanding"
    vault["levels"] = {"bd": 1}
    assert values(api, only) == {"token_outstanding": 5 * LAKH}
    vault["levels"] = {"bd": 1, "management": 1}
    assert values(api, only) == {"token_outstanding": 6 * LAKH}


@pytest.fixture
def g_on_release_1(
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """`(kpis, fields)`: publishes `kpis` too, as release 2, where BD sees every field, and leaves g
    on release 1, where Management alone sees `fields`."""

    def publish(added: list[dict[str, Any]], fields: set[str]) -> None:
        wf = with_token()
        wf["kpis"] = [*wf["kpis"][:-1], *added]
        section = {"title": "Money", "rows": [[{"field": "token"}]]}
        next(iter(wf["forms"].values()))["sections"].append({**section, "key": "money"})
        old = copy.deepcopy(wf)
        for form in old["forms"].values():
            for s in form["sections"]:
                rows = [[c for c in row if c["field"] not in fields] for row in s["rows"]]
                s["rows"] = [row for row in rows if row]
        secret = {"key": "secret", "title": "Secret", "visible_to": ["management"]}
        rows = [[{"field": f}] for f in sorted(fields)]
        next(iter(old["forms"].values()))["sections"].append({**secret, "rows": rows})
        vault["release"] = replace(release(workflow=wf), version=2)
        load = kpis.load_facts

        async def on_releases(*args: Any) -> Facts:
            found = await load(*args)
            on = [replace(c, release=1 if c.case == "g" else 2) for c in found.cases]
            return replace(found, cases=on)

        async def workflows(*_: Any) -> dict[int, Any]:
            return {1: old}

        async def no_start_forms(*_: Any) -> dict[Any, Any]:
            return {}

        monkeypatch.setattr(kpis, "load_facts", on_releases)
        monkeypatch.setattr(tasks, "_workflows", workflows)
        monkeypatch.setattr(cases, "_start_forms", no_start_forms)

    return publish


@pytest.mark.parametrize(
    ("fields", "split", "plain"),
    [
        (set(), 6, 6),
        ({"store_model"}, 5, 6),  # its token is seen: in the total no model splits
        ({"token"}, 5, 5),
        ({"store_model", "token"}, 5, 5),
    ],
)
@pytest.mark.parametrize("view", ["mine", "department"])
def test_a_case_that_hides_a_field_a_kpi_reads_is_in_none_of_its_figures(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    g_on_release_1: Any,
    fields: set[str],
    split: int,
    plain: int,
    view: str,
) -> None:
    """Issue 457: neither in the total nor under "Not filled in"; other KPIs still count it."""
    more = {"per": "month", "compare": "previous_period"}
    by_model = {**TOKEN, "key": "by_model", "by": {"field": "store_model"}, **more}
    g_on_release_1([by_model, {**TOKEN, **more}], fields)
    vault["release"].workflow["kpi_scope"] = "switchable"
    vault["levels"] = {"bd": 1}  # every case
    if view == "department":  # their own, and those that reached BD
        vault["levels"], vault["own"] = {"bd": 1, "legal": 1}, {"g"}
    got = api.get(f"/app/kpis?range=2m&scope={view}", headers=bearer(token())).json()
    found = {k["key"]: k for k in got}
    for key, want in (("by_model", split), ("token_outstanding", plain)):
        k = found[key]
        less = 6 - want
        assert k["value"] == want * LAKH
        assert [p["value"] / LAKH for p in k["series"]] == [3 - less, want]
        assert k["previous"] == (3 - less) * LAKH  # on 7 October: g and h
    groups = {g["label"]: g["value"] / LAKH for g in found["by_model"]["groups"]}
    assert groups == {"BTC Cafe": 3 - (6 - split), "Kiosk": 3}


def test_a_seen_but_empty_field_is_still_not_filled_in(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    g_on_release_1: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    g_on_release_1([{**TOKEN, "by": {"field": "store_model"}}], set())
    load = kpis.load_facts

    async def unfilled(*args: Any) -> Facts:
        found = await load(*args)
        kept = {k: v for k, v in found.values.items() if k != ("g", "store_model")}
        return replace(found, values=kept)

    monkeypatch.setattr(kpis, "load_facts", unfilled)
    vault["levels"] = {"bd": 1}
    [k] = api.get("/app/kpis?keys=token_outstanding", headers=bearer(token())).json()
    groups = [(g["label"], g["value"] / LAKH) for g in k["groups"]]
    assert groups == [("Kiosk", 3), ("BTC Cafe", 2), ("Not filled in", 1)]


@pytest.mark.parametrize("filled", [True, False])
def test_a_case_that_hides_a_counts_field_is_not_in_it_nor_in_its_list(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    g_on_release_1: Any,
    monkeypatch: pytest.MonkeyPatch,
    filled: bool,
) -> None:
    """Issue 458: a count split by, or narrowed to, a field g hides leaves g out, whether or not g
    holds anything; the tile's list has just the cases its number counts."""
    open_ = {"type": "open", "label": "Open", "flow": "store_launch"}
    model = {"field": "store_model"}
    added = [
        {**open_, "key": "by_model", "by": model},
        {**open_, "key": "cafes", "where": {**model, "value": "btc_cafe"}},
        {**open_, "key": "kiosks", "by": "status", "where": {**model, "value": "kiosk"}},
        {**open_, "key": "every"},
    ]
    g_on_release_1(added, {"store_model"})
    load = kpis.load_facts

    async def loads(*args: Any) -> Facts:
        found = await load(*args)
        kept = {k: v for k, v in found.values.items() if filled or k[0] != "g"}
        return replace(found, values=kept)

    monkeypatch.setattr(kpis, "load_facts", loads)
    vault["levels"] = {"bd": 1}
    keys = ",".join(k["key"] for k in added)
    got = api.get(f"/app/kpis?keys={keys}&cases=true", headers=bearer(token())).json()
    found = {k["key"]: (k["value"], k["cases"], k["others"]) for k in got}
    assert found == {
        "by_model": (3, ["h", "i", "j"], 0),
        "cafes": (1, ["h"], 0),
        "kiosks": (1, ["i"], 0),
        "every": (4, ["g", "h", "i", "j"], 0),
    }
    assert [(g["label"], g["value"]) for g in got[0]["groups"]] == [
        ("BTC Cafe", 1),
        ("Kiosk", 1),
        ("Not filled in", 1),  # j, whose model is seen and empty
    ]
    assert [g["value"] for g in got[2]["groups"]] == [1]


def test_what_a_case_hides_survives_every_cut_of_the_facts() -> None:
    hidden = {(1, "store_launch"): {"store_model"}}
    found = replace(tokens(), hidden=hidden)
    found = replace(found, cases=[replace(c, release=1) for c in found.cases])
    archives = {"flows": [{"key": "vendors", "controls": {"archive": {"in_kpis": False}}}]}
    gone = CaseSpan("v", "vendors", at(2026, 1, 1), None, archived_at=at(2026, 2, 1))
    with_archived = replace(found, cases=[*found.cases, gone])
    assert with_archived.kept(archives).hidden == hidden
    assert "v" not in {c.case for c in with_archived.kept(archives).cases}
    assert found.only({"g"}).hidden == hidden


def test_a_field_the_live_start_form_hides_gives_no_kpi() -> None:
    """Even where a later form shows it: a case's page hides it too."""
    wf = with_token()
    hidden = {"store_launch": {"token"}, "vendors": set()}
    asked = ["token_outstanding", "open_sites"]
    assert [k["key"] for k in kpis.visible(wf["kpis"], {}, asked, (), hidden)] == ["open_sites"]
    other = with_token(flow="vendors")
    assert [k["key"] for k in kpis.visible(other["kpis"], {}, asked, (), hidden)] == asked


def test_a_user_who_sees_only_their_own_cases_gets_figures_about_those(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    """S3-D4: Legal L1's scope is `own`. A case outside it doesn't exist for them, in the KPIs
    either; and one user's figures never reach another, whatever order they ask in."""
    everyone = {"sites_launched": 6, "open_sites": 4}
    keys = "?keys=sites_launched,open_sites"
    vault["levels"] = {"bd": 1}  # scope all
    assert values(api, keys) == everyone
    vault["levels"], vault["own"] = {"legal": 1}, {"b", "e", "h"}
    assert values(api, keys) == {"sites_launched": 2, "open_sites": 1}  # b and e; h
    vault["own"] = set()
    assert values(api, keys) == {"sites_launched": 0, "open_sites": 0}
    vault["levels"] = {"bd": 1}
    assert values(api, keys) == everyone
    assert len(loaded) == 1  # the client's facts, once: each user's cut is made per request


def scoped(vault: dict[str, Any], setting: str | None, **pins: str) -> None:  # noqa: F811
    """The release with `kpi_scope: setting` (None: absent), and `pins` as KPIs' own `scope`."""
    wf = matrix_retail()
    if setting is not None:
        wf["kpi_scope"] = setting
    for k in wf["kpis"]:
        if k["key"] in pins:
            k["scope"] = pins[k["key"]]
    vault["release"] = release(workflow=wf)


def asked(api: TestClient, query: str) -> Any:  # noqa: F811
    return api.get(f"/app/kpis?keys=sites_launched,open_sites{query}", headers=bearer(token()))


@pytest.fixture
def legal_runs(monkeypatch: pytest.MonkeyPatch, loaded: list[int]) -> None:
    """facts(), with a, c and g having reached Legal (a stage of the Legal department)."""

    async def load(_conn: Any, *_: Any) -> Facts:
        loaded.append(1)
        found = facts()
        legal = [run(c, "legal", at(2026, 5, 1), at(2026, 5, 3)) for c in ("a", "c", "g")]
        return Facts(found.cases, [*found.runs, legal[0], legal[1], legal[2]])

    monkeypatch.setattr(kpis, "load_facts", load)


def test_switchable_lets_legal_l1_pick_mine_department_or_all(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    legal_runs: None,
) -> None:
    """Legal L1 (scope `own`) sees b, e and h; a, c and g reached Legal. Mine: b and e launched,
    h open; Department: a, b, c and e, and g and h; All: every case."""
    scoped(vault, "switchable")
    vault["levels"], vault["own"] = {"legal": 1}, {"b", "e", "h"}
    by_view = {}
    for view in ("", "&scope=mine", "&scope=department", "&scope=client"):
        out = asked(api, view)
        assert out.status_code == 200, out.text
        by_view[view] = {k["key"]: (k["value"], k["scope"], k["departments"]) for k in out.json()}
        assert all(k["scopes"] == ["mine", "department", "client"] for k in out.json())
    assert (
        by_view[""]
        == by_view["&scope=mine"]
        == {
            "sites_launched": (2, "mine", []),
            "open_sites": (1, "mine", []),
        }
    )
    assert by_view["&scope=department"] == {
        "sites_launched": (4, "department", ["Legal"]),
        "open_sites": (2, "department", ["Legal"]),
    }
    assert by_view["&scope=client"] == {
        "sites_launched": (6, "client", []),
        "open_sites": (4, "client", []),
    }


def test_absent_is_viewer_and_a_client_that_doesnt_switch_cant_be_widened(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    legal_runs: None,
) -> None:
    vault["levels"], vault["own"] = {"legal": 1}, {"b", "e", "h"}
    for setting in (None, "viewer"):
        scoped(vault, setting)
        mine = asked(api, "").json()
        assert [(k["value"], k["scope"], k["scopes"]) for k in mine] == [
            (2, "mine", ["mine"]),
            (1, "mine", ["mine"]),
        ]
        for wider in ("department", "client"):
            assert asked(api, f"&scope={wider}").status_code == 403
    scoped(vault, "client")
    assert [k["value"] for k in asked(api, "").json()] == [6, 4]
    assert asked(api, "&scope=client").status_code == 200
    for narrower in ("mine", "department"):
        assert asked(api, f"&scope={narrower}").status_code == 403
    assert asked(api, "&scope=everyone").status_code == 422


def test_a_kpi_can_pin_its_own_scope(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    legal_runs: None,
) -> None:
    """open_sites is client-wide for everyone, whatever the client's setting or the pick."""
    vault["levels"], vault["own"] = {"legal": 1}, {"b", "e", "h"}
    scoped(vault, None, open_sites="client")
    out = {k["key"]: (k["value"], k["scope"], k["scopes"]) for k in asked(api, "").json()}
    assert out == {"sites_launched": (2, "mine", ["mine"]), "open_sites": (4, "client", ["client"])}
    scoped(vault, "switchable", sites_launched="viewer")
    out = {k["key"]: (k["value"], k["scope"]) for k in asked(api, "&scope=client").json()}
    assert out == {"sites_launched": (2, "mine"), "open_sites": (4, "client")}


def test_no_view_leaks_one_users_figures_to_another(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    legal_runs: None,
) -> None:
    """Only the client's unscoped facts are kept; each user's cut is made per request, so asking
    in any order gives each user their own figures."""
    scoped(vault, "switchable")
    seq = [
        ({"bd": 1}, set(), "&scope=mine", [6, 4]),
        ({"legal": 1}, {"b", "e", "h"}, "&scope=mine", [2, 1]),
        ({"legal": 1}, set(), "&scope=mine", [0, 0]),
        ({"legal": 1}, set(), "&scope=department", [2, 1]),  # a and c; g
        ({"bd": 1}, set(), "&scope=department", [6, 3]),  # j skipped BD
        ({"legal": 1}, {"b", "e", "h"}, "&scope=client", [6, 4]),
        ({"legal": 1}, {"b"}, "&scope=mine", [1, 0]),
    ]
    for levels, own, view, want in seq * 2:
        vault["levels"], vault["own"] = levels, own
        assert [k["value"] for k in asked(api, view).json()] == want, (levels, own, view)
    assert len(loaded) == 1


def test_a_tiles_cases_are_named_only_to_who_may_see_them(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    """Issue 458: a click on a tile lists what it counts. A figure over every case names those the
    person may see, and says how many others there are."""
    vault["release"] = release(workflow={**matrix_retail(), "kpi_scope": "client"})

    def listed(query: str) -> tuple[Any, ...]:
        got = api.get(f"/app/kpis?keys=open_sites{query}", headers=bearer(token()))
        [k] = got.json()
        return k["value"], k["cases"], k["others"], k["flow"]

    vault["levels"] = {"bd": 1}  # scope all
    assert listed("&cases=true") == (4, ["g", "h", "i", "j"], 0, "store_launch")
    assert listed("")[1:3] == (None, 0)  # only when asked for
    vault["levels"], vault["own"] = {"legal": 1}, {"b", "h"}
    assert listed("&cases=true") == (4, ["h"], 3, "store_launch")


def test_the_facts_are_read_once_per_client_whatever_the_keys_and_range(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    vault["levels"] = {"bd": 1}
    for query in (
        "?keys=sites_launched",
        "?range=6m",
        "?range=8w&keys=open_sites",
        "?tz=Asia/Kolkata",
    ):
        assert api.get(f"/app/kpis{query}", headers=bearer(token())).status_code == 200
    assert len(loaded) == 1
    body = api.get("/app/kpis?keys=sites_launched&range=6m", headers=bearer(token())).json()
    assert len(body[0]["series"]) == 6 and len(loaded) == 1
    kpis._CACHE["pilot-local"] = (0.0, facts())  # expired
    api.get("/app/kpis", headers=bearer(token()))
    assert len(loaded) == 2


def test_a_bad_range_or_zone_is_422_and_before_a_publish_404(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    assert api.get("/app/kpis?range=12d", headers=bearer(token())).status_code == 422
    for zone in ("Mars/Olympus", "../etc", ""):
        out = api.get(f"/app/kpis?tz={zone}", headers=bearer(token()))
        assert out.status_code == 422, zone
    vault["release"] = None
    assert api.get("/app/kpis", headers=bearer(token())).status_code == 404
    assert loaded == []


def test_kpis_need_a_client_token(api: TestClient) -> None:  # noqa: F811
    assert api.get("/app/kpis").status_code == 401


# --- preview: the same computation over made-up history ------------------------------------------

BD_L1 = Preview.of("bd", 1, "BD L1")


def _open_cases(draft: dict[str, Any]) -> int:
    """The open mock cases of the draft (S3-42), every one of them."""
    view = preview.view_of("pilot-local", preview.build("pilot-local", draft), BD_L1)
    return sum(c.status == "open" for c in view.data.cases)


@pytest.fixture
def no_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_read(_conn: Any) -> Facts:
        raise AssertionError("a preview read the client's facts")

    monkeypatch.setattr(kpis, "load_facts", no_read)


def test_a_preview_computes_the_drafts_kpis_over_made_up_history(
    preview_api: TestClient,  # noqa: F811
    preview_state: dict[str, Any],  # noqa: F811
    no_facts: None,
) -> None:
    who = bearer(preview_token(**{"as": {"department": "management", "level": 1}}))
    out = preview_api.get("/app/kpis", headers=who)
    assert out.status_code == 200, out.text
    by_key = {k["key"]: k for k in out.json()}
    assert by_key["sites_launched"]["value"] > 0 and len(by_key["sites_launched"]["series"]) == 12
    assert by_key["open_sites"]["value"] == _open_cases(preview_state["draft"])  # S3-42: mock
    assert by_key["loi_to_launch"]["value"] > 0
    assert by_key["stage_days"]["stages"]


def test_a_preview_role_with_scope_own_sees_figures_about_its_cases(
    preview_api: TestClient,  # noqa: F811
    preview_state: dict[str, Any],  # noqa: F811
    no_facts: None,
) -> None:
    """Legal L1 (`own`) sees the mock cases its case list shows (S3-42)."""
    out = preview_api.get("/app/kpis", headers=bearer(preview_token())).json()
    by_key = {k["key"]: k["value"] for k in out}
    assert "stage_days" not in by_key
    view = preview.view_of(
        "pilot-local", preview.build("pilot-local", preview_state["draft"]), LEGAL_L1
    )
    seen = preview.seen_codes(view)
    cases = preview_api.get("/app/cases", headers=bearer(preview_token())).json()
    assert seen == {c["code"] for c in cases} and 0 < len(seen) < len(view.data.cases)
    assert by_key["open_sites"] == sum(c["status"] == "open" for c in cases)


def test_a_previews_computed_fields_have_amounts_too() -> None:
    wf = with_token(field="twice")
    wf["fields"]["twice"] = {"type": "computed", "label": "Twice", "formula": "token * 2"}
    made = preview_mock.dataset("pilot", wf, 1, date(2026, 12, 7)).facts
    twice = {c: v[-1][1] for (c, f), v in made.values.items() if f == "twice"}
    token_ = {c: v[-1][1] for (c, f), v in made.values.items() if f == "token"}
    assert twice and twice == {c: v * 2 for c, v in token_.items()}


def _with_statuses() -> dict[str, Any]:
    """bd_loi starts as Scouting, legal's verdict says Titled and its last step's approval Cleared
    or Refused, launch ends as Launched."""
    wf = with_token(by="status")
    flow = wf["flows"][0]
    flow["statuses"] = [
        {"key": k, "label": k.title()}
        for k in ("scouting", "titled", "cleared", "refused", "launched")
    ]
    stages = {s["key"]: s for s in flow["stages"]}
    stages["bd_loi"]["sets_status"] = {"start": "scouting"}
    stages["launch"]["sets_status"] = {"end": "launched"}
    steps = {t["id"]: t for t in stages["legal"]["tasks"]}
    steps["legal_dd_verdict"]["outcomes"][0]["sets_status"] = "titled"  # a jump to a later step
    steps["legal_licensing"]["approval"] = {
        "chain": [{"approver": {"department": "legal", "level": 1}}],
        "sets_status": {"approved": "cleared", "rejected": "refused"},
    }
    return wf


def test_a_previews_cases_have_the_status_their_stages_and_steps_set() -> None:
    wf = _with_statuses()
    made = preview_mock.dataset("pilot", wf, 1, date(2026, 12, 7), per_flow=200)
    legal = {"done": "cleared", "closed": "refused"}
    seen = set()
    for c in made.cases:
        state = {s.key: s.state for s in c.stages}
        titled = any(e.task == "legal_dd_verdict" for e in c.events)
        want = (
            "launched"
            if state["launch"] == "done"
            else legal.get(state["legal"])
            or ("titled" if titled else "scouting" if state["bd_loi"] != "queued" else None)
        )
        assert c.status_key == want, (c.code, state)
        seen.add(want)
    assert seen >= {None, "scouting", "titled", "cleared", "refused", "launched"}
    [out] = kpis.compute(wf, [kpi("token_outstanding", wf)], made.facts, NOW)
    assert {"Scouting", "Cleared"} <= {g.label for g in out.groups}
    plain = with_token()
    plain["flows"][0].pop("statuses")
    assert {c.status_key for c in preview_mock.dataset("p", plain, 1, NOW.date()).cases} == {None}


def test_a_preview_splits_counted_cases_by_status_and_closed_ones_by_department() -> None:
    """Issue 458: not all of them under "No status" or "No department"."""
    wf = _with_statuses()
    made = preview_mock.dataset("pilot", wf, 1, date(2026, 12, 7), per_flow=200)

    def groups(**kpi_: Any) -> dict[str | None, float]:
        [out] = kpis.compute(wf, [{"key": "k", "label": "K", **kpi_}], made.facts, NOW)
        assert out.value == sum(g.value for g in out.groups)
        return {g.label: g.value for g in out.groups}

    assert {"Scouting", "Titled", "Cleared"} <= groups(type="open", by="status").keys()
    closed = groups(type="closed", by="department")
    assert "Legal" in closed and "No department" not in closed


def test_a_previews_case_list_shows_and_filters_by_the_status(
    preview_api: TestClient,  # noqa: F811
    preview_state: dict[str, Any],  # noqa: F811
) -> None:
    preview_state["draft"] = wf = _with_statuses()
    wf["kpis"].pop()  # no form of the draft fills its field
    who = bearer(preview_token(**{"as": {"department": "management", "level": 1}}))
    rows = preview_api.get("/app/cases?status_key=cleared", headers=who).json()
    assert rows and {(r["status_key"], r["status_label"]) for r in rows} == {("cleared", "Cleared")}


def test_preview_history_is_the_same_for_the_same_draft_and_day() -> None:
    first, again = (
        preview.kpi_facts(preview.view_of("pilot-local", release(), BD_L1, NOW)) for _ in "12"
    )
    assert first == again


# --- the default pack ----------------------------------------------------------------------------


@pytest.mark.parametrize("template", ["matrix-retail", "qsr"])
def test_a_new_client_from_a_template_shows_the_default_pack_on_its_home_hero(
    template: str,
) -> None:
    """No configuration: the template's home hero names KPIs of its pack, and each computes to
    something. Overdue is in the pack but not on the hero: no template stage has `sla_days` yet,
    so it could only show 0; the hero's fourth tile is the user's own work."""
    wf = next(t.workflow for t in load_templates() if t.key == template)
    wf = migrate(copy.deepcopy(wf)).model_dump(mode="json", by_alias=True, exclude_unset=True)
    types = sorted(k["type"] for k in wf["kpis"])
    assert types == ["count", "duration", "open", "overdue", "stage_duration"]
    home = next(p for p in wf["apps"]["pages"] if p["key"] == "home")
    [strip] = home["regions"]["hero"]
    tiles = [t["kpi"] for t in strip["props"]["tiles"] if t["kind"] == "kpi"]
    assert [t["kind"] for t in strip["props"]["tiles"]] == ["kpi", "kpi", "kpi", "awaiting_me"]
    assert set(tiles) <= {k["key"] for k in wf["kpis"]}
    assert not {k["type"] for k in wf["kpis"] if k["key"] in tiles} & {"overdue"}
    row = release(workflow=wf)
    out = ui.visible_ui("Client", row, {"bd": 1})
    assert [p.key for p in out.pages][0] == "home"
    shown = kpis.visible(wf["kpis"], {"bd": 1}, tiles)
    values_ = kpis.compute(
        wf, shown, preview.kpi_facts(preview.view_of("pilot-local", row, BD_L1, NOW)), NOW
    )
    assert [v.key for v in values_] == tiles
    assert all(v.value > 0 for v in values_)


def test_a_preview_role_switches_views_as_the_draft_allows(
    preview_api: TestClient,  # noqa: F811
    preview_state: dict[str, Any],  # noqa: F811
    no_facts: None,
) -> None:
    """Under the draft's `switchable`, Legal L1's Mine is its own mock cases, Department adds
    those that reached Legal, All is every case; without it, only Mine."""
    who = bearer(preview_token())

    def opened(view: str) -> Any:
        return preview_api.get(f"/app/kpis?keys=open_sites{view}", headers=who)

    assert opened("&scope=client").status_code == 403
    preview_state["draft"] = {**preview_state["draft"], "kpi_scope": "switchable"}
    mine, dept, every = (opened(f"&scope={v}").json()[0] for v in ("mine", "department", "client"))
    assert mine["value"] < dept["value"] <= every["value"] == _open_cases(preview_state["draft"])
    assert dept["departments"] == ["Legal"]


def test_without_tz_months_are_counted_in_the_client_s_calendar_zone(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's `org.calendar.timezone` (India's only by default); the reader's `tz` wins."""
    zones: list[str] = []
    real = kpis.answer

    def answer(*args: Any) -> Any:
        zones.append(str(args[-1]))
        return real(*args)

    monkeypatch.setattr(kpis, "answer", answer)
    vault["levels"] = {"bd": 1}
    assert api.get("/app/kpis", headers=bearer(token())).status_code == 200
    wf = matrix_retail()
    wf["org"]["calendar"] = {**(wf["org"].get("calendar") or {}), "timezone": "Europe/London"}
    vault["release"] = release(workflow=wf)
    assert api.get("/app/kpis", headers=bearer(token())).status_code == 200
    assert api.get("/app/kpis?tz=Asia/Dubai", headers=bearer(token())).status_code == 200
    assert zones == ["Asia/Kolkata", "Europe/London", "Asia/Dubai"]

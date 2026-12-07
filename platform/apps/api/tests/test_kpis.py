"""KPIs (S3-41): values, previous, series and the per-stage breakdown on seeded fact rows
(`wh_v2_stages` and `wh_v1_cases` rows, as the client's database answers them), `GET /app/kpis`
with `visible_to`, the 5-minute cache and the preview's made-up history, and the default pack."""

import copy
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import kpis, preview, ui
from zm_api.kpis import CaseSpan, Facts, Run
from zm_api.templates import load_templates
from zm_schema import migrate

from .conftest import bearer, token
from .test_preview import api as preview_api  # noqa: F401
from .test_preview import preview_token
from .test_preview import state as preview_state  # noqa: F401
from .test_ui import api, matrix_retail, release, vault  # noqa: F401

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)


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
    "old2": at(2025, 12, 31),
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
    assert out.previous == 1  # on 1 Jan 2026 only a (from 15 Dec 2025, its LOI) was open
    assert (
        next(p for p in out.series if p.period == date(2026, 10, 1)).value == 4
    )  # g, h, and e and f (their LOI began in September)


def test_overdue_counts_cases_longer_in_an_open_stage_than_its_sla() -> None:
    wf = matrix_retail()
    for s in wf["flows"][0]["stages"]:
        if s["key"] == "bd_loi":
            s["sla_days"] = 30
    out = compute("overdue_sites", workflow=wf)
    assert (out.value, out.previous) == (1, 0)  # h: open in bd_loi since Oct 1
    assert compute("overdue_sites").value == 0  # no stage has an SLA in the template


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


def test_the_window_is_the_current_month_and_the_ones_before() -> None:
    assert kpis.window(NOW, 12, "m") == (
        at(2026, 1, 1).replace(hour=0),
        at(2025, 1, 1).replace(hour=0),
    )
    assert kpis.window(NOW, 1, "w") == (
        at(2026, 12, 7).replace(hour=0),
        at(2026, 11, 30).replace(hour=0),
    )


# --- GET /app/kpis -------------------------------------------------------------------------------


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    reads: list[int] = []

    async def load(_conn: Any) -> Facts:
        reads.append(1)
        return facts()

    monkeypatch.setattr(kpis, "load_facts", load)
    monkeypatch.setattr(kpis, "_CACHE", type(kpis._CACHE)())
    return reads


def test_a_legal_user_doesnt_get_a_management_kpi(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    out = api.get("/app/kpis", headers=bearer(token()))
    assert out.status_code == 200, out.text
    keys = [k["key"] for k in out.json()]
    assert keys == ["sites_launched", "loi_to_launch", "open_sites", "overdue_sites"]
    asked = api.get("/app/kpis?keys=stage_days,open_sites", headers=bearer(token())).json()
    assert [k["key"] for k in asked] == ["open_sites"]  # stage_days is management's

    vault["levels"] = {"management": 1}
    asked = api.get("/app/kpis?keys=stage_days,nope", headers=bearer(token())).json()
    assert [k["key"] for k in asked] == ["stage_days"]  # an unknown key is left out
    assert [s["stage"] for s in asked[0]["stages"]][:1] == ["bd_qualification"]


def test_the_answer_is_kept_per_client_keys_and_range(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    for _ in range(3):
        assert api.get("/app/kpis?keys=sites_launched", headers=bearer(token())).status_code == 200
    assert len(loaded) == 1
    api.get("/app/kpis?keys=sites_launched&range=6m", headers=bearer(token()))
    api.get("/app/kpis?keys=open_sites", headers=bearer(token()))
    assert len(loaded) == 3
    body = api.get("/app/kpis?keys=sites_launched&range=6m", headers=bearer(token())).json()
    assert len(body[0]["series"]) == 6 and len(loaded) == 3


def test_a_bad_range_is_422_and_before_a_publish_404(
    api: TestClient,  # noqa: F811
    vault: dict[str, Any],  # noqa: F811
    loaded: list[int],
) -> None:
    assert api.get("/app/kpis?range=12d", headers=bearer(token())).status_code == 422
    vault["release"] = None
    assert api.get("/app/kpis", headers=bearer(token())).status_code == 404
    assert loaded == []


def test_kpis_need_a_client_token(api: TestClient) -> None:  # noqa: F811
    assert api.get("/app/kpis").status_code == 401


# --- preview: the same computation over made-up history ------------------------------------------


def test_a_preview_computes_the_drafts_kpis_over_made_up_history(
    preview_api: TestClient,  # noqa: F811
    preview_state: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_read(_conn: Any) -> Facts:
        raise AssertionError("a preview read the client's facts")

    monkeypatch.setattr(kpis, "load_facts", no_read)
    out = preview_api.get("/app/kpis", headers=bearer(preview_token()))
    assert out.status_code == 200, out.text
    by_key = {k["key"]: k for k in out.json()}
    assert "stage_days" not in by_key  # the role is Legal L1
    assert by_key["sites_launched"]["value"] > 0 and len(by_key["sites_launched"]["series"]) == 12
    assert by_key["open_sites"]["value"] == 10  # a fixture case open in each of the 10 stages
    assert by_key["loi_to_launch"]["value"] > 0


def test_preview_history_is_the_same_for_the_same_draft_and_day() -> None:
    first, again = preview.kpi_facts(release(), NOW), preview.kpi_facts(release(), NOW)
    assert first == again


# --- the default pack ----------------------------------------------------------------------------


@pytest.mark.parametrize("template", ["matrix-retail", "qsr"])
def test_a_new_client_from_a_template_shows_the_default_pack_on_its_home_hero(
    template: str,
) -> None:
    """No configuration: the template's home hero names KPIs of its pack, and each computes."""
    wf = next(t.workflow for t in load_templates() if t.key == template)
    wf = migrate(copy.deepcopy(wf)).model_dump(mode="json", by_alias=True, exclude_unset=True)
    types = sorted(k["type"] for k in wf["kpis"])
    assert types == ["count", "duration", "open", "overdue", "stage_duration"]
    home = next(p for p in wf["apps"]["pages"] if p["key"] == "home")
    [strip] = home["regions"]["hero"]
    tiles = [t["kpi"] for t in strip["props"]["tiles"]]
    assert set(tiles) <= {k["key"] for k in wf["kpis"]} and len(tiles) == 4
    row = release(workflow=wf)
    out = ui.visible_ui("Client", row, {"bd": 1})
    assert [p.key for p in out.pages][0] == "home"
    shown = kpis.visible(wf["kpis"], {"bd": 1}, tiles)
    values = kpis.compute(wf, shown, preview.kpi_facts(row, NOW), NOW)
    assert [v.key for v in values] == tiles
    assert all(v.value > 0 for v in values if v.type != "overdue")

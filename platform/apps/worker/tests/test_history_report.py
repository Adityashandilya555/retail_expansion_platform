"""`zm-worker history-report` (#259): a month of engine history readings, summed up per client
for the retention ADR."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from zm_worker import history_report as report

GB = 1_000_000_000
MB = 1_000_000
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def row(slug: str, day: int, history: int, **over: Any) -> dict[str, Any]:
    return {
        "slug": slug,
        "measured_at": T0 + timedelta(days=day),
        "operaton_bytes": history + 100 * MB,
        "history_bytes": history,
        "growth_bytes_30d": 80 * MB,
        "disk_bytes": 8 * GB,
        "disk_used_bytes": 2 * GB,
        "largest": [
            {"name": "act_hi_detail", "bytes": history // 2},
            {"name": "act_hi_actinst", "bytes": 10},
        ],
    } | over


def test_a_month_of_readings_gives_seen_growth_runway_and_the_detail_share() -> None:
    rows = [row("pilot", d, 1 * GB + d * 3 * MB) for d in (30, 0, 15)]  # any order
    (s,) = report.summarize(rows)
    assert (s.readings, s.days, s.ready) == (3, 30.0, True)
    assert s.history_bytes == 1 * GB + 90 * MB
    assert s.observed_growth_30d == 90 * MB and s.estimated_growth_30d == 80 * MB
    # the larger growth: (70% of 8 GB - 2 GB) / 90 MB a month
    assert s.months_to_warn == round((0.7 * 8 * GB - 2 * GB) / (90 * MB), 1)
    assert s.detail_share == 0.5


def test_a_few_days_give_no_seen_growth_and_arent_a_month_yet() -> None:
    (s,) = report.summarize([row("qsr", 0, GB), row("qsr", 3, 2 * GB)])
    assert s.observed_growth_30d is None and not s.ready
    assert s.months_to_warn == round((0.7 * 8 * GB - 2 * GB) / (80 * MB), 1)  # the estimate only


def test_a_day_without_the_disk_keeps_the_newest_disk_known() -> None:
    blind = {"disk_bytes": None, "disk_used_bytes": None}
    (s,) = report.summarize(
        [row("p", 0, GB, disk_used_bytes=GB), row("p", 1, GB), row("p", 2, GB, **blind)]
    )
    assert (s.disk_bytes, s.disk_used_bytes) == (8 * GB, 2 * GB)
    assert s.months_to_warn == round((0.7 * 8 * GB - 2 * GB) / (80 * MB), 1)


def test_past_the_warning_line_is_zero_months_and_unknowns_stay_unknown() -> None:
    full, local = report.summarize(
        [
            row("full", 0, GB, disk_used_bytes=6 * GB),
            row(
                "local",
                0,
                GB,
                disk_bytes=None,
                disk_used_bytes=None,
                growth_bytes_30d=None,
                largest=[],
            ),
        ]
    )
    assert full.months_to_warn == 0.0
    assert (local.months_to_warn, local.detail_share, local.estimated_growth_30d) == (
        None,
        None,
        None,
    )
    md = report.markdown([full, local], 31)
    assert (
        "| full | 1 | 0.0 | 1.1 GB | 1.0 GB | 80.0 MB | ? | 6.0 GB of 8.0 GB | 0.0 | 50%"
        " | not yet |" in md
    )
    assert "| local |" in md and "? of ?" in md
    assert report.markdown([], 31) == "No engine history readings in the last 31 days.\n"


def test_the_cli_prints_json_from_the_registry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Conn:
        def __enter__(self) -> "Conn":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://x@localhost/db")
    monkeypatch.setattr(report.psycopg, "connect", lambda *a, **k: Conn())
    monkeypatch.setattr(report, "read", lambda conn, days: [row("pilot", 0, GB)])
    report.main(["--json"])
    assert json.loads(capsys.readouterr().out)[0]["client"] == "pilot"
    report.main([])
    assert "| pilot |" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        report.main(["--days", "0"])
    monkeypatch.delenv("PLATFORM_DATABASE_URL")
    with pytest.raises(SystemExit):
        report.main([])

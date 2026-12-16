"""The rehearsal log (#362) without a database: releases, moves, imports and the purge, newest
first, and a move's changed decisions (#366/#367) when the move recorded any."""

from datetime import UTC, datetime

from zm_api.rehearsal_log import changed_decisions, entries


def at(day: int) -> datetime:
    return datetime(2026, 12, day, tzinfo=UTC)


def test_the_log_is_newest_first_with_one_line_per_event() -> None:
    log = entries(
        releases=[{"version": 1, "published_at": at(1)}, {"version": 2, "published_at": at(4)}],
        moves=[
            {
                "from_version": 1,
                "to_version": 2,
                "cases": 20,
                "moved": 19,
                "status": "done",
                "started_at": at(5),
                "rechecks": None,
            }
        ],
        imports=[
            {
                "kind": "cases",
                "target": "store_launch",
                "file_name": "Sample sites",
                "status": "undone",
                "total": 20,
                "imported": 20,
                "created_at": at(2),
            }
        ],
        purge=[{"status": "running", "updated_at": at(6)}],
    )
    assert [(e.kind, e.text, e.status) for e in log] == [
        ("purge", "Rehearsal purged", "running"),
        ("move", "Moved 19 of 20 sites from v1 to v2", "done"),
        ("release", "Published v2", None),
        ("import", "Imported 20 of 20 store_launch from Sample sites", "undone"),
        ("release", "Published v1", None),
    ]
    assert log[0].at == at(6)


def test_a_running_move_has_no_count_yet() -> None:
    [move] = entries(
        releases=[],
        moves=[
            {
                "from_version": 1,
                "to_version": 2,
                "cases": 3,
                "moved": None,
                "status": "running",
                "started_at": at(1),
                "rechecks": None,
            }
        ],
        imports=[],
        purge=[],
    )
    assert move.text == "Moving 3 sites from v1 to v2"


def test_changed_decisions_show_up_when_the_move_recorded_them() -> None:
    by_case = {
        "SL-12": [{"rule": "Finance L3 above 10 L", "was": "Finance L3", "now": "Otherwise"}],
    }
    assert changed_decisions(by_case) == [
        "SL-12: Finance L3 above 10 L was Finance L3, now Otherwise"
    ]
    listed = [
        {"code": "SL-3", "rule": "Fire NOC", "was": "skipped", "now": "runs", "choice": "keep"}
    ]
    assert changed_decisions(listed) == ["SL-3: Fire NOC was skipped, now runs (keep)"]
    assert changed_decisions(None) == []

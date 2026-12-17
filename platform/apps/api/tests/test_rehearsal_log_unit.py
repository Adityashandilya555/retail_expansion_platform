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


def test_a_move_that_failed_before_counting_says_it_failed() -> None:
    [move] = entries(
        releases=[],
        moves=[
            {
                "from_version": 1,
                "to_version": 2,
                "cases": 20,
                "moved": None,
                "status": "failed",
                "started_at": at(1),
                "rechecks": None,
            }
        ],
        imports=[],
        purge=[],
    )
    assert move.text == "Move of 20 sites from v1 to v2 failed"


def test_changed_decisions_in_the_shape_issue_381_records() -> None:
    """`app.case_migrations.rechecks` as migration.settled() writes it (PR 381)."""
    rechecks = {
        "MX-1": {
            "choice": "keep",
            "stage": "finance",
            "stage_name": "Finance",
            "rechecks": [
                {
                    "kind": "when",
                    "rule": "Finance L3 above 10 L",
                    "stage": "finance",
                    "was": "Finance L3",
                    "now": "Otherwise",
                }
            ],
            "outcome": None,
        },
        "MX-2": {
            "choice": "reopen",
            "stage": "legal",
            "stage_name": "Legal",
            "rechecks": [
                {
                    "kind": "run_if",
                    "rule": "Legal",
                    "stage": "legal",
                    "was": "Skipped",
                    "now": "Runs",
                }
            ],
            "outcome": "Reopened Legal",
        },
    }
    assert changed_decisions(rechecks) == [
        "MX-1: Finance L3 above 10 L was Finance L3, now Otherwise (keep)",
        "MX-2: Legal was Skipped, now Runs (reopen: Reopened Legal)",
    ]


def test_a_rechecks_row_in_an_unknown_shape_never_breaks_the_log() -> None:
    odd = {"MX-1": "keep", "MX-2": {"rechecks": ["x", 3]}, "MX-3": ["x"]}
    assert changed_decisions(odd) == []
    assert changed_decisions("x") == []
    assert changed_decisions([1, "x"]) == []

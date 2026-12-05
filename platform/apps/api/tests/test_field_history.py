"""Value change history (#251, S3-53): `field_history.merge` is pure, so it is tested without a
database or an engine."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from zm_api.field_history import Reassignment, Start, Submission, ValueRow, merge

T0 = datetime(2026, 10, 18, 9, 0, tzinfo=UTC)
BD, SUP = uuid4(), uuid4()
LABELS = {"rent": "Monthly rent"}
STEPS = {
    "bd_site_details": "Site details",
    "launch_sup_verdict": "Supervisor verdict",
    "bd_fill": "Fill",
}


def test_rent_changed_in_two_steps_shows_both_with_who_step_and_when() -> None:
    s1, s2 = uuid4(), uuid4()
    rows = [
        ValueRow("rent", 200000, T0, s1),
        ValueRow("rent", 220000, T0 + timedelta(days=2), s2),
    ]
    subs = {s1: Submission(BD, "bd_site_details"), s2: Submission(SUP, "launch_sup_verdict")}
    found = merge(rows, subs, [], [], LABELS, STEPS)
    assert [(e.old, e.new) for e in found] == [(200000, 220000), (None, 200000)]  # newest first
    assert [(e.by, e.step, e.step_name, e.source) for e in found] == [
        (SUP, "launch_sup_verdict", "Supervisor verdict", "submission"),
        (BD, "bd_site_details", "Site details", "submission"),
    ]
    assert found[1].at == T0 and found[0].label == "Monthly rent" and found[0].field == "rent"


def test_an_engine_update_equal_to_a_submission_is_not_counted_twice() -> None:
    s1 = uuid4()
    rows = [ValueRow("outcome", "yes", T0, s1)]
    subs = {s1: Submission(BD, "bd_fill")}
    same = {"variableName": "outcome", "value": "yes", "time": "2026-10-18T09:00:03.000+0000"}
    later = {"variableName": "outcome", "value": "no", "time": "2026-10-18T09:10:00.000+0000"}
    far = {"variableName": "outcome", "value": "yes", "time": "2026-10-18T09:30:00.000+0000"}
    found = merge(rows, subs, [], [same, later, far], {}, STEPS)
    assert [(e.source, e.new, e.old) for e in found] == [
        ("engine", "yes", "no"),
        ("engine", "no", "yes"),
        ("submission", "yes", None),
    ]
    assert all(e.by is None for e in found if e.source == "engine")


def test_a_reassign_row_reads_its_author_from_task_reassignments() -> None:
    rows = [ValueRow("owner", "u2", T0, None)]
    moves = [Reassignment("bd_fill", T0 + timedelta(milliseconds=400), SUP)]
    (e,) = merge(rows, {}, moves, [], {}, STEPS)
    assert (e.source, e.by, e.step, e.step_name) == ("reassign", SUP, "bd_fill", "Fill")


def test_a_null_submission_row_without_reassignment_is_a_correction() -> None:
    rows = [ValueRow("rent", 1, T0, None)]
    far = [Reassignment("bd_fill", T0 + timedelta(seconds=5), SUP)]
    (e,) = merge(rows, {}, far, [], LABELS, STEPS)
    assert (e.source, e.by, e.step) == ("correction", None, None)


def test_start_form_rows_are_start_by_the_creator() -> None:
    rows = [ValueRow("rent", 1, T0 + timedelta(milliseconds=300), None)]
    (e,) = merge(rows, {}, [], [], LABELS, STEPS, Start(T0, BD))
    assert (e.source, e.by, e.step, e.step_name) == ("start", BD, "start", "Start")
    (late,) = merge(rows, {}, [], [], LABELS, STEPS, Start(T0 - timedelta(minutes=1), BD))
    assert late.source == "correction"

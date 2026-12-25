"""Value change history (#251, S3-53): `field_history.merge` is pure, so it is tested without a
database or an engine."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from zm_api.field_history import (
    MAX_ENTRIES,
    CorrectionRow,
    Reassignment,
    Start,
    Submission,
    ValueRow,
    merge,
)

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


def test_a_changed_starting_value_reads_as_a_change_and_a_kept_one_as_filled_in() -> None:
    """Issue 475: `launch_rent` opened with `loi_rent`'s latest value."""
    s1, s2 = uuid4(), uuid4()
    subs = {s1: Submission(BD, "bd_site_details"), s2: Submission(SUP, "launch_sup_verdict")}

    def launch(rent: int) -> list[tuple[object, object]]:
        rows = [
            ValueRow("loi_rent", 100, T0, s1),
            ValueRow("launch_rent", rent, T0 + timedelta(days=1), s2),
            ValueRow("loi_rent", 90, T0 + timedelta(days=2), s1),
        ]
        found = merge(rows, subs, [], [], {}, STEPS, starts={"launch_rent": "loi_rent"})
        return [(e.old, e.new) for e in found if e.field == "launch_rent"]

    assert launch(120) == [(100, 120)]
    assert launch(100) == [(None, 100)]


def test_a_busy_starting_field_does_not_crowd_out_the_fields_own_changes() -> None:
    """Greptile on #619: the limit is on the field asked about, not on the one it starts from."""
    rows = [ValueRow("loi_rent", 0, T0, uuid4()), ValueRow("launch_rent", 7, T0, uuid4())]
    rows += [
        ValueRow("loi_rent", n, T0 + timedelta(days=n), uuid4()) for n in range(1, MAX_ENTRIES + 2)
    ]
    starts = {"launch_rent": "loi_rent"}
    found = merge(rows, {}, [], [], {}, STEPS, starts=starts, only="launch_rent")
    assert [(e.field, e.old, e.new) for e in found] == [("launch_rent", 0, 7)]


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
    moves = [Reassignment("bd_fill", "owner", T0 + timedelta(milliseconds=400), SUP)]
    (e,) = merge(rows, {}, moves, [], {}, STEPS)
    assert (e.source, e.by, e.step, e.step_name) == ("reassign", SUP, "bd_fill", "Fill")


def test_a_null_submission_row_without_reassignment_is_a_correction() -> None:
    rows = [ValueRow("rent", 1, T0, None)]
    far = [Reassignment("bd_fill", "rent", T0 + timedelta(seconds=5), SUP)]
    (e,) = merge(rows, {}, far, [], LABELS, STEPS)
    assert (e.source, e.by, e.step) == ("correction", None, None)


def test_a_reassignment_of_another_field_is_not_credited() -> None:
    rows = [ValueRow("owner", "u2", T0, None)]
    other = [Reassignment("bd_fill", "rent", T0, SUP)]
    (e,) = merge(rows, {}, other, [], {}, STEPS)
    assert e.source == "correction"


def test_call_activity_copies_of_a_value_are_not_changes() -> None:
    """A stage's `in`/`out variables="all"` rewrites every variable at its start and end."""
    s1 = uuid4()
    rows = [ValueRow("rule", "a", T0, s1)]
    subs = {s1: Submission(BD, "bd_fill")}

    def d(value: str, minute: int, activity: str) -> dict:
        return {
            "variableName": "rule",
            "value": value,
            "time": f"2026-10-18T10:{minute:02d}:00.000+0000",
            "activityInstanceId": f"{activity}:77",
        }

    copies = [d("a", 1, "stage1"), d("a", 1, "stage2"), d("b", 5, "bd_fill"), d("b", 9, "stage1")]
    found = merge(rows, subs, [], copies, {}, STEPS)
    assert [(e.source, e.old, e.new, e.step) for e in found] == [
        ("engine", "a", "b", "bd_fill"),
        ("submission", None, "a", "bd_fill"),
    ]


def test_an_engine_update_before_its_late_committed_submission_is_not_counted_twice() -> None:
    s1 = uuid4()
    rows = [ValueRow("outcome", "yes", T0 + timedelta(minutes=10), s1)]
    early = {"variableName": "outcome", "value": "yes", "time": "2026-10-18T09:00:00.000+0000"}
    found = merge(rows, {s1: Submission(BD, "bd_fill")}, [], [early], {}, STEPS)
    assert [e.source for e in found] == ["submission"]


def test_start_form_rows_are_start_by_the_creator() -> None:
    rows = [ValueRow("rent", 1, T0 + timedelta(milliseconds=300), None)]
    (e,) = merge(rows, {}, [], [], LABELS, STEPS, Start(T0, BD))
    assert (e.source, e.by, e.step, e.step_name) == ("start", BD, "start", "Start")
    (late,) = merge(rows, {}, [], [], LABELS, STEPS, Start(T0 - timedelta(minutes=1), BD))
    assert late.source == "correction"


def test_a_field_the_start_form_hides_is_hidden_even_if_a_task_form_shows_it() -> None:
    """The bug behind #266's 403: `deal_notes` is placed in a visible task section, so only the
    start form's own section hides it, which `tasks.hidden_fields` alone never sees."""
    from zm_api import cases, tasks
    from zm_compiler import compile
    from zm_schema import migrate

    from .test_tasks_unit import matrix_retail

    doc = matrix_retail()
    doc["fields"]["deal_notes"] = {"type": "textarea", "label": "Deal notes"}
    doc["forms"]["start"]["sections"].append(
        {
            "key": "deal",
            "title": "Deal",
            "hidden_below_level": {"department": "bd", "level": 2},
            "rows": [[{"field": "deal_notes"}]],
        }
    )
    doc["forms"]["bd_site_details"]["sections"].append(
        {"key": "deal_again", "title": "Deal", "rows": [[{"field": "deal_notes"}]]}
    )
    spec = compile(migrate(doc), "pilot-local").forms["start:store_launch"]
    form = {"schema": spec.schema, "layout": spec.layout}
    assert "deal_notes" not in tasks.hidden_fields({"forms": doc["forms"]}, {"legal": 1})
    assert "deal_notes" in cases.hidden_start_fields(form, {"legal": 1})
    assert "deal_notes" not in cases.hidden_start_fields(form, {"bd": 2})
    assert cases.hidden_start_fields(None, {"legal": 1}) == set()


def test_a_field_only_in_a_hidden_task_section_is_hidden() -> None:
    from zm_api import tasks

    from .test_tasks_unit import matrix_retail

    doc = matrix_retail()
    doc["fields"]["audit_notes"] = {"type": "textarea", "label": "Audit notes"}
    doc["forms"]["bd_site_details"]["sections"].append(
        {
            "key": "audit",
            "title": "Audit",
            "hidden_below_level": {"department": "bd", "level": 2},
            "rows": [[{"field": "audit_notes"}]],
        }
    )
    assert "audit_notes" in tasks.hidden_fields(doc, {"bd": 1})
    assert "audit_notes" not in tasks.hidden_fields(doc, {"bd": 2})


# --- `history` with a fake context: the visibility rules and the engine merge ------------------

import asyncio  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

from zm_api import cases, field_history, tasks  # noqa: E402
from zm_api.cases_routes import get_history  # noqa: E402
from zm_api.context import Preview  # noqa: E402
from zm_api.errors import Forbidden, NotFound  # noqa: E402

CASE_ID = uuid4()
WORKFLOW = {
    "fields": {"rent": {"label": "Monthly rent"}, "secret": {"label": "Secret"}},
    "flows": [
        {"key": "launch", "stages": [{"tasks": [{"id": "bd_fill", "name": "Fill"}]}]},
    ],
}


class _Rows(list):
    def one(self) -> SimpleNamespace:
        return self[0]

    def one_or_none(self) -> SimpleNamespace | None:
        return self[0] if self else None


class FakeConn:
    def __init__(self, tables: dict[str, list[SimpleNamespace]]) -> None:
        self.tables = tables

    async def execute(self, statement: object, params: object = None) -> _Rows:
        sql = str(statement)
        tables = {"missing_details": [], **self.tables}  # #424: none filled in, unless given
        for table, rows in tables.items():
            if f"from app.{table}" in sql:
                return _Rows(rows)
        raise AssertionError(sql)


class FakeDb:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn

    def connect(self) -> "FakeDb":
        return self

    async def __aenter__(self) -> FakeConn:
        return self.conn

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeOperaton:
    async def history_activities(self, instance: str) -> list[dict]:
        return [{"calledProcessInstanceId": "pi-stage"}, {}] if instance == "pi-main" else []

    async def history_detail(self, instance: str, name: str | None = None) -> list[dict]:
        if instance != "pi-stage":
            return []
        at = "2026-10-18T10:00:00.000+0000"
        return [
            {"variableName": "rent", "value": 5, "time": at, "activityInstanceId": "bd_fill:12"},
            {"variableName": "secret", "value": 1, "time": at},
            {"variableName": "unlisted", "value": 1, "time": at},
        ]


def world(monkeypatch: pytest.MonkeyPatch, *, found: bool = True, admits: bool = True):
    case = SimpleNamespace(
        id=CASE_ID, code="MX-1", flow="launch", release_version=1, process_instance_id="pi-main"
    )
    form = {"schema": {"properties": {"rent": {}, "secret": {}}}, "layout": []}
    release = SimpleNamespace(workflow=WORKFLOW, forms={"bd_fill": form})
    tables = {
        "releases": [release],
        "case_values": [
            SimpleNamespace(
                field="rent",
                value=1,
                at=T0,
                submission_id=None,
                correction_id=None,
                missing_details_id=None,
            ),
            SimpleNamespace(
                field="secret",
                value=2,
                at=T0,
                submission_id=None,
                correction_id=None,
                missing_details_id=None,
            ),
        ],
        "submissions": [],
        "value_corrections": [],
        "task_reassignments": [],
        "cases": [SimpleNamespace(created_at=T0, created_by=BD)],
        "users": [SimpleNamespace(id=BD, name="BD Manager")],
    }
    ctx = SimpleNamespace(db=FakeDb(FakeConn(tables)), operaton=FakeOperaton())

    async def list_tasks(*a: object, **k: object) -> list:
        return []

    async def person(conn: object, uid: object) -> SimpleNamespace:
        return SimpleNamespace(levels={"bd": 1}, roles=frozenset())

    async def by_code(conn: object, codes: list[str]) -> dict:
        return {"MX-1": case} if found else {}

    async def viewer(*a: object) -> SimpleNamespace:
        return SimpleNamespace(admits=lambda code: admits)

    async def hidden_now(conn: object, workflow: object, levels: object) -> set[str]:
        return {"secret"}

    monkeypatch.setattr(tasks, "list_tasks", list_tasks)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(cases, "viewer", viewer)
    monkeypatch.setattr(tasks, "hidden_now", hidden_now)
    return ctx


def test_history_of_an_unknown_or_out_of_scope_case_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch, found=False)
    with pytest.raises(NotFound):
        asyncio.run(field_history.history(ctx, BD, "MX-1", None))
    ctx = world(monkeypatch, admits=False)
    with pytest.raises(NotFound):
        asyncio.run(field_history.history(ctx, BD, "MX-1", None))


def test_history_of_a_field_outside_the_workflow_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    with pytest.raises(NotFound):
        asyncio.run(field_history.history(ctx, BD, "MX-1", "initiator"))


def test_history_of_a_hidden_field_is_403(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    with pytest.raises(Forbidden):
        asyncio.run(field_history.history(ctx, BD, "MX-1", "secret"))


def test_all_fields_drops_hidden_ones_and_merges_the_stage_instances_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = world(monkeypatch)
    found = asyncio.run(field_history.history(ctx, BD, "MX-1", None))
    assert {e.field for e in found} == {"rent"}  # `secret` hidden, `unlisted` is no field
    engine, start = found
    assert (engine.source, engine.new, engine.old, engine.step_name) == ("engine", 5, 1, "Fill")
    assert (start.source, start.by, start.by_name, start.step_name) == (
        "start",
        BD,
        "BD Manager",
        "Start",
    )
    one = asyncio.run(field_history.history(ctx, BD, "MX-1", "rent"))
    assert [e.field for e in one] == ["rent", "rent"]


def test_the_history_route_answers_empty_for_a_preview_and_wraps_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preview = Preview.of("legal", 1, "Legal L1")
    assert asyncio.run(get_history("MX-1", None, preview, None)).entries == []  # type: ignore[arg-type]
    ctx = world(monkeypatch)
    out = asyncio.run(get_history("MX-1", ctx, BD, "rent"))
    assert [(e.field, e.label, e.source) for e in out.entries] == [
        ("rent", "Monthly rent", "engine"),
        ("rent", "Monthly rent", "start"),
    ]


def test_a_field_set_to_what_it_already_was_is_no_change_even_empty_at_start() -> None:
    s1, s2 = uuid4(), uuid4()
    rows = [
        ValueRow("pe", None, T0, s1),  # unset -> null: nothing changed
        ValueRow("rent", 1, T0, s1),
        ValueRow("rent", 1, T0 + timedelta(days=1), s2),
    ]
    subs = {s1: Submission(BD, "bd_fill"), s2: Submission(SUP, "bd_fill")}
    found = merge(rows, subs, [], [], LABELS, STEPS)
    assert [(e.field, e.old, e.new) for e in found] == [("rent", None, 1)]


def test_a_correction_shows_who_and_why() -> None:
    s1 = uuid4()
    rows = [
        ValueRow("rent", 120000, T0, s1),
        ValueRow("rent", 12000, T0 + timedelta(days=1), None, 7),
    ]
    asha = uuid4()
    fixes = {7: CorrectionRow(asha, "Asha", "typo in LOI")}
    found = merge(rows, {s1: Submission(BD, "bd_site_details")}, [], [], LABELS, STEPS, None, fixes)
    new, first = found
    assert (new.source, new.by, new.by_name, new.reason) == (
        "correction",
        asha,
        "Asha",
        "typo in LOI",
    )
    assert (new.old, new.new, new.step) == (120000, 12000, None)
    assert first.source == "submission" and first.reason is None


def test_a_correction_next_to_a_reassign_stays_a_correction() -> None:
    asha = uuid4()
    rows = [ValueRow("owner", "u2", T0, None, 3)]
    moves = [Reassignment("bd_fill", "owner", T0 + timedelta(milliseconds=200), SUP)]
    (e,) = merge(rows, {}, moves, [], {}, STEPS, Start(T0, BD), {3: CorrectionRow(asha, None, "x")})
    assert (e.source, e.by, e.reason, e.step) == ("correction", asha, "x", None)
    # a correction row whose correction row is missing is still one, by nobody
    (e,) = merge(rows, {}, moves, [], {}, STEPS)
    assert (e.source, e.by, e.reason) == ("correction", None, None)


def test_history_reads_a_corrections_author_and_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = world(monkeypatch)
    tables = ctx.db.conn.tables
    later = T0 + timedelta(days=1)
    tables["case_values"].append(
        SimpleNamespace(
            field="rent",
            value=9,
            at=later,
            submission_id=None,
            correction_id=4,
            missing_details_id=None,
        )
    )
    tables["value_corrections"] += [
        SimpleNamespace(id=4, by_user=SUP, by_kind="client", reason="typo", name="Asha"),
        SimpleNamespace(id=5, by_user=uuid4(), by_kind="owner", reason="r", name=None),
    ]
    found = asyncio.run(field_history.history(ctx, BD, "MX-1", "rent"))
    fixed = next(e for e in found if e.source == "correction")
    assert (fixed.new, fixed.old, fixed.by, fixed.by_name, fixed.reason) == (
        9,
        5,  # the engine's update, an hour after the start
        SUP,
        "Asha",
        "typo",
    )


def test_filled_in_missing_details_credit_who_filled_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """#424: a value a missing-details request wrote reads as a submission of its step, by the
    person who filled it in."""
    ctx = world(monkeypatch)
    tables = ctx.db.conn.tables
    request = uuid4()
    tables["case_values"].append(
        SimpleNamespace(
            field="rent",
            value=9,
            at=T0 + timedelta(days=1),
            submission_id=None,
            correction_id=None,
            missing_details_id=request,
        )
    )
    tables["missing_details"] = [SimpleNamespace(id=request, done_by=SUP, step="bd_review")]
    found = asyncio.run(field_history.history(ctx, BD, "MX-1", "rent"))
    filled = next(e for e in found if e.new == 9)
    assert (filled.source, filled.by, filled.step) == ("submission", SUP, "bd_review")


def _loose(
    monkeypatch: pytest.MonkeyPatch, *, admin: bool = False, blocks: list | None = None
) -> SimpleNamespace:
    """The world, with `rent` on no form of its release and the case page drawing `blocks`."""
    ctx = world(monkeypatch)
    page = {"key": "c", "layout": "case", "flow": "launch", "regions": {"overview": blocks or []}}
    active = SimpleNamespace(workflow=WORKFLOW, ui={"pages": [page]})

    class Admin(_Rows):
        def scalar_one_or_none(self) -> bool:
            return admin

    async def active_release(conn: object) -> SimpleNamespace:
        return active

    execute = ctx.db.conn.execute

    async def answered(statement: object, params: object = None) -> _Rows:
        if "is_client_admin" in str(statement):
            return Admin()
        return await execute(statement, params)

    ctx.db.conn.execute = answered
    ctx.db.conn.tables["releases"] = [SimpleNamespace(workflow=WORKFLOW, forms={})]
    monkeypatch.setattr(field_history.releases, "active_release", active_release)
    return ctx


NAMING = {"block": "case_fields", "props": {"sections": ["_other"]}}
HEADER = {"block": "case_header", "props": {"fields": ["rent"]}}


@pytest.mark.parametrize(
    ("admin", "blocks", "seen"),
    [
        (False, [{"block": "case_fields"}], False),
        (True, [{"block": "case_fields"}], True),
        (False, [NAMING], True),
        (False, [HEADER], True),  # the page itself shows it to everyone
    ],
)
def test_the_history_of_a_value_on_no_form_follows_the_case_page(
    monkeypatch: pytest.MonkeyPatch, admin: bool, blocks: list, seen: bool
) -> None:
    ctx = _loose(monkeypatch, admin=admin, blocks=blocks)
    found = asyncio.run(field_history.history(ctx, BD, "MX-1", None))
    assert {e.field for e in found} == ({"rent"} if seen else set())
    if seen:
        assert asyncio.run(field_history.history(ctx, BD, "MX-1", "rent"))
    else:
        with pytest.raises(Forbidden):
            asyncio.run(field_history.history(ctx, BD, "MX-1", "rent"))

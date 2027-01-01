"""Case status and notifications (#231), API side, without the stack: a dict stands in for the
client's database (it answers the few statements the code issues); the rules are the real ones."""

import asyncio
import copy
import functools
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from zm_api import cases as cases_mod
from zm_api import cases_routes, comments, notifications, tasks
from zm_schema import WorkflowV1

CASE_ID, RAJ, ANA, TAL = (uuid.uuid4() for _ in range(4))
LABEL = "Vendor requested changes"
RAW = {
    "schema_version": 9,
    "org": {
        "departments": [
            {
                "key": "bd",
                "name": "BD",
                "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Lead"}],
            }
        ]
    },
    "flows": [
        {
            "key": "f",
            "name": "F",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"initiator": True}], "form": "start"},
            "statuses": [
                {"key": "vendor_changes", "label": LABEL},
                {"key": "signed", "label": "Signed"},
                {"key": "approved", "label": "Approved"},
            ],
            "stages": [
                {
                    "key": "s",
                    "name": "S",
                    "department": "bd",
                    "tasks": [
                        {
                            "id": "lc_signature",
                            "name": "LC signature",
                            "performer": {"department": "bd", "level": 1},
                            "sets_status": "signed",
                            "outcomes": [
                                {"id": "sign", "label": "Sign"},
                                {
                                    "id": "changes",
                                    "label": "Vendor changes",
                                    "sets_status": "vendor_changes",
                                },
                            ],
                        },
                        {
                            "id": "review",
                            "name": "Review",
                            "performer": {"department": "bd", "level": 1},
                            "approval": {
                                "chain": [
                                    {"approver": {"department": "bd", "level": 1}},
                                    {"approver": {"department": "bd", "level": 2}},
                                ],
                                "sets_status": {"approved": "approved"},
                            },
                        },
                    ],
                }
            ],
        }
    ],
    "fields": {"site": {"type": "text", "label": "Site"}},
    "forms": {"start": {"sections": [{"key": "a", "title": "A", "rows": [[{"field": "site"}]]}]}},
}
WORKFLOW = WorkflowV1.model_validate(RAW).model_dump(mode="json")
APPR_1, APPR_2 = "review__appr_bd_L1", "review__appr_bd_L2"


class Db:
    """`ctx.db` and its connection: the case's status row, the events outbox, the bell."""

    def __init__(self) -> None:
        self.case: dict[str, Any] = {"status_key": None, "status_label": None, "status_at": None}
        self.statuses: list[SimpleNamespace] = []  # app.case_statuses
        self.repairs: list[datetime] = []
        self.events: dict[str, dict[str, Any]] = {}
        self.committed: set[uuid.UUID] = set()
        self.task_key = "lc_signature"
        self.workflow = WORKFLOW
        self.notifications: list[dict[str, Any]] = []
        self.sql: list[str] = []

    def main(self) -> list[SimpleNamespace]:
        """The case's main statuses, oldest first."""
        return sorted((s for s in self.statuses if s.d is None), key=lambda s: (s.at, s.id))

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(query), params or {}
        self.sql.append(sql)
        if "from app.submissions s join app.cases" in sql:
            row = SimpleNamespace(
                flow_key="f",
                operaton_task_id="t1",
                task_def_key=self.task_key,
                workflow=self.workflow,
            )
            return SimpleNamespace(one_or_none=lambda: row)
        if "update app.cases set status_key" in sql:
            self.case.update(status_key=p["k"], status_label=p["l"], status_at=p["at"])
            return None
        if "insert into app.case_statuses" in sql:
            new_id = max((s.id for s in self.statuses), default=0) + 1
            self.statuses.append(SimpleNamespace(id=new_id, d=p["d"], key=p["k"], at=p["at"]))
            return None
        if "delete from app.case_statuses" in sql:
            self.statuses = [s for s in self.statuses if s.id not in p["ids"]]
            return None
        if "select id, key, at from app.case_statuses" in sql:
            return iter(self.main())
        if "select key, at from app.case_statuses" in sql:
            own = [s for s in self.statuses if s.d == p["d"]]
            last = max(own, key=lambda s: (s.at, s.id), default=None)
            return SimpleNamespace(one_or_none=lambda: last)
        if "from app.case_repairs" in sql:
            return iter(SimpleNamespace(at=at) for at in self.repairs)
        if "for no key update" in sql:
            return None
        if "insert into app.events" in sql:
            new = p["dedupe"] not in self.events
            self.events.setdefault(p["dedupe"], {**p, "id": len(self.events) + 1})
            return SimpleNamespace(scalar_one_or_none=lambda: 1 if new else None)
        if "set last_error" in sql:  # the step's cancelled submissions (issue 506): none
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
        if "update app.submissions" in sql:
            self.committed.add(p["id"])
            return SimpleNamespace()
        if "from app.notifications n" in sql and "count(*)" not in sql:
            rows = [
                n
                for n in self.notifications
                if n["user"] == p["u"] and (not p["unread"] or not n["read"])
            ]
            return SimpleNamespace(mappings=lambda: iter(rows[: p["n"]]))
        if "select count(*) from app.notifications" in sql:
            n = sum(1 for x in self.notifications if x["user"] == p["u"] and not x["read"])
            return SimpleNamespace(scalar_one=lambda: n)
        if "update app.step_drafts set ended_at" in sql:  # issue 478: nothing was saved
            return SimpleNamespace()
        if "update app.notifications set read_at" in sql:
            for n in self.notifications:
                if n["user"] == p["u"] and (p["ids"] is None or n["id"] in p["ids"]):
                    n["read"] = True
            return SimpleNamespace()
        raise AssertionError(sql)


def commit_with(
    monkeypatch: pytest.MonkeyPatch,
    db: Db,
    task_key: str,
    outcome: str | None,
    sub_id: Any = None,
    engine: Any = None,
) -> uuid.UUID:
    """`tasks.commit` of one decision on the fake database; the same submission id repeats it."""
    sub_id = sub_id or uuid.uuid4()
    db.task_key = task_key

    async def submission(conn: Any, where: str, value: Any) -> tasks.Submission:
        status = "committed" if value in db.committed else "completed"
        return tasks.Submission(
            id=value,
            case_id=CASE_ID,
            operaton_task_id="t1",
            form_key=task_key,
            release_version=1,
            values={},
            outcome=outcome,
            comment=None,
            status=status,  # type: ignore[arg-type]
            attempts=0,
            submitted_by=RAJ,
            idempotency_key="k",
        )

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "_submission", submission)
    monkeypatch.setattr(tasks, "_insert_values", nothing)
    monkeypatch.setattr(tasks, "_version_files", nothing)
    asyncio.run(tasks.commit(SimpleNamespace(db=db, operaton=engine), sub_id))
    return sub_id


def test_outcome_sets_status_shows_in_header_and_table(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Db()
    commit_with(monkeypatch, db, "lc_signature", "changes")
    # the outcome's status wins over the task's own ("signed")
    assert db.case["status_key"] == "vendor_changes"
    assert db.case["status_label"] == LABEL
    assert [e["kind"] for e in db.events.values()] == ["status_changed:vendor_changes"]
    # the case as the list and the detail read it, then as the API shows it
    case = tasks.Case(
        id=CASE_ID,
        code="MX-0001",
        flow="f",
        release_version=1,
        process_instance_id="p",
        created_at=datetime.now(UTC),
        status_key=db.case["status_key"],
        status_label=db.case["status_label"],
    )
    row = cases_mod.CaseRow(
        code=case.code,
        flow=case.flow,
        title="Site",
        status="open",
        stages=[],
        fields={},
        open_tasks=0,
        my_tasks=0,
        created_at=case.created_at,
        release_version=1,
        status_key=case.status_key,
        status_label=case.status_label,
    )
    shown = cases_routes.CaseRow(**cases_routes._row(row))
    assert (shown.status_key, shown.status_label) == ("vendor_changes", LABEL)
    # without an outcome of its own, the task's status applies
    commit_with(monkeypatch, db, "lc_signature", "sign")
    assert db.case["status_key"] == "signed"


@pytest.mark.parametrize(
    ("passed", "status", "kinds"),
    [
        ("lc_signature__ends_1", "small", ["rejected", "status_changed:small"]),
        ("lc_signature__ends_2", "vendor_changes", ["rejected", "status_changed:vendor_changes"]),
        ("another_event", "vendor_changes", ["status_changed:vendor_changes"]),
    ],
)
def test_a_route_that_ended_the_case_is_a_rejection(
    monkeypatch: pytest.MonkeyPatch, passed: str, status: str, kinds: list[str]
) -> None:
    """Issue 495: as a button that ends the case, once the engine says the route was taken; its own
    status wins over the button's."""
    raw = copy.deepcopy(RAW)
    raw["flows"][0]["statuses"].append({"key": "small", "label": "Too small"})
    when = {"field": "site", "op": "is_set"}
    raw["flows"][0]["stages"][0]["tasks"][0]["route"] = [
        {"when": when, "to": "review", "label": "On", "outcome": "changes"},
        {"when": when, "to": "@reject", "label": "Low", "outcome": "changes"}
        | {"sets_status": "small"},
        {"when": when, "to": "@close", "label": "Old", "outcome": "changes"},
    ]
    db = Db()
    db.workflow = WorkflowV1.model_validate(raw).model_dump(mode="json")

    class Engine:
        async def history_task(self, task_id: str) -> list[dict[str, Any]]:
            assert task_id == "t1"
            return [{"processInstanceId": "p1-s", "endTime": "2027-01-01T10:00:00.000+0000"}]

        async def history_activities(self, instance: str, kind: str) -> list[dict[str, Any]]:
            assert (instance, kind) == ("p1-s", "intermediateNoneThrowEvent")
            return [{"activityId": passed, "startTime": "2027-01-01T10:00:00.000+0000"}]

    commit_with(monkeypatch, db, "lc_signature", "changes", engine=Engine())
    assert db.case["status_key"] == status
    assert [e["kind"] for e in db.events.values()] == kinds
    # the rule rejected it, so whoever sent the step hears of it too; a button's press is their own
    by_a_person = {e["actor"] is not None for e in db.events.values()}
    assert by_a_person == {"rejected" not in kinds}


@pytest.mark.parametrize(
    ("passed", "kinds"),
    [(["09:00"], []), (["09:00", "10:00"], ["rejected"]), (["10:00"], ["rejected"])],
)
def test_a_pass_from_before_a_step_was_reopened_isnt_this_ones(
    monkeypatch: pytest.MonkeyPatch, passed: list[str], kinds: list[str]
) -> None:
    """Issue 552: its stage went on, as the others finish first, and the step was reopened."""
    raw = copy.deepcopy(RAW)
    low = {"when": {"field": "site", "op": "is_set"}, "to": "@reject_stage", "label": "Low"}
    low |= {"outcome": "changes", "others": "finish"}
    raw["flows"][0]["stages"][0]["tasks"][0]["route"] = [low]
    db = Db()
    db.workflow = WorkflowV1.model_validate(raw).model_dump(mode="json")

    class Engine:
        async def history_task(self, task_id: str) -> list[dict[str, Any]]:
            return [{"processInstanceId": "p1-s", "endTime": "2027-01-01T10:00:00.000+0000"}]

        async def history_activities(self, instance: str, kind: str) -> list[dict[str, Any]]:
            way = {"activityId": "lc_signature__ends_0"}
            return [way | {"startTime": f"2027-01-01T{at}:00.001+0000"} for at in passed]

    commit_with(monkeypatch, db, "lc_signature", "changes", engine=Engine())
    assert [e["kind"] for e in db.events.values() if e["kind"] == "rejected"] == kinds


@pytest.mark.parametrize(("to", "stage"), [("@reject_stage", True), ("@reject", None)])
def test_a_rejection_says_whether_only_its_stage_ended(
    monkeypatch: pytest.MonkeyPatch, to: str, stage: bool | None
) -> None:
    """Issue 552: the case goes on, so its people aren't told that it was rejected."""
    raw = copy.deepcopy(RAW)
    outcomes = raw["flows"][0]["stages"][0]["tasks"][0]["outcomes"]
    next(o for o in outcomes if o["id"] == "changes")["to"] = to
    db = Db()
    db.workflow = WorkflowV1.model_validate(raw).model_dump(mode="json")
    commit_with(monkeypatch, db, "lc_signature", "changes")
    [event] = [e for e in db.events.values() if e["kind"] == "rejected"]
    assert event["payload"].get("only_stage") is stage


def test_last_approval_emits_one_approved_event_and_earlier_steps_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Db()
    commit_with(monkeypatch, db, APPR_1, "approve")
    assert db.events == {} and db.case["status_key"] is None
    last = commit_with(monkeypatch, db, APPR_2, "approve")
    assert sorted(db.events) == [f"approved:{last}", f"status_changed:approved:{last}"]
    assert db.case["status_label"] == "Approved"
    # a rejection or a send back on any step has its own event
    commit_with(monkeypatch, db, APPR_1, "reject")
    commit_with(monkeypatch, db, APPR_1, "send_back")
    kinds = [e["kind"] for e in db.events.values()]
    assert kinds.count("rejected") == 1 and kinds.count("sent_back") == 1


def test_commit_twice_emits_once(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Db()
    sub = commit_with(monkeypatch, db, APPR_2, "approve")
    count = len(db.events)
    commit_with(monkeypatch, db, APPR_2, "approve", sub)  # the reconciler repeats the commit
    assert len(db.events) == count == 2

    # and the same event written again is a no-op
    async def again() -> bool:
        return await notifications.emit(db, "approved", CASE_ID, f"approved:{sub}")  # type: ignore[arg-type]

    assert asyncio.run(again()) is False


def test_an_older_status_never_overwrites_a_newer_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(WORKFLOW["flows"][0], "status_from", "last_change")
    db = Db()
    new, old = datetime(2026, 12, 5, 10, tzinfo=UTC), datetime(2026, 12, 5, 9, tzinfo=UTC)
    given = functools.partial(notifications.set_case_status, cast(Any, db), CASE_ID, WORKFLOW, "f")

    async def go() -> list[bool]:
        return [await given("a", "A", new, None), await given("b", "B", old, None)]

    assert asyncio.run(go()) == [True, False]
    assert db.case["status_key"] == "a"


def test_mention_creates_an_event() -> None:
    db = Db()

    class Conn(Db):
        async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
            if "insert into app.comments" in str(query):
                row = (7, CASE_ID, None, None, RAJ, "hi", [ANA, TAL], [], datetime.now(UTC), None)
                return SimpleNamespace(one=lambda: row)
            if "for no key update" in str(query):  # `tasks.hold_unarchived`
                return SimpleNamespace(one_or_none=lambda: SimpleNamespace(archived_at=None))
            return await super().execute(query, params)

    db = Conn()
    ctx = SimpleNamespace(db=db)
    case = SimpleNamespace(id=CASE_ID)
    row = asyncio.run(comments._insert(ctx, case, RAJ, "hi", None, [ANA, TAL, ANA], []))  # type: ignore[arg-type]
    assert row.id == 7
    assert sorted(db.events) == sorted([f"mentioned:7:{ANA}", f"mentioned:7:{TAL}"])
    assert {e["kind"] for e in db.events.values()} == {"mentioned"}
    assert all(e["actor"] == RAJ for e in db.events.values())


def bell(db: Db, *, read: bool = False, user: uuid.UUID = ANA, n: int = 1) -> None:
    for _ in range(n):
        db.notifications.append(
            {
                "id": len(db.notifications) + 1,
                "user": user,
                "title": "t",
                "link": "/cases/MX-0001",
                "case_code": "MX-0001",
                "at": datetime.now(UTC),
                "read": read,
            }
        )


def test_bell_count_and_mark_all_read() -> None:
    db = Db()
    bell(db, n=3)
    bell(db, user=TAL, n=2)
    ctx = SimpleNamespace(db=db)

    async def go() -> tuple[int, int, int, int]:
        before = await notifications.unread_count(ctx, ANA)  # type: ignore[arg-type]
        await notifications.mark_read(ctx, ANA, [1])  # type: ignore[arg-type]
        one = await notifications.unread_count(ctx, ANA)  # type: ignore[arg-type]
        await notifications.mark_read(ctx, ANA, None)  # type: ignore[arg-type]
        listed = await notifications.listed(ctx, ANA, unread=True)  # type: ignore[arg-type]
        return before, one, await notifications.unread_count(ctx, ANA), len(listed)  # type: ignore[arg-type]

    assert asyncio.run(go()) == (3, 2, 0, 0)
    # someone else's rows were never touched
    assert asyncio.run(notifications.unread_count(ctx, TAL)) == 2  # type: ignore[arg-type]


def test_case_list_filters_by_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """`list_cases` puts `?status_key=` into the SQL that reads the cases (before the cap)."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class Stop(Exception):
        pass

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
            if "from app.cases where" in str(query):
                seen.append((str(query), params or {}))
                raise Stop
            return SimpleNamespace()

    async def inbox(*a: Any, **k: Any) -> list:
        return []

    async def person(*a: Any, **k: Any) -> Any:
        return SimpleNamespace(levels={})

    async def viewer(*a: Any, **k: Any) -> Any:
        return SimpleNamespace(scope="all", seen=set())

    monkeypatch.setattr(tasks, "list_tasks", inbox)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases_mod, "viewer", viewer)
    ctx = SimpleNamespace(db=SimpleNamespace(connect=lambda: Conn()))
    with pytest.raises(Stop):
        asyncio.run(cases_mod.list_cases(ctx, RAJ, None, None, "vendor_changes"))  # type: ignore[arg-type]
    sql, params = seen[0]
    assert "status_key = :sk" in sql and params["sk"] == "vendor_changes"


@pytest.mark.parametrize(
    ("status_from", "main"),
    [("highest_rank", "signed"), ("per_department", "signed"), ("last_change", "vendor_changes")],
)
def test_a_lower_status_set_later_shows_only_as_the_last_change(
    monkeypatch: pytest.MonkeyPatch, status_from: str, main: str
) -> None:
    """Issue 465: `statuses` is the rank, and each department's own status is always its last."""
    monkeypatch.setitem(WORKFLOW["flows"][0], "status_from", status_from)
    db = Db()
    commit_with(monkeypatch, db, "lc_signature", "sign")
    later = commit_with(monkeypatch, db, "lc_signature", "changes")
    assert db.case["status_key"] == main
    assert (db.statuses[-1].d, db.statuses[-1].key) == ("bd", "vendor_changes")
    # the notice goes when what the case shows changed
    said = f"status_changed:vendor_changes:{later}" in db.events
    assert said is (status_from != "highest_rank")
    db.repairs.append(datetime.now(UTC))  # moved back or reopened
    commit_with(monkeypatch, db, "lc_signature", "changes")
    assert db.case["status_key"] == "vendor_changes"


DAY = datetime(2026, 1, 1, tzinfo=UTC)


def given(
    db: Db, flow: dict[str, Any], *sets: tuple[str, int], department: str = "bd"
) -> list[bool]:
    """Each status set on its day of 2026, in the order they are read: whether it shows."""
    doc = copy.deepcopy(WORKFLOW)
    doc["flows"][0].update(flow)

    async def go() -> list[bool]:
        return [
            await notifications.set_case_status(
                cast(Any, db), CASE_ID, doc, "f", key, key, DAY + timedelta(days=day), department
            )
            for key, day in sets
        ]

    return asyncio.run(go())


RANKED: dict[str, Any] = {"status_from": "highest_rank"}


def days(db: Db) -> list[tuple[str, int]]:
    return [(s.key, (s.at - DAY).days) for s in db.main()]


def test_a_status_read_late_from_before_a_repair_doesnt_come_back() -> None:
    db = Db()
    db.repairs.append(DAY + timedelta(days=10))
    assert given(db, RANKED, ("vendor_changes", 11), ("approved", 9)) == [True, False]
    assert db.case["status_key"] == "vendor_changes"
    assert given(db, RANKED, ("signed", 12)) == [True]  # nor does it hold a later one back
    assert days(db) == [("approved", 9), ("vendor_changes", 11), ("signed", 12)]


def test_a_status_read_late_counts_from_when_it_was_set() -> None:
    """Approved on day 30 is read after a lower one of day 31, which it outranks: a KPI of day 30
    counts it, and one of day 31 too."""
    db = Db()
    assert given(db, RANKED, ("signed", 31), ("approved", 30)) == [True, True]
    assert (db.case["status_key"], db.case["status_at"]) == ("approved", DAY + timedelta(days=30))
    assert days(db) == [("approved", 30)]
    # a lower one read late was still what the case showed until then
    assert given(db, RANKED, ("vendor_changes", 20)) == [False]
    assert db.case["status_key"] == "approved"
    assert days(db) == [("vendor_changes", 20), ("approved", 30)]
    last = Db()
    changed = given(last, {"status_from": "last_change"}, ("signed", 31), ("approved", 30))
    assert changed == [True, False] and last.case["status_key"] == "signed"
    assert days(last) == [("approved", 30), ("signed", 31)]


SIDE_BY_SIDE: dict[str, Any] = {"status_from": "per_department"}


def test_side_by_side_only_a_department_s_new_status_is_a_change() -> None:
    """Issue 465: read late, a status its department has since replaced is history, not news."""
    db = Db()
    sets = [("signed", 2), ("vendor_changes", 1), ("signed", 3), ("vendor_changes", 4)]
    assert given(db, SIDE_BY_SIDE, *sets) == [True, False, False, True]
    own = [(s.key, (s.at - DAY).days) for s in db.statuses if s.d == "bd"]
    assert own == sets  # each is kept
    # set at the same moment, the one read last shows
    assert given(db, SIDE_BY_SIDE, ("signed", 4)) == [True]


def test_side_by_side_departments_dont_hide_each_other_s_changes() -> None:
    db = Db()
    assert given(db, SIDE_BY_SIDE, ("approved", 5)) == [True]
    # lower than bd's and set before it, but legal's first
    assert given(db, SIDE_BY_SIDE, ("signed", 3), department="legal") == [True]
    # a late one the case's main status becomes is still not what legal shows
    late = Db()
    assert given(late, SIDE_BY_SIDE, ("signed", 5)) == [True]
    assert given(late, SIDE_BY_SIDE, ("approved", 4)) == [False]
    assert late.case["status_key"] == "approved"


def test_a_status_is_the_department_doing_the_work() -> None:
    raw = copy.deepcopy(RAW)
    raw["org"]["departments"].append(
        {"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "Exec"}]}
    )
    sign, review = raw["flows"][0]["stages"][0]["tasks"]
    sign["performer"] = {"department": "legal", "level": 1}
    review["performer"] = {"initiator": True}
    doc = WorkflowV1.model_validate(raw).model_dump(mode="json")
    whose = functools.partial(notifications.department_of, doc, "f")
    assert whose("lc_signature") == "legal"
    assert whose("review") == whose(APPR_2) == "bd"  # no department does it: its stage's

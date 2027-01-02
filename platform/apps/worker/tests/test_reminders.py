"""Due-soon reminders (#219): a frozen clock, a mock engine and a mail sink; no database."""

import asyncio
import copy
import json
import os
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import outbox, pauses, releases
from zm_schema.versioning import upgrade
from zm_worker import reminders

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
CASE_ID = uuid.uuid4()
WORKFLOW = {
    "schema_version": 2,
    "org": {"departments": [{"key": "bd", "name": "BD", "levels": [{"n": 1, "name": "Exec"}]}]},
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
                            "sla": {"due": "P2D", "remind": ["PT4H"]},
                        }
                    ],
                }
            ],
        }
    ],
    "fields": {"site": {"type": "text", "label": "Site"}},
    "forms": {"start": {"sections": [{"key": "a", "title": "A", "rows": [[{"field": "site"}]]}]}},
}


class Db:
    """`ctx.db`: the claim table and who sits in which group."""

    def __init__(self) -> None:
        self.claims: set[tuple[str, str]] = set()
        self.unsent: dict[tuple[str, str], dict[str, Any]] = {}
        self.members = {"bd__L1": ["ana@x.test", "ben@x.test"]}
        self.active_user = {"u1": "ana@x.test"}
        self.events: dict[str, dict[str, Any]] = {}

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(query), params or {}
        if "insert into app.sla_notices" in sql:
            key = (p["t"], p["k"])
            new = key not in self.claims
            if "who" in p:  # an unsent mail, no claim
                if new or p["mine"]:
                    self.claims.discard(key)
                    self.unsent[key] = p
                return None
            self.claims.add(key)
            self.unsent.pop(key, None)
            return SimpleNamespace(first=lambda: (1,) if new else None)
        if "tried_at is distinct from" in sql:
            self.unsent = {k: m for k, m in self.unsent.items() if m["now"] == p["now"]}
            return None
        if "delete from app.sla_notices" in sql:
            self.claims.discard((p["t"], p["k"]))
            return SimpleNamespace()
        if "from app.cases where code" in sql:
            case = {
                "id": CASE_ID,
                "code": "T-001",
                "flow": "f",
                "release_version": 1,
                "process_instance_id": "p1",
                "created_at": NOW,
                "started_version": 1,
                "status_key": None,
                "status_label": None,
            }
            return SimpleNamespace(mappings=lambda: iter([case]))
        if "insert into app.events" in sql:
            new = p["dedupe"] not in self.events
            self.events.setdefault(p["dedupe"], p)
            return SimpleNamespace(scalar_one_or_none=lambda: 1 if new else None)
        if "from app.holidays" in sql:  # issue 257: none
            return SimpleNamespace(all=lambda: [])
        if "app.sla_adjusted" in sql:  # issue 522: nothing recorded
            return SimpleNamespace(all=list)
        if "select dedupe from app.events" in sql:
            return [SimpleNamespace(dedupe=k) for k in p["keys"] if k in self.events]
        if "app.memberships" in sql:
            rows = [(e.split("@")[0], e) for e in self.members[f"{p['a']}__L{p['b']}"]]
        else:
            rows = [(p["a"], self.active_user[p["a"]])]
        return SimpleNamespace(all=lambda: rows)


class Engine:
    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        self.tasks, self.queries = tasks, []

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append(query)
        # as Operaton's `active=true`: no suspended task (a held case's, issue 220)
        return [t for t in self.tasks if not (query.get("active") and t.get("suspended"))]

    async def get_task(self, task_id: str) -> dict[str, Any]:
        return next(t for t in self.tasks if t["id"] == task_id)

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return [{"groupId": "bd__L1", "type": "candidate"}]

    async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": i, "businessKey": "T-001"} for i in ids]


def with_remind(*windows: str) -> dict[str, Any]:
    """WORKFLOW with the task's reminder windows replaced."""
    wf = copy.deepcopy(WORKFLOW)
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"]["remind"] = list(windows)
    return wf


def due_in(**kw: float) -> str:
    return (NOW + timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def task(**kw: Any) -> dict[str, Any]:
    return {
        "id": "t1",
        "name": "Check",
        "taskDefinitionKey": "check",
        "processInstanceId": "p1",
        **kw,
    }


def run(
    db: Db,
    tasks: list[dict[str, Any]],
    fail: list[bool] | None = None,
    mailed: bool = True,
    stage: str = "live",
    client_pauses: Any = (),
) -> tuple[Counter[str], list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def resend(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if fail and fail.pop(0):
            return httpx.Response(500)
        return httpx.Response(200, json={"id": "e"})

    async def go() -> Counter[str]:
        ctx = SimpleNamespace(
            db=db, operaton=Engine(tasks), client=SimpleNamespace(slug="p", stage=stage)
        )
        if not mailed:
            return await reminders.send(ctx, None, now=NOW)
        async with httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail:
            return await reminders.send(ctx, mail, now=NOW, client_pauses=client_pauses)

    return asyncio.run(go()), sent


def release_of(by_definition: dict[str, tuple[int, dict[str, Any]]]) -> Any:
    """A stand-in for `releases.release_for_task`: process definition id -> (version, workflow);
    any other definition is release 1 of WORKFLOW. Counts its lookups in `.calls`."""

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        lookup.calls += 1  # type: ignore[attr-defined]
        version, workflow = by_definition.get(definition, (1, WORKFLOW))
        return SimpleNamespace(version=version, workflow=workflow)

    lookup.calls = 0  # type: ignore[attr-defined]
    return lookup


@pytest.fixture(autouse=True)
def mail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(releases, "release_for_task", release_of({}))
    monkeypatch.setenv("EMAIL_FROM", "Z <noreply@x.test>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.x.test")


def test_a_due_soon_task_is_reminded_once_across_two_passes() -> None:
    db = Db()
    soon = [task(due=due_in(hours=3))]
    first, sent = run(db, soon)
    assert first == Counter(reminded=1) and len(sent) == 2  # both members of bd__L1
    assert list(db.events) == ["due_soon:t1:14400"]  # #231: the bell hears of it once
    second, sent2 = run(db, soon)
    assert second == Counter() and sent2 == []
    # outside the 4 h window, or already due: nothing
    assert run(Db(), [task(due=due_in(hours=5))])[0] == Counter()
    assert run(Db(), [task(due=due_in(hours=-1))])[0] == Counter()


def test_a_rehearsal_is_reminded_in_the_app_and_mails_nobody() -> None:
    """Issue 361: a rehearsal's people may have made-up addresses, or real ones a client admin
    added; neither gets a "Due soon" email. The bell still hears of it."""
    db = Db()
    soon = [task(due=due_in(hours=3))]
    out, sent = run(db, soon, stage="rehearsal")
    assert sent == [] and out == Counter(remind_suppressed=1)
    assert list(db.events) == ["due_soon:t1:14400"]
    assert run(db, soon, stage="rehearsal") == (Counter(), [])  # claimed: not counted again


def test_a_held_cases_task_is_not_reminded() -> None:
    held = [{**task(due=due_in(hours=3)), "suspended": True}]
    assert run(Db(), held) == (Counter(), [])


def test_a_failed_send_is_retried_next_pass() -> None:
    db = Db()
    soon = [task(due=due_in(hours=1))]
    first, _ = run(db, soon, fail=[False, True])
    assert first == Counter(remind_failed=1) and db.claims == set()
    [mail] = db.unsent.values()  # the owner's list says so, for the one who hasn't got it (#472)
    assert (mail["who"], mail["subject"]) == (["ben"], "Due soon: Check")
    assert mail["why"] == "The mail service answered 500"
    second, _ = run(db, soon)
    assert second == Counter(reminded=1) and len(db.claims) == 1 and db.unsent == {}


def test_a_reminder_no_longer_tried_leaves_the_unsent_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Db()
    run(db, [task(due=due_in(hours=1))], fail=[True])
    assert len(db.unsent) == 1
    monkeypatch.setitem(globals(), "NOW", NOW + timedelta(minutes=5))
    assert run(db, []) == (Counter(), []) and db.unsent == {}  # the step is done


def test_recipients_are_the_assignee_else_the_candidate_groups_members() -> None:
    _, sent = run(Db(), [task(due=due_in(hours=1), assignee="u1")])
    assert [m["to"] for m in sent] == [["ana@x.test"]]
    _, sent = run(Db(), [task(due=due_in(hours=1))])
    assert sorted(m["to"][0] for m in sent) == ["ana@x.test", "ben@x.test"]


def test_without_mail_the_event_is_emitted_and_the_email_waits() -> None:
    db = Db()
    soon = [task(due=due_in(hours=3))]
    assert run(db, soon, mailed=False)[0] == Counter()
    assert list(db.events) == ["due_soon:t1:14400"] and db.claims == set()  # nothing claimed
    [mail] = db.unsent.values()
    assert (mail["who"], mail["why"]) == (["ana", "ben"], None)
    done, sent = run(db, soon)  # once mail is configured the reminder goes out, once
    assert done == Counter(reminded=1) and len(sent) == 2 and len(db.events) == 1
    assert run(db, soon, mailed=False)[0] == Counter() and db.unsent == {}  # it went: it stays so
    held = Db()  # a rehearsal's mail is never owed to anyone
    run(held, soon, mailed=False, stage="rehearsal")
    assert held.unsent == {}


def test_each_task_is_reminded_by_the_windows_of_its_own_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup = release_of({"old": (1, with_remind("PT4H")), "new": (2, with_remind("PT1H"))})
    monkeypatch.setattr(releases, "release_for_task", lookup)
    # both are due in 2 h: inside release 1's 4 h window, outside release 2's 1 h window
    old = task(id="t-old", processDefinitionId="old", due=due_in(hours=2))
    new = task(id="t-new", processDefinitionId="new", due=due_in(hours=2))
    db = Db()
    first, _ = run(db, [old, new])
    assert first == Counter(reminded=1) and {t for t, _ in db.claims} == {"t-old"}
    # 40 min before the due: now release 2's window has opened too, and only the new task is left
    old, new = (dict(t, due=due_in(minutes=40)) for t in (old, new))
    second, _ = run(db, [old, new])
    assert second == Counter(reminded=1)
    assert db.claims == {("t-old", "remind:14400"), ("t-new", "remind:3600")}


def test_a_release_is_looked_up_once_per_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    lookup = release_of({})
    monkeypatch.setattr(releases, "release_for_task", lookup)
    run(Db(), [task(id=f"t{i}", due=due_in(hours=1), processDefinitionId="d") for i in range(3)])
    assert lookup.calls == 1  # type: ignore[attr-defined]


def test_a_working_day_reminder_counts_back_over_the_weekend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 257: 12 working hours before Monday 10:00 IST is Friday 22:00, not Sunday 22:00;
    the email shows the due time in the client's timezone."""
    wf = with_remind("PT12H")
    wf["org"]["calendar"] = {"timezone": "Asia/Kolkata", "weekly_off": ["sat", "sun"]}
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"]["count"] = "working"
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    # NOW is Saturday 5 Dec 2026 15:30 IST; due Monday 7 Dec 10:00 IST
    monday = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
    due = monday.strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    got, sent = run(Db(), [task(due=due, processDefinitionId="d")])
    assert got == Counter(reminded=1)
    assert "is due 07 Dec 2026 10:00 IST." in sent[0]["text"]
    # the same SLA counted in calendar time opens on Sunday 22:00: not yet
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"]["count"] = "calendar"
    assert run(Db(), [task(due=due, processDefinitionId="d")])[0] == Counter()


# ── issue 514: reminders after due, or counted from the step's opening ──


def reminding(*remind: Any, due: Any = "P2D") -> dict[str, Any]:
    wf = upgrade(with_remind())
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"] = {"due": due, "remind": list(remind)}
    return wf


def test_a_reminder_after_due_is_sent_once_as_overdue(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = reminding("PT4H", {"after": "P1D"})
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    db = Db()
    late = [task(due=due_in(hours=-25), processDefinitionId="d")]
    got, sent = run(db, late)
    assert got == Counter(reminded=1)  # the one before due is too late to send
    assert {m["subject"] for m in sent} == {"Overdue: Check"} and "was due" in sent[0]["text"]
    assert list(db.events) == ["due_soon:t1:due+86400"]
    assert run(db, late) == (Counter(), [])
    assert run(Db(), [task(due=due_in(hours=-23), processDefinitionId="d")])[0] == Counter()


def test_a_reminder_from_the_opening_needs_no_due(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = reminding({"after": "P1D", "from": "created"}, due=None)
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    opened = task(created=due_in(hours=-25), processDefinitionId="d")
    got, sent = run(Db(), [opened])
    assert got == Counter(reminded=1) and sent[0]["subject"] == "Reminder: Check"
    assert run(Db(), [{**opened, "created": due_in(hours=-23)}])[0] == Counter()


# ── issue 521: a hold that paused the clock ──

OF_INSTANCES = pauses.of_instances  # as it is, before `conftest` replaces it


def on_hold(
    monkeypatch: pytest.MonkeyPatch, code: str, *spans: tuple[datetime, datetime | None]
) -> None:
    async def of_client(*_: Any) -> dict[str, list[pauses.Pause]]:
        return {code: [pauses.Pause(*s) for s in spans]} if spans else {}

    monkeypatch.setattr(pauses, "of_client", of_client)
    monkeypatch.setattr(pauses, "of_instances", OF_INSTANCES)


def test_a_reminder_from_the_opening_waits_for_the_time_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wf = reminding({"after": "P1D", "from": "created"}, due=None)
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    opened = task(created=due_in(hours=-25), processDefinitionId="d")
    db = Db()
    on_hold(monkeypatch, "T-001", (NOW - timedelta(hours=20), NOW - timedelta(hours=10)))
    assert run(db, [opened])[0] == Counter()  # open for 15 hours of its own time
    assert run(db, [{**opened, "created": due_in(hours=-35)}])[0] == Counter(reminded=1)


def test_a_reminder_for_a_moment_inside_a_client_pause_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 732: 4 hours before a typed date, which a resume doesn't move, the client was paused.
    Any other due date moved, so its reminder's moment is a new one."""
    paused = [(NOW - timedelta(days=2), NOW - timedelta(minutes=30))]
    soon = [task(due=due_in(hours=3), processDefinitionId="d")]
    for due, pauses_, sent in (
        ({"field": "opening"}, paused, 0),
        ({"field": "opening"}, [(NOW - timedelta(days=9), NOW - timedelta(days=8))], 1),
        ("P2D", paused, 1),
    ):
        wf = reminding("PT4H", due=due)
        monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
        got = run(Db(), soon, client_pauses=pauses_)[0]
        assert got == Counter(reminded=sent) + Counter(), due


def test_a_case_still_resuming_is_not_reminded_and_a_sent_reminder_not_repeated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Db()
    soon = [task(due=due_in(hours=3))]
    # active, its due date not moved yet
    on_hold(monkeypatch, "T-001", (NOW - timedelta(days=2), None))
    assert run(db, soon) == (Counter(), [])
    on_hold(monkeypatch, "T-001")
    assert run(db, soon)[0] == Counter(reminded=1)
    on_hold(monkeypatch, "T-001", (NOW - timedelta(days=2), NOW))  # resumed since: already sent
    assert run(db, soon) == (Counter(), [])


def test_the_cases_of_all_open_steps_are_read_in_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    async def process_instances(self: Any, ids: list[str]) -> list[dict[str, Any]]:
        calls.append(ids)
        return [{"id": i, "businessKey": f"T-{i}"} for i in ids]

    monkeypatch.setattr(Engine, "process_instances", process_instances)
    db = Db()
    on_hold(monkeypatch, "T-old")
    steps = [task(id=f"t{i}", processInstanceId=f"p{i}", due=due_in(hours=9)) for i in range(9)]
    run(db, steps)
    assert calls == []  # no case was ever on hold
    on_hold(monkeypatch, "T-old", (NOW - timedelta(days=9), NOW - timedelta(days=8)))
    run(db, steps)
    assert calls == [[f"p{i}" for i in range(9)]]


@pytest.mark.integration
def test_an_unsent_reminder_is_in_the_owners_list_until_it_goes() -> None:
    """The statements themselves (#472), as the worker's own role on the isolation client's vault,
    and the list the console reads."""
    where = f"localhost:{os.environ.get('PG_ISO_PORT', 5434)}/postgres"
    password = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")
    task_id = f"t-{uuid.uuid4().hex}"
    to = f"{task_id}@x.test"

    def a_pass(status: int | None, at: datetime = NOW, *, due: str = due_in(hours=1)) -> list[Any]:
        """The unsent mails to `to` after a pass on a service that answers `status` (None: email
        isn't set up)."""

        async def go() -> list[Any]:
            db = create_async_engine(f"postgresql+asyncpg://zm_api:{password}@{where}")
            engine = Engine([task(id=task_id, due=due, assignee=str(user))])
            client = SimpleNamespace(slug="p", stage="live")
            ctx = SimpleNamespace(db=db, operaton=engine, client=client)
            answer = httpx.Response(status or 200, json={"message": "No such domain"})
            try:
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda _: answer)
                ) as mail:
                    await reminders.send(ctx, mail if status else None, now=at)
                async with db.connect() as conn:
                    found = await conn.execute(outbox._UNSENT, {"off": status is None, "n": 200})
                    return [(m.subject, m.send_error) for m in found if m.to == to]
            finally:
                await db.dispose()

        return asyncio.run(go())

    with psycopg.connect(f"postgresql://postgres:postgres@{where}", autocommit=True) as vault:
        (user,) = vault.execute(
            "insert into app.users (email, name, status) values (%s, 'Ana', 'active') returning id",
            [to],
        ).fetchone()  # type: ignore[misc]
        try:
            assert a_pass(None) == [("Due soon: Check", None)]
            refused = [("Due soon: Check", "The mail service answered 403: No such domain")]
            assert a_pass(403) == refused
            assert a_pass(403, NOW + timedelta(minutes=5)) == refused
            assert a_pass(200) == []
            assert a_pass(None) == []  # it went: it is never owed again
            vault.execute("delete from app.sla_notices where operaton_task_id = %s", [task_id])
            assert a_pass(403) == refused
            assert a_pass(403, NOW + timedelta(hours=2)) == []  # due by now: no longer tried
        finally:
            vault.execute("delete from app.sla_notices where operaton_task_id = %s", [task_id])
            vault.execute("delete from app.users where id = %s", [user])


@pytest.mark.parametrize("listens", [True, False])
def test_a_step_past_its_due_date_is_overdue_once(
    monkeypatch: pytest.MonkeyPatch, listens: bool
) -> None:
    """Issue 516: only in a flow that tells someone of it, so a published one makes no events."""
    wf = copy.deepcopy(WORKFLOW)
    del wf["flows"][0]["stages"][0]["tasks"][0]["sla"]["remind"]
    if listens:
        rule = {"on": "overdue", "to": "holders_manager", "channel": "in_app"}
        wf["flows"][0]["notify"] = [rule]

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=wf)

    monkeypatch.setattr(releases, "release_for_task", lookup)
    db = Db()
    run(db, [task(due=due_in(hours=1), assignee="u1")])
    assert db.events == {}  # not due yet
    late = [task(due=due_in(hours=-1), assignee="u1")]
    out, sent = run(db, late)
    assert (out["overdue"], sent) == (int(listens), [])
    assert run(db, late)[0]["overdue"] == 0
    assert list(db.events) == (["overdue:t1"] if listens else [])
    if listens:
        payload = db.events["overdue:t1"]["payload"]
        assert payload == {"users": ["u1"], "name": "Check", "holder": "u1"}


def test_a_case_still_resuming_is_not_overdue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issues 516 and 521: its due date is not moved yet."""
    wf = copy.deepcopy(WORKFLOW)
    wf["flows"][0]["notify"] = [{"on": "overdue", "to": "performer", "channel": "in_app"}]
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (1, wf)}))
    db, late = Db(), [task(due=due_in(hours=-1), assignee="u1", processDefinitionId="d")]
    on_hold(monkeypatch, "T-001", (NOW - timedelta(days=2), None))
    assert run(db, late)[0]["overdue"] == 0 and db.events == {}
    on_hold(monkeypatch, "T-001", (NOW - timedelta(days=2), NOW))
    assert run(db, late)[0]["overdue"] == 1

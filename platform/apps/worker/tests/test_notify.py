"""Notifications (#231), worker side: a dict stands in for the client's database (it answers the
statements `zm_worker.notify` issues), a fake engine for Operaton's history, a mail sink for Resend.
The rules and the delivery are the real ones."""

import asyncio
import copy
import json
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import (
    approval_requests,
    attention,
    cases,
    missing_approvals,
    missing_details,
    notifications,
    pauses,
    reassign,
    releases,
    tasks,
    unreachable,
)
from zm_api.errors import NotFound
from zm_schema import WorkflowV1
from zm_worker import notify

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
ANA, BEN, CFO, EXEC = (str(uuid.uuid4()) for _ in range(4))
RAW = {
    "schema_version": 9,
    "org": {
        "departments": [
            {
                "key": "bd",
                "name": "BD",
                "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Lead"}],
            }
        ],
        "roles": [{"key": "cfo", "name": "CFO"}],
    },
    "flows": [
        {
            "key": "f",
            "name": "F",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"initiator": True}], "form": "start"},
            "statuses": [{"key": "in_s", "label": "In S"}],
            "stages": [
                {
                    "key": "s",
                    "name": "S",
                    "department": "bd",
                    "sets_status": {"start": "in_s"},
                    "tasks": [
                        {
                            "id": "check",
                            "name": "Check",
                            "performer": {"department": "bd", "level": 1},
                            "sla": {
                                "due": "P2D",
                                "escalate": [
                                    {"after": "PT1H", "from": "created", "to": {"role": "cfo"}}
                                ],
                            },
                        }
                    ],
                }
            ],
        }
    ],
    "fields": {"site": {"type": "text", "label": "Site"}},
    "forms": {"start": {"sections": [{"key": "a", "title": "A", "rows": [[{"field": "site"}]]}]}},
}


def workflow(**flow: Any) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    raw["flows"][0].update(flow)
    return WorkflowV1.model_validate(raw).model_dump(mode="json")


class Db:
    """`ctx.db`: cases, the outbox, the notifications, people and the cursors."""

    def __init__(self, wf: dict[str, Any] | None = None) -> None:
        self.workflow = wf or workflow()
        self.case_id = uuid.uuid4()
        self.cases = [
            {
                "id": self.case_id,
                "code": "T-001",
                "flow_key": "f",
                "release_version": 1,
                "created_by": ANA,
                "process_instance_id": "p1",
                "status_key": None,
                "status_label": None,
                "status_at": None,
            }
        ]
        self.users = {
            ANA: {"email": "ana@x.test", "prefs": None},
            BEN: {"email": "ben@x.test", "prefs": None},
            CFO: {"email": "cfo@x.test", "prefs": None},
            EXEC: {"email": "exec@x.test", "prefs": None},
        }
        self.roles = {"cfo": [CFO]}
        self.levels = {("bd", 1): [EXEC]}
        self.admins = [BEN]  # the client admins (#423)
        self.managers: dict[str, str] = {}
        self.cursors = {
            s: NOW - timedelta(minutes=1) for s in notify.SOURCES
        }  # a worker that has run before
        self.events: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.statuses: list[Any] = []  # app.case_statuses
        self.question: Any = None  # a task's open question to a colleague

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.events]

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:  # noqa: C901
        sql, p = str(query), params or {}
        R = SimpleNamespace
        if "from app.event_cursors" in sql:
            return R(scalar_one_or_none=lambda: self.cursors.get(p["s"]))
        if "insert into app.event_cursors" in sql:
            self.cursors[p["s"]] = p["at"]
            return R()
        if "from app.cases c join lateral" in sql:
            rows = [{**c, "root": c["process_instance_id"]} for c in self.cases]
            return R(mappings=lambda: iter(r for r in rows if r["root"] in p["roots"]))
        if "from app.releases where version" in sql:
            return iter([R(version=1, workflow=self.workflow)])
        if "string_to_array(r.to_group" in sql:  # given to several people (issue 712)
            start = f"task_assigned:{p['t']}:several:"
            hit = [e for e in self.events if e["dedupe"].startswith(start)]
            return R(first=lambda: hit[0] if hit else None)
        if "select count(*) from app.events" in sql:
            who = [
                (e["task_id"], e["payload"].get("group"), e["payload"].get("user"))
                for e in self.events
                if e["kind"] == "escalated"
            ]
            return R(scalar_one=lambda: who.count((p["t"], p["g"], p["u"])))
        if "insert into app.events" in sql:
            if any(e["dedupe"] == p["dedupe"] for e in self.events):
                return R(scalar_one_or_none=lambda: None)
            self.events.append(
                {
                    "id": len(self.events) + 1,
                    "kind": p["kind"],
                    "case_id": p["case"],
                    "task_id": p["tid"],
                    "task_key": p["tkey"],
                    "stage": p["stage"],
                    "actor": p["actor"],
                    "payload": p["payload"],
                    "dedupe": p["dedupe"],
                    "at": p["at"] or NOW,
                    "processed_at": None,
                }
            )
            return R(scalar_one_or_none=lambda: len(self.events))
        if "update app.cases set status_key" in sql:
            case = next(c for c in self.cases if c["id"] == p["c"])
            case.update(status_key=p["k"], status_label=p["l"], status_at=p["at"])
            return R()
        if "insert into app.case_statuses" in sql:
            self.statuses.append(
                R(id=len(self.statuses), case=p["c"], d=p["d"], key=p["k"], at=p["at"])
            )
            return R()
        if "select id, key, at from app.case_statuses" in sql:
            mine = [s for s in self.statuses if s.case == p["c"] and s.d is None]
            return iter(sorted(mine, key=lambda s: s.at))
        if "select key, at from app.case_statuses" in sql:
            own = [s for s in self.statuses if s.case == p["c"] and s.d == p["d"]]
            return R(one_or_none=lambda: max(own, key=lambda s: (s.at, s.id), default=None))
        if "from app.case_repairs" in sql or "for no key update" in sql:
            return iter(())
        if "from app.events where processed_at is null" in sql:
            rows = [e for e in self.events if e["processed_at"] is None]
            return R(mappings=lambda: iter(rows))
        if "from app.cases where archived_at is null and id = any" in sql:
            return R(mappings=lambda: iter(c for c in self.cases if c["id"] in p["ids"]))
        if "update app.events set processed_at" in sql:
            next(e for e in self.events if e["id"] == p["id"])["processed_at"] = NOW
            return R()
        if "reports_to" in sql:
            return R(scalar_one_or_none=lambda: self.managers.get(p["a"]))
        if "app.memberships" in sql:
            who = self.levels.get((p["a"], p["b"]), [])
            return R(all=lambda: [(u, self.users[u]["email"]) for u in who])
        if "app.role_holders" in sql:
            return R(all=lambda: [(u, self.users[u]["email"]) for u in self.roles.get(p["a"], [])])
        if "u.is_client_admin" in sql:
            return R(all=lambda: [(u, self.users[u]["email"]) for u in self.admins])
        if "u.id::text = :a" in sql:
            return R(
                all=lambda: [(p["a"], self.users[p["a"]]["email"])] if p["a"] in self.users else []
            )
        if "from app.case_pauses" in sql:
            return R(all=lambda: [])
        if "from app.holidays" in sql:
            return R(all=lambda: [])
        if "select id, name from app.users" in sql:
            named = [R(id=u, name=v["email"].split("@")[0].title()) for u, v in self.users.items()]
            return iter(r for r in named if r.id in map(str, p["ids"]))
        if "select owner, delegate from app.task_delegations" in sql:
            return R(first=lambda: self.question)
        if "update app.task_delegations" in sql:
            ended, self.question = self.question, None
            row = R(
                operaton_task_id="t1", task_def_key="check", delegate=ended.delegate, kind="ask"
            )
            return R(all=lambda: [row])
        if "insert into app.notifications" in sql:
            key = (p["event"], p["user"], p["channel"])
            if all((n["event"], n["user"], n["channel"]) != key for n in self.notifications):
                self.notifications.append(
                    {
                        "id": len(self.notifications) + 1,
                        "event": p["event"],
                        "user": p["user"],
                        "channel": p["channel"],
                        "case": p["case"],
                        "title": p["title"],
                        "link": p["link"],
                        "sent_at": None,
                    }
                )
            return R()
        if "update app.notifications n set sent_at = now()" in sql:
            rows = []
            for n in self.notifications:
                if n["channel"] == "email" and n["sent_at"] is None:
                    n["sent_at"] = NOW
                    user = self.users[n["user"]]
                    off = user["prefs"] == "off"
                    away = next(c for c in self.cases if c["id"] == n["case"]).get("archived_at")
                    n["suppressed_at"] = NOW if (p["rehearsal"] or away) and not off else None
                    rows.append({**n, "email": user["email"], "pref": user["prefs"]})
            return R(mappings=lambda: iter(rows))
        if "set sent_at = null" in sql:
            row = next(n for n in self.notifications if n["id"] == p["id"])
            row.update(sent_at=None, send_error=p["why"])
            return R()
        raise AssertionError(sql)


class Engine:
    """Operaton's history, as it answers whatever is asked (the worker re-reads an overlap)."""

    def __init__(self) -> None:
        self.tasks: list[dict[str, Any]] = []
        self.started: list[dict[str, Any]] = []
        self.finished: list[dict[str, Any]] = []
        self.links: list[dict[str, Any]] = []
        self.dropped: list[dict[str, Any]] = []
        self.handed: list[tuple[str, str | None]] = []
        self.completed: list[dict[str, Any]] = []
        self.caught: list[dict[str, Any]] = []
        self.unmet: list[dict[str, Any]] = []
        self.passed: list[dict[str, Any]] = []
        self.late: list[dict[str, Any]] = []
        self.logged: list[dict[str, Any]] = []
        self.open: dict[str, dict[str, Any]] = {}

    async def history_tasks_started_after(self, at: datetime) -> list[dict[str, Any]]:
        return self.tasks

    async def history_activities_after(self, **kw: Any) -> list[dict[str, Any]]:
        if kw.get("started_after"):
            return self.started
        if kw.get("activity_id") == "completed_end":
            return self.completed
        if kw.get("activity_type") == "boundaryError":
            return self.caught
        if kw.get("activity_type") == "intermediateNoneThrowEvent":
            return self.unmet
        if kw.get("activity_type") == "boundaryTimer":
            return self.late
        return self.finished

    async def history_activities(self, instance_id: str, kind: str) -> list[dict[str, Any]]:
        return self.passed

    async def history_ended_externally_after(self, at: datetime) -> list[dict[str, Any]]:
        return []

    async def identity_link_log_after(
        self, at: datetime, operation: str = "add"
    ) -> list[dict[str, Any]]:
        return self.links if operation == "add" else self.dropped

    async def history_task(self, task_id: str) -> list[dict[str, Any]]:
        return [t for t in self.tasks if t["id"] == task_id]

    async def history_tasks_of(self, instance_id: str, key: str) -> list[dict[str, Any]]:
        wanted = (instance_id, key)
        return [t for t in self.tasks if (t["processInstanceId"], t["taskDefinitionKey"]) == wanted]

    async def identity_link_log_of(self, task_id: str) -> list[dict[str, Any]]:
        return [x for x in self.logged if x["taskId"] == task_id]

    async def tasks_follow_up_before(self, at: datetime) -> list[dict[str, Any]]:
        return []

    async def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.open:
            raise NotFound("Not found")
        return self.open[task_id]

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return []

    async def hand(self, task_id: str, user_id: str | None) -> None:
        self.handed.append((task_id, user_id))


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def hist_task(task_id: str = "t1", **kw: Any) -> dict[str, Any]:
    base = {
        "id": task_id,
        "taskDefinitionKey": "check",
        "name": "Check",
        "assignee": None,
        "startTime": stamp(NOW - timedelta(minutes=30)),
        "rootProcessInstanceId": "p1",
        "processInstanceId": "c1",
    }
    return {**base, **kw}


def cycle(
    db: Db,
    engine: Engine,
    now: datetime = NOW,
    mail: bool = True,
    stage: str = "live",
    answer: tuple[int, dict[str, Any]] = (200, {"id": "e"}),
) -> tuple[Counter[str], list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def sink(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(answer[0], json=answer[1])

    async def go() -> Counter[str]:
        ctx = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p", stage=stage))
        if not mail:
            return await notify.send(ctx, None, now=now)
        async with httpx.AsyncClient(transport=httpx.MockTransport(sink)) as client:
            return await notify.send(ctx, client, now=now)

    return asyncio.run(go()), sent


@pytest.fixture(autouse=True)
def mail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_FROM", "Z <noreply@x.test>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.x.test")


def seed(db: Db, kind: str, **kw: Any) -> None:
    db.events.append(
        {
            "id": len(db.events) + 1,
            "kind": kind,
            "case_id": db.case_id,
            "task_id": None,
            "task_key": None,
            "stage": None,
            "actor": None,
            "payload": {},
            "dedupe": f"{kind}:{len(db.events)}",
            "at": NOW,
            "processed_at": None,
            **kw,
        }
    )


def test_approved_to_initiator_sends_exactly_one_email_across_two_cycles() -> None:
    db = Db()
    seed(db, "approved", actor=BEN)
    _, first = cycle(db, Engine())
    assert [json.loads(r.content)["to"] for r in first] == [["ana@x.test"]]
    assert first[0].headers["Idempotency-Key"] == f"zm-notify:{db.notifications[0]['id']}"
    assert "T-001" in json.loads(first[0].content)["subject"]
    _, second = cycle(db, Engine(), NOW + timedelta(minutes=1))
    assert second == []
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(ANA, "email")]


def test_escalation_to_role_cfo_notifies_the_cfo_in_app() -> None:
    db = Db()
    engine = Engine()
    engine.tasks = [hist_task()]
    link = {
        "id": "L9",
        "type": "candidate",
        "groupId": "role__cfo",
        "taskId": "t1",
        "assignerId": None,
        "time": stamp(NOW - timedelta(minutes=5)),
    }
    engine.links = [
        link,
        {**link, "id": "L1", "groupId": "bd__L1", "time": stamp(NOW - timedelta(minutes=30))},
        {**link, "id": "L2", "assignerId": "zm-service"},  # a change the API made
        {**link, "id": "L3", "time": stamp(NOW - timedelta(minutes=30))},  # at the task's creation
        {**link, "id": "L4", "groupId": "bd__L2"},  # a group the SLA doesn't escalate to
    ]
    cycle(db, engine)
    escalations = [e for e in db.events if e["kind"] == "escalated"]  # (and the task's own start)
    assert [e["dedupe"] for e in escalations] == ["escalated:t1:L9"]
    # issue 463: what the case's activity reads: when, which step, to whom
    (raised,) = escalations
    assert raised["at"] == NOW - timedelta(minutes=5) and raised["task_key"] == "check"
    assert (raised["payload"]["group"], raised["payload"]["action"]) == ("role__cfo", None)
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(CFO, "in_app")]
    cycle(db, engine, NOW + timedelta(minutes=1))  # the overlap re-reads it: nothing new
    assert db.kinds().count("escalated") == 1 and len(db.notifications) == 1


def test_an_escalation_that_gives_the_step_away_is_recorded_as_a_handover() -> None:
    """Issue 463: `action: reassign`, to a group and to the person who started the case."""
    wf = workflow()
    sla = wf["flows"][0]["stages"][0]["tasks"][0]["sla"]
    (late,) = sla["escalate"]
    sla["escalate"] = [{**late, "action": "reassign"}, {**late, "to": "initiator"}]
    db, engine = Db(wf), Engine()
    engine.tasks = [hist_task()]
    link = {"taskId": "t1", "assignerId": None, "time": stamp(NOW - timedelta(minutes=5))}
    engine.links = [
        {**link, "id": "L1", "type": "candidate", "groupId": "role__cfo"},
        {**link, "id": "L2", "type": "candidate", "userId": ANA},
    ]
    cycle(db, engine)
    raised = [e["payload"] for e in db.events if e["kind"] == "escalated"]
    assert [(p["group"], p["user"], p["action"]) for p in raised] == [
        ("role__cfo", None, "handover"),
        (None, ANA, None),
    ]


def test_the_same_target_added_first_and_handed_the_step_later() -> None:
    """Issue 463: listed in either order, the timer that fires second hands it over."""
    wf = workflow()
    sla = wf["flows"][0]["stages"][0]["tasks"][0]["sla"]
    sla["escalate"] = [
        {"after": "P3D", "to": {"role": "cfo"}, "action": "reassign"},
        {"after": "PT24H", "to": {"role": "cfo"}},
    ]
    db, engine = Db(wf), Engine()
    engine.tasks = [hist_task()]
    link = {"type": "candidate", "groupId": "role__cfo", "taskId": "t1", "assignerId": None}
    engine.links = [{**link, "id": "L1", "time": stamp(NOW - timedelta(minutes=5))}]
    cycle(db, engine)
    engine.links.append({**link, "id": "L2", "time": stamp(NOW - timedelta(seconds=30))})
    cycle(db, engine)
    raised = [e["payload"]["action"] for e in db.events if e["kind"] == "escalated"]
    assert raised == [None, "handover"]


def test_a_step_handed_over_by_hand_tells_everyone_it_went_to() -> None:
    """Issue 506: a level and those above it, each of its groups; never who handed it over."""
    asked: list[Any] = []

    async def recipients_for(ctx: Any, target: Any) -> list[tuple[str, str]]:
        asked.append(target)
        return [(f"u-{target['level']}", "x@y.z")]

    event = {
        "kind": "escalated",
        "task_id": "t1",
        "payload": {"groups": ["legal__L2", "legal__L3"], "label": "Legal L2", "reason": "x"},
    }
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(notify.reminders, "recipients_for", recipients_for)
        found = asyncio.run(notify._performer(SimpleNamespace(), event))  # type: ignore[arg-type]
    assert [uid for uid, _ in found] == ["u-2", "u-3"]
    assert asked == [{"department": "legal", "level": n} for n in (2, 3)]


def test_a_rehearsal_suppresses_mail_and_keeps_in_app() -> None:
    """#361: a rehearsal's people have made-up addresses; the mail is settled, never sent."""
    both = [
        {"on": "approved", "to": "initiator", "channel": "email"},
        {"on": "approved", "to": "initiator", "channel": "in_app"},
    ]
    db = Db(workflow(notify=both))
    seed(db, "approved", actor=BEN)
    out, sent = cycle(db, Engine(), stage="rehearsal")
    assert sent == []  # no Resend call
    assert out["email_suppressed"] == 1 and out["emailed"] == 0
    got = {(n["channel"], n["sent_at"], n.get("suppressed_at")) for n in db.notifications}
    assert got == {("in_app", None, None), ("email", NOW, NOW)}
    _, again = cycle(db, Engine(), NOW + timedelta(minutes=1), stage="rehearsal")
    assert again == []


def test_a_rehearsal_lists_no_mail_for_someone_who_switched_it_off() -> None:
    """Issue 361: the outbox shows what would have gone; mail switched off wouldn't have."""
    db = Db()
    db.users[ANA]["prefs"] = "off"
    seed(db, "approved", actor=BEN)
    out, sent = cycle(db, Engine(), stage="rehearsal")
    assert sent == [] and out["email_suppressed"] == 0 and out["email_skipped"] == 1
    assert (db.notifications[0]["sent_at"], db.notifications[0]["suppressed_at"]) == (NOW, None)


def test_a_rehearsals_outbox_fills_without_a_sender() -> None:
    """#472: what would have gone doesn't depend on email being set up."""
    db = Db()
    seed(db, "approved", actor=BEN)
    out, _ = cycle(db, Engine(), mail=False, stage="rehearsal")
    assert out["email_suppressed"] == 1 and db.notifications[0]["suppressed_at"] == NOW


def test_a_live_clients_mail_waits_without_a_sender() -> None:
    db = Db()
    seed(db, "approved", actor=BEN)
    cycle(db, Engine(), mail=False)
    assert db.notifications[0]["sent_at"] is None


def test_a_refused_mail_keeps_the_reason_and_goes_out_later() -> None:
    db = Db()
    seed(db, "approved", actor=BEN)
    refusal = (403, {"message": "The x.test domain is not verified"})
    out, _ = cycle(db, Engine(), answer=refusal)
    assert out["email_failed"] == 1
    assert (db.notifications[0]["sent_at"], db.notifications[0]["send_error"]) == (
        None,
        "The mail service answered 403: The x.test domain is not verified",
    )
    out, _ = cycle(db, Engine(), NOW + timedelta(minutes=1))
    assert out["emailed"] == 1 and db.notifications[0]["sent_at"] == NOW


def test_mail_that_fails_as_its_case_is_archived_never_goes() -> None:
    """The archive settles what isn't sent yet (issue 555), but not what is being sent."""
    db = Db()
    live = {**db.cases[0], "id": uuid.uuid4(), "code": "T-002"}
    db.cases.append(live)
    seed(db, "approved", actor=BEN)
    seed(db, "approved", actor=BEN, case_id=live["id"])
    out, _ = cycle(db, Engine(), answer=(500, {"message": "down"}))
    assert out["email_failed"] == 2 and [n["sent_at"] for n in db.notifications] == [None, None]
    db.cases[0]["archived_at"] = NOW
    out, sent = cycle(db, Engine(), NOW + timedelta(minutes=1))
    assert out["email_suppressed"] == out["emailed"] == 1
    assert ["T-002" in json.loads(r.content)["subject"] for r in sent] == [True]  # the live one's
    assert cycle(db, Engine(), NOW + timedelta(minutes=2))[1] == []


def test_a_live_client_mails_as_before() -> None:
    db = Db()
    seed(db, "approved", actor=BEN)
    out, sent = cycle(db, Engine(), stage="live")
    assert len(sent) == 1 and out["emailed"] == 1
    assert db.notifications[0]["suppressed_at"] is None


def test_email_off_still_gets_in_app() -> None:
    both = [
        {"on": "approved", "to": "initiator", "channel": "email"},
        {"on": "approved", "to": "initiator", "channel": "in_app"},
    ]
    db = Db(workflow(notify=both))
    db.users[ANA]["prefs"] = "off"
    seed(db, "approved", actor=BEN)
    _, sent = cycle(db, Engine())
    assert sent == []  # no mail for someone who switched it off
    kinds = {(n["channel"], n["sent_at"] is not None) for n in db.notifications}
    assert kinds == {("in_app", False), ("email", True)}  # the mail row is settled, not retried
    _, again = cycle(db, Engine(), NOW + timedelta(minutes=1))
    assert again == []


def test_stage_start_sets_status_unless_a_newer_api_status_exists() -> None:
    db = Db(workflow(status_from="last_change"))
    db.cases.append(
        {**db.cases[0], "id": uuid.uuid4(), "code": "T-002", "process_instance_id": "p2"}
    )
    db.cases[0].update(status_key="x", status_label="Newer", status_at=NOW)  # the API's, just now
    db.statuses.append(SimpleNamespace(id=0, case=db.case_id, d=None, key="x", at=NOW))
    engine = Engine()
    start = stamp(NOW - timedelta(minutes=10))
    engine.started = [
        {"id": "a1", "activityId": "call_s", "rootProcessInstanceId": "p1", "startTime": start},
        {"id": "a2", "activityId": "call_s", "rootProcessInstanceId": "p2", "startTime": start},
        {"id": "a3", "activityId": "call_other", "rootProcessInstanceId": "p2", "startTime": start},
    ]
    cycle(db, engine)
    assert db.cases[0]["status_key"] == "x"  # not overwritten by the late read
    assert (db.cases[1]["status_key"], db.cases[1]["status_label"]) == ("in_s", "In S")
    assert sorted(db.kinds()) == ["stage_started", "stage_started", "status_changed:in_s"]


@pytest.mark.parametrize(("newer", "told"), [(True, False), (False, True)])
def test_a_stage_start_read_late_tells_nobody_its_old_status(newer: bool, told: bool) -> None:
    """Issue 465, side by side: the step after it already gave the department a newer status."""
    db = Db(
        workflow(
            status_from="per_department",
            statuses=[{"key": "in_s", "label": "In S"}, {"key": "drawn", "label": "Drawn"}],
        )
    )
    at = NOW if newer else NOW - timedelta(minutes=20)
    db.statuses += [
        SimpleNamespace(id=i, case=db.case_id, d=d, key="drawn", at=at)
        for i, d in enumerate((None, "bd"))
    ]
    engine = Engine()
    start = stamp(NOW - timedelta(minutes=10))
    engine.started = [
        {"id": "a1", "activityId": "call_s", "rootProcessInstanceId": "p1", "startTime": start}
    ]
    cycle(db, engine)
    assert ("status_changed:in_s" in db.kinds()) is told
    assert db.statuses[-1].d == "bd" and db.statuses[-1].key == "in_s"  # its history has it


def test_default_rules_apply_when_notify_is_none() -> None:
    db = Db()
    assert db.workflow["flows"][0]["notify"] is None
    engine = Engine()
    engine.tasks = [hist_task(assignee=BEN)]
    seed(db, "rejected", actor=BEN)
    seed(db, "sent_back", actor=BEN)  # not in the defaults
    _, sent = cycle(db, engine)
    got = sorted((n["user"], n["channel"]) for n in db.notifications)
    # the assignee in the app (task_assigned), the initiator by mail (rejected)
    assert got == sorted([(BEN, "in_app"), (ANA, "email")])
    assert len(sent) == 1 and json.loads(sent[0].content)["to"] == ["ana@x.test"]
    # `[]` means none
    quiet = Db(workflow(notify=[]))
    engine.tasks = [hist_task(assignee=BEN)]
    seed(quiet, "rejected", actor=BEN)
    cycle(quiet, engine)
    assert quiet.notifications == []


def test_task_assigned_dedupes_across_overlapping_watermarks() -> None:
    db = Db()
    engine = Engine()
    engine.tasks = [hist_task(assignee=BEN, startTime=stamp(NOW - timedelta(seconds=30)))]
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))  # the 2-minute overlap sees the task again
    assert db.kinds() == ["task_assigned"] and db.events[0]["dedupe"] == "task_assigned:t1"
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(BEN, "in_app")]
    assert db.cursors["task_assigned"] == NOW + timedelta(minutes=1)


def test_an_approval_that_fell_back_tells_only_the_fallbacks_people() -> None:
    """Issue 503: a second `task_assigned` names the group it went to, not the step's candidates."""
    db, engine = Db(), Engine()
    engine.tasks = [hist_task(assignee=BEN)]
    seed(db, "task_assigned", task_id="t1", payload={"group": "role__cfo", "name": "Check"})
    cycle(db, engine)
    told = [(n["event"], n["user"], n["channel"]) for n in db.notifications]
    assert (1, CFO, "in_app") in told and [u for e, u, _ in told if e == 1] == [CFO]


def test_a_task_outside_any_process_is_skipped() -> None:
    db = Db()
    engine = Engine()
    standalone = hist_task("s1", assignee=BEN, rootProcessInstanceId=None, processInstanceId=None)
    engine.tasks = [standalone, hist_task(assignee=BEN)]
    cycle(db, engine)
    assert db.kinds() == ["task_assigned"] and db.events[0]["dedupe"] == "task_assigned:t1"


def test_in_app_due_soon_notifies_without_mail() -> None:
    rule = [{"on": "due_soon", "to": "initiator", "channel": "in_app"}]
    db = Db(workflow(notify=rule))
    seed(db, "due_soon", payload={"name": "Check"})
    _, sent = cycle(db, Engine(), mail=False)
    assert sent == [] and [(n["user"], n["channel"]) for n in db.notifications] == [(ANA, "in_app")]


def test_a_reopened_case_notifies_its_second_completion() -> None:
    db = Db()
    engine = Engine()
    end = {"id": "a1", "rootProcessInstanceId": "p1", "endTime": stamp(NOW)}
    engine.completed = [end]
    cycle(db, engine)
    engine.completed = [end, {**end, "id": "a2", "rootProcessInstanceId": "p1-again"}]
    db.cases[0]["process_instance_id"] = "p1-again"  # the case was reopened on a new instance
    cycle(db, engine, NOW + timedelta(minutes=1))
    cycle(db, engine, NOW + timedelta(minutes=2))  # re-reading either completes nothing new
    done = [e["dedupe"] for e in db.events if e["kind"] == "case_completed"]
    assert len(done) == 2 and len(set(done)) == 2


def test_a_rejected_case_tells_the_people_its_flow_names_once() -> None:
    """Issue 552: the boundary that caught the reject in the main process is one event, naming the
    stage; the same reject passing through a sub-flow is none. A close's is its own (issue 516)."""
    rule = [{"on": "case_rejected", "to": {"role": "cfo"}, "channel": "in_app"}]
    db = Db(workflow(notify=rule))
    engine = Engine()
    ids = {"rootProcessInstanceId": "p1", "processInstanceId": "p1", "endTime": stamp(NOW)}
    key = db.workflow["flows"][0]["stages"][0]["key"]
    engine.caught = [
        {"id": "b1", "activityId": f"rejected_{key}", "canceled": False, **ids},
        {"id": "b2", "activityId": f"rejected_{key}", "canceled": False, **ids}
        | {"processInstanceId": "sub-1"},
    ]
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))
    assert [(e["kind"], e["stage"]) for e in db.events] == [("case_rejected", key)]
    name = db.workflow["flows"][0]["stages"][0]["name"]
    told = [(n["user"], n["title"]) for n in db.notifications]
    assert told == [(CFO, f"T-001 was rejected in {name}")]


def test_a_case_its_failed_trigger_rejected_says_why_and_shows_its_status() -> None:
    """Issue 546: the `unmet_<stage>` event is the reject, with the stage's reason and business
    status; the `rejected_` boundary a sub-flow's then passes through adds nothing."""
    wf = copy.deepcopy(RAW)
    flow = wf["flows"][0]
    flow["statuses"] = [{"key": "dropped", "label": "Dropped"}]
    [first] = flow["stages"]
    stage = {"key": "next", "name": "Next", "department": "bd", "tasks": [], "after": ["s"]}
    stage["if_not_met"] = {"reason": "Not cleared", "sets_status": "dropped"}
    flow["stages"].append(stage)
    db = Db(
        WorkflowV1.model_validate(wf, context={"structural_only": True}).model_dump(mode="json")
    )
    engine = Engine()
    ids = {"rootProcessInstanceId": "p1", "processInstanceId": "p1", "endTime": stamp(NOW)}
    engine.unmet = [
        {"id": "u1", "activityId": f"unmet_{stage['key']}", **ids},
        {"id": "u2", "activityId": "another_event", **ids},
    ]
    engine.caught = [{"id": "b1", "activityId": f"rejected_{first['key']}", **ids}]
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))
    assert [(e["kind"], e["stage"]) for e in db.events] == [
        ("case_rejected", stage["key"]),
        ("status_changed:dropped", stage["key"]),
    ]
    assert db.events[0]["payload"] == {"reason": "Not cleared"}
    # the department whose stage couldn't start (issue 465)
    assert [(s.d, s.key) for s in db.statuses] == [(None, "dropped"), ("bd", "dropped")]


def test_a_case_a_steps_failed_trigger_rejected_says_why() -> None:
    """Issue 548: `<step>__unmet`, in the stage's own process."""
    wf = copy.deepcopy(RAW)
    flow = wf["flows"][0]
    flow["statuses"] = [{"key": "dropped", "label": "Dropped"}]
    [first] = flow["stages"]
    [task, *_] = first["tasks"]
    waits = {**task, "id": "waits", "after": [{"stage": "s", "step": task["id"]}]}
    waits["if_not_met"] = {"reason": "Not cleared", "sets_status": "dropped"}
    waits["performer"] = {"department": "legal", "level": 1}
    first["tasks"].append(waits)
    db = Db(
        WorkflowV1.model_validate(wf, context={"structural_only": True}).model_dump(mode="json")
    )
    engine = Engine()
    ids = {"rootProcessInstanceId": "p1", "processInstanceId": "p1-s", "endTime": stamp(NOW)}
    engine.unmet = [{"id": "u1", "activityId": "waits__unmet", **ids}]
    cycle(db, engine)
    assert [(e["kind"], e["stage"]) for e in db.events] == [
        ("case_rejected", first["key"]),
        ("status_changed:dropped", first["key"]),
    ]
    assert db.events[0]["payload"] == {"reason": "Not cleared"}
    # whoever does the step, not its stage's department (issue 465)
    assert [(s.d, s.key) for s in db.statuses] == [(None, "dropped"), ("legal", "dropped")]


def test_a_fired_watch_notifies_whom_it_names_once() -> None:
    """Issue 249: the watch's start event in history is one event, for the watch's recipients
    only (not the flow's rules)."""
    wf = copy.deepcopy(RAW)
    wf["fields"]["budget"] = {"type": "number", "label": "Budget"}
    wf["flows"][0]["stages"][0]["watch"] = [
        {
            "key": "big",
            "when": {"field": "budget", "op": "gt", "value": 5},
            "then": {"notify": [{"to": {"role": "cfo"}, "channel": "in_app"}]},
        }
    ]
    db = Db(WorkflowV1.model_validate(wf).model_dump(mode="json"))
    engine = Engine()
    start = stamp(NOW - timedelta(seconds=30))
    engine.started = [
        {
            "id": "w1",
            "activityId": "watch__big-start",
            "rootProcessInstanceId": "p1",
            "startTime": start,
        },
    ]
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))  # the overlap re-reads it: nothing new
    assert db.kinds() == ["watch_fired"] and db.events[0]["payload"] == {"watch": "big"}
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(CFO, "in_app")]
    assert db.notifications[0]["title"] == "T-001: Budget is more than 5"


def test_a_mention_opens_the_case_at_its_comment() -> None:
    """Issue 470: the notice names the comment, so the case page opens its thread there."""
    db = Db()
    seed(db, "mentioned", actor=BEN, payload={"user": CFO, "comment": 42})
    _, sent = cycle(db, Engine())
    code = db.cases[0]["code"]
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == [
        (CFO, "email"),
        (CFO, "in_app"),
    ]
    assert {n["link"] for n in db.notifications} == {f"/app/cases/{code}?comment=42"}
    assert f"https://app.x.test/app/cases/{code}?comment=42" in json.loads(sent[0].content)["text"]


def test_whoevers_answer_was_replaced_is_told_by_whom_and_where() -> None:
    """Issue 644: in the bell and by mail, and without either answer."""
    db = Db()
    seed(db, "answer_replaced", actor=BEN, payload={"user": CFO, "field": "Area"})
    cycle(db, Engine())
    code = db.cases[0]["code"]
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == [
        (CFO, "email"),
        (CFO, "in_app"),
    ]
    assert {n["title"] for n in db.notifications} == {f"Ben replaced your answer to Area ({code})"}
    assert {n["link"] for n in db.notifications} == {f"/app/cases/{code}"}


def test_a_submission_that_failed_later_tells_its_sender_and_opens_the_step() -> None:
    """Issue 739: whatever the flow's rules, in the bell and by mail."""
    db = Db()
    payload = {"user": CFO, "reason": "Dev has no manager set; ask your client admin"}
    seed(db, "submission_failed", task_id="t1", payload={**payload, "name": "Confirm"})
    cycle(db, Engine())
    code = db.cases[0]["code"]
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == [
        (CFO, "email"),
        (CFO, "in_app"),
    ]
    assert {n["title"] for n in db.notifications} == {
        f"Not sent: Confirm ({code}). Dev has no manager set; ask your client admin"
    }
    assert {n["link"] for n in db.notifications} == {f"/app/cases/{code}?tab=tasks&task=t1"}


def test_other_events_open_the_case() -> None:
    db = Db()
    seed(db, "approved", actor=BEN, payload={"comment": 42})
    cycle(db, Engine())
    assert {n["link"] for n in db.notifications} == {f"/app/cases/{db.cases[0]['code']}"}


def test_steps_no_one_can_take_reach_the_client_admins_in_the_bell_and_by_mail() -> None:
    """#423: the client admins, whatever the flow's rules, opening Needs attention."""
    db = Db()
    seed(db, unreachable.KIND, payload={"label": "Audit · L1", "steps": 3, "sites": 2})
    cycle(db, Engine())
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == [
        (BEN, "email"),
        (BEN, "in_app"),
    ]
    assert {n["title"] for n in db.notifications} == {"No one can take 3 steps: Audit · L1"}
    assert {n["link"] for n in db.notifications} == {notify.ATTENTION}


@pytest.mark.parametrize(
    ("payload", "title"),
    [
        ({"kind": "incident", "step": "Create vendor", "cases": 3}, "Create vendor didn't finish"),
        ({"kind": "incident", "stage": "Legal", "cases": 1}, "Legal couldn't start"),
        ({"kind": "unsaved", "step": "Sign", "cases": 1}, "Sign: its details weren't saved"),
        ({"kind": "refused", "step": "Sign", "cases": 1}, "Sign couldn't be sent"),
        (
            {"kind": "unheard", "step": "Contract", "cases": 1},
            "Contract: its case ended, but this one can't go on",
        ),
        ({"kind": "waiting", "stage": "Fit-out"}, "Fit-out waits for someone to start it"),
        *(
            ({"kind": "approval", "cause": cause, "step": "Check: L3 approval"}, title)
            for cause, title in {
                "to_choose": "Choose whom to ask: Check: L3 approval",
                "refused": "Check: L3 approval was refused",
                "nobody": "Nobody asked can decide it: Check: L3 approval",
                "late": "Still waiting: Check: L3 approval",
                "stuck": "Check: L3 approval can't be asked",
            }.items()
        ),
    ],
)
def test_a_stuck_case_reaches_the_client_admins_in_the_bell_and_by_mail(
    payload: dict[str, Any], title: str
) -> None:
    """Issue 756: what is stuck and where, opening Needs attention."""
    db = Db()
    seed(db, attention.STUCK, payload=payload)
    cycle(db, Engine())
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == [
        (BEN, "email"),
        (BEN, "in_app"),
    ]
    more = " and 2 more" if payload.get("cases") == 3 else ""
    assert {n["title"] for n in db.notifications} == {f"{title}: {db.cases[0]['code']}{more}"}
    assert {n["link"] for n in db.notifications} == {notify.ATTENTION}


def test_missing_details_reach_the_people_asked_and_open_the_request() -> None:
    """#424: the step's level and the people named, whatever the flow's rules, in the bell and by
    mail, opening the request's own page."""
    db = Db()
    payload = {"id": "r1", "fields": ["Fire NOC number"], "groups": ["bd__L1"], "users": [CFO]}
    seed(db, missing_details.OPENED, payload=payload)
    cycle(db, Engine())
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == sorted(
        [(EXEC, "email"), (EXEC, "in_app"), (CFO, "email"), (CFO, "in_app")]
    )
    code = db.cases[0]["code"]
    assert {n["title"] for n in db.notifications} == {f"Missing details: Fire NOC number ({code})"}
    assert {n["link"] for n in db.notifications} == {"/app/missing-details/r1"}


def test_a_missing_approval_reaches_the_people_asked_and_opens_it() -> None:
    """Issue 844: as missing details, and the request opens as a step does."""
    db = Db()
    payload = {"id": "r1", "name": "Check: L3 approval", "groups": ["bd__L1"], "users": [CFO]}
    seed(db, missing_approvals.OPENED, payload=payload)
    cycle(db, Engine())
    assert sorted((n["user"], n["channel"]) for n in db.notifications) == sorted(
        [(EXEC, "email"), (EXEC, "in_app"), (CFO, "email"), (CFO, "in_app")]
    )
    code = db.cases[0]["code"]
    assert {n["title"] for n in db.notifications} == {
        f"Approval missing: Check: L3 approval ({code})"
    }
    link = f"/app/cases/{code}?tab=tasks&task={approval_requests.PREFIX}r1"
    assert {n["link"] for n in db.notifications} == {link}


def test_a_withdrawn_question_reaches_only_the_colleague_in_the_bell() -> None:
    """#553: the step changed hands while a colleague was asked about it: they hear it in app,
    whatever the flow's rules, and nobody else does."""
    db = Db()
    seed(db, reassign.HELP_CANCELLED, payload={"user": CFO})
    cycle(db, Engine())
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(CFO, "in_app")]
    assert all("No longer needed" in n["title"] for n in db.notifications)


def test_who_gave_a_step_nobody_took_is_told_and_nobody_else() -> None:
    """Issue 712: whatever the flow's rules."""
    db = Db()
    seed(db, notifications.NOT_TAKEN, payload={"user": CFO, "name": "Costing"})
    cycle(db, Engine())
    told = {(n["user"], n["channel"]) for n in db.notifications}
    assert told == {(CFO, "in_app"), (CFO, "email")}
    assert all(n["title"].startswith("Nobody has taken Costing (") for n in db.notifications)


# --- issue 500: whoever a take, release, reassign or question happened to ------------------------


@pytest.fixture
def sees_the_case(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Who the case is in scope for (everyone, unless said), without the scope's own reads."""
    seen: dict[str, bool] = {}

    async def by_code(conn: Any, codes: list[str]) -> dict[str, Any]:
        return {c: SimpleNamespace(code=c) for c in codes}

    async def person(conn: Any, user_id: uuid.UUID) -> Any:
        return SimpleNamespace(levels={})

    async def visible(ctx: Any, user_id: uuid.UUID, case: Any, levels: Any) -> bool:
        return seen.get(str(user_id), True)

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(cases, "visible", visible)
    return seen


def told(db: Db) -> list[tuple[str, str, str]]:
    return [(n["user"], n["channel"], n["title"]) for n in db.notifications]


def test_whoever_lost_a_step_or_was_asked_or_answered_hears_by_default(
    sees_the_case: dict[str, bool],
) -> None:
    db = Db()
    where: dict[str, Any] = {"task_id": "t1", "task_key": "check", "actor": BEN}
    seed(db, "step_taken", payload={"user": EXEC, "to": BEN}, **where)
    seed(db, "step_released", payload={"user": EXEC, "to": None}, **where)
    seed(db, "step_reassigned", payload={"user": EXEC, "to": CFO}, **where)
    seed(db, "help_asked", payload={"user": CFO}, **where)
    seed(db, "help_answered", payload={"user": EXEC}, **where)
    cycle(db, Engine())
    assert told(db) == [
        (EXEC, "in_app", "Taken by Ben: Check (T-001)"),
        (EXEC, "in_app", "Released by Ben: Check (T-001)"),
        (EXEC, "in_app", "Reassigned by Ben: Check (T-001)"),
        (CFO, "in_app", "Help asked by Ben: Check (T-001)"),
        (EXEC, "in_app", "Answered by Ben: Check (T-001)"),
    ]


def test_who_has_the_step_hears_that_the_case_went_on_without_it() -> None:
    """Issue 775: in the app and by email, with why."""
    db, engine = Db(), Engine()
    engine.open["t1"] = {"id": "t1", "assignee": EXEC}
    seed(db, "went_on", task_id="t1", task_key="check", actor=BEN, payload={"reason": "Too slow"})
    cycle(db, engine)
    title = "T-001 went on without Check, which you can still do: Too slow"
    assert told(db) == [(EXEC, "in_app", title), (EXEC, "email", title)]


def test_everyone_an_approval_of_several_is_asked_of_hears_it() -> None:
    """Issue 775: a task for each of them."""
    db, engine = Db(), Engine()
    engine.open |= {"t1": {"id": "t1", "assignee": EXEC}, "t2": {"id": "t2", "assignee": CFO}}
    why = {"reason": "Too slow", "tasks": ["t1", "t2"]}
    seed(db, "went_on", task_id="t1", task_key="check", actor=BEN, payload=why)
    cycle(db, engine)
    assert {(who, how) for who, how, _ in told(db)} == {
        (who, how) for who in (EXEC, CFO) for how in ("in_app", "email")
    }


def test_nobody_hears_of_their_own_act_or_of_a_step_nobody_held() -> None:
    db = Db()
    engine = Engine()
    engine.open["t1"] = {"id": "t1", "assignee": EXEC}  # who has it now is not who lost it
    seed(db, "step_released", task_id="t1", actor=EXEC, payload={"user": EXEC, "to": None})
    seed(db, "step_taken", task_id="t1", actor=EXEC, payload={"user": None, "to": EXEC})
    cycle(db, engine)
    assert db.notifications == []


def test_a_flow_switches_each_event_off_or_sends_it_elsewhere(
    sees_the_case: dict[str, bool],
) -> None:
    """The event stays in the outbox, processed: only the notice is off."""
    db = Db(workflow(notify=[{"on": "step_released", "to": {"role": "cfo"}, "channel": "email"}]))
    for kind in ("step_taken", "step_released"):
        seed(db, kind, task_key="check", actor=BEN, payload={"user": EXEC, "to": None})
    cycle(db, Engine())
    assert told(db) == [(CFO, "email", "Released by Ben: Check (T-001)")]
    assert all(e["processed_at"] for e in db.events)


def test_one_act_is_one_notice_to_its_new_holder(sees_the_case: dict[str, bool]) -> None:
    """A rule tells the level of a reassignment: its member who got the step has `task_assigned`
    already; without that rule they are told like the rest."""
    level = {"on": "step_reassigned", "to": {"department": "bd", "level": 1}, "channel": "in_app"}
    assigned = {"on": "task_assigned", "to": "performer", "channel": "in_app"}
    for rules, expected in (([level, assigned], []), ([level], [EXEC])):
        db = Db(workflow(notify=rules))
        seed(db, "step_reassigned", actor=BEN, payload={"user": CFO, "to": EXEC})
        cycle(db, Engine())
        assert [n["user"] for n in db.notifications] == expected


def test_who_lost_the_case_with_the_step_is_sent_to_their_inbox(
    sees_the_case: dict[str, bool],
) -> None:
    sees_the_case[EXEC] = False
    db = Db()
    seed(db, "step_taken", actor=BEN, payload={"user": EXEC, "to": BEN})
    seed(db, "step_taken", actor=BEN, payload={"user": CFO, "to": BEN})
    cycle(db, Engine())
    assert {n["user"]: n["link"] for n in db.notifications} == {
        EXEC: "/app",
        CFO: "/app/cases/T-001",
    }


def test_a_notice_never_names_a_holder_who_is_a_restricted_fields_value() -> None:
    wf = workflow()
    wf["fields"]["who"] = {"type": "user", "label": "Who"}
    wf["flows"][0]["stages"][0]["tasks"][0]["performer"] = {"from_field": "who"}
    case = {"code": "T-001", "flow_key": "f"}
    event = {
        "kind": "step_taken",
        "task_key": "check",
        "payload": {"user": EXEC},
        "stage": None,
        "by_name": "Ben",
    }
    assert notify.title(wf, case, event, EXEC) == "Taken by Ben: Check (T-001)"
    wf["forms"]["start"]["sections"][0] |= {
        "visible_to": ["bd"],
        "rows": [[{"field": "who"}]],
    }
    assert "who" in tasks.hidden_fields(wf, {})
    assert notify.title(wf, case, event, EXEC) == "Taken: Check (T-001)"
    asked = {**event, "kind": "help_asked"}  # the colleague asked knows who asked them
    assert notify.title(wf, case, asked, EXEC) == "Help asked by Ben: Check (T-001)"
    assert notify.title(wf, case, asked, CFO) == "Help asked: Check (T-001)"


def test_nor_an_approver_a_restricted_field_decides() -> None:
    wf = workflow()
    wf["fields"]["who"] = {"type": "user", "label": "Who"}
    wf["forms"]["start"]["sections"][0] |= {"visible_to": ["bd"], "rows": [[{"field": "who"}]]}
    (step,) = wf["flows"][0]["stages"][0]["tasks"]
    event = {
        "kind": "step_taken",
        "task_key": "check__appr_1",
        "payload": {"user": EXEC, "name": "Check"},
        "stage": None,
        "by_name": "Ben",
    }
    case = {"code": "T-001", "flow_key": "f"}
    for approver, said in (
        ({"department": "bd", "level": 2}, "Taken by Ben: Check (T-001)"),
        ({"from_field": "who"}, "Taken: Check (T-001)"),
        ({"manager_of": "who", "up": 1}, "Taken: Check (T-001)"),
    ):
        step["approval"] = {"chain": [{"approver": approver}], "on_reject": "close_case"}
        (event["task_key"],) = notify.approvals.step_ids(step)
        assert notify.title(wf, case, event, EXEC) == said


def reassigning(engine: Engine, holder: str) -> Db:
    """An SLA that hands the CFO the step `holder` had: the engine's log says who lost it."""
    db = Db()
    (step,) = db.workflow["flows"][0]["stages"][0]["tasks"]
    step["sla"]["escalate"][0]["action"] = "reassign"
    at = stamp(NOW - timedelta(minutes=5))
    engine.tasks = [hist_task()]
    link = {"id": "D1", "type": "assignee", "taskId": "t1", "userId": holder, "assignerId": None}
    engine.dropped = [
        {**link, "time": at},
        {**link, "id": "D2", "assignerId": "zm-service", "time": at},  # the API's own change
        {**link, "id": "D3", "type": "candidate", "time": at},
    ]
    engine.links = [
        {
            **link,
            "id": "L9",
            "type": "candidate",
            "userId": None,
            "groupId": "role__cfo",
            "time": at,
        }
    ]
    return db


def test_an_sla_that_reassigns_tells_who_lost_the_step_once(
    sees_the_case: dict[str, bool],
) -> None:
    engine = Engine()
    db = reassigning(engine, EXEC)
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))  # the overlap re-reads the log
    assert sorted(told(db)) == sorted(
        [
            (EXEC, "in_app", "Reassigned after its SLA: Check (T-001)"),
            (CFO, "in_app", "Escalated to you: Check (T-001)"),
        ]
    )
    # and someone it was both taken from and escalated to hears once
    engine = Engine()
    db = reassigning(engine, CFO)
    cycle(db, engine)
    assert told(db) == [(CFO, "in_app", "Escalated to you: Check (T-001)")]


def test_a_holder_a_later_escalation_would_give_it_back_to_is_told_too(
    sees_the_case: dict[str, bool],
) -> None:
    engine = Engine()
    db = reassigning(engine, ANA)
    (step,) = db.workflow["flows"][0]["stages"][0]["tasks"]
    step["sla"]["escalate"].append({"after": "P9D", "to": "initiator", "action": "reassign"})
    cycle(db, engine)
    assert (ANA, "in_app", "Reassigned after its SLA: Check (T-001)") in told(db)


def test_an_sla_that_reassigns_ends_an_open_question(sees_the_case: dict[str, bool]) -> None:
    """Exec asked Ben, so Ben is the engine's assignee: Exec lost the step, Ben's help is no longer
    needed, and the engine waits for no answer."""
    engine = Engine()
    db = reassigning(engine, BEN)
    db.question = SimpleNamespace(owner=uuid.UUID(EXEC), delegate=uuid.UUID(BEN))
    engine.open["t1"] = {"id": "t1", "owner": EXEC, "delegationState": "PENDING", "assignee": None}
    cycle(db, engine)
    assert engine.handed == [("t1", None)] and db.question is None
    assert {(u, t) for u, _, t in told(db)} == {
        (BEN, "No longer needed: Check (T-001) changed hands"),
        (EXEC, "Reassigned after its SLA: Check (T-001)"),
        (CFO, "Escalated to you: Check (T-001)"),
    }


def test_an_sla_that_only_adds_people_takes_the_step_from_nobody() -> None:
    engine = Engine()
    db = reassigning(engine, EXEC)
    (step,) = db.workflow["flows"][0]["stages"][0]["tasks"]
    step["sla"]["escalate"][0]["action"] = "add"
    cycle(db, engine)
    assert "step_reassigned" not in db.kinds()


def test_a_closed_case_tells_once_whoever_closed_it() -> None:
    """Issue 516: a step's or deadline's close comes from the engine, a person's from the API,
    which keeps its `case_withdrawn` for older releases: a flow with both rules tells it once."""
    rules = [
        {"on": kind, "to": {"role": "cfo"}, "channel": "in_app"}
        for kind in ("case_closed", "case_withdrawn")
    ]
    ids = {"rootProcessInstanceId": "p1", "processInstanceId": "p1", "endTime": stamp(NOW)}
    db, engine = Db(workflow(notify=rules)), Engine()
    engine.caught = [{"id": "b1", "activityId": "closed_s", "canceled": False, **ids}]
    cycle(db, engine)
    assert [n["title"] for n in db.notifications] == ["T-001 was closed in S"]
    db = Db(workflow(notify=rules))
    for kind in ("case_withdrawn", "case_closed"):
        seed(db, kind, payload={"reason": "x", "closed": True})
    cycle(db, Engine())
    assert [n["title"] for n in db.notifications] == ["T-001 was closed"]


def test_a_close_rule_leaves_the_other_people_and_channels_of_a_withdrawal() -> None:
    """Only the same person on the same channel hears once."""
    rules = [
        {"on": "case_withdrawn", "to": "initiator", "channel": "email"},
        {"on": "case_withdrawn", "to": {"role": "cfo"}, "channel": "email"},
        {"on": "case_withdrawn", "to": {"role": "cfo"}, "channel": "in_app"},
        {"on": "case_closed", "to": {"role": "cfo"}, "channel": "in_app"},
    ]
    db = Db(workflow(notify=rules))
    for kind in ("case_withdrawn", "case_closed"):
        seed(db, kind, payload={"reason": "x", "closed": True})
    cycle(db, Engine())
    told = [(n["user"], n["channel"]) for n in db.notifications]
    assert sorted(told) == sorted([(ANA, "email"), (CFO, "email"), (CFO, "in_app")])


def breached(engine: Engine, assignee: str | None = BEN, caught: str | None = None) -> None:
    """The deadline of `check`, held by BEN, has just ended it, and with `caught` the case."""
    at = stamp(NOW)
    engine.tasks = [
        hist_task(assignee=assignee, endTime=at, processDefinitionId="d1", due=stamp(NOW - LATE_BY))
    ]
    ids = {"rootProcessInstanceId": "p1", "processInstanceId": "c1", "endTime": at}
    if caught:
        engine.caught = [
            {"id": "b1", "activityId": caught, "canceled": False, **ids}
            | {"processInstanceId": "p1"}
        ]
    engine.late = [
        {"id": "x1", "activityId": "check_breach", "canceled": False, **ids},
        {"id": "x2", "activityId": "wait_timeout", "canceled": False, **ids},
    ]


LATE_BY = timedelta(seconds=30)


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> None:
    """The release of a process definition: the test's own workflow."""

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=ctx.db.workflow)

    monkeypatch.setattr(releases, "release_for_task", lookup)


def late_flow(breach: dict[str, Any], **flow: Any) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    raw["flows"][0]["statuses"].append({"key": "lapsed", "label": "Lapsed"})
    raw["flows"][0].update(flow)
    step = raw["flows"][0]["stages"][0]["tasks"][0]
    step["outcomes"] = [
        {"id": "ok", "label": "Ok"},
        {"id": "no", "label": "No", "to": "@reject", "sets_status": "lapsed"},
    ]
    step["sla"]["on_breach"] = {"after": "P30D", **breach}
    return WorkflowV1.model_validate(raw).model_dump(mode="json", by_alias=True)


@pytest.mark.parametrize(
    "breach",
    [
        {"do": "reject_case", "reason": "No reply in 30 days", "sets_status": "lapsed"},
        {"do": "outcome", "outcome": "no", "reason": "No reply in 30 days"},
    ],
)
def test_a_deadline_that_rejects_sets_the_status_and_tells_the_initiator(
    breach: dict[str, Any],
) -> None:
    """Issue 516, criterion 2: by email with no rule set, once; the status is the breach's own or
    its button's."""
    db, engine = Db(late_flow(breach)), Engine()
    breached(engine, caught="rejected_s")
    _, sent = cycle(db, engine)
    assert (db.cases[0]["status_key"], db.cases[0]["status_label"]) == ("lapsed", "Lapsed")
    assert [(s.d, s.key) for s in db.statuses] == [(None, "lapsed"), ("bd", "lapsed")]
    assert [json.loads(r.content)["to"] for r in sent] == [["ana@x.test"]]
    assert "No reply in 30 days" in json.loads(sent[0].content)["subject"]
    (did,) = [e for e in db.events if e["kind"] == "deadline_action"]
    assert did["payload"]["deadline"] == "30 days after it was due"
    assert (did["payload"]["do"], did["payload"]["holder"]) == (breach["do"], BEN)
    _, again = cycle(db, engine, NOW + timedelta(minutes=1))
    assert again == [] and db.kinds().count("deadline_action") == 1


def test_a_deadlines_button_whose_route_ends_the_case_shows_the_routes_status() -> None:
    """Issue 495: the late step's button is taken, and its route rejects the case."""
    raw = late_flow({"do": "outcome", "outcome": "ok"})
    low = {"when": {"field": "city", "op": "is_set"}, "to": "@reject", "label": "Low"}
    low |= {"outcome": "ok", "sets_status": "lapsed"}
    raw["flows"][0]["stages"][0]["tasks"][0]["route"] = [low]
    for passed, status in (("check__ends_0", "lapsed"), ("another_event", None)):
        db, engine = Db(raw), Engine()
        breached(engine, caught="rejected_s")
        engine.passed = [{"activityId": passed}]
        cycle(db, engine)
        assert db.cases[0].get("status_key") == status


def test_a_published_close_by_deadline_tells_nobody_new() -> None:
    """Published releases have `close_case` breaches: only a rule tells of them."""
    db, engine = Db(late_flow({"do": "close_case"})), Engine()
    breached(engine)
    _, sent = cycle(db, engine)
    assert sent == [] and db.kinds().count("deadline_action") == 1
    assert db.cases[0]["status_key"] is None


def test_a_closing_button_whose_route_led_on_tells_nobody_the_case_ended() -> None:
    """Its routes are tried first: only the engine knows whether the case ended."""
    db, engine = Db(late_flow({"do": "outcome", "outcome": "no"})), Engine()
    breached(engine)
    _, sent = cycle(db, engine)
    assert sent == [] and db.kinds().count("deadline_action") == 1


def told_late(**flow: Any) -> dict[str, Any]:
    """`check` tells people as it falls due, and ends 30 seconds later."""
    raw = late_flow({"do": "end_stage"}, **flow)
    sla = raw["flows"][0]["stages"][0]["tasks"][0]["sla"]
    sla["on_breach"]["after"] = "PT30S"
    sla["escalate"] = [
        {"after": "PT0S", "to": "performer", "action": "notify"},
        {"after": "PT10S", "to": "holders_manager", "action": "notify", "channel": "email"},
    ]
    return WorkflowV1.model_validate(raw).model_dump(mode="json", by_alias=True)


def test_a_notice_due_just_before_the_step_ended_still_goes_out_once() -> None:
    """The worker reads open steps once a minute: this one was over by the next pass."""
    rule = {"on": "overdue", "to": "performer", "channel": "in_app"}
    db, engine = Db(told_late(notify=[rule])), Engine()
    db.managers = {BEN: CFO}
    breached(engine)
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))
    missed = "Deadline missed: Check (T-001)"
    assert [(n["user"], n["channel"], n["title"]) for n in db.notifications] == [
        (BEN, "in_app", "Overdue: Check (T-001)"),
        (BEN, "in_app", missed),
        (CFO, "email", missed),
    ]


def test_a_notice_sent_while_the_step_was_open_is_not_sent_again() -> None:
    db, engine = Db(told_late()), Engine()
    breached(engine)
    for i in (0, 1):
        seed(db, "deadline_action", dedupe=f"deadline_action:t1:esc{i}", processed_at=NOW)
    cycle(db, engine)
    assert not any("Deadline" in n["title"] for n in db.notifications)


def test_a_step_done_in_that_moment_or_ended_before_the_notice_tells_nobody() -> None:
    for change in ({"deleteReason": "completed"}, {"due": stamp(NOW + timedelta(days=1))}):
        db, engine = Db(told_late()), Engine()
        breached(engine)
        engine.tasks[0] |= change
        cycle(db, engine)
        assert not any("Deadline" in n["title"] for n in db.notifications)


@pytest.mark.parametrize(("held", "told"), [(None, 1), (timedelta(hours=10), 0)])
def test_a_notice_counted_from_the_opening_leaves_out_the_time_held(
    monkeypatch: pytest.MonkeyPatch, held: timedelta | None, told: int
) -> None:
    """Issues 516 and 521: open for 25 hours, 10 of them on hold; a later hold changes nothing."""
    raw = late_flow({"do": "end_stage"})
    raw["flows"][0]["stages"][0]["tasks"][0]["sla"]["escalate"] = [
        {"after": "P1D", "from": "created", "to": "performer", "action": "notify"}
    ]
    flow = WorkflowV1.model_validate(raw).model_dump(mode="json", by_alias=True)
    db, engine = Db(flow), Engine()
    breached(engine)
    opened = NOW - timedelta(hours=25)
    engine.tasks[0]["startTime"] = stamp(opened)
    spans = [pauses.Pause(NOW + timedelta(hours=1), NOW + timedelta(days=3))]
    if held:
        spans.insert(0, pauses.Pause(opened, opened + held))

    async def of_cases(_: Any, ids: list[Any]) -> dict[Any, list[pauses.Pause]]:
        return {i: spans for i in ids}

    monkeypatch.setattr(pauses, "of_cases", of_cases)
    cycle(db, engine)
    assert sum("Deadline" in n["title"] for n in db.notifications) == told


@pytest.mark.parametrize("taken_by", [None, EXEC], ids=["free", "taken"])
@pytest.mark.parametrize("several", [True, False])
def test_a_new_step_given_to_several_before_the_pass_tells_them_once(
    several: bool, taken_by: str | None
) -> None:
    """Issue 712: the poll's own event for the step then has nobody left to tell, also when one of
    them has taken it already."""
    db, engine = Db(), Engine()
    engine.tasks = [hist_task(assignee=taken_by, startTime=stamp(NOW - timedelta(seconds=30)))]
    engine.open = {"t1": {"id": "t1", "assignee": taken_by}}

    async def links(_: str) -> list[dict[str, Any]]:
        return [{"type": "candidate", "groupId": "bd__L1"}]

    engine.identity_links = links  # type: ignore[method-assign]
    if several:
        seed(db, "task_assigned", payload={"users": [EXEC]}, dedupe="task_assigned:t1:several:1")
    cycle(db, engine)
    assert "task_assigned:t1" in {e["dedupe"] for e in db.events}
    assert [n["user"] for n in db.notifications] == [EXEC]


def test_a_missed_notice_of_an_unheld_step_reaches_its_group() -> None:
    """From the links' log: the engine has none left for an ended step."""
    db, engine = Db(told_late()), Engine()
    db.levels = {("bd", 1): [EXEC], ("bd", 2): [CFO]}
    breached(engine, assignee=None)
    link = {"taskId": "t1", "type": "candidate", "time": stamp(NOW - timedelta(minutes=5))}
    engine.logged = [
        {**link, "groupId": "bd__L2", "operationType": "add"},
        {**link, "groupId": "bd__L2", "operationType": "delete"},
        {**link, "groupId": "bd__L1", "operationType": "add"},
    ]
    cycle(db, engine)
    assert [n["user"] for n in db.notifications] == [EXEC]


def test_a_deadline_rule_tells_the_holder_and_their_manager() -> None:
    rules = [
        {"on": "deadline_action", "to": to, "channel": "in_app"}
        for to in ("performer", "holders_manager")
    ]
    db, engine = Db(late_flow({"do": "end_stage"}, notify=rules)), Engine()
    db.managers = {BEN: CFO}
    breached(engine)
    cycle(db, engine)
    title = "Deadline missed, its stage ended: Check (T-001)"
    assert [(n["user"], n["title"]) for n in db.notifications] == [(BEN, title), (CFO, title)]


def test_overdue_tells_the_holder_and_their_manager_once() -> None:
    """Issue 516, criterion 1, by the flow's rules."""
    rules = [
        {"on": "overdue", "to": to, "channel": "in_app"} for to in ("performer", "holders_manager")
    ]
    db = Db(workflow(notify=rules))
    db.managers = {BEN: CFO}
    seed(db, "overdue", payload={"users": [BEN], "holder": BEN, "name": "Check"})
    cycle(db, Engine())
    cycle(db, Engine(), NOW + timedelta(minutes=1))
    assert [(n["user"], n["title"]) for n in db.notifications] == [
        (BEN, "Overdue: Check (T-001)"),
        (CFO, "Overdue: Check (T-001)"),
    ]


@pytest.mark.parametrize(
    ("to", "who"),
    [
        ("performer", BEN),
        ("holders_manager", CFO),
        ("initiator", ANA),
        ("next_level", EXEC),
        ({"role": "cfo"}, CFO),
    ],
    ids=["performer", "manager", "initiator", "next_level", "role"],  # the people are random
)
def test_a_deadline_that_only_tells_reaches_whom_it_names(to: Any, who: str) -> None:
    """Issue 516, criterion 1, by the step's own list: not the flow's rules, on its own channel."""
    db = Db(workflow(notify=[{"on": "deadline_action", "to": "initiator", "channel": "in_app"}]))
    db.managers, db.levels = {BEN: CFO}, {("bd", 2): [EXEC]}
    payload = {"do": "notify", "to": to, "channel": "email", "holder": BEN, "name": "Check"}
    if to == "performer":
        payload["users"] = [BEN]
    seed(db, "deadline_action", task_key="check", payload=payload)
    cycle(db, Engine())
    assert [(n["user"], n["channel"], n["title"]) for n in db.notifications] == [
        (who, "email", "Still open: Check (T-001)")
    ]


def test_a_handover_tells_the_first_holder(sees_the_case: dict[str, bool]) -> None:
    """Issue 516, criterion 3: moved to L2 by its deadline, with no rule set."""
    raw = copy.deepcopy(RAW)
    late = {"after": "P1D", "to": "next_level", "action": "reassign"}
    raw["flows"][0]["stages"][0]["tasks"][0]["sla"]["escalate"] = [late]
    db = Db(WorkflowV1.model_validate(raw).model_dump(mode="json", by_alias=True))
    db.levels = {("bd", 2): [EXEC]}
    engine = Engine()
    engine.tasks = [hist_task()]
    moved = {"taskId": "t1", "assignerId": None, "time": stamp(NOW - timedelta(seconds=30))}
    engine.links = [{**moved, "id": "L1", "type": "candidate", "groupId": "bd__L2"}]
    engine.dropped = [{**moved, "id": "L2", "type": "assignee", "userId": BEN}]
    cycle(db, engine)
    cycle(db, engine, NOW + timedelta(minutes=1))
    (did,) = [e["payload"] for e in db.events if e["kind"] == "deadline_action"]
    assert (did["do"], did["holder"]) == ("reassign", BEN)
    assert did["deadline"] == "1 day after it was due"
    assert sorted((n["user"], n["title"]) for n in db.notifications) == sorted(
        [
            (EXEC, "Escalated to you: Check (T-001)"),
            (BEN, "Reassigned after its SLA: Check (T-001)"),
        ]
    )


def test_a_reopened_steps_notice_names_it_and_why() -> None:
    """Issue 550."""
    did = {"of": "A1 in Legal", "reason": "Wrong rent"}
    event = {"kind": "step_reopened", "task_key": "check", "stage": None}
    case = {"code": "T-001", "flow_key": "f"}
    for how, says in notify.REOPENED.items():
        said = notify.title(workflow(), case, {**event, "payload": did | {"how": how}}, EXEC)
        assert said == f"A1 in Legal was reopened: Wrong rent. Check (T-001) {says}"


def test_a_late_approval_step_is_read_with_its_own_deadline() -> None:
    """Issue 519: the step's own, with `next_level` at the top going to `top_level_to`."""
    raw = copy.deepcopy(RAW)
    task = raw["flows"][0]["stages"][0]["tasks"][0]
    top = max(lv["n"] for lv in raw["org"]["departments"][0]["levels"])
    up = {"after": "P1D", "to": "next_level", "top_level_to": {"role": "cfo"}}
    bd = {"department": "bd", "level": top}
    task["approval"] = {
        "chain": [{"approver": {"role": "cfo"}}, {"approver": bd, "sla": {"escalate": [up]}}],
        "sla": {"due": "P9D"},
    }
    flow = raw["flows"][0]["key"]
    _, chains, i = notify._sla(raw, flow, f"{task['id']}__appr_role_cfo")
    assert (chains, i) == ({"due": "P9D"}, 0)
    task_def, own, i = notify._sla(raw, flow, f"{task['id']}__appr_bd_L{top}")
    assert i == 1 and [e["to"] for e in own["escalate"]] == [{"role": "cfo"}]
    case = {"id": uuid.uuid4(), "created_by": ANA, "workflow": raw}
    to = asyncio.run(notify._target_users(None, case, own["escalate"][0]["to"], task_def, i))  # type: ignore[arg-type]
    assert to == ({"role__cfo"}, set())

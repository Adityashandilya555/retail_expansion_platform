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

from zm_api import missing_details, reassign, unreachable
from zm_api.errors import NotFound
from zm_schema import WorkflowV1
from zm_worker import notify

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
ANA, BEN, CFO, EXEC = (str(uuid.uuid4()) for _ in range(4))
RAW = {
    "schema_version": 7,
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
        self.cursors = {
            s: NOW - timedelta(minutes=1) for s in notify.SOURCES
        }  # a worker that has run before
        self.events: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []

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
            ok = case["status_at"] is None or case["status_at"] <= p["at"]
            if ok:
                case.update(status_key=p["k"], status_label=p["l"], status_at=p["at"])
            return R(rowcount=int(ok))
        if "from app.events where processed_at is null" in sql:
            rows = [e for e in self.events if e["processed_at"] is None]
            return R(mappings=lambda: iter(rows))
        if "from app.cases where archived_at is null and id = any" in sql:
            return R(mappings=lambda: iter(c for c in self.cases if c["id"] in p["ids"]))
        if "update app.events set processed_at" in sql:
            next(e for e in self.events if e["id"] == p["id"])["processed_at"] = NOW
            return R()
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
        if "insert into app.notifications" in sql:
            key = (p["event"], p["user"], p["channel"])
            if all((n["event"], n["user"], n["channel"]) != key for n in self.notifications):
                self.notifications.append(
                    {
                        "id": len(self.notifications) + 1,
                        "event": p["event"],
                        "user": p["user"],
                        "channel": p["channel"],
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
                    n["suppressed_at"] = NOW if p["rehearsal"] and not off else None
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
        self.completed: list[dict[str, Any]] = []
        self.open: dict[str, dict[str, Any]] = {}

    async def history_tasks_started_after(self, at: datetime) -> list[dict[str, Any]]:
        return self.tasks

    async def history_activities_after(self, **kw: Any) -> list[dict[str, Any]]:
        if kw.get("started_after"):
            return self.started
        if kw.get("activity_id") == "completed_end":
            return self.completed
        return self.finished

    async def history_ended_externally_after(self, at: datetime) -> list[dict[str, Any]]:
        return []

    async def identity_link_log_after(self, at: datetime) -> list[dict[str, Any]]:
        return self.links

    async def history_task(self, task_id: str) -> list[dict[str, Any]]:
        return [t for t in self.tasks if t["id"] == task_id]

    async def tasks_follow_up_before(self, at: datetime) -> list[dict[str, Any]]:
        return []

    async def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id not in self.open:
            raise NotFound("Not found")
        return self.open[task_id]

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return []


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
    db = Db()
    db.cases.append(
        {**db.cases[0], "id": uuid.uuid4(), "code": "T-002", "process_instance_id": "p2"}
    )
    db.cases[0].update(status_key="x", status_label="Newer", status_at=NOW)  # the API's, just now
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


def test_a_withdrawn_question_reaches_only_the_colleague_in_the_bell() -> None:
    """#553: the step changed hands while a colleague was asked about it: they hear it in app,
    whatever the flow's rules, and nobody else does."""
    db = Db()
    seed(db, reassign.HELP_CANCELLED, payload={"user": CFO})
    cycle(db, Engine())
    assert [(n["user"], n["channel"]) for n in db.notifications] == [(CFO, "in_app")]
    assert all("No longer needed" in n["title"] for n in db.notifications)

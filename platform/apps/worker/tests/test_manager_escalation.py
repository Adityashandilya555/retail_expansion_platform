"""Issue 256: `escalate {after, to: holders_manager}`: the worker adds the holder's manager."""

import asyncio
import copy
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import pauses, releases
from zm_worker import reminders

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
PRIYA, MANAGER = "priya", "kiran"
WORKFLOW: dict[str, Any] = {
    "schema_version": 9,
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
                            "sla": {
                                "escalate": [
                                    {"after": "P2D", "from": "created", "to": "holders_manager"}
                                ]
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


class Db:
    def __init__(self, managers: dict[str, str]) -> None:
        self.claims: set[tuple[str, str]] = set()
        self.managers = managers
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
            self.claims.add(key)
            return SimpleNamespace(first=lambda: (1,) if new else None)
        if "delete from app.sla_notices" in sql:
            self.claims.discard((p["t"], p["k"]))
            return SimpleNamespace()
        if "reports_to" in sql:
            return SimpleNamespace(scalar_one_or_none=lambda: self.managers.get(p["a"]))
        if "from app.cases where code" in sql:
            case = {
                "id": uuid.UUID(int=1),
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
        if "from app.holidays" in sql:
            return SimpleNamespace(all=lambda: [])
        raise AssertionError(sql)


class Engine:
    def __init__(self, tasks: list[dict[str, Any]], fail: bool = False) -> None:
        self.tasks, self.added, self.fail = tasks, [], fail

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        assert query == {"active": "true"}
        return self.tasks

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return [{"userId": u, "type": "candidate"} for t, u in self.added if t == task_id]

    async def add_candidate_user(self, task_id: str, user_id: str) -> None:
        if self.fail:
            raise RuntimeError("engine down")
        self.added.append((task_id, user_id))

    async def process_instances(self, ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": i, "businessKey": "T-001"} for i in ids]


def held(days_ago: float, assignee: str | None = PRIYA) -> dict[str, Any]:
    created = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    return {
        "id": "t1",
        "name": "Check",
        "taskDefinitionKey": "check",
        "processInstanceId": "p1",
        "processDefinitionId": "d1",
        "assignee": assignee,
        "created": created,
    }


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> None:
    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=copy.deepcopy(WORKFLOW))

    monkeypatch.setattr(releases, "release_for_task", lookup)


def run(db: Db, engine: Engine) -> Counter[str]:
    ctx = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))
    return asyncio.run(reminders.escalate_to_managers(ctx, now=NOW))


def test_after_two_days_priyas_manager_is_added_once() -> None:
    db, engine = Db({PRIYA: MANAGER}), Engine([held(2.1)])
    assert run(db, engine) == Counter(escalated_to_manager=1)
    assert engine.added == [("t1", MANAGER)]
    event, did = db.events.values()
    assert event["kind"] == "escalated" and event["payload"]["user"] == MANAGER
    # issue 516: what the deadline did, to whom, and which one it was
    assert did["kind"] == "deadline_action" and did["payload"]["holder"] == PRIYA
    assert (did["payload"]["do"], did["payload"]["deadline"]) == ("add", "2 days after it opened")
    assert run(db, engine) == Counter()  # the next pass: claimed already
    assert engine.added == [("t1", MANAGER)]


def test_not_yet_due_or_unheld_waits() -> None:
    db = Db({PRIYA: MANAGER})
    assert run(db, Engine([held(1.5)])) == Counter()
    assert run(db, Engine([held(3, assignee=None)])) == Counter()
    assert db.claims == set()


def test_a_holder_without_a_manager_is_counted_once() -> None:
    db, engine = Db({}), Engine([held(3)])
    assert run(db, engine) == Counter(no_manager=1)
    assert run(db, engine) == Counter() and engine.added == []


def test_an_engine_failure_is_retried_next_pass() -> None:
    db = Db({PRIYA: MANAGER})
    assert run(db, Engine([held(3)], fail=True)) == Counter(escalate_failed=1)
    assert db.claims == set()
    engine = Engine([held(3)])
    assert run(db, engine) == Counter(escalated_to_manager=1)


def test_region_groups_stand_for_the_levels_members_in_that_region() -> None:
    assert reminders.group_target("legal__L2__r_west") == {
        "department": "legal",
        "level": 2,
        "region": "west",
    }
    assert reminders.group_target("legal__L2") == {"department": "legal", "level": 2}


def test_the_time_its_case_was_archived_is_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 555: held 2.1 days, one of them while the case stood still."""

    async def still(*_: Any) -> dict[str, list[pauses.Pause]]:
        return {"p1": [pauses.Pause(NOW - timedelta(days=1.5), NOW - timedelta(days=0.5))]}

    monkeypatch.setattr(pauses, "of_instances", still)
    assert run(Db({PRIYA: MANAGER}), Engine([held(2.1)])) == Counter()
    assert run(Db({PRIYA: MANAGER}), Engine([held(3.1)])) == Counter(escalated_to_manager=1)


def test_one_working_day_after_due(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 514: counted from the task's due (here a date), on working days like the rest."""
    wf = copy.deepcopy(WORKFLOW)
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"] = {
        "due": "P2D",
        "count": "working",
        "escalate": [{"after": "P1D", "to": "holders_manager"}],
    }

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=wf)

    monkeypatch.setattr(releases, "release_for_task", lookup)
    db = Db({PRIYA: MANAGER})
    # NOW is Saturday 5 Dec, 15:30 in India, Sunday off
    thursday, friday = "2026-12-03T10:00:00.000+0000", "2026-12-04T11:00:00.000+0000"
    assert run(db, Engine([held(5) | {"due": friday}])) == Counter()
    assert run(db, Engine([held(5) | {"due": thursday}])) == Counter(escalated_to_manager=1)


def test_a_deadline_that_only_tells_claims_once_and_leaves_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 516, criterion 1: the holder and their manager, one event each; no engine change."""
    wf = copy.deepcopy(WORKFLOW)
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"] = {
        "due": "P2D",
        "escalate": [
            {"after": "PT0S", "to": "performer", "action": "notify"},
            {"after": "PT0S", "to": "holders_manager", "action": "notify", "channel": "email"},
        ],
    }

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=wf)

    async def people(ctx: Any, task: Any) -> list[tuple[str, str]]:
        return [(PRIYA, "p@x.test")]

    monkeypatch.setattr(releases, "release_for_task", lookup)
    monkeypatch.setattr(reminders, "people", people)
    db, engine = Db({PRIYA: MANAGER}), Engine([held(3) | {"due": held(1)["created"]}])
    assert run(db, engine) == Counter(deadline_notified=2)
    assert run(db, engine) == Counter() and engine.added == []
    told = [e["payload"] for e in db.events.values()]
    assert [(p["do"], p["to"], p["channel"], p["holder"]) for p in told] == [
        ("notify", "performer", "in_app", PRIYA),
        ("notify", "holders_manager", "email", PRIYA),
    ]
    assert told[0]["users"] == [PRIYA] and told[0]["deadline"] == "when it was due"

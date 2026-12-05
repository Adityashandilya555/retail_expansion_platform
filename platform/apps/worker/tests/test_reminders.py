"""Due-soon reminders (#219): a frozen clock, a mock engine and a mail sink; no database."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_worker import reminders

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
WORKFLOW = {
    "schema_version": 1,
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
    """`ctx.db`: the active workflow, the claim table and who sits in which group."""

    def __init__(self) -> None:
        self.claims: set[tuple[str, str]] = set()
        self.members = {"bd__L1": ["ana@x.test", "ben@x.test"]}
        self.active_user = {"u1": "ana@x.test"}

    def connect(self) -> "Db":
        return self

    begin = connect

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(query), params or {}
        if "from app.releases" in sql:
            return SimpleNamespace(scalar_one_or_none=lambda: WORKFLOW)
        if "insert into app.sla_notices" in sql:
            key = (p["t"], p["k"])
            new = key not in self.claims
            self.claims.add(key)
            return SimpleNamespace(first=lambda: (1,) if new else None)
        if "delete from app.sla_notices" in sql:
            self.claims.discard((p["t"], p["k"]))
            return SimpleNamespace()
        if "app.memberships" in sql:
            rows = self.members[f"{p['a']}__L{p['b']}"]
        else:
            rows = [self.active_user[p["a"]]]
        return SimpleNamespace(scalars=lambda: iter(rows))


class Engine:
    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        self.tasks, self.queries = tasks, []

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append(query)
        return self.tasks

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return [{"groupId": "bd__L1", "type": "candidate"}]


def due_in(**kw: float) -> str:
    return (NOW + timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def task(**kw: Any) -> dict[str, Any]:
    return {"id": "t1", "name": "Check", "taskDefinitionKey": "check", **kw}


def run(
    db: Db, tasks: list[dict[str, Any]], fail: list[bool] | None = None
) -> tuple[Counter[str], list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def resend(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if fail and fail.pop(0):
            return httpx.Response(500)
        return httpx.Response(200, json={"id": "e"})

    async def go() -> Counter[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail:
            ctx = SimpleNamespace(db=db, operaton=Engine(tasks), client=SimpleNamespace(slug="p"))
            return await reminders.send(ctx, mail, now=NOW)

    return asyncio.run(go()), sent


@pytest.fixture(autouse=True)
def mail_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMAIL_FROM", "Z <noreply@x.test>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.x.test")


def test_a_due_soon_task_is_reminded_once_across_two_passes() -> None:
    db = Db()
    soon = [task(due=due_in(hours=3))]
    first, sent = run(db, soon)
    assert first == Counter(reminded=1) and len(sent) == 2  # both members of bd__L1
    second, sent2 = run(db, soon)
    assert second == Counter() and sent2 == []
    # outside the 4 h window, or already due: nothing
    assert run(Db(), [task(due=due_in(hours=5))])[0] == Counter()
    assert run(Db(), [task(due=due_in(hours=-1))])[0] == Counter()


def test_a_failed_send_is_retried_next_pass() -> None:
    db = Db()
    soon = [task(due=due_in(hours=1))]
    first, _ = run(db, soon, fail=[True])
    assert first == Counter(remind_failed=1) and db.claims == set()
    second, _ = run(db, soon)
    assert second == Counter(reminded=1) and len(db.claims) == 1


def test_recipients_are_the_assignee_else_the_candidate_groups_members() -> None:
    _, sent = run(Db(), [task(due=due_in(hours=1), assignee="u1")])
    assert [m["to"] for m in sent] == [["ana@x.test"]]
    _, sent = run(Db(), [task(due=due_in(hours=1))])
    assert sorted(m["to"][0] for m in sent) == ["ana@x.test", "ben@x.test"]

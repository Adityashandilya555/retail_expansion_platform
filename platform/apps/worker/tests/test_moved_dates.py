"""Issue 514: after a due date moves with its field, its reminders and manager escalations happen
again for the new date. The whole pass on a frozen clock, a mock engine and a mail sink."""

import asyncio
import copy
import json
import os
import uuid
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import releases
from zm_schema.versioning import upgrade
from zm_worker import reminders, working_days

from . import test_reminders
from .test_reminders import WORKFLOW, release_of

MANAGER = "kiran"
CLAIMS = {("t1", "remind:86400"), ("t1", "remind:created+86400"), ("t1", "escalate_manager:0")}


class Db(test_reminders.Db):
    """With what `follow_dates` writes, undone when its transaction fails."""

    async def __aenter__(self) -> "Db":
        self.before = set(self.claims), dict(self.events)
        return self

    async def __aexit__(self, failed: object, *_: object) -> None:
        if failed:
            self.claims, self.events = self.before

    async def execute(self, query: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p = str(query), params or {}
        if "delete from app.sla_notices" in sql and "any(" in sql:
            self.claims -= {(p["t"], k) for k in p["kinds"]}
            return None
        if "update app.events set dedupe" in sql:
            gone = {k: k + p["moved"] if k in p["keys"] else k for k in self.events}
            self.events = {gone[k]: e for k, e in self.events.items()}
            return None
        if "reports_to" in sql:
            return SimpleNamespace(scalar_one_or_none=lambda: MANAGER)
        return await super().execute(query, params)


class Engine(test_reminders.Engine):
    """One step due on `inspection_date`, held by u1."""

    def __init__(self, day: str) -> None:
        self.day, self.fail, self.links = day, False, []
        due = f"{day}T18:29:00.000+0000"  # the end of the day in India
        super().__init__(
            [
                test_reminders.task(
                    due=due,
                    assignee="u1",
                    created="2026-12-01T09:00:00.000+0000",
                    processDefinitionId="d",
                )
            ]
        )

    async def variable(self, instance: str, name: str) -> str:
        return self.day

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    async def set_task_due(self, task_id: str, at: datetime | None) -> None:
        if self.fail:
            raise RuntimeError("engine down")
        self.tasks[0]["due"] = at and at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    async def identity_links(self, task_id: str) -> list[dict[str, Any]]:
        return [{"userId": u, "type": "candidate"} for u in self.links]

    async def add_candidate_user(self, task_id: str, user_id: str) -> None:
        self.links.append(user_id)


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = upgrade(copy.deepcopy(WORKFLOW))
    wf["fields"]["inspection_date"] = {"type": "date", "label": "Inspection"}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "inspection_date"}])
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"] = {
        "due": {"field": "inspection_date"},
        "remind": ["P1D", {"after": "P1D", "from": "created"}],
        "escalate": [{"after": "P1D", "to": "holders_manager"}],
    }
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    monkeypatch.setenv("EMAIL_FROM", "Z <noreply@x.test>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.x.test")


def a_pass(db: Db, engine: Engine, day: int, hour: int = 19) -> tuple[Counter[str], list[str]]:
    """What the worker's pass did in December, and the idempotency keys of the mails it sent."""
    now, keys = datetime(2026, 12, day, hour, tzinfo=UTC), []

    def resend(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["to"] == ["ana@x.test"]
        keys.append(request.headers["Idempotency-Key"])
        return httpx.Response(200, json={"id": "e"})

    async def go() -> Counter[str]:
        ctx = SimpleNamespace(
            db=db, operaton=engine, client=SimpleNamespace(slug="p", stage="live")
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(resend)) as mail:
            out = await working_days.follow_dates(ctx)
            out += await reminders.send(ctx, mail, now=now)
            return out + await reminders.escalate_to_managers(ctx, now=now)

    return asyncio.run(go()), keys


def test_a_later_date_is_reminded_and_escalated_again_once() -> None:
    db, engine = Db(), Engine("2026-12-10")
    assert a_pass(db, engine, 2, hour=12)[0] == Counter(reminded=1)  # the one from the opening
    got, first = a_pass(db, engine, 9)
    assert got == Counter(reminded=1)
    assert a_pass(db, engine, 9) == (Counter(), [])  # nothing changed: nothing sent
    assert a_pass(db, engine, 11)[0] == Counter(escalated_to_manager=1)
    assert db.claims == CLAIMS

    engine.day = "2026-12-17"
    # moved, and not yet near: nothing goes out, the reminder from the opening neither
    assert a_pass(db, engine, 11) == (Counter(date_followed=1), [])
    got, second = a_pass(db, engine, 16)
    assert got == Counter(reminded=1)
    assert set(first).isdisjoint(second)  # Resend drops a key it has seen within a day
    assert a_pass(db, engine, 16) == (Counter(), [])
    assert a_pass(db, engine, 18)[0] == Counter(escalated_to_manager=1)
    assert a_pass(db, engine, 18) == (Counter(), [])
    assert engine.links == [MANAGER]  # a candidate already: the engine would add a second link
    kinds = Counter(e["kind"] for e in db.events.values())
    assert kinds == Counter(
        due_soon=3, escalated=2, deadline_action=2
    )  # the bell hears of each once too


def test_what_was_sent_before_the_upgrade_is_not_sent_again() -> None:
    """The keys are the ones the worker has always written, so a running case stays as it is."""
    db, engine = Db(), Engine("2026-12-10")
    db.claims = set(CLAIMS)
    keys = ("due_soon:t1:86400", "due_soon:t1:created+86400", "escalated:t1:escalate_manager:0")
    db.events = {k: {"kind": k.split(":")[0]} for k in keys}
    for day in (9, 11):
        assert a_pass(db, engine, day) == (Counter(), [])
    assert set(db.events) == set(keys)


def test_a_date_that_could_not_be_moved_sends_nothing_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    db, engine = Db(), Engine("2026-12-10")
    a_pass(db, engine, 9)
    claims, engine.day, engine.fail = set(db.claims), "2026-12-17", True
    assert a_pass(db, engine, 9) == (Counter(date_failed=1), [])
    assert db.claims == claims
    (record,) = [r for r in caplog.records if r.message.startswith("due date not followed")]
    assert "t1" in record.message and record.exc_info  # which step, and why
    engine.fail = False
    assert a_pass(db, engine, 9)[0] == Counter(date_followed=1)
    assert a_pass(db, engine, 16)[0] == Counter(reminded=1)


def test_a_reminder_longer_than_its_due_goes_out_as_the_step_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`due: P2D, remind: [P3D]`: its time was before the step opened."""
    wf = test_reminders.with_remind("P3D")
    monkeypatch.setattr(releases, "release_for_task", release_of({"d": (2, wf)}))
    db = test_reminders.Db()
    opened = [
        test_reminders.task(
            created=test_reminders.due_in(minutes=-1),
            due=test_reminders.due_in(days=2),
            processDefinitionId="d",
        )
    ]
    assert test_reminders.run(db, opened)[0] == Counter(reminded=1)
    assert test_reminders.run(db, opened) == (Counter(), [])


@pytest.mark.integration
def test_only_what_counts_from_the_due_is_forgotten_in_the_vault() -> None:
    """The statements themselves, as the worker's own role on the isolation client's vault."""
    where = f"localhost:{os.environ.get('PG_ISO_PORT', 5434)}/postgres"
    password = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")
    task_id, version = f"t-{uuid.uuid4().hex}", 9514
    kinds = sorted(k for _, k in CLAIMS)
    dedupes = [
        f"due_soon:{task_id}:86400",
        f"due_soon:{task_id}:created+86400",
        f"escalated:{task_id}:escalate_manager:0",
    ]

    async def follow(fail: bool) -> Counter[str]:
        engine = Engine("2026-12-10")
        engine.tasks[0]["id"], engine.day, engine.fail = task_id, "2026-12-17", fail
        db = create_async_engine(f"postgresql+asyncpg://zm_api:{password}@{where}")
        try:
            return await working_days.follow_dates(
                SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))
            )
        finally:
            await db.dispose()

    with psycopg.connect(f"postgresql://postgres:postgres@{where}", autocommit=True) as vault:

        def left() -> tuple[list[str], list[str]]:
            claims = vault.execute(
                "select kind from app.sla_notices where operaton_task_id = %s order by kind",
                [task_id],
            )
            events = vault.execute(
                "select dedupe from app.events where task_id = %s order by id", [task_id]
            )
            return [k for (k,) in claims], [k for (k,) in events]

        try:
            vault.execute(
                "insert into app.releases (version, deployment_id, workflow, forms, ui,"
                " routing_vars, process_keys, sha256)"
                " values (%s, %s, '{}', '{}', '{}', '{}', '{}', 'x')",
                [version, task_id],
            )
            (case_id,) = vault.execute(
                "insert into app.cases (flow_key, code, release_version, process_instance_id,"
                " created_by) values ('f', %s, %s, %s, gen_random_uuid()) returning id",
                [task_id, version, task_id],
            ).fetchone()  # type: ignore[misc]
            for kind, dedupe in zip(kinds, dedupes, strict=True):
                vault.execute("insert into app.sla_notices values (%s, %s)", [task_id, kind])
                vault.execute(
                    "insert into app.events (kind, case_id, task_id, dedupe)"
                    " values ('due_soon', %s, %s, %s)",
                    [case_id, task_id, dedupe],
                )
            assert asyncio.run(follow(fail=True)) == Counter(date_failed=1)
            assert left() == (kinds, dedupes)  # undone with the due date
            assert asyncio.run(follow(fail=False)) == Counter(date_followed=1)
            claims, events = left()
            assert claims == ["remind:created+86400"]
            assert events[1] == dedupes[1]
            assert events[0].startswith(f"{dedupes[0]}@")
            assert events[2].startswith(f"{dedupes[2]}@")
        finally:
            vault.execute("delete from app.sla_notices where operaton_task_id = %s", [task_id])
            vault.execute("delete from app.cases where code = %s", [task_id])
            vault.execute("delete from app.releases where version = %s", [version])

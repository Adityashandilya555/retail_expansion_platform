"""Issue 516 on the local stack: what a missed deadline does, who is told and what the case's
history says: `pytest -m integration` after scripts/dev-up.sh.

One step (Check) beside another department's (Draw): the holder and their manager are told as it
falls due, it goes to L3 two days late, and the site is rejected thirty days late. The worker's
passes run with a later clock; the engine's timers are made due at once.

Issue 506, too: steps handed on by hand (Handed) before a deadline that reassigns them.
"""

import argparse
import asyncio
import json
import time
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import escalate, migration, reassign
from zm_api.context import ClientContext
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users
from zm_worker import notify, reminders

from .conftest import eventually, with_flow_pages
from .test_close_case_integration import DOMAIN, World, clear, flow, step
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

PEOPLE = {"asha": 1, "bina": 1, "meera": 2, "ravi": 3}
FIXERS = {"noor": "fixer", "omar": "auditor"}  # each only holds a role
LATE: dict[str, tuple[Any, str]] = {
    "To Starter": ("initiator", "asha"),
    "To Boss": ({"from_field": "boss"}, "ravi"),
    "To Level": ({"department": "bd", "level": 2}, "meera"),
    "To Fixer": ({"role": "fixer"}, "noor"),
    "Not Handed": ("initiator", "asha"),
}
"""Handed's steps: whom each one's deadline gives it to, and someone that is."""
WHY = "No reply in 30 days"


def workflow() -> dict[str, Any]:
    check = step("check") | {
        "sla": {
            "due": "P1D",
            "escalate": [
                {"after": "PT0S", "to": "performer", "action": "notify"},
                {"after": "PT0S", "to": "holders_manager", "action": "notify"},
                {"after": "P2D", "to": {"department": "bd", "level": 3}, "action": "reassign"},
            ],
            "on_breach": {
                "after": "P30D",
                "do": "reject_case",
                "reason": WHY,
                "sets_status": "lapsed",
            },
        }
    }
    launch = flow(
        "launch",
        [{"key": "legal", "tasks": [check]}, {"key": "design", "tasks": [step("draw")]}],
        "DA-{seq:4}",
    )
    launch["statuses"] = [{"key": "lapsed", "label": "Lapsed"}]
    quick = step("glance") | {  # all of it between two of the worker's passes
        "outcomes": [{"id": "ok", "label": "Ok"}, {"id": "no", "label": "No", "to": "@close"}],
        "route": [
            {
                "outcome": "no",
                "when": {"field": "site_name", "op": "eq", "value": "Again"},
                "to": "look_again",
                "label": "Again",
            }
        ],
        "sla": {
            "due": "PT3S",
            "escalate": [{"after": "PT0S", "to": "performer", "action": "notify"}],
            "on_breach": {"after": "PT0S", "do": "outcome", "outcome": "no"},
        },
    }
    fast = flow("fast", [{"key": "look", "tasks": [quick, step("look_again")]}], "DQ-{seq:4}")
    late = [
        step(name.lower().replace(" ", "_"))
        | {
            "sla": {
                "escalate": [{"after": "P2D", "from": "created", "to": to, "action": "reassign"}]
            }
        }
        for name, (to, _) in LATE.items()
    ]
    handed = flow(
        "handed",
        [{"key": "all", "tasks": [{"key": "each", "lanes": [[t] for t in late]}]}],
        "DH-{seq:4}",
    )
    handed["start"]["form"] = "handed"
    handed["escalate_to"] = [{"role": "fixer"}, {"role": "auditor"}]
    handed["escalate_action"] = "reassign"
    boss_then_auditor = [
        {"after": "P1D", "from": "created", "to": {"from_field": "boss"}},
        {"after": "P2D", "from": "created", "to": {"role": "auditor"}, "action": "reassign"},
    ]
    kept = step("kept") | {"sla": {"escalate": boss_then_auditor}}
    plain = flow("plain", [{"key": "only", "tasks": [kept]}], "DP-{seq:4}")  # no escalating by hand
    plain["start"]["form"] = "handed"
    levels = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    field = {"type": "text", "label": "Site name", "required": True}
    section = {"key": "s", "title": "Site", "rows": [[{"field": "site_name"}]]}
    return with_flow_pages(
        {
            "schema_version": 8,
            "org": {
                "departments": [{"key": "bd", "name": "BD", "levels": levels}],
                "roles": [{"key": r, "name": r.title()} for r in FIXERS.values()],
            },
            "flows": [launch, fast, handed, plain],
            "fields": {
                "site_name": field,
                "boss": {"type": "user", "label": "Boss", "required": True},
            },
            "forms": {
                "start": {"sections": [section]},
                "handed": {
                    "sections": [
                        section | {"rows": [[{"field": "site_name"}], [{"field": "boss"}]]}
                    ]
                },
            },
        }
    )


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("qsr", "qsr")
            vault_sql(
                "qsr",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                people = [
                    {"email": f"{u}@{DOMAIN}", "name": u.title(), "department": "bd", "level": n}
                    for u, n in PEOPLE.items()
                ] + [
                    {"email": f"{u}@{DOMAIN}", "name": u.title(), "memberships": [], "role": r}
                    for u, r in FIXERS.items()
                ]
                seeded = await seed_users(ctx, people)
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        vault_sql(
            "qsr",
            "update app.users set reports_to = %s where id = %s",
            users["meera"],
            users["asha"],
        )
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, client_id, users, uuid.uuid4())
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def opened(w: World) -> tuple[str, str]:
    """A new site with its Check held by Asha: (code, task id)."""
    code = w.start()
    found = eventually(
        lambda: [
            t
            for t in w.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
            if t["name"] == "Check"
        ]
    )
    task_id: str = found[0]["id"]
    w.call("asha", "POST", f"/app/tasks/{task_id}/claim")
    return code, task_id


def worker(w: World, days: float) -> None:
    """The worker's passes, twice, `days` from now."""

    async def go() -> None:
        later = datetime.now(UTC) + timedelta(days=days)
        async with Stack() as stack:
            ctx = await stack.ctx(w.slug)
            for _ in range(2):
                await reminders.send(ctx, None, now=later)
                await reminders.escalate_to_managers(ctx, now=later)
                await notify.send(ctx, None)

    asyncio.run(go())


def pass_deadline(task_id: str, kind: str) -> None:
    """Make the step's timers of one kind due (`timer-task-listener` or `timer-transition`) and let
    the engine fire them itself: a job run over REST would be logged as the service account's."""
    time.sleep(notify.FIRST_ACTIVITY.total_seconds())  # a link of the first moments is no timer's
    with engine_client("qsr") as op:
        instance = op.get(f"task/{task_id}").json()["processInstanceId"]
        jobs = op.get("job", params={"processInstanceId": instance}).json()
        kinds = {
            j["id"]: op.get(f"job-definition/{j['jobDefinitionId']}").json()["jobType"]
            for j in jobs
        }
        mine = [j for j, k in kinds.items() if k == kind]
        assert mine, kinds
        for job in mine:
            due = {"duedate": "2020-01-01T00:00:00.000+0000"}
            assert op.put(f"job/{job}/duedate", json=due).status_code == 204
        until = time.monotonic() + 90  # an idle engine looks for due jobs once a minute
        while any(op.get(f"job/{job}").status_code != 404 for job in mine):
            assert time.monotonic() < until, "the engine did not run the timers"
            time.sleep(0.5)


def told(w: World, code: str) -> list[tuple[str, str, str]]:
    """(who, channel, title) of the case's notices about deadlines."""
    who = {str(v): k for k, v in w.users.items()}
    rows = vault_sql(
        "qsr",
        "select n.user_id::text, n.channel, n.title from app.notifications n"
        " join app.cases c on c.id = n.case_id where c.code = %s order by n.id",
        code,
    )
    return [(who[u], channel, title) for u, channel, title in rows if "New task" not in title]


def test_a_late_step_tells_its_holder_and_their_manager_once_and_stays_open(world: World) -> None:
    """Criterion 1."""
    worker(world, 0)  # as a worker that has run before: the history's cursors are set
    code, task_id = opened(world)
    worker(world, 0.5)
    assert told(world, code) == []
    worker(world, 1.1)
    title = f"Still open: Check ({code})"
    assert sorted(told(world, code)) == [("asha", "in_app", title), ("meera", "in_app", title)]
    with engine_client("qsr") as op:
        assert op.get(f"task/{task_id}").json()["assignee"] == str(world.users["asha"])
    notices = [e for e in world.detail(code)["events"] if e["kind"] == "deadline_notice"]
    assert [(e["to_name"], e["deadline"], e["by"]) for e in notices] == [
        ("whoever has the step", "when it was due", None),
        ("the holder's manager", "when it was due", None),
    ]


def test_after_30_days_the_site_is_rejected_and_its_initiator_told(world: World) -> None:
    """Criterion 2: with its status and reason, the other step closed."""
    code, task_id = opened(world)
    assert eventually(lambda: len(world.names(code)) == 2)
    pass_deadline(task_id, "timer-transition")
    worker(world, 0)
    detail = world.detail(code)
    assert (detail["status"], detail["status_label"]) == ("rejected", "Lapsed")
    assert world.names(code) == []
    late, rejected = (
        next(e for e in detail["events"] if e["kind"] == k) for k in ("sla_breach", "rejected")
    )
    assert (late["outcome"], late["deadline"]) == ("reject_case", "30 days after it was due")
    assert (rejected["reason"], rejected["by"]) == (WHY, None)
    title = f"Deadline missed, the case was rejected: Check ({code}): {WHY}"
    assert told(world, code) == [("asha", "email", title)]


def test_a_late_step_goes_to_l3_and_its_first_holder_is_told(world: World) -> None:
    """Criterion 3."""
    code, task_id = opened(world)
    pass_deadline(task_id, "timer-task-listener")
    worker(world, 0)
    mine = world.call("ravi", "GET", f"/app/tasks?scope=mine&case={code}")
    assert task_id in [t["id"] for t in mine]
    detail = world.call("ravi", "GET", f"/app/cases/{code}")
    (moved,) = [e for e in detail["events"] if e["kind"] == "escalated"]
    assert (moved["action"], moved["to_name"], moved["by"]) == ("handover", "BD · L3", None)
    assert moved["deadline"] == "2 days after it was due"
    assert sorted(told(world, code)) == [
        ("asha", "in_app", f"Reassigned after its SLA: Check ({code})"),
        ("ravi", "in_app", f"Escalated to you: Check ({code})"),
    ]


def test_a_notice_due_as_the_step_ends_is_not_lost(world: World) -> None:
    """The engine ends the step at the notice's own time, before any pass: its group (nobody held
    it) still hears. The button closes the case, unless its route leads on: only then is the
    initiator not told that it ended."""
    closed, again = world.start("fast"), world.start("fast", "Again")
    until = time.monotonic() + 90  # an idle engine looks for due jobs once a minute
    while world.detail(closed)["status"] != "closed" or world.names(again) != ["Look Again"]:
        assert time.monotonic() < until, "the engine did not end the steps"
        time.sleep(0.5)
    worker(world, 0)
    did = f"Deadline missed, answered “No” automatically: Glance ({closed})"
    assert sorted(told(world, closed)) == [
        ("asha", "email", did),
        ("asha", "in_app", f"Deadline missed: Glance ({closed})"),
        ("bina", "in_app", f"Deadline missed: Glance ({closed})"),
    ]
    missed = f"Deadline missed: Glance ({again})"
    assert sorted(told(world, again)) == [("asha", "in_app", missed), ("bina", "in_app", missed)]


def test_a_moved_case_still_says_what_its_missed_deadline_did(world: World) -> None:
    """The engine keeps the release a deadline fired on, though the case is moved to one whose
    step has no deadline."""
    code = world.start("fast", "Again")
    until = time.monotonic() + 90  # an idle engine looks for due jobs once a minute
    while world.names(code) != ["Look Again"]:
        assert time.monotonic() < until, "the engine did not end the step"
        time.sleep(0.5)

    def breaches() -> list[Any]:
        return [e for e in world.detail(code)["events"] if e["kind"] == "sla_breach"]

    was = breaches()
    assert [(e["outcome"], e["label"], e["deadline"]) for e in was] == [
        ("outcome", "No", "when it was due")
    ]
    now = "select release_version from app.cases where code = %s"
    [[old]] = vault_sql("qsr", now, code)
    doc = workflow()
    del doc["flows"][1]["stages"][0]["tasks"][0]["sla"]

    async def publish_as(draft: dict[str, Any], move: bool = False) -> None:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            body = json.dumps(draft)
            vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", body)
            await publish(ctx, stack.registry.engine(), None)
            if move:
                await migration.start(ctx, old, [code], None)
                for _ in range(120):
                    if (await migration.moves(ctx))[0].status != "running":
                        break
                    await asyncio.sleep(0.5)

    try:
        asyncio.run(publish_as(doc, move=True))
        [[new]] = vault_sql("qsr", now, code)
        assert new > old
        assert breaches() == was
    finally:
        asyncio.run(publish_as(workflow()))


def fire(task_id: str) -> None:
    """Run every timer of the step's process, as its deadlines would. Those that leave a step with
    no holder go first: the engine promises no order among timers of one moment, and a person
    assigned before that would lose the step again."""
    with engine_client("qsr") as op:
        instance = op.get(f"task/{task_id}").json()["processInstanceId"]
        jobs = vault_sql(
            "qsr",
            "select id_ from operaton.act_ru_job where process_instance_id_ = %s"
            " order by handler_cfg_ !~ '_esc[0-9]+$', handler_cfg_",
            instance,
        )
        assert jobs
        for (job,) in jobs:
            ran = op.post(f"job/{job}/execute")
            assert ran.status_code == 204, ran.text


def handed_steps(w: World) -> tuple[str, dict[str, str]]:
    """A site of the flow whose steps can be handed on: its code, and its steps by name."""
    values = {"site_name": uuid.uuid4().hex, "boss": str(w.users["ravi"])}
    body = {"flow": "handed", "values": values}
    code: str = w.call("asha", "POST", "/app/cases", 201, json=body)["code"]

    def steps() -> dict[str, str]:
        found = w.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
        return {t["name"]: t["id"] for t in found} if len(found) == len(LATE) else {}

    return code, eventually(steps)


def test_a_deadline_leaves_a_step_to_whom_it_was_handed_by_hand(world: World) -> None:
    """Issue 506: Noor was given four steps by hand before their deadlines reassign them, to a
    person, a level and her own role. She and whoever each deadline names can still do it. One
    nobody handed on goes to its deadline's person alone, as ever."""
    _, steps = handed_steps(world)
    why = {"target": {"role": "fixer"}, "reason": "Hers"}
    for name, task_id in steps.items():
        if name != "Not Handed":
            world.call("asha", "POST", f"/app/tasks/{task_id}/escalate", json=why)
    fire(steps["To Boss"])
    with engine_client("qsr") as op:
        held = {n: op.get(f"task/{t}").json()["assignee"] for n, t in steps.items()}
    assert held == dict.fromkeys(LATE) | {"Not Handed": str(world.users["asha"])}
    for name, task_id in steps.items():
        url = f"/app/tasks/{task_id}"
        assert world.call(LATE[name][1], "GET", url)["editable"], name
        if name == "Not Handed":
            assert not world.call("bina", "GET", url, 404).get("editable")
            continue
        world.call("bina", "GET", url, 404)  # it was hers before: no longer
        assert world.call("noor", "GET", url)["editable"], name
        key = {"Idempotency-Key": str(uuid.uuid4())}
        sent = world.call("noor", "POST", f"{url}/submit", json={"values": {}}, headers=key)
        assert sent["status"] == "committed", name


def test_a_reassignment_after_a_hand_over_replaces_it(world: World) -> None:
    """Issue 506: handed to Noor's role, then given to Noor by a supervisor: the deadline takes it
    from her for its own person, who holds it. Her role is offered it still, for when he puts it
    back: a deadline only takes away the groups the flow itself names."""
    _, steps = handed_steps(world)
    task_id = steps["To Boss"]
    why = {"target": {"role": "fixer"}, "reason": "Hers"}
    world.call("asha", "POST", f"/app/tasks/{task_id}/escalate", json=why)
    body = {"user_id": str(world.users["noor"]), "reason": "Noor herself"}
    world.call("ravi", "POST", f"/app/tasks/{task_id}/assignee", json=body)
    fire(task_id)
    with engine_client("qsr") as op:
        assert op.get(f"task/{task_id}").json()["assignee"] == str(world.users["ravi"])
        links = op.get(f"task/{task_id}/identity-links", params={"type": "candidate"}).json()
        assert [(x["userId"], x["groupId"]) for x in links] == [(None, "role__fixer")]


def test_a_deadline_leaves_a_step_with_the_several_people_it_was_given_to(world: World) -> None:
    """Issue 712: Ravi gave it to Asha and Bina, and Asha took it. The deadline's own person may do
    it too, and both of them still can."""
    _, steps = handed_steps(world)
    task_id = steps["To Boss"]
    url = f"/app/tasks/{task_id}"
    body = {"user_ids": [str(world.users[p]) for p in ("asha", "bina")], "reason": "Either"}
    world.call("ravi", "POST", f"{url}/assignee", json=body)
    world.call("asha", "POST", f"{url}/claim")
    fire(task_id)
    with engine_client("qsr") as op:
        assert op.get(f"task/{task_id}").json()["assignee"] is None
    for who in ("asha", "bina", "ravi"):
        assert world.call(who, "GET", url)["editable"], who


@pytest.mark.parametrize("given", [True, False])
def test_on_default_settings_too_a_deadline_leaves_it_with_the_people_it_was_given_to(
    world: World, given: bool
) -> None:
    """Issue 712: Bina, the case's boss, is offered it by the first deadline and would lose it to
    the second, as Asha's group would. Given it by hand, both keep it beside the auditor."""
    values = {"site_name": uuid.uuid4().hex, "boss": str(world.users["bina"])}
    body = {"flow": "plain", "values": values}
    code = world.call("asha", "POST", "/app/cases", 201, json=body)["code"]
    listed = f"/app/tasks?scope=mine&case={code}"
    [task] = eventually(lambda: world.call("asha", "GET", listed))
    url = f"/app/tasks/{task['id']}"
    if given:
        people = [str(world.users[p]) for p in ("asha", "bina")]
        world.call("meera", "POST", f"{url}/assignee", json={"user_ids": people, "reason": "Any"})
    fire(task["id"])
    assert world.call("omar", "GET", url)["editable"]
    for who in ("asha", "bina"):
        if given:
            assert world.call(who, "GET", url)["editable"], who
        else:
            world.call(who, "GET", url, 404)


def test_two_hand_overs_at_once_the_second_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 506: Asha and Bina both have the step open, which nobody holds, and hand it on to
    different roles. The one that comes second lost the step to the first: 409."""
    _, steps = handed_steps(world)
    task_id, moving = steps["To Level"], reassign.moving

    async def race() -> list[Any]:
        both, here = asyncio.Event(), []

        def together(ctx: ClientContext, case_id: uuid.UUID) -> Any:
            here.append(case_id)
            if len(here) == 2:
                both.set()

            @asynccontextmanager
            async def later() -> Any:
                await asyncio.wait_for(both.wait(), 20)  # each has looked at the step by now
                async with moving(ctx, case_id) as conn:
                    yield conn

            return later()

        monkeypatch.setattr(reassign, "moving", together)
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            calls = [
                escalate.escalate(
                    ctx,
                    world.users[who],
                    task_id,
                    escalate.EscalateIn(target=escalate.RoleTarget(role=role), reason="Not mine"),
                )
                for who, role in (("asha", "fixer"), ("bina", "auditor"))
            ]
            return await asyncio.gather(*calls, return_exceptions=True)

    done = asyncio.run(race())
    (won,) = [d for d in done if isinstance(d, escalate.EscalateOut)]
    (lost,) = [d for d in done if isinstance(d, Conflict)]
    assert "changed hands" in str(lost)
    with engine_client("qsr") as op:
        links = op.get(f"task/{task_id}/identity-links").json()
    assert [x["groupId"] for x in links] == [f"role__{won.target_label.lower()}"]

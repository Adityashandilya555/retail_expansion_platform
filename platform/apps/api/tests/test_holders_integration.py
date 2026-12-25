"""A list shows who holds each case's open steps (issue 460), and the case's own page every open
step and what its SLA escalated (issue 463), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

One stage with a Design L1 step and a Budget L1 step (the template's finance team) at once. The unit
side (the masking, the preview, the number of queries): test_holders.py; the filters themselves run
in the table: case_table/Block.test.tsx.
"""

import argparse
import asyncio
import json
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import users
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_worker import notify

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "holders.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("design", 1)],
    "bina": [("design", 1)],
    "finn": [("budget", 1)],
    "sup": [("legal", 3)],
    "mira": [],  # the Business admin
}
START = {"store_name": "Koramangala", "city": "Bengaluru"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """people's one-stage flow with its two lanes given to Design and to Budget, whose step is due
    in two days and goes to its next level after one. A metro site over 5 lakh is urgent (issue
    558), which Legal's level 3 may change."""
    doc = people_workflow()
    doc["fields"] |= {
        "metro": {"type": "yes_no", "label": "Metro"},
        "rent": {"type": "currency", "label": "Rent"},
    }
    doc["forms"]["start"]["sections"][0]["rows"] += [[{"field": "metro"}], [{"field": "rent"}]]
    doc.setdefault("rules", {})["urgency"] = {
        "name": "Urgency",
        "inputs": ["metro", "rent"],
        "outputs": [{"key": "level", "type": "text"}],
        "rows": [
            {
                "when": [{"op": "is_true"}, {"op": "gt", "value": 500000}],
                "then": {"level": "urgent"},
            }
        ],
    }
    doc["flows"][0]["priority"] = {
        "table": {"rule": "urgency", "output": "level"},
        "set_by": [{"department": "legal", "level": 3}],
    }
    stage = doc["flows"][0]["stages"][0]
    for lane, department in zip(stage["tasks"][0]["lanes"], ("design", "budget"), strict=True):
        lane[0]["performer"] = {"department": department, "level": 1}
    lane[0]["sla"] = {
        "due": "P2D",
        "escalate": [{"after": "P1D", "from": "created", "to": "next_level"}],
    }
    doc["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    doc["flows"][0]["escalate_to"] = [{"role": "business_admin"}]
    doc["flows"][0]["escalate_action"] = "reassign"  # issue 506
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    ids: dict[str, str]

    def auth(self, who: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=self.ids[who]))

    def start(self, **values: Any) -> str:
        started = self.http.post(
            "/app/cases",
            json={"flow": "store_launch", "values": {**START, **values}},
            headers=self.auth("sup"),
        )
        assert started.status_code == 201, started.text
        code: str = started.json()["code"]
        return code

    def step(self, who: str, code: str) -> str:
        """The one open step of the case offered to `who`."""

        def found() -> list[dict[str, Any]]:
            return list(self.get(who, f"/app/tasks?case={code}"))

        (task,) = eventually(found)
        return str(task["id"])

    def post(self, who: str, task_id: str, action: str, **body: Any) -> None:
        url = f"/app/tasks/{task_id}/{action}"
        response = self.http.post(url, json=body or None, headers=self.auth(who))
        assert response.status_code == 200, response.text

    def holders(self, code: str) -> dict[str, tuple[str, str | None]]:
        """Department → (state, who or which group), as Legal's supervisor lists the case."""
        (row,) = [r for r in self.get("sup", "/app/cases") if r["code"] == code]
        assert row["open_tasks"] == len(row["holders"])
        return {
            h["departments"][0]["key"]: (h["state"], h["name"] or h["group"])
            for h in row["holders"]
        }

    def get(self, who: str, path: str) -> Any:
        response = self.http.get(path, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vault()
        cache_clear()
        ids: dict[str, str] = {}
        for key, memberships in PEOPLE.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status) values (%s, %s, 'active')"
                " returning id",
                f"{key}@{DOMAIN}",
                key.capitalize(),
            )
            ids[key] = str(uid)
            for department, level in memberships:
                vault_sql(
                    "pilot",
                    "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
                    uid,
                    department,
                    level,
                )
        vault_sql(
            "pilot", "insert into app.role_holders values (%s, 'business_admin')", ids["mira"]
        )

        async def setup() -> tuple[uuid.UUID, str]:
            client_id, slug = await register("pilot", "pilot")
            try:
                vault_sql(
                    "pilot",
                    "insert into app.drafts (id, workflow, template_key)"
                    " values (1, %s::jsonb, 'x')",
                    json.dumps(workflow()),
                )
                async with Stack() as stack:
                    ctx = await stack.ctx(slug)
                    await publish(ctx, stack.registry.engine(), None)
                    for uid in ids.values():
                        await users.sync_user(ctx, uuid.UUID(uid))
            except BaseException:
                # a registry row left behind is sealed with this module's key: the reconciler
                # tests that run later read every client and couldn't open it
                await platform_sql("delete from platform.clients where id = :id", id=client_id)
                clear_vault()
                raise
            return client_id, slug

        client_id, slug = asyncio.run(setup())
        try:
            with TestClient(create_app(), base_url="https://testserver") as http:
                yield World(http, slug, ids)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def test_the_list_shows_both_departments_holders(world: World) -> None:
    """AC 1: a site with open steps in Design and Finance shows both, taken or not."""
    code = world.start()
    drawing, costing = world.step("asha", code), world.step("finn", code)
    waiting = {"design": ("not_taken", "Design · L1"), "budget": ("not_taken", "Budget · L1")}
    assert world.holders(code) == waiting
    world.post("asha", drawing, "claim")
    world.post("finn", costing, "claim")
    both = {"design": ("taken", "Asha"), "budget": ("taken", "Finn")}
    assert world.holders(code) == both
    # Bina only helps: the step is still Asha's
    world.post("asha", drawing, "delegate", to=world.ids["bina"])
    assert world.holders(code) == both
    world.post("finn", costing, "unclaim")
    assert world.holders(code) == {**both, "budget": waiting["budget"]}


def test_an_urgent_site_is_marked_and_its_steps_come_first(world: World) -> None:
    """Issue 558, both criteria: its table marks it, an allowed person puts it back."""
    before = world.start(metro=True, rent=500000)  # not over 5 lakh
    urgent, after = world.start(metro=True, rent=500001), world.start(rent=900000)

    def listed() -> dict[str, str]:
        return {r["code"]: r["priority"] for r in world.get("sup", "/app/cases")}

    def inbox() -> list[tuple[str, int]]:
        """Asha's steps of the three sites, in her inbox's order."""
        mine = [(t["case_code"], t["priority"]) for t in world.get("asha", "/app/tasks")]
        return [t for t in mine if t[0] in (before, urgent, after)]

    assert world.step("asha", urgent) and world.step("asha", after)  # both have reached her
    assert {listed()[before], listed()[after]} == {"normal"} and listed()[urgent] == "urgent"
    assert inbox() == [(urgent, 100), (before, 50), (after, 50)]

    url, body = f"/app/cases/{urgent}/priority", {"level": "normal", "reason": "Rent is agreed"}
    refused = world.http.post(url, json=body, headers=world.auth("asha"))
    assert refused.status_code == 403, refused.text  # Design L1 isn't in `set_by`
    done = world.http.post(url, json=body, headers=world.auth("sup"))
    assert done.status_code == 200, done.text
    assert listed()[urgent] == "normal"
    assert inbox() == [(before, 50), (urgent, 50), (after, 50)]
    page = world.get("sup", f"/app/cases/{urgent}")
    assert page["can_set_priority"] and page["priority_by_hand"]
    told = [
        (e["old"], e["new"], e["by_name"], e["reason"])
        for e in page["events"]
        if e["kind"] == "priority"
    ]
    assert told == [
        ("normal", "urgent", None, None),
        ("urgent", "normal", "Sup", "Rent is agreed"),
    ]


def test_design_not_taken_tells_the_untaken_design_step_from_an_untaken_other(
    world: World,
) -> None:
    """AC 2: what the table filters by: only the second site has an untaken Design step."""
    taken, untaken = world.start(), world.start()
    world.post("asha", world.step("asha", taken), "claim")
    world.post("finn", world.step("finn", untaken), "claim")
    rows = {r["code"]: r["holders"] for r in world.get("sup", "/app/cases")}
    found = {
        code
        for code in (taken, untaken)
        if any(
            h["state"] == "not_taken" and "design" in [d["key"] for d in h["departments"]]
            for h in rows[code]
        )
    }
    assert found == {untaken}


def test_a_design_person_reads_the_open_finance_step_on_the_case_page(world: World) -> None:
    """Issue 463, AC 1: its name, holder and due date, and nothing that opens it."""
    code = world.start()
    costing = world.step("finn", code)
    world.post("finn", costing, "claim")
    page = world.get("asha", f"/app/cases/{code}")
    (line,) = [s for s in page["open_steps"] if not s["own_department"]]
    assert line["name"] and line["due"]
    assert [d["key"] for d in line["holder"]["departments"]] == ["budget"]
    assert (line["holder"]["state"], line["holder"]["name"]) == ("taken", "Finn")
    # only the line: the step isn't among her tasks, its id isn't told, and it doesn't open
    assert line["task"] is None and costing not in [t["id"] for t in page["tasks"]]
    refused = world.http.get(f"/app/tasks/{costing}", headers=world.auth("asha"))
    assert refused.status_code in (403, 404)
    # a colleague who only helps isn't the holder
    drawing = world.step("asha", code)
    world.post("asha", drawing, "claim")
    world.post("asha", drawing, "delegate", to=world.ids["bina"])
    (helped,) = [t for t in world.get("bina", f"/app/cases/{code}")["tasks"] if t["can_act"]]
    assert helped["assignee"] == world.ids["asha"]


def test_an_automatic_escalation_shows_when_and_to_whom(world: World) -> None:
    """Issue 463, AC 2: the engine's timer fires with nobody there; the activity tells."""
    code = world.start()
    costing = world.step("finn", code)
    time.sleep(2)  # a link added within a second of the step's start is one of its creation
    before = datetime.now(UTC).replace(microsecond=0)
    with engine_client("pilot") as op:
        instance = op.get(f"task/{costing}").json()["processInstanceId"]
        jobs = op.get("job", params={"processInstanceId": instance}).json()
        kinds = {
            j["id"]: op.get(f"job-definition/{j['jobDefinitionId']}").json()["jobType"]
            for j in jobs
        }
        (timer,) = [j for j, kind in kinds.items() if kind == "timer-task-listener"]
        # due now, for the engine to fire: run by hand, the log would name the service account
        due = {"duedate": before.strftime("%Y-%m-%dT%H:%M:%S.000+0000")}
        assert op.put(f"job/{timer}/duedate", json=due).status_code == 204
        # (an idle engine looks for due timers once a minute)
        assert eventually(lambda: op.get(f"job/{timer}").status_code == 404, wait=90)

    async def worker_pass() -> None:
        async with Stack() as stack:
            await notify.poll(await stack.ctx(world.slug), datetime.now(UTC), Counter())

    for _ in range(2):  # the next pass reads the same history again: still one line
        asyncio.run(worker_pass())
    events = world.get("asha", f"/app/cases/{code}")["events"]
    (raised,) = [e for e in events if e["kind"] == "escalated"]
    assert (raised["to_name"], raised["by"], raised["action"]) == ("Budget · L2", None, None)
    assert before <= datetime.fromisoformat(raised["at"]) <= datetime.now(UTC)


def test_a_step_handed_over_by_hand_is_taken_and_finished_by_the_role(world: World) -> None:
    """Issue 506, the acceptance criterion: Finance hands its step over to Business admin, whose
    holder takes and finishes it. It is no longer Finance's, and one line tells who and why."""
    code = world.start()
    costing = world.step("finn", code)
    world.post("finn", costing, "claim")
    (offered,) = world.get("finn", f"/app/tasks/{costing}/escalate")
    assert (offered["label"], offered["action"]) == ("Business admin", "reassign")
    inbox = f"/app/tasks?case={code}"
    assert world.get("mira", inbox) == []

    to = {"role": "business_admin"}
    world.post("finn", costing, "escalate", target=to, reason="Over my limit")
    with engine_client("pilot") as op:
        links = op.get(f"task/{costing}/identity-links").json()
        assert [(x["type"], x["groupId"]) for x in links] == [("candidate", "role__business_admin")]
        # no "Escalation" task beside it
        open_now = op.get("task", params={"processInstanceBusinessKey": code}).json()
        assert len(open_now) == 2
    (row,) = [r for r in world.get("sup", "/app/cases") if r["code"] == code]
    offered_to = [(h["state"], h["group"]) for h in row["holders"]]
    assert ("not_taken", "Role: Business admin") in offered_to
    assert world.get("finn", inbox) == []
    gone = world.http.post(f"/app/tasks/{costing}/claim", headers=world.auth("finn"))
    assert gone.status_code in (403, 404)

    assert world.step("mira", code) == costing
    world.post("mira", costing, "claim")
    headers = {**world.auth("mira"), "Idempotency-Key": f"hand-over-{costing}"}
    url = f"/app/tasks/{costing}/submit"
    sent = world.http.post(url, json={"values": {"fssai_no": "10019022000001"}}, headers=headers)
    assert sent.status_code == 200, sent.text
    with engine_client("pilot") as op:
        (done,) = op.get("history/task", params={"taskId": costing}).json()
    assert (done["assignee"], done["deleteReason"]) == (world.ids["mira"], "completed")

    async def worker_pass() -> None:
        async with Stack() as stack:
            await notify.poll(await stack.ctx(world.slug), datetime.now(UTC), Counter())

    asyncio.run(worker_pass())  # reads the engine's log: what a person did isn't the SLA's
    events = world.get("sup", f"/app/cases/{code}")["events"]
    (raised,) = [e for e in events if e["kind"] == "escalated"]
    assert (raised["by_name"], raised["to_name"]) == ("Finn", "Business admin")
    assert (raised["action"], raised["reason"]) == ("handover", "Over my limit")

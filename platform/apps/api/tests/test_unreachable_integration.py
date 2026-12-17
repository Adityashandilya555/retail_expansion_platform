"""Steps no one can take (#423) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

pilot runs one stage with two steps at once: Licence review (Legal L3, which only Lena holds) and
Licence filing (Budget L1, Sam's), whose approval is Legal L3's. Lena leaving makes every Legal
L3 step one no one can take; the client admin sees it under Needs attention, fixes it in People,
gives the steps to Sam (refused for the approval of what Sam filed), and offers a step of a
retired department to Design L1. Other tests' people stay in this vault, so the levels here are
ones none of them holds. The tests share one module world and run in file order.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import unreachable, users
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "unreach.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE: dict[str, tuple[str, list[tuple[str, int]], bool]] = {  # name, memberships, client admin
    "admin": ("Client Admin", [], True),
    "sam": ("Sam", [("budget", 1)], False),
    "lena": ("Lena", [("legal", 3)], False),
    "dana": ("Dana", [("design", 1)], False),
    "gia": ("Gia", [], False),
    "nora": ("Nora", [("design", 2)], False),
}
START = {"store_name": "Koramangala", "city": "Bengaluru"}
REASON = "Lena left; Sam covers Legal L3 until we hire"
APPROVAL = "zm:un_file__appr_legal_L3"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """qsr with one stage: Licence review (Legal L3) beside Licence filing (Budget L1), whose
    approval is Legal L3's and never the filer's."""
    doc = people_workflow()  # its KPIs and pages fit a flow of one stage, `statutory`
    flow = doc["flows"][0]
    flow["start"]["performers"] = [{"department": "budget", "level": 1, "or_above": True}]
    check = {
        "id": "un_check",
        "name": "Licence review",
        "performer": {"department": "legal", "level": 3},
        "form": "qsr_licences",
    }
    filing = {
        "id": "un_file",
        "name": "Licence filing",
        "performer": {"department": "budget", "level": 1},
        "form": "qsr_licences",
        "approval": {
            "chain": [{"approver": {"department": "legal", "level": 3}}],
            "allow_self": False,
        },
    }
    flow["stages"][0]["tasks"] = [{"key": "licences", "lanes": [[check], [filing]]}]
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    client_id: uuid.UUID
    slug: str
    owner: dict[str, str]
    ids: dict[str, str]
    codes: list[str] = field(default_factory=list)
    """The cases Sam started, in order."""

    def auth(self, who: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=self.ids[who]))

    def causes(self) -> list[dict[str, Any]]:
        response = self.http.get("/app/admin/attention/unreachable", headers=self.auth("admin"))
        assert response.status_code == 200, response.text
        return response.json()

    def cause(self, key: str) -> dict[str, Any] | None:
        return next((c for c in self.causes() if c["key"] == key), None)

    def tasks(self, who: str, case: str | None = None) -> list[dict[str, Any]]:
        params = {"case": case} if case else {}
        response = self.http.get("/app/tasks", params=params, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()

    def task(self, who: str, form_key: str, case: str) -> dict[str, Any]:
        found = eventually(lambda: [t for t in self.tasks(who, case) if t["form_key"] == form_key])
        assert len(found) == 1, (who, form_key, found)
        return found[0]

    def start(self) -> str:
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": START}, headers=self.auth("sam")
        )
        assert started.status_code == 201, started.text
        self.codes.append(started.json()["code"])
        return self.codes[-1]

    def patch(self, who: str, **body: Any) -> None:
        path = f"/app/admin/users/{self.ids[who]}"
        response = self.http.patch(path, json=body, headers=self.auth("admin"))
        assert response.status_code == 200, response.text

    def act(self, action: str, **body: Any) -> Any:
        return self.http.post(
            f"/app/admin/attention/unreachable/{action}", json=body, headers=self.auth("admin")
        )

    def reassigned(self, code: str) -> list[dict[str, Any]]:
        response = self.http.get(f"/app/cases/{code}", headers=self.auth("sam"))
        assert response.status_code == 200, response.text
        return [e for e in response.json()["events"] if e["kind"] == "reassigned"]


def engine_task(task_id: str) -> dict[str, Any]:
    with engine_client("pilot") as op:
        found = op.get(f"task/{task_id}")
        found.raise_for_status()
        return found.json()


def candidates(task_id: str) -> tuple[list[str], list[str]]:
    with engine_client("pilot") as op:
        links = op.get(f"task/{task_id}/identity-links", params={"type": "candidate"}).json()
    return (
        sorted(x["groupId"] for x in links if x.get("groupId")),
        sorted(x["userId"] for x in links if x.get("userId")),
    )


def relink(task_id: str, drop: str, add: dict[str, str]) -> None:
    """Make the engine's candidates what a retired department or a named person leaves."""
    with engine_client("pilot") as op:
        gone = {"groupId": drop, "type": "candidate"}
        op.post(f"task/{task_id}/identity-links/delete", json=gone).raise_for_status()
        op.post(
            f"task/{task_id}/identity-links", json={**add, "type": "candidate"}
        ).raise_for_status()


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
        for key, (name, memberships, admin) in PEOPLE.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status, is_client_admin)"
                " values (%s, %s, 'active', %s) returning id",
                f"{key}@{DOMAIN}",
                name,
                admin,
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

        async def setup() -> tuple[uuid.UUID, str, uuid.UUID]:
            client_id, slug = await register("pilot", "pilot")
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                for uid in ids.values():
                    await users.sync_user(ctx, uuid.UUID(uid))
                owner = await users.create_owner(
                    stack.registry, f"owner+{slug}@{DOMAIN}", "Owner", "x" * 16
                )
            return client_id, slug, owner

        client_id, slug, owner = asyncio.run(setup())
        try:
            with TestClient(create_app(), base_url="https://testserver") as http:
                owner_token = bearer(token("owner", client=None, sub=str(owner)))
                yield World(http, client_id, slug, owner_token, ids)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :id", id=owner))
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


L3 = "group:legal__L3"
LEGAL_L3 = "Legal & Statutory · L3"


def test_an_empty_level_lists_its_step_with_its_site_and_wait(world: World) -> None:
    """AC 1: the only Legal L3 person leaves while a site waits at a Legal L3 step."""
    code = world.start()
    step = world.task("lena", "zm:un_check", code)
    assert world.cause(L3) is None  # Lena can take it
    world.patch("lena", status="deactivated")
    cause = world.cause(L3)
    assert cause is not None
    assert (cause["label"], cause["kind"], cause["department"], cause["level"]) == (
        LEGAL_L3,
        "group",
        "legal",
        3,
    )
    assert cause["sites"] == 1 and [s["task_id"] for s in cause["steps"]] == [step["id"]]
    (only,) = cause["steps"]
    assert (only["case_code"], only["step"], only["stage"]) == (
        code,
        "Licence review",
        "Statutory licences",
    )
    opened = datetime.fromisoformat(engine_task(step["id"])["created"])
    assert datetime.fromisoformat(cause["since"]) == datetime.fromisoformat(only["since"])
    assert abs((datetime.fromisoformat(only["since"]) - opened).total_seconds()) < 1
    # Budget L1's filing step is Sam's: not listed
    assert all(s["step"] != "Licence filing" for c in world.causes() for s in c["steps"])
    # the owner sees the same through the console
    path = f"/owner/clients/{world.client_id}/attention/unreachable"
    owned = world.http.get(path, headers=world.owner)
    assert owned.status_code == 200, owned.text
    assert next(c for c in owned.json() if c["key"] == L3)["steps"] == cause["steps"]


def test_fix_in_people_makes_the_cause_reachable_without_touching_the_step(world: World) -> None:
    """AC 2: Gia gets Legal L3 in People; the step is hers to take at once, still unassigned."""
    (step,) = world.cause(L3)["steps"]  # type: ignore[index]
    world.patch("gia", memberships=[{"department": "legal", "level": 3, "scope": "own"}])
    assert world.cause(L3) is None
    assert step["task_id"] in {t["id"] for t in world.tasks("gia")}
    assert engine_task(step["task_id"])["assignee"] is None
    world.patch("gia", memberships=[])  # Legal L3 is empty again for the next tests
    assert world.cause(L3) is not None


def test_giving_seven_steps_to_sam_refuses_only_the_approval_of_what_sam_filed(
    world: World,
) -> None:
    """AC 3 and 4: seven Legal L3 reviews and the approval of Sam's filing; Sam gets the seven,
    each case's activity names the client admin and the reason, the approval is refused."""
    for _ in range(6):
        world.start()
    first = world.codes[0]
    filing = world.task("sam", "zm:un_file", first)
    sent = world.http.post(
        f"/app/tasks/{filing['id']}/submit",
        json={"values": {"fssai_no": "FS-1"}},
        headers={**world.auth("sam"), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert sent.status_code == 200, sent.text
    cause = eventually(lambda: world.cause(L3), lambda c: c is not None and len(c["steps"]) == 8)
    assert cause is not None and len(cause["steps"]) == 8 and cause["sites"] == 7
    approval = next(s["task_id"] for s in cause["steps"] if s["step"] != "Licence review")
    reviews = [s["task_id"] for s in cause["steps"] if s["step"] == "Licence review"]
    assert len(reviews) == 7

    ids = [s["task_id"] for s in cause["steps"]]
    assert (
        world.act("give", task_ids=ids, user_id=world.ids["lena"], reason=REASON).status_code == 422
    )  # Lena isn't active
    assert world.act("give", task_ids=ids, user_id=world.ids["sam"], reason=" ").status_code == 422
    missing = world.act("give", task_ids=["no-such-task"], user_id=world.ids["sam"], reason="x")
    assert missing.status_code == 404, missing.text

    given = world.act("give", task_ids=ids, user_id=world.ids["sam"], reason=REASON)
    assert given.status_code == 200, given.text
    assert sorted(given.json()["done"]) == sorted(reviews)
    (refused,) = given.json()["refused"]
    assert refused["task_id"] == approval and "someone else must approve" in refused["reason"]
    for task_id in reviews:
        assert engine_task(task_id)["assignee"] == world.ids["sam"]
    assert engine_task(approval)["assignee"] is None
    for code in world.codes:
        (event,) = world.reassigned(code)
        assert (event["by_name"], event["to_name"], event["reason"]) == (
            "Client Admin",
            "Sam",
            REASON,
        )
    rows = vault_sql(
        "pilot",
        "select kind, by_kind, count(*) from app.task_reassignments group by 1, 2",
    )
    assert rows == [("admin", "client", 7)]
    left = world.cause(L3)
    assert left is not None and [s["task_id"] for s in left["steps"]] == [approval]
    # giving it again is refused as taken: someone can take it now
    again = world.act("give", task_ids=reviews[:1], user_id=world.ids["dana"], reason="x")
    assert again.json() == {
        "done": [],
        "refused": [{"task_id": reviews[0], "reason": unreachable.NOT_LISTED}],
    }


def test_a_retired_departments_step_offered_to_design_l1_goes_to_dana(world: World) -> None:
    """AC 5: a step left with only a department the live release no longer has."""
    code = world.codes[1]
    step = world.task("sam", "zm:un_file", code)
    relink(step["id"], "budget__L1", {"groupId": "audit__L1"})
    cause = world.cause("group:audit__L1")
    assert cause is not None and [s["task_id"] for s in cause["steps"]] == [step["id"]]
    assert (cause["department"], cause["level"]) == ("audit", 1)

    body = {"task_ids": [step["id"]]}
    nobody = world.act("offer", **body, department="legal", level=3)  # nobody active holds it
    assert nobody.status_code == 422, nobody.text
    retired = world.act("offer", **body, department="audit", level=1)
    assert retired.status_code == 422, retired.text

    offered = world.act("offer", **body, department="design", level=1)
    assert offered.status_code == 200, offered.text
    assert offered.json() == {"done": [step["id"]], "refused": []}
    assert world.cause("group:audit__L1") is None
    assert candidates(step["id"]) == (["design__L1"], [])
    assert step["id"] in {t["id"] for t in world.tasks("dana")}
    moved = world.reassigned(code)[-1]
    assert (moved["by_name"], moved["to_name"]) == ("Client Admin", "Design · L1")


def test_a_departed_candidate_and_a_departed_assignee_are_causes_of_their_own(
    world: World,
) -> None:
    """A named candidate who left, given to Dana; a step held by someone who left, offered."""
    named = world.task("sam", "zm:un_file", world.codes[2])["id"]
    relink(named, "budget__L1", {"userId": world.ids["nora"]})
    review = next(
        t["id"] for t in world.tasks("sam", world.codes[3]) if t["form_key"] == "zm:un_check"
    )
    assert world.cause(f"candidate:{world.ids['nora']}") is None  # Nora is active
    world.patch("nora", status="deactivated")
    # deactivating hands over what she held (#333): a step assigned to her from now on (a person
    # field naming her, say) is one only the client admin can move
    with engine_client("pilot") as op:
        op.post(f"task/{review}/assignee", json={"userId": world.ids["nora"]}).raise_for_status()
    candidate = world.cause(f"candidate:{world.ids['nora']}")
    assert candidate is not None and candidate["label"] == "Nora (not active)"
    assert [s["task_id"] for s in candidate["steps"]] == [named]
    assignee = world.cause(f"assignee:{world.ids['nora']}")
    assert assignee is not None and assignee["label"] == "Nora, who has left"
    assert [s["task_id"] for s in assignee["steps"]] == [review]

    given = world.act("give", task_ids=[named], user_id=world.ids["dana"], reason="Nora left")
    assert given.json() == {"done": [named], "refused": []}
    assert engine_task(named)["assignee"] == world.ids["dana"]
    offered = world.act("offer", task_ids=[review], department="design", level=1)
    assert offered.json() == {"done": [review], "refused": []}
    assert engine_task(review)["assignee"] is None and candidates(review)[0] == [
        "design__L1",
        "legal__L3",
    ]
    assert {c["key"] for c in world.causes()} == {L3}  # only the refused approval is left


def test_the_worker_tells_the_client_admins_once_a_day_a_cause(world: World) -> None:
    async def go() -> list[int]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            return [(await unreachable.announce(ctx))[unreachable.KIND] for _ in range(2)]

    assert asyncio.run(go()) == [1, 0]
    ((payload,),) = vault_sql(
        "pilot", "select payload from app.events where kind = %s", unreachable.KIND
    )
    assert payload == {"label": LEGAL_L3, "steps": 1, "sites": 1}


def test_non_admins_get_403(world: World) -> None:
    sam = world.auth("sam")
    assert world.http.get("/app/admin/attention/unreachable", headers=sam).status_code == 403
    for action, body in (
        ("give", {"task_ids": ["t"], "user_id": world.ids["sam"], "reason": "x"}),
        ("offer", {"task_ids": ["t"], "department": "design", "level": 1}),
    ):
        response = world.http.post(
            f"/app/admin/attention/unreachable/{action}", json=body, headers=sam
        )
        assert response.status_code == 403, response.text
    # a client's token is no owner's
    path = f"/owner/clients/{world.client_id}/attention/unreachable"
    assert world.http.get(path, headers=world.auth("admin")).status_code in (401, 403)

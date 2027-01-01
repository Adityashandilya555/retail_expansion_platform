"""Take, Ask a colleague and Release leave the right holder (#553), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

One Legal L1 step (Licence check). Asha, Bina, Chitra, Dev and eight more are Legal L1; Sup is
Legal L3, who may release anyone's step. The tests share one module world and run in file order;
each starts its own case.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import delegation, reassign, step_drafts, users
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "holder.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
RACERS = [f"racer{n}" for n in range(8)]
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "chitra": [("legal", 1)],
    "dev": [("legal", 1)],
    "sup": [("legal", 3)],
    **{r: [("legal", 1)] for r in RACERS},
}
START = {"store_name": "Koramangala", "city": "Bengaluru"}
ANSWER = {"fssai_no": "10019022000001"}
FORM = "zm:ppl_l1"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """people's one-stage flow with only its Legal L1 step, which any Legal level may start."""
    doc = people_workflow()
    stage = doc["flows"][0]["stages"][0]
    (lone,) = [lane[0] for lane in stage["tasks"][0]["lanes"] if lane[0]["id"] == "ppl_l1"]
    stage["tasks"] = [lone]  # one step: a parallel block needs two lanes
    sup = {"department": "legal", "level": 3}
    doc["flows"][0]["controls"] = {"hold": {"who": [sup]}, "withdraw": {"who": [sup]}}
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


def engine_task(task_id: str) -> dict[str, Any]:
    with engine_client("pilot") as op:
        found = op.get(f"task/{task_id}")
        found.raise_for_status()
        return found.json()


@dataclass
class World:
    http: TestClient
    slug: str
    ids: dict[str, str]

    def auth(self, who: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=self.ids[who]))

    def start(self, **more: Any) -> str:
        started = self.http.post(
            "/app/cases",
            json={"flow": "store_launch", "values": {**START, **more}},
            headers=self.auth("sup"),
        )
        assert started.status_code == 201, started.text
        code: str = started.json()["code"]
        return code

    def step(self, code: str, who: str = "dev") -> str:
        def found() -> list[dict[str, Any]]:
            # a Legal L1 candidate lists it; the L3 supervisor sees it only under Team
            response = self.http.get("/app/tasks", params={"case": code}, headers=self.auth(who))
            assert response.status_code == 200, response.text
            return [t for t in response.json() if t["form_key"] == FORM]

        (task,) = eventually(found)
        return str(task["id"])

    def post(self, who: str, task_id: str, action: str, **body: Any) -> Any:
        headers = self.auth(who)
        if action == "submit":  # a submit is idempotent by its key (#26)
            headers = {**headers, "Idempotency-Key": str(uuid.uuid4())}
        return self.http.post(f"/app/tasks/{task_id}/{action}", json=body or None, headers=headers)

    def ok(self, who: str, task_id: str, action: str, **body: Any) -> dict[str, Any]:
        response = self.post(who, task_id, action, **body)
        assert response.status_code == 200, (who, action, response.text)
        out: dict[str, Any] = response.json()
        return out

    def ask(self, who: str, task_id: str, colleague: str) -> None:
        self.ok(who, task_id, "delegate", to=self.ids[colleague])

    def answer(self, who: str, task_id: str) -> None:
        done = self.ok(who, task_id, "submit", values=ANSWER)
        assert done["status"] == "resolved", done

    def detail(self, who: str, task_id: str) -> dict[str, Any]:
        response = self.http.get(f"/app/tasks/{task_id}", headers=self.auth(who))
        assert response.status_code == 200, response.text
        out: dict[str, Any] = response.json()
        return out


@contextmanager
def built(
    doc: dict[str, Any],
    people: dict[str, list[tuple[str, int]]],
    roles: dict[str, str] | None = None,
) -> Iterator[World]:
    """A client running `doc` with `people` (and who holds which role), gone afterwards."""
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vault()
        cache_clear()
        ids: dict[str, str] = {}
        for key, memberships in people.items():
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

        for key, role in (roles or {}).items():
            vault_sql(
                "pilot",
                "insert into app.role_holders (user_id, role) values (%s, %s)",
                ids[key],
                role,
            )

        async def setup() -> tuple[uuid.UUID, str]:
            client_id, slug = await register("pilot", "pilot")
            try:
                vault_sql(
                    "pilot",
                    "insert into app.drafts (id, workflow, template_key)"
                    " values (1, %s::jsonb, 'x')",
                    json.dumps(doc),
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


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        yield w


def test_a_second_question_comes_back_to_whoever_asked_it(world: World) -> None:
    """AC 1: Asha asked Bina, got the answer and released; Chitra takes the step and asks Dev,
    and Dev's answer comes back to Chitra (Operaton would hand it to Asha, its first owner)."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")
    world.ask("asha", step, "bina")
    world.answer("bina", step)
    assert engine_task(step)["assignee"] == world.ids["asha"]
    world.ok("asha", step, "unclaim")
    world.ok("chitra", step, "claim")
    world.ask("chitra", step, "dev")
    world.answer("dev", step)
    held = engine_task(step)
    assert (held["assignee"], held["owner"]) == (world.ids["chitra"], world.ids["chitra"])
    assert world.detail("chitra", step)["editable"] is True


def test_releasing_with_a_question_open_frees_the_step_for_anyone(world: World) -> None:
    """AC 2: a supervisor releases while Bina is asked: the question ends, Bina is told, and
    Asha can take the step and ask again."""
    step = world.step(world.start())
    world.ok("chitra", step, "claim")
    world.ask("chitra", step, "bina")
    world.ok("sup", step, "unclaim")
    freed = engine_task(step)
    assert (freed["assignee"], freed["owner"], freed["delegationState"]) == (None, None, None)
    open_rows = vault_sql(
        "pilot",
        "select count(*) from app.task_delegations where operaton_task_id = %s"
        " and resolved_at is null",
        step,
    )
    assert open_rows == [(0,)]
    told = vault_sql(
        "pilot",
        "select payload->>'user' from app.events where kind = %s and task_id = %s",
        reassign.HELP_CANCELLED,
        step,
    )
    assert told == [(world.ids["bina"],)]
    world.ok("asha", step, "claim")
    world.ask("asha", step, "dev")
    world.answer("dev", step)
    assert engine_task(step)["assignee"] == world.ids["asha"]


def test_a_step_reassigned_to_the_colleague_asked_is_theirs(world: World) -> None:
    """Asha asked Bina; a supervisor then reassigns the step to Bina. It is hers: the question
    ends, and her submit completes the step instead of answering Asha."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")
    world.ask("asha", step, "bina")
    world.ok("sup", step, "assignee", user_id=world.ids["bina"], reason="hers now")
    held = engine_task(step)
    assert (held["assignee"], held["owner"]) == (world.ids["bina"], None)
    done = world.ok("bina", step, "submit", values=ANSWER)
    assert done["status"] == "committed", done


def test_a_colleague_answers_part_of_the_form(world: World) -> None:
    """Issue 554: Bina fills one of the fields Asha asked for and leaves the required one. Asha
    sees whose it is and what is missing, is refused on just that, and submits once it is there."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")
    fields = ["licence_valid_until", "fssai_no"]
    world.ok("asha", step, "delegate", to=world.ids["bina"], fields=fields)
    asked = world.detail("bina", step)["delegation"]
    assert asked["fields"] == fields and asked["values"] is None
    wrong = world.post("bina", step, "submit", values={"licence_valid_until": "soon"})
    assert wrong.status_code == 422, wrong.text
    part = {"licence_valid_until": "2027-03-31"}
    assert world.ok("bina", step, "submit", values=part)["status"] == "resolved"
    mine = world.detail("asha", step)
    assert mine["editable"] is True and mine["prefill"] == part
    told = mine["delegation"]
    assert (told["by_name"], told["filled"], told["missing"]) == (
        "Bina",
        ["Valid until"],
        ["FSSAI number"],
    )
    refused = world.post("asha", step, "submit", values=part)
    assert refused.status_code == 422, refused.text
    assert [e["path"] for e in refused.json()["errors"]] == ["/fssai_no"]
    done = world.ok("asha", step, "submit", values={**part, **ANSWER})
    assert done["status"] == "committed", done


def test_who_released_a_step_sees_it_as_the_new_holders(world: World) -> None:
    """AC 4: Asha asked a colleague (so the engine named her owner) and released; Bina took it.
    Asha reads it as Bina's and can't edit it."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")
    world.ask("asha", step, "dev")
    world.answer("dev", step)
    world.ok("asha", step, "unclaim")
    world.ok("bina", step, "claim")
    seen = world.detail("asha", step)
    assert seen["editable"] is False
    refused = world.post("asha", step, "submit", values=ANSWER)
    assert refused.status_code in (403, 409), refused.text


def test_eight_people_taking_one_step_at_once_leave_one_holder(world: World) -> None:
    """AC 3: one gets it and seven see 409 "Someone else has taken this step", never a 500."""
    step = world.step(world.start())

    async def race() -> list[BaseException | None]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)

            async def take(who: str) -> BaseException | None:
                try:
                    await delegation.claim(ctx, uuid.UUID(world.ids[who]), step)
                except Exception as e:  # noqa: BLE001 - every outcome is counted below
                    return e
                return None

            return await asyncio.gather(*(take(r) for r in RACERS))

    outcomes = asyncio.run(race())
    assert sum(o is None for o in outcomes) == 1, outcomes
    lost = [o for o in outcomes if o is not None]
    assert all(isinstance(o, Conflict) for o in lost), lost  # 409: lost the race, or "With <name>"
    holder = engine_task(step)["assignee"]
    assert holder in {world.ids[r] for r in RACERS}


# --- saved answers (issue 478) -------------------------------------------------------------------


def save(w: World, who: str, step: str, version: int, **values: Any) -> Any:
    body = {"values": values, "version": version}
    return w.http.patch(f"/app/tasks/{step}/draft", json=body, headers=w.auth(who))


def saved(w: World, who: str, step: str, version: int, **values: Any) -> dict[str, Any]:
    response = save(w, who, step, version, **values)
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


def control(w: World, code: str, action: str) -> None:
    done = w.http.post(
        f"/app/cases/{code}/{action}", json={"reason": "checking"}, headers=w.auth("sup")
    )
    assert done.status_code == 200, done.text


def test_saved_answers_follow_the_step_through_every_hand_over(world: World) -> None:
    """AC: Take, Release, Reassign, Ask a colleague and a hold; nothing reaches the case until the
    submit."""
    code = world.start()
    step = world.step(code)
    refused = save(world, "asha", step, 0, fssai_no="1")
    assert refused.status_code == 409, refused.text  # nobody holds it
    world.ok("asha", step, "claim")
    assert saved(world, "asha", step, 0, **ANSWER)["version"] == 1
    world.ok("asha", step, "unclaim")
    waiting = world.detail("bina", step)  # she may take it: it says only that there is something
    assert waiting["draft"]["visible"] is False and waiting["prefill"] == {}

    world.ok("bina", step, "claim")
    mine = world.detail("bina", step)
    assert mine["prefill"] == ANSWER and mine["draft"]["fields"]["fssai_no"]["by_name"] == "Asha"
    assert world.detail("sup", step)["draft"] is None  # `holder` is the default

    world.ok("sup", step, "assignee", user_id=world.ids["chitra"], reason="Bina is on another case")
    world.ask("chitra", step, "dev")
    assert world.detail("dev", step)["prefill"] == ANSWER
    saved(world, "dev", step, 1, licence_valid_until="2027-01-31")
    world.ok("dev", step, "submit", values={"fssai_no": "2", "licence_valid_until": "2027-01-31"})
    control(world, code, "hold")
    control(world, code, "resume")
    back = world.detail("chitra", step)
    assert back["prefill"] == {"fssai_no": "2", "licence_valid_until": "2027-01-31"}
    assert back["draft"]["fields"]["fssai_no"]["by_name"] == "Dev"
    values = (
        "select count(*) from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'fssai_no'"
    )
    assert vault_sql("pilot", values, code) == [(0,)]
    done = world.ok("chitra", step, "submit", values=back["prefill"])
    assert done["status"] == "committed", done
    assert vault_sql("pilot", values, code) == [(1,)]
    ended = "select ended_at is not null from app.step_drafts where operaton_task_id = %s"
    assert vault_sql("pilot", ended, step) == [(True,)]


def test_of_two_saves_at_once_the_later_is_refused(world: World) -> None:
    """AC: 409 `draft_changed`, and the draft keeps the first."""
    step = world.step(world.start())
    world.ok("asha", step, "claim")

    async def race(version: int) -> list[Any]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            who = uuid.UUID(world.ids["asha"])
            return await asyncio.gather(
                *(
                    step_drafts.save(ctx, who, step, {"fssai_no": f"{version}{n}"}, version)
                    for n in range(4)
                ),
                return_exceptions=True,
            )

    for version in (0, 1):  # the first save inserts the row, the next ones update it
        outcomes = asyncio.run(race(version))
        lost = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(lost) == 3, outcomes
        assert all(isinstance(o, Conflict) and o.code == "draft_changed" for o in lost), lost
        (won,) = [o for o in outcomes if not isinstance(o, BaseException)]
        assert world.detail("asha", step)["prefill"] == won.values


def test_a_draft_whose_step_ended_without_a_submit_ends_with_it(world: World) -> None:
    """A hold keeps it; a withdrawn case's step is gone from the engine."""
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    saved(world, "asha", step, 0, **ANSWER)

    def open_after_a_pass() -> bool:
        async def go() -> None:
            async with Stack() as stack:
                await step_drafts.end_closed(await stack.ctx(world.slug))

        asyncio.run(go())
        ((still,),) = vault_sql(
            "pilot",
            "select ended_at is null from app.step_drafts where operaton_task_id = %s",
            step,
        )
        return bool(still)

    control(world, code, "hold")
    assert open_after_a_pass()
    control(world, code, "withdraw")
    assert not open_after_a_pass()

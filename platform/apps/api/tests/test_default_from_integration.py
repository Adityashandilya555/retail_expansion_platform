"""A field that starts from an earlier step's, a computed field over two steps (issue 475) and a
limit an earlier form gives (issue 480), on the local stack: `pytest -m integration` after
scripts/dev-up.sh.

Design fills the LOI's rent, budget and terms; Budget the launch's rent (starts from the LOI's),
the same terms (locked) and the actual cost, whose variance is worked out against the budget, and
may send it back; Legal explains a variance above 0. The unit side: test_computed.py.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import users
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "starts.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE = {"asha": ("design", 1), "finn": ("budget", 1), "sup": ("legal", 3)}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    doc["fields"] |= {
        "loi_rent": {"type": "currency", "label": "LOI rent"},
        "budget": {"type": "currency", "label": "Budget"},
        "terms": {"type": "text", "label": "Terms"},
        "launch_rent": {
            "type": "currency",
            "label": "Launch rent",
            "default_from": {"field": "loi_rent"},
        },
        "agreed_terms": {
            "type": "text",
            "label": "Agreed terms",
            "default_from": {"field": "terms", "edit": "locked"},
        },
        "actual": {"type": "currency", "label": "Actual"},
        "variance": {"type": "computed", "label": "Variance", "formula": "actual - budget"},
        "why": {"type": "text", "label": "Why"},
        "starts": {"type": "date", "label": "Start", "required": True},
        "ends": {
            "type": "date",
            "label": "Completion",
            "validate": {"min_date": {"field": "starts"}},
        },
    }
    placed = {
        "loi": ["loi_rent", "budget", "terms"],
        "launch": ["launch_rent", "agreed_terms", "actual", "variance", "ends"],
        "explain": ["why"],
    }
    doc["forms"] |= {
        form: {"sections": [{"key": form, "title": form, "rows": [[{"field": f}] for f in names]}]}
        for form, names in placed.items()
    }
    first = doc["forms"][doc["flows"][0]["start"]["form"]]
    first["sections"][0]["rows"].append([{"field": "starts"}])
    who = {"loi": "asha", "launch": "finn", "explain": "sup"}
    steps: list[dict[str, Any]] = [
        {
            "id": f"st_{form}",
            "name": form.capitalize(),
            "form": form,
            "performer": {"department": PEOPLE[p][0], "level": PEOPLE[p][1]},
        }
        for form, p in who.items()
    ]
    steps[1]["outcomes"] = [
        {"id": "done", "label": "Done"},
        {"id": "back", "label": "Back", "to": "st_loi"},
    ]
    steps[2]["skip_if"] = {"field": "variance", "op": "lte", "value": 0}
    doc["flows"][0]["stages"][0]["tasks"] = steps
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

    def get(self, who: str, path: str) -> Any:
        response = self.http.get(path, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()

    def start(self) -> str:
        values = {"store_name": "Koramangala", "city": "Bengaluru", "starts": "2026-01-10"}
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": values}, headers=self.auth("sup")
        )
        assert started.status_code == 201, started.text
        return str(started.json()["code"])

    def step(self, who: str, code: str) -> Any:
        """The one open step of the case offered to `who`, as they open it."""
        (task,) = eventually(lambda: list(self.get(who, f"/app/tasks?case={code}")))
        return self.get(who, f"/app/tasks/{task['id']}")

    def submit(self, who: str, code: str, outcome: str | None = None, **values: Any) -> None:
        response = self.http.post(
            f"/app/tasks/{self.step(who, code)['task']['id']}/submit",
            json={"values": values, "outcome": outcome},
            headers={**self.auth(who), "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text

    def changes(self, code: str, field: str) -> list[tuple[Any, Any, str]]:
        """The field's history, oldest first: old, new and the step that changed it."""
        found = self.get("sup", f"/app/cases/{code}/history?field={field}")["entries"]
        assert {e["field"] for e in found} <= {field}
        return [(e["old"], e["new"], e["step"]) for e in reversed(found)]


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
        for key, (department, level) in PEOPLE.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status) values (%s, %s, 'active')"
                " returning id",
                f"{key}@{DOMAIN}",
                key.capitalize(),
            )
            ids[key] = str(uid)
            vault_sql(
                "pilot",
                "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
                uid,
                department,
                level,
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


def test_the_launch_rent_opens_filled_and_a_change_is_told_as_one(world: World) -> None:
    code = world.start()
    world.submit("asha", code, loi_rent=100, budget=50, terms="As per LOI")
    opened = world.step("finn", code)
    assert opened["prefill"] == {"launch_rent": 100, "agreed_terms": "As per LOI"}
    props = opened["form"]["schema"]["properties"]
    assert props["agreed_terms"]["readOnly"] is True and "readOnly" not in props["launch_rent"]
    assert opened["given"] == {"budget": 50, "starts": "2026-01-10"}
    # a locked value sent otherwise is not taken
    world.submit("finn", code, "done", launch_rent=120, agreed_terms="Mine", actual=60)
    assert world.changes(code, "launch_rent") == [(100, 120, "st_launch")]
    assert world.changes(code, "agreed_terms") == [(None, "As per LOI", "st_launch")]
    assert world.changes(code, "variance") == [(None, 10, "st_launch")]
    assert world.step("sup", code)["task"]["name"] == "Explain"  # the engine has the variance


def test_a_completion_before_the_start_is_refused(world: World) -> None:
    code = world.start()
    world.submit("asha", code, loi_rent=100, budget=50, terms="T")
    task = world.step("finn", code)["task"]["id"]
    refused = world.http.post(
        f"/app/tasks/{task}/submit",
        json={"values": {"actual": 40, "ends": "2026-01-05"}, "outcome": "done"},
        headers={**world.auth("finn"), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert refused.status_code == 422
    assert refused.json()["errors"] == [{"path": "/ends", "message": "On or after 2026-01-10"}]
    world.submit("finn", code, "done", actual=40, ends="2026-01-10")


def test_a_variance_over_two_steps_is_right_after_each_submit(world: World) -> None:
    code = world.start()
    world.submit("asha", code, loi_rent=100, budget=50, terms="T")
    world.submit("finn", code, "back", launch_rent=100, actual=60)
    world.submit("asha", code, loi_rent=110, budget=80, terms="T")
    # the earlier step, submitted again, brings the later one's variance along
    assert world.changes(code, "variance") == [(None, 10, "st_launch"), (10, -20, "st_loi")]
    again = world.step("finn", code)
    assert again["prefill"]["launch_rent"] == 100  # their own answer, not the LOI's new one
    assert again["given"] == {"budget": 80, "starts": "2026-01-10"}
    world.submit("finn", code, "done", launch_rent=110, actual=80)
    assert world.changes(code, "variance")[-1] == (-20, 0, "st_launch")
    case = eventually(
        lambda: [c for c in [world.get("sup", f"/app/cases/{code}")] if c["status"] == "completed"]
    )
    assert case  # nothing to explain: the step was skipped


def test_a_cleared_answer_is_not_computed_with(world: World) -> None:
    """Greptile on #619: the browser leaves a cleared field out; the form shows no variance."""
    code = world.start()
    world.submit("asha", code, loi_rent=100, budget=50, terms="T")
    world.submit("finn", code, "back", launch_rent=100, actual=60)
    world.submit("asha", code, loi_rent=100, budget=50, terms="T")
    world.submit("finn", code, "back", launch_rent=100)
    assert world.changes(code, "actual")[-1] == (60, None, "st_launch")
    assert world.changes(code, "variance")[-1] == (10, None, "st_launch")
    world.submit("asha", code, loi_rent=100, budget=80, terms="T")
    assert world.changes(code, "variance")[-1] == (10, None, "st_launch")


def test_a_locked_answer_that_changed_under_the_page_is_looked_at_again(world: World) -> None:
    """Issue 693: the page shows the terms in a field nobody can edit; the decision would be taken
    over others, which whoever sent it never saw."""
    code = world.start()
    world.submit("asha", code, loi_rent=100, budget=50, terms="As per LOI")

    def send(page: Any) -> Any:
        watched = {k: v and v["id"] for k, v in page["watched"].items()}
        return world.http.post(
            f"/app/tasks/{page['task']['id']}/submit",
            json={"values": {"actual": 40}, "outcome": "done", "watched": watched},
            headers={**world.auth("finn"), "Idempotency-Key": str(uuid.uuid4())},
        )

    page = world.step("finn", code)
    assert page["watched"]["terms"]["value"] == "As per LOI"
    assert page["show_labels"]["terms"] == "Terms"
    vault_sql(
        "pilot",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'terms', '\"Other\"', release_version from app.cases where code = %s",
        code,
    )
    late = send(page)
    assert (late.status_code, late.json()["code"]) == (409, "shown_changed"), late.text
    assert late.json()["detail"].startswith("Terms changed since")
    page = world.step("finn", code)
    assert page["prefill"]["agreed_terms"] == "Other"
    assert send(page).status_code == 200

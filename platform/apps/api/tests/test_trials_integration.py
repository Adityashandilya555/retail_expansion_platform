"""A live client's change on a copy (issue 748), on the local stack: `pytest -m integration`.

The client is on the qsr vault and engine, its copy on the pilot's. The provisioning itself is not
run (it needs the cloud): the copy's row is made ready by hand, and `trials.begin` runs on it as
the worker's last step does."""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import secrets, trials
from zm_api.main import create_app
from zm_api.people import TEST_PASSWORD
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import create_owner

from .conftest import bearer, token
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts", "app.imports")


def sql(query: str, **params: Any) -> list[dict[str, Any]]:
    return asyncio.run(platform_sql(query, **params))


def clear() -> None:
    for vault in ("qsr", "pilot"):
        for table in TABLES:
            vault_sql(vault, f"delete from {table}")
        vault_sql(vault, "delete from app.users where email like %s", "%.rehearsal.test")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for k, v in {**env_vars(), "TRY_BEFORE_RELEASE": "on"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    clear()
    cache_clear()
    w = SimpleNamespace(made=[])

    async def setup() -> None:
        w.id, w.slug = await register("qsr", "qsr")
        vault_sql("qsr", "insert into app.drafts (id, workflow, template_key)"
                  " values (1, %s::jsonb, 'x')", json.dumps(matrix_retail()))  # fmt: skip
        async with Stack() as stack:
            await publish(await stack.ctx(w.slug), stack.registry.engine(), None,
                          without_sandbox="test", pass_reason="test")  # fmt: skip
            w.owner = await create_owner(stack.registry, f"o+{w.slug}@try.test", "Asha", "x" * 16)

    asyncio.run(setup())
    w.made.append(w.slug)
    try:
        with TestClient(create_app(), base_url="https://testserver") as http:
            w.http, w.auth = http, bearer(token("owner", client=None, sub=str(w.owner)))
            yield w
    finally:
        sql("delete from platform.client_trials where client_id = :c", c=w.id)
        for slug in w.made:
            sql("delete from platform.clients where slug = :s", s=slug)
        sql("delete from platform.owners where id = :o", o=w.owner)
        clear()
        cache_clear()
        for vault in ("qsr", "pilot"):
            with engine_client(vault) as op:
                for slug in w.made:
                    for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                        op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def post(w: Any, tail: str, client: Any = None, **body: Any) -> Any:
    return w.http.post(f"/owner/clients/{client or w.id}/{tail}", json=body, headers=w.auth)


def change(w: Any, name: str) -> None:
    vault_sql("qsr", "update app.drafts set workflow = jsonb_set(workflow,"
              " '{flows,0,stages,0,name}', to_jsonb(%s::text))", name)  # fmt: skip


def rename(vault: str) -> str:
    [(name,)] = vault_sql(vault, "select workflow #>> '{flows,0,stages,0,name}' from app.releases"
                          " where active")  # fmt: skip
    return str(name)


def test_a_change_is_tried_on_a_copy_and_then_released_as_it_was_tried(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w, old = world, rename("qsr")
    assert w.http.get(f"/owner/clients/{w.id}/try", headers=w.auth).json()["needed"] is False
    change(w, "Look for a site")
    refused = post(w, "publish")
    assert (refused.status_code, refused.json()["code"]) == (409, "try_first")

    started = post(w, "try", lists=False)
    assert started.status_code == 202, started.text
    assert started.json()["trial"]["state"] == "making"
    assert post(w, "try", lists=False).status_code == 409  # one at a time
    copy_id = uuid.UUID(started.json()["trial"]["copy_id"])
    steps = sql("select step from platform.provisioning_steps where client_id = :c order by seq",
                c=copy_id)  # fmt: skip
    assert [s["step"] for s in steps][-2:] == ["seed_draft", trials.STEP]

    # as the cloud's steps would have left it
    other, slug = asyncio.run(register("pilot", "pilot", stage="rehearsal"))
    [row] = sql("select operaton_url, bucket, secrets from platform.clients where id = :c", c=other)
    box = {**secrets.unseal(row["secrets"]), TEST_PASSWORD: "a-test-password"}
    sql("delete from platform.clients where id = :c", c=other)
    [made] = sql(
        "update platform.clients set status = 'ready', operaton_url = :u, bucket = :b,"
        " secrets = :s where id = :c returning slug",
        u=row["operaton_url"], b=row["bucket"], s=secrets.seal(box), c=copy_id,
    )  # fmt: skip
    w.made.append(made["slug"])

    async def begin() -> None:
        async with Stack() as stack:
            live, copied = await stack.ctx(w.slug), await stack.ctx(made["slug"])
            await trials.begin(stack.registry.engine(), live, copied)

    asyncio.run(begin())
    assert rename("pilot") == old  # the copy starts on the live version
    [(people,)] = vault_sql("pilot", "select count(*) from app.users where rehearsal")
    assert people > 0

    # real people see nothing of it, before and after the change is published on the copy
    done = post(w, "publish", client=copy_id)
    assert done.status_code == 200, done.text
    assert rename("pilot") == "Look for a site" and rename("qsr") == old
    now = w.http.get(f"/owner/clients/{w.id}/try", headers=w.auth).json()
    assert now["trial"]["tried_by"] == "Asha" and "No case of" in now["missing"][0]
    assert post(w, "release", client=copy_id).status_code == 409  # a copy never goes live

    async def ran(*_: Any) -> bool:
        return True

    monkeypatch.setattr(trials.ready, "full_case", ran)
    change(w, "Something else")  # after the try
    assert "has changed since" in post(w, "publish").json()["detail"]
    change(w, "Look for a site")
    released = post(w, "publish")
    assert released.status_code == 200, released.text
    assert rename("qsr") == "Look for a site"
    [entry] = [r for r in w.http.get(f"/owner/clients/{w.id}", headers=w.auth).json()["releases"]
               if r["version"] == released.json()["version"]]  # fmt: skip
    assert entry["tried_by"] == "Asha" and entry["urgent_reason"] is None

    async def sweep() -> int:
        async with Stack() as stack:
            return await trials.sweep(stack.registry.engine())

    sql("delete from platform.provisioning_steps where client_id = :c", c=copy_id)
    assert asyncio.run(sweep()) >= 1
    [gone] = sql("select status::text from platform.clients where id = :c", c=copy_id)
    assert gone["status"] == "deleting"
    [left] = sql("select step from platform.provisioning_steps where client_id = :c", c=copy_id)
    assert left["step"] == "delete"


def test_an_urgent_fix_goes_out_with_its_reason(world: Any) -> None:
    w = world
    change(w, "Fixed")
    done = post(w, "publish", urgent="Nobody can submit")
    assert done.status_code == 200, done.text
    newest = w.http.get(f"/owner/clients/{w.id}", headers=w.auth).json()["releases"][0]
    assert (newest["urgent_reason"], newest["tried_by"]) == ("Nobody can submit", None)
    log = w.http.get("/owner/client-log", params={"client_id": str(w.id)}, headers=w.auth).json()
    assert any(x["what"] == "urgent" and "Nobody can submit" in x["detail"] for x in log)


def test_a_copy_that_couldnt_be_made_is_removed_and_the_client_is_untouched(world: Any) -> None:
    w, old = world, rename("qsr")
    change(w, "Look for a site")
    copy_id = uuid.UUID(post(w, "try", lists=False).json()["trial"]["copy_id"])
    w.made += [r["slug"] for r in sql("select slug from platform.clients where id = :c", c=copy_id)]
    sql("update platform.clients set status = 'failed' where id = :c", c=copy_id)

    async def sweep() -> None:
        async with Stack() as stack:
            await trials.sweep(stack.registry.engine())

    asyncio.run(sweep())
    [gone] = sql("select status::text from platform.clients where id = :c", c=copy_id)
    assert gone["status"] == "deleting" and rename("qsr") == old
    now = w.http.get(f"/owner/clients/{w.id}/try", headers=w.auth).json()
    assert now["trial"] is None and now["needed"] is True  # it can be tried again

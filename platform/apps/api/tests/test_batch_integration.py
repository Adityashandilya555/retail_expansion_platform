"""One batch that sets up the organisation (issue 536) on a real vault: `pytest -m integration`
after dev-up.sh. Who holds a level is read, and the draft saved, in one transaction; one
undo takes the whole batch back; Publish refuses a draft with an empty stage."""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from alembic import command
from alembic.config import Config

from zm_api.agent import tools
from zm_api.errors import UnprocessableContent
from zm_api.publish import publish
from zm_api.users import seed_users

from .test_publish import INI, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars
from .test_uniques_integration import workflow

pytestmark = pytest.mark.integration

DOMAIN = "batch.test"
OWNER = uuid.uuid4()
Doc = dict[str, Any]


def clear() -> None:
    for table in ("app.draft_changes", "app.drafts"):
        vault_sql("qsr", f"truncate {table}")
    vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")


@pytest.fixture
def slug(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """qsr with an unpublished draft of one department, BD, whose Head level one person holds."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    clear()

    async def setup() -> tuple[uuid.UUID, str]:
        client_id, slug = await register("qsr", "qsr")
        vault_sql(
            "qsr",
            "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
            json.dumps(workflow([])),
        )
        async with Stack() as stack:
            head = {"email": f"head@{DOMAIN}", "name": "Head", "department": "ops", "level": 2}
            await seed_users(await stack.ctx(slug), [head])
        return client_id, slug

    client_id, slug = asyncio.run(setup())
    try:
        yield slug
    finally:
        asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
        clear()


def batch(slug: str, *ops: tuple[str, Doc], undo: bool = False) -> Doc:
    async def go() -> Doc:
        async with Stack() as stack:
            ctx = await stack.ctx(slug)
            if undo:
                return await tools.call(ctx, OWNER, "undo_change", {})
            read = await tools.call(ctx, OWNER, "get_overview", {})
            args = {
                "label": "Set up",
                "ops": [{"tool": t, "args": a} for t, a in ops],
                "draft_sha256": read["draft_sha256"],
            }
            return await tools.call(ctx, OWNER, "apply_batch", args)

    return asyncio.run(go())


def draft() -> Doc:
    return vault_sql("qsr", "select workflow from app.drafts")[0][0]


def changes() -> int:
    return vault_sql("qsr", "select count(*) from app.draft_changes")[0][0]


def department(key: str, *levels: str) -> tuple[str, Doc]:
    return "add_department", {"key": key, "name": key.title(), "levels": list(levels)}


FIVE = ["stores", "procurement", "finance", "legal", "projects"]


def test_one_batch_creates_the_organisation_and_one_undo_takes_it_back(slug: str) -> None:
    before = draft()
    ops = [department(k, "Executive") for k in FIVE]
    ladder = [{"name": "Executive"}, {"name": "Head"}]
    ops += [("set_levels", {"department": k, "levels": ladder}) for k in FIVE]
    plain = {"sees": None, "may": [], "read_only": False}
    ops += [("add_role", {"key": f"{k}_lead", "name": f"{k} lead", **plain}) for k in FIVE]
    result = batch(slug, *ops)
    assert result["ok"], result
    assert changes() == 1
    org = draft()["org"]
    assert [d["key"] for d in org["departments"]] == ["bd", *FIVE]
    assert all(len(d["levels"]) == 2 for d in org["departments"]) and len(org["roles"]) == 5
    assert batch(slug, undo=True)["ok"]
    assert draft() == before


def test_a_level_someone_holds_refuses_the_whole_batch_until_a_move_takes_them(slug: str) -> None:
    assert batch(slug, department("ops", "Executive", "Head"))["ok"]
    before, logged = draft(), changes()
    fewer = ("set_levels", {"department": "ops", "levels": [{"name": "Executive"}]})
    refused = batch(slug, department("stores", "Executive"), fewer)
    assert refused["ok"] is False
    assert refused["summary"].startswith("op 1 (set_levels): ops L2 still has people (1 at L2)")
    assert draft() == before and changes() == logged
    down = {"from": "ops", "to": "ops", "levels": [{"from_n": 2, "to_n": 1}]}
    moved = batch(slug, fewer, ("move_department", down))
    assert moved["ok"] and "1 people move" in moved["summary"], moved
    assert draft()["org"]["moves"] and batch(slug, undo=True)["ok"]
    assert draft() == before


def test_batches_at_the_same_moment_apply_one_after_the_other_or_not_at_all(slug: str) -> None:
    """Each checks people on its own transaction's connection: none waits for a second one."""

    def one(key: str) -> Doc:
        gone = ("remove_department", {"key": key})
        return batch(slug, department(key, "One", "Two"), gone, department(key, "One"))

    with ThreadPoolExecutor(len(FIVE)) as pool:
        results = list(pool.map(one, FIVE))
    assert any(r["ok"] for r in results)
    assert all(r["ok"] or "changed since" in r["summary"] for r in results), results
    done = [k for k, r in zip(FIVE, results, strict=True) if r["ok"]]
    assert {d["key"] for d in draft()["org"]["departments"]} == {"bd", *done}
    assert changes() == len(done)


def test_publish_refuses_an_empty_stage(slug: str) -> None:
    stage = {"key": "fit", "name": "Fit-out", "department": "bd", "icon": "flag"}
    assert batch(slug, ("add_stage", {"flow": "launch", **stage}))["ok"]

    async def go() -> None:
        async with Stack() as stack:
            await publish(await stack.ctx(slug), stack.registry.engine(), None)

    with pytest.raises(UnprocessableContent, match="stage 'fit' has no steps"):
        asyncio.run(go())
    assert vault_sql("qsr", "select count(*) from app.releases") == [(0,)]


def test_the_diff_tells_org_control_and_calendar_changes_since_the_release(slug: str) -> None:
    """Issue 538: against what publish recorded; right after a publish nothing would change."""
    doc = draft()
    doc["org"]["departments"].append(
        {
            "key": "ops",
            "name": "Ops",
            "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head"}],
        }
    )
    doc["org"]["roles"] = [{"key": "coo", "name": "COO", "department": "bd"}]
    doc["flows"][0]["controls"] = {"withdraw": {"who": [{"department": "bd", "level": 2}]}}

    def save() -> None:
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))

    async def step(ship: bool) -> tuple[Doc, Doc]:
        async with Stack() as stack:
            ctx = await stack.ctx(slug)
            if ship:
                await publish(ctx, stack.registry.engine(), None)
            diff = await tools.call(ctx, OWNER, "diff_vs_live", {})
            return diff, (await tools.call(ctx, OWNER, "get_overview", {}))["data"]

    try:
        save()
        diff, _ = asyncio.run(step(ship=True))
        assert diff["summary"] == "Nothing would change" and diff["data"]["groups"] == []
        doc["org"]["roles"][0]["department"] = "ops"
        doc["org"]["calendar"] = {"weekly_off": ["fri"]}  # a 6-day week
        doc["flows"][0]["controls"]["withdraw"]["who"] = [{"role": "coo"}]
        save()
        diff, seen = asyncio.run(step(ship=False))
        assert {g["key"]: g["lines"] for g in diff["data"]["groups"]} == {
            "people": [
                "Role “COO”: department BD → Ops",
                "Flow “Launch”: withdraw: allowed to BD L2 → the COO role",
            ],
            "deadlines": ["Working calendar: weekly days off Sunday → Friday"],
        }
        assert seen["calendar"]["weekly_off"] == ["fri"]
    finally:
        vault_sql("qsr", "delete from app.releases")

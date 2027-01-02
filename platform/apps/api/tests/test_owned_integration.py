"""The cases that belong to a case (issue 728), on the local stack: `pytest -m integration` after
scripts/dev-up.sh.

Contracts belong to the vendor they pick; purchase orders only use one. The rule was published as
v2: on v1 a contract's vendor was asked at a later step. The schema's side: test_belongs_to.py.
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
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import owned, users
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .conftest import bearer, eventually, token, with_flow_pages
from .test_publish import INI, VAULTS, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "owned.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
# Sup and Olga see every case, Lina those she took part in (no contract's step is hers), Dana those
# that reached a stage of Ops. The vendor is hidden from Olga alone
PEOPLE = {"sup": ("legal", 2), "lina": ("legal", 1), "olga": ("ops", 1), "dana": ("ops", 2)}
EXEC = {"department": "legal", "level": 1, "or_above": True}
HEAD = {"department": "legal", "level": 2}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def form(**sections: list[str]) -> dict[str, Any]:
    """A form with these sections; `party` is for Legal and Ops L2."""
    return {
        "sections": [
            {
                "key": key,
                "title": key.title(),
                "rows": [[{"field": f}] for f in fields],
                **({"visible_to": ["legal", "ops:2"]} if key == "party" else {}),
            }
            for key, fields in sections.items()
        ]
    }


def flow(key: str, stages: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    return {
        "key": key,
        "name": key.title(),
        "case_label": key.title(),
        "case_code": {"pattern": f"{key[0].upper()}-{{seq:4}}"},
        "start": {"performers": [EXEC], "form": f"{key}_start"},
        "stages": stages,
        **over,
    }


def stage(key: str, *steps: dict[str, Any], **over: Any) -> dict[str, Any]:
    """Each starts with the case."""
    return {"key": key, "name": key.title(), "department": "legal", "tasks": list(steps), **over}


def step(key: str, **over: Any) -> dict[str, Any]:
    return {"id": key, "name": key.title(), "performer": HEAD, **over}


def workflow(version: int) -> dict[str, Any]:
    endings = [
        {"id": "ok", "label": "Ok"},
        {"id": "stop", "label": "Stop", "to": "@close"},
        {"id": "no", "label": "No", "to": "@reject"},
    ]
    review = step("review", outcomes=endings)
    contract = flow(
        "contract",
        [
            stage("check", review, cleanup=[step("undo")]),
            stage("sign", step("signature")),
            stage("pay", step("transfer"), department="ops", after=["check"]),
        ],
        controls={"close": {"who": [HEAD]}},
        belongs_to={"field": "vendor"},
    )
    doc = {
        "schema_version": 9,
        "org": {
            "departments": [
                {
                    "key": "legal",
                    "name": "Legal",
                    "levels": [{"n": 1, "name": "Exec", "scope": "own"}, {"n": 2, "name": "Head"}],
                },
                {
                    "key": "ops",
                    "name": "Ops",
                    "levels": [
                        {"n": 1, "name": "Exec"},
                        {"n": 2, "name": "Head", "scope": "department"},
                    ],
                },
            ]
        },
        "flows": [
            flow("vendor", [stage("onboard", step("welcome"), department="ops")]),
            contract,
            flow("order", [stage("buy", step("send"))]),
        ],
        "fields": {
            "vendor_name": {"type": "text", "label": "Name", "required": True},
            "subject": {"type": "text", "label": "Subject", "required": True},
            "vendor": {
                "type": "lookup",
                "label": "Vendor",
                "required": True,
                "source": {"flow": "vendor"},
                "show": ["vendor_name", "code"],
            },
        },
        "forms": {
            "vendor_start": form(about=["vendor_name"]),
            "contract_start": form(about=["subject"], party=["vendor"]),
            "order_start": form(about=["subject"], party=["vendor"]),
        },
        "apps": {"pages": [], "nav": []},
    }
    if version == 1:
        del contract["belongs_to"]
        doc["forms"] |= {"contract_start": form(about=["subject"]), "later": form(party=["vendor"])}
        contract["stages"][0]["tasks"][0] = step("review", form="later")
    return with_flow_pages(doc)


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    down: str
    """The same database, with an engine that doesn't answer."""
    ids: dict[str, str]

    def auth(self, who: str, slug: str | None = None) -> dict[str, str]:
        return bearer(token(client=slug or self.slug, sub=self.ids[who]))

    def post(self, who: str, path: str, body: dict[str, Any]) -> Any:
        headers = {**self.auth(who), "Idempotency-Key": str(uuid.uuid4())}
        response = self.http.post(path, json=body, headers=headers)
        assert response.status_code in (200, 201), response.text
        return response.json()

    def start(self, flow: str, who: str = "sup", **values: Any) -> str:
        code: str = self.post(who, "/app/cases", {"flow": flow, "values": values})["code"]
        return code

    def contract(self, vendor: str, subject: str, who: str = "sup") -> str:
        return self.start("contract", who, subject=subject, vendor={"id": vendor})

    def submit(self, code: str, key: str, who: str = "sup", **body: Any) -> None:
        def found() -> list[dict[str, Any]]:
            response = self.http.get("/app/tasks", params={"case": code}, headers=self.auth(who))
            assert response.status_code == 200, response.text
            return [t for t in response.json() if t["name"] == key.title()]

        (task,) = eventually(found)
        self.post(who, f"/app/tasks/{task['id']}/submit", {"values": {}, **body})

    def owned(self, code: str, who: str = "sup", slug: str | None = None) -> dict[str, Any]:
        """The one list of a vendor's page."""
        response = self.http.get(f"/app/cases/{code}/owned", headers=self.auth(who, slug))
        assert response.status_code == 200, response.text
        (found,) = response.json()
        assert found["flow"] == "contract"
        return dict(found)

    def codes(self, code: str, who: str = "sup") -> list[str]:
        return [c["code"] for c in self.owned(code, who)["cases"]]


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
        made: list[tuple[uuid.UUID, str]] = []
        try:
            for name in ("pilot", "down"):
                made.append(asyncio.run(register(name, "pilot")))
            release(made[0][1], 1, ids)
            with TestClient(create_app(), base_url="https://testserver") as http:
                yield World(http, made[0][1], made[1][1], ids)
        finally:
            for client_id, _ in made:
                asyncio.run(
                    platform_sql("delete from platform.clients where id = :id", id=client_id)
                )
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{made[0][1]}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def release(slug: str, version: int, ids: dict[str, str]) -> None:
    async def run() -> None:
        vault_sql("pilot", "delete from app.drafts")
        vault_sql(
            "pilot",
            "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
            json.dumps(workflow(version)),
        )
        async with Stack() as stack:
            ctx = await stack.ctx(slug)
            await publish(ctx, stack.registry.engine(), None)
            for uid in ids.values():
                await users.sync_user(ctx, uuid.UUID(uid))

    asyncio.run(run())


@pytest.fixture(scope="module")
def earlier(world: World) -> tuple[str, str]:
    """A vendor and its contract of v1, before the rule; v2 is live after it."""
    vendor = world.start("vendor", vendor_name="Before")
    code = world.start("contract", subject="Old terms")
    world.submit(code, "review", values={"vendor": {"id": vendor}})
    release(world.slug, 2, world.ids)
    return vendor, code


@pytest.fixture
def vendor(world: World, earlier: tuple[str, str]) -> str:
    return world.start("vendor", "lina", vendor_name="Spotless")


def test_a_vendor_lists_its_own_contracts_and_no_order(world: World, vendor: str) -> None:
    other = world.start("vendor", vendor_name="Other")
    assert world.owned(vendor) == {"flow": "contract", "cases": [], "truncated": False}
    first = world.contract(vendor, "Cleaning")
    assert world.codes(vendor) == [first]
    second, third = world.contract(vendor, "Windows"), world.contract(vendor, "Carpets")
    world.start("order", subject="Soap", vendor={"id": vendor})
    world.contract(other, "Elsewhere")
    assert world.codes(vendor) == [third, second, first]
    # a contract owns nothing
    answer = world.http.get(f"/app/cases/{first}/owned", headers=world.auth("sup"))
    assert answer.json() == []


def test_each_says_what_the_case_list_says(world: World, vendor: str) -> None:
    """Its title, its stages and how it stands, however it went."""
    names = ("open", "done", "closed", "rejected", "by hand")
    codes = {n: world.contract(vendor, n) for n in names}
    world.submit(codes["done"], "review", outcome="ok")
    world.submit(codes["done"], "signature")
    world.submit(codes["done"], "transfer")
    world.submit(codes["closed"], "review", outcome="stop")
    world.submit(codes["rejected"], "review", outcome="no", comment="Too dear")
    world.submit(codes["by hand"], "review", outcome="ok")
    world.post("sup", f"/app/cases/{codes['by hand']}/close", {"reason": "Called off"})

    def states() -> dict[str, tuple[str, list[str]]]:
        return {c["title"]: (c["status"], c["stages"]) for c in world.owned(vendor)["cases"]}

    want = {
        "open": ("open", ["Check", "Sign"]),
        "done": ("completed", []),
        "closed": ("closed", ["Check"]),
        "rejected": ("rejected", ["Check"]),
        "by hand": ("closing", []),  # its clean-up step is open
    }
    assert eventually(states, lambda s: s == want) == want
    listed = world.http.get("/app/cases", params={"flow": "contract"}, headers=world.auth("sup"))
    rows = {r["code"]: r for r in listed.json()}
    for c in world.owned(vendor)["cases"]:
        row = rows[c["code"]]
        assert (c["title"], c["status"]) == (row["title"], row["status"])
        if c["status"] == "open":
            assert c["stages"] == [s["name"] for s in row["stages"] if s["state"] == "open"]


def test_only_what_the_viewer_may_open(world: World, vendor: str) -> None:
    """Lina sees the cases she took part in: the vendor she started and one of its contracts."""
    world.contract(vendor, "Not hers")
    hers = world.contract(vendor, "Hers", "lina")
    assert world.codes(vendor, "lina") == [hers]
    listed = world.http.get("/app/cases", params={"flow": "contract"}, headers=world.auth("lina"))
    assert [r["code"] for r in listed.json()] == [hers]
    # Dana: the one that got to Ops' stage
    paid = world.contract(vendor, "At Ops")
    world.submit(paid, "review", outcome="ok")
    assert eventually(lambda: world.codes(vendor, "dana")) == [paid]
    theirs = world.start("vendor", vendor_name="Not hers")
    for code in (theirs, "V-9999"):
        answer = world.http.get(f"/app/cases/{code}/owned", headers=world.auth("lina"))
        assert answer.status_code == 404


def test_who_may_not_see_the_vendor_isnt_told_by_the_list(world: World, vendor: str) -> None:
    code = world.contract(vendor, "Cleaning")
    detail = world.http.get(f"/app/cases/{code}", headers=world.auth("olga"))
    assert detail.status_code == 200 and vendor not in detail.text
    assert world.owned(vendor, "olga") == {"flow": "contract", "cases": [], "truncated": False}


def test_a_corrected_pick_moves_the_contract(world: World, vendor: str) -> None:
    code = world.contract(vendor, "Cleaning")
    other = world.start("vendor", vendor_name="Right one")
    vault_sql(
        "pilot",  # as a correction saves it
        "insert into app.case_values (case_id, field, value, release_version, at)"
        " select id, 'vendor', %s::jsonb, release_version, clock_timestamp() from app.cases"
        " where code = %s",
        json.dumps({"source": "flow:vendor", "id": other, "label": "Right one"}),
        code,
    )
    assert world.codes(vendor) == [] and world.codes(other) == [code]


def test_a_contract_from_before_the_rule_counts(world: World, earlier: tuple[str, str]) -> None:
    vendor, code = earlier
    (found,) = world.owned(vendor)["cases"]
    assert (found["code"], found["title"]) == (code, "Old terms")


def test_a_vendor_moved_to_another_flow_keeps_its_contracts(world: World, vendor: str) -> None:
    """A case can move to another flow (`dropped.change_flow`); the picks saved before it still
    name the flow it was in."""
    code = world.contract(vendor, "Lease")
    vault_sql(
        "pilot",
        'update app.case_values set value = value || \'{"source": "flow:supplier"}\''
        " where field = 'vendor' and value ->> 'id' = %s",
        vendor,
    )
    assert world.codes(vendor) == [code]


def test_archived_and_junked_ones_are_left_out(world: World, vendor: str) -> None:
    kept, archived, junked = (world.contract(vendor, n) for n in ("kept", "archived", "junked"))
    gone = "update app.cases set archived_at = now() where code = any(%s)"
    vault_sql("pilot", gone, [archived, junked])
    vault_sql("pilot", "update app.cases set junked_at = now() where code = %s", junked)
    assert world.codes(vendor) == [kept]


def test_it_answers_while_the_engine_doesnt(world: World, vendor: str) -> None:
    code = world.contract(vendor, "Cleaning")
    (found,) = world.owned(vendor, slug=world.down)["cases"]
    assert (found["code"], found["title"], found["status"]) == (code, "Cleaning", "open")


def test_hundreds_of_contracts(world: World, vendor: str) -> None:
    """A vendor with more than fit shows the newest 500 and says so; another's contract, older than
    all of them, is still found; and the pick's index finds them."""
    old = world.contract(vendor, "Old")
    many = world.start("vendor", vendor_name="Many")
    vault_sql(
        "pilot",
        "with c as (insert into app.cases (flow_key, code, release_version, process_instance_id,"
        " created_by, created_at) select 'contract', 'M-' || lpad(n::text, 4, '0'), 2, 'm-' || n,"
        " %s, now() + n * interval '1 second' from generate_series(1, 501) n returning id)"
        " insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'vendor', %s::jsonb, 2 from c",
        world.ids["sup"],
        json.dumps({"source": "flow:vendor", "id": many, "label": "Many"}),
    )
    try:
        found = world.owned(many)
        assert found["truncated"] and len(found["cases"]) == 500
        assert found["cases"][0]["code"] == "M-0501" and found["cases"][-1]["code"] == "M-0002"
        assert world.codes(vendor) == [old]
        assert "case_values_pick" in asyncio.run(plan(vendor))
    finally:
        vault_sql("pilot", "delete from app.cases where process_instance_id like %s", "m-%")


async def plan(vendor: str) -> str:
    """How Postgres finds a vendor's contracts when reading the whole table is no option and it
    believes that each flow has one case, as its statistics may say before the table grew."""
    engine = create_async_engine(
        f"postgresql+asyncpg://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    )
    picks = {"code": vendor, "flows": ["contract"], "fields": ["vendor"]}
    try:
        async with engine.connect() as conn:
            one_each = "alter table app.cases alter column flow_key set (n_distinct = -1)"
            await conn.execute(text(one_each))  # undone with the transaction
            await conn.execute(text("analyze app.cases, app.case_values"))
            await conn.execute(text("set local enable_seqscan = off"))
            rows = await conn.execute(text(f"explain {owned.OWNED_SQL}"), picks)
            return "\n".join(rows.scalars())
    finally:
        await engine.dispose()

"""Changed flows: a client admin's working copy, the request it becomes, and `/app/mcp`.

The integration tests need the control plane and one vault, no engine: releases are written
straight into the vault (`pytest -m integration` after scripts/dev-up.sh).
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from zm_api import client_mcp, flow_requests
from zm_api.agent import tools
from zm_api.agent.loop import NO_KEY, OWN_CLAUDE, admin_client, anthropic_client
from zm_api.errors import ServiceUnavailable
from zm_api.main import create_app
from zm_api.releases import cache_clear

from .conftest import bearer, token
from .test_cr_assistant import Fake, message, said
from .test_publish import INI, platform_sql, register, vault_sql
from .test_tasks import env_vars
from .test_tasks_unit import matrix_retail

Doc = dict[str, Any]
WORKFLOW = "/app/admin/workflow"
TOKENS = "/app/admin/assistant-tokens"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


# --- what a client's assistant may do, without a database ---------------------------------------


class Held:
    """A working copy kept here."""

    def __init__(self, doc: Doc) -> None:
        self.doc, self.log = doc, []

    async def read(self) -> tuple[Doc, str]:
        return self.doc, flow_requests._sha(self.doc)

    async def apply(self, tool: str, patch: Any, summary: str, sha: str | None) -> Any:
        assert sha == flow_requests._sha(self.doc)
        self.doc = flow_requests.drafts._apply(self.doc, patch(self.doc))
        self.log.append((tool, summary))
        return flow_requests.Applied(len(self.log), flow_requests._sha(self.doc))


class NoDb:
    """The client's database, sources and engine: any use fails the test."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"reached .{name}")


def test_a_clients_tools_leave_out_people_pages_templates_and_everything_live() -> None:
    assert set(tools.TOOLS) >= flow_requests.TOOLS
    assert not {
        n for n in flow_requests.TOOLS if tools.TOOLS[n].act
    }  # e.g. undo_change, reset_draft
    for word in ("department", "level", "role", "region", "page", "place", "nav", "template"):
        assert not [n for n in flow_requests.TOOLS if word in n], word
    for word in ("publish", "live", "draft", "import", "connector", "changes", "kpi", "brand"):
        assert not [n for n in flow_requests.TOOLS if word in n], word
    listed = {t.name: t for t in client_mcp.tool_list()}
    assert set(listed) == flow_requests.TOOLS | set(client_mcp.OWN)
    # the token says which client: no tool can name one
    named = {p for t in listed.values() for p in t.input_schema["properties"]}
    assert not [p for p in named if "client" in p]


READS = {
    "get_overview": {},
    "get_flow": {"flow": "store_launch"},
    "get_task": {"task": "bd_upload_loi"},
    "get_form": {"form": "start"},
    "get_rule_table": {"key": "nope"},
    "explain_flow": {"flow": "store_launch"},
    "list_field_types": {},
    "test_condition": {"condition": {"field": "city", "op": "eq", "value": "Pune"}, "values": {}},
    "next_steps": {},
}


def test_next_steps_reads_the_admins_copy_on_app_mcp() -> None:
    """#350: listed on /app/mcp, and its gaps are the working copy's, never the draft's."""
    assert "next_steps" in {t.name for t in client_mcp.tool_list()}
    copy_ = matrix_retail()
    copy_["apps"]["pages"] = [p for p in copy_["apps"]["pages"] if p["key"] != "sites"]
    copy_["apps"]["nav"] = [n for n in copy_["apps"]["nav"] if n["page"] != "sites"]
    ctx: Any = SimpleNamespace(db=NoDb(), operaton=NoDb(), sources=None, working=Held(copy_))
    found = asyncio.run(tools.call(ctx, uuid.uuid4(), "next_steps", {}))
    assert found["ok"]
    assert [g["rule"] for g in found["gaps"] if g["severity"] == "error"] == ["flow_list_page"]


def test_the_reads_answer_from_the_copy_and_never_the_clients_database() -> None:
    ctx: Any = SimpleNamespace(
        db=NoDb(), operaton=NoDb(), sources=None, working=Held(matrix_retail())
    )
    assert set(READS) == {n for n in flow_requests.TOOLS if tools.TOOLS[n].read}
    for name, args in READS.items():
        found = asyncio.run(tools.call(ctx, uuid.uuid4(), name, args))
        assert found["summary"], name  # an answer or a refusal, not an AssertionError
    no_checks = {n for n in flow_requests.TOOLS if tools.TOOLS[n].check}
    assert no_checks == set()  # a check may read the client's cases and people


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("add_department", {}),
        ("diff_vs_live", {}),
        ("reset_draft", {}),
        ("apply_batch", {"ops": [{"tool": "update_task", "args": {}}, {"tool": "add_role"}]}),
        ("apply_batch", {"ops": ["add_role"]}),
    ],
)
def test_any_other_tool_is_refused_inside_a_batch_too(name: str, args: Doc) -> None:
    found = asyncio.run(
        flow_requests.call(NoDb(), NoDb(), uuid.uuid4(), name, args)  # type: ignore[arg-type]
    )
    assert found["ok"] is False and "here" in found["summary"]


def call_of(name: str, args: Doc, id: str = "t1") -> Doc:
    return {"type": "tool_use", "id": id, "name": name, "input": args}


def ask(fake: Fake, use: Any, allow: Any = lambda: True) -> str:
    messages = [{"role": "user", "content": "Rename Legal"}]
    return asyncio.run(flow_requests.answer(fake, use, messages, allow))  # type: ignore[arg-type]


def test_the_assistant_works_until_it_is_done_and_hears_each_refusal() -> None:
    used = []

    async def use(name: str, args: Any) -> Doc:
        used.append(name)
        return {"ok": name == "update_stage", "summary": "answered"}

    fake = Fake(
        message(call_of("get_overview", {})),
        message(call_of("update_stage", {"a": 1}), call_of("add_role", {}, "t2")),
        message(said("Legal is now Due diligence."), stop="end_turn"),
    )
    assert ask(fake, use) == "Legal is now Due diligence."
    assert used == ["get_overview", "update_stage", "add_role"]
    results = fake.requests[2]["messages"][-1]["content"]
    assert [r["is_error"] for r in results] == [False, True]
    assert {t["name"] for t in fake.requests[0]["tools"]} == flow_requests.TOOLS


def test_the_assistant_stops_at_the_admins_limit_and_says_so() -> None:
    async def use(name: str, args: Any) -> Doc:
        return {"ok": True}

    endless = [message(call_of("get_overview", {})) for _ in range(20)]
    left = iter([True, True, False])
    assert ask(Fake(*endless), use, lambda: next(left)) == flow_requests.CUT
    fake = Fake(*endless)
    assert ask(fake, use) == flow_requests.CUT and len(fake.requests) == flow_requests.ROUNDS


def test_without_a_key_the_assistant_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset, blank or an `.env` comment read as the value: 503 naming the missing key, where
    the SDK would send an empty `Authorization` header and fail as a connection error. Both name
    the way that needs no key here, the person's own Claude; a client admin's doesn't name the
    server's settings."""
    request: Any = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(anthropic=None)))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for value in (None, "", "  ", "# set on Railway"):
        if value is not None:
            monkeypatch.setenv("ANTHROPIC_API_KEY", value)
        with pytest.raises(ServiceUnavailable) as refused:
            anthropic_client(request)
        assert refused.value.detail == NO_KEY, value
        with pytest.raises(ServiceUnavailable) as refused:
            admin_client(request)
        assert refused.value.detail == OWN_CLAUDE, value
    assert "AI assistants" in NO_KEY and "AI assistants" in OWN_CLAUDE
    assert "ANTHROPIC" not in OWN_CLAUDE
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert anthropic_client(request) is anthropic_client(request)


# --- on the local stack ------------------------------------------------------------------------


@dataclass
class World:
    http: TestClient
    client_id: uuid.UUID
    slug: str
    owner: uuid.UUID
    users: dict[str, str]

    def get(self, url: str, who: str = "admin") -> Any:
        return self.http.get(url, headers=self.auth(who))

    def auth(self, who: str) -> dict[str, str]:
        if who == "owner":
            return bearer(token("owner", client=None, sub=str(self.owner)))
        return bearer(token(client=self.slug, sub=self.users[who]))

    def use(self, tool: str, /, who: str = "admin", **args: Any) -> Doc:
        """One edit of `who`'s copy, as either assistant makes it."""
        app = self.http.app

        async def run() -> Doc:
            ctx = await app.state.resolver.resolve(self.slug)
            engine, user = app.state.platform.engine(), uuid.UUID(self.users[who])
            if "draft_sha256" in tools.TOOLS[tool].args.model_fields:
                read = await flow_requests.call(engine, ctx, user, "get_overview", {})
                args.setdefault("draft_sha256", read["draft_sha256"])
            return await flow_requests.call(engine, ctx, user, tool, args)

        return self.http.portal.call(run)  # type: ignore[union-attr]

    def draft(self) -> Doc:
        return vault_sql("qsr", "select workflow from app.drafts where id = 1")[0][0]


def release(version: int, doc: Doc) -> None:
    vault_sql("qsr", "update app.releases set active = false")
    vault_sql(
        "qsr",
        "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
        " process_keys, sha256, active) values (%s, %s, %s::jsonb, '{}', '{}', '{}', '{}',"
        " 'x', true)",
        version,
        f"flow-requests-{version}",
        json.dumps(doc),
    )


def clear() -> None:
    for table in ("app.draft_changes", "app.releases", "app.drafts"):
        vault_sql("qsr", f"set session_replication_role = replica; delete from {table}")
    vault_sql("qsr", "delete from app.users where email like %s", "%@flow.test")
    cache_clear()


@pytest.fixture
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        client_id, slug = asyncio.run(register("qsr", "qsr"))
        owner = asyncio.run(
            platform_sql(
                "insert into platform.owners (email, name, password_hash) values"
                " (:e, 'Owner', 'not-a-hash') returning id",
                e=f"owner-{uuid.uuid4().hex[:8]}@example.com",
            )
        )[0]["id"]
        release(1, matrix_retail())
        vault_sql(
            "qsr",
            "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
            json.dumps(matrix_retail()),
        )
        users = {
            name: str(
                vault_sql(
                    "qsr",
                    "insert into app.users (email, name, status, is_client_admin)"
                    " values (%s, %s, 'active', %s) returning id",
                    f"{name}@flow.test",
                    name.title(),
                    name != "priya",
                )[0][0]
            )
            for name in ("admin", "second", "priya")
        }
        try:
            with TestClient(create_app()) as http:
                yield World(http, client_id, slug, owner, users)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :c", c=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :o", o=owner))
            clear()


def stage(doc: Doc, n: int = 0) -> Doc:
    return doc["flows"][0]["stages"][n]


def rename(world: World, name: str, n: int = 0, **more: Any) -> Doc:
    key = stage(matrix_retail(), n)["key"]
    return world.use("update_stage", **stage_args(key, name), **more)


def stage_args(key: str, name: str) -> Doc:
    fields = tools.TOOLS["update_stage"].args.model_fields
    args: Doc = {"flow": "store_launch", "stage": key, "name": name}
    for other, f in fields.items():
        if other not in args and other != "draft_sha256" and f.is_required():
            args[other] = None
    return args


@pytest.mark.integration
def test_an_admin_draws_a_change_sends_it_and_the_owner_puts_it_in_the_draft(world: World) -> None:
    before = world.get(WORKFLOW).json()
    assert before["version"] == 1 and before["changed"] is None
    assert stage(before["workflow"])["name"] == stage(matrix_retail())["name"]

    assert rename(world, "Scouting")["ok"]
    assert rename(world, "Paperwork", n=1)["ok"]
    drawn = world.get(WORKFLOW).json()["changed"]
    assert stage(drawn["workflow"])["name"] == "Scouting" and len(drawn["changes"]) == 2
    assert drawn["problems"] == []
    assert world.get(WORKFLOW, "second").json()["changed"] is None  # each admin's own
    assert world.draft() == matrix_retail()  # the owner's draft is untouched

    sent = world.http.post(
        f"{WORKFLOW}/send", json={"note": "New names"}, headers=world.auth("admin")
    )
    assert sent.status_code == 201, sent.text
    cr = sent.json()
    assert (cr["kind"], cr["status"], cr["note"]) == ("change_flow", "submitted", "New names")
    assert "patch" not in cr["payload"] and len(cr["payload"]["changes"]) == 2
    assert world.get(WORKFLOW).json()["changed"] is None  # the next change starts clean
    again = world.http.post(f"{WORKFLOW}/send", json={}, headers=world.auth("admin"))
    assert again.status_code == 409

    drawn = world.get(f"/app/admin/change-requests/{cr['id']}/workflow").json()
    assert (stage(drawn["after"])["name"], drawn["version"]) == ("Scouting", 1)

    # the owner: drawn over the release, checked, then in the draft with one click
    detail = world.get(f"/owner/change-requests/{cr['id']}", "owner").json()
    assert stage(detail["after"])["name"] == "Scouting" and detail["impact"]["problems"] == []
    assert stage(detail["before"])["name"] == stage(matrix_retail())["name"]
    listed = world.get("/owner/change-requests", "owner").json()
    assert ["patch" in r["payload"] for r in listed if r["id"] == cr["id"]] == [False]
    act = f"/owner/change-requests/{cr['id']}"
    refused = world.http.post(f"{act}/approve", headers=world.auth("owner"))
    assert refused.status_code == 409  # nothing of it is in the draft yet
    applied = world.http.post(f"{act}/apply", headers=world.auth("owner"))
    assert applied.status_code == 200, applied.text
    assert applied.json()["status"] == "in_review"
    assert (
        stage(world.draft())["name"] == "Scouting"
        and stage(world.draft(), 1)["name"] == "Paperwork"
    )
    twice = world.http.post(f"{act}/apply", headers=world.auth("owner"))
    assert twice.status_code == 409
    assert world.get(act, "owner").json()["linked_changes"] == 1
    approved = world.http.post(f"{act}/approve", headers=world.auth("owner"))
    assert approved.json()["status"] == "approved"


@pytest.mark.integration
def test_the_owners_own_edits_are_kept_and_one_in_the_same_place_is_never_overwritten(
    world,
) -> None:
    rename(world, "Scouting")
    cr = world.http.post(f"{WORKFLOW}/send", json={}, headers=world.auth("admin")).json()["id"]
    act = f"/owner/change-requests/{cr}"

    def owner_edits(n: int, name: str) -> None:
        doc = world.draft()
        stage(doc, n)["name"] = name
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))

    owner_edits(0, "Owner's name")
    impact = world.get(act, "owner").json()["impact"]
    assert "changed in the same place" in impact["problems"][0]["message"]
    refused = world.http.post(f"{act}/apply", headers=world.auth("owner"))
    assert refused.status_code == 409 and stage(world.draft())["name"] == "Owner's name"

    owner_edits(0, stage(matrix_retail())["name"])
    owner_edits(1, "Owner's other stage")
    applied = world.http.post(f"{act}/apply", headers=world.auth("owner"))
    assert applied.status_code == 200, applied.text
    assert stage(world.draft())["name"] == "Scouting"
    assert stage(world.draft(), 1)["name"] == "Owner's other stage"


@pytest.mark.integration
def test_unsent_changes_move_onto_a_newer_release_unless_it_changed_the_same_place(world) -> None:
    rename(world, "Scouting")
    newer = matrix_retail()
    stage(newer, 1)["name"] = "Published name"
    release(2, newer)
    found = world.get(WORKFLOW).json()
    assert found["version"] == 2 and found["changed"]["problems"] == []
    assert stage(found["changed"]["workflow"])["name"] == "Scouting"
    assert stage(found["changed"]["workflow"], 1)["name"] == "Published name"

    clash = matrix_retail()
    stage(clash)["name"] = "Taken"
    release(3, clash)
    found = world.get(WORKFLOW).json()
    assert "Start over" in found["changed"]["problems"][0]["message"]
    assert len(found["changed"]["changes"]) == 1  # what they had is still named
    sent = world.http.post(f"{WORKFLOW}/send", json={}, headers=world.auth("admin"))
    assert sent.status_code == 409 and "Start over" in sent.json()["detail"]
    gone = world.http.delete(f"{WORKFLOW}/changes", headers=world.auth("admin"))
    assert gone.status_code == 204 and world.get(WORKFLOW).json()["changed"] is None


@pytest.mark.integration
def test_an_edit_that_breaks_the_workflow_is_refused_and_a_stale_one_too(world: World) -> None:
    first = world.use("get_overview")["draft_sha256"]
    rename(world, "Scouting")
    stale = rename(world, "Too late", draft_sha256=first)
    assert not stale["ok"] and "read it again" in stale["summary"]
    for tool, args in (
        ("remove_task", {"task": "nope"}),
        ("set_after", {"flow": "store_launch", "stage": "legal", "after": ["nope"]}),
    ):
        refused = world.use(tool, **args)
        assert refused["ok"] is False, (tool, refused)
    assert len(world.get(WORKFLOW).json()["changed"]["changes"]) == 1


@pytest.mark.integration
def test_only_a_client_admin_reaches_any_of_it(world: World) -> None:
    for url in (WORKFLOW, TOKENS):
        assert world.get(url, "priya").status_code == 403
        assert world.get(url, "owner").status_code == 403
    rename(world, "Scouting")
    cr = world.http.post(f"{WORKFLOW}/send", json={}, headers=world.auth("admin")).json()["id"]
    assert world.get(f"/app/admin/change-requests/{cr}/workflow", "priya").status_code == 403
    assert world.get(f"/app/admin/change-requests/{uuid.uuid4()}/workflow").status_code == 404
    apply = world.http.post(f"/owner/change-requests/{cr}/apply", headers=world.auth("admin"))
    assert apply.status_code == 403


@pytest.mark.integration
def test_our_assistant_draws_on_the_copy_and_says_what_it_did(world: World) -> None:
    key = stage(matrix_retail())["key"]
    sha = world.use("get_overview")["draft_sha256"]
    args = {**stage_args(key, "Scouting"), "draft_sha256": sha}
    world.http.app.state.anthropic = Fake(
        message(call_of("update_stage", args)),
        message(said("The first stage is now Scouting."), stop="end_turn"),
    )
    body = {"messages": [{"who": "me", "text": "Call the first stage Scouting"}]}
    asked = world.http.post(f"{WORKFLOW}/ask", json=body, headers=world.auth("admin"))
    assert asked.status_code == 200, asked.text
    assert asked.json()["reply"] == "The first stage is now Scouting."
    assert stage(asked.json()["changed"]["workflow"])["name"] == "Scouting"
    # no reply left: as when Claude can't be reached
    down = world.http.post(f"{WORKFLOW}/ask", json=body, headers=world.auth("admin"))
    assert down.status_code == 503 and "Change requests" in down.json()["detail"]


@asynccontextmanager
async def assistant(app: Any, raw: str, path: str = client_mcp.PATH) -> AsyncIterator[Client]:
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://api.test", headers=bearer(raw)
    )
    async with app.router.lifespan_context(app), http:
        transport = streamable_http_client(f"http://api.test{path}", http_client=http)
        async with Client(transport) as client:
            yield client


@pytest.mark.integration
def test_the_admins_own_claude_draws_and_sends_with_a_token_that_dies_when_revoked(world) -> None:
    made = world.http.post(TOKENS, json={"name": "My Claude"}, headers=world.auth("admin"))
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    raw, token_id = made.json()["token"], made.json()["id"]
    assert raw.startswith("zmcat_")
    stored = asyncio.run(platform_sql("select token_hash from platform.client_tokens"))
    assert all(raw not in r["token_hash"] for r in stored)

    async def draw() -> tuple[Doc, ...]:
        async with assistant(create_app(), raw) as claude:

            async def use(tool: str, /, **args: Any) -> Doc:
                result = await claude.call_tool(tool, args)
                return json.loads(result.content[0].text)

            sha = (await use("get_overview"))["draft_sha256"]
            args = stage_args(stage(matrix_retail())["key"], "Scouting")
            edit = await use("update_stage", **args, draft_sha256=sha)
            other = await use("add_department", draft_sha256=sha)
            checked = await use("check_changes")
            sent = await use("send_request", note="From my Claude")
            return edit, other, checked, sent, await use("list_requests")

    edit, other, checked, sent, listed = asyncio.run(draw())
    assert edit["ok"] and checked["data"]["problems"] == [] and sent["ok"]
    assert other == {"ok": False, "summary": "No tool 'add_department' here"}
    assert [r["note"] for r in listed["data"]] == ["From my Claude"]
    assert "patch" not in listed["data"][0]["payload"]

    ping = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    headers = {**bearer(raw), "Accept": "application/json"}

    def status(path: str = client_mcp.PATH, **kw: Any) -> Any:
        return world.http.post(path, json=ping, headers={**headers, **kw})

    assert status().status_code == 200
    assert status("/mcp").status_code == 401  # never the owner's endpoint
    signed_in = world.http.post(client_mcp.PATH, json=ping, headers=world.auth("admin"))
    assert signed_in.status_code == 401  # nor a browser session here
    assert signed_in.headers["www-authenticate"] == 'Bearer error="invalid_token"'

    # no longer an admin, then no longer a token
    flag = "update app.users set is_client_admin = %s where id = %s"
    vault_sql("qsr", flag, False, world.users["admin"])
    assert status().status_code == 401
    vault_sql("qsr", flag, True, world.users["admin"])
    assert status().status_code == 200
    url = f"{TOKENS}/{token_id}"
    assert world.http.delete(url, headers=world.auth("second")).status_code == 404
    assert world.http.delete(url, headers=world.auth("admin")).status_code == 204
    assert status().status_code == 401
    assert world.get(TOKENS).json() == []

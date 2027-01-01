"""Ending cases (#526) against a real database and engine: `pytest -m integration` after dev-up.sh.

qsr runs two flows no one can withdraw from: `launch` (BD with a clean-up step, then Legal) and
`old`, which a draft drops. Platform owners close, move and (in rehearsal) delete their cases.
"""

import argparse
import asyncio
import base64
import copy
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import (
    case_controls,
    case_priority,
    cases,
    connections,
    dropped,
    endings,
    kpis,
    notifications,
    tasks,
)
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users
from zm_worker import external_tasks

from .conftest import bearer, eventually, token, with_flow_pages
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "closing.test"
USERS = {"asha": 1, "head": 2}
WHY = {"reason": "Landlord backed out"}
TABLES = (
    "app.case_migrations",  # they name releases
    "app.cases",
    "app.case_counters",
    "app.imports",
    "app.releases",
    "app.drafts",
)
EXEC = {"department": "bd", "level": 1}


def step(key: str) -> dict[str, Any]:
    return {"id": key, "name": key.replace("_", " ").title(), "performer": EXEC}


def flow(key: str, stages: list[dict[str, Any]], pattern: str) -> dict[str, Any]:
    return {
        "key": key,
        "name": key.title(),
        "case_label": "Site",
        "case_code": {"pattern": pattern},
        "start": {"performers": [EXEC], "form": "start"},
        "stages": [{"department": "bd", "name": s["key"].title(), **s} for s in stages],
    }


def workflow(
    *,
    close: bool = False,
    old: bool = True,
    token: bool = False,
    undoes: bool = False,
    pays: bool = False,
) -> dict[str, Any]:
    launch = flow(
        "launch",
        [
            {"key": "bd", "tasks": [step("visit")], "cleanup": [step("refund")]},
            {"key": "legal", "after": ["bd"], "tasks": [step("sign")]},
            {"key": "design", "after": ["bd"], "tasks": [step("draw")]},
        ],
        "CL-{seq:4}",
    )
    launch["priority"] = {"set_by": [{"department": "bd", "level": 2}]}
    launch["unique"] = [{"key": "site", "fields": ["site_name"], "counts": ["open"]}]
    if close:
        launch["controls"] = {"close": {"who": [{"department": "bd", "level": 2}]}}
    if token:  # issue 524: nothing to refund for a token of 0, else its receipt is required
        [refund] = launch["stages"][0]["cleanup"]
        refund |= {"form": "refund", "skip_if": {"field": "token", "op": "eq", "value": 0}}
    if undoes:  # issue 525: the refund undoes the visit, and BD goes on after it
        bd = launch["stages"][0]
        bd["cleanup"][0]["undoes"] = "visit"
        bd["tasks"][0]["outcomes"] = [
            {"id": "paid", "label": "Paid"},
            {"id": "no", "label": "Close", "to": "@close"},
            {"id": "later", "label": "Pay later", "to": "agree"},
        ]
        others = [
            {"id": "off", "label": "Call off", "to": "@close"},
            {"id": "back", "label": "Send back", "to": "visit"},
        ]
        bd["tasks"].append(step("agree") | {"outcomes": [{"id": "ok", "label": "Ok"}, *others]})
        launch["controls"] = {"withdraw": {"who": [{"initiator": True}]}}
    if pays:  # the visit says how much was paid: nothing to refund for 0
        launch["stages"][0]["tasks"][0]["form"] = "pay"
        launch["stages"][0]["cleanup"][0]["skip_if"] = {"field": "token", "op": "eq", "value": 0}
    waits = {"id": "child", "name": "Child", "start_case": {"flow": "launch", "wait": True}}
    waits["start_case"]["map"] = {"site_name": "site_name"}
    older = flow(
        "old",
        [
            {"key": "legal", "tasks": [step("old_check"), step("old_file")]},
            {"key": "wait", "after": ["legal"], "tasks": [waits, step("old_end")]},
        ],
        "OLD-{seq:4}",
    )
    survey = flow(
        "survey",
        [
            {"key": "pick", "tasks": [step("pick_lead") | {"form": "pick"}]},
            {
                "key": "check",
                "after": ["pick"],
                "tasks": [step("look") | {"performer": {"from_field": "lead"}}],
            },
        ],
        "SU-{seq:4}",
    )
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {
                "departments": [
                    {
                        "key": "bd",
                        "name": "BD",
                        "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head"}],
                    }
                ]
            },
            "flows": [launch, survey, older] if old else [launch, survey],
            "fields": {
                "site_name": {"type": "text", "label": "Site name", "required": True},
                "lead": {"type": "user", "label": "Lead", "required": True},
                "token": {"type": "currency", "label": "Token"},
                "receipt": {
                    "type": "document",
                    "label": "Receipt",
                    "required": True,
                    "document": {"accept": ["pdf"], "max_mb": 5},
                },
            },
            "forms": {
                "pick": {
                    "sections": [{"key": "s", "title": "Lead", "rows": [[{"field": "lead"}]]}]
                },
                "start": {
                    "sections": [
                        {
                            "key": "s",
                            "title": "Site",
                            "rows": [[{"field": "site_name"}], [{"field": "token"}]],
                        }
                    ]
                },
                "pay": {"sections": [{"key": "s", "title": "Pay", "rows": [[{"field": "token"}]]}]},
                "refund": {
                    "sections": [{"key": "s", "title": "Refund", "rows": [[{"field": "receipt"}]]}]
                },
            },
        }
    )


def clear() -> None:
    for table in TABLES:
        vault_sql("qsr", f"delete from {table}")
    vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    client_id: uuid.UUID
    users: dict[str, uuid.UUID]
    owner: uuid.UUID

    def call(self, user: str, method: str, path: str, status: int = 200, **kw: Any) -> Any:
        """As one of the client's people, or as the platform `owner` under /owner/clients/{id}."""
        if user == "owner":
            who = token("owner", client=None, sub=str(self.owner))
            path = f"/owner/clients/{self.client_id}{path}"
        else:
            who = token(client=self.slug, sub=str(self.users[user]))
        headers = {**bearer(who), **kw.pop("headers", {})}
        response = self.http.request(method, path, headers=headers, **kw)
        assert response.status_code == status, response.text
        return response.json()

    def start(self, flow_key: str = "launch", name: str = "", **values: Any) -> str:
        values = {"site_name": name or uuid.uuid4().hex, **values}
        body = {"flow": flow_key, "values": values}
        return self.call("asha", "POST", "/app/cases", 201, json=body)["code"]

    def names(self, code: str) -> list[str]:
        found = self.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
        return sorted(t["name"] for t in found)

    def submit(self, code: str, name: str, outcome: str | None = None, **values: Any) -> None:
        def task() -> list[str]:
            found = self.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
            return [t["id"] for t in found if t["name"] == name]

        found = eventually(task)
        assert found, (code, name)
        key = {"Idempotency-Key": str(uuid.uuid4())}
        path = f"/app/tasks/{found[0]}/submit"
        body = {"values": values} | ({"outcome": outcome} if outcome else {})
        self.call("asha", "POST", path, json=body, headers=key)

    def detail(self, code: str) -> Any:
        return self.call("asha", "GET", f"/app/cases/{code}")

    def close(self, code: str, status: int = 200, **body: Any) -> Any:
        return self.call("owner", "POST", f"/cases/{code}/close", status, json={**WHY, **body})

    def draft(self, **what: bool) -> None:
        doc = json.dumps(workflow(**what))
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", doc)

    def stage(self, stage: str) -> None:
        sql = "update platform.clients set stage = cast(:s as platform.client_stage) where id = :i"
        asyncio.run(platform_sql(sql, s=stage, i=self.client_id))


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
            client_id, slug = await register("qsr", "qsr", stage="rehearsal")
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
                    for u, n in USERS.items()
                ]
                seeded = await seed_users(ctx, people)
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        owner = asyncio.run(
            platform_sql(
                "insert into platform.owners (email, name, password_hash)"
                " values (:e, 'Owner', 'x') returning id",
                e=f"{uuid.uuid4().hex}@{DOMAIN}",
            )
        )[0]["id"]
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, client_id, users, owner)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :i", i=owner))
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


@pytest.fixture(autouse=True)
def fresh(world: World) -> Iterator[None]:
    """Each test starts in rehearsal, with the first release live and its draft back."""
    yield
    world.stage("rehearsal")
    world.draft()
    vault_sql("qsr", "delete from app.cases")
    with engine_client("qsr") as op:
        for i in op.get("process-instance", params={"rootProcessInstances": "true"}).json():
            op.delete(f"process-instance/{i['id']}")
    world.call("owner", "POST", "/publish", json={})


def engine_rows(code: str) -> tuple[int, int]:
    """The case's running and historic process instances."""
    with engine_client("qsr") as op:
        running = op.get("process-instance/count", params={"businessKey": code}).json()["count"]
        params = {"processInstanceBusinessKey": code}
        return running, op.get("history/process-instance/count", params=params).json()["count"]


def in_legal(world: World, name: str = "", **values: Any) -> str:
    """A site past BD, so its clean-up (Refund) is due when it closes."""
    code = world.start(name=name, **values)
    world.submit(code, "Visit")
    assert eventually(lambda: world.names(code) == ["Draw", "Sign"]), world.names(code)
    return code


def test_an_owner_closes_a_case_of_a_flow_without_a_withdraw_control(world: World) -> None:
    code = world.start(name="One")
    assert eventually(lambda: world.names(code)) == ["Visit"]
    found = world.call("owner", "GET", f"/cases/{code}/close/preview")
    assert found == {"tasks": ["Visit"], "cleanup": [], "cleaning": False, "linked": 0}
    world.call("owner", "POST", f"/cases/{code}/close", 422, json={"reason": " "})
    assert world.close(code) == {"code": code, "status": "closed"}
    assert world.names(code) == [] and engine_rows(code)[0] == 0
    detail = world.detail(code)
    assert detail["status"] == "closed" and {s["state"] for s in detail["stages"]} == {"closed"}
    [event] = [e for e in detail["events"] if e["kind"] == "closed"]
    assert (event["by_name"], event["reason"]) == ("Owner", WHY["reason"])
    listed = world.call("asha", "GET", "/app/cases?status=closed")
    assert [c["code"] for c in listed] == [code]
    told = vault_sql("qsr", "select kind, payload ->> 'closed' from app.events")
    assert {("case_withdrawn", "true"), ("case_closed", "true")} <= set(
        told
    )  # 516: a rule on either
    world.close(code, 409)
    # its value is free again under a rule that counts open cases only
    world.start(name="One")
    # a repair opens it again only where its value still is: not here
    body = {"action": "reopen", "stage": "bd", "reason": "x"}
    world.call("owner", "POST", f"/cases/{code}/repair", 422, json=body)


def test_a_closed_case_reopens_and_closes_again(world: World) -> None:
    code = world.start()
    assert eventually(lambda: world.names(code))
    world.close(code)
    body = {"action": "reopen", "stage": "bd", "reason": "He is back"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: world.names(code)) == ["Visit"]
    assert world.detail(code)["status"] == "open"
    world.close(code)
    assert world.detail(code)["status"] == "closed"


def test_a_kpi_counts_the_cases_rejected_for_a_reason_and_names_them(world: World) -> None:
    """Issue 458: 2 sites rejected for Legal this month are 2, and the tile's list has them. One
    reopened and closed by a person isn't rejected for it any more."""
    doc = workflow()
    doc["flows"][0]["stages"][0]["tasks"][0]["outcomes"] = [
        {"id": "ok", "label": "Go on"},
        {
            "id": "no",
            "label": "Reject",
            "to": "@reject",
            "reject_reasons": [{"id": "legal", "label": "Legal"}, {"id": "cost", "label": "Cost"}],
        },
    ]
    base = {"flow": "launch", "range": "1m"}
    doc["kpis"] = [
        {**base, "key": "for_legal", "label": "For Legal", "type": "rejected", "reason": "legal"},
        {**base, "key": "dropped", "label": "Rejected", "type": "rejected", "by": "reason"},
        {**base, "key": "shut", "label": "Closed", "type": "closed", "by": "reason"},
    ]
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.call("owner", "POST", "/publish", json={})

    def reject(reason: str) -> str:
        code = world.start()
        [task] = eventually(lambda: world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}"))
        body = {"values": {}, "outcome": "no", "comment": "No", "reason": reason}
        key = {"Idempotency-Key": str(uuid.uuid4())}
        world.call("asha", "POST", f"/app/tasks/{task['id']}/submit", json=body, headers=key)
        assert eventually(lambda: world.detail(code)["status"] == "rejected")
        return code

    def figures() -> dict[str, Any]:
        kpis._CACHE.clear()
        return {k["key"]: k for k in world.call("asha", "GET", "/app/kpis?cases=true")}

    first, second, third = reject("legal"), reject("legal"), reject("cost")
    found = figures()
    assert (found["for_legal"]["value"], found["for_legal"]["cases"]) == (2, [first, second])
    assert [(g["label"], g["value"]) for g in found["dropped"]["groups"]] == [
        ("Legal", 2),
        ("Cost", 1),
    ]
    assert found["dropped"]["cases"] == [first, second, third] and found["shut"]["value"] == 0

    body = {"action": "reopen", "stage": "bd", "reason": "The landlord agreed"}
    world.call("owner", "POST", f"/cases/{first}/repair", json=body)
    assert eventually(lambda: world.names(first)) == ["Visit"]
    world.close(first)
    found = figures()
    assert found["for_legal"]["cases"] == [second]
    assert [(g["label"], g["value"]) for g in found["shut"]["groups"]] == [("No reason", 1)]


def figures(world: World) -> dict[str, Any]:
    kpis._CACHE.clear()
    return {k["key"]: k for k in world.call("asha", "GET", "/app/kpis?cases=true")}


def ending_early(**closed: Any) -> dict[str, Any]:
    """`workflow()`, whose Sign rejects a site, whoever started one may withdraw it, and figures."""
    doc = workflow()
    launch = doc["flows"][0]
    launch["stages"][1]["tasks"][0]["outcomes"] = [
        {"id": "ok", "label": "Go on"},
        {"id": "no", "label": "Reject", "to": "@reject"},
    ]
    launch["controls"] = {"withdraw": {"who": [{"initiator": True}]}}
    base = {"flow": "launch", "per": "month"}
    doc["kpis"] = [
        {**base, "key": "running", "label": "Open", "type": "open"},
        {"flow": "launch", "key": "money", "label": "Money", "type": "sum", "field": "token"},
        {**base, "key": "rejected", "label": "Rejected", "type": "rejected"},
        {**base, "key": "closed", "label": "Closed", "type": "closed", **closed},
    ]
    return doc


def put_live(world: World, doc: dict[str, Any]) -> None:
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.call("owner", "POST", "/publish", json={})


def reject(world: World, code: str) -> None:
    [task] = [
        t
        for t in world.call("asha", "GET", f"/app/tasks?scope=mine&case={code}")
        if t["name"] == "Sign"
    ]
    key = {"Idempotency-Key": str(uuid.uuid4())}
    body = {"values": {}, "outcome": "no", "comment": "No"}
    world.call("asha", "POST", f"/app/tasks/{task['id']}/submit", json=body, headers=key)


def happened_last_month(code: str) -> None:
    """The case's history so far, moved to four days before this month."""
    vault_sql(
        "qsr",
        "update operaton.act_hi_detail d set time_ = d.time_ - (now() - date_trunc('month', now())"
        " + interval '4 days') from app.cases c where c.code = %s"
        " and d.proc_inst_id_ = c.process_instance_id",
        code,
    )
    vault_sql(
        "qsr", "update app.cases set created_at = now() - interval '60 days' where code = %s", code
    )


@pytest.mark.parametrize("how", ["rejected", "closed"])
def test_a_figure_takes_a_case_as_ended_from_the_decision(world: World, how: str) -> None:
    """Issue 709: with its clean-up still open a site is out of Open and its money, and in Rejected
    or Closed; decided last month and cleaned up this one, it counts in last month."""
    put_live(world, ending_early())
    stays, goes = in_legal(world, token=5), in_legal(world, token=100)
    if how == "rejected":
        reject(world, goes)
    else:
        world.close(goes)
    assert eventually(lambda: world.names(goes)) == ["Refund"]
    found = figures(world)
    assert (found["running"]["cases"], found["money"]["value"]) == ([stays], 5)
    assert found[how]["cases"] == [goes]
    happened_last_month(goes)
    world.submit(goes, "Refund")
    assert world.detail(goes)["status"] == how
    found = figures(world)
    assert [p["value"] for p in found[how]["series"]][-2:] == [1, 0]
    assert found["running"]["series"][-2]["value"] == 0  # at that month's end


def test_withdrawn_sites_and_open_cleanups_have_figures_of_their_own(world: World) -> None:
    """Issue 709: and a `closed` figure published before counts withdrawn sites as it did."""
    doc = ending_early(with_withdrawn=False)
    base = {"flow": "launch"}
    doc["kpis"] += [
        {**base, "key": "before", "label": "Closed", "type": "closed"},
        {**base, "key": "withdrawn", "label": "Withdrawn", "type": "withdrawn"},
        {**base, "key": "cleaning", "label": "In clean-up", "type": "in_cleanup"},
    ]
    put_live(world, doc)
    assert world.call("asha", "GET", "/app/ui")["flows"][0]["withdraw"] is True
    no, shut, back = in_legal(world), in_legal(world), in_legal(world)
    reject(world, no)
    world.close(shut)
    world.call("asha", "POST", f"/app/cases/{back}/withdraw", json={})
    assert eventually(lambda: all(world.names(c) == ["Refund"] for c in (no, shut, back)))

    def counted() -> dict[str, list[str]]:
        return {k: v["cases"] for k, v in figures(world).items() if k != "money"}

    ended = {
        "running": [],
        "rejected": [no],
        "closed": [shut],
        "withdrawn": [back],
        "before": [shut, back],
    }
    assert counted() == {**ended, "cleaning": [no, shut, back]}
    listed = {c["code"]: c for c in world.call("asha", "GET", "/app/cases")}
    assert {c: (r["status"], r["closing_to"]) for c, r in listed.items()} == {
        no: ("closing", "rejected"),
        shut: ("closing", "closed"),
        back: ("closing", "withdrawn"),
    }
    assert [world.detail(c)["closing_to"] for c in (no, shut, back)] == [
        "rejected",
        "closed",
        "withdrawn",
    ]
    for code in (no, shut, back):
        world.submit(code, "Refund")
    assert counted() == {**ended, "cleaning": []}
    assert figures(world)["before"]["definition"].startswith("Sites closed or withdrawn in")
    # the warehouse's own fact stays as it was
    facts = vault_sql("qsr", "select end_state from app.wh_v1_cases('-infinity')")
    assert sorted(facts) == [("closed",), ("closed",), ("rejected",)]


def test_a_site_rejected_reopened_and_rejected_again_counts_once_on_the_later_day(
    world: World,
) -> None:
    """Issue 709: reopened, it leaves the month of its first rejection."""
    put_live(world, ending_early())
    code = in_legal(world)
    reject(world, code)
    world.submit(code, "Refund")
    assert eventually(lambda: world.detail(code)["status"] == "rejected")
    happened_last_month(code)
    found = figures(world)["rejected"]
    assert [p["value"] for p in found["series"]][-2:] == [1, 0]
    body = {"action": "reopen", "stage": "legal", "reason": "A new offer"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: "Sign" in world.names(code))
    found = figures(world)
    assert (found["rejected"]["cases"], found["running"]["cases"]) == ([], [code])
    reject(world, code)
    assert eventually(lambda: world.detail(code)["status"] in ("closing", "rejected"))
    found = figures(world)
    assert (found["rejected"]["cases"], found["running"]["cases"]) == ([code], [])
    assert [p["value"] for p in found["rejected"]["series"]][-2:] == [0, 1]


def test_a_close_runs_the_finished_stages_cleanup_then_ends(world: World) -> None:
    code = in_legal(world)
    found = world.call("owner", "GET", f"/cases/{code}/close/preview")
    assert found["cleanup"] == ["Bd"] and sorted(found["tasks"]) == ["Draw", "Sign"]
    assert world.close(code)["status"] == "closing"
    assert eventually(lambda: world.names(code)) == ["Refund"]
    assert world.detail(code)["status"] == "closing"
    assert world.call("asha", "GET", "/app/cases")[0]["status"] == "closing"
    assert [c["code"] for c in world.call("asha", "GET", "/app/cases?status=closing")] == [code]
    assert world.call("asha", "GET", "/app/cases?status=closed") == []
    with pytest.raises(Conflict, match="cleanup"):  # a bulk hold would strand it
        asyncio.run(hold_case(world, code))
    assert world.call("owner", "GET", f"/cases/{code}/close/preview")["cleaning"]
    world.close(code, 409)  # only skipping the clean-up ends it now
    world.submit(code, "Refund")
    assert engine_rows(code)[0] == 0
    detail = world.detail(code)
    assert detail["status"] == "closed"
    assert [c["code"] for c in world.call("asha", "GET", "/app/cases?status=closed")] == [code]
    assert world.call("asha", "GET", "/app/cases?status=closing") == []
    facts = vault_sql("qsr", "select end_state from app.wh_v1_cases('-infinity')")
    assert facts == [("closed",)]  # the engine says COMPLETED
    kinds = [e["kind"] for e in detail["events"]]
    assert kinds.count("cleanup_done") == 1 and kinds.count("closed") == 1


def test_a_stage_a_repair_ran_again_is_cleaned_up_for_each_run(world: World) -> None:
    code = in_legal(world)
    body = {"action": "move", "stage": "bd", "reason": "Visit it again"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    world.submit(code, "Visit")
    assert eventually(lambda: world.names(code) == ["Draw", "Sign"]), world.names(code)
    found = world.call("owner", "GET", f"/cases/{code}/close/preview")
    assert found["cleanup"] == ["Bd (2 times)"]
    assert world.close(code)["status"] == "closing"
    assert eventually(lambda: world.names(code) == ["Refund", "Refund"]), world.names(code)
    world.submit(code, "Refund")
    assert world.detail(code)["status"] == "closing" and world.names(code) == ["Refund"]
    world.submit(code, "Refund")
    assert engine_rows(code)[0] == 0 and world.detail(code)["status"] == "closed"


@pytest.mark.parametrize("started", [False, True])
def test_a_close_can_skip_the_cleanup(world: World, started: bool) -> None:
    code = in_legal(world)
    if started:
        world.close(code)
        assert eventually(lambda: world.names(code)) == ["Refund"]
    assert world.close(code, skip_cleanup=True)["status"] == "closed"
    assert engine_rows(code)[0] == 0 and world.names(code) == []
    detail = world.detail(code)
    assert detail["status"] == "closed"
    said = [e["reason"] for e in detail["events"] if e["kind"] == "closed"]
    assert said[-1].startswith(endings.SKIPPED)  # its activity says no refund was made


def test_a_cleanup_step_is_skipped_by_its_rule_and_needs_its_document(world: World) -> None:
    """Issue 524: no token, no refund step; with one, no submit without the receipt."""
    world.draft(token=True)
    world.call("owner", "POST", "/publish", json={})
    free = in_legal(world, token=0)
    world.close(free)
    assert eventually(lambda: world.detail(free)["status"] == "closed")
    assert world.names(free) == [] and engine_rows(free)[0] == 0
    [run] = [e for e in world.detail(free)["events"] if e["kind"] == "cleanup_done"]
    assert run["stage"] == "bd"

    paid = in_legal(world, token=50000)
    assert world.close(paid)["status"] == "closing"
    assert eventually(lambda: world.names(paid)) == ["Refund"]
    [task] = world.call("asha", "GET", f"/app/tasks?scope=mine&case={paid}")
    key = {"Idempotency-Key": str(uuid.uuid4())}
    path = f"/app/tasks/{task['id']}/submit"
    refused = world.call("asha", "POST", path, 422, json={"values": {}}, headers=key)
    assert "receipt" in json.dumps(refused)
    assert world.names(paid) == ["Refund"] and world.detail(paid)["status"] == "closing"


@pytest.fixture
def undoing(world: World) -> World:
    """Issue 525: BD is Visit (its refund undoes it), then Agree."""
    world.draft(undoes=True)
    world.call("owner", "POST", "/publish", json={})
    return world


def visited(world: World, outcome: str = "paid") -> str:
    """A site whose deposit is paid, its stage still open at Agree."""
    code = world.start()
    world.submit(code, "Visit", outcome)
    return code


def refunded(world: World, code: str, status: str) -> None:
    """The refund is the one step left of the case, and ends it."""
    assert eventually(lambda: world.names(code) == ["Refund"]), world.names(code)
    assert world.detail(code)["status"] in ("closing", "rejecting")
    world.submit(code, "Refund")
    assert eventually(lambda: engine_rows(code)[0] == 0)
    assert world.detail(code)["status"] == status


def cleaned(world: World, code: str) -> list[str]:
    """The stages the case's history says were cleaned up."""
    return [e["stage"] for e in world.detail(code)["events"] if e["kind"] == "cleanup_done"]


@pytest.mark.parametrize("how", ["withdraw", "a button", "an owner"])
def test_a_done_step_is_undone_though_its_stage_is_still_open(undoing: World, how: str) -> None:
    code = visited(undoing)
    assert eventually(lambda: undoing.names(code)) == ["Agree"]
    if how == "withdraw":
        undoing.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    elif how == "a button":
        undoing.submit(code, "Agree", "off")
    else:
        found = undoing.call("owner", "GET", f"/cases/{code}/close/preview")
        assert (found["tasks"], found["cleanup"]) == (["Agree"], ["Bd"])
        assert undoing.close(code)["status"] == "closing"
    refunded(undoing, code, "withdrawn" if how == "withdraw" else "closed")
    assert cleaned(undoing, code) == ["bd"]


@pytest.mark.parametrize(("asked", "paid"), [(0, 500), (500, 0)])
def test_a_cleanup_reads_what_the_step_it_undoes_said(world: World, asked: int, paid: int) -> None:
    """Greptile on #637: the visit's stage is still open, so the case had only the start's token."""
    world.draft(undoes=True, pays=True)
    world.call("owner", "POST", "/publish", json={})
    code = world.start(token=asked)
    world.submit(code, "Visit", "paid", token=paid)
    assert eventually(lambda: world.names(code)) == ["Agree"]
    world.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    if paid:
        refunded(world, code, "withdrawn")
    assert eventually(lambda: engine_rows(code)[0] == 0), world.names(code)
    assert world.detail(code)["status"] == "withdrawn"


def test_a_step_that_wasnt_done_is_not_undone(undoing: World) -> None:
    held = undoing.start()
    assert eventually(lambda: undoing.names(held)) == ["Visit"]
    assert undoing.call("owner", "GET", f"/cases/{held}/close/preview")["cleanup"] == []
    assert undoing.close(held)["status"] == "closed"
    left = undoing.start()
    assert eventually(lambda: undoing.names(left)) == ["Visit"]
    undoing.call("asha", "POST", f"/app/cases/{left}/withdraw", json=WHY)
    refused = visited(undoing, "no")  # its own button that closes the case is not its way on
    for code in (left, refused):
        assert eventually(lambda c=code: engine_rows(c)[0] == 0)
        assert undoing.names(code) == []
        assert cleaned(undoing, code) == []


def test_a_case_that_runs_to_its_end_undoes_nothing(undoing: World) -> None:
    code = visited(undoing)
    undoing.submit(code, "Agree", "ok")
    undoing.submit(code, "Sign")
    undoing.submit(code, "Draw")
    assert eventually(lambda: undoing.detail(code)["status"] == "completed")
    assert engine_rows(code)[0] == 0 and undoing.names(code) == []


def test_a_done_step_is_undone_once_after_its_stage_ended_and_ran_again(undoing: World) -> None:
    code = visited(undoing)
    undoing.submit(code, "Agree", "ok")
    assert eventually(lambda: undoing.names(code) == ["Draw", "Sign"]), undoing.names(code)
    body = {"action": "move", "stage": "bd", "reason": "Visit it again"}
    undoing.call("owner", "POST", f"/cases/{code}/repair", json=body)
    undoing.submit(code, "Visit", "paid")
    assert undoing.close(code)["status"] == "closing"
    refunded(undoing, code, "closed")

    body = {"action": "reopen", "stage": "bd", "reason": "He is back"}
    undoing.call("owner", "POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: undoing.names(code)) == ["Visit"]
    # it was refunded: there is nothing to undo until it is paid again
    assert undoing.call("owner", "GET", f"/cases/{code}/close/preview")["cleanup"] == []
    undoing.submit(code, "Visit", "paid")
    assert eventually(lambda: undoing.names(code)) == ["Agree"]
    undoing.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    refunded(undoing, code, "withdrawn")


@pytest.mark.parametrize("how", ["withdrawn", "closed"])
def test_a_case_of_another_flow_is_undone_from_the_stage_it_moved_to(
    undoing: World, how: str
) -> None:
    code = undoing.start("old")
    undoing.draft(old=False, undoes=True)
    where = {"action": "move", "to_flow": "launch", **WHY}
    assert act(undoing, **where, to_stage="legal")["done"] == [code]
    assert eventually(lambda: "Sign" in undoing.names(code)), undoing.names(code)
    if how == "withdrawn":
        undoing.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    else:
        assert undoing.close(code)["status"] == "closing"
    refunded(undoing, code, how)
    assert cleaned(undoing, code) == ["bd"]  # its history says so, though BD never ran here
    if how == "withdrawn":  # it can't be reopened
        return
    path = f"/cases/{code}/repair/preview?action=reopen&stage=legal"
    plan = undoing.call("owner", "GET", path)
    assert any("Bd's cleanup ran" in n for n in plan["notes"]), plan


def go_live(world: World, name: str, undoes: bool, side: bool = False) -> None:
    doc = workflow(undoes=True)
    launch = doc["flows"][0]
    launch["name"] = name
    if not undoes:
        del launch["stages"][0]["cleanup"][0]["undoes"]
    if side:  # issue 507: the visit runs beside the stage, in the case's main process
        visit, agree = launch["stages"][0]["tasks"]
        visit["holds_stage"] = False
        del visit["outcomes"]
        agree["outcomes"] = [o for o in agree["outcomes"] if o.get("to") != "visit"]
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    world.call("owner", "POST", "/publish", json={})


def move_up(world: World, code: str) -> None:
    """Moves the case to the release that is live."""
    [[old]] = vault_sql("qsr", "select release_version from app.cases where code = %s", code)
    world.call("owner", "POST", "/migration", 201, json={"from_version": old, "codes": [code]})

    def moved() -> bool:
        world.call("owner", "GET", "/migration/moves")
        now = vault_sql("qsr", "select release_version from app.cases where code = %s", code)
        return bool(now[0][0] > old)

    assert eventually(moved, wait=60)


@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize("before", [False, True])
def test_a_done_step_is_undone_once_after_a_move_to_a_release_that_undoes_it(
    world: World, before: bool, ended: bool
) -> None:
    """`before`: the old release undoes it too, else its cleanup waits for the stage to end."""

    go_live(world, "One", before)
    code = visited(world)
    if ended:
        world.submit(code, "Agree", "ok")
    now = ["Draw", "Sign"] if ended else ["Agree"]
    assert eventually(lambda: world.names(code) == now), world.names(code)
    go_live(world, "Two", True)
    move_up(world, code)
    world.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    refunded(world, code, "withdrawn")


@pytest.mark.parametrize("moves", [False, True])
@pytest.mark.parametrize("done", [False, True])
def test_a_side_step_is_undone_once_it_is_done(world: World, moves: bool, done: bool) -> None:
    go_live(world, "One", not moves, side=True)
    code = world.start()
    assert eventually(lambda: len(world.names(code)) == 2), world.names(code)
    if done:
        world.submit(code, "Visit")
        assert eventually(lambda: world.names(code) == ["Agree"]), world.names(code)
    if moves:
        go_live(world, "Two", True, side=True)
        move_up(world, code)
    world.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    if done:
        refunded(world, code, "withdrawn")
    assert eventually(lambda: engine_rows(code)[0] == 0), world.names(code)
    assert cleaned(world, code) == (["bd"] if done else [])


def test_a_step_that_jumped_elsewhere_is_not_undone_after_a_move(world: World) -> None:
    """Its button led past its normal way on, where the mark sits: nothing was paid."""
    go_live(world, "One", False)
    code = visited(world, "later")
    assert eventually(lambda: world.names(code)) == ["Agree"]
    go_live(world, "Two", True)
    move_up(world, code)
    world.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    assert eventually(lambda: engine_rows(code)[0] == 0)
    assert world.detail(code)["status"] == "withdrawn"
    assert cleaned(world, code) == []


@pytest.mark.parametrize("then", ["later", None])
def test_a_step_done_once_is_undone_though_it_was_sent_back(world: World, then: str | None) -> None:
    """Paid, sent back, and then left by a button that leads elsewhere (`then`), or open still when
    the case moves: it was paid, so it is refunded, once."""
    go_live(world, "One", False)
    code = visited(world)
    world.submit(code, "Agree", "back")
    assert eventually(lambda: world.names(code)) == ["Visit"]
    if then:
        world.submit(code, "Visit", then)
        assert eventually(lambda: world.names(code)) == ["Agree"]
    go_live(world, "Two", True)
    move_up(world, code)
    world.call("asha", "POST", f"/app/cases/{code}/withdraw", json=WHY)
    refunded(world, code, "withdrawn")
    assert cleaned(world, code) == ["bd"]


def import_in_legal(world: World) -> str:
    """A site that comes in from a sheet in Legal: BD is done, but never ran here."""
    admin = "update app.users set is_client_admin = %s where id = %s"
    vault_sql("qsr", admin, True, str(world.users["head"]))
    try:
        sheet = base64.b64encode(b"Site ID,Site,Status\nS-1,Mall,Legal\n").decode()
        body = {"kind": "cases", "target": "launch", "file_name": "s.csv", "content": sheet}
        found = world.call("head", "POST", "/app/admin/imports", 201, json=body)
        path = f"/app/admin/imports/{found['id']}"
        mapping = {
            "columns": {"Site": "site_name"},
            "id_column": "Site ID",
            "status_column": "Status",
            "statuses": {"Legal": {"stages": ["legal"]}},
        }
        world.call("head", "POST", f"{path}/dry-run", json=mapping)
        assert eventually(lambda: world.call("head", "POST", f"{path}/run")["done"])
    finally:
        vault_sql("qsr", admin, False, str(world.users["head"]))
    [[code]] = vault_sql("qsr", "select code from app.cases where import_id is not null")
    return str(code)


@pytest.mark.parametrize("came", ["imported", "from another flow"])
@pytest.mark.parametrize("again", [None, "open", "later"])
def test_a_stage_done_before_the_case_came_in_is_undone_once_after_a_move(
    world: World, came: str, again: str | None
) -> None:
    """BD never ran in this case's process: only its mark says it was done. `again`: a repair ran
    it here since, and it is open as the case moves, or was left by a button that leads elsewhere;
    what was done before the case came in stays done."""
    go_live(world, "One", False)
    if came == "imported":
        code = import_in_legal(world)
    else:
        code = world.start("old")
        world.draft(old=False, undoes=True)
        where = {"action": "move", "to_flow": "launch", "to_stage": "legal", **WHY}
        assert act(world, **where)["done"] == [code]
    assert eventually(lambda: "Sign" in world.names(code)), world.names(code)
    if again:
        body = {"action": "move", "stage": "bd", "reason": "Visit it again"}
        world.call("owner", "POST", f"/cases/{code}/repair", json=body)
        assert eventually(lambda: "Visit" in world.names(code)), world.names(code)
    if again == "later":
        world.submit(code, "Visit", "later")
        assert eventually(lambda: "Agree" in world.names(code)), world.names(code)
    go_live(world, "Two", True)
    move_up(world, code)
    assert world.call("owner", "GET", f"/cases/{code}/close/preview")["cleanup"] == ["Bd"]
    assert world.close(code)["status"] == "closing"
    refunded(world, code, "closed")
    assert cleaned(world, code) == ["bd"]


def test_a_case_reopened_after_its_refund_is_not_refunded_again_by_a_move(world: World) -> None:
    """Its new run starts with the closed run's marks, BD's too, whose work the close undid."""
    go_live(world, "One", False)
    code = visited(world)
    world.submit(code, "Agree", "ok")
    assert eventually(lambda: world.names(code) == ["Draw", "Sign"]), world.names(code)
    assert world.close(code)["status"] == "closing"
    refunded(world, code, "closed")
    body = {"action": "reopen", "stage": "legal", "reason": "He is back"}
    world.call("owner", "POST", f"/cases/{code}/repair", json=body)
    assert eventually(lambda: "Sign" in world.names(code)), world.names(code)
    go_live(world, "Two", True)
    move_up(world, code)
    assert world.call("owner", "GET", f"/cases/{code}/close/preview")["cleanup"] == []
    assert world.close(code)["status"] == "closed"
    assert world.names(code) == [] and engine_rows(code)[0] == 0


async def hold_case(world: World, code: str) -> None:
    async with Stack() as stack:
        ctx = await stack.ctx(world.slug)
        async with ctx.db.connect() as conn:
            case = (await tasks._cases_by_code(conn, [code]))[code]
        await case_controls.hold_case(ctx, case, None, None)


def hold(world: World, code: str) -> None:
    """As `hold_case` does, which this flow offers nobody."""
    with engine_client("qsr") as op:
        [main] = vault_sql(
            "qsr", "select process_instance_id from app.cases where code = %s", code
        )[0]
        on = {"value": True, "type": "Boolean"}
        op.put(f"process-instance/{main}/variables/case_on_hold", json=on)
        for i in op.get("process-instance", params={"businessKey": code}).json():
            op.put(f"process-instance/{i['id']}/suspended", json={"suspended": True})
    assert world.detail(code)["on_hold"]


def test_a_held_case_without_cleanup_closes(world: World) -> None:
    code = world.start()
    assert eventually(lambda: world.names(code))
    hold(world, code)
    assert world.close(code)["status"] == "closed"
    detail = world.detail(code)
    assert (detail["status"], detail["on_hold"]) == ("closed", False)


def test_a_held_case_closes_with_its_cleanup(world: World) -> None:
    code = in_legal(world)
    hold(world, code)
    assert world.close(code)["status"] == "closing"
    world.submit(code, "Refund")
    assert world.detail(code)["status"] == "closed"


def test_a_close_the_engine_fails_changes_nothing_and_can_be_done_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = world.start()
    assert eventually(lambda: world.names(code))
    real = OperatonClient.delete_process_instance

    async def down(self: Any, instance: str) -> None:
        raise OperatonError("delete", None, None)

    monkeypatch.setattr(OperatonClient, "delete_process_instance", down)
    world.close(code, 502)
    assert world.detail(code)["status"] == "open" and world.names(code) == ["Visit"]
    assert not [e for e in world.detail(code)["events"] if e["kind"] == "closed"]

    async def answer_lost(self: Any, instance: str) -> None:
        await real(self, instance)
        raise OperatonError("delete", None, None)

    monkeypatch.setattr(OperatonClient, "delete_process_instance", answer_lost)
    world.close(code, 502)
    assert world.detail(code)["status"] == "closed"  # it did end, unrecorded
    monkeypatch.undo()
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    world.close(code)  # so closing again records who and why
    assert [e["reason"] for e in world.detail(code)["events"] if e["kind"] == "closed"] == [
        WHY["reason"]
    ]
    world.close(code, 409)


def set_priority(world: World, *levels: Any) -> list[Any]:
    """`head` gives a site each of `levels` at once: what each request answered or raised."""

    async def run(code: str) -> list[Any]:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            bodies = [case_priority.PriorityIn(level=v, reason="Rent is due") for v in levels]
            who = world.users["head"]
            each = (case_priority.set_level(ctx, who, code, b) for b in bodies)
            return await asyncio.gather(*each, return_exceptions=True)

    [[code]] = vault_sql("qsr", "select code from app.cases")
    return asyncio.run(run(code))


def by_hand() -> tuple[Any, list[tuple[Any, ...]]]:
    """The only site's level, and the changes on record, in order."""
    [[level]] = vault_sql("qsr", "select priority from app.cases")
    sql = "select payload ->> 'was', payload ->> 'now' from app.events where kind = %s order by id"
    return level, [tuple(r) for r in vault_sql("qsr", sql, case_priority.SET)]


def waiting_for_the_case() -> bool:
    """Someone waits for a lock another request holds."""
    return bool(vault_sql("qsr", "select count(*) from pg_locks where not granted")[0][0])


def test_a_case_that_closes_between_the_two_looks_keeps_its_priority(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 558: closed after the request saw it open, before it had the case's lock."""
    code = world.start()
    assert eventually(lambda: world.names(code))
    real, looks = cases.status_of, []

    async def closes_after_the_first(ctx: Any, case: Any) -> Any:
        looks.append(await real(ctx, case))
        if len(looks) == 1:
            await endings.end_case(ctx, code, "Backed out", by=None, by_kind="client")
        return looks[-1]

    with monkeypatch.context() as mp:
        mp.setattr(cases, "status_of", closes_after_the_first)
        [refused] = set_priority(world, "urgent")
    assert isinstance(refused, Conflict) and looks == ["open", "closed"]
    assert by_hand() == (None, [])


def test_a_priority_waits_for_the_close_under_way(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 558: the close has the case but hasn't told the engine: only its lock says so."""
    code = world.start()
    assert eventually(lambda: world.names(code))
    real = endings._record
    asked: list[Future[Any]] = []

    async def record(*args: Any) -> None:
        await real(*args)
        asked.append(pool.submit(set_priority, world, "urgent"))
        assert await asyncio.to_thread(eventually, waiting_for_the_case)

    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as mp:
        mp.setattr(endings, "_record", record)
        world.close(code)
        [refused] = asked[0].result()
    assert isinstance(refused, Conflict)
    assert by_hand() == (None, [])


def test_two_people_setting_a_priority_queue(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 558: the second reads what the first left."""
    code = world.start()
    assert eventually(lambda: world.names(code))
    real = notifications.emit

    async def emit(*args: Any, **kw: Any) -> bool:
        if not by_hand()[1]:  # the first, not saved yet
            assert await asyncio.to_thread(eventually, waiting_for_the_case)
        return await real(*args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(notifications, "emit", emit)
        done = set_priority(world, "urgent", "high")
    assert sorted(d.priority for d in done) == ["high", "urgent"]
    level, told = by_hand()
    first = "high" if level == "urgent" else "urgent"
    assert told == [("normal", first), (first, level)]


def done_in_the_engine(code: str, name: str) -> int:
    """The step completed while an answer of ours is under way: the engine's status for it."""
    with engine_client("qsr") as op:
        query = {"processInstanceBusinessKey": code, "name": name}
        [found] = op.get("task", params=query).json()
        return op.post(f"task/{found['id']}/complete", json={}).status_code


@pytest.mark.parametrize("last", ["Visit", "Sign"])
def test_a_stage_that_finishes_while_its_case_closes_is_never_missed(
    world: World, monkeypatch: pytest.MonkeyPatch, last: str
) -> None:
    """With no clean-up due yet the close would just stop the case, without BD's refund."""
    code = in_legal(world) if last == "Sign" else world.start()
    assert eventually(lambda: last in world.names(code))
    real = endings._record

    async def record(*args: Any) -> None:
        await real(*args)
        assert done_in_the_engine(code, last) == 204

    with monkeypatch.context() as mp:
        mp.setattr(endings, "_record", record)
        assert world.close(code, 409)["detail"] == endings.MOVED
    detail = world.detail(code)
    assert (detail["status"], detail["on_hold"]) == ("open", False)
    assert not [e for e in detail["events"] if e["kind"] == "closed"]
    left = ["Draw"] if last == "Sign" else ["Draw", "Sign"]
    assert eventually(lambda: world.names(code) == left), world.names(code)
    assert world.close(code)["status"] == "closing"
    assert eventually(lambda: world.names(code)) == ["Refund"]


def test_only_the_people_the_live_release_names_close_a_case(world: World) -> None:
    code = world.start()
    assert eventually(lambda: world.names(code))
    world.call("head", "POST", f"/app/cases/{code}/close", 403, json=WHY)
    world.draft(close=True)
    # the setting alone makes a new release, and reaches the case on the old one
    assert world.call("owner", "POST", "/publish", json={})["created"]
    assert world.detail(code)["can_close"] is False
    world.call("asha", "POST", f"/app/cases/{code}/close", 403, json=WHY)
    assert world.call("head", "GET", f"/app/cases/{code}")["can_close"] is True
    world.call("head", "POST", f"/app/cases/{code}/close", json=WHY)
    [event] = [e for e in world.detail(code)["events"] if e["kind"] == "closed"]
    assert event["by_name"] == "Head"


def work() -> None:
    asyncio.run(external_tasks.run_all())


def waiting_parent(world: World) -> tuple[str, str]:
    """An `old` case waiting for the `launch` case it opened."""
    parent = world.start("old")
    world.submit(parent, "Old Check")
    world.submit(parent, "Old File")

    def child() -> list[Any]:
        work()
        return world.detail(parent)["linked"]

    found = eventually(child)
    assert found
    return parent, found[0]["code"]


@pytest.mark.parametrize("how", ["close", "delete"])
def test_a_parent_goes_on_once_the_case_it_waits_for_is_gone(world: World, how: str) -> None:
    parent, child = waiting_parent(world)
    assert world.call("owner", "GET", f"/cases/{parent}/close/preview")["linked"] == 1
    if how == "close":
        world.close(child)
        work()
    else:
        asyncio.run(delete(world, child))
    assert eventually(lambda: world.names(parent)) == ["Old End"]


def test_a_case_whose_parent_has_ended_is_deleted(world: World) -> None:
    parent, child = waiting_parent(world)
    world.close(parent)
    asyncio.run(delete(world, child))
    assert engine_rows(child) == (0, 0) and world.detail(parent)["status"] == "closed"


async def delete(world: World, code: str) -> None:
    async with Stack() as stack:
        await endings.delete_case(await stack.ctx(world.slug), code)


def act(world: World, status: int = 200, **body: Any) -> Any:
    listed = world.call("owner", "GET", "/draft/dropped-flows")["flows"]
    ids = [c["instance_id"] for f in listed for c in f["cases"]]
    return world.call(
        "owner", "POST", "/draft/dropped-flows/old/cases", status, json={"instances": ids, **body}
    )


def test_dropping_a_flow_with_14_open_rehearsal_cases_by_deleting_them(world: World) -> None:
    codes = [world.start("old") for _ in range(14)]
    world.submit(codes[0], "Old Check")  # one was worked on
    kept = world.start()
    world.draft(old=False)
    refused = world.call("owner", "POST", "/publish", 409, json={})
    assert "14 open cases" in refused["detail"]
    listed = world.call("owner", "GET", "/draft/dropped-flows")
    assert listed["can_delete"] and [f["flow"] for f in listed["flows"]] == ["old"]
    assert [c["code"] for c in listed["flows"][0]["cases"]] == sorted(codes)
    done = act(world, action="delete")
    assert done["failed"] == [] and sorted(done["done"]) == sorted(codes)
    assert [engine_rows(c) for c in codes] == [(0, 0)] * 14
    assert vault_sql("qsr", "select code from app.cases") == [(kept,)]
    assert world.call("owner", "GET", "/draft/dropped-flows")["flows"] == []
    assert world.call("owner", "POST", "/publish", json={})["created"]


def test_a_live_clients_cases_are_never_deleted(world: World) -> None:
    code = world.start("old")
    world.draft(old=False)
    world.stage("live")
    assert world.call("owner", "GET", "/draft/dropped-flows")["can_delete"] is False
    assert "close or move" in act(world, 409, action="delete")["detail"]
    with pytest.raises(Conflict, match="Only a client in rehearsal"):
        asyncio.run(delete(world, code))
    assert engine_rows(code)[0] > 0
    act(world, 422, action="close")  # it needs a reason
    assert act(world, action="close", **WHY) == {"done": [code], "failed": []}
    assert world.call("owner", "POST", "/publish", json={})["created"]
    assert world.detail(code)["status"] == "closed"  # still there, on its own release


def test_a_case_moves_to_a_stage_of_another_flow(world: World) -> None:
    code = world.start("old", name="Moved")
    world.submit(code, "Old Check")
    taken = world.start(name="Taken")
    clash = world.start("old", name="Taken")
    world.draft(old=False)
    targets = world.call("owner", "GET", "/draft/dropped-flows")["targets"]
    assert [(t["flow"], [s["key"] for s in t["stages"]]) for t in targets] == [
        ("launch", ["bd", "legal", "design"]),
        ("survey", ["pick", "check"]),
    ]
    where = {"action": "move", "to_flow": "launch", **WHY}
    act(world, 422, **where)  # to which stage?
    done = act(world, **where, to_stage="legal")
    assert done["done"] == [code]
    [failed] = done["failed"]  # another site of that flow has its name
    assert failed == {"code": clash, "reason": f"Site name is already used by {taken}"}
    detail = world.detail(code)
    assert (detail["flow"], detail["status"]) == ("launch", "open")
    assert {s["key"]: s["state"] for s in detail["stages"]} == {
        "bd": "done",
        "legal": "open",
        "design": "done",
    }
    [event] = [e for e in detail["events"] if e["kind"] == "flow_changed"]
    assert event["reason"] == f"Old to Launch, Legal: {WHY['reason']}"
    assert eventually(lambda: "Sign" in world.names(code)), world.names(code)
    assert "Old File" not in world.names(code)
    world.submit(code, "Sign")
    assert eventually(lambda: world.detail(code)["status"] == "completed")
    assert world.detail(clash)["flow"] == "old" and world.detail(taken)["status"] == "open"


def test_a_case_never_moves_to_a_step_that_would_reach_nobody(world: World) -> None:
    """The field that says who does it is asked for in a stage the case would skip."""
    code = world.start("old")
    # its first stage starts as an async job (#261): count only once that stage's process is there
    assert eventually(lambda: world.names(code)) == ["Old Check"]
    before = engine_rows(code)
    world.draft(old=False)
    where = {"action": "move", "to_flow": "survey", **WHY}
    [failed] = act(world, **where, to_stage="check")["failed"]
    assert failed["reason"] == (
        "It has no Lead, which says who gets 'Look', and no step from Check on asks for it first"
    )
    assert world.detail(code)["flow"] == "old" and engine_rows(code) == before
    assert act(world, **where, to_stage="pick") == {"done": [code], "failed": []}
    assert eventually(lambda: "Pick Lead" in world.names(code))


def test_a_moved_case_brings_what_the_new_flows_start_form_asks_for(world: World) -> None:
    """The case holds the person; only the start form of its new flow, never filled, asks for it."""

    def draft(*, old: bool) -> None:
        doc = workflow(old=old)
        look = step("look_again") | {"performer": {"from_field": "lead"}}
        asked = flow("asked", [{"key": "again", "tasks": [look]}], "AS-{seq:4}")
        asked["start"]["form"] = "pick"
        doc["flows"].append(asked)
        new = json.dumps(with_flow_pages(doc))
        vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", new)

    draft(old=True)
    world.call("owner", "POST", "/publish", json={})
    code = world.start("old")
    vault_sql(
        "qsr",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'lead', to_jsonb(%s::text), release_version from app.cases where code = %s",
        str(world.users["asha"]),
        code,
    )
    draft(old=False)
    done = act(world, action="move", to_flow="asked", to_stage="again", **WHY)
    assert done == {"done": [code], "failed": []}
    assert eventually(lambda: world.names(code)) == ["Look Again"]


def test_no_step_is_done_in_the_old_flow_while_its_case_moves(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = world.start("old")
    assert eventually(lambda: world.names(code)) == ["Old Check"]
    world.draft(old=False)
    where = {"action": "move", "to_flow": "launch", "to_stage": "bd", **WHY}
    vault_sql(
        "qsr",
        "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
        " release_version, values, submitted_by, idempotency_key, status) select id, 'old_check',"
        " 'x', 'zm:old_check', release_version, '{}', %s, 'x', 'completed' from app.cases"
        " where code = %s",
        world.users["asha"],
        code,
    )
    [failed] = act(world, **where)["failed"]  # its values aren't there yet
    assert "still being saved" in failed["reason"]
    assert world.detail(code)["on_hold"] is False and world.names(code) == ["Old Check"]
    vault_sql("qsr", "delete from app.submissions where idempotency_key = 'x'")
    told: list[int] = []
    real = dropped._refuse_nobody

    def meanwhile(*args: Any) -> None:
        told.append(done_in_the_engine(code, "Old Check"))
        real(*args)

    monkeypatch.setattr(dropped, "_refuse_nobody", meanwhile)
    assert act(world, **where) == {"done": [code], "failed": []}
    assert told[0] >= 400  # the engine refused it
    assert eventually(lambda: world.names(code)) == ["Visit"]


def test_a_connectors_answer_is_not_saved_on_a_case_that_moved_meanwhile(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other service had the call before the move: its answer comes once the new flow has the
    case's values, and would show without its tasks and rules knowing."""
    code = world.start("old", name="Before")
    world.draft(old=False)
    answers: list[Future[Any]] = []
    real = dropped._refuse_nobody

    async def ctx_of(stack: Stack) -> tuple[Any, tasks.Case]:
        ctx = await stack.ctx(world.slug)
        async with ctx.db.connect() as conn:
            return ctx, (await tasks._cases_by_code(conn, [code]))[code]

    async def answer() -> Any:
        async with Stack() as stack:
            ctx, case = await ctx_of(stack)
            run = connections.Run({"site_name": "Late"}, connections.DONE, None)
            it = {"connector": "http_post"}
            who = world.users["asha"]
            return await connections.save_run(ctx, case, "erp", it, "task-1", who, run)

    def meanwhile(*args: Any) -> None:
        answers.append(pool.submit(asyncio.run, answer()))
        waits = "select 1 from pg_locks where not granted limit 1"
        assert eventually(lambda: answers[0].done() or vault_sql("qsr", waits))
        real(*args)

    monkeypatch.setattr(dropped, "_refuse_nobody", meanwhile)
    with ThreadPoolExecutor(1) as pool:
        where = {"action": "move", "to_flow": "launch", "to_stage": "bd", **WHY}
        assert act(world, **where) == {"done": [code], "failed": []}
        with pytest.raises(connections.Away):
            answers[0].result(20)
    values = "select value from app.case_values where field = 'site_name'"
    assert vault_sql("qsr", values) == [("Before",)]


def test_a_held_case_stays_on_hold_in_its_new_flow(world: World) -> None:
    code = world.start("old")
    assert eventually(lambda: world.names(code))
    hold(world, code)
    world.draft(old=False)
    done = act(world, action="move", to_flow="launch", to_stage="bd", **WHY)
    assert done == {"done": [code], "failed": []}
    detail = world.detail(code)
    assert (detail["flow"], detail["status"], detail["on_hold"]) == ("launch", "open", True)
    kinds = vault_sql("qsr", "select kind from app.events where kind = 'case_withdrawn'")
    assert kinds == []


def test_a_leftover_process_is_removed_with_the_rest(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The move is done but the old process couldn't be removed: it is listed, and goes on the
    next try; the moved case is untouched."""
    code = world.start("old")
    assert eventually(lambda: world.names(code))
    world.draft(old=False)

    async def down(self: Any, instance: str) -> None:
        raise OperatonError("delete", None, None)

    monkeypatch.setattr(OperatonClient, "delete_process_instance", down)
    done = act(world, action="move", to_flow="launch", to_stage="bd", **WHY)
    assert [f["code"] for f in done["failed"]] == [code]
    monkeypatch.undo()
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    [flow_] = world.call("owner", "GET", "/draft/dropped-flows")["flows"]
    assert [(c["code"], c["leftover"]) for c in flow_["cases"]] == [(code, True)]
    assert act(world, action="delete")["done"] == [code]
    assert eventually(lambda: world.names(code) == ["Visit"])
    assert world.call("owner", "POST", "/publish", json={})["created"]


def test_a_delete_that_fails_half_way_is_finished_by_the_next(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = in_legal(world)
    vault_sql(
        "qsr",
        "insert into app.comments (case_id, author, body)"
        " select id, created_by, 'x' from app.cases",
    )

    async def down(*_: Any) -> None:
        raise OperatonError("bucket", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(endings, "erase_files", down)
        with pytest.raises(OperatonError):
            asyncio.run(delete(world, code))
    assert vault_sql("qsr", "select count(*) from app.cases")[0][0] == 1
    asyncio.run(delete(world, code))
    assert engine_rows(code) == (0, 0)
    for table in ("cases", "submissions", "case_values", "comments", "unique_values", "events"):
        assert vault_sql("qsr", f"select count(*) from app.{table}")[0][0] == 0, table


def test_a_half_deleted_case_stays_in_publish_until_its_rows_are_gone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, ended, other = world.start("old"), world.start("old"), world.start("old")
    world.close(ended)
    world.draft(old=False)

    async def down(*_: Any) -> None:
        raise OperatonError("bucket", None, None)

    with monkeypatch.context() as mp:
        mp.setattr(endings, "erase_files", down)
        assert {f["code"] for f in act(world, action="delete")["failed"]} == {code, other}
    [found] = world.call("owner", "GET", "/draft/dropped-flows")["flows"]
    assert {c["code"]: c["half_deleted"] for c in found["cases"]} == {code: True, other: True}
    where = {"action": "move", "to_flow": "launch", "to_stage": "bd", **WHY}
    for body in ({"action": "close", **WHY}, where):  # nothing else brings it back
        assert {f["code"] for f in act(world, **body)["failed"]} == {code, other}
    assert act(world, action="delete")["failed"] == []
    assert vault_sql("qsr", "select code from app.cases") == [(ended,)]
    assert world.call("owner", "GET", "/draft/dropped-flows")["flows"] == []


def test_a_moved_case_has_the_approvers_above_its_initiator(world: World) -> None:
    code = world.start("old")
    doc = workflow(old=False)
    [_, legal, _] = doc["flows"][0]["stages"]
    above, manager = {"relative": "initiator", "up": 1}, {"manager_of": "initiator"}
    legal["tasks"] = [
        {**step(key), "approval": {"chain": [{"approver": who}], "allow_reject": False}}
        for key, who in (("sign", above), ("seal", manager))
    ]
    both = {**doc, "flows": [*doc["flows"], workflow()["flows"][-1]]}
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(both))
    world.call("owner", "POST", "/publish", json={})
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    where = {"action": "move", "to_flow": "launch", "to_stage": "legal", **WHY}
    [failed] = act(world, **where)["failed"]
    assert "has no manager set" in failed["reason"] and world.detail(code)["flow"] == "old"
    head = str(world.users["head"])
    boss = "update app.users set reports_to = %s where id = %s"
    vault_sql("qsr", boss, head, str(world.users["asha"]))
    try:
        assert act(world, **where)["done"] == [code]

        def approvals() -> list[Any]:
            found = world.call("head", "GET", f"/app/tasks?scope=mine&case={code}")
            return [t for t in found if "__appr" in t["form_key"]]

        for name in ("Sign", "Seal"):  # the level above approves the first, the manager the second
            world.submit(code, name)
            [task] = eventually(approvals)
            key = {"Idempotency-Key": str(uuid.uuid4())}
            body = {"values": {}, "outcome": "approve"}
            path = f"/app/tasks/{task['id']}/submit"
            world.call("head", "POST", path, json=body, headers=key)
        assert eventually(lambda: world.detail(code)["status"] == "completed")
    finally:
        vault_sql("qsr", boss, None, str(world.users["asha"]))


def test_a_sample_batch_is_undone_after_steps_were_done(world: World) -> None:
    body = copy.deepcopy({"flow": "launch", "count": 3})
    world.call("owner", "POST", "/rehearsal/password")
    world.call("owner", "POST", "/rehearsal/cast")
    batch = world.call("owner", "POST", "/rehearsal/sites", 201, json=body)
    code = world.start()  # one of the batch's, worked on
    world.submit(code, "Visit")
    vault_sql("qsr", "update app.cases set import_id = %s where code = %s", batch["id"], code)
    undone = world.call("owner", "POST", f"/rehearsal/sites/{batch['id']}/undo")
    assert undone["count"] == 4
    assert vault_sql("qsr", "select count(*) from app.cases")[0][0] == 0
    assert engine_rows(code) == (0, 0)

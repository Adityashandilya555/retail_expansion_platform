"""The tasks API against the local stack (#26): `pytest -m integration` after scripts/dev-up.sh.

pilot runs Matrix Retail plus a second flow (`audit`) and a legal section hidden below L2; qsr
runs its own template, only to have another client's task id. One case, MX-0001, is driven
through the API to `legal_dd_checklist` once for the module; the tests then follow it.
Registry rows get random slugs; the vault tables and deployments are cleaned before and after.
"""

import argparse
import asyncio
import importlib.util
import json
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from zm_api import attention, delegation, handovers, locks, lookups, reassign, tasks
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.errors import Conflict
from zm_api.main import create_app
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.publish import publish
from zm_api.releases import cache_clear, seed_draft
from zm_api.users import seed_users
from zm_worker.reconcile import reconcile_all

from .conftest import JWT_SECRET, bearer, eventually, token, with_flow_pages
from .test_publish import (
    INI,
    PLATFORM_URL,
    VAULTS,
    engine_client,
    platform_sql,
    register,
    vault_sql,
)
from .test_tasks_unit import matrix_retail, with_hidden_section

pytestmark = pytest.mark.integration

KEY = Fernet.generate_key().decode()
USERS = {
    "bd1": ("bd", 1),
    "bd2": ("bd", 2),
    "legal1": ("legal", 1),
    "legal2": ("legal", 2),
    "legal2b": ("legal", 2),  # the second Legal L2: approves what legal2 filed (#217)
    # who the user-field tests (#171) pick, and who does the steps around them
    "design1": ("design", 1),
    "design2": ("design", 2),
    "design3": ("design", 1),
    "pe1": ("pe", 1),
    "pe2": ("pe", 2),
    "project1": ("project", 1),
    "project2": ("project", 2),
    "management1": ("management", 1),
    "leaver": ("bd", 1),
}
NAMES = {"design1": "Asha Rao"}  # everyone else is named after their key ("Design2")
PICKS = {"design_exec": "design1", "pe_exec": "pe1", "project_exec": "project1"}
DEMO = Path(__file__).parents[3] / "scripts" / "demo_s1.py"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts", "app.list_rows")


def env_vars() -> dict[str, str]:
    return {
        "SECRETS_ENCRYPTION_KEY": KEY,
        "JWT_SECRET": JWT_SECRET,
        "PLATFORM_DATABASE_URL": PLATFORM_URL,
    }


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the module's registry rows are sealed with KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = with_hidden_section(matrix_retail())
    review = next(t for t in tasks._flow_tasks(doc["flows"][0]) if t["id"] == "design_recce_review")
    review["show"].append("design_exec")
    doc["fields"]["audit_store"] = {"type": "text", "label": "Store", "required": True}
    doc["fields"]["audit_owner"] = {"type": "user", "label": "Owner"}  # assigns no step
    doc["fields"]["audit_notes"] = {"type": "textarea", "label": "Notes"}
    doc["forms"]["audit_start"] = {
        "sections": [
            {
                "key": "store",
                "title": "Store",
                "rows": [[{"field": "audit_store"}], [{"field": "audit_owner"}]],
            }
        ]
    }
    # #53: the start form budgets items; the check starts from them, and computes their cost
    doc["fields"]["audit_budget"] = {
        "type": "line_items",
        "label": "Budget",
        "template_rows": ["Signage"],
    }
    doc["fields"]["audit_items"] = {
        "type": "line_items",
        "label": "Items found",
        "seed_from": "audit_budget",
    }
    doc["fields"]["audit_gst"] = {"type": "number", "label": "GST %"}
    doc["fields"]["audit_cost"] = {
        "type": "computed",
        "label": "Cost with GST",
        "formula": "sum(audit_items) * (1 + audit_gst / 100)",
    }
    doc["forms"]["audit_start"]["sections"][0]["rows"].append([{"field": "audit_budget"}])
    doc["forms"]["audit_check"] = {
        "sections": [
            {
                "key": "notes",
                "title": "Notes",
                "rows": [
                    [{"field": "audit_notes"}],
                    [{"field": "audit_items"}],
                    [{"field": "audit_gst"}],
                    [{"field": "audit_cost"}],
                ],
            }
        ]
    }
    # S3-56: a cost centre from a list (its owner filled in), a site from the site flow's open
    # cases (its name filled in as the store), and a city from a list, with no publish
    doc["lists"] = [
        {
            "key": "cost_centres",
            "label": "Cost centres",
            "columns": [{"key": "name", "label": "Name"}, {"key": "owner", "label": "Owner"}],
        },
        {"key": "cities", "label": "Cities", "columns": [{"key": "name", "label": "Name"}]},
    ]
    doc["fields"]["audit_cc"] = {
        "type": "lookup",
        "label": "Cost centre",
        "source": {"list": "cost_centres"},
        "show": ["name"],
        "fills": [{"from": "owner", "to": "audit_cc_owner"}],
    }
    doc["fields"]["audit_cc_owner"] = {"type": "text", "label": "Budget owner"}
    doc["fields"]["audit_site"] = {
        "type": "lookup",
        "label": "Site",
        "source": {"flow": doc["flows"][0]["key"], "status": ["open"]},
        "show": ["site_name", "code"],
        "fills": [{"from": "site_name", "to": "audit_store"}],
    }
    doc["fields"]["audit_city"] = {
        "type": "select",
        "label": "City",
        "options_from": {"list": "cities", "label": "name"},
    }
    doc["forms"]["audit_start"]["sections"][0]["rows"] += [
        [{"field": "audit_cc"}],
        [{"field": "audit_cc_owner"}],
        [{"field": "audit_site"}],
        [{"field": "audit_city"}],
    ]
    doc["flows"].append(
        {
            "key": "audit",
            "name": "Store audit",
            "case_label": "Audit",
            "case_code": {"pattern": "AU-{seq:3}"},
            "start": {
                "performers": [{"department": "bd", "level": 1, "or_above": True}],
                "form": "audit_start",
            },
            "stages": [
                {
                    "key": "audit_visit",
                    "name": "Visit",
                    "department": "bd",
                    "tasks": [
                        {
                            "id": "audit_check",
                            "name": "Check the store",
                            "performer": {"department": "bd", "level": 1},
                            "form": "audit_check",
                            "outcomes": [
                                {"id": "pass", "label": "Pass"},
                                {"id": "fail", "label": "Fail"},
                            ],
                        }
                    ],
                }
            ],
        }
    )
    # S3-56 review: a lookup that fills a required field, and a field a rule over that filled
    # value shows (also filled), on the start form and on a task's; a lookup in a section hidden
    # below BD L2
    doc["fields"]["supply_cc"] = {
        "type": "lookup",
        "label": "Cost centre",
        "source": {"list": "cost_centres"},
        "show": ["name"],
        "fills": [
            {"from": "owner", "to": "supply_owner"},
            {"from": "name", "to": "supply_cc_name"},
        ],
    }
    doc["fields"]["supply_owner"] = {"type": "text", "label": "Budget owner", "required": True}
    doc["fields"]["supply_cc_name"] = {
        "type": "text",
        "label": "Cost centre name",
        "visible_if": {"field": "supply_owner", "op": "is_set"},
    }
    doc["fields"]["supply_secret"] = {
        "type": "lookup",
        "label": "Cost centre (with owner)",
        "source": {"list": "cost_centres"},
        "show": ["name", "owner"],
    }
    doc["fields"]["supply_notes"] = {"type": "textarea", "label": "Notes"}
    supply_rows = [
        [{"field": "supply_cc"}],
        [{"field": "supply_owner"}],
        [{"field": "supply_cc_name"}],
    ]
    doc["forms"]["supply_start"] = {
        "sections": [
            {"key": "supply", "title": "Supply", "rows": supply_rows},
            {
                "key": "finance",
                "title": "Finance",
                "rows": [[{"field": "supply_secret"}]],
                "hidden_below_level": {"department": "bd", "level": 2},
            },
        ]
    }
    doc["forms"]["supply_work"] = {
        "sections": [
            {"key": "work", "title": "Work", "rows": [*supply_rows, [{"field": "supply_notes"}]]}
        ]
    }
    doc["flows"].append(
        {
            "key": "supply",
            "name": "Supply",
            "case_label": "Supply",
            "case_code": {"pattern": "SU-{seq:3}"},
            "start": {
                "performers": [{"department": "bd", "level": 1, "or_above": True}],
                "form": "supply_start",
            },
            "stages": [
                {
                    "key": "supply_order",
                    "name": "Order",
                    "department": "bd",
                    "tasks": [
                        {
                            "id": "supply_work",
                            "name": "Order it",
                            "performer": {"department": "bd", "level": 1},
                            "form": "supply_work",
                        }
                    ],
                }
            ],
        }
    )
    # #52: an approval chain (Legal L2, then Management L1) after a Legal step, which may send
    # back to either step of its stage and rejects with a reason
    doc["fields"]["permit_site"] = {"type": "text", "label": "Site", "required": True}
    doc["fields"]["permit_notes"] = {"type": "textarea", "label": "Notes"}
    doc["forms"]["permit_start"] = {
        "sections": [{"key": "site", "title": "Site", "rows": [[{"field": "permit_site"}]]}]
    }
    doc["forms"]["permit_work"] = {
        "sections": [{"key": "notes", "title": "Notes", "rows": [[{"field": "permit_notes"}]]}]
    }
    doc["flows"].append(
        {
            "key": "permit",
            "name": "Permit",
            "case_label": "Permit",
            "case_code": {"pattern": "PM-{seq:3}"},
            "start": {
                "performers": [{"department": "legal", "level": 1, "or_above": True}],
                "form": "permit_start",
            },
            "stages": [
                {
                    "key": "permit_legal",
                    "name": "Permit",
                    "department": "legal",
                    "tasks": [
                        {
                            "id": "permit_draft",
                            "name": "Draft the permit",
                            "performer": {"department": "legal", "level": 1},
                            "form": "permit_work",
                        },
                        {
                            "id": "permit_file",
                            "name": "File the permit",
                            "performer": {"department": "legal", "level": 1},
                            "form": "permit_work",
                            "approval": {
                                "chain": [
                                    {"approver": {"department": "legal", "level": 2}},
                                    {"approver": {"department": "management", "level": 1}},
                                ],
                                "send_back_to": ["permit_file", "permit_draft"],
                                "reject_reasons": [
                                    {"id": "title", "label": "Title not clear"},
                                    {"id": "zoning", "label": "Zoning doesn't allow it"},
                                ],
                            },
                        },
                    ],
                }
            ],
        }
    )
    # #217 separation of duties: Legal L2 files, and the approval is Legal L2's too, so whoever
    # filed is in the approving group and must still be kept from it
    doc["flows"].append(
        {
            "key": "sod",
            "name": "Separation of duties",
            "case_label": "Filing",
            "case_code": {"pattern": "SD-{seq:3}"},
            "start": {
                "performers": [{"department": "legal", "level": 2, "or_above": True}],
                "form": "permit_start",
            },
            "stages": [
                {
                    "key": "sod_legal",
                    "name": "Filing",
                    "department": "legal",
                    "tasks": [
                        {
                            "id": "sod_file",
                            "name": "File it",
                            "performer": {"department": "legal", "level": 2},
                            "form": "permit_work",
                            "approval": {
                                "chain": [{"approver": {"department": "legal", "level": 2}}],
                                "allow_self": False,
                            },
                        }
                    ],
                }
            ],
        }
    )
    return with_flow_pages(doc)  # #350: Publish needs each flow's pages


def clear_vaults() -> None:
    for vault in VAULTS:
        for table in TABLES:
            vault_sql(vault, f"delete from {table}")
        vault_sql(vault, "delete from app.users where email like %s", "%@tasks.test")


def op(engine: str) -> httpx.Client:
    return engine_client(engine)


@dataclass
class World:
    http: TestClient
    slugs: dict[str, str]
    ids: dict[str, uuid.UUID]
    users: dict[str, uuid.UUID]
    qsr_task: str

    def auth(self, user: str, **headers: str) -> dict[str, str]:
        return {**bearer(token(client=self.slugs["pilot"], sub=str(self.users[user]))), **headers}

    def tasks(self, user: str, **params: str) -> list[dict[str, Any]]:
        response = self.http.get("/app/tasks", params=params, headers=self.auth(user))
        assert response.status_code == 200, response.text
        return response.json()

    def task(self, user: str, form_key: str, case: str, scope: str = "mine") -> dict[str, Any]:
        found = eventually(
            lambda: [
                t for t in self.tasks(user, scope=scope, case=case) if t["form_key"] == form_key
            ]
        )
        assert len(found) == 1, (user, form_key, found)
        return found[0]

    def submit(
        self, user: str, task_id: str, key: str | None = None, **body: Any
    ) -> httpx.Response:
        headers = self.auth(user, **{"Idempotency-Key": key or str(uuid.uuid4())})
        return self.http.post(f"/app/tasks/{task_id}/submit", json=body, headers=headers)

    def do(self, user: str, form_key: str, case: str, **body: Any) -> dict[str, Any]:
        response = self.submit(user, self.task(user, f"zm:{form_key}", case)["id"], **body)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "committed"
        return response.json()

    def start(self, user: str, flow: str, values: dict[str, Any]) -> httpx.Response:
        body = {"flow": flow, "values": values}
        return self.http.post("/app/cases", json=body, headers=self.auth(user))

    def people(self, user: str, field: str, **params: str) -> httpx.Response:
        return self.http.get(f"/app/fields/{field}/people", params=params, headers=self.auth(user))


class Stack:
    """A resolver for direct calls, opened and closed in one event loop (see test_publish.py)."""

    def __init__(self) -> None:
        self.registry = PlatformRegistry()
        self.resolver = Resolver(self.registry)

    async def ctx(self, slug: str) -> ClientContext:
        ctx = await self.resolver.resolve(slug)
        assert ctx is not None
        return ctx

    async def __aenter__(self) -> "Stack":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.resolver.aclose()


START = {
    "site_name": "Indiranagar",
    "city": "Bengaluru",
    "address": "12th Main",
    "store_model": "kiosk",
}


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vaults()
        cache_clear()

        async def setup() -> tuple[dict, dict, dict, str]:
            ids, slugs = {}, {}
            for name in ("pilot", "qsr"):
                ids[name], slugs[name] = await register(name, name)
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                pilot, qsr = await stack.ctx(slugs["pilot"]), await stack.ctx(slugs["qsr"])
                await publish(pilot, stack.registry.engine(), None)
                await seed_draft(qsr, "qsr")
                released = await publish(qsr, stack.registry.engine(), None)
                seeded = await seed_users(
                    pilot,
                    [
                        {
                            "email": f"{u}@tasks.test",
                            "name": NAMES.get(u, u.title()),
                            "department": d,
                            "level": n,
                        }
                        for u, (d, n) in USERS.items()
                    ],
                )
                users = {s.email.split("@")[0]: s.id for s in seeded}
                # a task on qsr's own engine, started directly: only its id matters here
                keys = json.loads(
                    vault_sql("qsr", "select process_keys::text from app.releases")[0][0]
                )
                await qsr.operaton.start_by_key(
                    next(iter(keys.values())),
                    values={"initiator": str(uuid.uuid4()), "initiator_groups": ",,"},
                )
                # #261: stage starts are async, so the first task, in a stage
                # process, appears once the job executor runs: poll for it
                found: list[dict[str, Any]] = []
                for _ in range(80):
                    found = await qsr.operaton.list_tasks({"processDefinitionKeyLike": "%"})
                    if found:
                        break
                    await asyncio.sleep(0.25)
                assert released.version == 1 and found
                return ids, slugs, users, found[0]["id"]

        ids, slugs, users, qsr_task = asyncio.run(setup())
        try:
            with TestClient(create_app()) as http:
                yield World(http, slugs, ids, users, qsr_task)
        finally:
            asyncio.run(
                platform_sql(
                    "delete from platform.clients where id = any(:ids)", ids=list(ids.values())
                )
            )
            clear_vaults()
            cache_clear()
            for name in ("pilot", "qsr"):
                with op(name) as client:
                    found = client.get("deployment", params={"name": f"{slugs[name]}-release"})
                    for d in found.json():
                        client.delete(f"deployment/{d['id']}", params={"cascade": "true"})


@pytest.fixture(scope="module")
def mx1(world: World) -> dict[str, Any]:
    """MX-0001, started by BD L1 and driven through the API to `legal_dd_checklist`."""
    response = world.start("bd1", "store_launch", START)
    assert response.status_code == 201, response.text
    case = response.json()
    assert (case["code"], case["flow"], case["release_version"]) == ("MX-0001", "store_launch", 1)

    world.do("bd2", "bd_review_draft", "MX-0001", outcome="shortlist")
    site = world.task("bd1", "zm:bd_site_details", "MX-0001")
    # a missing required field: 422 at its path, nothing recorded, the task still open
    missing = world.submit("bd1", site["id"], values={"carpet_area": 1200})
    assert missing.status_code == 422
    assert {e["path"] for e in missing.json()["errors"]} == {
        "/frontage_ft",
        "/monthly_rent",
        "/nearest_competitor_m",
    }
    assert vault_sql(
        "pilot", "select count(*) from app.submissions where operaton_task_id = %s", site["id"]
    ) == [(0,)]
    with op("pilot") as client:
        assert client.get(f"task/{site['id']}").status_code == 200
    world.do(
        "bd1",
        "bd_site_details",
        "MX-0001",
        values={
            "carpet_area": 1200,
            "frontage_ft": 30,
            "monthly_rent": 150000,
            "nearest_competitor_m": 500,
        },
    )
    approve = world.task("bd2", "zm:bd_approve_details", "MX-0001")
    detail = world.http.get(f"/app/tasks/{approve['id']}", headers=world.auth("bd2")).json()
    assert detail["show"]["store_model"] == "kiosk" and detail["show"]["carpet_area"] == 1200
    world.do("bd2", "bd_approve_details", "MX-0001", outcome="approve")
    world.do("bd1", "bd_upload_loi", "MX-0001", values={"loi_signed_on": "2026-10-01"})
    world.do("bd2", "bd_send_legal", "MX-0001", outcome="send")
    world.task("legal1", "zm:legal_dd_checklist", "MX-0001")  # Legal starts as a job (#261)
    return case


def test_initiator_is_the_user_not_the_service_account(world: World, mx1: dict) -> None:
    with op("pilot") as client:
        found = client.get(
            "history/variable-instance",
            params={"processInstanceId": mx1["process_instance_id"], "variableName": "initiator"},
        ).json()
        groups = client.get(
            "history/variable-instance",
            params={
                "processInstanceId": mx1["process_instance_id"],
                "variableName": "initiator_groups",
            },
        ).json()
    assert [v["value"] for v in found] == [str(world.users["bd1"])]
    assert [v["value"] for v in groups] == [",bd__L1,"]
    # the start form's values are in the vault, not in Operaton
    rows = vault_sql(
        "pilot",
        "select field, value from app.case_values where case_id = %s and submission_id is null",
        mx1["id"],
    )
    assert dict(rows) == START


def test_legal_l1_sees_it_l2_under_team_and_bd_l1_not_at_all(world: World, mx1: dict) -> None:
    mine = [t for t in world.tasks("legal1", scope="mine") if t["case_code"] == "MX-0001"]
    assert [(t["form_key"], t["stage"], t["flow"]) for t in mine] == [
        ("zm:legal_dd_checklist", "legal", "store_launch")
    ]
    team = [t for t in world.tasks("legal2", scope="team") if t["case_code"] == "MX-0001"]
    assert "zm:legal_dd_checklist" in [t["form_key"] for t in team]
    assert "zm:legal_dd_checklist" not in [t["form_key"] for t in world.tasks("legal2")]
    assert all(t["form_key"] != "zm:legal_dd_checklist" for t in world.tasks("bd1"))
    response = world.http.get("/app/tasks", params={"scope": "team"}, headers=world.auth("bd1"))
    assert response.status_code == 403
    task_id = mine[0]["id"]
    assert world.http.get(f"/app/tasks/{task_id}", headers=world.auth("bd1")).status_code == 404


def test_a_section_hidden_below_l2_is_not_in_l1s_form(world: World, mx1: dict) -> None:
    task = world.task("legal1", "zm:legal_dd_checklist", "MX-0001")
    l1 = world.http.get(f"/app/tasks/{task['id']}", headers=world.auth("legal1")).json()
    assert l1["editable"] is True
    assert l1["case"]["code"] == "MX-0001"
    assert "dd_partner_notes" not in l1["form"]["schema"]["properties"]
    assert "partner" not in [s["key"] for s in l1["form"]["layout"]]
    l2 = world.http.get(f"/app/tasks/{task['id']}", headers=world.auth("legal2")).json()
    assert l2["editable"] is False  # team: read-only
    assert "dd_partner_notes" in l2["form"]["schema"]["properties"]

    response = world.submit("legal1", task["id"], values={"dd_partner_notes": "x"})
    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"path": "/dd_partner_notes", "message": "Not a field of this form"}
    ]
    # read-only means read-only
    assert world.submit("legal2", task["id"], values={}).status_code == 404


def test_submit_completes_in_operaton_and_commits_long_text_only_here(
    world: World, mx1: dict
) -> None:
    task = world.task("legal1", "zm:legal_dd_checklist", "MX-0001")
    with op("pilot") as client:
        stage_instance = client.get(f"task/{task['id']}").json()["processInstanceId"]
    notes = "n" * 5000
    key = str(uuid.uuid4())
    values = {"dd_title_doc": True, "dd_sanctioned_plan": True, "dd_notes": notes}
    first = world.submit("legal1", task["id"], key, values=values)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "committed" and first.json()["release_version"] == 1

    # the same key again: the first result, no second completion
    again = world.submit("legal1", task["id"], key, values=values)
    assert again.status_code == 200 and again.json() == first.json()
    # and a key reused for another task is refused
    other = world.task("bd1", "zm:fin_ca_entry", "MX-0001")
    assert world.submit("bd1", other["id"], key, values={}).status_code == 409

    with op("pilot") as client:
        assert client.get(f"task/{task['id']}").status_code == 404
        done = client.get("history/task", params={"taskId": task["id"], "finished": "true"}).json()
        assert [d["deleteReason"] for d in done] == ["completed"]
        verdict = client.post(
            "task",
            json={"processInstanceBusinessKey": "MX-0001", "candidateGroups": ["legal__L2"]},
        ).json()
        assert [t["taskDefinitionKey"] for t in verdict] == ["legal_dd_verdict"]
        engine_vars = client.get(
            "history/variable-instance", params={"processInstanceId": stage_instance}
        ).json()
    assert "dd_notes" not in {v["name"] for v in engine_vars}  # > 4000 chars: never sent

    rows = vault_sql(
        "pilot",
        "select status, release_version, length(values->>'dd_notes'), idempotency_key"
        " from app.submissions where operaton_task_id = %s",
        task["id"],
    )
    assert rows == [("committed", 1, 5000, key)]
    stored = vault_sql(
        "pilot",
        "select count(*) from app.case_values v join app.submissions s on s.id = v.submission_id"
        " where s.operaton_task_id = %s",
        task["id"],
    )
    assert stored == [(3,)]
    # the verdict shows the checklist's values, read from the vault
    verdict_item = world.task("legal2", "zm:legal_dd_verdict", "MX-0001")
    detail = world.http.get(f"/app/tasks/{verdict_item['id']}", headers=world.auth("legal2")).json()
    assert detail["editable"] is True
    assert detail["show"]["dd_notes"] == notes and detail["show"]["dd_title_doc"] is True
    assert detail["show_labels"]["dd_title_doc"] == "Title document clear"  # from the release
    assert detail["show_types"]["dd_title_doc"] == "yes_no"  # how the panel reads it (#338)


def test_a_crash_after_completing_is_finished_by_the_reconciler(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = world.task("bd1", "zm:fin_ca_entry", "MX-0001")
    completions: list[str] = []
    real_complete = OperatonClient.complete

    async def counting(self: OperatonClient, task_id: str, values: dict) -> None:
        completions.append(task_id)
        await real_complete(self, task_id, values)

    async def crash(ctx: ClientContext, submission_id: uuid.UUID) -> None:
        raise RuntimeError("killed between complete and commit")

    monkeypatch.setattr(OperatonClient, "complete", counting)
    values = {"ca_code": "CA-1", "ca_amount": 50000, "kyc_done": True}

    async def crashing_submit() -> tasks.Submission:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            with monkeypatch.context() as m:
                m.setattr(tasks, "commit", crash)
                # issue 446: the engine took it, so it is taken, not an error
                return await tasks.submit(
                    ctx, world.users["bd1"], task["id"], values, idempotency_key="crash-1"
                )

    assert asyncio.run(crashing_submit()).status == "completed"
    status = "select status, attempts from app.submissions where idempotency_key = 'crash-1'"
    assert vault_sql("pilot", status) == [("completed", 0)]
    assert completions == [task["id"]]

    counts = asyncio.run(reconcile_all(older_than=0))  # the worker's pass over every client
    assert counts[world.slugs["pilot"]]["committed"] == 1
    assert vault_sql("pilot", status) == [("committed", 0)]
    assert completions == [task["id"]]  # no second completion
    rows = vault_sql(
        "pilot",
        "select field from app.case_values v join app.submissions s on s.id = v.submission_id"
        " where s.idempotency_key = 'crash-1' order by field",
    )
    assert rows == [("ca_amount",), ("ca_code",), ("kyc_done",)]
    assert asyncio.run(reconcile_all(older_than=0))[world.slugs["pilot"]] == {}  # nothing left


def test_a_submission_operaton_refuses_is_failed(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Someone claims the task between our check and our claim: Operaton refuses, the user gets
    409, the submission is failed with the reason, and its key can't be replayed."""
    task = world.task("bd2", "zm:fin_supervisor", "MX-0001")
    real_claim = OperatonClient.claim

    async def raced(self: OperatonClient, task_id: str, user_id: str) -> None:
        await real_claim(self, task_id, str(world.users["bd1"]))
        await real_claim(self, task_id, user_id)

    monkeypatch.setattr(OperatonClient, "claim", raced)
    response = world.submit("bd2", task["id"], "refused-1", outcome="approve")
    assert response.status_code == 409, response.text
    rows = vault_sql(
        "pilot",
        "select status, last_error from app.submissions where idempotency_key = 'refused-1'",
    )
    assert rows[0][0] == "failed" and "TaskAlreadyClaimedException" in rows[0][1]
    assert world.submit("bd2", task["id"], "refused-1", outcome="approve").status_code == 409
    # claimed by someone else now: bd2 may read it, not submit it
    detail = world.http.get(f"/app/tasks/{task['id']}", headers=world.auth("bd2")).json()
    assert detail["editable"] is False
    # a step held by someone else is refused with "With <name>" (S3-34), not hidden
    assert world.submit("bd2", task["id"], outcome="approve").status_code == 409
    with op("pilot") as client:
        client.post(f"task/{task['id']}/unclaim")


def test_another_clients_task_is_404(world: World, mx1: dict) -> None:
    assert (
        world.http.get(f"/app/tasks/{world.qsr_task}", headers=world.auth("bd1")).status_code == 404
    )
    assert world.submit("bd1", world.qsr_task, values={}).status_code == 404


def test_two_flows_run_their_own_processes_and_filter(world: World, mx1: dict) -> None:
    audit = world.start("bd1", "audit", {"audit_store": "Koramangala"})
    assert audit.status_code == 201, audit.text
    assert audit.json()["code"] == "AU-001"
    second = world.start("bd1", "store_launch", START).json()
    assert second["code"] == "MX-0002"
    assert audit.json()["process_instance_id"] != second["process_instance_id"]
    with op("pilot") as client:
        definition = client.get(f"process-instance/{audit.json()['process_instance_id']}").json()
        key = client.get(f"process-definition/{definition['definitionId']}").json()["key"]
    assert key.endswith("__audit")

    audits = eventually(lambda: world.tasks("bd1", flow="audit"))
    assert [(t["form_key"], t["case_code"], t["stage"]) for t in audits] == [
        ("zm:audit_check", "AU-001", "audit_visit")
    ]
    assert all(t["flow"] == "store_launch" for t in world.tasks("bd1", flow="store_launch"))
    assert all(
        t["flow"] == "store_launch" for t in world.tasks("bd2", scope="team", flow="store_launch")
    )

    # per case: only that case's tasks, each with its code
    only = eventually(lambda: world.tasks("bd2", scope="team", case="MX-0002"))
    assert only and {t["case_code"] for t in only} == {"MX-0002"}
    assert "MX-0002" not in {
        t["case_code"] for t in world.tasks("bd2", scope="team", case="MX-0001")
    }
    assert world.tasks("bd1", case="NOPE-1") == []

    # who may start what, and the start form's own checks
    assert world.start("legal1", "audit", {"audit_store": "x"}).status_code == 403
    assert world.start("bd1", "nope", {}).status_code == 404
    bad = world.start("bd1", "audit", {})
    assert bad.status_code == 422
    assert bad.json()["errors"] == [{"path": "/audit_store", "message": "Required"}]
    assert vault_sql("pilot", "select count(*) from app.cases where flow_key = 'audit'") == [(1,)]


def test_no_answer_from_the_engine_keeps_it_pending_for_the_reconciler(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout around `complete`: Operaton may or may not have it. The user gets 503, the
    submission stays pending (a second one for the task is refused), and the reconciler settles
    both ways: from history when the completion landed, by retrying once when it didn't."""
    landed = world.start("bd1", "audit", {"audit_store": "Whitefield"}).json()["code"]
    lost = world.start("bd1", "audit", {"audit_store": "Hebbal"}).json()["code"]
    completions: list[str] = []
    real_complete = OperatonClient.complete

    async def timeout_after(self: OperatonClient, task_id: str, values: dict) -> None:
        completions.append(task_id)
        await real_complete(self, task_id, values)
        raise OperatonError("complete", None, None)

    async def timeout_before(self: OperatonClient, task_id: str, values: dict) -> None:
        raise OperatonError("complete", None, None)

    first = world.task("bd1", "zm:audit_check", landed)
    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", timeout_after)
        response = world.submit("bd1", first["id"], "lost-1", outcome="pass")
    assert response.status_code == 503, response.text
    second = world.task("bd1", "zm:audit_check", lost)
    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", timeout_before)
        assert world.submit("bd1", second["id"], "lost-2", outcome="fail").status_code == 503
    # a new key for a task whose submission is still being settled is refused
    again = world.submit("bd1", second["id"], "lost-3", outcome="fail")
    assert again.status_code == 409 and "being processed" in again.json()["detail"]

    status = "select status, attempts from app.submissions where idempotency_key = %s"
    assert vault_sql("pilot", status, "lost-1") == [("pending", 0)]
    assert vault_sql("pilot", status, "lost-2") == [("pending", 0)]

    counts = asyncio.run(reconcile_all(older_than=0))
    assert counts[world.slugs["pilot"]]["committed"] == 2
    assert vault_sql("pilot", status, "lost-1") == [("committed", 0)]  # from history
    assert vault_sql("pilot", status, "lost-2") == [("committed", 1)]  # retried once
    assert completions == [first["id"]]
    with op("pilot") as client:
        for task in (first, second):
            done = client.get("history/task", params={"taskId": task["id"]}).json()
            assert [d["deleteReason"] for d in done] == ["completed"]


async def _no_answer(self: OperatonClient, task_id: str, values: dict) -> None:
    raise OperatonError("complete", None, None)


def _hand_back(world: World, user: str, task_id: str) -> httpx.Response:
    return world.http.post(f"/app/tasks/{task_id}/unclaim", headers=world.auth(user))


def _notes(code: str) -> list[tuple]:
    return vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'audit_notes'",
        code,
    )


def test_a_hand_over_cancels_the_retry_and_keeps_its_answers_as_a_draft(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 506: the engine never took the submission. Once the step is handed on nothing sends it
    again; whoever has the step now finds its answers unsubmitted, without the decision."""
    code = world.start("bd1", "audit", {"audit_store": "Hoodi"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    values = {"audit_notes": "Damp wall", "audit_gst": 18}
    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", _no_answer)
        sent = world.submit("bd1", task["id"], "handed-1", outcome="fail", values=values)
    assert sent.status_code == 503, sent.text
    assert _hand_back(world, "bd1", task["id"]).status_code == 200

    status = "select status, attempts from app.submissions where idempotency_key = 'handed-1'"
    assert vault_sql("pilot", status) == [("failed", 0)]
    asyncio.run(reconcile_all(older_than=0))
    assert vault_sql("pilot", status) == [("failed", 0)] and _notes(code) == []
    with op("pilot") as client:
        assert client.get(f"task/{task['id']}").json()["assignee"] is None  # open, and nobody's

    url = f"/app/tasks/{task['id']}"
    assert world.http.post(f"{url}/claim", headers=world.auth("leaver")).status_code == 200
    kept = vault_sql(
        "pilot",
        "select values, updated_by, ended_at from app.step_drafts where operaton_task_id = %s",
        task["id"],
    )
    assert kept == [(values, world.users["bd1"], None)]  # no outcome, no computed cost
    shown = world.http.get(url, headers=world.auth("leaver")).json()["draft"]
    assert shown["visible"] and set(shown["fields"]) == set(values)
    ((when,),) = vault_sql(  # given when they were submitted, not when the step was handed on
        "pilot", "select created_at from app.submissions where idempotency_key = 'handed-1'"
    )
    assert {datetime.fromisoformat(f["at"]) for f in shown["fields"].values()} == {when}
    done = world.submit("leaver", task["id"], outcome="pass", values={"audit_notes": "Dry"})
    assert done.json()["status"] == "committed" and _notes(code) == [("Dry",)]


def test_a_completion_that_lands_after_the_hand_over_is_saved(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #623: the request that timed out reaches the engine once the step is somebody
    else's. The engine went on with its answers, so they are the case's."""
    code = world.start("bd1", "audit", {"audit_store": "Whitefield"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    late: list[tuple[str, dict]] = []

    async def queued(self: OperatonClient, task_id: str, values: dict) -> None:
        late.append((task_id, values))
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", queued)
        body = {"outcome": "pass", "values": {"audit_notes": "Fine"}}
        assert world.submit("bd1", task["id"], "after-1", **body).status_code == 503
    assert _hand_back(world, "bd1", task["id"]).status_code == 200
    status = "select status from app.submissions where idempotency_key = 'after-1'"
    asyncio.run(reconcile_all(older_than=0))
    assert vault_sql("pilot", status) == [("failed",)] and _notes(code) == []  # not yet

    async def lands() -> None:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            await ctx.operaton.complete(*late[0])

    asyncio.run(lands())
    asyncio.run(reconcile_all(older_than=0))
    assert vault_sql("pilot", status) == [("committed",)] and _notes(code) == [("Fine",)]
    drafts = "select ended_at is null from app.step_drafts where operaton_task_id = %s"
    assert vault_sql("pilot", drafts, task["id"]) == [(False,)]


def _handed_twice(
    world: World, monkeypatch: pytest.MonkeyPatch, store: str, *, second_sent: bool
) -> tuple[str, str, list[tuple[str, dict]], Callable[[], dict[str, str]]]:
    """A step submitted by bd1, handed on, submitted by `leaver` and handed on again; the engine
    answered neither, and heard of the second only if `second_sent`. Its case and id, what was sent
    in order, and how the two submissions stand."""
    code = world.start("bd1", "audit", {"audit_store": store}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)["id"]
    sent: list[tuple[str, dict]] = []

    async def queued(self: OperatonClient, task_id: str, values: dict) -> None:
        sent.append((task_id, values))
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", queued)
        for user, notes, outcome in (("bd1", "First", "pass"), ("leaver", "Second", "fail")):
            if user == "leaver":
                claimed = world.http.post(f"/app/tasks/{task}/claim", headers=world.auth(user))
                assert claimed.status_code == 200, claimed.text
            body = {"outcome": outcome, "values": {"audit_notes": notes}}
            assert world.submit(user, task, f"{store}-{user}", **body).status_code == 503
            assert _hand_back(world, user, task).status_code == 200
    if not second_sent:
        sent.pop()

    def standing() -> dict[str, str]:
        rows = vault_sql(
            "pilot",
            "select \"values\" ->> 'audit_notes', status from app.submissions"
            " where operaton_task_id = %s",
            task,
        )
        return dict(rows)

    assert standing() == {"First": "failed", "Second": "failed"}
    return code, task, sent, standing


def _land(world: World, sent: tuple[str, dict]) -> None:
    async def lands() -> None:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            await ctx.operaton.complete(*sent)

    asyncio.run(lands())


@pytest.mark.parametrize("second_sent", [False, True])
@pytest.mark.parametrize("lands", ["First", "Second"])
def test_the_submission_the_engine_took_is_the_one_saved(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch, lands: str, second_sent: bool
) -> None:
    """Greptile on #614: two submissions of one step were cancelled, and one reaches the engine
    after all. The task's history says it was completed; what was sent says by which."""
    if lands == "Second" and not second_sent:
        pytest.skip("it was never sent")
    store = f"{lands}{second_sent}"
    code, task, sent, standing = _handed_twice(world, monkeypatch, store, second_sent=second_sent)
    _land(world, sent[0 if lands == "First" else 1])
    asyncio.run(reconcile_all(older_than=0))
    other = "Second" if lands == "First" else "First"
    assert standing() == {lands: "committed", other: "failed"}
    assert _notes(code) == [(lands,)]


def test_a_live_submission_isnt_taken_for_the_earlier_one_that_landed(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above, the new holder's still waiting for the engine's answer."""
    code, task, sent, standing = _handed_twice(world, monkeypatch, "Live", second_sent=True)
    vault_sql(
        "pilot",
        "update app.submissions set status = 'pending', last_error = 'timeout'"
        " where operaton_task_id = %s and idempotency_key = 'Live-leaver'",
        task,
    )
    _land(world, sent[0])
    asyncio.run(reconcile_all(older_than=0))
    assert standing()["Second"] == "failed"
    asyncio.run(reconcile_all(older_than=0))
    assert standing() == {"First": "committed", "Second": "failed"}
    assert _notes(code) == [("First",)]


def test_a_late_completion_is_found_however_long_the_worker_was_down(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #614: it was cancelled a month ago. Looked at for as long as the step is open,
    and never again once it ended without it."""
    code, task, sent, standing = _handed_twice(world, monkeypatch, "Month", second_sent=False)
    vault_sql(
        "pilot",
        "update app.submissions set updated_at = now() - interval '30 days'"
        " where operaton_task_id = %s",
        task,
    )
    asyncio.run(reconcile_all(older_than=0))
    assert set(standing().values()) == {"failed"}
    _land(world, sent[0])
    asyncio.run(reconcile_all(older_than=0))
    assert standing() == {"First": "committed", "Second": "failed"}

    done = world.start("bd1", "audit", {"audit_store": "Done"}).json()["code"]
    step = world.task("bd1", "zm:audit_check", done)["id"]
    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", _no_answer)
        assert world.submit("bd1", step, "done-1", outcome="fail").status_code == 503
    assert _hand_back(world, "bd1", step).status_code == 200
    claimed = world.http.post(f"/app/tasks/{step}/claim", headers=world.auth("leaver"))
    assert claimed.status_code == 200
    assert world.submit("leaver", step, "done-2", outcome="pass").json()["status"] == "committed"

    asked: list[str] = []
    ended = handovers.ended

    async def counted(ctx: ClientContext, task_id: str) -> Any:
        asked.append(task_id)
        return await ended(ctx, task_id)

    with monkeypatch.context() as m:
        m.setattr(handovers, "ended", counted)
        asyncio.run(reconcile_all(older_than=0))
    assert not {task, step} & set(asked)


def test_a_late_submitter_never_cancels_the_new_holders_submission(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step is handed on and submitted by its new holder before the first submitter hears that
    theirs was cancelled."""
    code = world.start("bd1", "audit", {"audit_store": "Kengeri"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    send = tasks._send

    async def overtaken(*args: Any, **kw: Any) -> None:
        # as a hand-over does it, in its transaction; then the new holder's submission is recorded
        vault_sql(
            "pilot",
            "update app.submissions set status = 'failed' where idempotency_key = 'first-1'",
        )
        vault_sql(
            "pilot",
            "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
            " release_version, values, submitted_by, idempotency_key) select case_id, task_def_key,"
            " operaton_task_id, form_key, release_version, values, %s, 'second-1'"
            " from app.submissions where idempotency_key = 'first-1'",
            world.users["leaver"],
        )
        await send(*args, **kw)

    with monkeypatch.context() as m:
        m.setattr(tasks, "_send", overtaken)
        late = world.submit("bd1", task["id"], "first-1", outcome="pass")
    assert late.status_code == 409 and "saved as a draft" in late.json()["detail"]
    status = "select status from app.submissions where idempotency_key = 'second-1'"
    assert vault_sql("pilot", status) == [("pending",)]
    vault_sql("pilot", "delete from app.submissions where idempotency_key = 'second-1'")


def test_a_completion_that_lands_during_the_hand_over_stands(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its answer was lost; it reaches the engine just before the hand-over does. The hand-over is
    refused, the values are saved, and the step was completed once."""
    code = world.start("bd1", "audit", {"audit_store": "Varthur"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    late: list[tuple[str, dict]] = []

    async def queued(self: OperatonClient, task_id: str, values: dict) -> None:
        late.append((task_id, values))
        raise OperatonError("complete", None, None)

    complete, hand = OperatonClient.complete, OperatonClient.hand

    async def after_it(self: OperatonClient, task_id: str, user_id: str | None) -> None:
        await complete(self, *late[0])
        await hand(self, task_id, user_id)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", queued)
        body = {"outcome": "pass", "values": {"audit_notes": "Fine"}}
        assert world.submit("bd1", task["id"], "late-1", **body).status_code == 503
        m.setattr(OperatonClient, "hand", after_it)
        refused = _hand_back(world, "bd1", task["id"])
    assert refused.status_code == 409 and "already submitted" in refused.json()["detail"]
    asyncio.run(reconcile_all(older_than=0))
    status = "select status, attempts from app.submissions where idempotency_key = 'late-1'"
    assert vault_sql("pilot", status) == [("committed", 0)] and _notes(code) == [("Fine",)]
    assert world.submit("bd1", task["id"], "late-1", **body).json()["status"] == "committed"
    assert len(late) == 1  # neither the reconciler nor the same key again sent another


def test_a_hand_over_waits_for_a_submission_on_its_way(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One lock per case: the hand-over starts while the engine is completing the step, waits, and
    is refused as the step is done."""
    code = world.start("bd1", "audit", {"audit_store": "Begur"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    uid, complete, moving = world.users["bd1"], OperatonClient.complete, reassign.moving

    async def race() -> list[Any]:
        sending, waits = asyncio.Event(), asyncio.Event()

        async def slowly(self: OperatonClient, task_id: str, values: dict) -> None:
            sending.set()
            await asyncio.wait_for(waits.wait(), 20)
            await complete(self, task_id, values)

        def locks(ctx: ClientContext, case_id: uuid.UUID) -> Any:
            if sending.is_set():
                waits.set()
            return moving(ctx, case_id)

        monkeypatch.setattr(OperatonClient, "complete", slowly)
        monkeypatch.setattr(reassign, "moving", locks)
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            sent = asyncio.create_task(
                tasks.submit(
                    ctx,
                    uid,
                    task["id"],
                    {"audit_notes": "First"},
                    outcome="pass",
                    idempotency_key="on-its-way",
                )
            )
            await asyncio.wait_for(sending.wait(), 20)
            handed = asyncio.create_task(delegation.unclaim(ctx, uid, task["id"]))
            return await asyncio.gather(sent, handed, return_exceptions=True)

    sent, handed = asyncio.run(race())
    assert sent.status == "committed" and _notes(code) == [("First",)], sent
    assert isinstance(handed, Conflict) and "already submitted" in str(handed), handed


def test_a_submission_on_a_busy_case_is_taken_back_and_its_key_works_again(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 506: someone else's change of the case takes too long. Nothing of the submission stays,
    so the same key sends it again."""
    code = world.start("bd1", "audit", {"audit_store": "Begur"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)
    values = {"audit_notes": "Busy wall", "audit_gst": 18}
    ((case_id,),) = vault_sql("pilot", "select id from app.cases where code = %s", code)
    rows = "select status from app.submissions where idempotency_key = 'busy-1'"
    monkeypatch.setattr(reassign, "LOCK_WAIT", 0.2)
    vault = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with psycopg.connect(vault) as other:
        other.execute("select pg_advisory_lock(hashtext(%s))", (f"zm_reassign:{case_id}",))
        sent = world.submit("bd1", task["id"], "busy-1", outcome="pass", values=values)
    assert sent.status_code == 409 and "Try again in a moment" in sent.text
    assert vault_sql("pilot", rows) == [] and _notes(code) == []
    again = world.submit("bd1", task["id"], "busy-1", outcome="pass", values=values)
    assert again.json()["status"] == "committed" and _notes(code) == [("Busy wall",)]
    assert vault_sql("pilot", rows) == [("committed",)]


def test_the_same_key_at_the_same_moment_submits_once(world: World, mx1: dict) -> None:
    code = world.start("bd1", "audit", {"audit_store": "Jayanagar"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)

    async def both() -> list:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            return await asyncio.gather(
                *(
                    tasks.submit(
                        ctx,
                        world.users["bd1"],
                        task["id"],
                        {},
                        outcome="pass",
                        idempotency_key="same-moment",
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            )

    results = asyncio.run(both())
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert results[0].id == results[1].id
    assert vault_sql(
        "pilot",
        "select count(*), max(status) from app.submissions where operaton_task_id = %s",
        task["id"],
    ) == [(1, "committed")]


def test_a_refused_completion_gives_the_task_back_to_its_group(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = world.start("bd1", "audit", {"audit_store": "Malleshwaram"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)

    async def rejected(self: OperatonClient, task_id: str, values: dict) -> None:
        raise OperatonError("complete", 400, "BadUserRequestException")

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", rejected)
        response = world.submit("bd1", task["id"], "rejected-1", outcome="pass")
    assert response.status_code == 400
    status = "select status from app.submissions where idempotency_key = 'rejected-1'"
    assert vault_sql("pilot", status) == [("failed",)]
    with op("pilot") as client:
        assert client.get(f"task/{task['id']}").json()["assignee"] is None  # unclaimed again
    # and with a new key it goes through (a failed submission doesn't hold the task)
    assert world.submit("bd1", task["id"], outcome="pass").json()["status"] == "committed"


def test_a_step_the_engine_can_not_take_shows_to_the_admin_until_it_is_sent_again(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 756: a route of the release fails. The sender reads whose problem it is, the admin
    sees the step, only the owner's list has the engine's words, and sent again it is gone."""
    code = world.start("bd1", "audit", {"audit_store": "Indiranagar"}).json()["code"]
    task = world.task("bd1", "zm:audit_check", code)

    async def broken(self: OperatonClient, task_id: str, values: dict) -> None:
        e = OperatonError("complete", 500, "RestException")
        e.upstream_message = "No outgoing sequence flow of 'gw'"
        raise e

    def listed(owner: bool) -> list[tuple[str, str | None, str | None]]:
        async def go() -> list[attention.AttentionItem]:
            async with Stack() as stack:
                ctx = await stack.ctx(world.slugs["pilot"])
                return await attention.items(ctx, engine_messages=owner)

        return [(i.kind, i.step, i.message) for i in asyncio.run(go()) if i.case_code == code]

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", broken)
        response = world.submit("bd1", task["id"], "broken-1", outcome="pass")
    assert response.status_code == 502 and response.json()["detail"] == tasks.CANT_GO_ON
    ((kind, step, message),) = listed(owner=False)
    assert (kind, message) == ("refused", attention.REFUSED) and step
    assert listed(owner=True) == [("refused", step, "No outgoing sequence flow of 'gw'")]
    # sent again, and that one failed for another reason: the step is stuck as it was
    vault_sql(
        "pilot",
        "insert into app.submissions (case_id, operaton_task_id, task_def_key, form_key,"
        " release_version, values, submitted_by, idempotency_key, status, last_error)"
        " select case_id, operaton_task_id, task_def_key, form_key, release_version, values,"
        " submitted_by, 'broken-2', 'failed', 'the task is still open after a retried completion'"
        " from app.submissions where idempotency_key = 'broken-1'",
    )
    assert [i[0] for i in listed(owner=False)] == ["refused"]
    assert world.submit("bd1", task["id"], outcome="pass").json()["status"] == "committed"
    assert listed(owner=False) == []


def _start_keyed(world: World, user: str, flow: str, values: dict, key: str) -> httpx.Response:
    body = {"flow": flow, "values": values}
    headers = {**world.auth(user), "Idempotency-Key": key}
    return world.http.post("/app/cases", json=body, headers=headers)


def _instances(code: str) -> list[dict]:
    with op("pilot") as client:
        # a stage's call activity carries the business key too: count the case's root only
        params = {"businessKey": code, "rootProcessInstances": "true"}
        return client.get("process-instance", params=params).json()


def test_idempotency_a_lost_201_retried_lands_on_the_one_case(world: World, mx1: dict) -> None:
    """#184: the browser never saw the 201 and sends the same form again with the same key: the
    first case comes back (200), no second case or process instance starts, and another key is a
    new case. The same key from another user is theirs alone."""
    values = {"audit_store": "Basavanagudi"}
    first = _start_keyed(world, "bd1", "audit", values, "open-form-1")
    assert first.status_code == 201, first.text
    again = _start_keyed(world, "bd1", "audit", values, "open-form-1")
    assert again.status_code == 200, again.text
    assert again.json() == first.json()
    code = first.json()["code"]
    keyed = "select count(*) from app.cases where start_key = %s"
    assert vault_sql("pilot", keyed, "open-form-1") == [(1,)]
    assert len(_instances(code)) == 1
    other = _start_keyed(world, "bd2", "audit", values, "open-form-1")
    assert other.status_code == 201 and other.json()["code"] != code
    other_flow = _start_keyed(world, "bd1", "store_launch", START, "open-form-1")
    assert other_flow.status_code == 409
    assert world.start("bd1", "audit", values).json()["code"] not in {code, other.json()["code"]}


def test_idempotency_two_starts_with_one_key_at_once_make_one_case(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The backstop under the per-key lock: both requests pass the first look and start a
    process instance; the unique key lets one case in, and the other deletes its instance and
    answers with that case. Called below the lock (`_start_case`), with the first two looks
    forced to find nothing, so the race really happens whatever the timing."""
    values = {"audit_store": "Koramangala"}
    real_look = tasks._started_with
    looks = {"n": 0}

    async def late_look(*args: Any) -> Any:
        looks["n"] += 1
        return None if looks["n"] <= 2 else await real_look(*args)

    deleted: list[str] = []
    real_delete = OperatonClient.delete_process_instance

    async def delete(self: OperatonClient, instance_id: str) -> None:
        deleted.append(instance_id)
        await real_delete(self, instance_id)

    monkeypatch.setattr(tasks, "_started_with", late_look)
    monkeypatch.setattr(OperatonClient, "delete_process_instance", delete)

    async def both() -> list:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])

            async def start() -> Any:
                async with locks.holding(ctx) as held:
                    within, who = handovers.on(ctx, held), world.users["bd1"]
                    return await tasks._start_case(
                        within, held, who, "audit", values, "double-click"
                    )

            return await asyncio.gather(start(), start(), return_exceptions=True)

    before = _running()
    results = asyncio.run(both())
    assert not [r for r in results if isinstance(r, BaseException)], results
    (a, a_started), (b, b_started) = results
    assert a.id == b.id and {a_started, b_started} == {True, False}
    key = "double-click"
    assert vault_sql("pilot", "select count(*) from app.cases where start_key = %s", key) == [(1,)]
    assert len(_instances(a.code)) == 1
    assert _running() == before + 1  # the loser's instance, under its skipped code, is gone
    assert len(deleted) == 1 and deleted[0] != a.process_instance_id  # the compensation ran


def test_idempotency_a_retry_sent_while_the_first_still_runs_waits_for_it(
    world: World, mx1: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server slower than the browser's 30 s wait: the retry arrives while the first request is
    still starting the case. It waits on the key's lock and gets that case; no second process
    instance ever starts (not even briefly), so nothing has to be cleaned up."""
    values = {"audit_store": "Jayanagar"}
    started: list[str] = []
    real_start = OperatonClient.start

    async def slow_start(self: OperatonClient, *args: Any, **kwargs: Any) -> Any:
        found = await real_start(self, *args, **kwargs)
        started.append(found["id"])
        await asyncio.sleep(0.5)  # the first request is still running when the retry lands
        return found

    monkeypatch.setattr(OperatonClient, "start", slow_start)

    async def both() -> list:
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            first = asyncio.create_task(
                tasks.start_case(ctx, world.users["bd1"], "audit", values, "slow-server")
            )
            await asyncio.sleep(0.1)
            retry = tasks.start_case(ctx, world.users["bd1"], "audit", values, "slow-server")
            return await asyncio.gather(first, retry)

    (a, a_started), (b, b_started) = asyncio.run(both())
    assert a.id == b.id and (a_started, b_started) == (True, False)
    assert len(started) == 1  # one process instance, ever


def test_idempotency_the_same_key_with_other_values_is_refused(world: World, mx1: dict) -> None:
    """A key reused for a different form (other values) is a new request, not a retry: 409, never
    the first case passed off as this one."""
    first = _start_keyed(world, "bd1", "audit", {"audit_store": "Hebbal"}, "reused-key")
    assert first.status_code == 201, first.text
    other = _start_keyed(world, "bd1", "audit", {"audit_store": "Yelahanka"}, "reused-key")
    assert other.status_code == 409, other.text
    assert first.json()["code"] in other.json()["detail"]


def _running() -> int:
    with op("pilot") as client:
        return client.get("process-instance/count", params={"rootProcessInstances": "true"}).json()[
            "count"
        ]


def test_line_items_seed_the_next_form_and_the_api_computes_the_formula(world: World) -> None:
    """#53: the audit's check starts from the budget the start form recorded (`prefill`), and
    its computed cost is the API's, whatever the browser sent."""
    budget = [{"label": "Signage", "amount": 1000}, {"label": "Paint", "amount": 500}]
    started = world.start("bd1", "audit", {"audit_store": "Hebbal", "audit_budget": budget})
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    check = world.task("bd1", "zm:audit_check", code)
    detail = world.http.get(f"/app/tasks/{check['id']}", headers=world.auth("bd1")).json()
    assert detail["prefill"] == {"audit_items": budget}
    cost = detail["form"]["schema"]["properties"]["audit_cost"]
    assert (cost["readOnly"], cost["x-zm-formula"]) == (
        True,
        "sum(audit_items) * (1 + audit_gst / 100)",
    )

    values = {"audit_items": budget[:1], "audit_gst": 18, "audit_cost": 1}  # 1: not the API's
    done = world.submit("bd1", check["id"], values=values, outcome="pass")
    assert done.status_code == 200, done.text
    stored = vault_sql(
        "pilot",
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'audit_cost'",
        code,
    )
    assert stored == [(1180.0,)]


def test_an_approval_chain_with_send_back_choices_and_reject_reasons(world: World) -> None:
    """#52 end to end: Legal L2 approves and the chain reads approved, pending; Management sends
    back to the draft (a choice) with a comment; the next round starts pending; a rejection
    needs a reason and rejects the case, and the history names the target and the reason."""
    started = world.start("legal1", "permit", {"permit_site": "Indiranagar"})
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    world.do("legal1", "permit_draft", code)
    world.do("legal1", "permit_file", code)
    l2 = world.task("legal2", "zm:permit_file__appr_legal_L2", code)
    detail = world.http.get(f"/app/tasks/{l2['id']}", headers=world.auth("legal2")).json()
    approval = detail["approval"]
    assert [x["status"] for x in approval["chain"]] == ["pending", "pending"]
    assert [x["task_id"] for x in approval["send_back_targets"]] == ["permit_file", "permit_draft"]
    assert [r["id"] for r in approval["reasons"]] == ["title", "zoning"]
    outcome = detail["form"]["schema"]["properties"]["permit_file__appr_legal_L2_outcome"]
    assert "send_back__permit_draft" in [o["id"] for o in outcome["x-zm-options"]]

    # an approval takes no reason
    refused = world.submit("legal2", l2["id"], outcome="approve", reason="title")
    assert refused.status_code == 422 and refused.json()["errors"][0]["path"] == "/reason"
    world.do("legal2", "permit_file__appr_legal_L2", code, outcome="approve")
    mgmt = world.task("management1", "zm:permit_file__appr_management_L1", code)
    chain = world.http.get(f"/app/tasks/{mgmt['id']}", headers=world.auth("management1")).json()
    links = chain["approval"]["chain"]
    assert [(x["level"], x["status"]) for x in links] == [(2, "approved"), (1, "pending")]
    assert links[0]["by_name"] == "Legal2"

    world.do(
        "management1",
        "permit_file__appr_management_L1",
        code,
        outcome="send_back__permit_draft",
        comment="Wrong survey number",
    )
    assert world.task("legal1", "zm:permit_draft", code)  # back at the draft
    history = world.http.get(f"/app/cases/{code}", headers=world.auth("legal2")).json()["history"]
    back = next(h for h in history if h["outcome"] == "send_back__permit_draft")
    assert back["outcome_label"] == "Send back to Draft the permit"
    assert back["comment"] == "Wrong survey number"

    world.do("legal1", "permit_draft", code)
    world.do("legal1", "permit_file", code)
    l2 = world.task("legal2", "zm:permit_file__appr_legal_L2", code)
    again = world.http.get(f"/app/tasks/{l2['id']}", headers=world.auth("legal2")).json()
    assert [x["status"] for x in again["approval"]["chain"]] == ["pending", "pending"]  # new round

    no_reason = world.submit("legal2", l2["id"], outcome="reject", comment="Title is disputed")
    assert no_reason.status_code == 422, no_reason.text
    assert no_reason.json()["errors"] == [{"path": "/reason", "message": "Pick a reason"}]
    world.do(
        "legal2",
        "permit_file__appr_legal_L2",
        code,
        outcome="reject",
        comment="Title is disputed",
        reason="title",
    )
    case = world.http.get(f"/app/cases/{code}", headers=world.auth("legal2")).json()
    assert case["status"] == "rejected"
    [event] = [e for e in case["events"] if e["kind"] == "rejected"]
    assert (event["label"], event["reason"]) == ("Title not clear", "Title is disputed")
    rejected = next(h for h in case["history"] if h["outcome"] == "reject")
    assert (rejected["reason"], rejected["reason_label"]) == ("title", "Title not clear")


def test_whoever_filed_a_step_may_read_but_not_claim_or_submit_its_approval(world: World) -> None:
    """#217: the filer is in the approving group (Legal L2), so they see the approval step, but
    it is read-only to them with the separation-of-duties message, claiming it is a 403 and so is
    submitting it; it stays free for the other Legal L2, who approves it."""
    started = world.start("legal2", "sod", {"permit_site": "Koramangala"})
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    world.do("legal2", "sod_file", code)
    step = world.task("legal2b", "zm:sod_file__appr_legal_L2", code)
    mine = world.auth("legal2")
    detail = world.http.get(f"/app/tasks/{step['id']}", headers=mine)
    assert detail.status_code == 200, detail.text
    assert detail.json()["editable"] is False
    assert "someone else must approve" in detail.json()["read_only_reason"]

    claim = world.http.post(f"/app/tasks/{step['id']}/claim", headers=mine)
    assert claim.status_code == 403, claim.text
    assert "someone else must approve" in claim.text
    sent = world.submit("legal2", step["id"], outcome="approve")
    assert sent.status_code == 403, sent.text
    assert "someone else must approve" in sent.text
    # nothing was taken: the step is still unassigned and the other Legal L2 approves it
    free = world.http.get(f"/app/tasks/{step['id']}", headers=world.auth("legal2b")).json()
    assert free["editable"] is True and free["read_only_reason"] is None
    assert free["task"]["assignee"] is None
    world.do("legal2b", "sod_file__appr_legal_L2", code, outcome="approve")
    status = eventually(
        lambda: world.http.get(f"/app/cases/{code}", headers=mine).json()["status"],
        lambda found: found == "completed",
    )
    assert status == "completed"


def test_a_case_starts_with_its_flows_routing_variables_null(world: World, mx1: dict) -> None:
    with op("pilot") as client:
        found = client.get(
            "variable-instance",
            params={"processInstanceIdIn": mx1["process_instance_id"], "variableName": "lic_fssai"},
        ).json()
    assert [(v["name"], v["value"]) for v in found] == [("lic_fssai", None)]


def test_the_start_form_in_app_ui_starts_a_case_for_starters_only(world: World, mx1: dict) -> None:
    """#170: BD L1 gets the store launch start form in `GET /app/ui`, and its four fields start a
    case that lists under Sites with its first task in BD L2's inbox. Legal L1 gets no form, and a
    direct start is still 403."""

    def flow(user: str) -> dict[str, Any]:
        response = world.http.get("/app/ui", headers=world.auth(user))
        assert response.status_code == 200, response.text
        return next(f for f in response.json()["flows"] if f["key"] == "store_launch")

    form = flow("bd1")["start_form"]
    # the release's forms are JSONB, which keeps no key order: the layout carries the form order
    assert [c["field"] for s in form["layout"] for row in s["rows"] for c in row] == list(START)
    assert set(form["schema"]["properties"]) == set(START)
    assert form["schema"]["required"] == list(START)
    assert flow("legal1")["start_form"] is None
    assert world.start("legal1", "store_launch", START).status_code == 403

    values = {k: START[k] for k in form["schema"]["properties"]}
    started = world.start("bd1", "store_launch", values)
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    sites = world.http.get("/app/cases", params={"flow": "store_launch"}, headers=world.auth("bd1"))
    assert code in [c["code"] for c in sites.json()]
    assert [t["form_key"] for t in eventually(lambda: world.tasks("bd2", case=code))] == [
        "zm:bd_review_draft"
    ]


# --- user fields (#171): who can be picked, and names instead of ids -------------------------


@cache
def demo_driver() -> ModuleType:
    """platform/scripts/demo_s1.py, loaded from its path (scripts/ isn't a package)."""
    spec = importlib.util.spec_from_file_location("demo_s1", DEMO)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def act(world: World, user: str, key: str, code: str) -> None:
    """`user` submits the case's `key` step: filled the way the demo driver fills forms, each
    `user` field set to its PICKS person from the API's list, the first outcome taken."""
    task_id = world.task(user, f"zm:{key}", code)["id"]
    detail = world.http.get(f"/app/tasks/{task_id}", headers=world.auth(user)).json()
    schema = detail["form"]["schema"]
    body: dict[str, Any] = {"values": demo_driver().fill(schema)}
    for field, prop in schema["properties"].items():
        if prop.get("x-zm-type") == "user":
            listed = world.people(user, field, task_id=task_id)
            assert listed.status_code == 200, listed.text
            picked = str(world.users[PICKS[field]])
            assert picked in [p["id"] for p in listed.json()["people"]], (field, listed.json())
            body["values"][field] = picked
        elif prop.get("x-zm-type") == "outcome":
            body["outcome"] = prop["x-zm-options"][0]["id"]  # forward, in every Matrix step
    response = world.submit(user, task_id, **body)
    assert response.status_code == 200, (key, response.text)


def drive(world: World, code: str, until: str) -> None:
    """Submits the case's open steps one at a time, each by the seeded user who does it (the
    initiator bd1, the one picked, or `<department><level>`), until the next one is in stage
    `until`."""
    doc = workflow()
    who = {}
    for t in tasks._flow_tasks(doc["flows"][0]):
        p = t["performer"]
        if p.get("initiator"):
            who[t["id"]] = "bd1"
        elif "from_field" in p:
            who[t["id"]] = PICKS[p["from_field"]]
        else:
            who[t["id"]] = f"{p['department']}{p['level']}"

    def open_steps() -> list[dict[str, Any]]:
        with op("pilot") as client:
            return client.post(
                "task",
                json={
                    "processInstanceBusinessKey": code,
                    "sorting": [{"sortBy": "created", "sortOrder": "asc"}],
                },
            ).json()

    for _ in range(60):
        found = eventually(open_steps)  # the next stage starts as a job (#261)
        assert found, f"{code} has no open step"
        key = found[0]["taskDefinitionKey"]
        if tasks.stage_of(doc, key)["key"] == until:
            return
        act(world, who[key], key, code)
    raise AssertionError(f"{code} didn't reach {until}")


@pytest.fixture(scope="module")
def design3_left(world: World) -> None:
    sql = "update app.users set status = 'deactivated' where id = %s"
    vault_sql("pilot", sql, world.users["design3"])


def listed(world: World, user: str, field: str, task_id: str) -> tuple[str, list[dict[str, str]]]:
    """The department `field`'s picker names for `user` on the task, and the people it offers,
    only the seeded ones (the vault may hold others)."""
    found = world.people(user, field, task_id=task_id)
    assert found.status_code == 200, found.text
    ours = {str(i) for i in world.users.values()}
    return found.json()["department"], [p for p in found.json()["people"] if p["id"] in ours]


def seeded(world: World, *users: str) -> list[dict[str, str]]:
    """How the picker lists these seeded users."""
    return [
        {"id": str(world.users[u]), "name": NAMES.get(u, u.title()), "email": f"{u}@tasks.test"}
        for u in users
    ]


def test_a_matrix_case_through_design_pe_and_project_with_people_picked(
    world: World, design3_left: None
) -> None:
    """One case of its own: who design_allocate's picker lists, refuses and answers; what Asha
    gets once picked and how a later step names her; then Design, PE and Project to the end, a
    real person picked for each field."""
    started = world.start("bd1", "store_launch", START)
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    drive(world, code, until="design")
    task = world.task("design2", "zm:design_allocate", code)

    # exactly the active design members, by name (design3 has left)
    found = world.people("design2", "design_exec", task_id=task["id"])
    assert found.status_code == 200, found.text
    design = vault_sql(
        "pilot",
        "select u.id from app.users u join app.memberships m on m.user_id = u.id"
        " where m.department = 'design' and u.status = 'active'",
    )
    assert {p["id"] for p in found.json()["people"]} == {str(r[0]) for r in design}
    assert listed(world, "design2", "design_exec", task["id"]) == (
        "Design",
        seeded(world, "design1", "design2"),  # Asha Rao, Design2: by name, with their emails
    )

    # someone from another department, or who has left, is refused
    for outsider in ("legal1", "design3"):
        values = {"design_exec": str(world.users[outsider])}
        response = world.submit("design2", task["id"], values=values)
        assert response.status_code == 422, response.text
        assert response.json()["errors"] == [
            {"path": "/design_exec", "message": "Pick someone from the list"}
        ]

    # nobody to pick for anyone who can't submit the step, nor for another field or task
    for user in ("bd1", "design1"):  # another department; an L2 step for design L1
        assert world.people(user, "design_exec", task_id=task["id"]).status_code == 404
    assert world.people("design2", "store_model", task_id=task["id"]).status_code == 404
    assert world.people("design2", "design_exec", task_id=world.qsr_task).status_code == 404
    assert world.people("bd1", "design_exec", flow="store_launch").status_code == 404  # not on it

    # Asha, picked, gets the recce; the review shows her by name
    asha = str(world.users["design1"])
    assert world.submit("design2", task["id"], values={"design_exec": asha}).status_code == 200
    assert [t["form_key"] for t in world.tasks("design1", case=code)] == ["zm:design_recce"]
    assert "zm:design_recce" not in [t["form_key"] for t in world.tasks("design2", case=code)]
    act(world, "design1", "design_recce", code)
    review = world.task("design2", "zm:design_recce_review", code)
    detail = world.http.get(f"/app/tasks/{review['id']}", headers=world.auth("design2")).json()
    assert detail["show"]["design_exec"] == {"id": asha, "name": "Asha Rao"}

    # project_exec lists Project only, though its fc_actuals sits in the management stage
    drive(world, code, until="project")
    allocate = world.task("project2", "zm:prj_allocate", code)
    assert listed(world, "project2", "project_exec", allocate["id"]) == (
        "Projects",
        seeded(world, "project1", "project2"),
    )

    drive(world, code, until="nso")
    case = world.http.get(f"/app/cases/{code}", headers=world.auth("bd1")).json()
    stages = {s["key"]: s["state"] for s in case["stages"]}
    assert [stages[k] for k in ("design", "pe_budget", "project")] == ["done"] * 3
    assert stages["nso"] == "open"
    submitted = dict(
        vault_sql(
            "pilot",
            "select s.task_def_key, s.submitted_by from app.submissions s"
            " join app.cases c on c.id = s.case_id where c.code = %s and s.status = 'committed'",
            code,
        )
    )
    for step, field in (
        ("design_boq", "design_exec"),
        ("pe_fill", "pe_exec"),
        ("prj_accept", "project_exec"),
        ("prj_complete", "project_exec"),
    ):
        assert submitted[step] == world.users[PICKS[field]], step


def test_reassign_a_picked_step_to_another_designer(world: World, design3_left: None) -> None:
    """#186: Asha (design1) is picked for design_exec; Design L2 hands her recce to Design2. It
    leaves her inbox and enters theirs, the case's activity says who did it, and, asked for with
    `later_steps` (issue 499), the next step design_exec assigns (design_2d) follows. Asha
    herself, another department, someone the field can't pick and a step not assigned from a
    field are refused."""
    code = world.start("bd1", "store_launch", START).json()["code"]
    drive(world, code, until="design")
    act(world, "design2", "design_allocate", code)  # picks Asha (PICKS)
    recce = world.task("design1", "zm:design_recce", code)
    path = f"/app/tasks/{recce['id']}/assignee"

    def move(user: str, to: str) -> httpx.Response:
        body = {"user_id": str(world.users[to]), "reason": "wrong person", "later_steps": True}
        return world.http.post(path, json=body, headers=world.auth(user))

    # who may: the stage's level 2 only; the list is the field's own
    assert move("design1", "design2").status_code == 403  # Asha can't hand off her own step
    assert world.http.get(f"{path}/candidates", headers=world.auth("bd2")).status_code == 404
    found = world.http.get(f"{path}/candidates", headers=world.auth("design2"))
    assert found.status_code == 200, found.text
    ours = {str(world.users[u]) for u in ("design1", "design2")}
    assert ours <= {p["id"] for p in found.json()["people"]}
    assert str(world.users["design3"]) not in {p["id"] for p in found.json()["people"]}
    for outsider in ("legal1", "design3"):  # another department; left
        refused = move("design2", outsider)
        assert refused.status_code == 422, refused.text
        assert refused.json()["errors"][0]["path"] == "/user_id"

    detail = world.http.get(f"/app/cases/{code}", headers=world.auth("design2")).json()
    assert [t["can_reassign"] for t in detail["tasks"] if t["id"] == recce["id"]] == [True]
    moved = move("design2", "design2")
    assert moved.status_code == 200, moved.text
    assert moved.json()["assignee_name"] == "Design2"
    assert "zm:design_recce" not in [t["form_key"] for t in world.tasks("design1", case=code)]
    assert "zm:design_recce" in [t["form_key"] for t in world.tasks("design2", case=code)]

    detail = world.http.get(f"/app/cases/{code}", headers=world.auth("bd1")).json()
    (event,) = [e for e in detail["events"] if e["kind"] == "reassigned"]
    assert (event["task"], event["by_name"], event["from_name"], event["to_name"]) == (
        "design_recce",
        "Design2",
        "Asha Rao",
        "Design2",
    )
    assert all(not t["can_reassign"] for t in detail["tasks"])  # bd1 isn't Design's L2

    # the field now names Design2, so the next step it assigns goes to them, not Asha
    act(world, "design2", "design_recce", code)
    review = world.task("design2", "zm:design_recce_review", code)
    group_step = f"/app/tasks/{review['id']}/assignee"
    body = {"user_id": str(world.users["design1"]), "reason": "wrong person"}
    # a level-2 step: its department's level 2 is not above it (#232's default policy)
    assert world.http.post(group_step, json=body, headers=world.auth("design2")).status_code == 403
    act(world, "design2", "design_recce_review", code)
    assert "zm:design_2d" in [t["form_key"] for t in world.tasks("design2", case=code)]
    assert "zm:design_2d" not in [t["form_key"] for t in world.tasks("design1", case=code)]


def test_a_reassignment_cut_short_by_the_engine_is_finished_by_trying_again(
    world: World, design3_left: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The engine fails on the hand-over (the first call): nothing is recorded, and the same
    request again finishes it. Then every running instance of the case, the root (which passes
    the field to later stages) and the design stage, names the new person."""
    code = world.start("bd1", "store_launch", START).json()["code"]
    drive(world, code, until="design")
    act(world, "design2", "design_allocate", code)  # Asha
    recce = world.task("design1", "zm:design_recce", code)
    path = f"/app/tasks/{recce['id']}/assignee"
    body = {"user_id": str(world.users["design2"]), "reason": "wrong person", "later_steps": True}

    async def down(self: OperatonClient, task_id: str, user_id: str) -> None:
        raise OperatonError("set_assignee", 503, "unavailable")

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "set_assignee", down)
        failed = world.http.post(path, json=body, headers=world.auth("design2"))
    assert failed.status_code >= 500, failed.text
    moves = "select count(*) from app.task_reassignments r join app.cases c on c.id = r.case_id"
    assert vault_sql("pilot", moves + " where c.code = %s", code) == [(0,)]
    assert "zm:design_recce" in [t["form_key"] for t in world.tasks("design1", case=code)]

    again = world.http.post(path, json=body, headers=world.auth("design2"))
    assert again.status_code == 200, again.text
    assert vault_sql("pilot", moves + " where c.code = %s", code) == [(1,)]
    assert "zm:design_recce" in [t["form_key"] for t in world.tasks("design2", case=code)]
    # once more is a no-op: no second history row
    assert world.http.post(path, json=body, headers=world.auth("design2")).status_code == 200
    assert vault_sql("pilot", moves + " where c.code = %s", code) == [(1,)]
    with op("pilot") as client:
        running = client.post("process-instance", json={"businessKey": code}).json()
        assert len(running) >= 2  # the root and the design stage
        for instance in running:
            found = client.get(f"process-instance/{instance['id']}/variables/design_exec").json()
            assert found["value"] == str(world.users["design2"]), instance["definitionId"]


def test_a_reassignment_that_fails_after_the_step_moved_puts_the_engine_back(
    world: World, design3_left: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step moves, then setting the field fails (a submit racing it ends a stage): the step
    goes back to Asha and every instance's copy of the field is as it was (the root's is still
    null until the design stage ends), so engine and rows agree and nothing is recorded."""
    code = world.start("bd1", "store_launch", START).json()["code"]
    drive(world, code, until="design")
    act(world, "design2", "design_allocate", code)  # Asha
    recce = world.task("design1", "zm:design_recce", code)
    body = {"user_id": str(world.users["design2"]), "reason": "wrong person", "later_steps": True}

    def fields() -> dict[str, Any]:
        with op("pilot") as client:
            found = client.post("process-instance", json={"businessKey": code}).json()
            return {
                i["id"]: client.get(f"process-instance/{i['id']}/variables/design_exec").json()[
                    "value"
                ]
                for i in found
            }

    before = fields()
    assert str(world.users["design1"]) in before.values()  # the design stage names Asha

    async def gone(self: OperatonClient, instance_id: str, values: Any) -> None:
        if values.get("design_exec") == body["user_id"]:  # the undo, which writes Asha, goes on
            raise OperatonError("set_variables", 404, "instance ended")
        await real(self, instance_id, values)

    real = OperatonClient.set_variables
    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "set_variables", gone)
        failed = world.http.post(
            f"/app/tasks/{recce['id']}/assignee", json=body, headers=world.auth("design2")
        )
    assert failed.status_code >= 400, failed.text
    assert "zm:design_recce" in [t["form_key"] for t in world.tasks("design1", case=code)]
    moves = "select count(*) from app.task_reassignments r join app.cases c on c.id = r.case_id"
    assert vault_sql("pilot", moves + " where c.code = %s", code) == [(0,)]
    assert fields() == before


def test_a_start_form_picker_and_names_in_the_cases_api(world: World, design3_left: None) -> None:
    """The audit flow's start form has `audit_owner`, which assigns no step: anyone active."""
    listed = world.people("bd1", "audit_owner", flow="audit")
    assert listed.status_code == 200, listed.text
    assert listed.json()["department"] is None
    names = [p["name"] for p in listed.json()["people"]]
    assert "Asha Rao" in names and "Leaver" in names and "Design3" not in names
    assert world.people("legal1", "audit_owner", flow="audit").status_code == 404  # no starter
    assert world.people("bd1", "audit_store", flow="audit").status_code == 404  # not a user field

    left = {"audit_store": "Hennur", "audit_owner": str(world.users["design3"])}
    bad = world.start("bd1", "audit", left)
    assert bad.status_code == 422, bad.text
    assert bad.json()["errors"] == [
        {"path": "/audit_owner", "message": "Pick someone from the list"}
    ]
    leaver = str(world.users["leaver"])
    started = world.start("bd1", "audit", {"audit_store": "Hennur", "audit_owner": leaver})
    assert started.status_code == 201, started.text
    code = started.json()["code"]

    def owner() -> list[Any]:
        case = world.http.get(f"/app/cases/{code}", headers=world.auth("bd1")).json()
        cases = world.http.get("/app/cases", params={"flow": "audit"}, headers=world.auth("bd1"))
        row = next(c for c in cases.json() if c["code"] == code)
        cell = next(f for s in case["sections"] for f in s["fields"] if f["key"] == "audit_owner")
        return [cell["value"], case["fields"]["audit_owner"], row["fields"]["audit_owner"]]

    assert owner() == [{"id": leaver, "name": "Leaver"}] * 3
    vault_sql("pilot", "delete from app.users where id = %s", world.users["leaver"])
    assert owner() == [{"id": leaver, "name": "Unknown person"}] * 3


def _row(list_key: str, values: dict[str, Any], active: bool = True) -> str:
    label = " ".join(str(v) for v in values.values())
    return vault_sql(
        "pilot",
        'insert into app.list_rows (list_key, "values", label, active)'
        " values (%s, %s::jsonb, %s, %s) returning id::text",
        list_key,
        json.dumps(values),
        label,
        active,
    )[0][0]


def test_lookups_pick_a_list_row_or_a_case_and_copy_its_values(world: World, mx1: dict) -> None:
    """S3-56: the picker answers the `show` columns only, a deactivated row isn't offered, the
    fills are copied at start as a snapshot, and "Current values" shows the row as it is now."""
    ops = _row("cost_centres", {"name": "CC-104 Bengaluru Ops", "owner": "Priya"})
    old = _row("cost_centres", {"name": "CC-090 Closed", "owner": "Ravi"}, active=False)
    _row("cities", {"name": "Mysuru"})
    get = lambda path, **q: world.http.get(path, params=q, headers=world.auth("bd1"))  # noqa: E731

    picks = get("/app/lookups/start:audit/audit_cc").json()
    assert picks == {
        "items": [
            {
                "id": ops,
                "label": "CC-104 Bengaluru Ops",
                "columns": {"name": "CC-104 Bengaluru Ops"},
            }
        ],
        "next_cursor": None,
    }
    assert get("/app/lookups/start:audit/audit_cc", q="closed").json()["items"] == []
    # S3-56 review: `q` matches the shown columns only, never the owner the lookup doesn't show
    assert get("/app/lookups/start:audit/audit_cc", q="priya").json()["items"] == []
    assert [i["label"] for i in get("/app/lookups/start:audit/audit_city").json()["items"]] == [
        "Mysuru"
    ]
    sites = get("/app/lookups/start:audit/audit_site", q=mx1["code"]).json()["items"]
    assert [(s["id"], set(s["columns"])) for s in sites] == [(mx1["code"], {"site_name", "code"})]
    assert get("/app/lookups/start:audit/audit_store").status_code == 404  # picks from nothing
    assert get("/app/lookups/start:nope/audit_cc").status_code == 404

    values = {
        "audit_store": "typed over",
        "audit_cc": {"id": ops, "label": "forged"},
        "audit_site": {"id": mx1["code"]},
        "audit_city": "Mysuru",
    }
    started = world.start("bd1", "audit", values)
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    stored = dict(
        vault_sql(
            "pilot",
            "select v.field, v.value from app.case_values v join app.cases c on c.id = v.case_id"
            " where c.code = %s",
            code,
        )
    )
    assert stored["audit_cc"] == {
        "source": "list:cost_centres",
        "id": ops,
        "label": "CC-104 Bengaluru Ops",
    }
    assert stored["audit_cc_owner"] == "Priya"
    assert stored["audit_store"] == START["site_name"]  # the site's name, not what was typed
    assert stored["audit_site"]["label"] == START["site_name"] and stored["audit_city"] == "Mysuru"

    for wrong in (
        {"audit_cc": {"id": old}},
        {"audit_city": "Atlantis"},
        {"audit_site": {"id": "MX-9999"}},
    ):
        bad = world.start("bd1", "audit", {"audit_store": "x", **wrong})
        assert bad.status_code == 422, wrong
        assert [e["path"] for e in bad.json()["errors"]] == [f"/{next(iter(wrong))}"]

    # the row changes: the case keeps its snapshot, "Current values" shows the new name
    vault_sql(
        "pilot",
        'update app.list_rows set "values" = %s::jsonb where id = %s',
        json.dumps({"name": "CC-104 Mysuru Ops", "owner": "Anu"}),
        ops,
    )
    now = get(f"/app/lookups/audit_cc/current/{ops}", case=code).json()
    assert now == {"columns": {"name": "CC-104 Mysuru Ops"}, "may_open": False}
    site = get(f"/app/lookups/audit_site/current/{mx1['code']}", case=code).json()
    assert site["may_open"] is True and site["columns"]["code"] == mx1["code"]
    # S3-56 review: only a pick the named case holds; no guessing of other records or cases
    assert get("/app/lookups/audit_cc/current/nope", case=code).status_code == 404
    assert get(f"/app/lookups/audit_cc/current/{old}", case=code).status_code == 404
    assert get(f"/app/lookups/audit_cc/current/{ops}", case=mx1["code"]).status_code == 404
    assert get(f"/app/lookups/audit_cc/current/{ops}").status_code == 422  # no case named

    # S3-56 review: a list-backed select checks the value in the database, past 500 rows
    vault_sql(
        "pilot",
        'insert into app.list_rows (list_key, "values", label)'
        " select 'cities', jsonb_build_object('name', 'Hamlet ' || lpad(i::text, 3, '0')),"
        " 'Hamlet ' || lpad(i::text, 3, '0') from generate_series(1, 520) i",
    )
    late = world.start("bd1", "audit", {"audit_store": "x", "audit_city": "Hamlet 519"})
    assert late.status_code == 201, late.text


def test_the_client_admin_keeps_a_lists_rows(world: World) -> None:
    """S3-56: 50 rows a page, values checked against the columns, rows deactivated together."""
    admin = world.users["bd2"]
    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", admin)
    try:
        headers = world.auth("bd2")
        base = "/app/admin/lists/cities"
        lists = world.http.get("/app/admin/lists", headers=headers).json()
        assert {x["key"] for x in lists} == {"cost_centres", "cities"}
        made = [
            world.http.post(
                f"{base}/rows", json={"values": {"name": f"Town {i:03}"}}, headers=headers
            )
            for i in range(53)
        ]
        assert {m.status_code for m in made} == {201}
        first = world.http.get(f"{base}/rows", params={"q": "town"}, headers=headers).json()
        assert (len(first["rows"]), first["total"], first["per_page"]) == (50, 53, 50)
        second = world.http.get(
            f"{base}/rows", params={"q": "town", "page": 2}, headers=headers
        ).json()
        assert [r["values"]["name"] for r in second["rows"]] == ["Town 050", "Town 051", "Town 052"]
        picked = [m.json()["id"] for m in made[:3]]
        done = world.http.post(f"{base}/deactivate", json={"ids": picked}, headers=headers).json()
        assert done == {"count": 3}
        gone = world.http.get(
            f"{base}/rows", params={"inactive": True, "q": "town"}, headers=headers
        ).json()
        assert sorted(r["id"] for r in gone["rows"]) == sorted(picked)
        bad = world.http.post(
            f"{base}/rows", json={"values": {"name": 5, "zip": "x"}}, headers=headers
        )
        assert bad.status_code == 422
        assert {e["path"] for e in bad.json()["errors"]} == {"/values/name", "/values/zip"}
        edited = world.http.patch(
            f"{base}/rows/{picked[0]}",
            json={"values": {"name": "Hubli"}, "active": True},
            headers=headers,
        )
        assert edited.status_code == 200 and edited.json()["active"] is True
        assert world.http.get("/app/admin/lists/nope/rows", headers=headers).status_code == 404
        assert world.http.get("/app/admin/lists", headers=world.auth("bd1")).status_code == 403
    finally:
        vault_sql("pilot", "update app.users set is_client_admin = false where id = %s", admin)


def _latest_values(code: str) -> dict[str, Any]:
    return dict(
        vault_sql(
            "pilot",
            "select distinct on (v.field) v.field, v.value from app.case_values v"
            " join app.cases c on c.id = v.case_id where c.code = %s"
            " order by v.field, v.at desc, v.id desc",
            code,
        )
    )


def test_lookup_fills_reach_required_fields_and_the_rules_over_them(world: World) -> None:
    """S3-56 review: a required fill target needs nothing typed, a field a rule over a filled
    value shows is filled too (the fills run before the rules), at start and at a task's submit;
    the picker answers only on a form the user may fill; "Current values" only for a held pick."""
    meera = _row("cost_centres", {"name": "CC-201 Supply", "owner": "Meera"})
    kiran = _row("cost_centres", {"name": "CC-202 Stores", "owner": "Kiran"})
    get = lambda user, path, **q: world.http.get(path, params=q, headers=world.auth(user))  # noqa: E731

    assert get("bd1", "/app/lookups/start:supply/supply_cc").status_code == 200
    assert get("legal1", "/app/lookups/start:supply/supply_cc").status_code == 404  # no starter
    # the section holding it is hidden below BD L2 (#56)
    assert get("bd1", "/app/lookups/start:supply/supply_secret").status_code == 404
    assert get("bd2", "/app/lookups/start:supply/supply_secret").status_code == 200

    started = world.start("bd1", "supply", {"supply_cc": {"id": meera}})
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    values = _latest_values(code)
    assert values["supply_owner"] == "Meera" and values["supply_cc_name"] == "CC-201 Supply"

    task = world.task("bd1", "zm:supply_work", code)
    assert get("bd1", "/app/lookups/supply_work/supply_cc").status_code == 404  # no task named
    mine = get("bd1", "/app/lookups/supply_work/supply_cc", task_id=task["id"])
    assert mine.status_code == 200 and {i["id"] for i in mine.json()["items"]} >= {meera, kiran}
    # a task the user has no part in, and a task asked for another form
    assert (
        get("legal1", "/app/lookups/supply_work/supply_cc", task_id=task["id"]).status_code == 404
    )
    other = get("bd1", "/app/lookups/audit_check/supply_cc", task_id=task["id"])
    assert other.status_code == 404

    world.do("bd1", "supply_work", code, values={"supply_cc": {"id": kiran}, "supply_notes": "ok"})
    values = _latest_values(code)
    assert values["supply_owner"] == "Kiran" and values["supply_cc_name"] == "CC-202 Stores"
    assert values["supply_cc"]["label"] == "CC-202 Stores"

    held = get("bd1", f"/app/lookups/supply_cc/current/{kiran}", case=code)
    assert held.json() == {"columns": {"name": "CC-202 Stores"}, "may_open": False}
    assert get("bd1", f"/app/lookups/supply_cc/current/{meera}", case=code).status_code == 404


def test_a_lookup_reads_a_cases_state_from_its_case_status(world: World) -> None:
    """S3-56 review: a closed case (`closed:<stage>`, or `closing:<stage>` while its cleanup
    runs) is `closed` and a withdrawn one (`withdrawn`, or `closing` while a withdraw's cleanup
    runs) is `withdrawn`, as the cases list reads them, though Operaton records every instance
    that reached an end event as COMPLETED."""
    status = {
        "Open": None,
        "Closed": "closed:bd",
        "Closing": "closing:bd",
        "Withdrawn": "withdrawn",
        "Withdrawing": "closing",
        "Done": "completed",
    }
    codes: dict[str, str] = {}
    for name, value in status.items():
        started = world.start("bd1", "store_launch", {**START, "site_name": f"State {name}"})
        assert started.status_code == 201, started.text
        codes[name] = started.json()["code"]
        if value is not None:
            with op("pilot") as client:
                instance = started.json()["process_instance_id"]
                put = client.put(
                    f"process-instance/{instance}/variables/case_status",
                    json={"value": value, "type": "String"},
                )
                assert put.status_code == 204, put.text

    async def states() -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        async with Stack() as stack:
            ctx = await stack.ctx(world.slugs["pilot"])
            async with ctx.db.connect() as conn:
                for state in ("open", "completed", "closed", "withdrawn"):
                    src = lookups.Source("flow", "store_launch", ("code",), status=(state,))
                    found = await lookups.flow_cases(
                        conn, src, {}, codes=codes.values(), limit=len(codes)
                    )
                    out[state] = {f.id for f in found}
        return out

    by_code = {v: k for k, v in codes.items()}
    got = {state: {by_code[c] for c in found} for state, found in asyncio.run(states()).items()}
    assert got == {
        "open": {"Open"},
        "completed": {"Done"},
        "closed": {"Closed", "Closing"},
        "withdrawn": {"Withdrawn", "Withdrawing"},
    }


def test_a_step_whose_details_keep_failing_to_save_holds_the_case_until_retried(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue 446 with fault injection on two steps in a row: Site details (BD L1), then its
    approval (BD L2). A constraint refuses one of Site details' values, so its commit fails after
    the engine took it: 202, the approval waits (409, nothing reaches the engine), the reconciler
    fails it 3 times with an error log each, and Needs attention lists it for the client admin
    and the owner. Retry after the constraint is gone saves it, and the case goes on. Last in the
    file: it starts a store_launch case, whose code other tests count."""
    code = world.start("bd1", "store_launch", START).json()["code"]
    world.do("bd2", "bd_review_draft", code, outcome="shortlist")
    site = world.task("bd1", "zm:bd_site_details", code)
    values = {
        "carpet_area": 1200,
        "frontage_ft": 30,
        "monthly_rent": 4460,
        "nearest_competitor_m": 500,
    }
    (row,) = asyncio.run(
        platform_sql("select id from platform.clients where slug = :s", s=world.slugs["pilot"])
    )
    client, owner = row["id"], bearer(token("owner", client=None))
    admin = world.users["bd1"]
    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", admin)
    fault = (
        "alter table app.case_values add constraint zm_test_unsaved"
        " check (not (field = 'monthly_rent' and value = '4460'::jsonb)) not valid"
    )
    vault_sql("pilot", fault)
    status = (
        "select status, commit_failures from app.submissions"
        " where operaton_task_id = %s and status <> 'failed'"
    )
    try:
        taken = world.submit("bd1", site["id"], values=values)
        assert taken.status_code == 202, taken.text
        assert taken.json()["status"] == "completed"
        assert taken.json()["message"] == "Taken; its details are being saved"
        assert vault_sql("pilot", status, site["id"]) == [("completed", 0)]
        with op("pilot") as engine:
            assert engine.get(f"task/{site['id']}").status_code == 404  # the engine took it

        # the approval opened, empty: it waits, and its submit never reaches the engine
        approve = world.task("bd2", "zm:bd_approve_details", code)
        detail = world.http.get(f"/app/tasks/{approve['id']}", headers=world.auth("bd2")).json()
        assert detail["saving"] is True and detail["editable"] is False
        assert detail["read_only_reason"] == "The previous step's details are still being saved"
        held = world.submit("bd2", approve["id"], outcome="approve")
        assert held.status_code == 409, held.text
        assert held.json()["detail"] == "The previous step's details are still being saved"
        assert vault_sql("pilot", status, approve["id"]) == []
        with op("pilot") as engine:
            assert engine.get(f"task/{approve['id']}").json()["assignee"] is None

        def attention(who: str) -> list[dict[str, Any]]:
            if who == "owner":
                response = world.http.get(f"/owner/clients/{client}/attention", headers=owner)
            else:
                response = world.http.get("/app/admin/attention", headers=world.auth(who))
            assert response.status_code == 200, response.text
            return [i for i in response.json() if i["case_code"] == code]

        with caplog.at_level("ERROR", logger="zm_api.tasks"):
            for n in range(1, tasks.STUCK_AFTER + 1):
                assert attention("bd1") == []  # not yet stuck
                counts = asyncio.run(reconcile_all(older_than=0))
                assert counts[world.slugs["pilot"]]["commit_failed"] == 1
                assert vault_sql("pilot", status, site["id"]) == [("completed", n)]
        logged = [r.getMessage() for r in caplog.records if r.name == "zm_api.tasks"]
        # caplog keeps the whole test's records: the submit's own line once, then one per pass
        assert [m for m in logged if code in m] == [
            f"couldn't save the details of case {code} after the engine took the step",
            *(f"couldn't save the details of case {code}, pass {n}" for n in (1, 2, 3)),
        ]

        (mine,) = attention("bd1")
        (theirs,) = attention("owner")
        assert (mine["kind"], mine["step"], mine["stage"]) == (
            "unsaved",
            "Submit site details",
            "BD - Site qualification",
        )
        assert mine["message"] == "The step was taken, but its details couldn't be saved"
        # the owner reads what failed, never the client's values
        assert theirs["id"] == mine["id"]
        assert theirs["message"] == "CheckViolationError (zm_test_unsaved)"
        retry = f"/app/admin/attention/{mine['id']}/retry"
        again = world.http.post(retry, headers=world.auth("bd1"))  # the cause is still there
        assert again.status_code == 409, again.text
        assert vault_sql("pilot", status, site["id"]) == [("completed", 4)]
    finally:
        vault_sql("pilot", "alter table app.case_values drop constraint if exists zm_test_unsaved")
        vault_sql("pilot", "update app.users set is_client_admin = false where id = %s", admin)
        caplog.clear()

    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", admin)
    try:
        fixed = world.http.post(retry, headers=world.auth("bd1"))
        assert fixed.status_code == 204, fixed.text
        assert vault_sql("pilot", status, site["id"]) == [("committed", 4)]
        assert attention("bd1") == [] and attention("owner") == []
    finally:
        vault_sql("pilot", "update app.users set is_client_admin = false where id = %s", admin)
    detail = world.http.get(f"/app/tasks/{approve['id']}", headers=world.auth("bd2")).json()
    assert detail["saving"] is False and detail["show"]["monthly_rent"] == 4460
    world.do("bd2", "bd_approve_details", code, outcome="approve")


def test_a_step_without_a_clear_engine_answer_holds_the_next_one_until_settled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 446: the engine took Site details but its answer was lost, so the submission is
    `pending` and its values aren't written. The approval that opened waits for the reconciler
    too, instead of being decided on an empty step."""
    code = world.start("bd1", "store_launch", START).json()["code"]
    world.do("bd2", "bd_review_draft", code, outcome="shortlist")
    site = world.task("bd1", "zm:bd_site_details", code)
    values = {
        "carpet_area": 1200,
        "frontage_ft": 30,
        "monthly_rent": 250000,
        "nearest_competitor_m": 500,
    }
    real_complete = OperatonClient.complete

    async def answer_lost(self: OperatonClient, task_id: str, sent: dict) -> None:
        await real_complete(self, task_id, sent)
        raise OperatonError("complete", None, None)

    with monkeypatch.context() as m:
        m.setattr(OperatonClient, "complete", answer_lost)
        assert world.submit("bd1", site["id"], values=values).status_code == 503
    approve = world.task("bd2", "zm:bd_approve_details", code)
    detail = world.http.get(f"/app/tasks/{approve['id']}", headers=world.auth("bd2")).json()
    assert detail["saving"] is True and detail["editable"] is False
    held = world.submit("bd2", approve["id"], outcome="approve")
    assert held.status_code == 409, held.text
    assert held.json()["detail"] == "The previous step's details are still being saved"

    asyncio.run(reconcile_all(older_than=0))
    detail = world.http.get(f"/app/tasks/{approve['id']}", headers=world.auth("bd2")).json()
    assert detail["saving"] is False and detail["show"]["monthly_rent"] == 250000
    world.do("bd2", "bd_approve_details", code, outcome="approve")

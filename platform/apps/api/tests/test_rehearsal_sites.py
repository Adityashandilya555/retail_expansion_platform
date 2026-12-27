"""Sample sites (#360) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

A rehearsal client on the qsr vault and engine, with matrix-retail published and its cast made.
"Add 20 sample Sites" starts 20 cases at mixed stages through the import path; each open task is
in the inbox of the member of its group, and the cases show in the Sites list and case pages with
values. Undo removes them from the app and the engine."""

import asyncio
import base64
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from zm_api import preview_mock
from zm_api.agent import tools

from .conftest import eventually
from .test_publish import engine_client, vault_sql
from .test_rehearsal_cast import VAULT, World, env, world  # noqa: F401  # its fixtures, here too
from .test_tasks import Stack
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration

FLOW = "store_launch"


def drawn(slug: str, batch_id: str, count: int) -> set[str]:
    """The statuses the batch's sites were drawn with: its id is their seed. About 1 batch of 20
    in 300 has no completed site, so a test can't expect one of every batch."""
    seed, day = uuid.UUID(batch_id).int % 2**31, datetime.now(UTC).date()
    data = preview_mock.dataset(slug, matrix_retail(), seed, day, per_flow=count)
    return {c.status for c in data.cases if c.flow == FLOW}


def test_sample_sites_land_in_inboxes_and_undo_removes_them(world: World) -> None:  # noqa: F811
    password = world.http.post(world.path("password"), headers=world.owner).json()["password"]
    assert world.http.post(world.path("cast"), headers=world.owner).status_code == 200

    body = {"flow": FLOW, "count": 20}
    added = world.http.post(world.path("sites"), json=body, headers=world.owner)
    assert added.status_code == 201, added.text
    batch = added.json()
    assert (batch["imported"], batch["failed"], batch["status"]) == (20, 0, "done"), batch
    assert batch["file_name"].startswith("Sample ") and batch["by"] == "Management L1"
    listed = world.http.get(world.path("sites"), headers=world.owner).json()
    assert listed[0]["id"] == batch["id"]  # newest first

    # mixed stages, as the Sites list shows them to the test client admin
    admin = world.sign_in("management.l1", password)
    sites = world.http.get("/app/cases", params={"flow": FLOW}, headers=admin).json()
    assert len(sites) == 20
    expected = drawn(world.slug, batch["id"], 20) & {"open", "completed"}
    assert {s["status"] for s in sites} >= expected
    assert all(s["title"] and s["title"] != s["code"] for s in sites)  # a site name
    case = world.http.get(f"/app/cases/{sites[0]['code']}", headers=admin)
    assert case.status_code == 200 and case.json()["sections"], case.text

    # each open task is in the inbox of the member of its group (or of whom it's assigned to)
    codes = [s["code"] for s in sites]
    with engine_client(VAULT) as op:
        open_tasks = op.get("task", params={"processInstanceBusinessKeyIn": ",".join(codes)})
        found = open_tasks.json()
        assert found
        groups = {
            t["id"]: [
                link["groupId"]
                for link in op.get(f"task/{t['id']}/identity-links").json()
                if link["type"] == "candidate" and link.get("groupId")
            ]
            for t in found
        }
    inboxes: dict[str, set[str]] = {}

    def inbox(local: str) -> set[str]:
        if local not in inboxes:
            who = world.sign_in(local, password)
            inboxes[local] = {t["id"] for t in world.http.get("/app/tasks", headers=who).json()}
        return inboxes[local]

    members = world.http.get(world.path("members"), headers=world.owner).json()
    local = {m["id"]: m["email"].split("@")[0] for m in members}
    for t in found:
        if t["assignee"]:  # a step of the initiator: the test client admin started them all
            assert t["id"] in inbox(local[t["assignee"]])
            continue
        holders = [g.replace("__L", ".l") for g in groups[t["id"]] if "__L" in g]
        assert any(t["id"] in inbox(m) for m in holders), (t["taskDefinitionKey"], groups[t["id"]])

    # Undo: gone from the app and the engine
    undone = world.http.post(world.path(f"sites/{batch['id']}/undo"), headers=world.owner)
    assert (undone.status_code, undone.json()["count"]) == (200, 20), undone.text
    assert world.http.get("/app/cases", params={"flow": FLOW}, headers=admin).json() == []
    with engine_client(VAULT) as op:
        left = eventually(
            lambda: op.get(
                "history/process-instance", params={"processInstanceBusinessKeyIn": ",".join(codes)}
            ).json(),
            lambda got: got == [],
        )
    assert left == []
    again = world.http.post(world.path(f"sites/{uuid.uuid4()}/undo"), headers=world.owner)
    assert again.status_code == 404


STAGES = [s["key"] for s in matrix_retail()["flows"][0]["stages"]]


def unheld(w: World) -> list[str]:
    """What `next_steps` says of the open steps nobody can act on."""

    async def read() -> dict[str, Any]:
        async with Stack() as stack:
            return await tools.call(await stack.ctx(w.slug), uuid.uuid4(), "next_steps", {})

    return [g["message"] for g in asyncio.run(read())["gaps"] if g["rule"] == "step_nobody"]


def open_steps(codes: list[str]) -> dict[str, dict[str, Any]]:
    """Each open step of the cases by task id, with whom it is offered to. A job of the engine opens
    a stage's first step, so it can come after the import has answered: none may be left to run."""
    of = "select process_instance_id from app.cases where code = any(%s)"
    ids = ",".join(i for (i,) in vault_sql(VAULT, of, codes))
    with engine_client(VAULT) as op:

        def waiting() -> list[Any]:
            jobs = op.get("job", params={"processInstanceIds": ids, "messages": "true"})
            return jobs.raise_for_status().json()

        assert eventually(waiting, lambda jobs: jobs == []) == []
        found = op.get("task", params={"processInstanceBusinessKeyIn": ",".join(codes)}).json()
        return {
            t["id"]: t | {"offered": op.get(f"task/{t['id']}/identity-links").json()} for t in found
        }


def send_to_closure(w: World, codes: list[str], who: dict[str, str]) -> list[dict[str, Any]]:
    """Submit the open "Send for financial closure" steps; the "Enter actuals" ones that open,
    each for the case's project executive."""
    for t in open_steps(codes).values():
        if t["taskDefinitionKey"] == "fc_send":
            path = f"/app/tasks/{t['id']}"
            w.http.post(f"{path}/claim", headers=who)
            key = {"Idempotency-Key": str(uuid.uuid4())}
            sent = w.http.post(f"{path}/submit", json={"values": {}}, headers={**who, **key})
            assert sent.status_code == 200, sent.text
    found = open_steps(codes)
    assert all(t["assignee"] or t["offered"] for t in found.values()), found
    return [t for t in found.values() if t["taskDefinitionKey"] == "fc_actuals"]


def test_samples_across_every_stage_leave_no_step_with_nobody(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 530: 30 samples, some past the step that names who does a later one."""
    password = world.http.post(world.path("password"), headers=world.owner).json()["password"]
    cast = world.http.post(world.path("cast"), headers=world.owner).json()
    real = preview_mock.dataset

    def every_stage(_slug: str, wf: Any, _seed: int, day: Any, **more: Any) -> Any:
        return real("pilot", wf, 0, day, **more)  # its open cases are in all ten stages

    monkeypatch.setattr(preview_mock, "dataset", every_stage)
    body = {"flow": FLOW, "count": 30}
    batch = world.http.post(world.path("sites"), json=body, headers=world.owner).json()
    assert (batch["imported"], batch["failed"]) == (30, 0), batch
    rows = vault_sql(VAULT, "select code from app.cases where import_id = %s", batch["id"])
    codes = [code for (code,) in rows]
    found = open_steps(codes)
    assert all(t["assignee"] or t["offered"] for t in found.values()), found
    actuals = send_to_closure(world, codes, world.sign_in("management.l1", password))
    members = {m["id"]: m for m in cast}
    assert actuals
    for t in actuals:
        assert members[t["assignee"]]["memberships"][0]["department"] == "project"
    assert unheld(world) == []
    undone = world.http.post(world.path(f"sites/{batch['id']}/undo"), headers=world.owner)
    assert undone.json()["count"] == 30


def test_an_import_past_an_allocation_needs_it_and_next_steps_tells_what_nobody_has(
    world: World,  # noqa: F811
) -> None:
    """Issue 530: a sheet with a site in each stage, first without its people."""
    password = world.http.post(world.path("password"), headers=world.owner).json()["password"]
    world.http.post(world.path("cast"), headers=world.owner)
    admin = world.sign_in("management.l1", password)

    def post(path: str, body: Any = None) -> Any:
        response = world.http.post(f"/app/admin/imports{path}", json=body, headers=admin)
        assert response.status_code in (200, 201), response.text
        return response.json()

    lines = ["ID,Site,Address,Model,City,Status,Exec"]
    lines += [f"I-{k},{k},12th Main,Kiosk,Pune,{k},{{}}" for k in STAGES]

    def upload(who: str) -> tuple[str, Any]:
        sheet = "\n".join(lines).replace("{}", who).encode()
        body = {"kind": "cases", "target": FLOW, "file_name": "sites.csv"}
        made = post("", {**body, "content": base64.b64encode(sheet).decode()})
        columns = {
            "Site": "site_name",
            "Address": "address",
            "Model": "store_model",
            "City": "city",
            "Exec": "project_exec",
        }
        mapping = {
            "columns": columns,
            "id_column": "ID",
            "status_column": "Status",
            "statuses": {k: {"stages": [k]} for k in STAGES},
        }
        return made["id"], post(f"/{made['id']}/dry-run", mapping)

    _, dry = upload("")
    refused = {r["ref"]: r["errors"] for r in dry["rows"] if r["action"] == "refuse"}
    error = "No Project executive: nobody would have Enter actuals vs GFC"
    late = STAGES[STAGES.index("project") + 1 :]
    assert refused == {f"I-{k}": [error] for k in late}
    import_id, dry = upload(world.email("project.l1"))
    assert (dry["ready"], dry["refused"]) == (len(STAGES), 0), dry
    done = post(f"/{import_id}/run")
    assert (done["imported"], done["errors"]) == (len(STAGES), [])

    rows = vault_sql(VAULT, "select code from app.cases where import_id = %s", import_id)
    [actuals] = send_to_closure(world, [code for (code,) in rows], admin)
    assert unheld(world) == []
    with engine_client(VAULT) as op:  # as a case placed before this check was left
        op.post(f"task/{actuals['id']}/assignee", json={"userId": None}).raise_for_status()
    [said] = unheld(world)
    assert said.startswith('Nobody is named: nobody can act on 1 open steps of 1 cases, "Enter act')

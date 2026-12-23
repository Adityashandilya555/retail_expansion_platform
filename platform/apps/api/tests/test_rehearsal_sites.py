"""Sample sites (#360) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

A rehearsal client on the qsr vault and engine, with matrix-retail published and its cast made.
"Add 20 sample Sites" starts 20 cases at mixed stages through the import path; each open task is
in the inbox of the member of its group, and the cases show in the Sites list and case pages with
values. Undo removes them from the app and the engine."""

import uuid
from datetime import UTC, datetime

import pytest

from zm_api import preview_mock

from .conftest import eventually
from .test_publish import engine_client
from .test_rehearsal_cast import VAULT, World, env, world  # noqa: F401  # its fixtures, here too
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

"""A step that comes back opens with its earlier answers (issue 474), on the local stack:
`pytest -m integration` after scripts/dev-up.sh, with LOCAL_STORAGE_SERVICE_KEY set as for
test_files_integration.

One Legal stage: a licence check (L1, approved by L2), then a visit per store in a for-each,
approved for each, then a final check whose `on_return` is `empty`, then a board check whose first
approver (L2) has a form of their own and whose second is L3. The tests follow one case, in
file order.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users
from zm_worker import storage_cleanup
from zm_worker.provision.supabase import ensure_bucket

from .conftest import eventually
from .test_cases_integration import World, engine_client
from .test_files_integration import (
    STORAGE_KEY,
    STORAGE_URL,
    clear,
    env_vars,
    pdf,
    register,
    storage,
    upload,
)
from .test_people import workflow as people_workflow
from .test_publish import INI, platform_sql, vault_sql
from .test_tasks import Stack

pytestmark = pytest.mark.integration

USERS = {"asha": 1, "bina": 1, "sup": 2, "head": 3}
START = {"store_name": "Koramangala", "city": "Bengaluru", "stores": ["s1", "s2"]}
ANSWER = {"fssai_no": "10019022000001", "licence_valid_until": "2099-03-31"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    stage = doc["flows"][0]["stages"][0]
    (check,) = [lane[0] for lane in stage["tasks"][0]["lanes"] if lane[0]["id"] == "ppl_l1"]
    approval = {
        "chain": [{"approver": {"department": "legal", "level": 2}}],
        "allow_reject": False,
    }
    check["approval"] = approval
    visit = {**check, "id": "visit", "name": "Visit", "form": "visit"}
    final = {**check, "id": "final", "name": "Final check", "form": "final", "on_return": "empty"}
    chain = [
        {"approver": {"department": "legal", "level": 2}, "form": "board_note"},
        {"approver": {"department": "legal", "level": 3}},
    ]
    board = {**check, "id": "board", "name": "Board check", "form": "board"}
    board["approval"] = {"chain": chain, "allow_reject": False}
    each = {"key": "each", "for_each": "stores", "steps": [visit]}
    stage["tasks"] = [check, each, final, board]
    options = [{"id": "s1", "label": "Pune"}, {"id": "s2", "label": "Goa"}]
    scan = {"accept": ["pdf"], "max_mb": 5, "keep_versions": True}
    doc["fields"] |= {
        "stores": {"type": "multi_select", "label": "Stores", "options": options},
        "licence_scan": {"type": "document", "label": "Licence", "document": scan},
        "photos": {"type": "document", "label": "Photos", "document": {**scan, "min_files": 2}},
        "visit_note": {"type": "text", "label": "Visit note"},
        "visit_scan": {"type": "document", "label": "Visit report", "document": scan},
        "final_note": {"type": "text", "label": "Final note"},
        "final_scan": {"type": "document", "label": "Final report", "document": scan},
        "board_scan": {"type": "document", "label": "Board paper", "document": scan},
        "signed_note": {"type": "document", "label": "Signed note", "document": scan},
    }
    doc["forms"]["qsr_licences"]["sections"][0]["rows"] += [
        [{"field": "licence_scan"}],
        [{"field": "photos"}],
    ]
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "stores"}])
    for form, fields in (
        ("visit", ["visit_note", "visit_scan"]),
        ("final", ["final_note", "final_scan"]),
        ("board", ["board_scan"]),
        ("board_note", ["signed_note"]),
    ):
        rows = [[{"field": f}] for f in fields]
        doc["forms"][form] = {"sections": [{"key": form, "title": form.title(), "rows": rows}]}
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    if not STORAGE_KEY:
        pytest.fail("set LOCAL_STORAGE_SERVICE_KEY: SERVICE_ROLE_KEY of `supabase status -o env`")
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()
        with httpx.Client(timeout=15) as http:
            ensure_bucket(http, STORAGE_URL, STORAGE_KEY)

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register()
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                people = [
                    # test_files_integration's domain, so its `clear` removes them too
                    {"email": f"{u}@files.test", "name": u.title(), "department": "legal"}
                    | {"level": n}
                    for u, n in USERS.items()
                ]
                seeded = await seed_users(ctx, people)
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, users, {})
        finally:
            keys = [k for (k,) in vault_sql("pilot", "select key from app.files")]
            if keys:
                storage("DELETE", "object/files", json={"prefixes": keys})
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def opened(w: World, user: str, code: str, step: str, item: str | None = None) -> dict[str, Any]:
    """The open step's detail, once the user has it (another item's step is not it)."""
    found = eventually(
        lambda: [
            t
            for t in w.get(user, "/app/tasks", scope="mine", case=code)
            if (t["form_key"], t["item"]) == (f"zm:{step}", item)
        ]
    )
    assert found, (user, step, item)
    detail: dict[str, Any] = w.get(user, f"/app/tasks/{found[0]['id']}")
    return detail


def submit(w: World, user: str, detail: dict[str, Any], values: Any, **body: Any) -> httpx.Response:
    headers = {**w.auth(user), "Idempotency-Key": str(uuid.uuid4())}
    path = f"/app/tasks/{detail['task']['id']}/submit"
    return w.http.post(path, json={"values": values, **body}, headers=headers)


def ok(w: World, user: str, detail: dict[str, Any], values: Any, **body: Any) -> None:
    done = submit(w, user, detail, values, **body)
    assert done.status_code == 200, done.text


def scan(w: World, user: str, detail: dict[str, Any], field: str, name: str) -> dict[str, str]:
    _, done = upload(w, user, name, pdf(2048), task_id=detail["task"]["id"], field=field)
    assert done.status_code == 200, done.text
    value: dict[str, str] = done.json()
    return value


def versions(code: str, field: str) -> list[tuple[str, int | None]]:
    return vault_sql(
        "pilot",
        "select f.name, f.version from app.files f join app.cases c on c.id = f.case_id"
        " where c.code = %s and f.field = %s order by f.version",
        code,
        field,
    )


def current(w: World, code: str) -> dict[str, bool]:
    return {f["name"]: f["current"] for f in w.get("sup", f"/app/cases/{code}/files")}


@pytest.fixture(scope="module")
def code(world: World) -> str:
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": START}, headers=world.auth("asha")
    )
    assert started.status_code == 201, started.text
    found: str = started.json()["code"]
    return found


def test_a_step_sent_back_opens_with_its_answers_and_its_file(world: World, code: str) -> None:
    """AC 1 and 3. Asha submits; Sup sends it back; Bina opens it with every answer, keeps the file
    and submits without a change: a second submission, the first stays, and no new version."""
    first = opened(world, "asha", code, "ppl_l1")
    assert (first["prefill"], first["earlier"], first["returned"]) == ({}, None, None)
    sent = {**ANSWER, "licence_scan": scan(world, "asha", first, "licence_scan", "a.pdf")}
    ok(world, "asha", first, sent)
    approving = opened(world, "sup", code, "ppl_l1__appr_legal_L2")
    assert approving["earlier"] is None
    ok(world, "sup", approving, {}, outcome="send_back", comment="Check the number")

    again = opened(world, "bina", code, "ppl_l1")
    assert again["task"]["id"] != first["task"]["id"]
    assert again["prefill"] == sent and again["draft"] is None
    assert again["earlier"]["by_name"] == "Asha"
    assert (again["returned"]["by_name"], again["returned"]["comment"]) == (
        "Sup",
        "Check the number",
    )
    # the storage cleanup, days later, leaves the file
    done = asyncio.run(
        storage_cleanup.clean_all(world.slug, now=datetime.now(UTC) + timedelta(days=9))
    )
    assert done[world.slug]["error"] == 0
    # what is saved since wins, and a field cleared stays cleared
    path = f"/app/tasks/{again['task']['id']}"
    taken = world.http.post(f"{path}/claim", headers=world.auth("bina"))
    assert taken.status_code == 200, taken.text
    for version, value in enumerate((None, ANSWER["licence_valid_until"])):
        body = {
            "values": {"licence_valid_until": value, "licence_scan": sent["licence_scan"]},
            "version": version,
        }
        saved = world.http.patch(f"{path}/draft", json=body, headers=world.auth("bina"))
        assert saved.status_code == 200, saved.text
        now = world.get("bina", path)["prefill"]
        assert now == {k: v for k, v in (sent | body["values"]).items() if v is not None}
    ok(world, "bina", again, sent)
    assert versions(code, "licence_scan") == [("a.pdf", 1)]
    rounds = vault_sql(
        "pilot",
        "select s.values from app.submissions s join app.cases c on c.id = s.case_id"
        " where c.code = %s and s.task_def_key = 'ppl_l1' and s.status = 'committed'",
        code,
    )
    assert [v for (v,) in rounds] == [sent, sent]

    approving = opened(world, "sup", code, "ppl_l1__appr_legal_L2")
    assert approving["earlier"]["by_name"] == "Asha"
    assert approving["earlier"]["values"] == sent
    ok(world, "sup", approving, {}, outcome="approve")


def test_files_of_a_step_done_again_say_which_count(world: World) -> None:
    """Issue 733. Five photos and a licence; sent back, one photo is changed and the licence taken
    off: the list's five that count are current, the replaced one and the licence are not."""
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": START}, headers=world.auth("asha")
    )
    code = started.json()["code"]
    first = opened(world, "asha", code, "ppl_l1")
    photos = [scan(world, "asha", first, "photos", f"{n}.pdf") for n in range(1, 6)]
    licence = scan(world, "asha", first, "licence_scan", "licence.pdf")
    ok(world, "asha", first, {**ANSWER, "licence_scan": licence, "photos": photos})

    assert current(world, code) == {**{f"{n}.pdf": True for n in range(1, 6)}, "licence.pdf": True}
    back = opened(world, "sup", code, "ppl_l1__appr_legal_L2")
    ok(world, "sup", back, {}, outcome="send_back", comment="Photo 3 is blurred")
    again = opened(world, "asha", code, "ppl_l1")
    assert len(again["prefill"]["photos"]) == 5
    sharp = scan(world, "asha", again, "photos", "3-sharp.pdf")
    ok(world, "asha", again, {**ANSWER, "photos": [*photos[:2], *photos[3:], sharp]})
    now = current(world, code)
    assert sorted(n for n, held in now.items() if held) == [
        "1.pdf",
        "2.pdf",
        "3-sharp.pdf",
        "4.pdf",
        "5.pdf",
    ]
    assert (now["3.pdf"], now["licence.pdf"]) == (False, False)
    # a round that leaves the licence out again changes nothing, nor does the approver's step
    ok(world, "sup", opened(world, "sup", code, "ppl_l1__appr_legal_L2"), {}, outcome="approve")
    assert current(world, code) == now


def test_each_item_gets_its_own_answers_and_files_back(world: World, code: str) -> None:
    sent = {}
    for store in ("Pune", "Goa"):
        step = opened(world, "asha", code, "visit", store)
        assert step["prefill"] == {} and step["earlier"] is None
        file = scan(world, "asha", step, "visit_scan", f"{store}.pdf")
        sent[store] = {"visit_note": store, "visit_scan": file}
        ok(world, "asha", step, sent[store])
    for store in ("Goa", "Pune"):
        step = opened(world, "sup", code, "visit__appr_legal_L2", store)
        ok(world, "sup", step, {}, outcome="send_back", comment=f"Again: {store}")
    for store, other in (("Pune", "Goa"), ("Goa", "Pune")):
        step = opened(world, "asha", code, "visit", store)
        assert step["prefill"] == sent[store]
        assert step["returned"]["comment"] == f"Again: {store}"
        refused = submit(
            world, "asha", step, {**sent[store], "visit_scan": sent[other]["visit_scan"]}
        )
        assert refused.status_code == 422, refused.text
        ok(world, "asha", step, sent[store])
        step = opened(world, "sup", code, "visit__appr_legal_L2", store)
        assert step["earlier"]["values"] == sent[store]
        ok(world, "sup", step, {}, outcome="approve")


def test_a_step_set_to_open_empty_does(world: World, code: str) -> None:
    """AC 2."""
    first = opened(world, "asha", code, "final")
    report = scan(world, "asha", first, "final_scan", "final.pdf")
    ok(world, "asha", first, {"final_note": "done", "final_scan": report})
    step = opened(world, "sup", code, "final__appr_legal_L2")
    ok(world, "sup", step, {}, outcome="send_back", comment="Afresh")
    again = opened(world, "asha", code, "final")
    assert (again["prefill"], again["earlier"]) == ({}, None)
    assert again["returned"]["comment"] == "Afresh"
    # issue 733: its slot opened without the file, so a blank takes nothing off
    ok(world, "asha", again, {"final_note": "again"})
    assert current(world, code)["final.pdf"] is True
    ok(world, "sup", opened(world, "sup", code, "final__appr_legal_L2"), {}, outcome="approve")


def test_a_file_given_later_can_be_taken_off_and_an_approvers_stays(
    world: World, code: str
) -> None:
    """Issue 733. A file a missing-details request of the step gave is in its form when it comes
    back, so leaving it out clears it. An approver's form opens without the file they gave a round
    before, so leaving that out doesn't."""
    ok(world, "asha", opened(world, "asha", code, "board"), {})
    vault_sql(
        "pilot",
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, flow_key, 'board', '{board_scan}', release_version from app.cases"
        " where code = %s",
        code,
    )
    ((asked,),) = vault_sql("pilot", "select id from app.missing_details")
    _, given = upload(
        world, "asha", "paper.pdf", pdf(2048), missing_details=str(asked), field="board_scan"
    )
    assert given.status_code == 200, given.text
    filled = world.http.post(
        f"/app/missing-details/{asked}",
        json={"values": {"board_scan": given.json()}},
        headers=world.auth("asha"),
    )
    assert filled.status_code == 204, filled.text
    first, second = "board__appr_legal_L2", "board__appr_legal_L3"
    step = opened(world, "sup", code, first)
    note = scan(world, "sup", step, "signed_note", "signed.pdf")
    ok(world, "sup", step, {"signed_note": note}, outcome="approve")
    ok(world, "head", opened(world, "head", code, second), {}, outcome="send_back", comment="Again")
    again = opened(world, "asha", code, "board")
    assert again["prefill"] == {"board_scan": given.json()}
    now = current(world, code)
    assert (now["paper.pdf"], now["signed.pdf"]) == (True, True)
    ok(world, "asha", again, {})
    step = opened(world, "sup", code, first)
    assert step["prefill"] == {}
    ok(world, "sup", step, {}, outcome="approve")
    now = current(world, code)
    assert (now["paper.pdf"], now["signed.pdf"]) == (False, True)

"""Files (#51) against the local stack: `pytest -m integration` after scripts/dev-up.sh, with
LOCAL_STORAGE_SERVICE_KEY set (`SERVICE_ROLE_KEY` from `supabase --workdir infra status -o env`).

Real signed uploads to the Supabase CLI's Storage, confirm, download and the submit check. pilot
runs Matrix Retail where the DD checklist has four document slots: `dd_report` (Fire NOC's rule:
PDF, 25 MB, versions kept), `dd_annexure` (versions kept), `dd_photo` (PNG/JPG, latest only) and
`dd_partner_report` in a section hidden below Legal L2; the start form has `site_plan`. One case
is started with a start upload and driven to the DD checklist; the tests follow it in order, and
the last one, the storage cleanup (#178), deletes it. Another client's file id is the isolation
suite's check (#31).
"""

import argparse
import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from zm_api import secrets, tasks
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.storage import OCTET, auth_headers
from zm_api.users import seed_users
from zm_worker import storage_cleanup
from zm_worker.provision.supabase import ensure_bucket

from .conftest import JWT_SECRET, eventually
from .test_cases_integration import START, TO_LEGAL_FROM_L1, World, engine_client
from .test_publish import (
    ENGINES,
    INI,
    PLATFORM_URL,
    SERVICE_PASSWORDS,
    VAULTS,
    ZM_API_PASSWORDS,
    platform_sql,
    vault_sql,
)
from .test_tasks import Stack
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration

KEY = Fernet.generate_key().decode()
DOMAIN = "files.test"
USERS = {"bd1": ("bd", 1), "bd2": ("bd", 2), "legal1": ("legal", 1), "legal2": ("legal", 2)}
STORAGE_URL = os.environ.get("LOCAL_STORAGE_URL", "http://127.0.0.1:54321")
STORAGE_KEY = os.environ.get("LOCAL_STORAGE_SERVICE_KEY", "")
MB = 1024 * 1024


def pdf(size: int) -> bytes:
    return b"%PDF-1.7\n" + b"0" * (size - 9)


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def env_vars() -> dict[str, str]:
    return {
        "SECRETS_ENCRYPTION_KEY": KEY,
        "JWT_SECRET": JWT_SECRET,
        "PLATFORM_DATABASE_URL": PLATFORM_URL,
    }


def workflow() -> dict[str, Any]:
    doc = matrix_retail()
    fields, forms = doc["fields"], doc["forms"]

    def slot(label: str, accept: list[str], max_mb: int, keep: bool) -> dict[str, Any]:
        rule = {"accept": accept, "max_mb": max_mb, "keep_versions": keep}
        return {"type": "document", "label": label, "document": rule}

    fields["dd_report"] = slot("DD report", ["pdf"], 25, True)  # Fire NOC's rule
    fields["dd_annexure"] = slot("Annexure", ["pdf"], 5, True)
    fields["dd_photo"] = slot("Site photo", ["png", "jpg"], 5, False)
    fields["dd_partner_report"] = slot("Partner report", ["pdf"], 5, False)
    fields["site_plan"] = slot("Site plan", ["pdf"], 5, False)
    forms["legal_dd_checklist"]["sections"][0]["rows"] += [
        [{"field": "dd_annexure"}],
        [{"field": "dd_photo"}],
    ]
    forms["legal_dd_checklist"]["sections"].append(
        {
            "key": "partner",
            "title": "Partner review",
            "hidden_below_level": {"department": "legal", "level": 2},
            "rows": [[{"field": "dd_partner_report"}]],
        }
    )
    forms["start"]["sections"][0]["rows"].append([{"field": "site_plan"}])
    # issue 804: BD's on the start form, and Legal's DD takes it again
    fields["survey"] = slot("Survey", ["pdf"], 5, True)
    bds = {"key": "bds", "title": "BD's", "visible_to": ["bd"], "rows": [[{"field": "survey"}]]}
    forms["start"]["sections"].append(bds)
    forms["legal_dd_checklist"]["sections"][0]["rows"].append([{"field": "survey"}])
    # the verdict (Legal L2) takes the annexure and the photo again: their second versions
    forms["dd_verdict"] = {
        "sections": [
            {
                "key": "docs",
                "title": "Documents",
                "rows": [[{"field": "dd_annexure"}], [{"field": "dd_photo"}]],
            }
        ]
    }
    verdict = next(t for t in tasks._flow_tasks(doc["flows"][0]) if t["id"] == "legal_dd_verdict")
    verdict["form"] = "dd_verdict"
    return doc


def clear() -> None:
    vault_sql("pilot", "delete from app.files")
    for table in ("app.cases", "app.case_counters", "app.releases", "app.drafts"):
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


def storage(
    method: str, path: str, headers: dict[str, str] | None = None, **kwargs: Any
) -> httpx.Response:
    """Storage as the service (tests only): see what the API left in the bucket."""
    url = f"{STORAGE_URL}/storage/v1/{path}"
    return httpx.request(
        method, url, headers={**auth_headers(STORAGE_KEY), **(headers or {})}, **kwargs
    )


async def register() -> tuple[uuid.UUID, str]:
    """pilot with the Supabase CLI's Storage sealed, as `provision-local` leaves it."""
    slug = f"pilot-{uuid.uuid4().hex[:8]}"
    dsn = f"postgresql://zm_api:{ZM_API_PASSWORDS['pilot']}@localhost:{VAULTS['pilot']}/postgres"
    sealed = secrets.seal(
        {
            "zm_api_dsn": dsn,
            "service_account_password": SERVICE_PASSWORDS["pilot"],
            "storage_url": STORAGE_URL,
            "service_role_key": STORAGE_KEY,
        }
    )
    rows = await platform_sql(
        "insert into platform.clients (slug, name, workspace_code, template_key, status,"
        " operaton_url, bucket, secrets) values (:slug, 'Pilot', :code, 'matrix-retail',"
        " 'ready', :url, 'files', :sealed) returning id",
        slug=slug,
        code=slug.upper(),
        url=ENGINES["pilot"],
        sealed=sealed,
    )
    return rows[0]["id"], slug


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
                seeded = await seed_users(
                    ctx,
                    [
                        {"email": f"{u}@{DOMAIN}", "name": u.title(), "department": d, "level": n}
                        for u, (d, n) in USERS.items()
                    ],
                )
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


def begin(w: World, user: str, name: str, size: int, **slot: str) -> httpx.Response:
    body = {**slot, "name": name, "size_bytes": size}
    return w.http.post("/app/files/upload", json=body, headers=w.auth(user))


def upload(
    w: World, user: str, name: str, data: bytes, content_type: str | None = None, **slot: str
) -> tuple[str, httpx.Response]:
    """Upload as the browser does: the API's signed URL, a PUT to Storage with the file's type
    (by default its extension's), then confirm."""
    started = begin(w, user, name, len(data), **slot)
    assert started.status_code == 201, started.text
    kind = content_type or {"pdf": "application/pdf", "png": "image/png"}[name.rpartition(".")[2]]
    sent = httpx.put(started.json()["upload_url"], content=data, headers={"Content-Type": kind})
    assert sent.status_code == 200, sent.text
    file_id = started.json()["file_id"]
    return file_id, w.http.post(f"/app/files/{file_id}/confirm", headers=w.auth(user))


def task_id(w: World, user: str, code: str, task: str = "legal_dd_checklist") -> str:
    found = eventually(
        lambda: [
            t
            for t in w.get(user, "/app/tasks", scope="mine", case=code)
            if t["form_key"] == f"zm:{task}"
        ]
    )
    assert found, (user, task)
    return found[0]["id"]


@pytest.fixture(scope="module")
def case(world: World) -> dict[str, Any]:
    """MX-0001, started by BD L1 with a site plan uploaded on the start form, at Legal's DD."""
    file_id, confirmed = upload(
        world, "bd1", "plan.pdf", pdf(2048), flow="store_launch", field="site_plan"
    )
    assert confirmed.status_code == 200, confirmed.text
    values = {**START, "site_plan": confirmed.json()}
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": values}, headers=world.auth("bd1")
    )
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    for user, task, body in TO_LEGAL_FROM_L1:
        world.do(user, task, code, **body)
    return {
        "code": code,
        "id": started.json()["id"],
        "plan": file_id,
        "task": task_id(world, "legal1", code),
    }


def test_a_start_upload_is_keyed_by_user_and_claimed_by_its_case(world: World, case: dict) -> None:
    ((case_id, key, version),) = vault_sql(
        "pilot", "select case_id, key, version from app.files where id = %s", case["plan"]
    )
    assert str(case_id) == case["id"] and version == 1
    assert key.startswith(f"start/store_launch/{world.users['bd1']}/site_plan/")
    listed = world.get("bd2", f"/app/cases/{case['code']}/files", field="site_plan")
    assert [(f["field"], f["version"], f["name"]) for f in listed] == [("site_plan", 1, "plan.pdf")]


def test_a_comment_takes_only_its_own_uploads(world: World, case: dict) -> None:
    """Issue 676: an upload made for a form never joins a case through a comment."""
    path = f"/app/cases/{case['code']}"

    def comment(user: str, file_id: str) -> httpx.Response:
        body = {"body": "See this", "file_ids": [file_id]}
        return world.http.post(f"{path}/comments", json=body, headers=world.auth(user))

    before = world.get("legal1", f"{path}/files")
    made: list[str] = []
    for user, slot in (
        ("bd1", {"flow": "store_launch", "field": "site_plan"}),
        ("legal1", {"task_id": case["task"], "field": "dd_report"}),
    ):
        file_id, confirmed = upload(world, user, "other.pdf", pdf(1024), **slot)
        assert confirmed.status_code == 200, confirmed.text
        made.append(file_id)
        refused = comment(user, file_id)
        assert refused.status_code == 422, refused.text
        assert [e["path"] for e in refused.json()["errors"]] == ["file_ids.0"]
    file_id, _ = upload(world, "legal1", "note.pdf", pdf(1024), case=case["code"], field="x")
    made.append(file_id)
    posted = comment("legal1", file_id)
    assert posted.status_code == 201, posted.text
    assert [f["name"] for f in posted.json()["files"]] == ["note.pdf"]
    assert world.get("legal1", f"{path}/files") == before
    # the case is the module's: a later test counts its files without a version
    vault_sql("pilot", "delete from app.comments where case_id = %s", case["id"])
    gone = vault_sql(
        "pilot", "delete from app.files where id = any(%s::uuid[]) returning key", made
    )
    storage("DELETE", "object/files", json={"prefixes": [k for (k,) in gone]})
    assert len(gone) == 3


def test_a_start_retried_with_its_key_after_its_upload_was_claimed_is_the_same_case(
    world: World,
) -> None:
    """#184: the first start claimed the form's upload, so the retry's values would fail
    validation ("not your upload"); the key is looked up before validation, so the retry gets
    the first case (200) and the file stays claimed once, by it."""
    file_id, confirmed = upload(
        world, "bd1", "plan.pdf", pdf(2048), flow="store_launch", field="site_plan"
    )
    assert confirmed.status_code == 200, confirmed.text
    body = {"flow": "store_launch", "values": {**START, "site_plan": confirmed.json()}}
    headers = {**world.auth("bd1"), "Idempotency-Key": "lost-answer-with-file"}
    first = world.http.post("/app/cases", json=body, headers=headers)
    assert first.status_code == 201, first.text
    again = world.http.post("/app/cases", json=body, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["code"] == first.json()["code"]
    claimed = vault_sql("pilot", "select case_id, version from app.files where id = %s", file_id)
    assert [(str(c), v) for c, v in claimed] == [(first.json()["id"], 1)]


def test_a_renamed_exe_is_refused_and_deleted_and_a_30_mb_pdf_never_uploads(
    world: World, case: dict
) -> None:
    file_id, confirmed = upload(
        world,
        "legal1",
        "noc.pdf",
        b"MZ\x90\x00" + b"0" * 4096,
        task_id=case["task"],
        field="dd_report",
    )
    assert confirmed.status_code == 422
    assert confirmed.json()["detail"] == "This isn't a real PDF file"
    ((key, status),) = vault_sql(
        "pilot", "select key, status from app.files where id = %s", file_id
    )
    assert status == "rejected"
    assert storage("GET", f"object/authenticated/files/{key}").status_code in {400, 404}
    # a real PDF PUT as text/html would be served as a page on its preview URL: the bucket's
    # allowed_mime_types refuses the PUT, and confirm refuses anything that got through anyway
    for kind in ("text/html", "image/svg+xml"):
        started = begin(world, "legal1", "noc.pdf", 2048, task_id=case["task"], field="dd_report")
        assert started.status_code == 201, started.text
        sent = httpx.put(
            started.json()["upload_url"], content=pdf(2048), headers={"Content-Type": kind}
        )
        assert sent.status_code in {400, 415}, (kind, sent.status_code, sent.text)
        file_id = started.json()["file_id"]
        refused = world.http.post(f"/app/files/{file_id}/confirm", headers=world.auth("legal1"))
        assert refused.status_code == 409, refused.text  # nothing arrived; the row stays pending

    big = begin(world, "legal1", "noc.pdf", 30 * MB, task_id=case["task"], field="dd_report")
    assert big.status_code == 422 and big.json()["detail"] == "The file is larger than 25 MB"
    wrong = begin(world, "legal1", "noc.exe", 1024, task_id=case["task"], field="dd_report")
    assert wrong.status_code == 422 and wrong.json()["detail"] == "Only PDF files go here"


def test_a_document_key_of_another_field_or_never_confirmed_is_refused(
    world: World, case: dict
) -> None:
    _, photo = upload(world, "legal1", "p.png", PNG, task_id=case["task"], field="dd_photo")
    pending = begin(world, "legal1", "dd.pdf", 2048, task_id=case["task"], field="dd_report")
    never = {"key": pending.json()["key"], "sha256": "0" * 64, "name": "dd.pdf"}
    plan = world.get("bd1", f"/app/cases/{case['code']}/files", field="site_plan")[0]
    ((plan_key,),) = vault_sql("pilot", "select key from app.files where id = %s", plan["id"])
    start_value = {"key": plan_key, "sha256": "0" * 64, "name": "plan.pdf"}
    for value in (photo.json(), never, start_value):
        headers = {**world.auth("legal1"), "Idempotency-Key": str(uuid.uuid4())}
        sent = world.http.post(
            f"/app/tasks/{case['task']}/submit",
            json={"values": {"dd_report": value}},
            headers=headers,
        )
        assert sent.status_code == 422, sent.text
        assert sent.json()["errors"] == [
            {"path": "/dd_report", "message": "Not a file uploaded to this field"}
        ]


def test_a_slot_hidden_from_the_users_level_issues_no_url(world: World, case: dict) -> None:
    hidden = begin(world, "legal1", "p.pdf", 2048, task_id=case["task"], field="dd_partner_report")
    assert hidden.status_code == 404
    # Legal L2 can see the field: give it a file, as if their own form had taken one
    key = f"cases/{case['code']}/legal_dd_checklist/dd_partner_report/{uuid.uuid4()}-p.pdf"
    data = pdf(2048)
    put = storage(
        "POST", f"object/files/{key}", content=data, headers={"Content-Type": "application/pdf"}
    )
    assert put.status_code == 200, put.text
    ((file_id,),) = vault_sql(
        "pilot",
        "insert into app.files (case_id, flow_key, task_def_key, field, key, name, size_bytes,"
        " sha256, version, status, uploaded_by, confirmed_at) values (%s, 'store_launch',"
        " 'legal_dd_checklist', 'dd_partner_report', %s, 'p.pdf', %s, %s, 1, 'confirmed', %s,"
        " now()) returning id",
        case["id"],
        key,
        len(data),
        "0" * 64,
        world.users["legal2"],
    )
    path = f"/app/cases/{case['code']}/files"
    l1 = world.auth("legal1")
    assert world.http.get(f"/app/files/{file_id}/download", headers=l1).status_code == 404
    assert (
        world.http.get(path, params={"field": "dd_partner_report"}, headers=l1).status_code == 404
    )
    assert "dd_partner_report" not in {f["field"] for f in world.get("legal1", path)}
    assert world.get("legal2", f"/app/files/{file_id}/download")["url"]  # positive control
    # nor does the search on Home name it to them; the people of a case they see, it does
    assert world.get("legal1", "/app/search", q="partner report")["documents"] == []
    [found] = world.get("legal2", "/app/search", q="report PARTNER")["documents"]
    assert (found["id"], found["label"], found["case_code"]) == (
        str(file_id),
        "Partner report",
        case["code"],
    )
    assert [p["name"] for p in world.get("legal1", "/app/search", q="bd1")["people"]] == ["Bd1"]
    named = world.get("legal1", "/app/search", q=case["code"].lower())["cases"]
    assert [(c["code"], c["title"]) for c in named] == [(case["code"], found["case_title"])]


def confirmed_value(w: World, user: str, name: str, data: bytes, **slot: str) -> dict[str, Any]:
    _, confirmed = upload(w, user, name, data, **slot)
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.json()


def test_an_upload_the_cleanup_removes_after_validation_fails_the_submit_before_operaton(
    world: World, case: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#178: the storage cleanup deletes an old unsubmitted upload between submit's validation
    and the insert of its submission. The submit is 409 and the task stays open, so the case
    never holds a value whose file is gone."""
    slot = {"task_id": case["task"], "field": "dd_report"}
    value = confirmed_value(world, "legal1", "raced.pdf", pdf(2048), **slot)
    validate = tasks._validate

    def validate_then_clean(*args: Any, **kwargs: Any) -> None:
        validate(*args, **kwargs)
        vault_sql("pilot", "delete from app.files where key = %s", value["key"])  # the cleanup

    monkeypatch.setattr(tasks, "_validate", validate_then_clean)
    headers = {**world.auth("legal1"), "Idempotency-Key": str(uuid.uuid4())}
    sent = world.http.post(
        f"/app/tasks/{case['task']}/submit", json={"values": {"dd_report": value}}, headers=headers
    )
    assert sent.status_code == 409, sent.text
    assert sent.json()["detail"] == tasks.FILE_GONE
    assert task_id(world, "legal1", case["code"]) == case["task"]  # still open in Operaton
    submitted = "select count(*) from app.submissions where operaton_task_id = %s"
    assert vault_sql("pilot", submitted, case["task"]) == [(0,)]


def test_a_pdf_uploads_confirms_and_submits_as_its_value(world: World, case: dict) -> None:
    """Fire NOC's rule: a 2 MB PDF; the stored value is `{key, sha256, name}`, app.files has the
    key, size and sha256 and no URL, and the case lists version 1. An upload replaced before the
    submit (confirmed, never submitted) gets no version and lists nowhere."""
    slot = {"task_id": case["task"]}
    draft_id, draft = upload(world, "legal1", "draft.pdf", pdf(4096), field="dd_report", **slot)
    assert draft.status_code == 200, draft.text
    # not the case's until submitted: only its uploader can open it
    assert world.get("legal1", f"/app/files/{draft_id}/download")["url"]
    other = world.http.get(f"/app/files/{draft_id}/download", headers=world.auth("legal2"))
    assert other.status_code == 404

    data = pdf(2 * MB)
    file_id, confirmed = upload(world, "legal1", "Fire NOC.pdf", data, field="dd_report", **slot)
    assert confirmed.status_code == 200, confirmed.text
    value = confirmed.json()
    assert set(value) == {"key", "sha256", "name"} and value["name"] == "Fire NOC.pdf"
    assert value["key"].startswith(f"cases/{case['code']}/legal_dd_checklist/dd_report/")
    row = vault_sql("pilot", "select to_jsonb(f) from app.files f where id = %s", file_id)[0][0]
    assert (row["key"], row["size_bytes"], row["status"]) == (value["key"], 2 * MB, "confirmed")
    assert row["sha256"] == value["sha256"] and row["content_type"] == "application/pdf"
    assert row["version"] is None  # until the submit
    assert not any("http" in str(v) for v in row.values())
    annex = confirmed_value(world, "legal1", "annex-1.pdf", pdf(1024), field="dd_annexure", **slot)
    photo = confirmed_value(world, "legal1", "photo-1.png", PNG, field="dd_photo", **slot)

    values = {"dd_report": value, "dd_annexure": annex, "dd_photo": photo}
    world.do("legal1", "legal_dd_checklist", case["code"], values=values)
    ((stored,),) = vault_sql(
        "pilot",
        "select value from app.case_values where case_id = %s and field = 'dd_report'",
        case["id"],
    )
    assert stored == value
    path = f"/app/cases/{case['code']}/files"
    listed = world.get("legal1", path, field="dd_report")
    assert [(f["version"], f["name"]) for f in listed] == [(1, "Fire NOC.pdf")]
    photos = world.get("legal1", path, field="dd_photo")  # p.png, never submitted, isn't there
    assert [(f["version"], f["name"]) for f in photos] == [(1, "photo-1.png")]


def test_kept_versions_list_newest_first_each_downloadable_else_only_the_latest(
    world: World, case: dict
) -> None:
    """The verdict (Legal L2) submits the annexure and the photo again: the annexure keeps both
    versions, the photo's rule shows only the latest."""
    verdict = {"task_id": task_id(world, "legal2", case["code"], "legal_dd_verdict")}
    data = pdf(2048)
    values = {
        "dd_annexure": confirmed_value(
            world, "legal2", "annex-2.pdf", data, field="dd_annexure", **verdict
        ),
        "dd_photo": confirmed_value(
            world, "legal2", "photo-2.png", PNG, field="dd_photo", **verdict
        ),
    }
    world.do("legal2", "legal_dd_verdict", case["code"], values=values, outcome="positive")
    path = f"/app/cases/{case['code']}/files"
    annex = world.get("legal1", path, field="dd_annexure")
    assert [(f["version"], f["name"]) for f in annex] == [(2, "annex-2.pdf"), (1, "annex-1.pdf")]
    sent = {"annex-1.pdf": pdf(1024), "annex-2.pdf": data}
    for f in annex:
        signed = world.get("legal1", f"/app/files/{f['id']}/download", attachment="true")
        got = httpx.get(signed["url"])
        assert got.status_code == 200 and got.content == sent[f["name"]]
        assert f["name"] in got.headers["content-disposition"]
    photos = world.get("legal1", path, field="dd_photo")
    assert [(f["version"], f["name"]) for f in photos] == [(2, "photo-2.png")]


def test_a_signed_download_url_stops_working_after_60_seconds(world: World, case: dict) -> None:
    newest = world.get("legal1", f"/app/cases/{case['code']}/files", field="dd_annexure")[0]
    signed = world.get("legal1", f"/app/files/{newest['id']}/download")
    assert httpx.get(signed["url"]).status_code == 200
    time.sleep(61)
    assert httpx.get(signed["url"]).status_code != 200


def test_a_second_put_to_the_same_signed_url_is_refused_and_the_first_file_stays(
    world: World,
) -> None:
    """#185: signed uploads never upsert. Whoever holds the URL can't swap the object after it
    arrived (and after confirm checked and hashed it): Storage refuses the second PUT. A start
    form's slot, so no task has to be open."""
    started = begin(world, "bd1", "first.pdf", 4096, flow="store_launch", field="site_plan")
    assert started.status_code == 201, started.text
    url, file_id = started.json()["upload_url"], started.json()["file_id"]
    first, second = pdf(4096), b"%PDF-" + b"x" * 4091
    kind = {"Content-Type": "application/pdf"}
    assert httpx.put(url, content=first, headers=kind).status_code == 200
    again = httpx.put(url, content=second, headers=kind)
    # refused because the object exists, not for another reason (an expired or bad token)
    assert again.status_code in (400, 409), again.text
    assert "already exists" in again.text, again.text
    confirmed = world.http.post(f"/app/files/{file_id}/confirm", headers=world.auth("bd1"))
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["sha256"] == hashlib.sha256(first).hexdigest()


Send = Callable[[str, str, dict[str, Any]], httpx.Response]


def asked_a_colleague(world: World) -> tuple[str, str, str, Send]:
    """A case at Legal's DD, which legal1 holds and asked legal2 to help with: its code, its id,
    the step and how a user sends something to it."""
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": START}, headers=world.auth("bd1")
    )
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    for user, task, body in TO_LEGAL_FROM_L1:
        world.do(user, task, code, **body)
    tid = task_id(world, "legal1", code)

    def send(user: str, path: str, body: dict[str, Any]) -> httpx.Response:
        headers = {**world.auth(user), "Idempotency-Key": str(uuid.uuid4())}
        return world.http.post(f"/app/tasks/{tid}/{path}", json=body, headers=headers)

    assert send("legal1", "claim", {}).status_code == 200
    asked = send("legal1", "delegate", {"to": str(world.users["legal2"])})
    assert asked.status_code == 200, asked.text
    return code, started.json()["id"], tid, send


def kept_after_two_days(world: World, *keys: str) -> set[str]:
    """Which of these uploads the storage cleanup leaves, once they are two days old."""
    vault_sql(
        "pilot",
        "update app.files set created_at = now() - interval '2 days' where key = any(%s)",
        list(keys),
    )
    done = asyncio.run(storage_cleanup.clean_all(world.slug))[world.slug]
    assert not done["error"], done
    found = vault_sql("pilot", "select key from app.files where key = any(%s)", list(keys))
    return {key for (key,) in found}


def test_a_colleagues_uploads_go_in_with_the_owners_submit(world: World) -> None:
    """Asking a colleague (#232): the files of their answer are the owner's to submit, and the
    storage cleanup keeps them until then; a file they replaced before answering is neither, also
    when they write its key in a note."""
    code, _, tid, send = asked_a_colleague(world)
    slot = {"task_id": tid, "field": "dd_report"}
    replaced = confirmed_value(world, "legal2", "replaced.pdf", pdf(1024), **slot)
    answer = confirmed_value(world, "legal2", "answer.pdf", pdf(2048), **slot)
    note = f"Not this one: {json.dumps(replaced)}"
    answered = send("legal2", "submit", {"values": {"dd_report": answer, "dd_notes": note}})
    assert answered.status_code == 200 and answered.json()["status"] == "resolved", answered.text
    prefill = world.get("legal1", f"/app/tasks/{tid}")["prefill"]
    assert (prefill["dd_report"], prefill["dd_notes"]) == (answer, note)

    refused = send("legal1", "submit", {"values": {"dd_report": replaced}})
    assert refused.status_code == 422, refused.text  # never handed over
    assert kept_after_two_days(world, answer["key"], replaced["key"]) == {answer["key"]}

    sent = send("legal1", "submit", {"values": {"dd_report": answer}})
    assert sent.status_code == 200, sent.text
    listed = world.get("legal1", f"/app/cases/{code}/files", field="dd_report")
    assert [(v["version"], v["name"], v["uploaded_by"]) for v in listed] == [
        (1, "answer.pdf", str(world.users["legal2"]))
    ]


def test_a_colleagues_uploads_go_once_nobody_can_submit_them(world: World) -> None:
    """The case ended before the owner's submit: only a submission still being saved, here with a
    list of files, keeps the upload."""
    code, case_id, tid, send = asked_a_colleague(world)
    slot = {"task_id": tid, "field": "dd_report"}
    answer = confirmed_value(world, "legal2", "answer.pdf", pdf(2048), **slot)
    assert send("legal2", "submit", {"values": {"dd_report": answer}}).status_code == 200
    assert kept_after_two_days(world, answer["key"]) == {answer["key"]}
    with engine_client("pilot") as op:
        params = {"businessKey": code, "rootProcessInstances": "true"}
        for i in op.get("process-instance", params=params).json():
            assert op.delete(f"process-instance/{i['id']}").status_code == 204
    vault_sql(
        "pilot",
        "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
        " release_version, values, submitted_by, idempotency_key) select id,"
        " 'legal_dd_checklist', %s, 'zm:legal_dd_checklist', release_version, %s::jsonb, %s, %s"
        " from app.cases where id = %s",
        tid,
        json.dumps({"dd_report": [{"key": "another"}, answer]}),
        world.users["legal1"],
        str(uuid.uuid4()),
        case_id,
    )
    assert kept_after_two_days(world, answer["key"]) == {answer["key"]}
    vault_sql("pilot", "delete from app.submissions where operaton_task_id = %s", tid)
    assert kept_after_two_days(world, answer["key"]) == set()
    gone = storage("GET", f"object/authenticated/files/{answer['key']}")
    assert gone.status_code in {400, 404}


def test_an_answer_whose_upload_the_cleanup_just_removed_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cleanup ran after the answer was validated and before it was saved: the colleague
    uploads again, rather than hand the owner a file that is gone."""
    _, _, tid, send = asked_a_colleague(world)
    slot = {"task_id": tid, "field": "dd_report"}
    lost = confirmed_value(world, "legal2", "lost.pdf", pdf(1024), **slot)
    real = tasks.check

    async def check(*args: Any, **more: Any) -> Any:
        found = await real(*args, **more)
        vault_sql("pilot", "delete from app.files where key = %s", lost["key"])
        return found

    with monkeypatch.context() as mp:
        mp.setattr(tasks, "check", check)
        refused = send("legal2", "submit", {"values": {"dd_report": lost}})
    assert refused.status_code == 409 and refused.json()["detail"] == tasks.FILE_GONE, refused.text
    saved = "select values, resolved_at from app.task_delegations where operaton_task_id = %s"
    assert vault_sql("pilot", saved, tid) == [(None, None)]
    again = confirmed_value(world, "legal2", "again.pdf", pdf(1024), **slot)
    for user in ("legal2", "legal1"):  # the answer, then the owner's own submit
        sent = send(user, "submit", {"values": {"dd_report": again}})
        assert sent.status_code == 200, sent.text


def test_an_upload_saved_in_a_draft_is_the_next_holders_to_submit(world: World) -> None:
    """Issue 478: Legal 1 uploads, saves and releases; whoever takes the step next opens the file
    and submits it, the cleanup keeps it meanwhile, and `uploaded_by` stays Legal 1."""
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": START}, headers=world.auth("bd1")
    )
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    for user, task, body in TO_LEGAL_FROM_L1:
        world.do(user, task, code, **body)
    tid = task_id(world, "legal1", code)

    def send(user: str, method: str, path: str, body: dict[str, Any]) -> httpx.Response:
        headers = {**world.auth(user), "Idempotency-Key": str(uuid.uuid4())}
        return world.http.request(method, f"/app/tasks/{tid}/{path}", json=body, headers=headers)

    assert send("legal1", "POST", "claim", {}).status_code == 200
    slot = {"task_id": tid, "field": "dd_report"}
    replaced = confirmed_value(world, "legal1", "replaced.pdf", pdf(1024), **slot)
    kept = confirmed_value(world, "legal1", "kept.pdf", pdf(2048), **slot)
    for version, value in enumerate((replaced, kept)):
        body = {"values": {"dd_report": value}, "version": version}
        saved = send("legal1", "PATCH", "draft", body)
        assert saved.status_code == 200, saved.text
    assert send("legal1", "POST", "unclaim", {}).status_code == 200
    vault_sql(
        "pilot",
        "update app.files set created_at = now() - interval '2 days' where key = any(%s)",
        [kept["key"], replaced["key"]],
    )
    asyncio.run(storage_cleanup.clean_all(world.slug))
    of_case = "select key from app.files where case_id = %s and field = 'dd_report'"
    assert vault_sql("pilot", of_case, started.json()["id"]) == [(kept["key"],)]

    # the seeded workspace has one Legal L1, so the next holder is handed the step in the engine
    with engine_client("pilot") as op:
        assigned = op.post(f"task/{tid}/assignee", json={"userId": str(world.users["legal2"])})
        assert assigned.status_code == 204, assigned.text
    mine = world.get("legal2", f"/app/tasks/{tid}")
    assert mine["prefill"]["dd_report"] == kept
    (file,) = mine["draft"]["files"]
    signed = world.get("legal2", f"/app/files/{file['id']}/download", attachment="true")
    assert httpx.get(signed["url"]).content == pdf(2048)
    sent = send("legal2", "POST", "submit", {"values": {"dd_report": kept}})
    assert sent.status_code == 200, sent.text
    listed = world.get("legal2", f"/app/cases/{code}/files", field="dd_report")
    assert [(v["version"], v["name"], v["uploaded_by"]) for v in listed] == [
        (1, "kept.pdf", str(world.users["legal1"]))
    ]
    assert vault_sql(
        "pilot", "select ended_at is not null from app.step_drafts where operaton_task_id = %s", tid
    ) == [(True,)]


def test_a_file_the_start_form_hides_opens_only_from_a_step_that_shows_it(world: World) -> None:
    """Issue 804: BD's survey, which Legal's DD shows. Legal 1 is offered the step, takes it and
    asks Legal 2, who reads it all along; the case itself never shows Legal the file."""
    survey = confirmed_value(
        world, "bd1", "survey.pdf", pdf(2048), flow="store_launch", field="survey"
    )
    started = world.http.post(
        "/app/cases",
        json={"flow": "store_launch", "values": {**START, "survey": survey}},
        headers=world.auth("bd1"),
    )
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    for user, task, body in TO_LEGAL_FROM_L1:
        world.do(user, task, code, **body)
    tid = task_id(world, "legal1", code)
    path = f"/app/cases/{code}/files"
    [listed] = world.get("bd1", path, field="survey")
    file = f"/app/files/{listed['id']}/download"

    def opens(user: str, **step: str) -> tuple[int, int]:
        """What listing its versions, and downloading it, answer."""
        headers = world.auth(user)
        versions = world.http.get(path, params={"field": "survey", **step}, headers=headers)
        return versions.status_code, world.http.get(file, params=step, headers=headers).status_code

    def send(user: str, action: str, body: dict[str, Any]) -> None:
        headers = {**world.auth(user), "Idempotency-Key": str(uuid.uuid4())}
        done = world.http.post(f"/app/tasks/{tid}/{action}", json=body, headers=headers)
        assert done.status_code == 200, done.text

    def on_the_case(user: str) -> list[bool]:
        case = world.get(user, f"/app/cases/{code}")
        found = world.get(user, "/app/search", q="survey")["documents"]
        return [
            "survey" in {f["field"] for f in world.get(user, path)},
            "survey" in case["fields"] or "survey.pdf" in json.dumps(case),
            code in {d["case_code"] for d in found},
        ]

    assert opens("bd1") == opens("bd2") == (200, 200) and on_the_case("bd1") == [True] * 3
    for user in ("legal1", "legal2"):
        assert on_the_case(user) == [False] * 3, user
        assert opens(user) == opens(user, task_id="guessed") == (404, 404), user
        assert opens(user, task_id=tid) == (200, 200), user  # offered it, or reads it
    send("legal1", "claim", {})
    assert opens("legal1", task_id=tid) == opens("legal2", task_id=tid) == (200, 200)
    send("legal1", "delegate", {"to": str(world.users["legal2"])})
    assert opens("legal2", task_id=tid) == (200, 200)
    # Legal 1 sees only their own cases: this one, file or not, is Legal 2's until the answer
    page = world.http.get(f"/app/cases/{code}", headers=world.auth("legal1"))
    assert page.status_code == 404 and opens("legal1", task_id=tid) == (404, 404)
    refused = world.http.get(file, params={"task_id": "x"}, headers=world.auth("legal2"))
    assert refused.json()["detail"] == "No such file"
    send("legal2", "submit", {"values": {}})
    assert opens("legal1", task_id=tid) == (200, 200)
    report = confirmed_value(world, "legal1", "dd.pdf", pdf(1024), task_id=tid, field="dd_report")
    send("legal1", "submit", {"values": {"dd_report": report}})
    assert opens("legal1", task_id=tid) == (404, 404)  # the step is done


def test_a_client_admin_sees_who_opened_a_file(world: World) -> None:
    """Issue 804: once in 5 minutes for each person, for 12 months."""
    plan = {"flow": "store_launch", "field": "site_plan"}
    value = confirmed_value(world, "bd1", "plan.pdf", pdf(2048), **plan)
    started = world.http.post(
        "/app/cases",
        json={"flow": "store_launch", "values": {**START, "site_plan": value}},
        headers=world.auth("bd1"),
    )
    assert started.status_code == 201, started.text
    path = f"/app/cases/{started.json()['code']}/files"
    [listed] = world.get("bd1", path)
    file = f"/app/files/{listed['id']}/download"

    def seen() -> list[tuple[str, str]] | None:
        [found] = world.get("bd2", path)
        opens = found["opens"]
        return None if opens is None else [(o["name"], o["kind"]) for o in opens]

    def age(by: str) -> None:
        sql = "update app.file_opens set opened_at = opened_at - %s::interval where file_id = %s"
        vault_sql("pilot", sql, by, listed["id"])

    assert seen() is None  # BD L2 is no client admin
    admin = "update app.users set is_client_admin = %s where id = %s"
    vault_sql("pilot", admin, True, world.users["bd2"])
    try:
        assert seen() == []
        world.get("bd1", file)
        assert seen() == [("Bd1", "preview")]
        world.get("bd1", file, attachment="true")
        world.get("bd1", file)
        assert seen() == [("Bd1", "download")]
        world.get("bd2", file)
        assert seen() == [("Bd2", "preview"), ("Bd1", "download")]
        age("6 minutes")
        world.get("bd1", file)
        assert seen() == [("Bd1", "preview"), ("Bd2", "preview"), ("Bd1", "download")]
        age("1 year")
        assert seen() == []
        kept = "select count(*) from app.file_opens where file_id = %s"
        assert vault_sql("pilot", kept, listed["id"]) == [(3,)]
        asyncio.run(storage_cleanup.clean_all(world.slug))
        assert vault_sql("pilot", kept, listed["id"]) == [(0,)]
        # a line that can't be written never keeps the file shut
        vault_sql("pilot", "alter table app.file_opens rename to file_opens_away")
        try:
            assert world.get("bd1", file)["url"]
        finally:
            vault_sql("pilot", "alter table app.file_opens_away rename to file_opens")
    finally:
        vault_sql("pilot", admin, False, world.users["bd2"])


def test_the_storage_cleanup_keeps_committed_versions_and_removes_the_rest(
    world: World, case: dict
) -> None:
    """#178, last as it deletes the case: a pending upload older than a day goes with its
    object, one a minute old stays; a day later every upload nothing committed (or holds, as a
    stuck submission does) goes, and so do objects no row references; committed versions of any
    age stay until their case is deleted.
    `now` stands in for the clock: Storage keeps each object's own creation time."""

    def clean(days: int = 0) -> Counter[str]:
        now = datetime.now(UTC) + timedelta(days=days)
        return asyncio.run(storage_cleanup.clean_all(world.slug, now))[world.slug]

    def stored(key: str) -> bool:
        return storage("GET", f"object/authenticated/files/{key}").status_code == 200

    sent = {}
    for name in ("stale.pdf", "fresh.pdf"):  # PUT, never confirmed
        started = begin(world, "bd1", name, 2048, flow="store_launch", field="site_plan")
        assert started.status_code == 201, started.text
        put = httpx.put(
            started.json()["upload_url"],
            content=pdf(2048),
            headers={"Content-Type": "application/pdf"},
        )
        assert put.status_code == 200, put.text
        sent[name] = started.json()
    stale, fresh = sent["stale.pdf"], sent["fresh.pdf"]
    vault_sql(
        "pilot",
        "update app.files set created_at = now() - interval '2 days' where id = %s",
        stale["file_id"],
    )
    mine = "select key from app.files where case_id = %s and version > 0"
    committed = [k for (k,) in vault_sql("pilot", mine, case["id"])]
    vault_sql(  # committed versions of any age stay (S3-D1)
        "pilot",
        "update app.files set created_at = now() - interval '1 year' where key = any(%s)",
        committed,
    )
    orphan = f"cases/{case['code']}/x/y/{uuid.uuid4()}-orphan.pdf"  # written outside the API
    planted = storage(
        "POST", f"object/files/{orphan}", content=pdf(1024), headers={"Content-Type": OCTET}
    )
    assert planted.status_code == 200, planted.text

    done = clean()
    assert (done["pending"], done["objects"]) == (1, 1), done
    ids = {str(i) for (i,) in vault_sql("pilot", "select id from app.files")}
    assert stale["file_id"] not in ids and fresh["file_id"] in ids
    assert not stored(stale["key"])
    assert stored(fresh["key"]) and stored(orphan)  # a minute old: in flight, for all we know

    # A submit is recording a submission that holds an old upload, as tasks._hold does: the lock
    # held shared, the transaction still open. The cleanup waits for it and then keeps the
    # upload, which the submission's commit (or the reconciler's) versions.
    ((held, field),) = vault_sql(
        "pilot",
        "select key, field from app.files where status = 'confirmed' and version is null"
        " and case_id = %s order by created_at limit 1",
        case["id"],
    )
    stuck = str(uuid.uuid4())
    result: dict[str, Any] = {}

    def cleaning() -> None:
        try:
            result["done"] = clean(days=2)
        except Exception as e:  # reported below, in the test's thread
            result["error"] = e

    with psycopg.connect(
        f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    ) as tx:
        tx.execute("select pg_advisory_xact_lock_shared(hashtext(%s))", (tasks.FILES_LOCK,))
        tx.execute(
            "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
            " release_version, values, submitted_by, idempotency_key) select id,"
            " 'legal_dd_checklist', %s, 'zm:legal_dd_checklist', release_version,"
            " jsonb_build_object(%s::text, jsonb_build_object('key', %s::text)), %s, %s"
            " from app.cases where id = %s",
            (stuck, field, held, world.users["legal1"], stuck, case["id"]),
        )
        thread = threading.Thread(target=cleaning)
        thread.start()
        thread.join(3)
        assert thread.is_alive(), result  # waiting for the submit to finish recording
        tx.commit()
    thread.join(60)
    assert "error" not in result and not thread.is_alive(), result
    done = result["done"]
    assert done["unclaimed"] >= 1 and done["orphans"] >= 1, done
    unversioned = vault_sql("pilot", "select key from app.files where version is null")
    assert unversioned == [(held,)] and stored(held)
    assert not stored(fresh["key"]) and not stored(orphan)
    vault_sql(
        "pilot", "update app.submissions set status = 'failed' where idempotency_key = %s", stuck
    )
    assert clean(days=2)["unclaimed"] == 1 and not stored(held)
    left = [
        k for (k,) in vault_sql("pilot", "select key from app.files where case_id = %s", case["id"])
    ]
    assert sorted(left) == sorted(committed) and all(stored(k) for k in committed)

    # delete the case as a whole: its process instance first, so none is left running
    ((instance,),) = vault_sql(
        "pilot", "select process_instance_id from app.cases where id = %s", case["id"]
    )
    with engine_client("pilot") as op:
        assert op.delete(f"process-instance/{instance}").status_code in (204, 404)
    vault_sql("pilot", "delete from app.cases where id = %s", case["id"])  # its rows cascade
    assert clean(days=2)["orphans"] == len(committed)
    listed = storage("POST", "object/list-v2/files", json={"prefix": f"cases/{case['code']}/"})
    assert listed.status_code == 200 and listed.json()["objects"] == []
    assert not any(stored(k) for k in committed)
    assert not any(clean(days=2).values())  # safe to run again

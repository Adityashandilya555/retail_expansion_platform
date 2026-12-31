"""Migration decisions and moving a running case, through the API (#66): `pytest -m integration`
after dev-up.sh.

v1 is published and a site started on it waits at its site details. v2 relabels and retypes
`carpet_area` (number → currency, which publish refuses until the owner confirms it) and makes
two fields required: `dd_notes` for running sites too, `cr_details` for new sites only. The impact
screen lists the site as moving cleanly, with the one field it will be asked for; the owner moves
it, Operaton's batches run, and the site's open step then shows v2's form.
"""

import asyncio
import json
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import migration, release_change
from zm_api.users import seed_users

from .test_publish import engine_client, vault_sql
from .test_publish_flow import V1_LABEL, V2_LABEL, Site, draft, env, site  # noqa: F401 (fixtures)
from .test_tasks import Stack
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration


@pytest.fixture
def moving(site: Site) -> Iterator[Site]:  # noqa: F811 (the fixture it wraps)
    yield site
    # before `site` clears the releases these refer to
    vault_sql("pilot", "delete from app.case_migrations")
    vault_sql("pilot", "delete from app.field_decisions")


def v2() -> str:
    doc = json.loads(draft(V2_LABEL))
    doc["fields"]["carpet_area"]["type"] = "currency"
    doc["fields"]["dd_notes"]["required"] = True
    doc["fields"]["cr_details"]["required"] = True
    return json.dumps(doc)


def owner(s: Site, method: str, path: str, **kw: Any) -> Any:
    response = s.http.request(
        method, f"/owner/clients/{s.client_id}{path}", headers=s.as_owner(), **kw
    )
    return response


def site_details(s: Site, case: str) -> dict[str, Any]:
    task = s.task("bd1", "bd_site_details", case)
    detail = s.http.get(f"/app/tasks/{task['id']}", headers=s.as_user("bd1"))
    assert detail.status_code == 200, detail.text
    return detail.json()


def test_a_running_site_moves_to_the_newest_release_after_the_owners_decisions(
    moving: Site,
) -> None:
    s = moving
    assert s.publish()["version"] == 1
    old = s.start()
    s.shortlist(old["code"])
    assert s.carpet_area_label(old["code"]) == V1_LABEL

    # v2 retypes carpet_area: publish waits for the owner
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", v2())
    refused = owner(s, "POST", "/publish")
    assert refused.status_code == 422, refused.text
    assert [e["path"] for e in refused.json()["errors"]] == ["fields.carpet_area.type"]
    asked = owner(s, "GET", "/draft/decisions").json()
    assert [(d["field"], d["kind"], d["choice"]) for d in asked] == [
        ("carpet_area", "type", None),
        ("cr_details", "required", None),
        ("dd_notes", "required", None),
    ]
    for field, kind, choice in (
        ("carpet_area", "type", "keep_values"),
        ("dd_notes", "required", "running_cases"),
    ):
        put = owner(s, "PUT", f"/draft/decisions/{field}/{kind}", json={"choice": choice})
        assert put.status_code == 200, put.text
    assert owner(s, "GET", "/draft/validate").json() == []
    assert s.publish()["version"] == 2
    assert vault_sql("pilot", "select count(*) from app.field_decisions") == [(0,)]
    sql = "select workflow->'fields' from app.releases where version = 2"
    fields = vault_sql("pilot", sql)[0][0]
    assert "required_from_version" not in fields["dd_notes"]  # running sites too
    assert fields["cr_details"]["required_from_version"] == 2  # new sites only
    assert s.carpet_area_label(old["code"]) == V1_LABEL  # it stays on v1 until moved

    # the impact screen
    impact = owner(s, "GET", "/migration").json()
    assert impact["to_version"] == 2
    [group] = impact["releases"]
    [case] = group["cases"]
    assert (group["version"], case["code"], case["moves"]) == (1, old["code"], True)
    assert case["problems"] == []
    assert case["open_steps"] and case["stages"]
    dd_notes = matrix_retail()["fields"]["dd_notes"]["label"]
    assert case["notes"] == [f"{dd_notes} is now required: it is asked on its next form"]

    # the move
    body = {"from_version": 1, "codes": [old["code"]]}
    started = owner(s, "POST", "/migration", json=body)
    assert started.status_code == 201, started.text
    assert started.json()["status"] == "running"
    # nobody reads the moves: the next one records this one once Operaton's batches ran
    deadline = time.monotonic() + 90
    while True:
        again = owner(s, "POST", "/migration", json=body)
        assert again.status_code == 409, again.text  # one move at a time
        if "still running" not in again.json()["detail"] or time.monotonic() > deadline:
            break
        time.sleep(2)
    assert again.json()["detail"] == f"Not running on v1 any more: {old['code']}; look again"
    assert vault_sql("pilot", "select status, moved from app.case_migrations") == [("done", 1)]
    [move] = owner(s, "GET", "/migration/moves").json()
    assert (move["status"], move["moved"]) == ("done", 1), move

    sql = "select release_version, started_version from app.cases where code = %s"
    rows = vault_sql("pilot", sql, old["code"])
    assert rows == [(2, 1)]
    form = site_details(s, old["code"])["form"]["schema"]
    assert form["properties"]["carpet_area"]["title"] == V2_LABEL
    # #424: dd_notes is placed by a step still ahead of it, which asks for it: no missing details
    assert vault_sql("pilot", "select count(*) from app.missing_details") == [(0,)]
    assert owner(s, "GET", "/migration").json()["releases"] == []


# --- issue 333: running sites follow a publish ---------------------------------------------------


def worker_pass(s: Site) -> Counter[str]:
    """What the worker's reconcile pass does about moves: record the running one, then, with
    none running, carry out the open release change (issue 434)."""

    async def go() -> Counter[str]:
        async with Stack() as stack:
            ctx = await stack.ctx(s.slug)
            if await migration.settle(ctx):
                return Counter(move_running=1)
            return await release_change.carry_out(ctx)

    return asyncio.run(go())


def passes_until_done(s: Site, limit: float = 120) -> list[Counter[str]]:
    """Worker passes until the release change is done (`release_change_done`)."""
    seen: list[Counter[str]] = []
    deadline = time.monotonic() + limit
    while not seen or not seen[-1]["release_change_done"]:
        assert time.monotonic() < deadline, seen
        seen.append(worker_pass(s))
        if seen[-1]["move_running"]:
            time.sleep(2)
    return seen


def wait_for_operaton(s: Site, limit: float = 120) -> None:
    """Until Operaton ran every batch of the running move, without recording it: what happens
    between two of the worker's passes, a minute apart (RECONCILE_EVERY)."""
    (raw,) = vault_sql("pilot", "select batches from app.case_migrations where status = 'running'")[
        0
    ]
    pending = [migration.Batch(**b) for b in raw]
    deadline = time.monotonic() + limit

    async def poll() -> list[migration.Batch]:
        async with Stack() as stack:
            ctx = await stack.ctx(s.slug)
            return [await migration._poll(ctx.operaton, b) for b in pending]

    while not all(b.finished for b in pending):
        assert time.monotonic() < deadline, pending
        time.sleep(1)
        pending = asyncio.run(poll())


def publish_with(s: Site, body: dict[str, Any] | None) -> dict[str, Any]:
    response = owner(s, "POST", "/publish", **({} if body is None else {"json": body}))
    assert response.status_code == 200, response.text
    return response.json()


def release_of(code: str) -> int:
    sql = "select release_version from app.cases where code = %s"
    return vault_sql("pilot", sql, code)[0][0]


def without_review_with_fire_noc(label: str) -> str:
    """v2: BD qualification drops Review site draft and starts with a new Fire NOC upload."""
    doc = json.loads(draft(label))
    bd = doc["flows"][0]["stages"][0]
    bd["tasks"] = [
        {
            "id": "bd_fire_noc",
            "name": "Fire NOC upload",
            "performer": {"department": "bd", "level": 1},
        },
        *[t for t in bd["tasks"] if t["id"] != "bd_review_draft"],
    ]
    return json.dumps(doc)


def test_running_sites_follow_a_publish_with_the_box_checked(moving: Site) -> None:
    """Three sites on v1, one still at Review site draft, which v2 drops: published with "Move
    running sites", the other two are on v2 within the worker's passes, with v2's forms and the
    new step before theirs listed as skipped; the third stays, listed with its problem."""
    s = moving
    assert s.publish()["version"] == 1
    a, b, stuck = (s.start()["code"] for _ in range(3))
    s.shortlist(a)
    s.shortlist(b)

    vault_sql(
        "pilot",
        "update app.drafts set workflow = %s::jsonb",
        without_review_with_fire_noc(V2_LABEL),
    )
    assert publish_with(s, {"move_running": True})["version"] == 2
    assert vault_sql(
        "pilot", "select version, move_running from app.releases order by version"
    ) == [
        (1, False),
        (2, True),
    ]
    # issue 434: the publish opened a release change with the defaults
    sql = "select to_version, started_as, status from app.release_changes"
    assert vault_sql("pilot", sql) == [(2, None, "open")]
    # pass 1 starts the move; Operaton runs it before pass 2, which records it and finds
    # nothing more to move now: both sites are on v2 within two passes; the third waits until
    # it is past Review site draft, so the change stays open and looks again in 10 minutes
    assert worker_pass(s) == Counter(release_change_moving=2)
    wait_for_operaton(s)
    assert worker_pass(s) == Counter(release_change_later=1)
    assert (release_of(a), release_of(b), release_of(stuck)) == (2, 2, 1)
    for moved in (a, b):
        form = site_details(s, moved)["form"]["schema"]["properties"]["carpet_area"]
        assert form["title"] == V2_LABEL, moved
    assert vault_sql("pilot", "select status from app.release_changes") == [("open",)]

    [move] = owner(s, "GET", "/migration/moves").json()
    assert (move["from_version"], move["status"], move["moved"]) == (1, "done", 2)
    assert move["started_by"] is None  # "Moved automatically on publish"
    assert move["change_by"] == "publish"
    fire_noc = {
        "stage": "bd_qualification",
        "stage_name": "BD - Site qualification",
        "task": "bd_fire_noc",
        "name": "Fire NOC upload",
        "would_run": True,  # issue 366: its own rules would run it on the case's values now
    }
    assert move["skipped"] == {a: [fire_noc], b: [fire_noc]}
    stored = vault_sql("pilot", "select skipped from app.case_migrations")[0][0]
    assert stored == move["skipped"]

    [group] = owner(s, "GET", "/migration").json()["releases"]
    [left] = group["cases"]
    assert (left["code"], left["moves"]) == (stuck, False)
    assert left["problems"] == ["Review site draft isn't in v2"]
    assert left["blocked"] == "later"
    assert worker_pass(s) == Counter()  # not due for 10 minutes: no impact computed


def test_the_oldest_release_moves_first_and_no_body_moves_nothing(moving: Site) -> None:
    """A publish with no body moves nothing; v3 published with the box checked moves v1's site
    first, then v2's, one move at a time, then stops."""
    s = moving
    assert s.publish()["version"] == 1
    on_v1 = s.start()["code"]
    s.shortlist(on_v1)

    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", draft(V2_LABEL))
    assert publish_with(s, None)["version"] == 2
    assert worker_pass(s) == Counter()
    assert release_of(on_v1) == 1
    on_v2 = s.start()["code"]
    s.shortlist(on_v2)

    vault_sql(
        "pilot", "update app.drafts set workflow = %s::jsonb", draft("Carpet area v3 (sq ft)")
    )
    assert publish_with(s, {"move_running": True})["version"] == 3
    seen = passes_until_done(s)
    assert [c for c in seen if c["release_change_moving"]] == [Counter(release_change_moving=1)] * 2
    sql = "select from_version, to_version, started_by from app.case_migrations order by started_at"
    assert vault_sql("pilot", sql) == [(1, 3, None), (2, 3, None)]
    assert (release_of(on_v1), release_of(on_v2)) == (3, 3)
    sql = "select to_version, status from app.release_changes order by created_at"
    assert vault_sql("pilot", sql) == [(3, "done")]


# --- #424: missing details --------------------------------------------------------------------


def with_trade_licence(label: str) -> str:
    """v2: a Trade licence number on the start form, and Legal runs only once it is set: a site
    past its start form meets no form that asks for it."""
    doc = json.loads(draft(label))
    doc["fields"]["trade_licence_no"] = {
        "type": "text",
        "label": "Trade licence number",
        "required": True,
    }
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "trade_licence_no"}])
    legal = next(st for st in doc["flows"][0]["stages"] if st["key"] == "legal")
    legal["run_if"] = {"field": "trade_licence_no", "op": "is_set"}
    return json.dumps(doc)


def test_a_moved_site_is_asked_for_what_its_start_form_now_requires(moving: Site) -> None:
    """AC1-AC3 on the stack: the move opens one request, asked of the initiator only; a submit
    of the site's open step waits for it (a rule ahead reads it); filling it in writes the value
    and sets it on the running case, and the request leaves the inbox. An open request of before,
    for the step's button alone, makes room for it."""
    s = moving
    assert s.publish()["version"] == 1
    code = s.start()["code"]
    s.shortlist(code)
    vault_sql(
        "pilot",
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, flow_key, 'start', array['start_outcome'], 1 from app.cases where code = %s",
        code,
    )
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", with_trade_licence(V2_LABEL))
    put = owner(
        s, "PUT", "/draft/decisions/trade_licence_no/required", json={"choice": "running_cases"}
    )
    assert put.status_code == 200, put.text
    assert s.publish()["version"] == 2
    [group] = owner(s, "GET", "/migration").json()["releases"]
    [case] = group["cases"]
    assert case["notes"] == [
        "Trade licence number is now required: asked as missing details after the move"
    ]
    started = owner(s, "POST", "/migration", json={"from_version": 1, "codes": [code]})
    assert started.status_code == 201, started.text
    wait_for_operaton(s)
    worker_pass(s)  # records the move, and opens the request
    [(md_id, step, fields, status)] = vault_sql(
        "pilot", "select id, step, fields, status from app.missing_details"
    )
    assert (step, fields, status) == ("start", ["trade_licence_no"], "open")

    def asked_of(user: str) -> list[dict[str, Any]]:
        found = s.http.get("/app/tasks", params={"case": code}, headers=s.as_user(user))
        assert found.status_code == 200, found.text
        return [t for t in found.json() if t["kind"] == "missing_details"]

    [item] = asked_of("bd1")
    assert (item["id"], item["name"], item["release_version"]) == (
        str(md_id),
        "Trade licence number",
        2,
    )
    assert asked_of("bd2") == []
    assert s.http.get(f"/app/missing-details/{md_id}", headers=s.as_user("bd2")).status_code == 404

    task = s.task("bd1", "bd_site_details", code)

    def submit_step() -> Any:
        headers = s.as_user("bd1", **{"Idempotency-Key": str(uuid.uuid4())})
        return s.http.post(f"/app/tasks/{task['id']}/submit", json={}, headers=headers)

    refused = submit_step()
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "Fill in the missing details first: Trade licence number (asked of bd1)"
    )

    view = s.http.get(f"/app/missing-details/{md_id}", headers=s.as_user("bd1"))
    assert view.status_code == 200, view.text
    assert view.json()["form"]["schema"]["required"] == ["trade_licence_no"]
    body = {"values": {"trade_licence_no": "TL-42"}}
    filled = s.http.post(f"/app/missing-details/{md_id}", json=body, headers=s.as_user("bd1"))
    assert filled.status_code == 204, filled.text
    sql = "select field, value from app.case_values where missing_details_id = %s"
    assert vault_sql("pilot", sql, md_id) == [("trade_licence_no", "TL-42")]
    sql = "select process_instance_id from app.cases where code = %s"
    [(instance,)] = vault_sql("pilot", sql, code)
    with engine_client("pilot") as op:
        found = op.get(f"process-instance/{instance}/variables/trade_licence_no")
    assert found.json()["value"] == "TL-42", found.text
    assert asked_of("bd1") == []
    assert submit_step().status_code != 409  # its own form's checks now


def test_only_a_site_that_runs_asks_for_its_missing_details(moving: Site) -> None:
    """Issue 718: one that ended asks nobody, in no list or count; one that reopened or is on hold
    does. The site page says it is a request, and offers no step's buttons on it."""
    s = moving
    doc = json.loads(draft("Carpet area"))
    who = {"who": [{"initiator": True}]}
    doc["flows"][0]["controls"] = {"withdraw": who, "hold": who}
    doc["flows"][0]["escalate_to"] = [{"department": "bd", "level": 2}]
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
    s.publish()
    code = s.start()["code"]
    sql = (
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, flow_key, 'start', array['city'], 1 from app.cases where code = %s"
        " returning id"
    )
    [(md_id,)] = vault_sql("pilot", sql, code)

    def call(user: str, method: str, path: str, **body: Any) -> Any:
        headers = s.as_user(user, **{"Idempotency-Key": str(uuid.uuid4())})
        found = s.http.request(method, f"/app{path}", json=body or None, headers=headers)
        assert found.status_code == 200, found.text
        return found.json()

    def asks() -> bool:
        """Whether bd1 is asked: the inbox, the site page and both counts of it agree."""
        inbox = [t["id"] for t in call("bd1", "GET", f"/tasks?case={code}")]
        page = call("bd1", "GET", f"/cases/{code}")
        [row] = [c for c in call("bd1", "GET", "/cases") if c["code"] == code]
        gaps = [t for t in page["tasks"] if t["kind"] == "missing_details"]
        assert [t["id"] for t in gaps] == inbox and len(inbox) == page["my_tasks"]
        assert row["my_tasks"] == page["my_tasks"]
        assert not any(t["can_escalate"] or t["can_reassign"] for t in gaps)
        assert all(t["can_act"] for t in gaps) and inbox in ([], [str(md_id)])
        return bool(inbox)

    assert asks()
    task = s.task("bd2", "bd_review_draft", code)
    said = {"bd_review_draft_comment": "Too small"}
    call("bd2", "POST", f"/tasks/{task['id']}/submit", outcome="reject", values=said)
    assert not asks()
    again = {"action": "reopen", "stage": "bd_qualification", "reason": "He is back"}
    reopened = owner(s, "POST", f"/cases/{code}/repair", json=again)
    assert reopened.status_code == 200, reopened.text
    assert asks()
    call("bd1", "POST", f"/cases/{code}/hold", reason="Waiting")
    assert asks()
    call("bd1", "POST", f"/cases/{code}/withdraw", reason="Landlord backed out")
    assert not asks()


def test_an_ended_site_stays_in_the_list_of_whoever_was_asked_for_its_details(
    moving: Site,
) -> None:
    """Greptile on #841: the open request is all that makes the site theirs. It opens still, so it
    is listed still, with nothing to do."""
    s = moving
    s.publish()
    code = s.start()["code"]

    async def join() -> uuid.UUID:
        lena = {"email": "lena@publish-flow.test", "name": "Lena", "department": "legal"}
        async with Stack() as stack:  # Legal L1 sees their own sites only
            [seeded] = await seed_users(await stack.ctx(s.slug), [{**lena, "level": 1}])
        return seeded.id

    s.users["lena"] = lena = asyncio.run(join())

    def listed() -> list[tuple[str, int]]:
        found = s.http.get("/app/cases", headers=s.as_user("lena"))
        assert found.status_code == 200, found.text
        return [(c["code"], c["my_tasks"]) for c in found.json()]

    assert listed() == []
    vault_sql(
        "pilot",
        "insert into app.missing_details (case_id, flow, step, fields, release_version, assignee)"
        " select id, flow_key, 'start', array['city'], 1, %s from app.cases where code = %s",
        lena,
        code,
    )
    assert listed() == [(code, 1)]
    task = s.task("bd2", "bd_review_draft", code)
    said = {"outcome": "reject", "values": {"bd_review_draft_comment": "Too small"}}
    headers = s.as_user("bd2", **{"Idempotency-Key": str(uuid.uuid4())})
    done = s.http.post(f"/app/tasks/{task['id']}/submit", json=said, headers=headers)
    assert done.status_code == 200, done.text
    assert listed() == [(code, 0)]
    page = s.http.get(f"/app/cases/{code}", headers=s.as_user("lena"))
    assert page.status_code == 200 and page.json()["my_tasks"] == 0

"""Missing approvals in a flow with lanes, a list, forms and every way a step can end (issue 844):
where a case waits, whom it asks and what ends it. Needs the local stack (`-m integration`)."""

import copy
import json
import random
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from zm_api import migration, missing_approvals, overwrite_reviews, tasks
from zm_api.errors import ApiError

from .conftest import eventually, with_flow_pages
from .test_migration import moving, passes_until_done, publish_with, worker_pass  # noqa: F401
from .test_missing_approvals_integration import (
    as_app,
    closed,
    id_of,
    post,
    repaired,
    requests,
    stands_at,
    submit,
)
from .test_publish import engine_client, vault_sql
from .test_publish_flow import Site, env, site  # noqa: F401
from .test_tasks import seed_users

pytestmark = pytest.mark.integration

PEOPLE = {
    "lena": ("legal", 1),
    "lara": ("legal", 3),
    "lars": ("legal", 3),
    "paul": ("projects", 1),
    "boss": ("bd", 3),
}
CHECK = "check__appr_legal_L3"


def who(department: str, level: int = 1) -> dict[str, Any]:
    return {"department": department, "level": level}


def step(key: str, performer: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"id": key, "name": key.capitalize(), "performer": performer, **more}


def form(*fields: str) -> dict[str, Any]:
    rows = [[{"field": f}] for f in fields]
    return {"sections": [{"key": "s", "title": "S", "rows": rows}]}


def flow_doc() -> dict[str, Any]:
    """BD finds a site; then Legal checks it while Projects draws it; both done, Projects builds."""
    levels = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    stages = [
        ("find", "bd", [], [step("hunt", who("bd"), form="hunt")]),
        ("legal", "legal", ["find"], [step("check", who("legal"), form="check")]),
        ("design", "projects", ["find"], [step("draw", who("projects"))]),
        ("fitout", "projects", ["legal", "design"], [step("build", who("projects"))]),
    ]
    names = (("bd", "BD"), ("legal", "Legal"), ("projects", "Projects"))
    options = [{"id": "north", "label": "North shop"}, {"id": "south", "label": "South shop"}]
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {"departments": [{"key": k, "name": n, "levels": levels} for k, n in names]},
            "flows": [
                {
                    "key": "launch",
                    "name": "Launch",
                    "case_label": "Site",
                    "case_code": {"pattern": "L-{seq:4}"},
                    "start": {"performers": [who("bd")], "form": "start"},
                    "stages": [
                        {"key": k, "name": k.capitalize(), "department": d, "tasks": t}
                        | ({"after": a} if a else {})
                        for k, d, a, t in stages
                    ],
                }
            ],
            "fields": {
                "site_name": {"type": "text", "label": "Site name", "required": True},
                "shops": {"type": "multi_select", "label": "Shops", "options": options},
                "rent": {"type": "number", "label": "Rent"},
                "clean": {"type": "yes_no", "label": "Title is clean"},
                "opinion": {"type": "text", "label": "Legal opinion", "required": True},
                "permit": {"type": "text", "label": "Permit number", "required": True},
            },
            "forms": {
                "start": form("site_name", "shops"),
                "hunt": form("rent"),
                "check": form("clean"),
                "opinion": form("opinion"),
            },
        }
    )


def stage(doc: dict[str, Any], key: str) -> dict[str, Any]:
    return next(s for s in doc["flows"][0]["stages"] if s["key"] == key)


def approved(doc: dict[str, Any], link: dict[str, Any] | None = None, **more: Any) -> Any:
    """`doc` with Legal L3's approval of the check."""
    doc = copy.deepcopy(doc)
    [check] = [t for t in tasks.tasks_in(stage(doc, "legal")["tasks"]) if t["id"] == "check"]
    one = {"approver": who("legal", 3), **(link or {})}
    check["approval"] = {"chain": [one], **more}
    return doc


NEEDED = {"needed_by": ["fitout"]}


@pytest.fixture
def launch(moving: Site) -> Iterator[Site]:  # noqa: F811
    s = moving
    people = [
        {"email": f"{k}@publish-flow.test", "name": k, "department": d, "level": n}
        for k, (d, n) in PEOPLE.items()
    ]
    draft(flow_doc())
    # whoever an earlier test file left in the shared database could decide too
    ours = ("%@publish-flow.test",)
    aside = "update app.users set status = 'deactivated' where status = 'active' and not is_system"
    strangers = vault_sql("pilot", f"{aside} and email not like %s returning id", *ours)
    for one in as_app(s, lambda ctx: seed_users(ctx, people)):
        s.users[one.email.split("@")[0]] = one.id
    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", s.users["boss"])
    yield s
    back = "update app.users set status = 'active' where id = any(%s)"
    vault_sql("pilot", back, [i for (i,) in strangers])


def draft(doc: dict[str, Any]) -> None:
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))


def release(s: Site, doc: dict[str, Any], **body: Any) -> int:
    """Publishes `doc` and moves every site there."""
    draft(doc)
    version = publish_with(s, {"move_running": True, **body})["version"]
    until = time.monotonic() + 60
    while not (said := worker_pass(s))["release_change_done"]:
        assert time.monotonic() < until, vault_sql("pilot", "select * from app.release_changes")
        # a pass that couldn't move a site is tried again in ten minutes: not waited for here
        vault_sql("pilot", "update app.release_changes set next_check_at = now()")
        if said["release_change_failed"]:  # issue 721: a stage ended as it moved, so start it again
            url = f"/owner/clients/{s.client_id}/release-change"
            again = s.http.post(url, json={}, headers=s.as_owner())
            if "Nothing on an older release" in again.text:
                break
            assert again.status_code == 201, again.text
        time.sleep(0.2)
    return int(version)


def mine(s: Site, user: str, code: str) -> dict[str, str]:
    """The user's open work in the site: step key, or `?` for a missing approval -> task id."""
    found = s.http.get("/app/tasks", params={"case": code}, headers=s.as_user(user))
    assert found.status_code == 200, found.text
    return {
        "?" if t["kind"] == "missing_approval" else t["form_key"].removeprefix("zm:"): t["id"]
        for t in found.json()
    }


def do(s: Site, user: str, key: str, code: str, **body: Any) -> None:
    [task] = eventually(lambda: [v for k, v in mine(s, user, code).items() if k == key])
    done = submit(s, user, task, **body)
    assert done.status_code == 200, done.text


def started(s: Site, *shops: str) -> str:
    values = {"site_name": uuid.uuid4().hex, **({"shops": list(shops)} if shops else {})}
    answer = s.http.post(
        "/app/cases", json={"flow": "launch", "values": values}, headers=s.as_user("bd1")
    )
    assert answer.status_code == 201, answer.text
    code = str(answer.json()["code"])
    do(s, "bd1", "hunt", code, values={"rent": 5})
    return code


def checked(s: Site) -> str:
    """A site past Legal's check, with Projects drawing it."""
    code = started(s)
    do(s, "lena", "check", code, values={"clean": True})
    return code


def shown(s: Site, user: str, code: str) -> list[dict[str, Any]]:
    got = s.http.get(f"/app/cases/{code}/missing-approvals", headers=s.as_user(user))
    assert got.status_code == 200, got.text
    return list(got.json())


def locked(s: Site, user: str) -> list[dict[str, Any]]:
    got = s.http.get("/app/missing-approvals/waiting", headers=s.as_user(user))
    assert got.status_code == 200, got.text
    return list(got.json())


def waits(code: str) -> bool:
    return any(a.startswith("hold") for a in stands_at(code))


def status(code: str) -> str:
    sql = (
        "select v.text_ from operaton.act_hi_varinst v join app.cases c"
        " on c.process_instance_id = v.proc_inst_id_ where c.code = %s and v.name_ = 'case_status'"
    )
    return str(vault_sql("pilot", sql, code)[0][0])


def sweep(s: Site) -> Any:
    return as_app(s, missing_approvals.sweep)


def test_stages_beside_go_on_and_the_next_team_sees_whom_the_site_waits_for(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    [mark] = shown(s, "paul", code)
    # Legal's stage is over and Projects has the site: a client admin says who decides
    assert (mark["status"], mark["waiting"]) == ("to_choose", [])
    assert mark["waits_before"] == [
        {"stage": "fitout", "name": "Fitout", "after": ["legal", "design"]}
    ]
    assert "?" not in mine(s, "lara", code)
    do(s, "paul", "draw", code)  # the site waits, not Paul
    assert eventually(lambda: waits(code))
    [card] = locked(s, "paul")
    assert (card["case_code"], card["stage"], card["step"]) == (code, "Fitout", "Build")
    assert (card["needs"], card["asked"]) == (["Check: Legal L3 approval"], [])
    assert locked(s, "lena") == []
    [done] = post(s, "ask", ids=[id_of(code)]).json()
    assert done["problem"] is None
    assert locked(s, "paul")[0]["asked"] == ["Legal · L3"]
    [mark] = shown(s, "paul", code)
    assert (mark["status"], mark["asked"], mark["waiting"]) == ("open", ["Legal · L3"], ["Fitout"])
    do(s, "lars", "?", code, outcome="approve")
    assert (locked(s, "paul"), shown(s, "paul", code)) == ([], [])
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")
    assert sweep(s) == {}
    assert vault_sql("pilot", "select approvals_checked_at is not null from app.cases") == [(True,)]


def test_a_site_waits_at_its_end_when_no_stage_is_named(launch: Site) -> None:
    s = launch
    s.publish()
    code = started(s)  # still in Legal too
    other = checked(s)
    release(s, approved(flow_doc()))
    do(s, "lena", "check", code, values={"clean": True})
    do(s, "lara", CHECK, code, outcome="approve")  # the flow asks the one that wasn't past it
    for c in (code, other):
        do(s, "paul", "draw", c)
        do(s, "paul", "build", c)
    assert eventually(lambda: status(code) == "completed")
    assert eventually(lambda: waits(other))
    assert (status(other), shown(s, "paul", other)[0]["waiting"]) == ("open", ["Finish"])
    [done] = post(s, "waive", ids=[id_of(other)], reason="Legal agreed by mail").json()
    assert done["problem"] is None
    assert eventually(lambda: status(other) == "completed")
    [said] = shown(s, "paul", other)
    assert (said["status"], said["by_name"], said["text"]) == (
        "waived",
        "boss",
        "Legal agreed by mail",
    )


def test_the_approver_finds_opens_and_sends_it_as_any_step(launch: Site) -> None:
    """The very calls the app makes: My work, the site's page, the step, its two answers."""
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "ask", ids=[id_of(code)])
    me = s.as_user("lara")
    task = mine(s, "lara", code)["?"]
    shop = s.http.get(f"/app/cases/{code}", headers=me)
    assert shop.status_code == 200, shop.text
    [listed] = shop.json()["tasks"]
    assert (listed["id"], listed["kind"], listed["can_act"]) == (task, "missing_approval", True)
    page = s.http.get(f"/app/tasks/{task}", headers=me)
    assert page.status_code == 200, page.text
    detail = page.json()
    assert (detail["editable"], detail["task"]["kind"]) == (True, "missing_approval")
    assert detail["show"] == {"clean": True}
    asks = detail["form"]["schema"]["properties"]
    [answer] = [k for k, p in asks.items() if p.get("x-zm-type") == "outcome"]
    url, sends = f"/app/tasks/{task}/submit", {"values": {answer: "approve"}, "seen": {}}
    done = s.http.post(url, json=sends, headers={**me, "Idempotency-Key": uuid.uuid4().hex})
    assert done.status_code == 200, done.text
    assert "?" not in mine(s, "lara", code)
    after = s.http.get(f"/app/cases/{code}", headers=me).json()
    assert after["tasks"] == []
    assert "ask" in [e["action"] for e in after["events"]]  # the move, in its activity
    assert [d["task"] for d in after["history"]][-1:] == [CHECK]


def test_the_activity_says_who_refused_it_or_let_it_go_and_why(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "ask", ids=[id_of(code)])
    do(s, "lara", "?", code, outcome="refuse", comment="Rent is wrong")
    post(s, "waive", ids=[id_of(code)], reason="Checked on paper")
    events = s.http.get(f"/app/cases/{code}", headers=s.as_user("paul")).json()["events"]
    told = [(e["action"], e["label"], e["reason"]) for e in events if e["kind"] == "details"]
    name = "Check: Legal L3 approval"
    assert told == [("refused", name, "Rent is wrong"), ("waived", name, "Checked on paper")]


def test_an_approval_with_its_own_form_takes_its_answers(launch: Site) -> None:
    s = launch
    s.publish()
    code = started(s)
    do(s, "lena", "check", code, values={"clean": True})
    release(s, approved(flow_doc(), {**NEEDED, "form": "opinion"}))
    post(s, "ask", ids=[id_of(code)])
    task = mine(s, "lara", code)["?"]
    assert submit(s, "lara", task, outcome="approve").status_code == 422
    done = submit(s, "lara", task, outcome="approve", values={"opinion": "Fine"})
    assert done.status_code == 200, done.text
    sql = (
        "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'opinion'"
    )
    assert vault_sql("pilot", sql, code) == [("Fine",)]


def test_replacing_anothers_answer_there_says_why_and_is_looked_at(launch: Site) -> None:
    """Issue 644: a late approval is asked as a step is, and the reason it gives is taken."""
    s = launch
    s.publish()
    code = started(s)
    do(s, "lena", "check", code, values={"clean": True})
    doc = approved(flow_doc(), {**NEEDED, "form": "check"})
    stage(doc, "fitout")["run_if"] = {"field": "clean", "op": "eq", "value": True}
    release(s, doc)
    task = eventually(lambda: mine(s, "lara", code).get("?"))
    seen = s.http.get(f"/app/tasks/{task}", headers=s.as_user("lara")).json()["seen"]
    time.sleep(overwrite_reviews.SKEW.total_seconds() + 0.5)
    vault_sql(  # Lena's answer comes in while Lara has it open, as from a step beside it
        "pilot",
        "with s as (insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
        " release_version, values, submitted_by, idempotency_key, status) select id, 'beside', %s,"
        " 'beside', release_version, '{\"clean\": true}', %s, %s, 'committed' from app.cases"
        " where code = %s returning id, case_id, release_version)"
        " insert into app.case_values (case_id, field, value, release_version, submission_id)"
        " select case_id, 'clean', 'true', release_version, id from s",
        uuid.uuid4().hex, s.users["lena"], uuid.uuid4().hex, code,
    )  # fmt: skip
    body: dict[str, Any] = {"outcome": "approve", "values": {"clean": False}}
    refused = submit(s, "lara", task, seen=seen, **body)
    assert refused.status_code == 409, refused.text
    [changed] = refused.json()["changed"]
    assert changed["needs_reason"] is True
    seen["clean"] = changed["seen"]
    assert submit(s, "lara", task, seen=seen, **body).status_code == 409  # seen, without a word
    done = submit(s, "lara", task, seen=seen, replace_reason="The deed says so", **body)
    assert done.status_code == 200, done.text
    found = s.http.get("/app/admin/attention", headers=s.as_user("boss")).json()
    [review] = [i["overwrite"] for i in found if i["kind"] == "replaced"]
    assert (review["had"], review["value"], review["changed"]) == (True, False, False)
    assert (review["had_by_name"], review["by_name"]) == ("lena", "lara")
    assert review["reason"] == "The deed says so"
    told = vault_sql(
        "pilot", "select payload ->> 'user' from app.events e join app.cases c on c.id = e.case_id"
        " where e.kind = 'answer_replaced' and c.code = %s", code,
    )  # fmt: skip
    assert told == [(str(s.users["lena"]),)]


def test_a_detail_missing_too_is_named_and_comes_first(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    doc = approved(flow_doc(), NEEDED)
    doc["forms"]["check"] = form("clean", "permit")
    release(s, doc)
    post(s, "ask", ids=[id_of(code)])
    task = mine(s, "lara", code)["?"]
    early = submit(s, "lara", task, outcome="approve")
    assert early.status_code == 409 and "Permit number" in early.text
    page = s.http.get(f"/app/missing-approvals/{id_of(code)}", headers=s.as_user("lara")).json()
    assert page["owed"] in early.text and "asked of Legal · L1" in page["owed"]
    assert submit(s, "lara", task, outcome="refuse", comment="No permit").status_code == 200


def test_each_entry_of_a_list_is_shown_and_approved_at_once(launch: Site) -> None:
    s = launch
    doc = flow_doc()
    [check] = stage(doc, "legal")["tasks"]
    stage(doc, "legal")["tasks"] = [{"key": "each", "for_each": "shops", "steps": [check]}]
    draft(doc)
    s.publish()
    code = started(s, "north", "south")
    for clean in (True, False):
        do(s, "lena", "check", code, values={"clean": clean})
    assert eventually(lambda: "check" not in mine(s, "lena", code))
    release(s, approved(doc, NEEDED))
    assert [len(r["runs"]) for r in requests()] == [2]  # one request, with both
    post(s, "ask", ids=[id_of(code)])
    page = s.http.get(f"/app/missing-approvals/{id_of(code)}", headers=s.as_user("lara"))
    entries = page.json()["entries"]
    assert sorted(e["label"] for e in entries) == ["North shop", "South shop"]
    assert sorted(e["values"]["clean"] for e in entries) == [False, True]  # each its own answers
    do(s, "lara", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["approved"]
    sql = "select count(*) from app.submissions where task_def_key = %s"
    assert vault_sql("pilot", sql, CHECK) == [(2,)]
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")
    assert sweep(s) == {}


def test_only_from_now_on_asks_nobody_now_or_with_the_next_release(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    key = f"approval:legal:{CHECK}"
    doc = approved(flow_doc(), NEEDED)
    release(s, doc, changed={key: "keep"})
    assert [(r["status"], r["version"]) for r in requests()] == [("waived", 2)]
    doc["fields"]["rent"]["label"] = "Monthly rent"
    release(s, doc)
    assert len(requests()) == 1
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


def test_publish_says_who_passed_the_step_and_takes_the_answer(launch: Site) -> None:
    s = launch
    url = f"/owner/clients/{s.client_id}/publish"
    s.publish()
    with ThreadPoolExecutor(4) as pool:
        past = sorted(pool.map(lambda _: checked(s), range(4)))
        others = list(pool.map(lambda _: started(s), range(6)))
    draft(approved(flow_doc(), NEEDED))
    asks = s.http.get(f"{url}/missing-approvals", headers=s.as_owner()).json()
    assert asks["asks"] == [
        {
            "key": f"approval:legal:{CHECK}",
            "approval": "Check: Legal L3 approval",
            "step": "Check",
            "sites": past,
            "imported": False,
            "choice": "ask",
        }
    ]
    assert requests() == []  # only a question

    answer = {"changed": {asks["asks"][0]["key"]: "ask"}, "draft_sha256": asks["draft_sha256"]}
    other = approved(flow_doc(), NEEDED)
    other["fields"]["rent"]["label"] = "Monthly rent"
    draft(other)  # someone edits it while the window is open
    late = s.http.post(url, json={"move_running": True, **answer}, headers=s.as_owner())
    assert late.status_code == 409, late.text
    answer["draft_sha256"] = s.http.get(f"{url}/missing-approvals", headers=s.as_owner()).json()[
        "draft_sha256"
    ]
    assert publish_with(s, {"move_running": True, **answer})["version"] == 2
    passes_until_done(s)
    on = vault_sql("pilot", "select release_version, count(*) from app.cases group by 1")
    assert on == [(2, 10)]
    assert sorted(r["code"] for r in requests()) == past
    assert len(others) == 6

    ticked = [id_of(c) for c in past[:3]]
    assert [d["problem"] for d in post(s, "ask", ids=ticked).json()] == [None] * 3
    assert [r["status"] for r in requests()] == ["open"] * 3 + ["to_choose"]
    left = s.http.get("/app/admin/attention/missing-approvals", headers=s.as_user("boss")).json()
    assert [(x["request"]["case_code"], x["cause"]) for x in left] == [(past[3], "to_choose")]


def test_leaving_them_on_the_old_release_still_works(launch: Site) -> None:
    s = launch
    s.publish()
    past, other = checked(s), started(s)
    key = f"approval:legal:{CHECK}"
    release(s, approved(flow_doc(), NEEDED), changed={key: "leave"})
    on = dict(vault_sql("pilot", "select code, release_version from app.cases"))
    assert (on, requests()) == ({past: 1, other: 2}, [])


def test_a_worker_that_stops_halfway_opens_none_twice(
    launch: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = launch
    s.publish()
    codes = sorted(checked(s) for _ in range(3))
    draft(approved(flow_doc(), NEEDED))
    publish_with(s, {"move_running": True})
    real = missing_approvals.open_requests

    async def dies(conn: Any, old: Any, new: Any, found: Any) -> int:
        await real(conn, old, new, found[:1])
        raise RuntimeError("the worker stopped")

    with monkeypatch.context() as stopped:
        stopped.setattr(missing_approvals, "open_requests", dies)
        with pytest.raises(RuntimeError):
            passes_until_done(s)
    assert requests() == []
    passes_until_done(s)
    sweep(s)
    assert [r["code"] for r in requests()] == codes


def test_a_renumbered_level_keeps_the_request(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "ask", ids=[id_of(code)])
    assert "?" in mine(s, "lara", code)
    doc = approved(flow_doc(), {**NEEDED, "approver": who("legal", 4)})
    doc["org"]["departments"][1]["levels"] = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3, 4)]
    doc["org"]["moves"] = [{"from": who("legal", 3), "to": who("legal", 4)}]
    release(s, doc)
    sweep(s)
    assert [r["status"] for r in requests()] == ["open"]
    assert shown(s, "paul", code)[0]["asked"] == ["Legal · L4"]
    do(s, "lars", "?", code, outcome="approve")
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


def test_whoever_filled_in_the_missing_detail_cant_approve(launch: Site) -> None:
    s = launch
    doc = flow_doc()
    stage(doc, "legal")["tasks"][0]["performer"]["or_above"] = True
    draft(doc)
    s.publish()
    code = checked(s)
    new = approved(doc, NEEDED)
    new["forms"]["check"] = form("clean", "permit")
    release(s, new)
    [[detail]] = vault_sql("pilot", "select id from app.missing_details")
    body = {"values": {"permit": "P-1"}}
    url = f"/app/missing-details/{detail}"
    filled = s.http.post(url, json=body, headers=s.as_user("lars"))
    assert filled.status_code == 204, filled.text
    choices = post(s, "choices", ids=[id_of(code)]).json()
    picked = {p["name"]: p for p in choices["people"]}
    assert (bool(picked["lars"]["why_not"]), picked["lara"]["why_not"]) == (True, None)
    post(s, "ask", ids=[id_of(code)])
    task = mine(s, "lara", code)["?"]
    refused = submit(s, "lars", task, outcome="approve")
    assert refused.status_code in (403, 404, 409), refused.text
    assert submit(s, "lara", task, outcome="approve").status_code == 200


@pytest.mark.parametrize("seed", [1, 2])
def test_people_at_work_while_sites_move_leave_none_without_the_approval(
    launch: Site, seed: int
) -> None:
    """Everyone takes whatever is open, in any order, as v2 and v3 are published and moved to."""
    s, rnd = launch, random.Random(seed)
    s.publish()
    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(lambda _: started(s), range(8)))
    done = threading.Event()

    def one(user: str) -> int:
        """One thing the user can do now, if any."""
        code = rnd.choice(codes)
        try:
            open_ = list(mine(s, user, code).items())
        except ApiError:
            return 0  # the site is being moved
        if not open_:
            return 0
        key, task = rnd.choice(open_)
        body: dict[str, Any] = {"values": {"clean": True}} if key == "check" else {}
        if key in ("?", CHECK):
            body = {"outcome": "approve"}
        answer = submit(s, user, task, **body)
        assert answer.status_code in (200, 404, 409, 423, 503), (key, answer.text)
        return int(answer.status_code == 200)

    def work(user: str) -> int:
        n = 0
        while not done.is_set():
            n += one(user)
            time.sleep(rnd.random() / 3)
        return n

    doc = approved(flow_doc(), NEEDED)
    with ThreadPoolExecutor(4) as pool:
        people = [pool.submit(work, u) for u in ("lena", "lara", "paul", "lars")]
        try:
            release(s, doc)
            sweep(s)
            doc["fields"]["rent"]["label"] = "Monthly rent"
            release(s, doc)
        finally:
            done.set()
        assert sum(p.result() for p in people) > 0
    for _ in range(40):
        sweep(s)
        if waiting := [r["code"] for r in requests() if r["status"] == "to_choose"]:
            post(s, "ask", ids=[id_of(c) for c in waiting])
        for user in ("lena", "lara", "paul"):
            for code in codes:
                for key, task in mine(s, user, code).items():
                    body = {"values": {"clean": True}} if key == "check" else {}
                    submit(
                        s, user, task, **({"outcome": "approve"} if key in ("?", CHECK) else body)
                    )
        if all(status(c) == "completed" for c in codes):
            break
    assert [status(c) for c in codes] == ["completed"] * len(codes)
    sql = (
        "select c.code, count(distinct x.id) from app.cases c left join app.submissions x"
        " on x.case_id = c.id and x.task_def_key = %s and x.outcome = 'approve'"
        " and x.status = 'committed' where c.release_version > 1 group by c.code"
    )
    moved = vault_sql("pilot", sql, CHECK)  # the others ended on v1, which asks nobody
    assert moved and {n for _, n in moved} == {1}, moved
    assert not sweep(s)["finished_without_approval"]


def test_a_deadline_or_a_repair_brings_the_site_to_the_same_wait(launch: Site) -> None:
    s = launch
    doc = flow_doc()
    late = {"do": "outcome", "outcome": "go", "after": "P1D"}
    [draw] = stage(doc, "design")["tasks"]
    draw |= {
        "outcomes": [{"id": "go", "label": "Go"}, {"id": "redo", "label": "Redo", "to": "draw"}],
        "sla": {"due": "P1D", "on_breach": late},
    }
    draft(doc)
    s.publish()
    by_deadline, by_repair = checked(s), checked(s)
    release(s, approved(doc, NEEDED))
    with engine_client("pilot") as op:
        jobs = op.get("job", params={"activityId": "draw_breach"}).json()
        mine_ = {
            i["id"] for i in op.get("process-instance", params={"businessKey": by_deadline}).json()
        }
        [job] = [j for j in jobs if j["processInstanceId"] in mine_]
        assert op.post(f"job/{job['id']}/execute").status_code == 204
    repaired(s, by_repair, "skip", "design")
    for code in (by_deadline, by_repair):
        assert eventually(lambda c=code: waits(c)), code
        post(s, "ask", ids=[id_of(code)])
        do(s, "lara", "?", code, outcome="approve")
        do(s, "paul", "build", code)
        assert eventually(lambda c=code: status(c) == "completed"), code


def asked_again(s: Site, code: str, **row: Any) -> None:
    """The site's request, as a step back to its work and the work done again leaves it."""
    sets = ", ".join(f"{k} = %s" for k in row)
    values = [json.dumps(v) if isinstance(v, list) else v for v in row.values()]
    vault_sql(
        "pilot", f"update app.missing_approvals set {sets} where id = %s", *values, id_of(code)
    )
    vault_sql("pilot", "update app.missing_approvals set checked_at = now() - interval '1 day'")
    sweep(s)


def done_before_the_import(code: str) -> None:
    """The site as if Legal had been done before it came in: no answers of it here."""
    case = "(select id from app.cases where code = %s)"
    for sql in (
        f"insert into app.case_stage_imports (case_id, stage) values ({case}, 'legal')",
        f"delete from app.submissions where task_def_key = 'check' and case_id = {case}",
    ):
        vault_sql("pilot", sql, code)


def test_two_people_complete_it_for_a_step_done_before_the_import(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    done_before_the_import(code)
    release(
        s,
        approved(flow_doc(), NEEDED | {"mode": "all", "of": 2}),
        changed={f"approval:legal:{CHECK}:imported": "ask"},
    )
    post(s, "ask", ids=[id_of(code)])
    do(s, "lara", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["open"]
    do(s, "lars", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["approved"]


def test_a_newer_release_that_doesnt_ask_for_it_takes_a_waiting_site_on(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    other = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    later = flow_doc()
    later["fields"]["rent"]["label"] = "Monthly rent"
    release(s, later)
    assert vault_sql("pilot", "select distinct release_version from app.cases") == [(3,)]
    sweep(s)
    assert {r["status"] for r in requests()} == {"not_needed"}
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")
    do(s, "paul", "draw", other)
    do(s, "paul", "build", other)


def test_a_site_waiting_at_its_end_finishes_once_a_newer_release_drops_the_approval(
    launch: Site, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing of it is left to move: that release has no such wait, so it is let on instead."""
    s = launch
    s.publish()
    code, kept = checked(s), checked(s)
    release(s, approved(flow_doc()))
    for site_ in (code, kept):
        do(s, "paul", "draw", site_)
        do(s, "paul", "build", site_)
        assert eventually(lambda c=site_: "hold__end" in stands_at(c)), site_
    # one that still asks for it changes nothing for who waits
    same = approved(flow_doc())
    same["fields"]["rent"]["label"] = "Monthly rent"
    release(s, same)
    sweep(s)
    assert "hold__end" in stands_at(code) and {r["status"] for r in requests()} == {"to_choose"}
    release(s, flow_doc())
    for site_ in (code, kept):
        assert eventually(lambda c=site_: status(c) == "completed"), site_
    assert {r["status"] for r in requests()} == {"not_needed"}
    sweep(s)
    assert "finished without" not in caplog.text


def test_a_step_done_for_each_entry_before_the_import_can_be_asked_about(launch: Site) -> None:
    """It left no answers, so nothing tells its entries apart: one approval is for them all."""
    s = launch
    doc = flow_doc()
    [check] = stage(doc, "legal")["tasks"]
    stage(doc, "legal")["tasks"] = [{"key": "each", "for_each": "shops", "steps": [check]}]
    draft(doc)
    s.publish()
    code = started(s, "north", "south")
    for clean in (True, False):
        do(s, "lena", "check", code, values={"clean": clean})
    assert eventually(lambda: "check" not in mine(s, "lena", code))
    done_before_the_import(code)
    new = approved(doc, NEEDED)
    draft(new)
    url = f"/owner/clients/{s.client_id}/publish/missing-approvals"
    [ask] = s.http.get(url, headers=s.as_owner()).json()["asks"]
    assert (ask["sites"], ask["imported"], ask["choice"]) == ([code], True, "keep")
    release(s, new, changed={ask["key"]: "ask"})
    post(s, "ask", ids=[id_of(code)])
    do(s, "lara", "?", code, outcome="approve")
    assert [(len(r["runs"]), r["status"]) for r in requests()] == [(1, "approved")]
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


def test_a_site_waits_before_a_sub_flow_and_says_so(launch: Site) -> None:
    s = launch
    doc = flow_doc()
    doc["subflows"] = {
        "permits": {
            "name": "Permits",
            "stages": [
                {
                    "key": "apply",
                    "name": "Apply",
                    "department": "projects",
                    "tasks": [step("file", who("projects"))],
                }
            ],
        }
    }
    stage(doc, "fitout")["after"] = ["papers"]
    flow = doc["flows"][0]
    flow["stages"].insert(3, {"use": "permits", "key": "papers", "after": ["legal", "design"]})
    draft(doc)
    s.publish()
    code = checked(s)
    release(s, approved(doc, {"needed_by": ["papers"]}))
    do(s, "paul", "draw", code)
    assert eventually(lambda: "hold_papers" in stands_at(code))
    [mark] = shown(s, "paul", code)
    assert mark["waiting"] == ["Permits"]
    assert mark["waits_before"] == [
        {"stage": "papers", "name": "Permits", "after": ["legal", "design"]}
    ]
    [card] = locked(s, "paul")
    assert (card["stage"], card["step"]) == ("Permits", "File")
    post(s, "ask", ids=[id_of(code)])
    do(s, "lara", "?", code, outcome="approve")
    do(s, "paul", "file", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


def test_a_refusal_keeps_its_reason_when_only_the_entries_change(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED))
    post(s, "ask", ids=[id_of(code)])
    do(s, "lara", "?", code, outcome="refuse", comment="Rent is wrong")
    asked_again(s, code, runs=[])
    [mark] = shown(s, "paul", code)
    assert (mark["status"], mark["text"], mark["by_name"]) == ("refused", "Rent is wrong", "lara")
    assert vault_sql("pilot", "select jsonb_array_length(runs) from app.missing_approvals") == [
        (1,)
    ]


def test_whom_it_falls_back_to_finds_it_when_the_one_chosen_did_the_work(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED, if_all_barred=who("legal", 3)))
    # the admin chose Lena, who then did the step again
    asked_again(
        s, code, status="paused", chosen=True, asked=[{"user": str(s.users["lena"]), "on": 2}]
    )
    assert [r["status"] for r in requests()] == ["open"]
    do(s, "lara", "?", code, outcome="approve")
    assert [r["status"] for r in requests()] == ["approved"]


def test_a_missing_approval_is_no_step_to_hand_on(launch: Site) -> None:
    s = launch
    doc = flow_doc()
    doc["flows"][0]["reassign"] = {"by": "same_or_above"}
    draft(doc)
    s.publish()
    code = checked(s)
    release(s, approved(doc, NEEDED))
    post(s, "ask", ids=[id_of(code)])
    page = s.http.get(f"/app/cases/{code}", headers=s.as_user("lara")).json()
    [task] = [t for t in page["tasks"] if t["kind"] == "missing_approval"]
    assert task["can_reassign"] is False


def test_a_finished_site_that_cant_be_read_keeps_no_other_from_it(
    launch: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    s = launch
    s.publish()
    codes = [checked(s), checked(s)]
    release(s, approved(flow_doc(), NEEDED))
    for code in codes:
        post(s, "waive", ids=[id_of(code)], reason="Old")
        do(s, "paul", "draw", code)
        do(s, "paul", "build", code)
        assert eventually(lambda code=code: status(code) == "completed")
    read: list[str] = []

    async def fails(ctx: Any, case: Any, *_: Any) -> set[str]:
        read.append(case.code)
        if case.code == codes[0]:
            raise LookupError("no such definition")
        return set()

    monkeypatch.setattr(missing_approvals, "_lacked", fails)
    sweep(s)
    sweep(s)
    assert sorted(read) == sorted(codes)  # each once
    assert f"{codes[0]} has finished, and what it lacks can't be read" in caplog.text


def test_a_site_that_ended_is_asked_for_nothing_and_left_alone(
    launch: Site, caplog: pytest.LogCaptureFixture
) -> None:
    s = launch
    s.publish()
    done, shut = checked(s), checked(s)
    doc = approved(flow_doc(), {"when": {"field": "permit", "op": "eq", "value": "none"}})
    doc["forms"]["check"] = form("clean", "permit")
    release(s, doc)
    assert {r["status"] for r in requests()} == {"watching"}  # not known yet
    [[owed]] = vault_sql(
        "pilot",
        "select m.id from app.missing_details m join app.cases c on c.id = m.case_id"
        " where c.code = %s",
        done,
    )
    permit = {"values": {"permit": "P-1"}}  # so it never needed it
    filled = s.http.post(f"/app/missing-details/{owed}", json=permit, headers=s.as_user("lena"))
    assert filled.status_code == 204, filled.text
    do(s, "paul", "draw", done)
    do(s, "paul", "build", done)
    assert eventually(lambda: status(done) == "completed")
    asked_again(s, shut, status="open", asked=[who("legal", 3)])
    link = f"/app/missing-approvals/{id_of(shut)}"
    assert s.http.get(link, headers=s.as_user("lara")).status_code == 200
    closed(s, shut)
    vault_sql("pilot", "update app.missing_approvals set checked_at = '-infinity'")
    caplog.clear()
    assert sweep(s) == {}
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == []
    assert shown(s, "paul", shut) == shown(s, "paul", done) == []
    assert s.http.get(link, headers=s.as_user("lara")).status_code == 404
    [late] = post(s, "ask", ids=[id_of(shut)]).json()
    assert late["problem"] == "No such request"


def test_someone_who_cant_see_the_site_yet_can_be_asked(launch: Site) -> None:
    """Being asked shows it to them, as any step does."""
    s = launch
    s.publish()
    code = checked(s)
    doc = approved(flow_doc(), NEEDED)
    [legal] = [d for d in doc["org"]["departments"] if d["key"] == "legal"]
    legal["levels"][2]["scope"] = "own"
    release(s, doc)
    page = f"/app/cases/{code}"
    assert s.http.get(page, headers=s.as_user("lara")).status_code == 404
    people = post(s, "choices", ids=[id_of(code)]).json()["people"]
    assert {p["name"]: p["why_not"] for p in people}["lara"] is None
    [asked] = post(s, "ask", ids=[id_of(code)], to={"user": str(s.users["lara"])}).json()
    assert asked["problem"] is None
    assert s.http.get(page, headers=s.as_user("lara")).status_code == 200
    do(s, "lara", "?", code, outcome="approve")


def test_the_list_says_where_each_site_is_and_reads_them_at_once(
    launch: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = launch
    s.publish()
    codes = [checked(s) for _ in range(3)]
    release(s, approved(flow_doc(), NEEDED))
    do(s, "paul", "draw", codes[0])
    assert eventually(lambda: waits(codes[0]))
    url = "/app/admin/attention/missing-approvals"
    found = s.http.get(url, headers=s.as_user("boss")).json()
    now = {a["request"]["case_code"]: a["now"] for a in found}
    assert now == {codes[0]: [], codes[1]: ["Design"], codes[2]: ["Design"]}
    # open ones are read for who may decide them: in one read, however many
    post(s, "ask", ids=[id_of(c) for c in codes])
    reads = []
    real = tasks.decisions_of

    async def counted(conn: Any, cases: Any) -> Any:
        reads.append(len(list(cases)))
        return await real(conn, cases)

    monkeypatch.setattr(tasks, "decisions_of", counted)
    assert s.http.get(url, headers=s.as_user("boss")).json() == []
    assert reads == [3]
    post(s, "choices", ids=[id_of(c) for c in codes])
    assert reads == [3, 3]


def test_a_connector_that_ends_the_step_before_it_brings_the_site_to_the_same_wait(
    launch: Site,
) -> None:
    s = launch
    doc = flow_doc()
    send = {"connector": "http_post", "connection": "erp", "inputs": {"kind": "site"}}
    stage(doc, "design")["tasks"].append({"id": "tell", "name": "Tell", "integration": send})
    draft(doc)
    s.publish()
    code = checked(s)
    release(s, approved(doc, NEEDED))
    do(s, "paul", "draw", code)
    with engine_client("pilot") as op:

        def job() -> Any:
            found = op.get("external-task", params={"activityId": "tell"}).json()
            return next((t for t in found if t["businessKey"] == code), None)

        task = f"external-task/{eventually(job)['id']}"
        lock = {"workerId": "erp", "lockDuration": 60_000}
        assert op.post(f"{task}/lock", json=lock).status_code == 204
        assert op.post(f"{task}/complete", json={"workerId": "erp"}).status_code == 204
    assert eventually(lambda: "hold_fitout" in stands_at(code))
    post(s, "waive", ids=[id_of(code)], reason="Old")
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")


def test_publish_may_redo_the_stage_instead(launch: Site) -> None:
    s = launch
    s.publish()
    code = checked(s)
    release(s, approved(flow_doc(), NEEDED), changed={f"approval:legal:{CHECK}": "reopen"})
    assert as_app(s, migration.finish_reopens) == {"reopened": 1}
    do(s, "lena", "check", code, values={"clean": True})
    sweep(s)
    do(s, "lara", CHECK, code, outcome="approve")  # the flow's own step, and no request
    assert "?" not in mine(s, "lars", code)
    do(s, "paul", "draw", code)
    do(s, "paul", "build", code)
    assert eventually(lambda: status(code) == "completed")

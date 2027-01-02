"""Missing approvals on the stack (issue 844): a release adds an approval to a step a site has
finished; the site moves, and that approver alone is asked. Needs the local stack
(`-m integration`)."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from zm_api import endings, missing_approvals, repair, tasks
from zm_api.context import ClientContext
from zm_api.errors import NotFound

from .conftest import eventually
from .test_migration import moving, passes_until_done, publish_with, release_of  # noqa: F401
from .test_publish import vault_sql
from .test_publish_flow import V2_LABEL, Site, draft, env, site  # noqa: F401
from .test_tasks import START, Stack, seed_users

pytestmark = pytest.mark.integration

STEP = "bd_site_details__appr_bd_L2"
DETAILS = {
    "carpet_area": 900,
    "frontage_ft": 20,
    "monthly_rent": 100000,
    "nearest_competitor_m": 50,
}


def with_approval(label: str, **approval: Any) -> str:
    """The draft with a BD L2 approval after Site details, which the initiator fills in."""
    doc = json.loads(draft(label))
    step = doc["flows"][0]["stages"][0]["tasks"][1]
    assert step["id"] == "bd_site_details"
    step["approval"] = {"chain": [{"approver": {"department": "bd", "level": 2}}], **approval}
    return json.dumps(doc)


def submit(s: Site, user: str, task_id: str, key: str | None = None, **body: Any) -> Any:
    headers = s.as_user(user, **{"Idempotency-Key": key or str(uuid.uuid4())})
    return s.http.post(f"/app/tasks/{task_id}/submit", json=body, headers=headers)


def filled_in(s: Site, by: str = "bd1") -> str:
    """A site past Site details, started and filled in by `by`."""
    body = {"flow": "store_launch", "values": START}
    started = s.http.post("/app/cases", json=body, headers=s.as_user(by))
    assert started.status_code == 201, started.text
    code = str(started.json()["code"])
    if by == "bd1":  # a level 2's own site needs no first look
        s.shortlist(code)
    done = submit(s, by, s.task(by, "bd_site_details", code)["id"], values=DETAILS)
    assert done.status_code == 200, done.text
    return code


def moved_on(s: Site, **approval: Any) -> None:
    """Publishes the approval and moves every site there."""
    doc = with_approval(V2_LABEL, **approval)
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", doc)
    assert publish_with(s, {"move_running": True})["version"] == 2
    passes_until_done(s)


def as_app(s: Site, call: Callable[[ClientContext], Awaitable[Any]]) -> Any:
    async def go() -> Any:
        async with Stack() as stack:
            return await call(await stack.ctx(s.slug))

    return asyncio.run(go())


def step_of(s: Site, user: str, key: str, code: str) -> str:
    """The id of the site's open step `key`, for whoever has it or may take it."""

    def read() -> list[str]:
        found = as_app(s, lambda ctx: tasks.list_tasks(ctx, s.users[user], case=code))
        return [t.id for t in found if t.kind == "step" and t.form_key == f"zm:{key}"]

    (one,) = eventually(read)
    return one


def asked_of(s: Site, user: str, code: str) -> list[tasks.TaskItem]:
    found = as_app(s, lambda ctx: tasks.list_tasks(ctx, s.users[user], case=code))
    return [t for t in found if t.kind == "missing_approval"]


def requests() -> list[dict[str, Any]]:
    sql = (
        "select c.code, a.step, a.status, a.runs, a.asked, a.why, a.release_version"
        " from app.missing_approvals a join app.cases c on c.id = a.case_id order by c.code"
    )
    names = ("code", "step", "status", "runs", "asked", "why", "version")
    return [dict(zip(names, row, strict=True)) for row in vault_sql("pilot", sql)]


def test_a_site_past_the_step_moves_and_only_it_is_asked(moving: Site) -> None:  # noqa: F811
    s = moving
    assert s.publish()["version"] == 1
    past, before = filled_in(s), s.start()["code"]
    moved_on(s)
    assert (release_of(past), release_of(before)) == (2, 2)
    [asked] = requests()
    assert (asked["code"], asked["step"], asked["version"]) == (past, STEP, 2)
    assert asked["status"] == "open"
    assert asked["asked"] == [{"department": "bd", "level": 2}]
    assert len(asked["runs"]) == 1


def test_the_approver_sees_the_answers_and_approves(moving: Site) -> None:  # noqa: F811
    s = moving
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    [item] = asked_of(s, "bd2", code)
    assert item.name == "Submit site details: Business development L2 approval"
    assert asked_of(s, "bd1", code) == []
    with pytest.raises(NotFound):  # not asked of them
        as_app(s, lambda ctx: tasks.open_task(ctx, s.users["bd1"], item.id))
    page = as_app(s, lambda ctx: tasks.open_task(ctx, s.users["bd2"], item.id))
    assert page.editable
    assert "carpet_area" in page.form["schema"]["x-zm-show"]
    buttons = page.form["schema"]["properties"][f"{STEP}_outcome"]["x-zm-options"]
    assert [o["label"] for o in buttons] == ["Approve", "Refuse"]
    assert submit(s, "bd1", item.id, outcome="approve").status_code == 404

    key = str(uuid.uuid4())
    done = submit(s, "bd2", item.id, key, outcome="approve", comment="Checked")
    assert done.status_code == 200, done.text
    assert submit(s, "bd2", item.id, key, outcome="approve").json() == done.json()  # a repeat
    again = submit(s, "bd2", item.id, outcome="approve")
    assert (again.status_code, again.json()["detail"]) == (409, "Already decided: it was approved")
    [row] = requests()
    assert row["status"] == "approved"
    assert asked_of(s, "bd2", code) == []
    # it counts as the step's own approval
    sql = "select task_def_key, outcome, status from app.submissions where task_def_key = %s"
    assert vault_sql("pilot", sql, STEP) == [(STEP, "approve", "committed")]
    # and the site is where it stood
    assert step_of(s, "bd2", "bd_approve_details", code)


def test_a_refusal_says_why_and_moves_nothing_back(moving: Site) -> None:  # noqa: F811
    s = moving
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    [item] = asked_of(s, "bd2", code)
    bare = submit(s, "bd2", item.id, outcome="refuse")
    assert bare.status_code == 422, bare.text
    assert requests()[0]["status"] == "open"
    key, body = str(uuid.uuid4()), {"outcome": "refuse", "comment": "The rent is wrong"}
    said = submit(s, "bd2", item.id, key, **body)
    assert said.status_code == 200, said.text
    again = submit(s, "bd2", item.id, key, **body)  # its first answer was lost
    assert (again.status_code, again.json()) == (200, said.json())
    for outcome in ("refuse", "approve"):  # pressed anew
        late = submit(s, "bd2", item.id, outcome=outcome, comment="x")
        assert late.json()["detail"] == "Already decided: it was refused", late.text
    assert (late.status_code, late.json()["detail"]) == (409, "Already decided: it was refused")
    assert requests()[0]["status"] == "refused"
    assert vault_sql("pilot", "select 1 from app.submissions where task_def_key = %s", STEP) == []
    assert step_of(s, "bd2", "bd_approve_details", code)


def opened(s: Site, user: str, task_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The request's page, and what it sends back as `watched`."""
    got = s.http.get(f"/app/tasks/{task_id}", headers=s.as_user(user))
    assert got.status_code == 200, got.text
    page = got.json()
    return page, {k: v and v["id"] for k, v in page["watched"].items()}


@pytest.mark.parametrize("outcome", ["approve", "refuse"])
def test_neither_answer_is_over_something_the_page_did_not_show(
    moving: Site,  # noqa: F811
    outcome: str,
) -> None:
    """Issue 693: a value it shows, then what it is asked for, is another since it was opened."""
    s = moving
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    [item] = asked_of(s, "bd2", code)
    page, watched = opened(s, "bd2", item.id)
    assert page["show"]["carpet_area"] == 900
    body = {"outcome": outcome, "comment": "Seen"}
    vault_sql(
        "pilot",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'carpet_area', '700', release_version from app.cases where code = %s",
        code,
    )
    late = submit(s, "bd2", item.id, **body, watched=watched)
    assert (late.status_code, late.json()["code"]) == (409, "shown_changed"), late.text
    page, watched = opened(s, "bd2", item.id)  # Sync
    assert page["show"]["carpet_area"] == 700
    vault_sql(
        "pilot",
        "update app.missing_approvals set runs = runs || jsonb_build_array("
        "runs -> 0 || jsonb_build_object('item', 'another'))",
    )
    late = submit(s, "bd2", item.id, **body, watched=watched)
    assert (late.status_code, late.json()["code"]) == (409, "shown_changed"), late.text
    assert requests()[0]["status"] == "open"
    _, watched = opened(s, "bd2", item.id)
    done = submit(s, "bd2", item.id, **body, watched=watched)
    assert done.status_code == 200, done.text


def test_a_refusal_sent_again_once_it_was_asked_anew_refuses_nothing(
    moving: Site,  # noqa: F811
) -> None:
    s = moving
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    [item] = asked_of(s, "bd2", code)
    key, body = str(uuid.uuid4()), {"outcome": "refuse", "comment": "No"}
    said = submit(s, "bd2", item.id, key, **body)
    assert said.status_code == 200, said.text
    vault_sql("pilot", "update app.missing_approvals set status = 'open'")
    again = submit(s, "bd2", item.id, key, **body)
    assert (again.status_code, again.json()) == (200, said.json())
    assert requests()[0]["status"] == "open"
    shown = s.http.get(f"/app/cases/{code}/missing-approvals", headers=s.as_user("bd2"))
    assert key not in shown.text


@pytest.fixture
def only_bd2(moving: Site) -> Iterator[Site]:  # noqa: F811
    """`bd2` is the only BD L2: the tests share the vault, and another may have left one."""
    others = vault_sql(
        "pilot",
        "update app.users set status = 'deactivated' where status = 'active' and id in (select"
        " user_id from app.memberships where department = 'bd' and level = 2 and user_id <> %s)"
        " returning id",
        moving.users["bd2"],
    )
    yield moving
    for (one,) in others:
        vault_sql("pilot", "update app.users set status = 'active' where id = %s", one)


def test_whoever_did_the_work_isnt_asked_to_approve_it(only_bd2: Site) -> None:
    """It was `bd2`, and nobody else may: a client admin says who."""
    s = only_bd2
    assert s.publish()["version"] == 1
    code = filled_in(s, by="bd2")
    moved_on(s)
    assert requests()[0]["status"] == "to_choose"
    assert asked_of(s, "bd2", code) == []


def test_an_approval_that_allows_it_takes_their_reason(only_bd2: Site) -> None:
    s = only_bd2
    assert s.publish()["version"] == 1
    code = filled_in(s, by="bd2")
    moved_on(s, if_all_barred="allow_with_reason")
    [item] = asked_of(s, "bd2", code)
    assert submit(s, "bd2", item.id, outcome="approve").status_code == 422
    done = submit(s, "bd2", item.id, outcome="approve", comment="Nobody else is here yet")
    assert done.status_code == 200, done.text
    assert requests()[0]["status"] == "approved"


@pytest.fixture
def admin(moving: Site) -> Iterator[Site]:  # noqa: F811
    """`boss` is the client admin, and `bd3` a second BD L2."""
    s = moving
    people = [
        {"email": "bd3@publish-flow.test", "name": "bd3", "department": "bd", "level": 2},
        {"email": "boss@publish-flow.test", "name": "boss", "department": "management", "level": 1},
    ]
    for one in as_app(s, lambda ctx: seed_users(ctx, people)):
        s.users[one.email.split("@")[0]] = one.id
    vault_sql("pilot", "update app.users set is_client_admin = true where id = %s", s.users["boss"])
    yield s


def post(s: Site, path: str, **body: Any) -> Any:
    return s.http.post(f"/app/admin/missing-approvals/{path}", json=body, headers=s.as_user("boss"))


def attention(s: Site) -> list[tuple[str, str]]:
    url = "/app/admin/attention/missing-approvals"
    assert s.http.get(url, headers=s.as_user("bd2")).status_code == 403
    found = s.http.get(url, headers=s.as_user("boss"))
    assert found.status_code == 200, found.text
    return [(a["request"]["case_code"], a["cause"]) for a in found.json()]


def id_of(code: str) -> str:
    sql = (
        "select a.id from app.missing_approvals a join app.cases c on c.id = a.case_id"
        " where c.code = %s"
    )
    return str(vault_sql("pilot", sql, code)[0][0])


def test_a_client_admin_asks_someone_else_after_a_refusal(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    assert attention(s) == []  # BD L2 has it
    [item] = asked_of(s, "bd2", code)
    assert submit(s, "bd2", item.id, outcome="refuse", comment="No").status_code == 200
    assert attention(s) == [(code, "refused")]
    seen = s.http.get(f"/app/missing-approvals/{id_of(code)}", headers=s.as_user("boss"))
    assert seen.status_code == 200, seen.text
    assert seen.json()["log"][-1]["text"] == "No"
    [entry] = seen.json()["entries"]
    assert (entry["by_name"], entry["values"]["carpet_area"]) == ("bd1", 900)
    assert (
        s.http.get(f"/app/missing-approvals/{id_of(code)}", headers=s.as_user("bd1")).status_code
        == 404
    )

    found = post(s, "choices", ids=[id_of(code)])
    assert found.status_code == 200, found.text
    why = {p["name"]: p["why_not"] for p in found.json()["people"]}
    assert why["bd1"] == "They did this work, or approved another step of it"
    assert (why["bd2"], why["bd3"]) == (None, None)
    barred = post(s, "ask", ids=[id_of(code)], to={"user": str(s.users["bd1"])}).json()
    assert barred[0]["problem"].startswith("They did this work")
    assert requests()[0]["status"] == "refused"
    [done] = post(s, "ask", ids=[id_of(code)], to={"user": str(s.users["bd3"])}).json()
    assert done["problem"] is None
    assert asked_of(s, "bd2", code) == []
    [item] = asked_of(s, "bd3", code)
    assert submit(s, "bd3", item.id, outcome="approve").status_code == 200
    assert attention(s) == []


def test_one_answer_for_several_sites_and_a_waiver_says_why(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    a, b = filled_in(s), filled_in(s)
    moved_on(s)
    ids = [id_of(a), id_of(b)]
    assert post(s, "waive", ids=ids, reason="  ").status_code == 422
    assert submit(s, "bd2", asked_of(s, "bd2", b)[0].id, outcome="approve").status_code == 200
    done = {x["case_code"]: x["problem"] for x in post(s, "waive", ids=ids, reason="Old").json()}
    assert done == {a: None, b: "Already decided: it was approved"}
    assert {r["code"]: r["status"] for r in requests()} == {a: "waived", b: "approved"}
    assert (
        s.http.post(
            "/app/admin/missing-approvals/waive",
            json={"ids": ids, "reason": "x"},
            headers=s.as_user("bd2"),
        ).status_code
        == 403
    )


def test_two_who_decide_at_once_decide_it_once(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s)
    [item] = asked_of(s, "bd2", code)
    with ThreadPoolExecutor(2) as pool:
        sent = list(pool.map(lambda u: submit(s, u, item.id, outcome="approve"), ("bd2", "bd3")))
    assert sorted(x.status_code for x in sent) == [200, 409]
    [late] = [x for x in sent if x.status_code == 409]
    assert late.json()["detail"] == "Already decided: it was approved"
    sql = "select count(*) from app.submissions where task_def_key = %s"
    assert vault_sql("pilot", sql, STEP) == [(1,)]


def test_an_approval_of_two_people_takes_two(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(
        s,
        chain=[{"approver": {"department": "bd", "level": 2}, "mode": "all", "of": 2}],
    )
    [item] = asked_of(s, "bd2", code)
    assert submit(s, "bd2", item.id, outcome="approve").status_code == 200
    assert requests()[0]["status"] == "open"
    twice = submit(s, "bd2", item.id, outcome="approve")
    assert twice.status_code == 403, twice.text
    assert submit(s, "bd3", item.id, outcome="approve").status_code == 200
    assert requests()[0]["status"] == "approved"


# --- where a site waits -------------------------------------------------------------------------

NEEDED = [{"approver": {"department": "bd", "level": 2}, "needed_by": ["bd_loi"]}]


def stands_at(code: str) -> set[str]:
    """The activities the site's processes are at."""
    sql = (
        "select e.act_id_ from operaton.act_ru_execution e join operaton.act_ru_execution p"
        " on p.id_ = e.proc_inst_id_ where p.business_key_ = %s and e.is_active_"
        " and e.act_id_ is not null"
    )
    return {row[0] for row in vault_sql("pilot", sql, code)}


def details_approved(s: Site, code: str) -> None:
    done = submit(s, "bd2", step_of(s, "bd2", "bd_approve_details", code), outcome="approve")
    assert done.status_code == 200, done.text


def sweep(s: Site) -> Any:
    return as_app(s, missing_approvals.sweep)


def test_a_site_waits_only_before_the_stage_that_needs_it(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    waits, decided = filled_in(s), filled_in(s)
    moved_on(s, chain=NEEDED)
    new = s.start()["code"]  # began on v2: the flow asks by itself, and it never waits
    [item] = asked_of(s, "bd3", decided)
    assert submit(s, "bd3", item.id, outcome="approve").status_code == 200

    # the step it was at goes on as ever; the next stage starts only for the decided one
    details_approved(s, waits)
    details_approved(s, decided)
    assert s.task("bd1", "bd_upload_loi", decided)["id"]
    sweep(s)
    assert "hold_bd_loi" in stands_at(waits)
    assert not any(a.startswith("hold") for a in stands_at(decided) | stands_at(new))

    # given: it goes on at once, without the worker
    [item] = asked_of(s, "bd3", waits)
    assert submit(s, "bd3", item.id, outcome="approve").status_code == 200
    assert s.task("bd1", "bd_upload_loi", waits)["id"]


def test_a_refused_site_waits_until_an_admin_lets_it_go_on(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s, chain=NEEDED)
    [item] = asked_of(s, "bd3", code)
    assert submit(s, "bd3", item.id, outcome="refuse", comment="No").status_code == 200
    details_approved(s, code)
    sweep(s)
    assert "hold_bd_loi" in stands_at(code)
    [done] = post(s, "waive", ids=[id_of(code)], reason="Agreed on the phone").json()
    assert done["problem"] is None
    assert s.task("bd1", "bd_upload_loi", code)["id"]


def test_a_site_past_every_stage_that_needs_it_isnt_held_back(admin: Site) -> None:
    """It waits only at its end then."""
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    details_approved(s, code)
    loi = s.task("bd1", "bd_upload_loi", code)["id"]
    moved_on(s, chain=NEEDED)
    assert requests()[0]["status"] == "open"
    assert s.task("bd1", "bd_upload_loi", code)["id"] == loi
    sweep(s)
    assert not any(a.startswith("hold") for a in stands_at(code))


def repaired(s: Site, code: str, action: Any, stage: str) -> None:
    """As a platform owner, who may always."""
    body = repair.RepairIn(action=action, stage=stage, reason="test")
    as_app(s, lambda ctx: repair.repair(ctx, s.users["boss"], "owner", code, body))


def closed(s: Site, code: str) -> None:
    body = endings.CloseIn(reason="Too small")
    as_app(s, lambda ctx: endings.close(ctx, s.users["boss"], "owner", code, body))


def test_a_site_that_moved_can_be_closed_and_reopened_and_still_waits(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s, chain=NEEDED)
    to = {"user": str(s.users["bd3"])}
    assert post(s, "ask", ids=[id_of(code)], to=to).json()[0]["problem"] is None
    closed(s, code)
    assert asked_of(s, "bd3", code) == []  # nothing to decide about a closed site
    repaired(s, code, "reopen", "bd_qualification")
    sweep(s)
    assert asked_of(s, "bd3", code) == []  # the step comes again, and the flow asks after it
    repaired(s, code, "move", "bd_loi")
    assert "hold_bd_loi" in stands_at(code)
    [item] = asked_of(s, "bd3", code)  # whom the admin chose, still
    assert asked_of(s, "bd2", code) == []
    # closed while it waits, and reopened there
    closed(s, code)
    repaired(s, code, "reopen", "bd_loi")
    assert "hold_bd_loi" in stands_at(code)
    assert submit(s, "bd3", item.id, outcome="approve").status_code == 200
    assert step_of(s, "bd1", "bd_upload_loi", code)


def test_a_refused_site_is_sent_back_to_redo_the_step_and_is_asked_by_the_flow(
    admin: Site,
) -> None:
    s = admin
    assert s.publish()["version"] == 1
    code = filled_in(s)
    moved_on(s, chain=NEEDED)
    [item] = asked_of(s, "bd3", code)
    assert submit(s, "bd3", item.id, outcome="refuse", comment="No").status_code == 200
    details_approved(s, code)
    sweep(s)
    repaired(s, code, "move", "bd_qualification")
    assert not any(a.startswith("hold") for a in stands_at(code))
    s.shortlist(code)
    again = submit(s, "bd1", step_of(s, "bd1", STEP.split("__")[0], code), values=DETAILS)
    assert again.status_code == 200, again.text
    # the approval is the flow's own step now, and nobody is asked beside it
    assert step_of(s, "bd3", STEP, code)
    assert asked_of(s, "bd3", code) == []
    assert [r["status"] for r in requests()] == ["not_needed"]

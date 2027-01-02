"""Issue 644: where one step replaced another's answer, on a real database (`-m integration`)."""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from .conftest import bearer, token
from .test_checks_integration import Site, make  # noqa: F401
from .test_publish import vault_sql

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

ME = uuid.uuid4()
START = "start"


def written(cid: uuid.UUID, one: tuple[str | None, str, Any], at: int) -> None:
    """One answer saved `at` seconds after the case was made."""
    step, field, value = one
    sub = None
    if step not in (None, START):
        [(sub,)] = vault_sql(
            "qsr",
            "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
            " release_version, values, status, submitted_by, idempotency_key)"
            " values (%s, %s, %s, 'zm:x', 1, '{}', 'committed', %s, %s) returning id",
            cid, step, str(uuid.uuid4()), ME, str(uuid.uuid4()),
        )  # fmt: skip
    vault_sql(
        "qsr",
        "insert into app.case_values (case_id, field, value, release_version, submission_id,"
        " at) select %s, %s, %s::jsonb, 1, %s, created_at + %s * interval '1 second'"
        " from app.cases where id = %s",
        cid, field, json.dumps(value), sub, at, cid,
    )  # fmt: skip


def case(*answers: tuple[str | None, str, Any]) -> uuid.UUID:
    """A case whose values were saved in this order, each by (step, field, value)."""
    [(cid,)] = vault_sql(
        "qsr",
        "insert into app.cases (code, flow_key, process_instance_id, release_version, created_by)"
        " values (%s, 'store_launch', %s, 1, %s) returning id",
        f"T-{uuid.uuid4().hex[:6]}", str(uuid.uuid4()), ME,
    )  # fmt: skip
    for n, one in enumerate(answers):
        written(cid, one, at=n)
    return cid


def test_each_replacement_is_counted_and_no_value_is_told(make: Callable[..., Site]) -> None:  # noqa: F811
    s = make("rehearsal")
    assert s.call("GET", "/overwritten") == []  # nothing is published
    s.call("POST", "/publish")
    rent = "monthly_rent"
    # as a start writes them: no submission, with the case itself
    case((START, rent, 71111), ("qsr_site_brief", rent, 72222), ("qsr_capex", rent, 73333))
    case((START, rent, 71111), ("qsr_site_brief", rent, 72222))
    case((START, rent, 71111), ("qsr_site_brief", rent, 71111))  # the same answer
    case((START, rent, None), ("qsr_site_brief", rent, 72222))  # nothing to replace
    case(("qsr_site_brief", rent, 1), ("qsr_site_brief", rent, 2))  # sent back, done again
    case((START, rent, 1), (None, rent, 2))  # a correction or an import
    found = s.call("GET", "/overwritten")
    assert [(f["first"], f["then"], f["times"], f["cases"]) for f in found] == [
        ("start", "qsr_site_brief", 2, 2),
        ("qsr_site_brief", "qsr_capex", 1, 1),
    ]
    [most, _] = found
    assert (most["field"], most["first_name"], most["then_name"]) == (
        rent, "Start form", "Site brief",
    )  # fmt: skip
    for value in ("71111", "72222", "73333"):
        assert value not in json.dumps(found)
    refused = s.http.get(
        f"/owner/clients/{s.id}/overwritten", headers=bearer(token("client", client=s.slug))
    )
    assert refused.status_code in (401, 403)


def test_a_real_start_counts_as_the_first_answer(make: Callable[..., Site]) -> None:  # noqa: F811
    """Through the app's own start, whose answers come with no submission; an import's don't."""
    s = make("rehearsal")
    s.call("POST", "/publish")
    [(uid,)] = vault_sql(
        "qsr",
        "insert into app.users (email, name, status) values (%s, 'Bd', 'active') returning id",
        f"{uuid.uuid4().hex[:8]}@o.test",
    )
    try:
        vault_sql("qsr", "insert into app.memberships (user_id, department, level)"
                         " values (%s, 'bd', 1)", uid)  # fmt: skip
        started = s.http.post(
            "/app/cases",
            json={"flow": "store_launch", "values": {"store_name": "Koramangala", "city": "Pune"}},
            headers=bearer(token("client", client=s.slug, sub=str(uid))),
        )
        assert started.status_code == 201, started.text
        code = started.json()["code"]
        [(cid,)] = vault_sql("qsr", "select id from app.cases where code = %s", code)
        written(cid, ("qsr_site_brief", "city", "Mumbai"), at=1)
        [found] = s.call("GET", "/overwritten")
        assert (found["first"], found["first_name"], found["then"]) == (
            START, "Start form", "qsr_site_brief",
        )  # fmt: skip
        vault_sql("qsr", "update app.cases set imported_ref = 'x' where id = %s", cid)
        assert s.call("GET", "/overwritten") == []
    finally:
        vault_sql("qsr", "delete from app.cases")
        vault_sql("qsr", "delete from app.users where id = %s", uid)


def test_every_kind_of_step_has_its_name_and_a_fix_keeps_what_happened(
    make: Callable[..., Site],  # noqa: F811
) -> None:
    s = make("rehearsal")
    flow = s.doc["flows"][0]
    stage = flow["stages"][0]
    first = stage["tasks"][0]
    s.doc["fields"]["areas"] = {
        "type": "multi_select", "label": "Areas", "options": [{"id": "n", "label": "N"}],
        "required": True,
    }  # fmt: skip
    s.doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "areas"}])
    s.doc["fields"]["seen"] = {"type": "text", "label": "Seen"}
    s.doc["forms"]["look"] = {
        "sections": [{"key": "l", "title": "Look", "rows": [[{"field": "seen"}]]}]
    }
    look = {"id": "look", "name": "Look", "performer": first["performer"], "form": "look"}
    loop = {"key": "each_area", "for_each": "areas", "steps": [look]}
    s.doc["events"] = [
        {"key": "paid", "label": "Paid", "case_code_from": "code",
         "sets": [{"from": "x", "field": "seen"}]}
    ]  # fmt: skip
    stage["tasks"] = [loop, *stage["tasks"]]
    s.save()
    s.look()  # issue 740
    s.call("POST", "/publish")
    case(("look", "seen", "a"), ("look", "seen", "b"), ("event:paid", "seen", "c"))
    names = [(f["first_name"], f["then_name"], f["times"]) for f in s.call("GET", "/overwritten")]
    assert sorted(names) == [("Look", "Look", 1), ("Look", "Paid", 1)]
    # the loop goes: what its items did to each other stays, under the step's key
    stage["tasks"] = stage["tasks"][1:]
    del s.doc["forms"]["look"]
    s.save()
    s.look()  # issue 740
    s.call("POST", "/publish")
    assert {(f["first"], f["then"]) for f in s.call("GET", "/overwritten")} == {
        ("look", "look"), ("look", "event:paid"),
    }  # fmt: skip

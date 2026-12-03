"""Migration decisions and moving a running case, through the API (#66): `pytest -m integration`
after dev-up.sh.

v1 is published and a site started on it waits at its site details. v2 relabels and retypes
`carpet_area` (number → currency, which publish refuses until the owner confirms it) and makes
two fields required: `dd_notes` for running sites too, `cr_details` for new sites only. The impact
screen lists the site as moving cleanly, with the one field it will be asked for; the owner moves
it, Operaton's batches run, and the site's open step then shows v2's form.
"""

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest

from .test_publish import vault_sql
from .test_publish_flow import V1_LABEL, V2_LABEL, Site, draft, env, site  # noqa: F401 (fixtures)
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
    assert owner(s, "GET", "/migration").json()["releases"] == []

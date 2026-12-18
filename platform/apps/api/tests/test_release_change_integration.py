"""Release changes on the stack (issue 434): the client admin opens one in the client app, the
owner sees the same one, the worker moves the sites that move now and picks the one that waits up
once it is past the step the new release dropped. Needs the local stack (`-m integration`)."""

from collections import Counter
from collections.abc import Iterator

import pytest

from .test_migration import (
    moving,  # noqa: F401 (the fixture)
    owner,
    release_of,
    wait_for_operaton,
    without_review_with_fire_noc,
    worker_pass,
)
from .test_publish import vault_sql
from .test_publish_flow import V2_LABEL, Site, env, site  # noqa: F401 (fixtures)

pytestmark = pytest.mark.integration
URL = "/app/admin/release-change"


@pytest.fixture
def admin(moving: Site) -> Iterator[Site]:  # noqa: F811 (the fixture it wraps)
    """bd2 is the client admin too."""
    sql = "update app.users set is_client_admin = %s where id = %s"
    vault_sql("pilot", sql, True, moving.users["bd2"])
    yield moving
    vault_sql("pilot", sql, False, moving.users["bd2"])


def test_the_client_admin_moves_sites_and_one_waits_until_it_is_past_the_step(
    admin: Site,
) -> None:
    s = admin
    assert s.publish()["version"] == 1
    a, b, stuck = (s.start()["code"] for _ in range(3))
    s.shortlist(a)
    s.shortlist(b)  # `stuck` is still at Review site draft, which v2 drops
    vault_sql(
        "pilot",
        "update app.drafts set workflow = %s::jsonb",
        without_review_with_fire_noc(V2_LABEL),
    )
    assert s.publish()["version"] == 2  # no "Move running sites": no change opens
    me = s.as_user("bd2")

    seen = s.http.get(URL, headers=me)
    assert seen.status_code == 200, seen.text
    assert seen.json()["to_version"] == 2
    assert seen.json()["older"] == [{"version": 1, "sites": 3}]
    assert seen.json()["change"] is None
    assert s.http.get(URL, headers=s.as_user("bd1")).status_code == 403  # not a client admin

    # redoing a stage and per-site choices are the Z-Matrix team's
    for body in ({"changed": {"approval:x:y": "reopen"}}, {"sites": {a: "keep"}}):
        refused = s.http.post(URL, json=body, headers=me)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"] == (
            "Redoing a stage and per-site choices are the Z-Matrix team's"
        )

    preview = s.http.post(URL + "/preview", json={}, headers=me)
    assert preview.status_code == 200, preview.text
    found = preview.json()
    assert (found["counts"]["moves"], found["counts"]["later"]) == (2, 1)
    [waiting] = [x for x in found["sites"] if x["outcome"] == "later"]
    assert (waiting["code"], waiting["reason"]) == (
        stuck,
        "moves once it is past Review site draft",
    )
    assert [(g["stage"], [x["name"] for x in g["steps"]]) for g in found["not_run"]] == [
        ("bd_qualification", ["Fire NOC upload"])
    ]

    opened = s.http.post(URL, json={}, headers=me)
    assert opened.status_code == 201, opened.text
    change = opened.json()
    assert (change["started_as"], change["status"], change["codes"]) == ("admin", "open", None)
    again = s.http.post(URL, json={}, headers=me)
    assert again.status_code == 409, again.text
    assert again.json()["detail"] == "A release change is open: change it or stop it"
    # the owner sees, and would edit, the same one
    theirs = owner(s, "GET", "/release-change").json()["change"]
    assert (theirs["id"], theirs["started_as"]) == (change["id"], "admin")
    assert owner(s, "POST", "/release-change", json={}).status_code == 409

    assert worker_pass(s) == Counter(release_change_moving=2)
    wait_for_operaton(s)
    assert worker_pass(s) == Counter(release_change_later=1)  # nothing moved: 10 minutes
    assert worker_pass(s) == Counter()
    assert (release_of(a), release_of(b), release_of(stuck)) == (2, 2, 1)

    s.shortlist(stuck)  # past Review site draft, on v1
    edited = s.http.patch(URL, json={}, headers=me)  # an edit has the worker look now
    assert edited.status_code == 200, edited.text
    assert worker_pass(s) == Counter(release_change_moving=1)
    wait_for_operaton(s)
    assert worker_pass(s) == Counter(release_change_done=1)
    assert release_of(stuck) == 2

    done = s.http.get(URL, headers=me).json()
    assert (done["change"]["status"], done["change"]["moved"], done["older"]) == ("done", 3, [])
    assert [m["change_by"] for m in done["moves"]] == ["admin", "admin"]
    assert s.http.post(URL + "/stop", headers=me).status_code == 404  # none open
    nothing = s.http.post(URL, json={}, headers=me)
    assert nothing.status_code == 409, nothing.text
    assert nothing.json()["detail"] == "Nothing on an older release"


def test_stop_and_a_new_publish_close_the_change(admin: Site) -> None:
    s = admin
    assert s.publish()["version"] == 1
    s.start()
    vault_sql(
        "pilot",
        "update app.drafts set workflow = %s::jsonb",
        without_review_with_fire_noc(V2_LABEL),
    )
    assert s.publish()["version"] == 2
    me = s.as_user("bd2")
    assert s.http.post(URL, json={}, headers=me).status_code == 201
    assert s.http.post(URL + "/stop", headers=me).status_code == 204
    assert worker_pass(s) == Counter()  # stopped: nothing new starts
    sql = "select status, closed_at is not null from app.release_changes"
    assert vault_sql("pilot", sql) == [("stopped", True)]

    # a publish with "Move running sites" opens a change with the defaults, in place of one open
    assert owner(s, "POST", "/release-change", json={}).status_code == 201
    published = owner(s, "POST", "/publish", json={"move_running": True})
    assert published.status_code == 200, published.text
    sql = "select started_as, status from app.release_changes order by created_at"
    assert vault_sql("pilot", sql) == [
        ("admin", "stopped"),
        ("owner", "superseded"),
        (None, "open"),
    ]

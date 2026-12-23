"""Issue 528: a test person holds a set of department levels, roles and regions, in the
rehearsal cast, Add a member and the preview studio, as a real person can on People."""

import asyncio
import copy
import uuid
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient

from zm_api import auth, preview, rehearsal, scope
from zm_api.context import Preview, Seat, parse_persona, token_persona
from zm_api.errors import UnprocessableContent
from zm_api.registry import Client
from zm_schema import validate

from .conftest import JWT_SECRET, bearer, token
from .test_preview import _mine, _view, api, preview_token, state  # noqa: F401 (fixtures)
from .test_publish_unit import matrix_retail
from .test_rehearsal_cast_unit import _routes, _Vault

HEADS = "One person heads Legal and Design"


def with_people(doc: dict[str, Any] | None = None) -> dict[str, Any]:
    """matrix-retail with a role outside departments and a brief that says one person heads
    Legal and Design."""
    doc = copy.deepcopy(doc or matrix_retail())
    doc["org"]["roles"] = [{"key": "auditor", "name": "Auditor"}]
    doc["brief"] = {
        "items": [
            {
                "id": "actors_heads",
                "part": "actors",
                "ask": "Who heads the teams?",
                "state": "answered",
                "answer": HEADS,
                "people": [
                    {
                        "name": "Head of Legal and Design",
                        "memberships": [
                            {"department": "legal", "level": 2},
                            {"department": "design", "level": 2},
                        ],
                    }
                ],
            }
        ]
    }
    return doc


# --- the cast ------------------------------------------------------------------------------------


def test_a_role_outside_departments_is_a_member_with_that_role_and_no_department() -> None:
    cast = {r["email"]: r for r in rehearsal.cast_of("pilot", with_people())}
    auditor = cast["auditor@pilot.rehearsal.test"]
    assert (auditor["memberships"], auditor["roles"]) == ([], ["auditor"])
    assert auditor["reports_to"] is None and not auditor["admin"]


def test_a_person_the_brief_describes_is_one_member_holding_both_departments() -> None:
    cast = {r["email"]: r for r in rehearsal.cast_of("pilot", with_people())}
    head = cast["head.of.legal.and.design@pilot.rehearsal.test"]
    assert head["memberships"] == [
        {"department": "legal", "level": 2, "region": None},
        {"department": "design", "level": 2, "region": None},
    ]
    assert head["name"] == "Head of Legal and Design (Legal L2 + Design L2)"
    assert len(cast) == 13 + 2  # the levels, the role holder, the described person
    assert rehearsal.cast_of("pilot", with_people()) == list(cast.values())  # same emails again


def test_two_people_never_share_an_email() -> None:
    """One email is one login: a brief person named like a role's holder, or like another brief
    person, gets their positions in it too. The same again on the next cast."""
    doc = with_people()
    doc["org"]["roles"].append({"key": "business_admin", "name": "Business admin"})
    [one] = doc["brief"]["items"][0]["people"]
    pair = [{"department": "legal", "level": 1}, {"department": "design", "level": 1}]
    twin = [{"department": "legal", "level": 1}, {"department": "design", "level": 2}]
    doc["brief"]["items"][0]["people"] = [
        {**one, "name": "Business admin"},
        {**one, "name": "Asha", "memberships": pair},
        {**one, "name": "Asha", "memberships": twin},
    ]
    cast = rehearsal.cast_of("pilot", doc)
    emails = [r["email"] for r in cast]
    assert len(set(emails)) == len(emails) == 13 + 2 + 3
    by_email = {r["email"].partition("@")[0]: r for r in cast}
    assert by_email["business.admin"]["roles"] == ["business_admin"]
    assert len(by_email["business.admin.legal.l2.design.l2"]["memberships"]) == 2
    assert {"asha", "asha.legal.l1.design.l2"} <= set(by_email)
    assert rehearsal.cast_of("pilot", doc) == cast


def test_a_regional_role_is_held_for_a_region_so_it_shows_cases() -> None:
    """#510: held for no region it would show none. A department level's region is taken when
    the person has one, else the org's first."""
    doc = with_people()
    doc["org"]["regions"] = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    doc["org"]["roles"].append(
        {"key": "biz", "name": "Business admin", "sees": {"region_from": "zone"}}
    )
    cast = {r["email"].partition("@")[0]: r for r in rehearsal.cast_of("pilot", doc)}
    assert cast["biz"]["role_regions"] == {"biz": "west"}
    assert cast["auditor"]["role_regions"] == {}  # it doesn't see by region
    east = Preview((Seat("legal", 1, "east"),), "", ("biz",))
    assert preview.role_regions(doc, east) == {"biz": "east"}
    held = preview.holdings(SimpleNamespace(workflow=doc, who=east))  # type: ignore[arg-type]
    assert scope.role_admits(doc, held, {"zone": "east"})
    assert not scope.role_admits(doc, held, {"zone": "west"})


def test_only_answered_brief_people_are_cast() -> None:
    doc = with_people()
    doc["brief"]["items"][0]["state"] = "open"
    emails = {r["email"] for r in rehearsal.cast_of("pilot", doc)}
    assert "head.of.legal.and.design@pilot.rehearsal.test" not in emails


def test_a_brief_person_must_fit_the_org() -> None:
    doc = with_people()
    assert validate(doc) == []
    doc["brief"]["items"][0]["people"] = [
        {"name": "X", "memberships": [{"department": "nope", "level": 1}], "roles": ["cfo"]},
        {"name": "Y"},
    ]
    found = {(e.path, e.message) for e in validate(doc)}
    assert found == {
        ("brief.items[0].people[0].memberships[0].department", "no department 'nope'"),
        ("brief.items[0].people[0].roles[0]", "no role 'cfo'"),
        ("brief.items[0].people[1]", "'Y' holds no department level or role"),
    }


# --- Add a member --------------------------------------------------------------------------------


def test_a_member_may_hold_several_departments_or_only_roles(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _routes(monkeypatch, _Vault(), rows)

    async def draft_release(_ctx: Any) -> Any:
        return SimpleNamespace(workflow=with_people())

    monkeypatch.setattr(rehearsal.preview, "draft_release", draft_release)

    def add(**body: Any) -> Any:
        return asyncio.run(rehearsal.add_member(uuid.uuid4(), rehearsal.MemberIn(**body), r.ctx))

    memberships = [{"department": "legal", "level": 2}, {"department": "design", "level": 2}]
    add(name="Both", memberships=memberships)
    add(name="Only a role", department=None, level=None, roles=["auditor"])
    [([both], _), ([role], _)] = r.seeded
    assert [m["department"] for m in both["memberships"]] == ["legal", "design"]
    assert (role["memberships"], role["roles"]) == ([], ["auditor"])


def test_a_member_with_nothing_or_a_department_twice_is_refused(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _routes(monkeypatch, _Vault(), rows)

    def add(**body: Any) -> Any:
        return asyncio.run(rehearsal.add_member(uuid.uuid4(), rehearsal.MemberIn(**body), r.ctx))

    with pytest.raises(UnprocessableContent) as refused:
        add(name="Nobody")
    assert [e.path for e in refused.value.errors] == ["/memberships"]
    twice = [{"department": "legal", "level": 1}, {"department": "legal", "level": 2}]
    with pytest.raises(UnprocessableContent) as refused:
        add(name="Twice", memberships=twice, roles=["nope"])
    assert [e.path for e in refused.value.errors] == ["/memberships/1", "/roles/0"]
    assert r.seeded == []


# --- preview -------------------------------------------------------------------------------------


def test_persona_keys_name_several_levels_and_roles() -> None:
    assert parse_persona("legal:2,design:2") == Preview(
        (Seat("legal", 2), Seat("design", 2)), "legal:2,design:2"
    )
    assert parse_persona("+auditor") == Preview((), "+auditor", ("auditor",))
    assert parse_persona("legal:2@west+cfo+auditor") == Preview(
        (Seat("legal", 2, "west"),), "legal:2@west+cfo+auditor", ("cfo", "auditor")
    )
    for bad in ("", "+", "legal:2,", "legal", "legal:2++cfo", ",".join(["a:1"] * 21)):
        assert parse_persona(bad) is None, bad
    who = Preview((Seat("legal", 2), Seat("design", 2, "west")), "", ("cfo",))
    assert preview.key(who) == "legal:2,design:2@west+cfo"
    assert parse_persona(preview.key(who)) == Preview(who.seats, preview.key(who), who.roles)


def test_a_token_made_before_several_positions_still_reads() -> None:
    assert token_persona({"department": "legal", "level": 1}) == Preview.of("legal", 1)
    claim = {"memberships": [{"department": "legal", "level": 1, "region": None}], "roles": []}
    assert token_persona(claim) == Preview.of("legal", 1)
    for bad in (None, {"memberships": []}, {"memberships": [{"department": 1, "level": 1}]}):
        assert token_persona(bad) is None, bad


def test_the_combined_person_sees_both_teams_work() -> None:
    release = preview.build("pilot-local", with_people())
    both = _view("pilot-local", release, Preview((Seat("legal", 2), Seat("design", 2)), ""))
    assert both.who.label == "Head of Legal and Design (Legal L2 + Design L2)"
    legal = _mine(_view("pilot-local", release, Preview.of("legal", 2)))
    design = _mine(_view("pilot-local", release, Preview.of("design", 2)))
    mine = _mine(both)
    assert legal and design
    # every step either team may claim is theirs; one held by Design's own first mock person is
    # theirs as Design's lead: both teams' work is in their team list
    unheld = {t.id for c in both.data.cases for t in c.open if t.assignee is None}
    assert (legal | design) & unheld <= mine
    team = {t.id for t in preview.list_tasks(both, "team", None, None)}
    assert legal | design <= team
    seen = preview.seen_codes(both)
    for one in ("legal", "design"):
        assert preview.seen_codes(_view("pilot-local", release, Preview.of(one, 2))) <= seen


def test_a_role_only_persona_has_no_department() -> None:
    release = preview.build("pilot-local", with_people())
    view = _view("pilot-local", release, Preview((), "", ("auditor",)))
    assert view.who.label == "Auditor" and view.levels == {}
    assert view.person.groups == {"role__auditor"}


def test_the_owner_lists_and_opens_combined_personas(
    api: TestClient,  # noqa: F811
    rows: dict[str, Client],
    state: dict[str, Any],  # noqa: F811
) -> None:
    state["draft"] = with_people(state["draft"])
    owner = bearer(token("owner", client=None))
    url = f"/owner/clients/{rows['pilot-local'].id}"
    listed = {
        p["key"]: p["label"] for p in api.get(f"{url}/preview/personas", headers=owner).json()
    }
    assert listed["legal:2,design:2"] == "Head of Legal and Design (Legal L2 + Design L2)"
    assert listed["+auditor"] == "Auditor"

    body = {"as": {"memberships": [{"department": "legal", "level": 2}], "roles": ["auditor"]}}
    out = api.post(f"{url}/preview-token", json=body, headers=owner)
    assert out.status_code == 200, out.text
    claims = jwt.decode(out.json()["access_token"], JWT_SECRET, algorithms=["HS256"])
    assert claims["as"]["roles"] == ["auditor"] and claims["label"] == "Auditor (Legal L2)"
    bad = {"as": {"memberships": [{"department": "legal", "level": 9}]}}
    assert api.post(f"{url}/preview-token", json=bad, headers=owner).status_code == 422

    me = api.get(
        "/app/me", headers={**bearer(preview_token()), "X-Preview-As": "legal:2,design:2"}
    ).json()
    assert [m["department"] for m in me["memberships"]] == ["legal", "design"]
    assert me["preview_as"]["persona"] == "legal:2,design:2"
    token_ = auth.preview_token(uuid.uuid4(), "pilot-local", Preview((), "Auditor", ("auditor",)))
    me = api.get("/app/me", headers=bearer(token_.access_token)).json()
    assert me["memberships"] == [] and me["preview_as"]["role"] == "Auditor"

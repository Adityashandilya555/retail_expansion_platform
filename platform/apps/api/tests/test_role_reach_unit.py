"""#510: a role outside the departments has its own reach (scope, pages, people)."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

from zm_api import people, scope
from zm_schema.models import Region, Role

from .test_scope import org


def with_roles(*roles: dict[str, Any], legal: str | None = "own") -> dict[str, Any]:
    wf = org(legal={1: legal}, bd={1: None})
    wf["org"]["roles"] = list(roles)
    wf["fields"] = {
        "zone": {"type": "select", "options": [{"id": "west"}, {"id": "east"}]},
        "format": {"type": "select", "options": [{"id": "flagship"}, {"id": "kiosk"}]},
    }
    return wf


NO_REGION: frozenset[str] = frozenset()

OBSERVER = {"key": "observer", "name": "Observer", "sees": "all", "read_only": True}
BIZ = {"key": "biz", "name": "Business admin", "sees": {"region_from": "zone"}}
FLAGSHIP = {
    "key": "flag",
    "name": "Flagship lead",
    "sees": {"when": {"field": "format", "op": "eq", "value": "flagship"}},
}


def test_a_role_that_sees_all_widens_scope() -> None:
    wf = with_roles(OBSERVER)
    assert scope.scope_of(wf, {}, False) == "own"
    assert scope.scope_of(wf, {}, False, {"observer": NO_REGION}) == "all"
    assert scope.scope_of(wf, {"legal": 1}, False, {"observer": NO_REGION}) == "all"


def test_no_role_sees_and_no_limit_keeps_everyone_seeing_everything() -> None:
    plain = {"key": "cfo", "name": "CFO"}
    wf = with_roles(plain, legal=None)
    assert scope.scope_of(wf, {}, False) == "all"
    # a role that limits makes the release restricted, as a level's scope would
    assert scope.scope_of(with_roles(plain, BIZ, legal=None), {}, False) == "own"
    assert scope.scope_of(with_roles(OBSERVER, legal=None), {}, False) == "all"


def test_a_role_held_for_west_admits_west_cases_only() -> None:
    wf = with_roles(BIZ)
    held = {"biz": frozenset({"west"})}
    assert scope.role_reads(wf, held) == {"zone"}
    assert scope.role_admits(wf, held, {"zone": "west"})
    assert not scope.role_admits(wf, held, {"zone": "east"})
    assert not scope.role_admits(wf, held, {})
    # held with no region: no region's cases
    assert scope.role_reads(wf, {"biz": NO_REGION}) == set()
    assert not scope.role_admits(wf, {"biz": NO_REGION}, {"zone": "west"})
    # a role the release no longer has gives nothing
    assert not scope.role_admits(with_roles(), held, {"zone": "west"})


def test_a_role_that_sees_by_a_condition() -> None:
    wf = with_roles(FLAGSHIP)
    assert scope.role_reads(wf, {"flag": NO_REGION}) == {"format"}
    assert scope.role_admits(wf, {"flag": NO_REGION}, {"format": "flagship"})
    assert not scope.role_admits(wf, {"flag": NO_REGION}, {"format": "kiosk"})


class Rows:
    """A connection that answers every statement with `rows`, and keeps the statements."""

    def __init__(self, *rows: Any) -> None:
        self.rows, self.sql = rows, ""

    async def execute(self, sql: Any, params: Any = None) -> Any:
        self.sql = str(sql)
        return self.rows


def test_covering_someone_with_the_same_role_adds_their_region() -> None:
    """An East Business admin covering the West one while they are away sees both regions."""
    conn: Any = Rows(
        SimpleNamespace(role="biz", region="west"), SimpleNamespace(role="biz", region="east")
    )
    held = asyncio.run(scope.holdings(conn, uuid.uuid4()))
    assert held == {"biz": frozenset({"west", "east"})}
    wf = with_roles(BIZ)
    assert scope.role_admits(wf, held, {"zone": "west"})
    assert scope.role_admits(wf, held, {"zone": "east"})
    # covering someone with no region adds none, and never means every region
    assert scope.holdings_of([("biz", "east"), ("biz", None)]) == {"biz": frozenset({"east"})}
    assert scope.holdings_of([("biz", None)]) == {"biz": NO_REGION}


def test_a_condition_on_an_empty_field_admits_a_case_without_it() -> None:
    """The case has no value row for the field at all; the live list agrees with the preview."""
    empty = {**FLAGSHIP, "sees": {"when": {"field": "format", "op": "is_empty"}}}
    wf, held = with_roles(empty, BIZ), {"flag": NO_REGION, "biz": frozenset({"west"})}
    assert scope.role_admits(wf, {"flag": NO_REGION}, {})
    conn: Any = Rows(
        SimpleNamespace(code="A", field=None, value=None),
        SimpleNamespace(code="B", field="format", value="kiosk"),
        SimpleNamespace(code="C", field="format", value="kiosk"),
        SimpleNamespace(code="C", field="zone", value="west"),
    )
    assert asyncio.run(scope.granted(conn, wf, held)) == {"A", "C"}
    assert "left join" in conn.sql


def test_granted_codes_add_to_what_a_scope_admits() -> None:
    v = scope.Viewer("own", own=frozenset({"A"}), granted=frozenset({"B"}))
    assert v.admits("A") and v.admits("B") and not v.admits("C")


def test_a_region_only_for_a_held_role_that_sees_by_region() -> None:
    org_roles = [Role.model_validate(r) for r in (OBSERVER, BIZ)]
    regions = [Region(key="west", name="West")]
    errors = people.role_region_errors(
        org_roles,
        regions,
        ["biz", "observer"],
        {"biz": "west", "observer": "west", "cfo": "west"},
    )
    assert {e.path: e.message for e in errors} == {
        "/role_regions/observer": "observer doesn't see by region",
        "/role_regions/cfo": "They don't hold cfo",
    }
    bad = people.role_region_errors(org_roles, regions, ["biz"], {"biz": "north"})
    assert [e.message for e in bad] == ["north isn't a region in the published release"]


def test_the_agent_sets_a_roles_reach_and_a_page_audience_names_it() -> None:
    from zm_api.agent import tools

    doc: dict[str, Any] = {
        "org": {"departments": [], "roles": []},
        "flows": [],
        "apps": {"pages": [], "nav": [{"page": "biz", "visible_to": ["role:observer"]}]},
    }
    args = {"draft_sha256": "x", "name": "Observer", "department": None}
    reach = {"sees": "all", "may": [], "read_only": True}
    patch = tools.add_role(doc, tools.NewRole(key="observer", **args, **reach))
    # an empty `may` stays out of the draft
    want = {"key": "observer", "name": "Observer", "sees": "all", "read_only": True}
    assert patch[0]["value"] == want
    doc["org"]["roles"] = [patch[0]["value"]]
    changed = tools.update_role(
        doc, tools.RoleChanges(role="observer", **args, sees=None, may=["hold"], read_only=False)
    )
    ops = {(o["op"], o["path"].rsplit("/", 1)[1]) for o in changed}
    assert {("remove", "sees"), ("add", "may"), ("remove", "read_only")} <= ops
    assert tools._role_uses(doc)["observer"] == ["menu item 'biz' (audience)"]

"""Issue 256: manager variables at case start and submit, the refusal and the fallback."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import tasks
from zm_api.errors import UnprocessableContent

ASHA, RAVI, MEERA, PRIYA = "a" * 8, "r" * 8, "m" * 8, "p" * 8
PEOPLE = {  # id -> (name, reports_to, active)
    ASHA: ("Asha", RAVI),
    RAVI: ("Ravi", MEERA),
    MEERA: ("Meera", None),
    PRIYA: ("Priya", None),
}


class _Result:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def mappings(self) -> "_Result":
        return self

    def one_or_none(self) -> dict[str, Any] | None:
        return self.row


class _Conn:
    async def execute(self, _sql: Any, params: dict[str, Any]) -> _Result:
        found = PEOPLE.get(params["id"])
        return _Result(None if found is None else {"name": found[0], "manager": found[1]})


def _ctx() -> Any:
    @asynccontextmanager
    async def connect() -> Any:
        yield _Conn()

    return SimpleNamespace(db=SimpleNamespace(connect=connect))


def flow(*links: dict[str, Any]) -> dict[str, Any]:
    task = {"id": "capex", "performer": {"initiator": True}, "approval": {"chain": list(links)}}
    return {"key": "f", "stages": [{"key": "s", "tasks": [task]}]}


def mgr(**a: Any) -> dict[str, Any]:
    return {"approver": {"manager_of": "initiator"} | a}


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_up_one_then_two_are_ravi_then_meera() -> None:
    f = flow(mgr(up=1), mgr(up=2))
    assert run(tasks.managers(_ctx(), f, "initiator", ASHA)) == {
        "initiator_manager_1": RAVI,
        "initiator_manager_2": MEERA,
    }


def test_a_flow_without_manager_steps_sets_nothing() -> None:
    plain = flow({"approver": {"department": "bd", "level": 2}})
    assert run(tasks.managers(_ctx(), plain, "initiator", PRIYA)) == {}
    assert run(tasks.field_managers(_ctx(), plain, {"owner": PRIYA})) == {}


def test_no_manager_and_no_fallback_is_a_422_naming_them() -> None:
    with pytest.raises(UnprocessableContent) as e:
        run(tasks.managers(_ctx(), flow(mgr()), "initiator", PRIYA))
    assert e.value.detail == "Priya has no manager set; ask your client admin"
    with pytest.raises(UnprocessableContent) as e:  # up 2: Ravi's manager Meera has none
        run(tasks.managers(_ctx(), flow(mgr(up=2)), "initiator", RAVI))
    assert e.value.detail == "Meera has no manager set; ask your client admin"


def test_a_fallback_leaves_the_variable_empty_for_the_fallback_group() -> None:
    f = flow(mgr(fallback={"department": "bd", "level": 2}))
    assert run(tasks.managers(_ctx(), f, "initiator", PRIYA)) == {"initiator_manager_1": ""}


def test_one_step_without_a_fallback_makes_the_manager_required() -> None:
    f = flow(mgr(fallback={"department": "bd", "level": 2}), mgr())
    assert tasks.manager_steps(f) == {"initiator": {1: False}}
    with pytest.raises(UnprocessableContent):
        run(tasks.managers(_ctx(), f, "initiator", PRIYA))


def test_a_submitted_user_field_sets_its_managers_and_is_required() -> None:
    f = flow({"approver": {"manager_of": "owner", "up": 1}})
    assert run(tasks.field_managers(_ctx(), f, {"owner": ASHA})) == {"owner_manager_1": RAVI}
    assert run(tasks.field_managers(_ctx(), f, {"other": ASHA})) == {}
    assert "owner" in tasks.assignee_fields(f)
    with pytest.raises(UnprocessableContent) as e:
        run(tasks.field_managers(_ctx(), f, {"owner": PRIYA}))
    assert e.value.errors is not None and e.value.errors[0].path == "/owner"


def test_a_region_field_is_required_where_it_shows() -> None:
    f = flow({"approver": {"department": "legal", "level": 2, "region_from": "site_region"}})
    assert "site_region" in tasks.assignee_fields(f)


def test_a_region_membership_puts_the_person_in_its_region_group_too() -> None:
    """Issue 256 (Codex review): the API's own groups hold `<dept>__L<n>__r_<region>`, as the
    engine's mirror does, so a West L2 member lists, opens and claims a West approval."""
    from uuid import uuid4

    from zm_api.tasks import Person

    west = Person(uuid4(), {"legal": 2, "bd": 1}, frozenset(), {"legal": "west"})
    assert west.groups == {"legal__L2", "bd__L1", "legal__L2__r_west"}
    assert Person(uuid4(), {"legal": 2}).groups == {"legal__L2"}  # no regions: as before


def test_a_region_approval_is_delegated_only_within_its_department_level_and_region() -> None:
    """Issue 256 (Codex review): asking a colleague about `legal__L2__r_west` needs Legal L2+
    in West; a level approval still needs only the level."""
    from zm_api.delegation import _could_approve

    west = {"department": "legal", "level": 2, "region": "west"}
    assert _could_approve(west, {"legal": 2}, {"legal": "west"})
    assert _could_approve(west, {"legal": 3}, {"legal": "west"})
    assert not _could_approve(west, {"legal": 2}, {"legal": "east"})
    assert not _could_approve(west, {"legal": 2}, {})
    assert not _could_approve(west, {"legal": 1}, {"legal": "west"})
    level = {"department": "legal", "level": 2}
    assert _could_approve(level, {"legal": 2}, {})
    assert _could_approve(None, {}, {})


def test_a_role_approval_is_delegated_only_to_a_holder_of_the_role() -> None:
    """Issue 509: asking a colleague about a role step needs the role, whatever their levels."""
    from zm_api.delegation import _could_approve

    admin = {"role": "business_admin"}
    assert _could_approve(admin, {}, {}, {"business_admin"})
    assert not _could_approve(admin, {"finance": 3}, {}, {"cfo"})
    assert not _could_approve(admin, {"finance": 3}, {})

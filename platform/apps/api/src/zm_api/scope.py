"""Which cases a user sees (#56, S3-D4): their level's `scope`.

- `own`: cases they started, committed a step in (a pending or refused submission doesn't
  count), or have an open task in (theirs or their groups' unclaimed one, as their inbox lists it).
- `department`: own, plus every case that has reached a stage of one of their departments (a
  task of that department, open or done).
- `all`: every case of the client.

Someone in several departments gets the widest scope of their levels; a client admin sees all;
someone with no membership only their own, once any level restricts scope. The rules come from
the active release's org. A case outside a user's scope doesn't exist for them: 404, like
another client's code (`cases.get_case`). A release whose levels set no scope (or only `all`)
keeps v1's "everyone sees every case".
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases

Scope = Literal["own", "department", "all"]
WIDTH: dict[str, int] = {"own": 0, "department": 1, "all": 2}


def level_scopes(workflow: Mapping[str, Any], levels: Mapping[str, int]) -> dict[str, str]:
    """Department → the scope of the user's level in it. A level the ladder no longer has (the
    ladder shrank under a membership) is `own`: a lost rule never widens access."""
    out: dict[str, str] = {}
    for d in workflow.get("org", {}).get("departments", []):
        n = levels.get(d["key"])
        if n is None:
            continue
        level = next((lv for lv in d["levels"] if lv["n"] == n), None)
        found = "own" if level is None else level.get("scope", "all")
        out[d["key"]] = found if found in WIDTH else "own"
    return out


def _unrestricted(workflow: Mapping[str, Any]) -> bool:
    """No level restricts anything: v1, everyone sees every case."""
    return all(
        lv.get("scope", "all") == "all"
        for d in workflow["org"]["departments"]
        for lv in d["levels"]
    )


def scope_of(workflow: Mapping[str, Any] | None, levels: Mapping[str, int], admin: bool) -> Scope:
    """The widest scope among the user's levels in `workflow`'s org (unset = `all`)."""
    if admin or workflow is None or _unrestricted(workflow):
        return "all"
    found = level_scopes(workflow, levels).values()
    if not found:
        return "own"
    return max(found, key=lambda sc: WIDTH[sc])  # type: ignore[return-value]


@dataclass(frozen=True)
class Viewer:
    scope: Scope
    departments: frozenset[str] = frozenset()
    """The departments where the user's level reaches department-wide (`department` or wider)."""
    own: frozenset[str] = field(default_factory=frozenset)
    """Case codes the user started or submitted in, plus those of their open tasks."""
    reached: frozenset[str] = field(default_factory=frozenset)
    """For `department`: codes of the cases that reached one of `departments` (`cases.viewer`)."""

    @property
    def seen(self) -> frozenset[str]:
        """Every code a restricted scope admits."""
        return self.own | (self.reached if self.scope == "department" else frozenset())

    def admits(self, code: str) -> bool:
        return self.scope == "all" or code in self.seen


async def user_scope(
    conn: AsyncConnection, user_id: UUID, levels: Mapping[str, int]
) -> tuple[Scope, Mapping[str, Any] | None]:
    """The user's scope and the active release's workflow it came from: two small reads, no
    submissions and no tasks."""
    release = await releases.active_release(conn)
    admin = (
        await conn.execute(
            text("select is_client_admin from app.users where id = :u"), {"u": user_id}
        )
    ).scalar_one_or_none()
    workflow = release.workflow if release else None
    return scope_of(workflow, levels, bool(admin)), workflow


async def viewer(
    conn: AsyncConnection, user_id: UUID, levels: Mapping[str, int], open_codes: Iterable[str]
) -> Viewer:
    """`open_codes`: the case codes of the user's inbox (`tasks.list_tasks(..., "mine")`)."""
    scope, workflow = await user_scope(conn, user_id, levels)
    if scope == "all":
        return Viewer("all")
    # department reach only where their level there has it: Legal L1 (`own`) who is also Ops L2
    # (`department`) sees the cases that reached Ops, not every case that reached Legal
    wide = frozenset(
        d
        for d, sc in level_scopes(workflow or {"org": {"departments": []}}, levels).items()
        if WIDTH[sc] >= WIDTH["department"]
    )
    rows = await conn.execute(
        text(
            "select code from app.cases where created_by = :u union select c.code from"
            " app.cases c join app.submissions s on s.case_id = c.id"
            " where s.submitted_by = :u and s.status = 'committed'"  # as `cases._reached`
        ),
        {"u": user_id},
    )
    own = frozenset({r.code for r in rows} | set(open_codes))
    return Viewer(scope, wide, own)


class _Stage(Protocol):
    department: str
    state: str


def reached(stages: Iterable[_Stage], submitted: Iterable[str] = ()) -> set[str]:
    """Departments the case has reached: its stages that have started (`cases.stage_states`),
    and those of the steps submitted in it (`submitted`: departments), which a stage forced back
    to `queued` by a close still counts."""
    return {s.department for s in stages if s.state != "queued"} | set(submitted)

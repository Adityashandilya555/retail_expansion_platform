"""Which cases a user sees (#56, S3-D4): their level's `scope`.

- `own`: cases they started, submitted a step in, or have an open task in (theirs or their
  groups' unclaimed one, as their inbox lists it).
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


def scope_of(workflow: Mapping[str, Any] | None, levels: Mapping[str, int], admin: bool) -> Scope:
    """The widest scope among the user's levels in `workflow`'s org (unset = `all`)."""
    if admin or workflow is None:
        return "all"
    every = [lv.get("scope", "all") for d in workflow["org"]["departments"] for lv in d["levels"]]
    if all(sc == "all" for sc in every):  # no level restricts anything: v1, everyone sees all
        return "all"
    found: list[str] = []
    for d in workflow["org"]["departments"]:
        n = levels.get(d["key"])
        if n is None:
            continue
        level = next((lv for lv in d["levels"] if lv["n"] == n), {})
        found.append(level.get("scope", "all"))
    if not found:
        return "own"
    widest = max(found, key=lambda s: WIDTH.get(s, 0))
    return widest if widest in WIDTH else "own"  # type: ignore[return-value]


@dataclass(frozen=True)
class Viewer:
    scope: Scope
    departments: frozenset[str] = frozenset()
    own: frozenset[str] = field(default_factory=frozenset)
    """Case codes the user started or submitted in, plus those of their open tasks."""

    def admits(self, code: str, reached: Iterable[str]) -> bool:
        """`reached`: the departments of the case's stages that have started."""
        if self.scope == "all" or code in self.own:
            return True
        return self.scope == "department" and bool(self.departments & set(reached))


async def viewer(
    conn: AsyncConnection, user_id: UUID, levels: Mapping[str, int], open_codes: Iterable[str]
) -> Viewer:
    """`open_codes`: the case codes of the user's inbox (`tasks.list_tasks(..., "mine")`)."""
    release = await releases.active_release(conn)
    admin = (
        await conn.execute(
            text("select is_client_admin from app.users where id = :u"), {"u": user_id}
        )
    ).scalar_one_or_none()
    scope = scope_of(release.workflow if release else None, levels, bool(admin))
    if scope == "all":
        return Viewer("all")
    rows = await conn.execute(
        text(
            "select code from app.cases where created_by = :u union select c.code from"
            " app.cases c join app.submissions s on s.case_id = c.id where s.submitted_by = :u"
        ),
        {"u": user_id},
    )
    own = frozenset({r.code for r in rows} | set(open_codes))
    return Viewer(scope, frozenset(levels), own)


class _Stage(Protocol):
    department: str
    state: str


def reached(stages: Iterable[_Stage]) -> set[str]:
    """Departments of the case's stages that have started (`cases.stage_states`)."""
    return {s.department for s in stages if s.state != "queued"}

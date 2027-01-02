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
and whose roles set no `sees` but `all` keeps v1's "everyone sees every case".

A role's holders (#510) also see what the role's `sees` gives: `all`, `own`, the cases of the
region the client admin gave them with the role (`{region_from}`), or those meeting a condition
(`{when}`), over each case's latest values. The widest of a person's levels and roles wins.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases
from zm_schema.conditions import evaluate
from zm_schema.models import Condition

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


Holdings = Mapping[str, frozenset[str]]
"""Role key → the regions the person holds it for (#510): their own and those of whoever they
cover today. Empty: held for no region, which is not every region."""


def holdings_of(rows: Iterable[tuple[str, str | None]]) -> dict[str, frozenset[str]]:
    """(role, region) rows as `Holdings`."""
    out: dict[str, frozenset[str]] = {}
    for role, region in rows:
        out[role] = out.get(role, frozenset()) | ({region} if region else set())
    return out


def role_sees(workflow: Mapping[str, Any] | None, holdings: Holdings) -> dict[str, Any]:
    """Each held role of `workflow`'s org that sets `sees` → its `sees`. A role the release no
    longer has gives nothing: a lost rule never widens access."""
    roles = {r["key"]: r for r in (workflow or {}).get("org", {}).get("roles") or []}
    return {k: roles[k]["sees"] for k in holdings if roles.get(k, {}).get("sees") is not None}


def _unrestricted(workflow: Mapping[str, Any]) -> bool:
    """No level and no role restricts anything: v1, everyone sees every case."""
    return all(
        lv.get("scope", "all") == "all"
        for d in workflow["org"]["departments"]
        for lv in d["levels"]
    ) and all(r.get("sees", "all") in (None, "all") for r in workflow["org"].get("roles") or [])


def scope_of(
    workflow: Mapping[str, Any] | None,
    levels: Mapping[str, int],
    admin: bool,
    holdings: Holdings | None = None,
) -> Scope:
    """The widest scope among the user's levels in `workflow`'s org (unset = `all`) and the
    roles they hold (`holdings`, #510): a role that sees `all` gives `all`; one that sees a region
    or a condition admits its cases on top of the scope (`role_admits`)."""
    if admin or workflow is None or _unrestricted(workflow):
        return "all"
    if "all" in role_sees(workflow, holdings or {}).values():
        return "all"
    found = level_scopes(workflow, levels).values()
    if not found:
        return "own"
    return max(found, key=lambda sc: WIDTH[sc])  # type: ignore[return-value]


def by_level(
    workflow: Mapping[str, Any] | None, levels: Mapping[str, int], department: str
) -> bool:
    """Whether somebody's level alone shows them a case with an open step of a stage of
    `department`: an open step means the case has reached it. Nothing is read; False: what else
    may show it to them (`cases.visible`) is still to be asked. `workflow`: the active release's."""
    if scope_of(workflow, levels, False) == "all":
        return True
    found = level_scopes(workflow or {"org": {"departments": []}}, levels).get(department, "own")
    return WIDTH[found] >= WIDTH["department"]


_CONDITION: TypeAdapter[Condition] = TypeAdapter(Condition)


def role_reads(workflow: Mapping[str, Any] | None, holdings: Holdings) -> set[str]:
    """The fields `role_admits` reads for these holdings: none when no held role sees by them."""
    out: set[str] = set()
    for key, sees in role_sees(workflow, holdings).items():
        if isinstance(sees, Mapping) and "region_from" in sees and holdings.get(key):
            out.add(sees["region_from"])
        elif isinstance(sees, Mapping) and "when" in sees:
            out |= _reads(sees["when"])
    return out


def _reads(node: Any) -> set[str]:
    if isinstance(node, Mapping):
        keys = ("field", "sum", "count")
        found = {v for k, v in node.items() if k in keys and isinstance(v, str)}
        return found.union(*(_reads(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(*(_reads(v) for v in node))
    return set()


def role_admits(
    workflow: Mapping[str, Any] | None, holdings: Holdings, values: Mapping[str, Any]
) -> bool:
    """Whether a held role's `sees` admits a case whose latest field values are `values`: its
    region field holds the region the person holds the role for, or its condition holds. A
    region role held with no region, or a condition that can't be read, admits nothing."""
    types = {k: f.get("type", "text") for k, f in (workflow or {}).get("fields", {}).items()}
    for key, sees in role_sees(workflow, holdings).items():
        if sees == "all":
            return True
        if not isinstance(sees, Mapping):
            continue
        if "region_from" in sees:
            if values.get(sees["region_from"]) in holdings[key]:
                return True
        elif "when" in sees:
            try:
                if evaluate(_CONDITION.validate_python(sees["when"]), values, types):
                    return True
            except (ValidationError, ValueError, TypeError):
                continue  # refused by validation; never widens access
    return False


@dataclass(frozen=True)
class Viewer:
    scope: Scope
    departments: frozenset[str] = frozenset()
    """The departments where the user's level reaches department-wide (`department` or wider)."""
    own: frozenset[str] = field(default_factory=frozenset)
    """Case codes the user started or submitted in, plus those of their open tasks."""
    reached: frozenset[str] = field(default_factory=frozenset)
    """For `department`: codes of the cases that reached one of `departments` (`cases.viewer`)."""
    granted: frozenset[str] = field(default_factory=frozenset)
    """Codes a held role's `sees` admits (#510): its region's cases, or those meeting its rule."""

    @property
    def seen(self) -> frozenset[str]:
        """Every code a restricted scope admits."""
        return (
            self.own | (self.reached if self.scope == "department" else frozenset()) | self.granted
        )

    def admits(self, code: str) -> bool:
        return self.scope == "all" or code in self.seen


async def holdings_of_all(
    conn: AsyncConnection, people: Iterable[UUID]
) -> dict[UUID, dict[str, frozenset[str]]]:
    """`holdings` of each of these who hold any."""
    rows = await conn.execute(
        text(
            "select u.id, h.role, h.region from app.users u join app.role_holders h"
            " on h.user_id = u.id or h.user_id in"
            " (select a.user_id from app.away a join app.users p on p.id = a.user_id"
            " and p.status = 'active' where a.cover = u.id"
            " and current_date between a.starts_on and a.ends_on) where u.id = any(:ids)"
        ),
        {"ids": sorted(set(people))},
    )
    found: dict[UUID, list[tuple[str, str | None]]] = {}
    for r in rows:
        found.setdefault(r.id, []).append((r.role, r.region))
    return {u: holdings_of(held) for u, held in found.items()}


async def holdings(conn: AsyncConnection, user_id: UUID) -> dict[str, frozenset[str]]:
    """The roles the user holds, each with its regions (#510), and those of everyone they cover
    today (an out-of-office window, #232), as `tasks.person` reads their roles: East's Business
    admin covering West's sees both."""
    rows = await conn.execute(
        text(
            "select role, region from app.role_holders where user_id = :u or user_id in"
            " (select a.user_id from app.away a join app.users p on p.id = a.user_id"
            " and p.status = 'active' where a.cover = :u"
            " and current_date between a.starts_on and a.ends_on)"
        ),
        {"u": user_id},
    )
    return holdings_of((r.role, r.region) for r in rows)


async def user_scope(
    conn: AsyncConnection, user_id: UUID, levels: Mapping[str, int]
) -> tuple[Scope, Mapping[str, Any] | None]:
    """The user's scope and the active release's workflow it came from: three small reads, no
    submissions and no tasks."""
    release = await releases.active_release(conn)
    admin = (
        await conn.execute(
            text("select is_client_admin from app.users where id = :u"), {"u": user_id}
        )
    ).scalar_one_or_none()
    workflow = release.workflow if release else None
    if admin or workflow is None or _unrestricted(workflow):
        return "all", workflow
    held = await holdings(conn, user_id)
    return scope_of(workflow, levels, False, held), workflow


async def granted(
    conn: AsyncConnection, workflow: Mapping[str, Any] | None, held: Holdings
) -> frozenset[str]:
    """The codes of the cases a held role's `sees` admits (#510), from each case's latest value
    of just the fields the roles read: one query, none when no held role sees by fields. A case
    with none of those values counts too: a condition may be that a field is empty."""
    reads = role_reads(workflow, held)
    if not reads:
        return frozenset()
    rows = await conn.execute(
        text(
            "select c.code, v.field, v.value from app.cases c left join ("
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where field = any(:f) order by case_id, field, at desc, id desc"
            ") v on v.case_id = c.id"
        ),
        {"f": sorted(reads)},
    )
    values: dict[str, dict[str, Any]] = {}
    for r in rows:
        mine = values.setdefault(r.code, {})
        if r.field is not None:
            mine[r.field] = r.value
    return frozenset(c for c, v in values.items() if role_admits(workflow, held, v))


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
    by_role = await granted(conn, workflow, await holdings(conn, user_id))
    return Viewer(scope, wide, own, granted=by_role)


class _Stage(Protocol):
    department: str
    state: str


def reached(stages: Iterable[_Stage], submitted: Iterable[str] = ()) -> set[str]:
    """Departments the case has reached: its stages that have started (`cases.stage_states`),
    and those of the steps submitted in it (`submitted`: departments), which a stage forced back
    to `queued` by a close still counts."""
    return {s.department for s in stages if s.state != "queued"} | set(submitted)

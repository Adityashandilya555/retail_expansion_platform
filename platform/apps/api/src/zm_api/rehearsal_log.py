"""The rehearsal log (issue 362): what happened to a client's versions in rehearsal, newest first.

One read over what is already recorded: releases (`app.releases`), moves of running sites
(`app.case_migrations`), imports and sample batches (`app.imports`) and the purge (issue 363, the
provisioning step `release`). A move's changed decisions (issues 366 and 367: its `rechecks`) show
when the move recorded any; before that column exists the move simply has none.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from zm_api.context import owner_router
from zm_api.drafts import OwnedClient

Kind = Literal["release", "move", "import", "purge"]
LIMIT = 100
"""Rows read per source; a rehearsal has far fewer."""


class LogEntryOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    kind: Kind
    at: datetime
    text: str
    status: str | None = None
    """A move's, an import's or the purge's status; null for a release."""
    changed_decisions: list[str] = []
    """A move's changed decisions (issues 366 and 367), one line each: case, rule, was, now,
    choice."""


def changed_decisions(rechecks: Any) -> list[str]:
    """`rechecks` as a move records it (issue 367, `migration.settled`): case code → {choice,
    rechecks: [{rule, was, now, …}], outcome}. Anything else is skipped: one odd row never
    breaks the log."""
    lines = []
    for code, settled in rechecks.items() if isinstance(rechecks, Mapping) else []:
        if not isinstance(settled, Mapping) or not isinstance(settled.get("rechecks"), list):
            continue
        choice = ": ".join(str(x) for x in (settled.get("choice"), settled.get("outcome")) if x)
        for r in settled["rechecks"]:
            if isinstance(r, Mapping):
                line = (
                    f"{code}: {r.get('rule', '?')} was {r.get('was', '?')}, now {r.get('now', '?')}"
                )
                lines.append(f"{line} ({choice})" if choice else line)
    return lines


def _move(m: Mapping[str, Any]) -> str:
    versions = f"from v{m['from_version']} to v{m['to_version']}"
    if m["status"] == "running":
        return f"Moving {m['cases']} sites {versions}"
    if m["moved"] is None:
        return f"Move of {m['cases']} sites {versions} failed"
    return f"Moved {m['moved']} of {m['cases']} sites {versions}"


def entries(
    *,
    releases: Iterable[Mapping[str, Any]],
    moves: Iterable[Mapping[str, Any]],
    imports: Iterable[Mapping[str, Any]],
    purge: Iterable[Mapping[str, Any]],
) -> list[LogEntryOut]:
    log = [
        *(
            LogEntryOut(kind="release", at=r["published_at"], text=f"Published v{r['version']}")
            for r in releases
        ),
        *(
            LogEntryOut(
                kind="move",
                at=m["started_at"],
                text=_move(m),
                status=m["status"],
                changed_decisions=changed_decisions(m["rechecks"]),
            )
            for m in moves
        ),
        *(
            LogEntryOut(
                kind="import",
                at=i["created_at"],
                text=f"Imported {i['imported']} of {i['total']} {i['target'] or i['kind']}"
                f" from {i['file_name']}",
                status=i["status"],
            )
            for i in imports
        ),
        *(
            LogEntryOut(
                kind="purge", at=p["updated_at"], text="Rehearsal purged", status=p["status"]
            )
            for p in purge
        ),
    ]
    return sorted(log, key=lambda e: e.at, reverse=True)


routes = owner_router()


@routes.get("/clients/{client_id}/rehearsal/log")
async def get_log(client_id: UUID, ctx: OwnedClient, request: Request) -> list[LogEntryOut]:
    """Releases, moves, imports and the purge, newest first."""
    async with ctx.db.connect() as conn:

        async def read(sql: str) -> list[Mapping[str, Any]]:
            return list((await conn.execute(text(sql), {"n": LIMIT})).mappings())

        releases = await read(
            "select version, published_at from app.releases order by version desc limit :n"
        )
        # to_jsonb(m): `rechecks` arrives with #367; until then it reads as null
        moves = await read(
            "select from_version, to_version, cardinality(case_ids) as cases, moved, status,"
            " started_at, to_jsonb(m) -> 'rechecks' as rechecks from app.case_migrations m"
            " order by started_at desc limit :n"
        )
        imports = await read(
            "select kind, target, file_name, status, total, imported, created_at"
            " from app.imports order by created_at desc limit :n"
        )
    async with request.app.state.platform.engine().connect() as conn:
        purge = list(
            (
                await conn.execute(
                    text(
                        "select status, updated_at from platform.provisioning_steps"
                        " where client_id = :id and step in ('release_to_client', 'release')"
                    ),
                    {"id": ctx.client.id},
                )
            ).mappings()
        )
    return entries(releases=releases, moves=moves, imports=imports, purge=purge)

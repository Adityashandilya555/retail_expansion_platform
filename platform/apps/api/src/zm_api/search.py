"""`GET /app/search`: the people and documents behind the search on Home. Sites and tasks it finds
in the lists the page already has; these two no list sends. Only what the person could open or read
already: the people who did a step of a case they may see, as its activity names them, and those
cases' documents, but for the fields their level hides, as the case page lists them."""

from collections.abc import Iterable
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from zm_api import cases, releases, tasks
from zm_api.context import ClientCtx, Preview, Viewer, client_router
from zm_api.kpis_routes import _mine

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class FoundPerson(_Model):
    id: UUID
    name: str
    case_code: str
    """The case of theirs, of those the user may see, that they worked on last."""
    case_title: str | None = None
    at: datetime


class FoundDocument(_Model):
    id: UUID
    """The file's (`GET /app/files/{id}/download`)."""
    name: str
    """The file's name."""
    label: str
    """What it is: its field's label, e.g. "Signed LOI"."""
    case_code: str
    case_title: str | None = None
    at: datetime


class SearchOut(_Model):
    people: list[FoundPerson]
    documents: list[FoundDocument]


_SEEN = "c.archived_at is null and c.deleting_at is null and (:every or c.code = any(:codes))"
_TITLE = """(select v.value #>> '{}' from app.case_values v
  where v.case_id = c.id and v.field = any(:titles) order by v.at desc, v.id desc limit 1)"""
_PEOPLE = f"""
select x.*, c.code, c.release_version, {_TITLE} as title from (
  select distinct on (u.id) u.id, u.name, s.case_id, s.created_at as at
  from app.submissions s join app.users u on u.id = s.submitted_by
    join app.cases c on c.id = s.case_id
  where s.status = 'committed' and not u.is_system and {_SEEN}
  order by u.id, s.created_at desc
) x join app.cases c on c.id = x.case_id
"""
_DOCUMENTS = f"""
select x.*, c.code, c.release_version, {_TITLE} as title from (
  select distinct on (f.case_id, f.field) f.id, f.name, f.field, f.case_id, f.confirmed_at as at
  from app.files f join app.cases c on c.id = f.case_id
  where f.status = 'confirmed' and f.version is not null and {_SEEN}
  order by f.case_id, f.field, f.version desc
) x join app.cases c on c.id = x.case_id
"""


def matches(words: Iterable[str], *said: str | None) -> bool:
    """Every word is somewhere in what is `said`, whatever its case."""
    all_of_it = " ".join(s for s in said if s).casefold()
    return all(w in all_of_it for w in words)


@routes.get("/search")
async def search(
    ctx: ClientCtx,
    uid: Viewer,
    q: Annotated[str, Query(min_length=2, max_length=80)],
    limit: Annotated[int, Query(ge=1, le=20)] = 5,
) -> SearchOut:
    """The people and the documents that hold every word of `q` in their name, what the document is,
    or the name or code of its case, the latest first. Under a preview token: none, its cases are
    made up."""
    words = q.casefold().split()
    if isinstance(uid, Preview) or not words:
        return SearchOut(people=[], documents=[])
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        live = await releases.active_release(conn)
    if live is None:
        return SearchOut(people=[], documents=[])
    codes = await _mine(ctx, uid, me.levels)
    async with ctx.db.connect() as conn:
        unseen = await tasks.hidden_now(conn, live.workflow, me.levels)
        titles = {cases.title_field(live.workflow, f) for f in live.workflow["flows"]} - unseen
        given: dict[str, Any] = {
            "every": codes is None,
            "codes": sorted(codes or ()),
            "titles": sorted(t for t in titles if t),
        }
        # shortcut: every document of the cases seen, matched here, where the labels are: a few
        # thousand rows for a pilot. Match the names in SQL once lists get slow.
        people = (await conn.execute(text(_PEOPLE), given)).all()
        files = (await conn.execute(text(_DOCUMENTS), given)).all()
        workflows = await tasks._workflows(conn, {f.release_version for f in files})
        hidden = {v: await tasks.hidden_now(conn, wf, me.levels) for v, wf in workflows.items()}
    found = []
    for f in files:
        label = workflows[f.release_version].get("fields", {}).get(f.field, {}).get("label")
        if f.field not in hidden[f.release_version] and matches(
            words, f.name, label, f.code, f.title
        ):
            found.append(
                FoundDocument(
                    id=f.id,
                    name=f.name,
                    label=label or f.name,
                    case_code=f.code,
                    case_title=f.title,
                    at=f.at,
                )
            )
    who = [
        FoundPerson(id=p.id, name=p.name, case_code=p.code, case_title=p.title, at=p.at)
        for p in people
        if matches(words, p.name)
    ]
    return SearchOut(people=_latest(who, limit), documents=_latest(found, limit))


def _latest[T: (FoundPerson, FoundDocument)](found: list[T], limit: int) -> list[T]:
    return sorted(found, key=lambda x: x.at, reverse=True)[:limit]

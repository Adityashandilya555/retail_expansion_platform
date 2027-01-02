"""`GET /app/search`: what the search on Home finds beyond the lists the page already has: every
case by its name or a code (the page has the newest 500 of one flow), its people and its documents.
Only what the person could open or read already: the cases in their scope, the people who did a step
of one, as its activity names them, and its documents as its page lists them. A case's name and code
are what its own page shows them: never a field its release, or the live one, hides."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from zm_api import business_codes, cases, releases, tasks
from zm_api.context import ClientCtx, Preview, Viewer, client_router
from zm_api.kpis_routes import _mine

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class FoundCase(_Model):
    code: str
    flow: str
    title: str | None = None
    """Its name, as far as the user may see it."""
    business_code: str | None = None
    at: datetime
    """When it started."""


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
    business_code: str | None = None
    """Its case's."""
    case_title: str | None = None
    at: datetime


class SearchOut(_Model):
    cases: list[FoundCase]
    people: list[FoundPerson]
    documents: list[FoundDocument]


_CASES = """
select id, code, flow_key as flow, release_version, created_at from app.cases
where archived_at is null and deleting_at is null and (:every or code = any(:codes))
"""
_PEOPLE = """
select distinct on (u.id) u.id, u.name, s.case_id, s.created_at as at
from app.submissions s join app.users u on u.id = s.submitted_by
where s.status = 'committed' and not u.is_system and s.case_id = any(:ids)
order by u.id, s.created_at desc
"""
_DOCUMENTS = f"""
select f.id, f.name, f.field, f.case_id, f.confirmed_at as at, {cases.FILE_IS_CURRENT}
from app.files f
where f.status = 'confirmed' and f.version is not null and f.case_id = any(:ids)
order by f.case_id, f.field, f.version desc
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
    """The cases that hold every word of `q` in their name or a code, the people in their name, and
    the documents in theirs, what they are, or the name or a code of their case: the latest first.
    Under a preview token: none, its cases are made up."""
    words = q.casefold().split()
    nothing = SearchOut(cases=[], people=[], documents=[])
    if isinstance(uid, Preview) or not words:
        return nothing
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        live = await releases.active_release(conn)
    if live is None:
        return nothing
    codes = await _mine(ctx, uid, me.levels)
    # shortcut: every case seen, with its documents, matched here, where the labels and what is
    # hidden are known: a few thousand rows for a pilot. Match in SQL first once this gets slow.
    async with ctx.db.connect() as conn:
        given = {"every": codes is None, "codes": sorted(codes or ())}
        listed = {c.id: c for c in (await conn.execute(text(_CASES), given)).all()}
        versions = {c.release_version for c in listed.values()}
        workflows = await tasks._workflows(conn, versions)
        starts = await cases._start_forms(conn, versions)
        named = {
            k
            for wf in (live.workflow, *workflows.values())
            for f in wf["flows"]
            for k in (business_codes.code_field(live.workflow, f["key"]), *_names(wf, f))
            if k
        }
        values = await cases._latest_values(conn, listed, named)
        ids = {"ids": list(listed)}
        people = (await conn.execute(text(_PEOPLE), ids)).all()
        files: defaultdict[UUID, list[Any]] = defaultdict(list)
        for f in await conn.execute(text(_DOCUMENTS), ids):
            files[f.case_id].append(f)
    newly = tasks.hidden_fields(live.workflow, me.levels)
    unseen = {
        (v, flow): cases.unseen_fields(starts.get((v, flow)), workflows[v], me.levels, newly)
        for v, flow in {(c.release_version, c.flow) for c in listed.values()}
    }
    shown: dict[UUID, FoundCase] = {}
    found = []
    for c in listed.values():
        workflow, hidden = workflows[c.release_version], unseen[c.release_version, c.flow]
        seen = {k: v for k, v in values.get(c.id, {}).items() if k not in hidden}
        flow_def = tasks._flow(workflow, c.flow)
        case = shown[c.id] = FoundCase(
            code=c.code,
            flow=c.flow,
            title=(flow_def and cases.title(workflow, flow_def, seen)) or None,
            business_code=business_codes.shown(live.workflow, c.flow, seen),
            at=c.created_at,
        )
        defs = workflow.get("fields", {})
        for f in cases.kept_versions(defs, [f for f in files[c.id] if f.field not in hidden]):
            label = defs.get(f.field, {}).get("label")
            if matches(words, f.name, label, case.code, case.business_code, case.title):
                found.append(
                    FoundDocument(
                        id=f.id,
                        name=f.name,
                        label=label or f.name,
                        case_code=case.code,
                        business_code=case.business_code,
                        case_title=case.title,
                        at=f.at,
                    )
                )
    who = [
        FoundPerson(
            id=p.id,
            name=p.name,
            case_code=shown[p.case_id].code,
            case_title=shown[p.case_id].title,
            at=p.at,
        )
        for p in people
        if matches(words, p.name)
    ]
    sites = [c for c in shown.values() if matches(words, c.code, c.business_code, c.title)]
    return SearchOut(
        cases=_latest(sites, limit), people=_latest(who, limit), documents=_latest(found, limit)
    )


def _names(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> list[str]:
    """The fields `cases.title` may read."""
    defs = workflow.get("fields", {})
    fields = cases.start_fields(workflow, flow)
    return [k for k in fields if defs.get(k, {}).get("type") == "text"]


def _latest[T: (FoundCase, FoundPerson, FoundDocument)](found: list[T], limit: int) -> list[T]:
    return sorted(found, key=lambda x: x.at, reverse=True)[:limit]

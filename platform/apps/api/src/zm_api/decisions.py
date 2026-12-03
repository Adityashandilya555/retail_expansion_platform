"""Migration decisions (#66): what the owner decides in the console before a publish.

The draft asks for one when it changes a published field's type to one that stores values the
same way (`versioning.COMPATIBLE`), and when it makes a field required. The rules are
`zm_api.versioning`'s (`needed`, `pending`, `stamp`); this module keeps the owner's choices in
`app.field_decisions` (0018), apart from the draft, so the agent can't make them: product spec,
"type changes or making a field required for running sites need an explicit migration decision
in the owner console (default: required only for new sites)". Publish reads them and deletes
them once a new release carries them (`publish.publish`).
"""

import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Path
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases, versioning
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import DRAFT, OwnedClient, _draft
from zm_api.errors import Conflict, UnprocessableContent

Kind = Literal["type", "required"]
Choice = Literal["keep_values", "new_cases", "running_cases"]
CHOICES: dict[str, tuple[str, ...]] = {
    "type": ("keep_values",),
    "required": ("new_cases", "running_cases"),
}
DEFAULT: dict[str, str | None] = {"type": None, "required": "new_cases"}
"""What publish does without a row: a type change waits, a required field binds new sites."""


async def load(conn: AsyncConnection) -> versioning.Decisions:
    rows = await conn.execute(text("select field, kind, choice, detail from app.field_decisions"))
    return {
        (r["field"], r["kind"]): {"choice": r["choice"], "detail": r["detail"]}
        for r in rows.mappings()
    }


async def clear(conn: AsyncConnection) -> None:
    """Forget every decision: the release just recorded carries them."""
    await conn.execute(text("delete from app.field_decisions"))


class FieldDecisionOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    field: str
    label: str
    kind: Kind
    was: str | None = None
    """`type`: the published type."""
    now: str | None = None
    """`type`: the draft's type."""
    choice: Choice | None
    """The owner's choice; without one, `default` applies (null for `type`: publish waits)."""
    default: Choice | None
    options: list[Choice]


async def listed(conn: AsyncConnection) -> list[FieldDecisionOut]:
    draft = await _draft(conn)  # 404 without one
    published = await releases.published_fields(conn)
    rows = await load(conn)
    fields = draft.get("fields", {}) if isinstance(draft.get("fields"), dict) else {}
    out = []
    for need in versioning.needed(published, draft):
        row = versioning.decided(need, rows)
        out.append(
            FieldDecisionOut(
                field=need.field,
                label=str((fields.get(need.field) or {}).get("label") or need.field),
                kind=need.kind,  # type: ignore[arg-type]
                was=need.was,
                now=need.now,
                choice=row["choice"] if row else None,
                default=DEFAULT[need.kind],  # type: ignore[arg-type]
                options=list(CHOICES[need.kind]),  # type: ignore[arg-type]
            )
        )
    return out


async def decide(
    ctx: ClientContext, field: str, kind: str, choice: str, by: UUID | None
) -> list[FieldDecisionOut]:
    """Record the owner's choice for a decision the draft asks for now (409 if it doesn't)."""
    if choice not in CHOICES[kind]:
        raise UnprocessableContent(f"A {kind} decision is one of: {', '.join(CHOICES[kind])}")
    async with ctx.db.begin() as conn:
        draft = await _draft(conn, lock=True)  # publish holds it too: no decision mid-publish
        published = await releases.published_fields(conn)
        need = next(
            (n for n in versioning.needed(published, draft) if (n.field, n.kind) == (field, kind)),
            None,
        )
        if need is None:
            raise Conflict(f"The draft asks for no {kind} decision on {field}")
        detail = {"from": need.was, "to": need.now} if kind == "type" else {}
        await conn.execute(
            text(
                "insert into app.field_decisions (field, kind, choice, detail, decided_by)"
                " values (:f, :k, :c, cast(:d as jsonb), :by) on conflict (field, kind) do update"
                " set choice = excluded.choice, detail = excluded.detail,"
                " decided_by = excluded.decided_by, decided_at = now()"
            ),
            {"f": field, "k": kind, "c": choice, "d": json.dumps(detail), "by": by},
        )
        return await listed(conn)


# --- API: /owner/clients/{client_id}/draft/decisions -----------------------------------------


class FieldDecisionIn(BaseModel):
    choice: Choice


routes = owner_router()


@routes.get(DRAFT + "/decisions")
async def get_decisions(client_id: UUID, ctx: OwnedClient) -> list[FieldDecisionOut]:
    """The decisions the draft asks for before it is published, with the owner's choices."""
    async with ctx.db.connect() as conn:
        return await listed(conn)


@routes.put(DRAFT + "/decisions/{field}/{kind}")
async def put_decision(
    client_id: UUID,
    field: Annotated[str, Path(max_length=200)],
    kind: Kind,
    body: FieldDecisionIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
) -> list[FieldDecisionOut]:
    """Decide one: `type` → `keep_values`; `required` → `new_cases` or `running_cases`."""
    return await decide(ctx, field, kind, body.choice, owner.owner_id)

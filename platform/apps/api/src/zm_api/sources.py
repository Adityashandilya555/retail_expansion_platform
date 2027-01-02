"""Cross-client reads for an owner's agent tools (#227): `PlatformSources` is the one object
behind `ClientContext.sources`. Only published releases (`app.releases` by version) and the
platform's templates are read, never a draft or case data."""

from typing import Any

from sqlalchemy import text

from zm_api import cr_review
from zm_api.context import ClientContext, PlatformRegistry, Resolver, open_context
from zm_api.errors import NotFound, ServiceUnavailable
from zm_api.registry import get_client
from zm_api.templates import TemplateRow


class PlatformSources:
    def __init__(self, resolver: Resolver, platform: PlatformRegistry) -> None:
        self._resolver, self._platform = resolver, platform

    async def release(self, client: str, version: int) -> dict[str, Any]:
        missing = NotFound(f"No release v{version} of {client}")
        async with self._platform.engine().connect() as conn:
            row = await get_client(conn, "slug", client)
        if row is None:
            raise missing
        if row.status != "ready":
            raise ServiceUnavailable("This workspace isn't available yet")
        # a short-lived context, not the resolver's: its cache holds 32 clients, and a read of
        # another client must never evict one that is in use
        ctx = open_context(row, pool_size=1, max_overflow=0)
        try:
            async with ctx.db.connect() as conn:
                found = (
                    await conn.execute(
                        text("select workflow from app.releases where version = :v"),
                        {"v": version},
                    )
                ).scalar_one_or_none()
        finally:
            await ctx.aclose()
        if found is None:
            raise missing
        return found

    async def reopen_undone(self, ctx: ClientContext) -> list[str]:
        return await cr_review.reopen_undone(ctx, self._platform.engine())

    async def undecided(self, ctx: ClientContext) -> list[str]:
        async with ctx.db.connect() as vault:
            found = await cr_review.asked(vault, self._platform.engine(), ctx.client.id)
        return [r.summary for r in found.open]

    async def templates(self) -> list[TemplateRow]:
        """The templates owners saved from a release (disk ones come from the folder)."""
        async with self._platform.engine().connect() as conn:
            rows = await conn.execute(
                text(
                    "select key, name, workflow_json, source_client, source_version"
                    " from platform.templates where origin = 'client'"
                    " order by key, version desc"
                )
            )
            return [
                TemplateRow(
                    key=r["key"],
                    name=r["name"],
                    origin="client",
                    workflow=r["workflow_json"],
                    source_client=r["source_client"],
                    source_version=r["source_version"],
                )
                for r in rows.mappings()
            ]

"""Cross-client reads for an owner's agent tools (#227): `PlatformSources` is the one object
behind `ClientContext.sources`. Only published releases (`app.releases` by version) and the
platform's templates are read, never a draft or case data."""

from typing import Any

from sqlalchemy import text

from zm_api.context import PlatformRegistry, Resolver
from zm_api.errors import NotFound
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
        ctx = await self._resolver.context(row)
        async with ctx.db.connect() as conn:
            found = (
                await conn.execute(
                    text("select workflow from app.releases where version = :v"), {"v": version}
                )
            ).scalar_one_or_none()
        if found is None:
            raise missing
        return found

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

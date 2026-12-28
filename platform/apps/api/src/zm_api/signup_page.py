"""Our own sign-up page's logos: the brands we work with and the technologies we use, each a name
and a logo, kept on the owner console's Sign-up page. The page reads them before anyone signs in,
so a logo is public once added.

They live in `platform.signup_logos`, files included: they are few and small, and the platform has
no bucket of its own. Each file is checked as a client's logo is (`zm_api.brand`): an SVG without
scripts or outside references as given, anything else as a WebP. A file is named by its content, so
a new logo has a new link and a browser may keep the old one for good.
"""

import asyncio
import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import brand
from zm_api.context import OwnerCtx, owner_router
from zm_api.errors import Conflict, NotFound

Kind = Literal["brands", "technologies"]
MOST: dict[Kind, int] = {"brands": 60, "technologies": 24}
"""Technologies: what the page's two rings hold before their logos touch."""
WIDTH = 480
_log = logging.getLogger("zm_api.signup_page")


class SignupLogo(BaseModel):
    id: int
    name: str
    logo: str
    """A path on this API; no sign-in needed."""


class SignupPageOut(BaseModel):
    """Each list in the order its logos were added."""

    brands: list[SignupLogo]
    technologies: list[SignupLogo]


async def _page(conn: AsyncConnection) -> SignupPageOut:
    rows = await conn.execute(
        text("select id, kind, name, file from platform.signup_logos order by id")
    )
    page = SignupPageOut(brands=[], technologies=[])
    for r in rows:
        logo = SignupLogo(id=r.id, name=r.name, logo=f"/signup-page/logos/{r.file}")
        (page.brands if r.kind == "brands" else page.technologies).append(logo)
    return page


def logo_file(data: bytes, content_type: str) -> tuple[str, bytes]:
    """The file to keep and its name; BrandRefused when it can't be a logo."""
    if content_type.partition(";")[0].strip().lower() == "image/svg+xml":
        stored, ext = brand.logo_file(data, content_type)
    else:
        stored, ext = brand.photo_files(data, (WIDTH,))[WIDTH], "webp"
    return f"{brand.content_key('logo', stored)}.{ext}", stored


# --- the page itself, before anyone signs in ------------------------------------------------------

public = APIRouter(prefix="/signup-page", tags=["signup-page"])


@public.get("")
async def get_signup_page(request: Request) -> SignupPageOut:
    """The brands and technologies the sign-up page shows."""
    async with request.app.state.platform.engine().connect() as conn:
        return await _page(conn)


@public.get(
    "/logos/{file}",
    response_class=Response,
    responses={200: {"content": {t: {} for t in brand.TYPES.values()}}},
)
async def signup_logo(file: str, request: Request) -> Response:
    async with request.app.state.platform.engine().connect() as conn:
        found = await conn.execute(
            text("select data from platform.signup_logos where file = :file limit 1"),
            {"file": file},
        )
        data = found.scalar_one_or_none()
    if data is None:
        raise NotFound("No such logo")
    headers = {**brand.HEADERS, "Cache-Control": "public, max-age=31536000, immutable"}
    return Response(data, media_type=brand.TYPES[file.rsplit(".", 1)[1]], headers=headers)


# --- the owner console ----------------------------------------------------------------------------

routes = owner_router()


@routes.put("/signup-page/{kind}", openapi_extra=brand.binary("image/svg+xml", *brand.PHOTO_TYPES))
async def save_signup_logo(
    kind: Kind,
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=60),
        Query(),
    ],
    request: Request,
    owner: OwnerCtx,
) -> SignupPageOut:
    """Add a brand or a technology, or give the one with this name a new logo: an SVG up to 512 KB,
    or a PNG, JPEG or WebP up to 4 MB. 409 once the list is full."""
    data = await brand.read_body(request, brand.IMAGE_BYTES, "A logo must be 4 MB or smaller")
    kept = asyncio.to_thread(logo_file, data, request.headers.get("content-type", ""))
    file, stored = await kept
    values = {"kind": kind, "name": name, "file": file, "data": stored}
    async with request.app.state.platform.engine().begin() as conn:
        # one upload to a list at a time from here, so two can't both take its last place
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"signup_logos:{kind}"}
        )
        others = await conn.execute(
            text(
                "select count(*) from platform.signup_logos"
                " where kind = :kind and lower(name) <> lower(:name)"
            ),
            {"kind": kind, "name": name},
        )
        if others.scalar_one() >= MOST[kind]:
            raise Conflict(f"The page shows at most {MOST[kind]} {kind}; remove one first")
        await conn.execute(
            text(
                "insert into platform.signup_logos (kind, name, file, data)"
                " values (:kind, :name, :file, :data) on conflict (kind, lower(name))"
                " do update set name = excluded.name, file = excluded.file, data = excluded.data"
            ),
            values,
        )
        page = await _page(conn)
    _log.info("signup logo saved", extra={"owner": str(owner.owner_id), "kind": kind, "file": file})
    return page


@routes.delete("/signup-page/{kind}/{logo_id}")
async def remove_signup_logo(
    kind: Kind, logo_id: Annotated[int, Path(ge=1)], request: Request, owner: OwnerCtx
) -> SignupPageOut:
    """Take a brand or a technology off the page."""
    async with request.app.state.platform.engine().begin() as conn:
        gone = await conn.execute(
            text("delete from platform.signup_logos where id = :id and kind = :kind"),
            {"id": logo_id, "kind": kind},
        )
        if not gone.rowcount:
            raise NotFound("No such logo")
        page = await _page(conn)
    _log.info("signup logo removed", extra={"owner": str(owner.owner_id), "logo_id": logo_id})
    return page

"""The client's brand (S3-39): its logo, square mark and photos, under `brand/` in its private
bucket, named in the draft's `apps.brand` by key, never by URL.

- The owner console uploads through the API, which checks each file and stores what it made: a
  logo or mark as given (an SVG without scripts or outside references, or a PNG; at most 512 KB),
  a photo (JPEG, PNG or WebP, at most 4 MB, with alt text) as WebP 1600 and 800 px wide. A key
  names its content (`logo-<sha>.svg`), so an upload never changes what a live release shows.
- The browser reads an asset only through a short-lived link this API signs (HMAC with the JWT
  secret over client, name and expiry): `/auth/workspace` hands out the logo's and mark's for
  the sign-in page, `/app/ui` (the user's session) every asset's. The bucket stays private and
  its URLs never leave the API; an asset is served with its own type, `nosniff` and a sandbox.
- Without a logo the shell draws a generated mark (`Monogram`, @zm/ui), seeded by the slug and
  `filler_seed`; without a photo, the look's pattern.
"""

import asyncio
import copy
import hashlib
import hmac
import io
import re
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal
from xml.etree import ElementTree

import jsonpatch
from fastapi import APIRouter, Query, Request, Response
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict

from zm_api import drafts, files, settings
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.errors import Forbidden, NotFound, UnprocessableContent
from zm_schema.models import BRAND_IMAGES, Brand, BrandImage, Focal

KB = 1024
LOGO_BYTES = 512 * KB
IMAGE_BYTES = 4 * KB * KB
IMAGE_PIXELS = 40_000_000  # a larger photo (or a decompression bomb) is refused before decoding
LOGO_SIDE = 4096  # a PNG logo's widest side: plenty for a logo, and cheap for every browser
WIDTHS = (1600, 800)
WORKSPACE_TTL = 5 * 60  # the sign-in page's links
SESSION_TTL = 60 * 60  # the signed-in shell's
PREFIX = "brand/"
NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}\.(svg|png|webp)$")
PHOTO_TYPES = ("image/jpeg", "image/png", "image/webp")
TYPES = {"svg": "image/svg+xml", "png": "image/png", "webp": "image/webp"}
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # an SVG opened on its own runs nothing and loads nothing
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    "Cross-Origin-Resource-Policy": "cross-origin",  # drawn by the client app's own origin
}


class BrandRefused(UnprocessableContent):
    def __init__(self, detail: str) -> None:
        super().__init__(detail, code="brand_refused")


# --- checking and making the files ----------------------------------------------------------

# an allowlist (review of S3-39): what a logo may be drawn with. Anything else, animation (`set`,
# `animate…`, which can retarget an `href`) and scripts included, is refused.
_ELEMENTS = {
    *("svg", "g", "defs", "title", "desc", "metadata", "symbol", "use", "style"),
    *("path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "image"),
    *("text", "tspan", "textpath", "clippath", "mask", "marker", "pattern"),
    *("lineargradient", "radialgradient", "stop", "filter"),
    *("feblend", "fecolormatrix", "fecomponenttransfer", "fecomposite", "feflood"),
    *("fegaussianblur", "femerge", "femergenode", "feoffset", "fedropshadow"),
    *("fefunca", "fefuncb", "fefuncg", "fefuncr", "femorphology", "fetile"),
}
# CSS that fetches something: `url(`, `image(`, `image-set(`, `src(`, `@import`; and any escape,
# which could spell one of them (`u\72l(`)
_CSS_FETCH = re.compile(r"(url|image|image-set|src)\s*\(|@import|\\", re.IGNORECASE)
_CSS_REF = re.compile(r"(?:url|image|image-set|src)\s*\(\s*['\"]?\s*([^'\")\s]*)", re.IGNORECASE)
_DATA_IMAGE = re.compile(r"^data:image/(png|jpeg|webp|gif);base64,", re.IGNORECASE)
_PI = re.compile(
    rb"<\?(?!xml\s)", re.IGNORECASE
)  # a processing instruction other than the declaration


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


def _inside(ref: str) -> bool:
    """A reference to something in the file itself: a fragment, or an embedded raster image."""
    ref = ref.strip()
    return ref.startswith("#") or bool(_DATA_IMAGE.match(ref))


def _outside_css(css: str) -> bool:
    """CSS that may fetch something: an `@import`, an escape, or a `url(…)` (or `image(…)`,
    `image-set(…)`, `src(…)`) to anything but a fragment or an embedded image."""
    if "@import" in css.lower() or "\\" in css:
        return True
    if not _CSS_FETCH.search(css):
        return False
    refs = _CSS_REF.findall(css)
    # a fetch whose target this can't read (a quoted list in `image-set`) counts as outside
    return not refs or any(not _inside(u) for u in refs) or "image-set" in css.lower()


def svg_problem(data: bytes) -> str | None:
    """Why an SVG can't be a logo: not UTF-8, an entity or a processing instruction, an element
    outside the allowlist (scripts, embedded content and animation among them), an `on…`
    handler, or a reference to anything outside the file (a link, a CSS fetch); None when it
    can."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "Save the SVG as UTF-8"
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        return "The SVG declares entities; save it without a DOCTYPE"
    if _PI.search(data):
        return "The SVG has a processing instruction (such as a stylesheet link)"
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return "This isn't a valid SVG file"
    if _local(root.tag) != "svg":
        return "This isn't an SVG file"
    for el in root.iter():
        name = _local(el.tag) if isinstance(el.tag, str) else ""
        if name in {"script", "handler", "listener"}:
            return "The SVG contains a script"
        if name not in _ELEMENTS:
            return f"The SVG uses <{name}>, which a logo can't"
        if name == "style" and el.text and _outside_css(el.text):
            return "The SVG refers to an outside file"
        for attr, value in el.attrib.items():
            local = _local(attr)
            if local.startswith("on"):
                return "The SVG contains a script"
            if (local == "href" and not _inside(value)) or _outside_css(value):
                return "The SVG refers to an outside file"
    return None


def logo_file(data: bytes, content_type: str) -> tuple[bytes, str]:
    """The file to store for a logo or mark, and its extension; BrandRefused when it can't be."""
    if len(data) > LOGO_BYTES:
        raise BrandRefused("A logo must be 512 KB or smaller")
    kind = content_type.partition(";")[0].strip().lower()
    if kind == "image/svg+xml":
        if problem := svg_problem(data):
            raise BrandRefused(problem)
        return data, "svg"
    if kind == "image/png":
        try:
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "PNG":
                    raise BrandRefused("This isn't a PNG file")
                if max(image.size) > LOGO_SIDE:
                    raise BrandRefused(f"A logo is at most {LOGO_SIDE} pixels on its longest side")
                image.verify()
        except Image.DecompressionBombError:
            raise BrandRefused(
                f"A logo is at most {LOGO_SIDE} pixels on its longest side"
            ) from None
        except (UnidentifiedImageError, OSError, SyntaxError):
            raise BrandRefused("This isn't a PNG file") from None
        return data, "png"
    raise BrandRefused("A logo is an SVG or PNG file")


def photo_files(data: bytes, widths: tuple[int, ...] = WIDTHS) -> dict[int, bytes]:
    """A photo as WebP at each of `widths` (never wider than it was); BrandRefused when it isn't a
    JPEG, PNG or WebP within IMAGE_BYTES."""
    if len(data) > IMAGE_BYTES:
        raise BrandRefused("An image must be 4 MB or smaller")
    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.format not in {"JPEG", "PNG", "WEBP"}:
                raise BrandRefused("An image is a JPEG, PNG or WebP file")
            if opened.width * opened.height > IMAGE_PIXELS:
                raise BrandRefused("The image has too many pixels")
            image = ImageOps.exif_transpose(opened)
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    except Image.DecompressionBombError:
        raise BrandRefused("The image has too many pixels") from None
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise BrandRefused("An image is a JPEG, PNG or WebP file") from None
    made: dict[int, bytes] = {}
    for width in widths:
        sized = image
        if image.width > width:
            sized = image.resize((width, max(1, round(image.height * width / image.width))))
        out = io.BytesIO()
        sized.save(out, "WEBP", quality=82)
        made[width] = out.getvalue()
    return made


def content_key(prefix: str, data: bytes) -> str:
    return f"{prefix}-{hashlib.sha256(data).hexdigest()[:12]}"


# --- signed links ----------------------------------------------------------------------------


def _signature(slug: str, name: str, expires: int) -> str:
    message = f"brand\n{slug}\n{name}\n{expires}".encode()
    return hmac.new(settings.jwt_secret().encode(), message, hashlib.sha256).hexdigest()


def signed_path(slug: str, name: str, ttl: int, now: float | None = None) -> str:
    """A link to the asset, on this API, that works for ttl to 2·ttl seconds: the expiry is
    rounded, so the same asset keeps one link (and the browser's cache) for a while."""
    expires = (int(time.time() if now is None else now) // ttl + 2) * ttl
    return f"/brand/{slug}/{name}?exp={expires}&sig={_signature(slug, name, expires)}"


class BrandImageOut(BaseModel):
    key: str
    alt: str
    focal: Focal | None
    url: str
    """1600 px wide; links are paths on this API."""
    url_small: str
    """800 px wide."""


class BrandOut(BaseModel):
    """The brand as the browser draws it; every link is a path on this API, signed for a while."""

    seed: str
    """What the generated mark is seeded by (the client's slug)."""
    filler_seed: int
    logo_url: str | None
    mark_url: str | None
    images: list[BrandImageOut]


def brand_out(slug: str, ui: Any, ttl: int, *, images: bool = True) -> BrandOut:
    """`ui`: a release's (or the draft's) `apps`; one from before S3-39 has no brand."""
    brand = Brand.model_validate((ui or {}).get("brand") or {})
    link = lambda name: signed_path(slug, name, ttl)  # noqa: E731
    return BrandOut(
        seed=slug,
        filler_seed=brand.filler_seed,
        logo_url=brand.logo and link(brand.logo),
        mark_url=brand.mark and link(brand.mark),
        images=[
            BrandImageOut(
                key=i.key,
                alt=i.alt,
                focal=i.focal,
                url=link(f"{i.key}-1600.webp"),
                url_small=link(f"{i.key}-800.webp"),
            )
            for i in brand.images
        ]
        if images
        else [],
    )


# --- routes: the signed read -----------------------------------------------------------------

public = APIRouter(prefix="/brand", tags=["brand"])


@public.get(
    "/{slug}/{name}",
    response_class=Response,
    responses={200: {"content": {t: {} for t in TYPES.values()}}},
)
async def brand_asset(slug: str, name: str, exp: int, sig: str, request: Request) -> Response:
    """A brand asset behind a link `/auth/workspace` or `/app/ui` signed; 403 once it expired."""
    if not NAME.match(name) or not hmac.compare_digest(sig, _signature(slug, name, exp)):
        raise Forbidden("This link isn't valid", code="brand_link")
    left = exp - int(time.time())
    if left <= 0:
        raise Forbidden("This link has expired", code="brand_link")
    ctx = await request.app.state.resolver.resolve(slug)
    if ctx is None:
        raise NotFound("No such asset")
    async with files.storage_of(ctx).read(PREFIX + name) as stored:
        if stored is None:
            raise NotFound("No such asset")
        data = b"".join([chunk async for chunk in stored.chunks])
    headers = {**HEADERS, "Cache-Control": f"private, max-age={left}"}
    return Response(data, media_type=TYPES[name.rsplit(".", 1)[1]], headers=headers)


# --- routes: the owner console ---------------------------------------------------------------

routes = owner_router()
BRAND = drafts.DRAFT + "/brand"


async def read_body(request: Request, limit: int, too_big: str) -> bytes:
    """The raw request body, refused as soon as it passes `limit`."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise BrandRefused(too_big)
    return bytes(data)


def _edit(change: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], Any]:
    """A patch of the locked draft's `apps.brand` (`apps` may be missing before S3-39)."""

    def patch(doc: dict[str, Any]) -> Any:
        after = copy.deepcopy(doc)
        change(after.setdefault("apps", {}).setdefault("brand", {}))
        return jsonpatch.make_patch(doc, after).patch

    return patch


async def _draft_brand(ctx: ClientContext) -> tuple[Brand, Any]:
    async with ctx.db.connect() as conn:
        doc, _ = await drafts.read(conn)
    apps = doc.get("apps") or {}
    return Brand.model_validate(apps.get("brand") or {}), apps


@routes.get(BRAND)
async def get_brand(ctx: drafts.OwnedClient) -> BrandOut:
    """The draft's brand, with links to every asset (the Brand panel's previews)."""
    _, apps = await _draft_brand(ctx)
    return brand_out(ctx.client.slug, apps, SESSION_TTL)


def binary(*types: str) -> dict[str, Any]:
    content = {t: {"schema": {"type": "string", "format": "binary"}} for t in types}
    return {"requestBody": {"required": True, "content": content}}


@routes.put(BRAND + "/{slot}", openapi_extra=binary("image/svg+xml", "image/png"))
async def upload_logo(
    slot: Literal["logo", "mark"], request: Request, ctx: drafts.OwnedClient, owner: OwnerCtx
) -> drafts.DraftOut:
    """Upload the logo, or the square mark (the collapsed sidebar and the favicon): an SVG
    without scripts or outside references, or a PNG; at most 512 KB. Saved to the draft."""
    data = await read_body(request, LOGO_BYTES, "A logo must be 512 KB or smaller")
    stored, ext = logo_file(data, request.headers.get("content-type", ""))
    name = f"{content_key(slot, stored)}.{ext}"
    await files.storage_of(ctx).put(PREFIX + name, stored)
    patch = _edit(lambda brand: brand.__setitem__(slot, name))
    await drafts.apply_change(ctx, owner.owner_id, "set_brand", patch, f"Brand: new {slot}")
    return await drafts.draft_out(ctx)


@routes.post(BRAND + "/images", openapi_extra=binary(*PHOTO_TYPES))
async def upload_image(
    alt: Annotated[str, Query(max_length=200)],
    request: Request,
    ctx: drafts.OwnedClient,
    owner: OwnerCtx,
) -> drafts.DraftOut:
    """Add a photo (JPEG, PNG or WebP, at most 4 MB), stored as WebP 1600 and 800 px wide.
    `alt`, what a screen reader says for it, is required. At most 12 photos."""
    if not alt.strip():
        raise BrandRefused("Describe the image: alt text is required")
    brand, _ = await _draft_brand(ctx)
    if len(brand.images) >= BRAND_IMAGES:
        raise BrandRefused(f"A brand holds at most {BRAND_IMAGES} images; remove one first")
    data = await read_body(request, IMAGE_BYTES, "An image must be 4 MB or smaller")
    made = await asyncio.to_thread(photo_files, data)
    key = content_key("img", data)
    if any(i.key == key for i in brand.images):
        raise BrandRefused("This image is already in the brand")
    storage = files.storage_of(ctx)
    for width, webp in made.items():
        await storage.put(f"{PREFIX}{key}-{width}.webp", webp)
    added = BrandImage(key=key, alt=alt.strip()).model_dump(exclude_none=True)
    patch = _edit(lambda b: b.setdefault("images", []).append(added))
    await drafts.apply_change(ctx, owner.owner_id, "set_brand", patch, f"Brand: image {key}")
    return await drafts.draft_out(ctx)


class BrandIn(BaseModel):
    """Only what is sent changes. A logo or mark is only removed here; a new one is
    uploaded. `images` replaces the list: reorder, remove, or change alt text and focal
    points; every key must be one already uploaded."""

    model_config = ConfigDict(extra="forbid")

    remove: list[Literal["logo", "mark"]] = []
    """Back to the generated mark."""
    filler_seed: int | None = None
    images: list[BrandImage] | None = None


@routes.patch(BRAND)
async def set_brand(body: BrandIn, ctx: drafts.OwnedClient, owner: OwnerCtx) -> drafts.DraftOut:
    """Remove the logo or mark, keep a generated mark's pattern, or edit the photos."""
    sent: dict[str, Any] = dict.fromkeys(body.remove)
    if body.filler_seed is not None:
        sent["filler_seed"] = body.filler_seed
    if body.images is not None:
        brand, _ = await _draft_brand(ctx)
        known = {i.key for i in brand.images}
        if unknown := sorted({i.key for i in body.images} - known):
            raise BrandRefused(f"No uploaded image '{unknown[0]}'")
        sent["images"] = [i.model_dump(exclude_none=True, mode="json") for i in body.images]

    def change(brand: dict[str, Any]) -> None:
        for k, v in sent.items():
            if v is None:
                brand.pop(k, None)
            else:
                brand[k] = v

    summary = "Brand: " + ", ".join(sorted(sent)) if sent else "Brand"
    await drafts.apply_change(ctx, owner.owner_id, "set_brand", _edit(change), summary)
    return await drafts.draft_out(ctx)

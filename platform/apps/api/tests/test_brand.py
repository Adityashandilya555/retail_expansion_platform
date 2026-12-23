"""The client's brand (S3-39) without the stack: SVG and image checks, the WebP sizes, signed
links that expire, the owner's uploads (Storage faked with `httpx.MockTransport`, the draft with
monkeypatched reads and changes), and the brand in `/auth/workspace` and `/app/ui`."""

import io
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from zm_api import archives, brand, drafts, junk, releases, tasks
from zm_api.main import create_app
from zm_api.registry import Client
from zm_api.storage import Storage

from .conftest import bearer, token
from .test_ui import release

SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
    b'<rect width="10" height="10" fill="url(#g)"/></svg>'
)


def picture(fmt: str, size: tuple[int, int] = (2000, 1000), mode: str = "RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size).save(out, fmt)
    return out.getvalue()


PNG = picture("PNG", (64, 64))


# --- the files ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("svg", "problem"),
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "a script"),
        (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "a script"),
        (b'<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:x()"/></svg>', "can't"),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:x="http://www.w3.org/1999/xlink">'
            b'<image x:href="https://evil.example/t.png"/></svg>',
            "outside",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect style="fill:url(http://e.x/a)"/></svg>',
            "outside",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import "x.css";</style></svg>',
            "outside",
        ),
        (b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject/></svg>', "can't"),
        # the review of S3-39's probes: each got past the old denylist
        (
            b'<?xml version="1.0"?><?xml-stylesheet href="https://evil.example/x.css"?>'
            b'<svg xmlns="http://www.w3.org/2000/svg"/>',
            "processing instruction",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><image href="#a">'
            b'<set attributeName="href" to="https://evil.example/p.png"/></image></svg>',
            "can't",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect>'
            b'<animate attributeName="href" values="javascript:alert(1)"/></rect></svg>',
            "can't",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>rect{fill:u\\72l(https://e.x/f)}'
            b"</style></svg>",
            "outside",
        ),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><style>rect{background:'
            b'image-set("https://evil.example/x.png" 1x)}</style></svg>',
            "outside",
        ),
        (
            '<!DOCTYPE svg [<!ENTITY x "y">]><svg xmlns="http://www.w3.org/2000/svg"/>'.encode(
                "utf-16"
            ),
            "UTF-8",
        ),
        (b'<!DOCTYPE svg [<!ENTITY x "y">]><svg xmlns="http://www.w3.org/2000/svg"/>', "entities"),
        (b"<html/>", "isn't an SVG"),
        (b"<svg", "isn't a valid SVG"),
    ],
)
def test_an_svg_with_scripts_or_outside_references_is_refused(svg: bytes, problem: str) -> None:
    found = brand.svg_problem(svg)
    assert found is not None and problem in found


def test_an_svg_referring_only_to_itself_or_embedded_images_is_a_logo() -> None:
    assert brand.svg_problem(SVG) is None
    inline = (
        b'<svg xmlns="http://www.w3.org/2000/svg"><image href="data:image/png;base64,AA=="/></svg>'
    )
    assert brand.svg_problem(inline) is None


def test_a_logo_is_an_svg_or_png_of_at_most_512_kb() -> None:
    assert brand.logo_file(SVG, "image/svg+xml; charset=utf-8") == (SVG, "svg")
    assert brand.logo_file(PNG, "image/png") == (PNG, "png")
    refused = [
        (b"<svg><script/></svg>", "image/svg+xml"),
        (b"\x89PNG\r\n\x1a\nnot really", "image/png"),
        (picture("JPEG", (8, 8)), "image/png"),
        (PNG, "image/jpeg"),
        (b"x" * (brand.LOGO_BYTES + 1), "image/png"),
        # wider than LOGO_SIDE: a cheap file that would cost every browser 400 MB to draw
        (picture("PNG", (brand.LOGO_SIDE + 1, 8), "1"), "image/png"),
    ]
    for data, kind in refused:
        with pytest.raises(brand.BrandRefused):
            brand.logo_file(data, kind)


def test_a_photo_becomes_webp_1600_and_800_wide_never_wider_than_it_was() -> None:
    made = brand.photo_files(picture("JPEG"))
    sizes = {w: Image.open(io.BytesIO(b)).size for w, b in made.items()}
    assert sizes == {1600: (1600, 800), 800: (800, 400)}
    assert {Image.open(io.BytesIO(b)).format for b in made.values()} == {"WEBP"}
    small = brand.photo_files(picture("PNG", (300, 200), "RGBA"))
    assert {w: Image.open(io.BytesIO(b)).size for w, b in small.items()} == {
        1600: (300, 200),
        800: (300, 200),
    }


@pytest.mark.parametrize(
    "data",
    [picture("GIF", (8, 8)), b"not an image", b"x" * (brand.IMAGE_BYTES + 1)],
)
def test_a_photo_that_isnt_jpeg_png_or_webp_within_4_mb_is_refused(data: bytes) -> None:
    with pytest.raises(brand.BrandRefused):
        brand.photo_files(data)


def test_a_decompression_bomb_is_refused_not_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pillow raises DecompressionBombError past 2 x MAX_IMAGE_PIXELS, before any check runs."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    bomb = picture("PNG", (40, 40), "1")
    with pytest.raises(brand.BrandRefused, match="pixels"):
        brand.photo_files(bomb)
    with pytest.raises(brand.BrandRefused, match="pixels"):
        brand.logo_file(bomb, "image/png")


def test_a_photo_with_too_many_pixels_is_refused_before_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(brand, "IMAGE_PIXELS", 100)
    with pytest.raises(brand.BrandRefused, match="pixels"):
        brand.photo_files(picture("PNG", (20, 20)))


# --- signed links ------------------------------------------------------------------------------


def test_a_signed_link_keeps_one_url_for_a_while_then_expires() -> None:
    first = brand.signed_path("pilot-local", "logo-a.svg", 300, now=1_000_000)
    assert first == brand.signed_path("pilot-local", "logo-a.svg", 300, now=1_000_100)
    expires = int(parse_qs(urlsplit(first).query)["exp"][0])
    assert 1_000_000 + 300 <= expires <= 1_000_000 + 600
    assert first.startswith("/brand/pilot-local/logo-a.svg?")


def test_the_brand_out_has_links_for_every_asset_but_the_workspace_gets_no_images() -> None:
    ui = {
        "brand": {
            "logo": "logo-a.svg",
            "images": [{"key": "store", "alt": "The store", "focal": {"x": 0.2, "y": 0.8}}],
            "filler_seed": 3,
        }
    }
    out = brand.brand_out("pilot-local", ui, brand.SESSION_TTL)
    assert (out.seed, out.filler_seed, out.mark_url) == ("pilot-local", 3, None)
    assert out.logo_url and out.logo_url.startswith("/brand/pilot-local/logo-a.svg?")
    assert [(i.key, i.alt, i.focal and i.focal.x) for i in out.images] == [
        ("store", "The store", 0.2)
    ]
    assert (
        "/store-1600.webp?" in out.images[0].url and "/store-800.webp?" in out.images[0].url_small
    )
    assert brand.brand_out("pilot-local", ui, 60, images=False).images == []
    assert brand.brand_out("pilot-local", {}, 60).logo_url is None  # a release before S3-39


# --- the routes --------------------------------------------------------------------------------


class Bucket:
    """The client's bucket behind Storage's REST routes."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/object/", 1)[1]
        if request.method == "POST":
            assert request.headers["content-type"] == "application/octet-stream"
            assert request.headers["x-upsert"] == "true"
            self.objects[path.split("/", 1)[1]] = request.content
            return httpx.Response(200, json={"Key": path})
        key = path.removeprefix("authenticated/").split("/", 1)[1]
        if key not in self.objects:
            return httpx.Response(400, json={"statusCode": "404", "error": "not_found"})
        return httpx.Response(200, content=self.objects[key], headers={"content-type": "x/y"})


class Ctx:
    def __init__(self, row: Client, bucket: Bucket) -> None:
        self.client = row
        self.storage = Storage(
            "http://storage.test",
            "service-key",
            "files",
            client=row.slug,
            transport=httpx.MockTransport(bucket.handle),
        )

    class db:  # noqa: N801
        @staticmethod
        @asynccontextmanager
        async def connect():  # noqa: ANN205
            yield None


class Resolver:
    def __init__(self, rows: dict[str, Client], bucket: Bucket) -> None:
        self.rows, self.bucket = rows, bucket

    async def resolve(self, slug: str) -> Ctx | None:
        row = self.rows.get(slug)
        return None if row is None else Ctx(row, self.bucket)

    async def find_code(self, code: str) -> Client | None:
        return next((r for r in self.rows.values() if r.workspace_code == code), None)

    async def context(self, row: Client) -> Ctx:
        return Ctx(row, self.bucket)

    async def aclose(self) -> None:
        return None


@pytest.fixture
def bucket() -> Bucket:
    return Bucket()


@pytest.fixture
def http(rows: dict[str, Client], bucket: Bucket) -> TestClient:
    app = create_app(resolver=Resolver(rows, bucket))  # type: ignore[arg-type]
    app.dependency_overrides[drafts.owner_client] = lambda: Ctx(rows["pilot-local"], bucket)
    return TestClient(app)


@pytest.fixture
def draft(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The pilot's draft: the changes the routes log are applied to it, as drafts.patched does."""
    import jsonpatch

    state: dict[str, Any] = {"doc": {"apps": {"theme": "quartz"}}, "tools": []}

    async def read(_conn: Any) -> tuple[dict[str, Any], str]:
        return state["doc"], "sha"

    async def apply_change(_ctx: Any, _author: Any, tool: str, patch: Any, summary: str) -> None:
        state["doc"] = jsonpatch.apply_patch(state["doc"], patch(state["doc"]))
        state["tools"].append((tool, summary))

    async def draft_out(_ctx: Any) -> dict[str, Any]:
        return {
            "workflow": state["doc"],
            "template_key": None,
            "base_version": None,
            "updated_at": "2026-12-09T00:00:00Z",
            "updated_by": None,
        }

    monkeypatch.setattr(drafts, "read", read)
    monkeypatch.setattr(drafts, "apply_change", apply_change)
    monkeypatch.setattr(drafts, "draft_out", draft_out)
    return state


OWNER = bearer(token("owner", client=None))
BRAND = f"/owner/clients/{uuid.uuid4()}/draft/brand"


def put(http: TestClient, path: str, data: bytes, kind: str) -> httpx.Response:
    return http.put(path, content=data, headers={**OWNER, "content-type": kind})


def test_brand_routes_need_an_owner_token(http: TestClient) -> None:
    assert http.get(BRAND).status_code == 401
    assert http.get(BRAND, headers=bearer(token())).status_code == 403


def test_an_uploaded_logo_is_stored_under_brand_and_named_in_the_draft(
    http: TestClient, draft: dict[str, Any], bucket: Bucket
) -> None:
    assert put(http, BRAND + "/logo", SVG, "image/svg+xml").status_code == 200, draft
    logo = draft["doc"]["apps"]["brand"]["logo"]
    assert (
        logo.startswith("logo-")
        and logo.endswith(".svg")
        and bucket.objects == {f"brand/{logo}": SVG}
    )
    assert put(http, BRAND + "/mark", PNG, "image/png").status_code == 200
    assert draft["doc"]["apps"]["brand"]["mark"].endswith(".png")
    assert draft["tools"] == [("set_brand", "Brand: new logo"), ("set_brand", "Brand: new mark")]

    # the links the console previews with serve each asset with its own type, and nothing else
    out = http.get(BRAND, headers=OWNER).json()
    served = http.get(out["logo_url"])
    assert served.status_code == 200 and served.content == SVG
    assert served.headers["content-type"] == "image/svg+xml"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in served.headers["content-security-policy"]
    assert http.get(out["mark_url"]).headers["content-type"] == "image/png"


def test_an_svg_with_a_script_or_a_large_logo_is_refused_and_nothing_stored(
    http: TestClient, draft: dict[str, Any], bucket: Bucket
) -> None:
    scripted = b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>'
    refused = put(http, BRAND + "/logo", scripted, "image/svg+xml")
    assert refused.status_code == 422 and refused.json()["code"] == "brand_refused"
    big = put(http, BRAND + "/logo", b"x" * (brand.LOGO_BYTES + 10), "image/png")
    assert big.status_code == 422 and "512 KB" in big.json()["detail"]
    assert put(http, BRAND + "/banner", PNG, "image/png").status_code == 422
    assert bucket.objects == {} and draft["tools"] == []


def test_an_image_without_alt_text_is_refused(
    http: TestClient, draft: dict[str, Any], bucket: Bucket
) -> None:
    for alt in ("", "   "):
        sent = http.post(
            BRAND + "/images", params={"alt": alt}, content=picture("JPEG"), headers=OWNER
        )
        assert sent.status_code == 422 and "alt text" in sent.json()["detail"]
    assert http.post(BRAND + "/images", content=picture("JPEG"), headers=OWNER).status_code == 422
    assert bucket.objects == {} and draft["tools"] == []


def test_an_image_is_stored_twice_as_webp_and_edited_by_key(
    http: TestClient, draft: dict[str, Any], bucket: Bucket
) -> None:
    photo = picture("JPEG")
    sent = http.post(BRAND + "/images", params={"alt": " The store "}, content=photo, headers=OWNER)
    assert sent.status_code == 200, sent.text
    [image] = draft["doc"]["apps"]["brand"]["images"]
    assert image["alt"] == "The store" and image["key"].startswith("img-")
    assert sorted(bucket.objects) == [
        f"brand/{image['key']}-1600.webp",
        f"brand/{image['key']}-800.webp",
    ]
    again = http.post(BRAND + "/images", params={"alt": "Again"}, content=photo, headers=OWNER)
    assert again.status_code == 422 and "already" in again.json()["detail"]

    edited = {**image, "alt": "The new store", "focal": {"x": 0.25, "y": 0.75}}
    body = {"images": [edited], "filler_seed": 4, "remove": ["logo"]}
    assert http.patch(BRAND, json=body, headers=OWNER).status_code == 200
    assert draft["doc"]["apps"]["brand"] == {"images": [edited], "filler_seed": 4}
    unknown = http.patch(BRAND, json={"images": [{"key": "nope", "alt": "A"}]}, headers=OWNER)
    assert unknown.status_code == 422 and "nope" in unknown.json()["detail"]
    assert http.patch(BRAND, json={"logo": "logo-x.svg"}, headers=OWNER).status_code == 422

    out = http.get(BRAND, headers=OWNER).json()
    assert out["images"][0]["alt"] == "The new store"
    small = http.get(out["images"][0]["url_small"])
    assert small.headers["content-type"] == "image/webp"
    assert Image.open(io.BytesIO(small.content)).size == (800, 400)


def test_at_most_12_images(http: TestClient, draft: dict[str, Any]) -> None:
    images = [{"key": f"img-{n}", "alt": "A"} for n in range(12)]
    draft["doc"] = {"apps": {"brand": {"images": images}}}
    full = http.post(BRAND + "/images", params={"alt": "B"}, content=PNG, headers=OWNER)
    assert full.status_code == 422 and "12" in full.json()["detail"]


def test_nothing_in_brand_is_readable_without_a_valid_unexpired_link(
    http: TestClient, bucket: Bucket
) -> None:
    bucket.objects["brand/logo-a.svg"] = SVG
    good = brand.signed_path("pilot-local", "logo-a.svg", 60)
    assert http.get(good).status_code == 200
    assert http.get("/brand/pilot-local/logo-a.svg").status_code == 422  # no exp or sig
    assert http.get(good.replace("sig=", "sig=0")).status_code == 403
    assert http.get(good.replace("logo-a", "logo-b")).status_code == 403  # signed for another
    assert http.get(good.replace("pilot-local", "qsr-local")).status_code == 403
    old = brand.signed_path("pilot-local", "logo-a.svg", 60, now=time.time() - 600)
    expired = http.get(old)
    assert expired.status_code == 403 and "expired" in expired.json()["detail"]
    traversal = brand.signed_path("pilot-local", "..%2Fcases.pdf", 60)
    assert http.get(traversal).status_code in {403, 404}
    gone = brand.signed_path("pilot-local", "logo-gone.svg", 60)
    assert http.get(gone).status_code == 404
    elsewhere = brand.signed_path("nobody", "logo-a.svg", 60)
    assert http.get(elsewhere).status_code == 404


BRANDED = {"logo": "logo-a.svg", "mark": "mark-b.png", "images": [{"key": "store", "alt": "S"}]}


def test_the_workspace_gives_the_logo_and_mark_links_but_no_images(
    http: TestClient, rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    shown = release()
    shown.ui["brand"] = BRANDED

    async def active(_conn: Any) -> Any:
        return shown

    monkeypatch.setattr(releases, "active_release", active)
    body = http.post("/auth/workspace", json={"workspace_code": "PILOT-LOCAL"}).json()
    found = body["brand"]
    assert found["seed"] == "pilot-local" and found["images"] == []
    assert found["logo_url"].startswith("/brand/pilot-local/logo-a.svg?")
    assert found["mark_url"].startswith("/brand/pilot-local/mark-b.png?")
    expires = int(parse_qs(urlsplit(found["logo_url"]).query)["exp"][0])
    assert expires <= time.time() + 2 * brand.WORKSPACE_TTL  # minutes, not the session's hour

    shown.ui["brand"] = {"logo": "https://cdn.example.com/x.svg"}  # never fail sign-in over it
    body = http.post("/auth/workspace", json={"workspace_code": "PILOT-LOCAL"}).json()
    assert body["brand"]["logo_url"] is None


def test_app_ui_gives_every_brand_link_with_the_session(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    shown = release()
    shown.ui["brand"] = BRANDED

    async def active(_conn: Any) -> Any:
        return shown

    async def person(_conn: Any, uid: uuid.UUID) -> tasks.Person:
        return tasks.Person(uid, {"legal": 1})

    monkeypatch.setattr(releases, "active_release", active)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(archives, "actor", nobody)
    monkeypatch.setattr(archives, "every_rule", no_rules)
    monkeypatch.setattr(junk, "logged", not_logged)
    found = http.get("/app/ui", headers=bearer(token())).json()["client"]["brand"]
    assert found["logo_url"].startswith("/brand/pilot-local/")
    assert [i["key"] for i in found["images"]] == ["store"]


async def no_rules(_conn: object, _live: object) -> list[Any]:
    return []


async def not_logged(_conn: object, _who: object) -> bool:
    return False


async def nobody(_conn: object, uid: uuid.UUID, me: tasks.Person) -> archives.Actor:
    return archives.Actor(uid, False, me.levels, me.roles)

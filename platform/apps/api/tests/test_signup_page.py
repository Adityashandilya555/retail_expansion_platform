"""Our sign-up page's logos (`zm_api.signup_page`): what an upload is kept as, who may change the
lists, and (`integration`, pg-platform only) the round trip the page reads."""

import asyncio
import io
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import brand, signup_page
from zm_api.main import create_app

from .test_brand import SVG, picture
from .test_owner_clients import RUN, owner  # noqa: F401 (the migrated platform + an owner)

TECHNOLOGIES = [
    *("Claude", "Supabase", "Railway", "Vercel", "GitHub", "Resend", "Sentry", "PostgreSQL"),
    *("Docker", "FastAPI", "React", "MCP"),
]


def test_an_svg_is_kept_as_it_is_and_a_picture_as_a_small_webp() -> None:
    file, kept = signup_page.logo_file(SVG, "image/svg+xml; charset=utf-8")
    assert kept == SVG and brand.NAME.match(file) and file.endswith(".svg")
    file, kept = signup_page.logo_file(picture("JPEG", (2000, 1000)), "image/jpeg")
    assert brand.NAME.match(file) and file.endswith(".webp")
    assert Image.open(io.BytesIO(kept)).size == (signup_page.WIDTH, signup_page.WIDTH // 2)


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>', "image/svg+xml"),
        (SVG, "image/png"),  # the type says one thing, the file another
        (b"not an image", "image/webp"),
    ],
)
def test_a_file_that_isnt_a_safe_logo_is_refused(data: bytes, kind: str) -> None:
    with pytest.raises(brand.BrandRefused):
        signup_page.logo_file(data, kind)


@pytest.fixture
def api(owner: str) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(create_app()) as client:
        client.headers["Authorization"] = f"Bearer {owner}"
        yield client


def put(api: TestClient, kind: str, name: str, data: bytes = SVG, of: str = "image/svg+xml"):  # type: ignore[no-untyped-def]
    path = f"/owner/signup-page/{kind}"
    return api.put(path, params={"name": name}, content=data, headers={"content-type": of})


@pytest.mark.integration
def test_the_page_starts_with_the_technologies_we_run_on(api: TestClient) -> None:
    with TestClient(create_app()) as anyone:
        listed = anyone.get("/signup-page").json()["technologies"]
        assert [t["name"] for t in listed][:12] == TECHNOLOGIES
        for logo in listed[:12]:
            data = anyone.get(logo["logo"]).content
            assert brand.svg_problem(data) is None, logo["name"]


@pytest.mark.integration
def test_a_brand_is_on_the_page_once_added_and_off_it_once_removed(api: TestClient) -> None:
    name = f"Tea House {RUN}"
    made = put(api, "brands", f"  {name} ")
    assert made.status_code == 200, made.text
    [mine] = [b for b in made.json()["brands"] if b["name"] == name]
    with TestClient(create_app()) as anyone:  # no sign-in: a visitor
        assert mine in anyone.get("/signup-page").json()["brands"]
        shown = anyone.get(mine["logo"])
        assert shown.content == SVG and shown.headers["content-type"] == "image/svg+xml"
        assert shown.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in shown.headers["content-security-policy"]

        # the same name, however it is written, gets the new logo and keeps its place
        [again] = [
            b
            for b in put(api, "brands", name.upper(), picture("PNG"), "image/png").json()["brands"]
            if b["id"] == mine["id"]
        ]
        assert again["name"] == name.upper() and again["logo"].endswith(".webp")
        assert anyone.get(mine["logo"]).status_code == 404

        # a brand isn't a technology: each list removes only its own
        assert api.delete(f"/owner/signup-page/technologies/{mine['id']}").status_code == 404
        left = api.delete(f"/owner/signup-page/brands/{mine['id']}").json()["brands"]
        assert mine["id"] not in {b["id"] for b in left}
        assert anyone.get(again["logo"]).status_code == 404


@pytest.mark.integration
def test_a_full_list_takes_a_new_logo_but_no_new_name(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = api.get("/signup-page").json()["technologies"]
    monkeypatch.setitem(signup_page.MOST, "technologies", len(listed))
    full = put(api, "technologies", f"One more {RUN}")
    assert full.status_code == 409 and "remove one first" in full.json()["detail"]
    data = api.get(listed[0]["logo"]).content
    assert put(api, "technologies", listed[0]["name"], data).json()["technologies"] == listed


@pytest.mark.integration
def test_uploads_at_the_same_moment_dont_pass_the_limit(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = api.get("/signup-page").json()["technologies"]
    monkeypatch.setitem(signup_page.MOST, "technologies", len(listed) + 1)
    read = signup_page._page

    async def slowly(conn: AsyncConnection) -> signup_page.SignupPageOut:
        await asyncio.sleep(0.3)  # added but not committed yet: the others count meanwhile
        return await read(conn)

    monkeypatch.setattr(signup_page, "_page", slowly)
    with ThreadPoolExecutor(8) as at_once:
        answers = list(
            at_once.map(lambda i: put(api, "technologies", f"Racer {i} {RUN}"), range(8))
        )
    now = api.get("/signup-page").json()["technologies"]
    for one in now[len(listed) :]:
        api.delete(f"/owner/signup-page/technologies/{one['id']}")
    assert sorted(a.status_code for a in answers) == [200] + [409] * 7
    assert len(now) == len(listed) + 1


@pytest.mark.parametrize("name", ["", "   ", "x" * 61])
@pytest.mark.integration
def test_a_name_is_needed_and_short(api: TestClient, name: str) -> None:
    assert put(api, "brands", name).status_code == 422

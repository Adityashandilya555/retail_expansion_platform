"""The client's brand (S3-39): `apps.brand` holds asset keys, never URLs; every image has alt
text; a block's `image` names one of the brand's images."""

import copy
from typing import Any

import pytest

from zm_schema import catalogue, validate

PHOTO = {  # a block taking an `image`, as the hero blocks (S3-40) will
    "version": 1,
    "description": "A photo",
    "props": {
        "type": "object",
        "properties": {"image": {"type": "string", "x-zm-holds": "image"}},
        "additionalProperties": False,
    },
}
MENU = [{"page": "start", "label": "Start", "visible_to": ["*"]}]


def brand(doc: dict[str, Any], **values: Any) -> list[str]:
    doc.setdefault("apps", {})["brand"] = values
    return [str(e) for e in validate(doc)]


def test_a_brand_of_keys_and_alt_texts_is_valid(minimal: dict[str, Any]) -> None:
    assert brand(minimal) == []
    images = [{"key": "storefront", "alt": "The Indiranagar store", "focal": {"x": 0.3, "y": 0.6}}]
    assert brand(minimal, logo="logo-1a2b.svg", mark="mark-3c.png", images=images) == []


@pytest.mark.parametrize(
    ("values", "path"),
    [
        ({"logo": "https://cdn.example.com/logo.svg"}, "apps.brand.logo"),  # a key, never a URL
        ({"logo": "brand/../logo.svg"}, "apps.brand.logo"),
        ({"images": [{"key": "storefront"}]}, "apps.brand.images[0].alt"),  # alt is required
        ({"images": [{"key": "storefront", "alt": ""}]}, "apps.brand.images[0].alt"),
        ({"images": [{"key": "a", "alt": "A", "focal": {"x": 2, "y": 0}}]}, "focal.x"),
        ({"images": [{"key": f"i{n}", "alt": "A"} for n in range(13)]}, "apps.brand.images"),
        ({"filler_seed": 6}, "apps.brand.filler_seed"),
    ],
)
def test_a_url_a_missing_alt_or_too_many_images_is_refused(
    minimal: dict[str, Any], values: dict[str, Any], path: str
) -> None:
    found = brand(minimal, **values)
    assert found and path in found[0], found


def test_two_images_under_one_key_are_refused(minimal: dict[str, Any]) -> None:
    twice = [{"key": "store", "alt": "One"}, {"key": "store", "alt": "Two"}]
    assert brand(minimal, images=twice) == [
        "apps.brand.images[1].key: duplicate brand image key 'store'"
    ]


def test_a_block_naming_a_removed_image_is_reported(
    minimal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ui = copy.deepcopy(catalogue.load())
    ui["blocks"]["photo"] = {"1": PHOTO}
    for region in ui["layouts"]["standard"]["regions"]:
        region["allowed_blocks"].append("photo")
    monkeypatch.setattr(catalogue, "load", lambda: ui)

    def page(image: str) -> list[str]:
        doc = copy.deepcopy(minimal)
        photo = {"block": "photo", "props": {"image": image}}
        doc["apps"] = {
            "brand": {"images": [{"key": "store", "alt": "The store"}]},
            "pages": [{"key": "start", "layout": "standard", "regions": {"main": [photo]}}],
            "nav": MENU,
        }
        return [str(e) for e in validate(doc)]

    assert page("store") == []
    assert page("old") == [
        "apps.pages[0].regions.main[0].props.image: page 'start', region 'main':"
        " block 'photo': 'old' is not a brand image"
    ]

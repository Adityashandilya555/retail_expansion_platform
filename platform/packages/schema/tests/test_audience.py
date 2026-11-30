"""#56: `visible_to` on nav items, pages and sections: `"*"`, `"<dept>"`, `"<dept>:<n>"`."""

from typing import Any

import pytest

from zm_schema import audience, validate


@pytest.mark.parametrize(
    ("visible_to", "levels", "admitted"),
    [
        (None, {}, True),  # absent: everyone, as before #56
        (["*"], {}, True),
        (["legal"], {"legal": 1}, True),
        (["legal:2"], {"legal": 1}, False),
        (["legal:2"], {"legal": 2}, True),
        (["legal:2"], {"legal": 3}, True),  # or above
        (["legal:2"], {"bd": 2}, False),  # another department's level isn't legal's
        (["bd", "legal:2"], {"bd": 1}, True),  # any entry
        (["legal:x"], {"legal": 5}, False),  # malformed never widens access
        ([], {"legal": 1}, False),
    ],
)
def test_admits(visible_to: list[str] | None, levels: dict[str, int], admitted: bool) -> None:
    assert audience.admits(visible_to, levels) is admitted


def test_parse() -> None:
    assert audience.parse("*") is None
    assert audience.parse("legal") == ("legal", 1)
    assert audience.parse("legal:2") == ("legal", 2)
    for bad in ("legal:", "legal:0", "legal:-1", "legal:two", "legal:²"):
        with pytest.raises(ValueError, match="whole number"):
            audience.parse(bad)


def test_validation_checks_each_entry_on_nav_pages_and_sections(minimal: dict[str, Any]) -> None:
    minimal["forms"]["site_start"]["sections"][0]["visible_to"] = ["bd:1", "bd:2"]
    minimal["apps"] = {
        "pages": [{"key": "home", "layout": "standard", "visible_to": ["ops"]}],
        "nav": [{"page": "home", "label": "Home", "visible_to": ["*", "bd", "bd:x"]}],
    }
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors == {
        "forms.site_start.sections[0].visible_to[1]": "department 'bd' has no level 2",
        "apps.pages[0].visible_to[0]": "unknown department 'ops'",
        "apps.nav[0].visible_to[2]": "'bd:x': the level after ':' must be a whole number from 1",
    }


def test_an_empty_visible_to_on_a_page_or_section_is_refused(minimal: dict[str, Any]) -> None:
    minimal["forms"]["site_start"]["sections"][0]["visible_to"] = []
    assert [e.path for e in validate(minimal)] == ["forms.site_start.sections[0].visible_to"]


def test_a_case_page_cant_have_visible_to(minimal: dict[str, Any]) -> None:
    """The shell opens any case on a default page: a rule there would hide nothing."""
    minimal["apps"] = {
        "pages": [
            {"key": "home", "layout": "standard"},
            {
                "key": "site",
                "layout": "case",
                "flow": minimal["flows"][0]["key"],
                "visible_to": ["bd"],
            },
        ],
        "nav": [{"page": "home", "label": "Home", "visible_to": ["*"]}],
    }
    errors = {e.path: e.message for e in validate(minimal)}
    assert (
        errors.get("apps.pages[1].visible_to")
        == "a case page can't have visible_to: cases follow scope"
    )

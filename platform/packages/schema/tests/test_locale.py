"""A client's locale, case nouns, icons and address rules come from its workflow; India is only
the default (dynamic config)."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from zm_schema.countries import ANYWHERE, INDIA, address_rules
from zm_schema.locale import (
    DEFAULT_FLOW_ICON,
    case_nouns,
    flow_icon,
    format_money,
    format_number,
    locale_of,
    plural_label,
    timezone_of,
)
from zm_schema.models import DEFAULT_LOCALE, DEFAULT_TIMEZONE, Locale, Org

UAE = Locale(currency="AED", number_format="en-AE", country="AE")
UK = Locale(currency="GBP", number_format="en-GB", country="GB")


def test_a_workflow_without_a_locale_is_india() -> None:
    assert locale_of({}) == locale_of(None) == DEFAULT_LOCALE
    assert (DEFAULT_LOCALE.currency, DEFAULT_LOCALE.number_format, DEFAULT_LOCALE.country) == (
        "INR",
        "en-IN",
        "IN",
    )
    assert timezone_of({"org": {}}) == DEFAULT_TIMEZONE == "Asia/Kolkata"


def test_the_workflow_s_own_locale_and_timezone_win() -> None:
    wf = {
        "org": {
            "locale": UAE.model_dump(),
            "calendar": {"timezone": "Asia/Dubai"},
        }
    }
    assert locale_of(wf) == UAE
    assert timezone_of(wf) == "Asia/Dubai"


@pytest.mark.parametrize(
    "bad",
    [
        {"currency": "rupees"},
        {"currency": "inr"},
        {"country": "India"},
    ],
)
def test_a_locale_takes_only_iso_codes(bad: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        Locale.model_validate(bad)


def test_an_org_s_locale_is_optional() -> None:
    assert Org.model_fields["locale"].default is None


@pytest.mark.parametrize(
    ("value", "locale", "shown"),
    [
        (2500000, DEFAULT_LOCALE, "25,00,000"),
        (12345678.5, DEFAULT_LOCALE, "1,23,45,678.5"),
        (999, DEFAULT_LOCALE, "999"),
        (2500000, UAE, "2,500,000"),
        (-1234.25, UK, "-1,234.25"),
        (1.0, UK, "1"),
    ],
)
def test_numbers_group_by_the_client_s_format(value: float, locale: Locale, shown: str) -> None:
    assert format_number(value, locale) == shown


@pytest.mark.parametrize(
    ("value", "locale", "shown"),
    [
        (2500000, DEFAULT_LOCALE, "₹25,00,000"),
        (2500000, UAE, "AED 2,500,000"),
        (-50, UK, "-£50"),
        (10, Locale(currency="CHF", number_format="de-CH", country="CH"), "CHF 10"),
    ],
)
def test_money_is_written_in_the_client_s_currency(
    value: float, locale: Locale, shown: str
) -> None:
    assert format_money(value, locale) == shown


def test_a_flow_names_its_cases_and_picks_its_icon() -> None:
    sites = {"case_label": "Site"}
    land = {"case_label": "Plot of land", "case_label_plural": "Plots of land", "icon": "map-pin"}
    assert (plural_label(sites), flow_icon(sites)) == ("Sites", DEFAULT_FLOW_ICON)
    assert (plural_label(land), flow_icon(land)) == ("Plots of land", "map-pin")


def test_case_nouns_are_the_one_flow_s_else_neutral() -> None:
    work = {"case_label": "Work order", "case_label_plural": "Work orders"}
    assert case_nouns({"flows": [work]}) == ("work order", "work orders")
    assert case_nouns({"flows": [work, {"case_label": "Site"}]}) == ("case", "cases")
    assert case_nouns({}) == ("case", "cases")


def test_address_rules_per_country_and_a_generic_one_for_the_rest() -> None:
    assert address_rules("IN") is INDIA
    assert (INDIA.region_label, INDIA.postal_label, len(INDIA.regions)) == ("State", "PIN code", 36)
    uae = address_rules("AE")
    assert (uae.region_label, uae.postal_label, uae.postal_pattern) == ("Emirate", "P.O. Box", None)
    assert "Dubai" in uae.regions
    assert address_rules("US").postal_label == "ZIP code"
    assert address_rules("GB").postal_label == "Postcode"
    assert address_rules("ZZ") is ANYWHERE
    assert (ANYWHERE.regions, ANYWHERE.postal_pattern) == ((), None)


# --- guard: the locale is read, never written into product code ------------------------------

PLATFORM = Path(__file__).resolve().parents[3]
DEFAULTS = {
    # where India is named once, as the default every client gets until it sets its own
    "packages/schema/src/zm_schema/models.py",
    "packages/schema/src/zm_schema/locale.py",
    "packages/schema/src/zm_schema/countries.py",
    "packages/zm-ui/src/locale.ts",
    # "₹ 2,20,000" and "Rs. 1.5 L" are read as amounts whatever the client's currency
    "packages/zm-forms/src/format.ts",
    "apps/api/src/zm_api/sheets.py",
}
HARDCODED = re.compile(r"""["'`](en-IN|en-GB|Asia/Kolkata|INR)["'`]|["'`][^"'`\n]*₹""")


def _code(path: Path) -> Iterator[tuple[int, str]]:
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        bare = line.strip()
        if not bare.startswith(("//", "#", "*", "/*")) and '"""' not in bare:
            yield n, line


def test_no_product_code_writes_india_s_locale_itself() -> None:
    found = []
    for root in ("apps", "packages"):
        for path in (PLATFORM / root).rglob("*"):
            rel = path.relative_to(PLATFORM).as_posix()
            if (
                path.suffix not in {".py", ".ts", ".tsx"}
                or rel in DEFAULTS
                or "/tests/" in rel
                or "/test/" in rel
                or "/dev/" in rel
                or "node_modules" in rel
                or ".test." in rel
                or rel.endswith((".d.ts", "samples.ts", "samples.tsx"))
            ):
                continue
            found += [
                f"{rel}:{n}: {line.strip()}" for n, line in _code(path) if HARDCODED.search(line)
            ]
    assert found == [], "\n".join(found)


@pytest.mark.parametrize("tag", ["en-IN", "en-AE", "de-CH", "zh-Hant-TW", "es-419", "fil-PH", "en"])
def test_a_number_format_browsers_take_is_accepted(tag: str) -> None:
    assert Locale(number_format=tag).number_format == tag


@pytest.mark.parametrize(
    "tag", ["en-12", "en-a1", "en-x1", "en-in", "EN-IN", "en_IN", "en-IN-x", ""]
)
def test_a_number_format_intl_would_throw_on_is_refused(tag: str) -> None:
    """`Intl.NumberFormat` throws a RangeError on the first three, and every amount the app draws
    goes through it."""
    with pytest.raises(ValidationError):
        Locale(number_format=tag)

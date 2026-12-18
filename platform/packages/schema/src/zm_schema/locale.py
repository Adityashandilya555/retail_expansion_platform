"""What a workflow calls things and how it writes them: the one place the API, the worker and the
compiler read a client's locale, case nouns and icons from, so none of them writes "₹", "en-IN",
"Asia/Kolkata" or "site" itself. Each takes the raw `workflow.json` (a dict), as callers hold it.
`@zm/ui`'s `locale.ts` is the browser's twin."""

from collections.abc import Mapping
from typing import Any

from zm_schema.models import DEFAULT_LOCALE, DEFAULT_TIMEZONE, Locale

DEFAULT_FLOW_ICON = "folder"
"""A flow's icon when the workflow sets none."""

CURRENCY_SYMBOLS = {
    "AED": "AED ",
    "AUD": "A$",
    "CAD": "C$",
    "EUR": "€",
    "GBP": "£",
    "INR": "₹",
    "JPY": "¥",
    "SAR": "SAR ",
    "SGD": "S$",
    "USD": "$",
}
"""How a code is written before an amount; any other code is written as itself and a space."""


def locale_of(workflow: Mapping[str, Any] | None) -> Locale:
    """The workflow's `org.locale`, or the default (India) when it sets none."""
    raw = ((workflow or {}).get("org") or {}).get("locale")
    return Locale.model_validate(raw) if raw else DEFAULT_LOCALE


def timezone_of(workflow: Mapping[str, Any] | None) -> str:
    """The workflow's `org.calendar.timezone`, or DEFAULT_TIMEZONE."""
    return (((workflow or {}).get("org") or {}).get("calendar") or {}).get(
        "timezone"
    ) or DEFAULT_TIMEZONE


def plural_label(flow: Mapping[str, Any]) -> str:
    """A flow's `case_label_plural`, or its `case_label` + "s" ("Site" → "Sites")."""
    return flow.get("case_label_plural") or f"{flow['case_label']}s"


def flow_icon(flow: Mapping[str, Any]) -> str:
    return flow.get("icon") or DEFAULT_FLOW_ICON


def case_nouns(workflow: Mapping[str, Any] | None) -> tuple[str, str]:
    """(one, many) in lower case for messages about cases of any flow: the flow's own when the
    workflow has one flow, else "case"/"cases"."""
    flows = (workflow or {}).get("flows") or []
    if len(flows) != 1:
        return "case", "cases"
    return flows[0]["case_label"].lower(), plural_label(flows[0]).lower()


def _group(digits: str, indian: bool) -> str:
    if not indian or len(digits) <= 3:
        return f"{int(digits):,}"
    head, tail = digits[:-3], digits[-3:]
    pairs = []
    while len(head) > 2:
        pairs.insert(0, head[-2:])
        head = head[:-2]
    return ",".join([head, *pairs, tail]) if head else ",".join([*pairs, tail])


def format_number(value: float, locale: Locale = DEFAULT_LOCALE, decimals: int = 2) -> str:
    """`1250000.5` → "12,50,000.5" under en-IN, "1,250,000.5" otherwise; trailing zeros dropped."""
    sign = "-" if value < 0 else ""
    whole, _, frac = f"{abs(value):.{decimals}f}".partition(".")
    frac = frac.rstrip("0")
    grouped = _group(whole, locale.number_format.endswith("-IN"))
    return f"{sign}{grouped}{'.' + frac if frac else ''}"


def format_money(value: float, locale: Locale = DEFAULT_LOCALE) -> str:
    """`250000` → "₹2,50,000" (INR, en-IN), "AED 250,000" (AED, en-AE), "£250,000" (GBP)."""
    symbol = CURRENCY_SYMBOLS.get(locale.currency, f"{locale.currency} ")
    return f"{'-' if value < 0 else ''}{symbol}{format_number(abs(value), locale)}"

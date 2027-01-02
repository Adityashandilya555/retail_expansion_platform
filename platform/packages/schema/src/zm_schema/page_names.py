"""The names a page's blocks use (issue 469): fields, flows, stages, statuses, lists, KPIs, images.

A block draws nothing for a name that doesn't exist, without telling why, so validation refuses it
here. What a prop names is said by the block's own manifest (`x-zm-holds`, listed in
`packages/zm-blocks/manifest.schema.json`), so a new block is checked without a change here.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any

from jsonschema import Draft202012Validator

from zm_schema import catalogue

FIELDS = frozenset({"field", "start_field", "start_date", "document"})
"""The kinds that name a field."""
IN_FLOW = {
    "stage": "a stage of",
    "status": "a status of",
    "field": "a field of",
    "start_field": "a field on the start form of",
    "start_date": "a date field on the start form of",
    "start_section": "a section on the start form of",
    "document": "a document field of",
}
"""The kinds that belong to the block's flow, as a refusal says them."""
IN_DOC = {
    "flow": "a flow",
    "kpi": "a KPI",
    "list": "a list",
    "image": "a brand image",
    "department": "a department",
}
"""The kinds the whole document has one set of."""
PRIORITY = "case_priority"
"""The case_table column that shows a case's priority (issue 558), unless its flow has a field of
that name: the one built-in column a field wins over, as it came after fields could be columns."""


@dataclass(frozen=True)
class Named:
    """One name in a block's props: where under `props`, what kind (`x-zm-holds`), the name, and
    the other values the prop takes (`x-zm-or`), which the name isn't one of but for `PRIORITY`."""

    at: tuple[str | int, ...]
    holds: str
    name: str
    others: tuple[str, ...] = ()


def did_you_mean(name: str, known: Iterable[str]) -> str:
    """`; did you mean 'ca_code'?` for the known name nearest to `name`, else nothing."""
    by_lower = {k.lower(): k for k in known}
    near = get_close_matches(name.lower(), by_lower, 1)
    return f"; did you mean '{by_lower[near[0]]}'?" if near else ""


def _walk(schema: Any, value: Any, at: tuple[str | int, ...]) -> Iterator[Named]:
    if not isinstance(schema, dict):
        return
    if isinstance(value, str):
        holds, others = schema.get("x-zm-holds"), tuple(schema.get("x-zm-or", ()))
        if holds not in (None, "text") and (value not in others or value == PRIORITY):
            yield Named(at, holds, value, others)
    elif isinstance(value, dict):
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                yield from _walk(sub, value[key], (*at, key))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _walk(schema.get("items"), item, (*at, i))
    branches = [b for k in ("allOf", "oneOf", "anyOf") for b in schema.get(k, ())]
    if "if" in schema:
        applies = Draft202012Validator(schema["if"]).is_valid(value)
        branches.append(schema.get("then" if applies else "else"))
    for branch in branches:
        yield from _walk(branch, value, at)


def manifest_of(block: str, props: Any) -> dict[str, Any] | None:
    """The manifest the shell draws `props` with: the newest version that takes them, else (a
    draft that isn't valid) the newest; None for an unknown block."""
    versions = catalogue.load()["blocks"].get(block) or {}
    newest_first = sorted(versions.values(), key=lambda m: m["version"], reverse=True)
    takes = (m for m in newest_first if Draft202012Validator(m["props"]).is_valid(props))
    return next(takes, newest_first[0] if newest_first else None)


def names_in(block: str, props: Any) -> list[Named]:
    """Every name in a block's props, in the manifest's order."""
    manifest = manifest_of(block, props)
    return [] if manifest is None else list(dict.fromkeys(_walk(manifest["props"], props, ())))


def draws_section(block: str, props: dict[str, Any], section: str) -> bool:
    """Whether a block draws the start form's `section` whole, naming none of its fields: its
    props list that section, or say nothing of sections."""
    manifest = manifest_of(block, props)
    known = manifest["props"].get("properties", {}) if manifest is not None else {}
    return any(
        name not in props or section in props[name]
        for name, prop in known.items()
        if prop.get("items", {}).get("x-zm-holds") == "start_section"
    )


def flow_of(block: str, props: Any, page_flow: str | None, first: str | None) -> str | None:
    """The flow a block shows, as the shell picks it (cases.tsx `flowOf`): its `flow` prop, else
    the release's first; a block without that prop shows its page's flow."""
    manifest = manifest_of(block, props)
    if manifest is not None and "flow" in manifest["props"].get("properties", {}):
        named = props.get("flow") if isinstance(props, dict) else None
        return first if named is None else named
    return page_flow or first


OF_PAGE = frozenset({"flow_map", "stage_pipeline"})
"""Blocks that show their page's flow when they name none (cases.tsx, `props.flow ?? page.flow`)."""
OF_FLOW = frozenset({"case_table", "case_search", "case_chart", "trend_chart"}) | OF_PAGE
"""Blocks that are all about one flow."""


def lists_all(block: str, props: Any) -> bool:
    """Whether a block lists every case of its flow, so a person can find any of them there: a
    table, or a search (issue 730). Only an absent `stages` lists every case: a table shows none
    for `[]` (the browser's inTableScope keeps a case whose stage is one of them)."""
    return block in ("case_table", "case_search") and _get(props, "stages") is None


def names_no_flow(block: str, props: Any, page_flow: str | None) -> bool:
    """Whether what the block shows is the release's first flow only because nothing says which
    (issue 730). A KPI has a flow of its own, and what covers every flow needs none."""
    if _get(props, "flow") is not None or (block in OF_PAGE and page_flow is not None):
        return False
    if block in OF_FLOW:
        return _get(_get(props, "measure"), "kpi") is None
    if block in ("kpi_strip", "welcome_hero"):
        tiles = _get(props, "tiles")  # of a draft that may not be valid yet
        kinds = [_get(t, "kind") for t in tiles] if isinstance(tiles, list) else []
        return bool(_get(props, "start")) or any(kind != "kpi" for kind in kinds)
    return False


def _get(props: Any, key: str) -> Any:
    return props.get(key) if isinstance(props, dict) else None

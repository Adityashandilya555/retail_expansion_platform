"""Who a `user` field may pick (`FieldDef.pick_from`, issues 221 and 508), as a draft, a release
and a compiled form (`x-zm-pick-from`) store it: one entry, or a list of them."""

from collections.abc import Mapping
from typing import Any


def entries(pick_from: Any) -> list[Any]:
    """The entries of a `pick_from`: a single one (all there was before issue 508, so releases
    hold it) as a list of one; none when unset."""
    if not pick_from:
        return []
    return pick_from if isinstance(pick_from, list) else [pick_from]


def region_fields(pick_from: Any) -> list[str]:
    """The fields its "same region as the case" entries read, each once."""
    found = [e["region_from"] for e in entries(pick_from) if e.get("region_from")]
    return list(dict.fromkeys(found))


def matches(
    entry: Mapping[str, Any],
    memberships: list[list[str]],
    roles: frozenset[str],
    values: Mapping[str, Any],
) -> bool:
    """Whether someone fits one entry. `memberships` are `[department, level, region?]`, `roles`
    the `org.roles` keys they hold, `values` the case's. While the case has no region, an entry
    that asks for its region fits nobody: a limit that can't be read never lets everyone in."""
    if "role" in entry:
        return entry["role"] in roles
    region = None
    if entry.get("region_from"):
        region = values.get(entry["region_from"])
        if not isinstance(region, str) or not region:
            return False
    level, above = entry.get("level", 1), entry.get("or_above", True)

    def fits(m: list[str]) -> bool:
        if region is not None and m[2:] != [region]:
            return False
        if "department" not in entry:
            return region is not None  # an entry that asks for nothing lets nobody in
        if m[0] != entry["department"] or len(m) < 2:
            return False
        return int(m[1]) == level or (above and int(m[1]) > level)

    return any(fits(m) for m in memberships)

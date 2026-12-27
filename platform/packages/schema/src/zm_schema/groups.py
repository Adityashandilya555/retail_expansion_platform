"""Operaton candidate groups of department levels: one copy of the rule for the compiler, the
API's start and team checks (#26) and the rule evaluator (#214)."""

from collections.abc import Iterable, Mapping
from typing import Any


def group_id(department: str, level: int) -> str:
    """Operaton candidate group for a department level, e.g. `legal__L2`."""
    return f"{department}__L{level}"


REGION_SEP = "__r_"
"""Issue 256: `<dept>__L<n>__r_<region>`, a level's members in one region (opt-in)."""


def region_group(department: str, level: int, region: str) -> str:
    """Operaton candidate group for a department level in a region, e.g. `legal__L2__r_west`."""
    return f"{group_id(department, level)}{REGION_SEP}{region}"


def role_group(key: str) -> str:
    """Operaton candidate group for a role, e.g. `role__cfo`."""
    return f"role__{key}"


def level_groups(
    levels: Mapping[str, Iterable[int]], department: str, level: int, or_above: bool
) -> list[str]:
    """The groups of a level: its own, or every level from it up (`or_above`)."""
    ns = [n for n in levels.get(department, []) if n >= level] if or_above else [level]
    return [group_id(department, n) for n in ns]


def did_var(step: str) -> str:
    """The case variable holding the groups of whoever last submitted a step (issue 493); not
    `zm_did_…`, a stage's own marks of what its cleanup undoes (issue 525)."""
    return f"zm_by__{step}"


def place_groups(levels: Mapping[str, Iterable[int]], who: Any) -> list[str]:
    """The groups of which a person at a rule's `PersonPlace` holds one (issue 493)."""
    if who.role is not None:
        return [role_group(who.role)]
    return [
        group_id(d, n) if who.region is None else region_group(d, n, who.region)
        for d in ([who.department] if who.department is not None else levels)
        for n in levels.get(d, ())
        if who.level is None or n == who.level or (who.or_above and n > who.level)
    ]

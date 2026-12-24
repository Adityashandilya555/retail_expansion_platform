"""Operaton candidate groups of department levels: one copy of the rule for the compiler, the
API's start and team checks (#26) and the rule evaluator (#214)."""

from collections.abc import Iterable, Mapping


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

"""Who sees a nav item, page, section or KPI (#56, S2-15): its `visible_to`.

Each entry is `"*"` (everyone), `"<dept>"` (that department, any level), `"<dept>:<n>"` (that
department at level n or above) or `"role:<key>"` (the holders of a role of `org.roles`, #510).
An absent `visible_to` (pages, sections, KPIs) shows to everyone, as before #56; the API applies
the rule before the browser sees anything.
"""

import re
from collections.abc import Iterable, Mapping

EVERYONE = "*"
ROLE = "role:"
"""The prefix of a role entry: `role:<key>`. A key starts with a letter, so `role:2` stays level 2
of a department called `role`."""
_ROLE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def role_of(entry: str) -> str | None:
    """`"role:observer"` → "observer"; any other entry → None."""
    key = entry.removeprefix(ROLE)
    return key if key != entry and _ROLE_KEY.fullmatch(key) else None


def parse(entry: str) -> tuple[str, int] | None:
    """`"legal:2"` → ("legal", 2), `"legal"` → ("legal", 1), `"*"` → None (everyone). A level that
    isn't a whole number ≥ 1 raises ValueError, and so does a role entry (`role_of` reads it)."""
    if entry == EVERYONE:
        return None
    if role_of(entry) is not None:
        raise ValueError(f"'{entry}' names a role, not a department")
    department, sep, level = entry.partition(":")
    if not sep:
        return department, 1
    if not (level.isascii() and level.isdigit()) or int(level) < 1:
        raise ValueError(f"'{entry}': the level after ':' must be a whole number from 1")
    return department, int(level)


def admits(
    visible_to: Iterable[str] | None,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
) -> bool:
    """True when `levels` (department → the user's level) or `roles` (the role keys they hold)
    meet any entry; None: everyone."""
    if visible_to is None:
        return True
    held = set(roles)
    for entry in visible_to:
        if (role := role_of(entry)) is not None:
            if role in held:
                return True
            continue
        try:
            rule = parse(entry)
        except ValueError:
            continue  # refused by validation; never widens access
        if rule is None or levels.get(rule[0], 0) >= rule[1]:
            return True
    return False

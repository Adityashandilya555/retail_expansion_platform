"""Who sees a nav item, page or section (#56, S2-15): its `visible_to`.

Each entry is `"*"` (everyone), `"<dept>"` (that department, any level) or `"<dept>:<n>"` (that
department at level n or above). An absent `visible_to` (pages, sections) shows to everyone, as
before #56; the API applies the rule before the browser sees anything.
"""

from collections.abc import Iterable, Mapping

EVERYONE = "*"


def parse(entry: str) -> tuple[str, int] | None:
    """`"legal:2"` → ("legal", 2), `"legal"` → ("legal", 1), `"*"` → None (everyone). A level that
    isn't a whole number ≥ 1 raises ValueError."""
    if entry == EVERYONE:
        return None
    department, sep, level = entry.partition(":")
    if not sep:
        return department, 1
    if not (level.isascii() and level.isdigit()) or int(level) < 1:
        raise ValueError(f"'{entry}': the level after ':' must be a whole number from 1")
    return department, int(level)


def admits(visible_to: Iterable[str] | None, levels: Mapping[str, int]) -> bool:
    """True when `levels` (department → the user's level) meets any entry; None: everyone."""
    if visible_to is None:
        return True
    for entry in visible_to:
        try:
            rule = parse(entry)
        except ValueError:
            continue  # refused by validation; never widens access
        if rule is None or levels.get(rule[0], 0) >= rule[1]:
            return True
    return False

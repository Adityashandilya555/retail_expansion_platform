"""Every way a case can take, in plain words (issue 751): what there is to prove, for the owner to
read before it is proved, and then the steps none of the ways comes to."""

from collections.abc import Callable, Iterator, Mapping
from typing import Any

from zm_schema.paths import PathDef, paths
from zm_schema.unreached import unreached

MOST = 80
"""Ways listed; a flow with more says how many."""
NONE = "No way comes to these:"


def ways(doc: Mapping[str, Any], flow: str | None = None) -> list[str]:
    """One line for each way (of one flow, or of all), then those no way comes to."""
    try:
        found = [p for p in paths(doc) if flow is None or p.flow == flow]
    except (AttributeError, KeyError, TypeError, ValueError):
        return []
    flows = doc.get("flows") if isinstance(doc.get("flows"), list) else []
    names = names_of(doc)
    out = list(dict.fromkeys(_words(p, names) for p in found))
    more = len(out) - MOST
    out = [*out[:MOST], *([f"and {more} more"] if more > 0 else [])]
    index = next((i for i, f in enumerate(flows) if _get(f, "key") == flow), None)
    lost = [
        one.message
        for one in unreached(doc)
        if index is None or one.at.startswith((f"flows[{index}].", "subflows."))
    ]
    return [*out, *([NONE, *lost] if lost else [])]


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else None


def names_of(doc: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Every step, stage and block by its id or key."""

    def walk(value: Any) -> Iterator[Mapping[str, Any]]:
        if isinstance(value, Mapping):
            yield value
            value = list(value.values())
        for part in value if isinstance(value, list) else []:
            yield from walk(part)

    out: dict[str, Mapping[str, Any]] = {}
    for part in walk([doc.get("flows"), doc.get("subflows")]):
        key = part.get("id") or part.get("key")
        if isinstance(key, str) and isinstance(part.get("name"), str):
            out.setdefault(key, part)
    return out


def _words(p: PathDef, names: Mapping[str, Mapping[str, Any]]) -> str:
    kind, *rest = p.id.split(":")

    def name(key: str) -> str:
        return f"'{_get(names.get(key), 'name') or key}'"

    def label(step: str, part: str, which: Any) -> str:
        items = _get(names.get(step), part) or []
        found = (
            items[int(which)]
            if part == "route" and which.isdigit() and int(which) < len(items)
            else next((x for x in items if _get(x, "id") == which), None)
        )
        return f"'{_get(found, 'label') or which}'"

    say: dict[str, Callable[[], str]] = {
        "flow": lambda: (
            "The normal way: each step is done, and approved where somebody approves it"
        ),
        "skip": lambda: (
            f"{name(rest[0])} is skipped"
            if rest[1] == "skipped"
            else f"{name(rest[0])} isn't skipped"
        ),
        "outcome": lambda: f"{name(rest[0])} is answered {label(rest[0], 'outcomes', rest[1])}",
        "route": lambda: f"After {name(rest[0])} the rule {label(rest[0], 'route', rest[1])} holds",
        "reject": lambda: f"The approval of {name(rest[0])} is rejected",
        "send_back": lambda: f"The approver of {name(rest[0])} sends it back to {name(rest[1])}",
        "approval": lambda: (
            f"Approval {int(rest[1]) + 1} of {name(rest[0])} "
            + ("is needed" if rest[2] == "above" else "isn't needed")
        ),
        "stage": lambda: f"Stage {name(rest[-2])} {'runs' if rest[-1] == 'runs' else 'is skipped'}",
    }
    try:
        return say[kind]()
    except (KeyError, IndexError, ValueError):
        return p.what[:1].upper() + p.what[1:]

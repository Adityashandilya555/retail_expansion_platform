"""Every way a case can take, in plain words (issue 751): what there is to prove, for the owner to
read before it is proved, and then the steps none of the ways comes to."""

import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from zm_schema.paths import PathDef, paths
from zm_schema.unreached import unreached

MOST = 80
"""Ways listed; a flow with more says how many."""
NONE = "No way comes to these:"

Doc = Mapping[str, Any]


def ways(doc: Doc, flow: str | None = None) -> list[str]:
    """One line for each way (of one flow, or of all, each then with its flow's name), then those no
    way comes to."""
    try:
        found = [p for p in paths(doc) if flow is None or p.flow == flow]
    except (AttributeError, KeyError, TypeError, ValueError):
        return []
    flows = _list(doc.get("flows"))
    many = flow is None and len(flows) > 1
    names = {key: names_of(doc, key) for key in {p.flow for p in found}}
    titles = {_get(f, "key"): _get(f, "name") or _get(f, "key") for f in flows}
    out = list(
        dict.fromkeys(
            (f"{titles.get(p.flow, p.flow)}: " if many else "") + _words(doc, p, names[p.flow])
            for p in found
        )
    )
    more = len(out) - MOST
    out = [*out[:MOST], *([f"and {more} more"] if more > 0 else [])]
    mine = tuple(
        at
        for i, f in enumerate(flows)
        if flow is None or _get(f, "key") == flow
        for at in (f"flows[{i}].", *(f"subflows.{use}." for use in _uses(f)))
    )
    lost = [one.message for one in unreached(doc) if one.at.startswith(mine)]
    return [*out, *([NONE, *lost] if lost else [])]


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else None


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _uses(flow: Any) -> list[str]:
    """The sub-flows a flow's cases go through."""
    return [u for s in _list(_get(flow, "stages")) if isinstance(u := _get(s, "use"), str)]


def names_of(doc: Doc, flow: str | None = None) -> dict[str, Doc]:
    """Every step, stage and block by its id or key: of one flow and the sub-flows it uses, since a
    stage's key is unique only within its flow, or of all."""

    def walk(value: Any) -> Iterator[Doc]:
        if isinstance(value, Mapping):
            yield value
            value = list(value.values())
        for part in _list(value):
            yield from walk(part)

    flows = [f for f in _list(doc.get("flows")) if flow is None or _get(f, "key") == flow]
    subs = doc.get("subflows")
    used = subs if flow is None else [_get(subs, use) for f in flows for use in _uses(f)]
    out: dict[str, Doc] = {}
    for part in walk([flows, used]):
        key = part.get("id") or part.get("key")
        if isinstance(key, str) and isinstance(part.get("name"), str):
            out.setdefault(key, part)
    return out


def _along(doc: Doc, where: str) -> Iterator[Doc]:
    """What the JSON path `where` goes through, the innermost first."""
    found, at = [], doc
    for name, index in re.findall(r"([^.\[\]]+)|\[(\d+)\]", where):
        try:
            at = at[name] if name else at[int(index)]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            break
        if isinstance(at, Mapping):
            found.append(at)
    return reversed(found)


def _words(doc: Doc, p: PathDef, names: Mapping[str, Doc]) -> str:
    kind, *rest = p.id.split(":")
    along = list(_along(doc, p.where))

    def this(key: str) -> Doc:
        """The part with this id or key: the one the path is in, before another of that name."""
        own = (x for x in along if key in (x.get("id"), x.get("key")))
        return next(own, None) or names.get(key) or {}

    def name(key: str) -> str:
        return f"'{this(key).get('name') or key}'"

    def button(step: str, key: str) -> str:
        found = next((o for o in _list(this(step).get("outcomes")) if _get(o, "id") == key), None)
        return f"{name(step)} is answered '{_get(found, 'label') or key}'"

    def route() -> str:
        step, *which = rest
        if which == ["otherwise"]:
            return f"After {name(step)} none of its rules holds"
        if which[-1] == "otherwise":
            return f"{button(step, which[0])}, and none of that answer's rules holds"
        n = int(which[0])
        one = _list(this(step).get("route"))[n]
        rule = f"the rule '{_get(one, 'label') or n + 1}' holds"
        if key := _get(one, "outcome"):
            return f"{button(step, key)}, and {rule}"
        return f"After {name(step)} {rule}"

    def decision() -> str:
        key, which = rest[-2:]
        if which == "otherwise":
            return f"At {name(key)} none of the rules holds"
        label = _get(_list(this(key).get("branches"))[int(which)], "label")
        return f"At {name(key)} the rule '{label or int(which) + 1}' holds"

    def lane() -> str:
        key, which = rest[-2:]
        first = next(iter(_list(_list(this(key).get("lanes"))[int(which)])), None)
        start = _get(first, "name") or _get(first, "id") or _get(first, "key")
        return f"Of the work side by side, the part that starts with '{start}' is done"

    def reject() -> str:
        to = {
            "reject_case": "the case is rejected",
            "close_case": "the case is closed",
            "end_stage": "the stage ends",
        }.get(rest[1]) or f"it goes back to {name(rest[1])}"
        return f"The approval of {name(rest[0])} is rejected: {to}"

    def trigger() -> str:
        _, who, source, step, *more = rest
        stage, _, own = who.partition("/")
        starts = name(own) if own else f"Stage {name(stage)}"
        done = button(step, more[0]) if len(more) == 2 else f"{name(step)} is done"
        if rest[-1] == "open":
            return f"{starts} starts once {done}, while stage {name(source)} goes on"
        waits = starts[0].lower() + starts[1:]
        return f"Stage {name(source)} ends before {done}, which {waits} waits for"

    say: dict[str, Callable[[], str]] = {
        "flow": lambda: (
            "The normal way: each step is done, and approved where somebody approves it"
        ),
        "skip": lambda: (
            f"{name(rest[0])} is skipped"
            if rest[1] == "skipped"
            else f"{name(rest[0])} isn't skipped"
        ),
        "outcome": lambda: button(rest[0], rest[1]),
        "route": route,
        "decision": decision,
        "lane": lane,
        "wait": lambda: f"The time of {name(rest[0])} runs out",
        "event": lambda: f"{name(rest[0])} gets what it waits for",
        "watch": lambda: f"{name(rest[0])} is noticed, and its step opens",
        "broadcast": lambda: f"{name(rest[1])} is sent while the case is in stage {name(rest[2])}",
        "withdraw": lambda: "The case is withdrawn",
        "connector": lambda: (
            f"{name(rest[0])} is done by the other system"
            if rest[1] == "done"
            else f"The other system refuses {name(rest[0])}"
        ),
        "trigger": trigger,
        "reject": reject,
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

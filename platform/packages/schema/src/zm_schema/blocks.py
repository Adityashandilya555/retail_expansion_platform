"""A stage's items as JSON (#215): tasks, and blocks that hold more items.

A `Parallel` `{key, lanes: [[item…]…]}` runs its lanes at once; a `Decision` `{key, name, mode,
branches: [{label, when, steps: [item…]}], otherwise: [item…]}` picks among them; a `ForEachBlock`
`{key, for_each, steps: [item…]}` runs its steps once per item of a list (issue 218). A schema ≤ 3
parallel group `{parallel: [task…]}` still reads here: stored releases keep their shape.
"""

from collections.abc import Iterable, Iterator, Mapping
from typing import Any


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def sequences(item: dict[str, Any]) -> list[list[Any]]:
    """The item sequences a block holds, in order: lanes, branches then otherwise, or a for-each's
    steps; none for a task."""
    if "parallel" in item:
        return [[t] for t in _list(item["parallel"])]
    if "lanes" in item:
        return [_list(lane) for lane in _list(item["lanes"])]
    if "branches" in item:
        steps = [_list(b.get("steps")) for b in _list(item["branches"]) if isinstance(b, dict)]
        return [*steps, _list(item.get("otherwise"))]
    if "for_each" in item:
        return [_list(item.get("steps"))]
    return []


def is_block(item: Any) -> bool:
    return isinstance(item, dict) and any(
        k in item for k in ("parallel", "lanes", "branches", "for_each")
    )


def steps_in(items: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Every step of `items`, in order, those inside blocks included: tasks, start-case steps
    (#223), rule steps (#228) and waits (issue 220)."""
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if is_block(item):
            for seq in sequences(item):
                yield from steps_in(seq)
        else:
            yield item


def tasks_in(items: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Every task of `items`, in order, those inside blocks included; not a start-case step
    (#223), a rule step (#228) or a wait (issue 220), which have no performer or form."""
    return (
        t for t in steps_in(items) if "start_case" not in t and "rule" not in t and "wait" not in t
    )


def blocks_in(items: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Every block of `items`, outer ones first."""
    for item in items or []:
        if is_block(item):
            yield item
            for seq in sequences(item):
                yield from blocks_in(seq)


def watch_steps(stage: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The steps a stage's watches add (issue 249); a null `add_step` is none."""
    then = [w.get("then") for w in _list(stage.get("watch")) if isinstance(w, dict)]
    return [s for t in then if isinstance(t, dict) and isinstance(s := t.get("add_step"), dict)]


def stage_steps(stage: Mapping[str, Any]) -> list[Any]:
    """A stage's items, then the steps its watches add (issue 249), then its cleanup steps
    (issue 247): what `tasks_in` and `steps_in` take to find every step of the stage."""
    return [*_list(stage.get("tasks")), *watch_steps(stage), *_list(stage.get("cleanup"))]


FOR_EACH_TYPES = ("multi_select", "checklist", "line_items")
"""The field types a for-each block runs over (issue 218)."""
YES = "yes"


def count_var(field: str) -> str:
    """The routing variable holding how many items `field` has: the for-each's cardinality."""
    return f"{field}_count"


def sum_var(field: str) -> str:
    """The routing variable holding the total of `field`'s rows, for a `{sum}` rule (#214)."""
    return f"{field}_sum"


def for_each_count(value: Any) -> int:
    """How many items a for-each runs over: a list's entries (options or rows), a checklist's
    ticked items; 0 for anything else."""
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict):
        return sum(1 for v in value.values() if v == YES)
    return 0


def for_each_items(field: Mapping[str, Any], value: Any) -> list[str]:
    """The items a for-each runs over, as labels, in the engine's instance order (`loopCounter`):
    a multi_select's options as picked, a checklist's ticked items in option order, a line_items
    field's rows. As many as `for_each_count`."""
    labels = {o["id"]: o["label"] for o in field.get("options") or []}
    if isinstance(value, dict):
        ticked = [k for k in labels if value.get(k) == YES]
        ticked += [k for k, v in value.items() if v == YES and k not in labels]
        return [labels.get(k, k) for k in ticked]
    if not isinstance(value, list):
        return []
    out = []
    for i, v in enumerate(value):
        if isinstance(v, dict):
            out.append(str(v.get("label") or f"Row {i + 1}"))
        else:
            out.append(labels.get(v, str(v)))
    return out

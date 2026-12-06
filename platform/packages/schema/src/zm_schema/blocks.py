"""A stage's items as JSON (#215): tasks, and blocks that hold more items.

A `Parallel` `{key, lanes: [[item…]…]}` runs its lanes at once; a `Decision` `{key, name, mode,
branches: [{label, when, steps: [item…]}], otherwise: [item…]}` picks among them. A schema ≤ 3
parallel group `{parallel: [task…]}` still reads here: stored releases keep their shape.
"""

from collections.abc import Iterable, Iterator
from typing import Any


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def sequences(item: dict[str, Any]) -> list[list[Any]]:
    """The item sequences a block holds, in order: lanes, or branches then otherwise; none for a
    task."""
    if "parallel" in item:
        return [[t] for t in _list(item["parallel"])]
    if "lanes" in item:
        return [_list(lane) for lane in _list(item["lanes"])]
    if "branches" in item:
        steps = [_list(b.get("steps")) for b in _list(item["branches"]) if isinstance(b, dict)]
        return [*steps, _list(item.get("otherwise"))]
    return []


def is_block(item: Any) -> bool:
    return isinstance(item, dict) and any(k in item for k in ("parallel", "lanes", "branches"))


def tasks_in(items: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Every task of `items`, in order, those inside blocks included."""
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if is_block(item):
            for seq in sequences(item):
                yield from tasks_in(seq)
        else:
            yield item


def blocks_in(items: Iterable[Any] | None) -> Iterator[dict[str, Any]]:
    """Every block of `items`, outer ones first."""
    for item in items or []:
        if is_block(item):
            yield item
            for seq in sequences(item):
                yield from blocks_in(seq)

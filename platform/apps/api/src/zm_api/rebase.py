"""Putting a patch made for one version of a workflow on another (a changed flow a client asks for,
made on the live release, on the owner's draft or on a newer release; an undo of a change made
before others, on the draft as it is now).

A JSON patch points into lists by position, so it only means the same thing on another document
when what it points through is the same there. `rebased` checks that for every operation: each list
on the way has the same members in the same order, and what is replaced or removed has the same
value. Edits elsewhere, the same flow included, don't matter."""

import copy
from typing import Any

import jsonpatch
from jsonpointer import JsonPointer

Doc = dict[str, Any]
Patch = list[dict[str, Any]]
_GONE = object()


class Moved(Exception):
    """The document changed where the patch points, at `path`."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


def _names(items: list[Any]) -> list[Any]:
    """What tells a list's members apart: their id or key, else all of each."""
    return [(isinstance(x, dict) and (x.get("id") or x.get("key"))) or x for x in items]


def _step(at: Any, part: str) -> Any:
    if isinstance(at, dict):
        return at.get(part, _GONE)
    if isinstance(at, list) and part.isdigit() and int(part) < len(at):
        return at[int(part)]
    return _GONE


def _seen(doc: Doc, path: str, adding: bool) -> list[Any]:
    """Everything an operation at `path` relies on."""
    *way, last = JsonPointer(path).parts or [""]
    found: list[Any] = []
    at: Any = doc
    for part in way:
        if isinstance(at, list):
            found.append(_names(at))
        at = _step(at, part)
    if not isinstance(at, list):
        return [*found, at is _GONE, _step(at, last)]
    if last == "-":  # to the end, whatever else was added there
        return found
    return [*found, _names(at), None if adding else _step(at, last)]


def rebased(patch: Patch, base: Doc, onto: Doc) -> Doc:
    """`onto` with `patch`, made for `base`, applied; Moved when `onto` differs where it points.
    Neither document is changed."""
    ours, theirs = copy.deepcopy(base), copy.deepcopy(onto)
    for op in patch:
        for path in (op.get("from"), op["path"]):
            adding = path == op["path"] and op["op"] in ("add", "move", "copy")
            if path is not None and _seen(ours, path, adding) != _seen(theirs, path, adding):
                raise Moved(path)
        # each its own copy of the operation: the value it adds would be shared, and changed twice
        ours = jsonpatch.apply_patch(ours, [copy.deepcopy(op)], in_place=True)
        theirs = jsonpatch.apply_patch(theirs, [copy.deepcopy(op)], in_place=True)
    return theirs


Place = tuple[str, ...]


def _by_name(*lists: list[Any]) -> list[dict[str, Any]] | None:
    """Each list's members by their id or key; None when a member has none, or two share one."""
    found = []
    for items in lists:
        names = [isinstance(x, dict) and (x.get("id") or x.get("key")) for x in items]
        if not all(isinstance(n, str) and n for n in names) or len(set(names)) < len(names):
            return None
        found.append(dict(zip(names, items, strict=True)))
    return found


def changed(before: Any, after: Any, at: Place = ()) -> set[Place]:
    """The parts that differ, a list's members by their id or key: a step is the same part
    wherever it stands."""
    if before == after:
        return set()
    if isinstance(before, dict) and isinstance(after, dict):
        pairs = [before, after]
    elif (
        not (isinstance(before, list) and isinstance(after, list))
        or (pairs := _by_name(before, after)) is None
    ):
        return {at}
    one, two = pairs
    found = {
        p
        for k in one.keys() | two.keys()
        for p in changed(one.get(k, _GONE), two.get(k, _GONE), (*at, k))
    }
    if isinstance(before, list):
        was, now = [k for k in one if k in two], [k for k in two if k in one]
        if was != now:
            found.add((*at, "the order"))
            place = {k: i for i, k in enumerate(now)}
            # each that now stands on the other side of some other member
            found |= {
                (*at, k, "its place")
                for i, k in enumerate(was)
                if any((i < j) != (place[k] < place[x]) for j, x in enumerate(was) if j != i)
            }
    return found


def without(base: Any, earlier: Any, now: Any, at: Place = ()) -> Any:
    """`now` with the change from `earlier` to `base` taken back and everything else it holds
    kept; Moved where `now` no longer has what that change left. No document is changed, and the
    result may share parts with them."""
    if base == earlier:
        return now
    if base == now:
        return earlier
    where = "/" + "/".join(at)
    if isinstance(base, dict) and isinstance(earlier, dict) and isinstance(now, dict):
        return _merged(base, earlier, now, list(now) + [k for k in earlier if k not in now], at)
    if not (isinstance(base, list) and isinstance(earlier, list) and isinstance(now, list)):
        raise Moved(where)
    named = _by_name(base, earlier, now)
    if named is None:
        raise Moved(where)
    had, was, has = named
    order, target = list(has), list(was)
    if [k for k in had if k in was] != [k for k in target if k in had]:  # it moved members
        if [k for k in had if k in has] != [k for k in has if k in had]:
            raise Moved(where)
        order, since = [k for k in target if k in has or k not in had], list(has)
    else:
        since = target
    for i, k in enumerate(since):  # each member not placed yet goes after the one before it
        if k not in order:
            before = next((x for x in reversed(since[:i]) if x in order), None)
            order.insert(0 if before is None else order.index(before) + 1, k)
    return list(_merged(had, was, has, order, at).values())


def _merged(base: Doc, earlier: Doc, now: Doc, order: list[str], at: Place) -> Doc:
    found = {
        k: without(base.get(k, _GONE), earlier.get(k, _GONE), now.get(k, _GONE), (*at, k))
        for k in order
    }
    return {k: v for k, v in found.items() if v is not _GONE}

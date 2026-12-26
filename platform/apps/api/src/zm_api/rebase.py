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

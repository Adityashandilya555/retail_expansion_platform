"""The paths a draft's cases can take (#354), each one a sandbox run can prove.

`paths(doc)` enumerates them, each with a skeleton script for `simulate_case`; `taken(doc, run)`
says which of them one run took, from what the sandbox engine reports (the activities the case
passed, each step's outcome, the case's status). Ids:

- `flow:<flow>:normal`: a case that completes;
- `decision:<key>:<n>` (or `:otherwise`): a decision's branch;
- `lane:<key>:<n>`: a parallel block's lane;
- `wait:<id>`: a wait step;
- `connector:<id>:done`, and `connector:<id>:refused` only for a step with `on_error` (the
  sandbox refuses `refused` otherwise);
- `reject:<task>:<on_reject>`: an approval rejected (`close_case`, `end_stage` or the task the
  case goes back to);
- `approval:<task>:<n>:above|below`: a conditional approval step (`when`) needed, or not.

The engine names activities as the compiler does: a step by its id, an approval step by
`approvals.step_ids`, its `when` gateway `<step>_when`. Reads the document defensively, as
coverage does."""

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from zm_schema.approvals import step_ids
from zm_schema.errors import join
from zm_schema.versioning import SchemaVersionError, upgrade

Doc = Mapping[str, Any]


@dataclass(frozen=True)
class Run:
    """What one simulated case did."""

    flow: str
    activities: Collection[str]
    """Every activity id the case passed (tasks, gateways, steps, events)."""
    outcomes: Collection[tuple[str, str | None]] = ()
    """Each step completed, as (task or step id, outcome); a connector's: None = it worked."""
    case_status: str | None = None


@dataclass(frozen=True)
class PathDef:
    id: str
    flow: str
    where: str
    """The JSON path of what the path is about."""
    hint: str
    """What the skeleton script still needs."""
    script: dict[str, Any]
    test: Callable[[Run], bool] = field(repr=False, compare=False)

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "flow": self.flow, "hint": self.hint, "script": self.script}


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _dict(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _step(
    task: str | None = None, outcome: str | None = None, *, auto: bool = False,
    advance: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    """A script step with every key, as the tool's schema asks."""
    return {"task": task, "values": {}, "outcome": outcome, "auto": auto, "advance": advance}


def _ids(items: Any) -> set[str]:
    """Every step id and block key inside `items`, nested blocks included."""
    out: set[str] = set()
    for it in _list(items):
        it = _dict(it)
        for k in ("id", "key"):
            if (v := _str(it.get(k))) is not None:
                out.add(v)
        for lane in _list(it.get("lanes")):
            out |= _ids(lane)
        for b in _list(it.get("branches")):
            out |= _ids(_dict(b).get("steps"))
        out |= _ids(it.get("otherwise")) | _ids(it.get("steps"))
    return out


def _start(doc: Doc, flow: Mapping[str, Any]) -> dict[str, Any]:
    """The start form's fields, each to fill in (null)."""
    form = _dict(_dict(doc.get("forms")).get(_dict(flow.get("start")).get("form")))
    ids = [
        _str(_dict(c).get("field"))
        for s in _list(form.get("sections"))
        for r in _list(_dict(s).get("rows"))
        for c in _list(r)
    ]
    return dict.fromkeys(i for i in ids if i is not None)


def _stages(doc: Doc, flow: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each stage of the flow with its JSON path; a sub-flow use's stages under `subflows`."""
    fi = flow.get("_index", 0)
    for si, entry in enumerate(_list(flow.get("stages"))):
        entry = _dict(entry)
        if "use" not in entry:
            yield join("flows", fi, "stages", si), entry
            continue
        use = _str(entry.get("use"))
        sub = _dict(_dict(doc.get("subflows")).get(use)) if use else {}
        for ssi, st in enumerate(_list(sub.get("stages"))):
            yield join(f"subflows.{use}.stages", ssi), _dict(st)


def paths(doc: Doc) -> list[PathDef]:
    """Every path of every flow, once each (a sub-flow's are its first flow's), in flow order."""
    seen: dict[str, PathDef] = {}
    for fi, flow in enumerate(_list(doc.get("flows"))):
        flow = _dict(flow)
        key = _str(flow.get("key"))
        if key is None:
            continue
        start = _start(doc, flow)

        def script(*steps: dict[str, Any], start: dict[str, Any] = start) -> dict[str, Any]:
            return {"start": dict(start), "initiator_groups": [], "steps": list(steps)}

        auto = script(_step(auto=True))
        found = [
            PathDef(
                f"flow:{key}:normal",
                key,
                join("flows", fi),
                "Fill in the start values: `auto` takes each step's first outcome and approves.",
                auto,
                lambda r, key=key: r.flow == key and r.case_status == "completed",
            )
        ]
        for where, stage in _stages(doc, {**flow, "_index": fi}):
            found += _items(key, f"{where}.tasks", stage.get("tasks"), auto, script)
        for p in found:
            seen.setdefault(p.id, p)
    return list(seen.values())


def _items(
    flow: str,
    where: str,
    items: Any,
    auto: dict[str, Any],
    script: Callable[..., dict[str, Any]],
) -> list[PathDef]:
    out: list[PathDef] = []
    for i, it in enumerate(_list(items)):
        it = _dict(it)
        at = join(where, i) if where else str(i)
        key = _str(it.get("key"))
        sid = _str(it.get("id"))
        if "branches" in it and key:  # a decision
            for bi, branch in enumerate(_list(it.get("branches"))):
                branch = _dict(branch)
                inside = _ids(branch.get("steps"))
                label = _str(branch.get("label")) or str(bi)
                out.append(
                    PathDef(
                        f"decision:{key}:{bi}",
                        flow,
                        join(at, "branches", bi),
                        f"Set the values so that branch '{label}' holds: {branch.get('when')}.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(flow, join(at, "branches", bi, "steps"), branch.get("steps"),
                              auto, script)  # fmt: skip
            if _list(it.get("otherwise")):
                inside = _ids(it.get("otherwise"))
                out.append(
                    PathDef(
                        f"decision:{key}:otherwise",
                        flow,
                        join(at, "otherwise"),
                        "Set the values so that no branch holds.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(flow, join(at, "otherwise"), it.get("otherwise"), auto, script)
        elif "lanes" in it and key:  # a parallel block
            for li, lane in enumerate(_list(it.get("lanes"))):
                inside = _ids(lane)
                out.append(
                    PathDef(
                        f"lane:{key}:{li}",
                        flow,
                        join(at, "lanes", li),
                        "Run the case through the block.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(flow, join(at, "lanes", li), lane, auto, script)
        elif "for_each" in it:
            out += _items(flow, join(at, "steps"), it.get("steps"), auto, script)
        elif "wait" in it and sid:
            after = _str(_dict(it.get("wait")).get("after")) or "P30D"
            out.append(
                PathDef(
                    f"wait:{sid}",
                    flow,
                    at,
                    "Let time pass past the wait (`advance`); an event's wait needs its timeout.",
                    script(_step(auto=True), _step(advance=after), _step(auto=True)),
                    # a wait with a timeout runs as `<id>__event` or `<id>__timeout` (an event
                    # gateway, or a sub-process for `remind`), never as the bare id (#372 review)
                    lambda r, sid=sid: bool(
                        {sid, f"{sid}__event", f"{sid}__timeout"} & set(r.activities)
                    ),
                )
            )
        elif "integration" in it and sid:
            out.append(
                PathDef(
                    f"connector:{sid}:done",
                    flow,
                    at,
                    "`auto` answers the connector's step as done.",
                    auto,
                    lambda r, sid=sid: (sid, None) in set(r.outcomes),
                )
            )
            if _dict(it.get("integration")).get("on_error"):
                out.append(
                    PathDef(
                        f"connector:{sid}:refused",
                        flow,
                        join(at, "integration.on_error"),
                        f"Complete the steps before '{sid}' one by one, then answer it `refused`.",
                        script(_step(sid, "refused")),
                        lambda r, sid=sid: (sid, "refused") in set(r.outcomes),
                    )
                )
        elif sid and "performer" in it:  # a task
            out += _approval(flow, at, sid, _dict(it.get("approval")), auto, script)
    return out


def _approval(
    flow: str,
    at: str,
    task: str,
    approval: Mapping[str, Any],
    auto: dict[str, Any],
    script: Callable[..., dict[str, Any]],
) -> list[PathDef]:
    chain = [_dict(link) for link in _list(approval.get("chain"))]
    if not chain:
        return []
    try:
        ids = step_ids(task, chain)
    except (KeyError, TypeError, ValueError, AttributeError):
        return []
    out: list[PathDef] = []
    if approval.get("allow_reject", True) is not False:
        on = approval.get("on_reject", "close_case")
        to = _str(on) or _str(_dict(on).get("to")) or "close_case"
        mine = {task, *ids}
        out.append(
            PathDef(
                f"reject:{task}:{to}",
                flow,
                join(at, "approval"),
                f"Complete the steps before '{ids[0]}' one by one, then reject it.",
                script(_step(ids[0], "reject")),
                lambda r, mine=mine: any(t in mine and o == "reject" for t, o in r.outcomes),
            )
        )
    for n, (aid, link) in enumerate(zip(ids, chain, strict=True)):
        if link.get("when") is None:
            continue
        gate = f"{aid}_when"
        for side, holds in (("above", True), ("below", False)):
            out.append(
                PathDef(
                    f"approval:{task}:{n}:{side}",
                    flow,
                    join(at, "approval.chain", n, "when"),
                    f"Set the values so that the step's `when` {'holds' if holds else 'fails'}:"
                    f" {link.get('when')}.",
                    auto,
                    (lambda r, aid=aid: aid in r.activities)
                    if holds
                    else (
                        lambda r, aid=aid, gate=gate: (
                            gate in r.activities and aid not in r.activities
                        )
                    ),  # fmt: skip
                )
            )
    return out


def taken(doc: Doc, run: Run) -> list[str]:
    """The path ids `run` proves, read on the draft as it upgrades: `next_steps` and Publish list
    the paths of the upgraded draft, so an older one (a v3 `parallel` group, now `lanes`) gets the
    same ids (#372 review)."""
    try:
        doc = upgrade(dict(doc))
    except (SchemaVersionError, ValueError, TypeError):
        pass  # read as it is, as coverage does
    return [p.id for p in paths(doc) if p.test(run)]

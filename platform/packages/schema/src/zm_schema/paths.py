"""The paths a draft's cases can take (#354), each one a sandbox run can prove.

`paths(doc)` enumerates them, each with a skeleton script for `simulate_case`; `taken(doc, run)`
says which of them one run took, from what the sandbox engine reports (the activities the case
passed, each step's outcome, the case's status). Ids:

- `flow:<flow>:normal`: a case that completes;
- `decision:<scope>:<key>:<n>` (or `:otherwise`): a decision's branch;
- `lane:<scope>:<key>:<n>`: a parallel block's lane. A block's key is unique only within its
  stage, so `<scope>` names the stage: `<flow>:<stage>`, or `subflows.<key>:<stage>` for a
  sub-flow's stage (listed once, however many flows use it; no flow key has a dot);
- `wait:<id>`: a wait step's timer fired (a date or duration wait, or an event wait's timeout);
- `event:<id>`: an event wait step received its event (#391);
- `watch:<key>`: a watch fired, a stage's or a flow's (#391);
- `broadcast:<flow>:<key>:<stage>`: a broadcast opened its step in that stage (#391); stage and
  broadcast keys are unique only within a flow;
- `withdraw:<flow>`: a case of a flow with `controls.withdraw` was withdrawn (#405). Hold has no
  path: it compiles to nothing, so running it proves nothing about the draft;
- `outcome:<task>:<outcome>`: a button that sends the case somewhere other than the next step
  (issue 490);
- `route:<task>:<n>` (or `:otherwise`): a data route of a task; with buttons, one of the button it
  follows, and `route:<task>:<outcome>:otherwise` when none of that button's holds (issue 496);
- `skip:<task>:skipped|done`: a step's skip rule held, or didn't;
- `stage:<scope>:<stage>:runs|skipped`: a stage's `run_if` held, or didn't (`<scope>`: the flow, or
  `subflows.<key>`);
- `send_back:<task>:<to>`: an approver sent the case back to that step;
- `trigger:<flow>:<stage>:<from>:<step>[:<outcome>]:open|not_met`: a stage that waits for a step of
  another (#409) started while that one was still open, or because it ended without the step going
  its normal way on;
- `connector:<id>:done`, and `connector:<id>:refused` only for a step with `on_error` (the
  sandbox refuses `refused` otherwise);
- `reject:<task>:<on_reject>`: an approval rejected (`reject_case`, `close_case`, `end_stage` or
  the task the case goes back to);
- `approval:<task>:<n>:above|below`: a conditional approval step (`when`) needed, or not;
- `rule:<table>:<n>`: row n (from 1) of a rule table a rule step uses (#389), proved only by a
  `test_rule_table` record, never by a case's run. Its script is that tool's arguments.

A way no case can take isn't listed (`zm_schema.reach`): a draft could never be finished.

The engine names activities as the compiler does: a step by its id, an approval step by
`approvals.step_ids`, its `when` gateway `<step>_when`. Reads the document defensively, as
coverage does."""

import itertools
import math
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from zm_schema.approvals import step_ids
from zm_schema.blocks import ask_id
from zm_schema.conditions import ISO_DATE
from zm_schema.errors import join
from zm_schema.models import FieldDef, Org, PersonIs, RuleTable, Stage, WorkflowV1, after_places
from zm_schema.reach import dead, trigger_id
from zm_schema.rules import INITIATOR, fits, places, table_problems
from zm_schema.semantics import stage_fills, watch_start, watched_fields
from zm_schema.versioning import SchemaVersionError, upgrade

Doc = Mapping[str, Any]

WITHDRAW_START = "withdraw_start"
"""The start of a flow's withdraw event subprocess, as the compiler names it (issue 220)."""


@dataclass(frozen=True)
class Run:
    """What one simulated case did."""

    flow: str
    activities: Collection[str]
    """Every activity id the case passed (tasks, gateways, steps, events)."""
    outcomes: Collection[tuple[str, str | None]] = ()
    """Each step completed, as (task or step id, outcome); a connector's: None = it worked."""
    case_status: str | None = None
    ended: Collection[str] = ()
    """Wait events that ended, not cancelled: a timer that fired, a message received (#391)."""
    broadcasts: Collection[str] = ()
    """Each broadcast's step opened, as `<key>:<stage>` (#391)."""
    ways: Collection[str] = ()
    """The ways taken out of a skip rule's, a route's or a `run_if`'s gateway, as
    `<gateway>:<n>`, n from 0 as the compiler writes them (issue 490)."""
    triggers: Collection[str] = ()
    """How each step trigger started its stage: the path's id without `trigger:<flow>:`."""
    asking: Collection[str] = ()
    """The steps still open that ask for an empty field before a rule is read (issue 492)."""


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
    tool: str = "simulate_case"
    """The agent tool that runs `script` and records the proof."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "flow": self.flow,
            "tool": self.tool,
            "hint": self.hint,
            "script": self.script,
        }

    @property
    def what(self) -> str:
        """The path in words, for a gap or a Publish warning."""
        if self.id.startswith("rule:"):
            _, table, row = self.id.rsplit(":", 2)
            return f"row {row} of rule table '{table}'"
        return f"path {self.id}"


def _list(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def _dict(v: Any) -> Mapping[str, Any]:
    return v if isinstance(v, Mapping) else {}


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _step(
    task: str | None = None, outcome: str | None = None, *, auto: bool = False,
    advance: str | None = None, event: str | None = None, values: dict[str, Any] | None = None,
    broadcast: str | None = None, stage: str | None = None, control: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    """A script step with every key, as the tool's schema asks."""
    return {
        "task": task, "values": dict(values or {}), "outcome": outcome, "auto": auto,
        "advance": advance, "event": event, "broadcast": broadcast, "stage": stage,
        "control": control, "by": None,
    }  # fmt: skip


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


def _stages(doc: Doc, flow: Mapping[str, Any]) -> Iterator[tuple[str, str, Mapping[str, Any]]]:
    """Each stage of the flow with its JSON path and the scope of its blocks' paths
    (`<flow>:<stage>`); a sub-flow use's stages under `subflows`, scoped
    `subflows.<key>:<stage>`."""
    fi = flow.get("_index", 0)
    for si, entry in enumerate(_list(flow.get("stages"))):
        entry = _dict(entry)
        if "use" not in entry:
            yield join("flows", fi, "stages", si), f"{flow.get('key')}:{_key(entry, si)}", entry
            continue
        use = _str(entry.get("use"))
        sub = _dict(_dict(doc.get("subflows")).get(use)) if use else {}
        for ssi, st in enumerate(_list(sub.get("stages"))):
            st = _dict(st)
            yield join(f"subflows.{use}.stages", ssi), f"subflows.{use}:{_key(st, ssi)}", st


def _key(stage: Mapping[str, Any], index: int) -> str:
    return _str(stage.get("key")) or str(index)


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
        tables: list[str] = []
        events = _event_fields(doc)
        for where, scope, stage in _stages(doc, {**flow, "_index": fi}):
            found += _run_if(key, scope, where, stage, auto, _users(doc, scope, key))
            found += _items(key, scope, f"{where}.tasks", stage.get("tasks"), auto, script, events)
            tables += _rules_used(stage.get("tasks"))
            for wi, w in enumerate(_list(stage.get("watch"))):
                found += _watch(key, join(where, "watch", wi), _dict(w), script)
                step = _dict(_dict(w).get("then")).get("add_step")
                at = join(where, "watch", wi, "then.add_step")
                found += _task(key, at, _dict(step), auto, script)
            for ci, step in enumerate(_list(stage.get("cleanup"))):
                found += _task(key, join(where, "cleanup", ci), _dict(step), auto, script)
        found += _triggers(key, join("flows", fi), flow, auto)
        fired = _flow_watches(doc, key) if _list(flow.get("watch")) else set()
        for wi, w in enumerate(_list(flow.get("watch"))):
            if wi in fired:
                found += _watch(key, join("flows", fi, "watch", wi), _dict(w), script)
        if _dict(flow.get("controls")).get("withdraw") is not None:
            found.append(
                PathDef(
                    f"withdraw:{key}",
                    key,
                    join("flows", fi, "controls.withdraw"),
                    "Fill in the start values, withdraw the case at its first open step, then"
                    " `auto` runs its cleanup.",
                    script(_step(control="withdraw"), _step(auto=True)),
                    lambda r, key=key: r.flow == key and WITHDRAW_START in r.activities,
                )
            )
        for bi, b in enumerate(_list(flow.get("broadcasts"))):
            found += _broadcast(key, join("flows", fi, "broadcasts", bi), _dict(b), script)
        for table in dict.fromkeys(tables):
            found += _rule_rows(doc, key, table)
        for p in found:
            seen.setdefault(p.id, p)
    gone = dead(doc)
    return [p for p in seen.values() if p not in gone]


def _users(doc: Doc, scope: str, flow: str) -> set[str]:
    """The flows whose cases run a stage of `scope`: its own, or each one using the sub-flow."""
    if not scope.startswith("subflows."):
        return {flow}
    sub = scope.removeprefix("subflows.").rsplit(":", 1)[0]
    return {
        k
        for f in map(_dict, _list(doc.get("flows")))
        if (k := _str(f.get("key"))) is not None
        and any(_dict(s).get("use") == sub for s in _list(f.get("stages")))
    }


def _run_if(
    flow: str,
    scope: str,
    at: str,
    stage: Mapping[str, Any],
    auto: dict[str, Any],
    users: Collection[str],
) -> list[PathDef]:
    """Issue 490: a conditional stage run, and skipped."""
    key, when = _str(stage.get("key")), stage.get("run_if")
    if key is None or when is None:
        return []
    return [
        PathDef(
            f"stage:{scope}:{end}",
            flow,
            join(at, "run_if"),
            f"Set the values so that stage '{key}' {says}: {when}.",
            auto,
            lambda r, way=f"run_{key}:{n}": r.flow in users and way in set(r.ways),
        )
        for n, (end, says) in enumerate((("runs", "runs"), ("skipped", "is skipped")))
    ]


def _waiting(items: Any, at: str) -> Iterator[tuple[Mapping[str, Any], str]]:
    """The tasks with a trigger of their own (issue 548) in `items`, blocks included, with their
    paths."""
    for i, it in enumerate(map(_dict, _list(items))):
        if it.get("after") and _str(it.get("id")):
            yield it, join(at, i)
        for li, lane in enumerate(_list(it.get("lanes"))):
            yield from _waiting(lane, join(at, i, "lanes", li))
        for bi, branch in enumerate(_list(it.get("branches"))):
            yield from _waiting(_dict(branch).get("steps"), join(at, i, "branches", bi, "steps"))
        yield from _waiting(it.get("otherwise"), join(at, i, "otherwise"))


def _triggers(flow: str, at: str, doc: Mapping[str, Any], auto: dict[str, Any]) -> list[PathDef]:
    """Issue 490: each step a stage waits for (#409), both ways the wait can end; those a step
    waits for in another stage too (issue 548). A step of its own stage has its own ways."""
    out: list[PathDef] = []
    waits: list[tuple[str, str, str, str, Mapping[str, Any]]] = []
    for si, stage in enumerate(map(_dict, _list(doc.get("stages")))):
        if (key := _str(stage.get("key"))) is None:
            continue
        sp = join(at, "stages", si)
        waits.append((key, key, f"stage '{key}'", sp, stage))
        waits += [
            (key, f"{key}/{t['id']}", f"step '{t['id']}'", tp, t)
            for t, tp in _waiting(stage.get("tasks"), join(sp, "tasks"))
        ]
    for own, key, who, where, entry in waits:
        for ai, ref in after_places(_list(entry.get("after"))):
            ref = _dict(ref)
            source, step = _str(ref.get("stage")), _str(ref.get("step"))
            if source is None or step is None or (key != own and source == own):
                continue
            outcome = _str(ref.get("outcome"))
            tid = trigger_id(flow, key, source, step, outcome)
            chosen = f" ({outcome})" if outcome else ""
            enough = ", with enough of the others done," if len(ai) > 1 else ""  # issue 547
            for end, hint in (
                ("open", f"Do '{step}'{chosen}, approvals included, while another step of stage"
                 f" '{source}' is still open:{enough} {who} starts."),
                ("not_met", f"End stage '{source}' (or skip it) without '{step}'{chosen} going"
                 " its normal way on: skip it, reject it or take another way."),
            ):  # fmt: skip
                pid = f"{tid}:{end}"
                out.append(
                    PathDef(
                        pid,
                        flow,
                        join(where, "after", *ai),
                        hint,
                        auto,
                        lambda r, pid=pid: (
                            r.flow == flow and pid.split(":", 2)[2] in set(r.triggers)
                        ),
                    )
                )
    return out


def _task(
    flow: str,
    at: str,
    t: Mapping[str, Any],
    auto: dict[str, Any],
    script: Callable[..., dict[str, Any]],
) -> list[PathDef]:
    """A task's ways: its skip rule, buttons, routes and approvals."""
    sid = _str(t.get("id"))
    if sid is None:
        return []
    out: list[PathDef] = []

    def way(
        pid: str, where: str, hint: str, gateway: str, n: int, run: dict[str, Any] = auto
    ) -> None:
        took = f"{gateway}:{n}"
        out.append(PathDef(pid, flow, where, hint, run, lambda r: took in set(r.ways)))

    if (rule := t.get("skip_if")) is not None:
        at_ = join(at, "skip_if")
        way(f"skip:{sid}:skipped", at_, f"Set the values so that '{sid}' is skipped: {rule}.",
            f"{sid}_skip", 1)  # fmt: skip
        way(f"skip:{sid}:done", at_, f"Set the values so that '{sid}' isn't skipped: {rule}.",
            f"{sid}_skip", 0)  # fmt: skip
    outcomes = [_dict(o) for o in _list(t.get("outcomes"))]
    routes = [_dict(r) for r in _list(t.get("route"))]
    n = 0  # the gateway's ways, in the compiler's order: each button's routes, then the button
    for oi, o in enumerate(outcomes):
        oid, to = _str(o.get("id")), _str(o.get("to"))
        mine = [(ri, r) for ri, r in enumerate(routes) if oid and r.get("outcome") == oid]
        press = f"Complete the steps before '{sid}' one by one, then choose `{oid}`"
        for ri, route in mine:
            way(f"route:{sid}:{ri}", join(at, "route", ri),
                f"{press} with values that send the case to '{route.get('to')}':"
                f" {route.get('when')}.", f"{sid}_gw", n, script(_step(sid, oid)))  # fmt: skip
            n += 1
        n += 1
        if mine:  # pressing it is no proof of where it leads: a route may take the case
            way(f"route:{sid}:{oid}:otherwise", join(at, "outcomes", oi),
                f"{press} with values none of its routes takes.",
                f"{sid}_gw", n - 1, script(_step(sid, oid)))  # fmt: skip
            continue
        if oid is None or to is None:
            continue
        out.append(
            PathDef(
                f"outcome:{sid}:{oid}",
                flow,
                join(at, "outcomes", oi),
                f"{press} (goes to {to}).",
                script(_step(sid, oid)),
                lambda r, oid=oid: (sid, oid) in set(r.outcomes),
            )
        )
    if outcomes:
        routes = []
    for ri, route in enumerate(routes):
        way(f"route:{sid}:{ri}", join(at, "route", ri),
            f"Complete '{sid}' with values that send the case to '{route.get('to')}':"
            f" {route.get('when')}.", f"{sid}_gw", ri)  # fmt: skip
    if routes:
        way(f"route:{sid}:otherwise", join(at, "route"),
            f"Complete '{sid}' with values no route takes.", f"{sid}_gw", len(routes))  # fmt: skip
    return out + _approval(flow, at, sid, _dict(t.get("approval")), auto, script)


def _event_fields(doc: Doc) -> dict[str, dict[str, Any]]:
    """Each event's fields (its `sets`), to fill in (null)."""
    return {
        k: dict.fromkeys(f for s in _list(e.get("sets")) if (f := _str(_dict(s).get("field"))))
        for e in map(_dict, _list(doc.get("events")))
        if (k := _str(e.get("key"))) is not None
    }


def _flow_watches(doc: Doc, key: str) -> set[int]:
    """The indexes of flow `key`'s watches some of its stages can fire, as the compiler places
    them (a stage that fills a field the watch reads); none when the draft doesn't validate."""
    try:
        typed = WorkflowV1.model_validate(doc, context={"draft": True})
    except (ValueError, TypeError):
        return set()
    flow = next((f for f in typed.flows if f.key == key), None)
    if flow is None:
        return set()
    fills: set[str] = set()
    for st in flow.stages:
        if isinstance(st, Stage):
            fills |= stage_fills(typed, st)
    return {i for i, w in enumerate(flow.watch) if watched_fields(w) & fills}


def _watch(
    flow: str, at: str, w: Mapping[str, Any], script: Callable[..., dict[str, Any]]
) -> list[PathDef]:
    key = _str(w.get("key"))
    if key is None:
        return []
    start = watch_start(key)
    return [
        PathDef(
            f"watch:{key}",
            flow,
            at,
            f"Submit a value that makes `when` hold in a stage that fills it: {w.get('when')}.",
            script(_step(auto=True)),
            lambda r, flow=flow, start=start: r.flow == flow and start in r.activities,
        )
    ]


def _broadcast(
    flow: str, at: str, b: Mapping[str, Any], script: Callable[..., dict[str, Any]]
) -> list[PathDef]:
    key = _str(b.get("key"))
    if key is None:
        return []
    out: list[PathDef] = []
    for stage in (s for s in _list(b.get("stages")) if isinstance(s, str)):
        out.append(
            PathDef(
                f"broadcast:{flow}:{key}:{stage}",
                flow,
                at,
                f"Complete the steps before stage '{stage}' one by one, so the case is in it,"
                " then send the broadcast.",
                script(_step(broadcast=key, stage=stage), _step(auto=True)),
                lambda r, key=key, stage=stage: (
                    r.flow == flow and f"{key}:{stage}" in set(r.broadcasts)
                ),
            )
        )
    return out


def _rules_used(items: Any) -> list[str]:
    """The rule tables the rule steps inside `items` look up, nested blocks included."""
    out: list[str] = []
    for it in _list(items):
        it = _dict(it)
        if (rule := _str(it.get("rule"))) is not None and "performer" not in it:
            out.append(rule)
        for lane in _list(it.get("lanes")):
            out += _rules_used(lane)
        for b in _list(it.get("branches")):
            out += _rules_used(_dict(b).get("steps"))
        out += _rules_used(it.get("otherwise")) + _rules_used(it.get("steps"))
    return out


# --- #389: a rule table's rows -------------------------------------------------------------------

COMBINATIONS = 500
"""At most this many sets of values are tried for a row of a `first` table."""


def _rule_rows(doc: Doc, flow: str, key: str) -> list[PathDef]:
    """A path per row of table `key` (one a rule step of `flow` uses), each with the values of a
    `test_rule_table` call that matches it; none for a row an earlier one hides (a warning of the
    table's own)."""
    table = _dict(_dict(doc.get("rules")).get(key))
    inputs = [i for i in _list(table.get("inputs")) if isinstance(i, str)]
    fields = _dict(doc.get("fields"))
    types = [
        "user" if i == INITIATOR else _str(_dict(fields.get(i)).get("type")) or "" for i in inputs
    ]
    people = _people(doc)
    options = [
        people if t == "user" else _options(fields.get(i))
        for i, t in zip(inputs, types, strict=True)
    ]
    rows = [[_dict(c) for c in _list(_dict(r).get("when"))] for r in _list(table.get("rows"))]
    first = table.get("hit", "first") == "first"
    hidden = _hidden(doc, key)
    out: list[PathDef] = []
    for n, row in enumerate(rows):
        if n in hidden or len(row) != len(inputs):
            continue
        earlier = rows[:n] if first else []
        values, clear = _row_values(rows, n, earlier, types, options)
        hint = f"test_rule_table with values that match row {n + 1}"
        if not clear:
            hint += f": rows before {n + 1} match these values, choose values only row {n + 1} does"
        if any(o is None and t == "select" for o, t in zip(options, types, strict=True)):
            hint += " (a select whose options come from a list is left null: pick one)"
        out.append(
            PathDef(
                f"rule:{key}:{n + 1}",
                flow,
                join(f"rules.{key}.rows", n),
                hint,
                {"key": key, "values": dict(zip(inputs, values, strict=True))},
                lambda r: False,  # a case's run never proves a row: a test_rule_table record does
                "test_rule_table",
            )
        )
    return out


def _org(doc: Doc) -> Org | None:
    """The draft's org; None when it isn't valid yet."""
    try:
        return Org.model_validate(doc.get("org"))
    except ValueError:
        return None


def _people(doc: Doc) -> list[dict[str, Any]]:
    """Every place a person can have in the org, as `test_rule_table` takes one (issue 498)."""
    if (org := _org(doc)) is None:
        return []
    return [{"department": d, "level": n} | ({"region": r} if r else {}) for d, n, r in places(org)]


def _options(f: Any) -> list[str] | None:
    """A select's option ids; None when they come from a data list (`options_from`)."""
    f = _dict(f)
    if f.get("options_from") is not None:
        return None
    return [o for x in _list(f.get("options")) if (o := _str(_dict(x).get("id"))) is not None]


def _hidden(doc: Doc, key: str) -> set[int]:
    """The rows (from 0) the table's own check says are never reached; none when it can't run."""
    try:
        table = RuleTable.model_validate(_dict(doc.get("rules")).get(key))
        fields = _dict(doc.get("fields"))
        typed = {i: FieldDef.model_validate(fields[i]) for i in table.inputs if i != INITIATOR}
        found = table_problems(table, typed, _org(doc))
    except (KeyError, TypeError, ValueError):
        return set()
    return {int(p.path[5:-1]) for p in found if p.warning and p.path.startswith("rows[")}


def _row_values(
    rows: list[list[Mapping[str, Any]]],
    n: int,
    earlier: list[list[Mapping[str, Any]]],
    types: list[str],
    options: list[list[Any] | None],
) -> tuple[list[Any], bool]:
    """Values matching row `n` and, in a `first` table, no earlier row; False with the plain
    values when none found does."""
    picks = [
        _candidates(cell, t, opts, [r[i] for r in rows if i < len(r)])
        for i, (cell, t, opts) in enumerate(zip(rows[n], types, options, strict=True))
    ]
    plain = [p[0] if p else None for p in picks]
    if not earlier:
        return plain, _row_hits(rows[n], types, plain)
    for values in itertools.islice(itertools.product(*picks), COMBINATIONS):
        if not any(_row_hits(r, types, values) for r in earlier):
            return list(values), True
    return plain, False


def _number(x: Any) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool)


def _candidates(
    cell: Mapping[str, Any], ftype: str, options: list[Any] | None, column: list[Any]
) -> list[Any]:
    """Values matching `cell`, the plain one first: its value, a range's low end, the bound past
    `gt` / `lt`, then every other bound in the column (and one past it) that the cell matches."""
    op, x = cell.get("op", "any"), cell.get("value")
    if op == "any":
        return [None]
    if op in ("is_true", "is_false"):
        return [op == "is_true"]
    if op == "is":
        return [p for p in options or [] if _hits(cell, p)] or [None]
    if op in ("eq", "in") and ftype not in ("number", "currency", "percent", "rating", "computed"):
        return list(x) if isinstance(x, list) else [x]
    if op in ("ne", "not_in"):
        named = set(x) if isinstance(x, list) else {x}
        if ftype == "select":
            left = [o for o in options or [] if o not in named]
            return left or [None]
        return [f"{next(iter(named))}-other"]
    movable = _number(x) or _day(x)
    plain = {
        "eq": x, "gte": x, "lte": x, "on_or_after": x, "on_or_before": x,
        **dict.fromkeys(("gt", "after"), _past(x, 1) if movable else x),
        **dict.fromkeys(("lt", "before"), _past(x, -1) if movable else x),
    }.get(op, x[0] if isinstance(x, list) and x else x)  # fmt: skip
    bounds: list[Any] = []
    for c in column:
        v = _dict(c).get("value")
        for b in v if isinstance(v, list) else [v]:
            if _number(b) or _day(b):
                bounds += [b, _past(b, -1), _past(b, 1)]
    more = [b for b in dict.fromkeys(bounds) if b != plain and _hits(cell, b)]
    return [v for v in (plain, *more) if _hits(cell, v)] or [plain]


def _day(x: Any) -> bool:
    return isinstance(x, str) and ISO_DATE.match(x) is not None


def _past(x: Any, step: int) -> Any:
    """A number past `x` (one more or less), even where adding 1 rounds back to `x` (a float
    beyond 2**53): then the next representable float that way; the day after or before a date, or
    the date itself when there is none (the calendar's first and last day)."""
    if isinstance(x, str):
        try:
            return (date.fromisoformat(x) + timedelta(days=step)).isoformat()
        except (OverflowError, ValueError):  # ValueError: no such day, in a draft not valid yet
            return x
    y = x + step
    return y if y != x else math.nextafter(x, math.inf * step)


def _row_hits(row: list[Mapping[str, Any]], types: list[str], values: Any) -> bool:
    return len(row) == len(values) and all(map(_hits, row, values))


def _hits(cell: Mapping[str, Any], v: Any) -> bool:
    """Whether value `v` matches `cell`, as the compiled DMN unary test does: a null only `any`."""
    op, x = _dict(cell).get("op", "any"), _dict(cell).get("value")
    if op == "any":
        return True
    if v is None:
        return False
    if op in ("is_true", "is_false"):
        return v is (op == "is_true")
    if op == "eq":
        return v == x
    if op == "ne":
        return v != x
    if op == "in":
        return v in _list(x)
    if op == "not_in":
        return v not in _list(x)
    if op == "is":
        return isinstance(v, Mapping) and fits(
            PersonIs.model_validate(x), (v.get("department"), v.get("level"), v.get("region"))
        )
    if not _number(v) and not _day(v):
        return False
    try:
        if op == "between":
            return bool(x[0] <= v <= x[1])
        return bool({
            "gt": v > x, "gte": v >= x, "lt": v < x, "lte": v <= x,
            "after": v > x, "on_or_after": v >= x, "before": v < x, "on_or_before": v <= x,
        }.get(op, False))  # fmt: skip
    except (TypeError, IndexError, KeyError):
        return False


def _items(
    flow: str,
    scope: str,
    where: str,
    items: Any,
    auto: dict[str, Any],
    script: Callable[..., dict[str, Any]],
    events: Mapping[str, dict[str, Any]],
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
                        f"decision:{scope}:{key}:{bi}",
                        flow,
                        join(at, "branches", bi),
                        f"Set the values so that branch '{label}' holds: {branch.get('when')}.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(flow, scope, join(at, "branches", bi, "steps"), branch.get("steps"),
                              auto, script, events)  # fmt: skip
            if _list(it.get("otherwise")):
                inside = _ids(it.get("otherwise"))
                out.append(
                    PathDef(
                        f"decision:{scope}:{key}:otherwise",
                        flow,
                        join(at, "otherwise"),
                        "Set the values so that no branch holds.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(
                    flow, scope, join(at, "otherwise"), it.get("otherwise"), auto, script, events
                )
        elif "lanes" in it and key:  # a parallel block
            for li, lane in enumerate(_list(it.get("lanes"))):
                inside = _ids(lane)
                out.append(
                    PathDef(
                        f"lane:{scope}:{key}:{li}",
                        flow,
                        join(at, "lanes", li),
                        "Run the case through the block.",
                        auto,
                        lambda r, inside=inside: bool(inside & set(r.activities)),
                    )
                )
                out += _items(flow, scope, join(at, "lanes", li), lane, auto, script, events)
        elif "for_each" in it:
            out += _items(flow, scope, join(at, "steps"), it.get("steps"), auto, script, events)
        elif "wait" in it and sid:
            out += _wait(flow, at, sid, _dict(it.get("wait")), script, events)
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
            out += _task(flow, at, it, auto, script)
    return out


def _wait(
    flow: str,
    at: str,
    sid: str,
    wait: Mapping[str, Any],
    script: Callable[..., dict[str, Any]],
    events: Mapping[str, dict[str, Any]],
) -> list[PathDef]:
    """#391: `event:<id>` once the event is received; `wait:<id>` once a timer fires: a date or
    duration wait's own (`<id>`), an event wait's timeout (`<id>__timeout`, an event gateway's or
    a `remind` sub-process's). Reaching a wait proves neither. An event wait without a timeout has
    no `wait:` path."""
    event = _str(wait.get("event"))
    timeout = _str(wait.get("timeout"))
    out: list[PathDef] = []
    if event is not None:
        got = {sid} if timeout is None else {f"{sid}__event"}
        out.append(
            PathDef(
                f"event:{sid}",
                flow,
                at,
                f"Reach the wait, send event '{event}' with the values it sets, then go on.",
                script(
                    _step(auto=True),
                    _step(event=event, values=events.get(event, {})),
                    _step(auto=True),
                ),
                lambda r, got=got: bool(got & set(r.ended)),
            )
        )
        if timeout is None:
            return out
    fired = sid if event is None else f"{sid}__timeout"
    after = timeout or _str(wait.get("after")) or "P30D"
    out.append(
        PathDef(
            f"wait:{sid}",
            flow,
            at,
            "Let time pass past the wait (`advance`)"
            + (": its timeout fires, not the event." if event is not None else "."),
            script(_step(auto=True), _step(advance=after), _step(auto=True)),
            lambda r, fired=fired: fired in set(r.ended),
        )
    )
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
        on = approval.get("on_reject", "reject_case")  # an upgraded document's
        to = _str(on) or _str(_dict(on).get("to")) or "reject_case"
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
    back = approval.get("send_back_to") or task
    for to in [back] if isinstance(back, str) else [b for b in _list(back) if _str(b)]:
        # one target is the button `send_back`; a list, one button per target (#52)
        said = "send_back" if isinstance(back, str) else f"send_back__{to}"
        out.append(
            PathDef(
                f"send_back:{task}:{to}",
                flow,
                join(at, "approval"),
                f"Complete the steps before '{ids[0]}' one by one, then choose `{said}`.",
                script(_step(ids[0], said)),
                lambda r, said=said: any(t in ids and o == said for t, o in r.outcomes),
            )
        )
    for n, (aid, link) in enumerate(zip(ids, chain, strict=True)):
        if link.get("when") is None:
            continue
        gate, ask = f"{aid}_when", ask_id(task, n + 2, "")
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
                        lambda r, aid=aid, gate=gate, ask=ask: (
                            gate in r.activities
                            and aid not in r.activities
                            and not any(a.startswith(ask) for a in r.asking)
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

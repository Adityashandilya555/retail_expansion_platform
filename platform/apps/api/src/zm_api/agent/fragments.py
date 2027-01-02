"""`import_fragment` (#227): the patch that copies a flow or one stage, with what it needs, from
a source workflow into a draft. Pure: `plan` reads two documents and returns an RFC 6902 patch
(the caller applies it with `drafts.apply_change`, which validates the merged draft, logs it and
makes it undoable), so an invalid import changes nothing.

Copied with the pick: every task's form and the fields of those forms; the fields rules
(`route`, `skip_if`) and performers read; the departments and roles it names, only when the
draft lacks them (an existing key is reused, never remapped); a sub-flow a pick uses; the rule
tables (#228) its rule steps, approvers and conditions name, with their input fields and the
groups they give; the limits (#494) its conditions compare with; the source's regions (#508) when
it reads one and the draft has none. Regions
of the draft's own that differ are a 409, as the copied field's options are the source's. An id
(stage, task, field, form, sub-flow, rule table, limit) the draft has already with a *different*
definition is renamed `<prefix>_<id>` everywhere the copy refers to it; a field, form, sub-flow,
rule table or limit with the same definition is reused.
"""

import copy
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_compiler.compile import IDENT
from zm_schema import approvals as policy
from zm_schema import flat_stages, picks
from zm_schema.blocks import (
    blocks_in,
    count_var,
    is_block,
    is_step,
    sequences,
    stage_steps,
    steps_in,
    sum_var,
    tasks_in,
    waiting_steps,
)
from zm_schema.connectors import PLACEHOLDER, input_fields
from zm_schema.forms import limits_from
from zm_schema.models import after_keys
from zm_schema.rules import INITIATOR
from zm_schema.semantics import reserved_names
from zm_schema.uniques import keeps_codes

Doc = dict[str, Any]
_PUBLISH_MARKS = ("since", "required_from_version")
"""Set by publish, so they say nothing about a field's definition and never travel with a copy."""


@dataclass
class Imported:
    patch: list[Doc]
    added: list[str]
    """What came along with the pick, e.g. `field city`, `department legal`."""
    remaps: dict[str, str]
    """Old id → new id of every renamed id."""
    dropped: list[str] | None = None
    """What a stage copied alone left out: `show` keys the target doesn't fill before it, and what
    its steps waited for (issue 548) or were kept apart from (issue 504) in stages that didn't."""


@dataclass
class _Maps:
    fields: dict[str, str]
    forms: dict[str, str]
    subflows: dict[str, str]
    stages: dict[str, str]
    tasks: dict[str, str]
    rules: dict[str, str]
    watches: dict[str, str]
    limits: dict[str, str] = field(default_factory=dict)


def _tasks(stage: Doc) -> list[Doc]:
    """Every task of a stage, those in blocks (#215) included."""
    return list(tasks_in(stage_steps(stage)))


_TOKEN = re.compile(r"""'[^']*'|"[^"]*"|\b[a-z][a-z0-9_]*\b""")
"""A quoted JUEL string literal, or an identifier outside one."""


def _idents(rule: Any) -> list[str]:
    """The identifiers of a JUEL rule, never those inside a string literal."""
    if not isinstance(rule, str):
        return []
    return [m for m in _TOKEN.findall(rule) if IDENT.fullmatch(m)]


def _rule_fields(rule: Any) -> list[str]:
    """The fields a rule reads: the identifiers of a JUEL one (a formula, a v1 rule), or of a
    typed `Condition` its `{field}`, `{sum}` and `{count}` leaves, a `{field}` value and a
    `legacy` rule's, nested in all/any/not."""
    if isinstance(rule, str):
        return _idents(rule)
    if not isinstance(rule, dict):
        return []
    out = [rule[k] for k in ("field", "sum", "count") if isinstance(rule.get(k), str)]
    if isinstance(who := rule.get("person"), dict) and "field" in who:  # issue 493
        out.append(who["field"])
    for c in [*(rule.get("all") or []), *(rule.get("any") or []), rule.get("not")]:
        out += _rule_fields(c)
    if isinstance(rule.get("value"), dict):
        out += _rule_fields(rule["value"])
    return out + _idents(rule.get("legacy"))


def _sub(rule: Any, fields: dict[str, str], tasks: dict[str, str] | None = None) -> Any:
    """`rule` with the fields of `fields` renamed, wherever `_rule_fields` finds them; with
    `tasks`, the task of each `{outcome: {task, is}}` too (issue 262's `until`)."""
    if not fields and not tasks:
        return rule
    if isinstance(rule, str):
        return _TOKEN.sub(lambda m: fields.get(m.group(), m.group()), rule)
    if not isinstance(rule, dict):
        return rule
    out = dict(rule)
    for key in ("field", "sum", "count"):
        if isinstance(out.get(key), str):
            out[key] = fields.get(out[key], out[key])
    if tasks and isinstance(out.get("outcome"), dict):
        task = out["outcome"].get("task")
        out["outcome"] = {**out["outcome"], "task": tasks.get(task, task)}
    if isinstance(who := out.get("person"), dict):  # issue 493
        out["person"] = {
            k: (fields if k == "field" else tasks or {}).get(v, v) for k, v in who.items()
        }
    for key in ("all", "any"):
        if isinstance(out.get(key), list):
            out[key] = [_sub(c, fields, tasks) for c in out[key]]
    for key, kind in (("not", dict), ("value", dict), ("legacy", str)):
        if isinstance(out.get(key), kind):
            out[key] = _sub(out[key], fields, tasks)
    return out


def _rule_refs(node: Any) -> list[Doc]:
    """Every rule step, rule approver and rule-output condition (#228) in `node`: the dicts
    naming a rule table under `rule`."""
    out, stack = [], [node]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if isinstance(x.get("rule"), str):
                out.append(x)
            stack += x.values()
    return out


def _limit_refs(node: Any) -> list[Doc]:
    """Every `{limit: <key>}` a condition in `node` compares with (issue 494)."""
    out, stack = [], [node]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            to = x.get("value")
            if isinstance(to, dict) and isinstance(to.get("limit"), str):
                out.append(to)
            stack += x.values()
    return out


def _region_fields(node: Any) -> set[str]:
    """The fields read as the case's region in `node`: every `region_from`, of an approver, a
    role's `sees` or a field's `pick_from`."""
    out, stack = set(), [node]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if isinstance(x.get("region_from"), str):
                out.add(x["region_from"])
            stack += x.values()
    return out


def _performers(value: Any) -> list[Doc]:
    return [p for p in value if isinstance(p, dict)] if isinstance(value, list) else []


def _policy_entries(flow: Doc) -> list[Doc]:
    """Every entry of a flow's `reassign` policy, its exceptions' included (issue 501)."""
    policy = flow.get("reassign") or {}
    rules = [policy.get("by"), *(x.get("by") for x in policy.get("exceptions") or [])]
    return [p for by in rules for p in _performers(by)]


def _extend_rungs(flow: Doc) -> list[Doc]:
    """Everyone a flow's `extend_by` names, its exceptions' included (issue 720)."""
    policy = flow.get("extend_by") or {}
    rules = [policy, *(policy.get("exceptions") or [])]
    return _performers([r.get("who") for x in rules for r in x.get("rungs") or []])


def _rename_policy(flow: Doc, m: "_Maps") -> None:
    """The fields, stages and tasks a flow's `reassign` policy names, and the fields and forms its
    `correct_by` does, as the draft has them."""
    for p in _performers(flow.get("correct_by")):
        only = p.get("only") or {}
        for key, names in (("fields", m.fields), ("forms", m.forms)):
            if key in only:
                only[key] = [names.get(k, k) for k in only[key]]
    for p in _policy_entries(flow):
        if p.get("when") is not None:
            p["when"] = _sub(p["when"], m.fields)
    for x in [
        x for k in ("reassign", "extend_by") for x in (flow.get(k) or {}).get("exceptions", [])
    ]:
        for key, names in (("stage", m.stages), ("step", m.tasks)):
            if x.get(key) is not None:
                x[key] = names.get(x[key], x[key])


class _Needs:
    """What a pick refers to in `src`."""

    def __init__(self, src: Doc, have_roles: Iterable[str] = ()) -> None:
        """`have_roles`: the draft's own, which stay as they are and bring nothing."""
        self.src, self._have_roles = src, frozenset(have_roles)
        self.fields: list[str] = []
        self.forms: list[str] = []
        self.departments: list[str] = []
        self.roles: list[str] = []
        self.levels: list[tuple[str, int]] = []
        """(department, level) pairs the pick names."""
        self.rules: list[str] = []
        self._depts = {d["key"] for d in src["org"]["departments"]}
        self._roles = {r["key"]: r for r in src["org"].get("roles", [])}

    def field(self, key: Any) -> None:
        if key in self.src.get("fields", {}) and key not in self.fields:
            self.fields.append(key)

    def department(self, key: Any) -> None:
        if key in self._depts and key not in self.departments:
            self.departments.append(key)

    def role(self, key: Any) -> None:
        if key in self._roles and key not in self.roles:
            self.roles.append(key)
            role = self._roles[key]
            self.department(role.get("department"))
            sees = role.get("sees")
            if key not in self._have_roles and isinstance(sees, dict):  # issue 510: what it reads
                self.field(sees.get("region_from"))
                self.rule(sees.get("when"))

    def level(self, p: Any) -> None:
        d, n = p.get("department"), p.get("level")
        self.department(d)
        if d in self._depts and isinstance(n, int) and (d, n) not in self.levels:
            self.levels.append((d, n))

    def performer(self, p: Doc) -> None:
        self.level(p)
        self.role(p.get("role"))
        self.field(p.get("from_field"))
        if p.get("fallback"):  # issue 488
            self.performer(p["fallback"])

    def audience(self, entries: Any) -> None:
        for a in entries or []:
            self.department(str(a).split(":")[0])

    def rule(self, rule: Any) -> None:
        for name in _rule_fields(rule):
            self.field(name)
        stack = [rule]
        while stack:  # an `initiator_at_least` level, nested in all/any/not too
            c = stack.pop()
            if isinstance(c, dict):
                self.level(c.get("initiator_at_least") or {})
                if "person" in c and isinstance(at := c.get("is"), dict):  # issue 493
                    self.level(at)
                    self.role(at.get("role"))
                if isinstance(empty := c.get("if_empty"), dict):  # issue 492
                    self.level(empty["ask"])
                stack += [*(c.get("all") or []), *(c.get("any") or []), c.get("not")]

    def rule_table(self, key: str) -> None:
        table = self.src.get("rules", {}).get(key)
        if table is None or key in self.rules:
            return
        self.rules.append(key)
        self.field(table.get("into"))  # issue 557
        for name in table["inputs"]:
            if name != INITIATOR:
                self.field(name)
        self.level(table.get("ask") or {})  # issue 498: who it asks, and the people its rows name
        for cell in (c for row in table["rows"] for c in row["when"] if c.get("op") == "is"):
            self.level(cell["value"])
        groups = {o["key"] for o in table["outputs"] if o["type"] == "group"}
        for row in table["rows"]:
            for g in (str(row["then"].get(o, "")) for o in groups):
                if g.startswith("role__"):
                    self.role(g.removeprefix("role__"))
                elif (d := g.rpartition("__L"))[1] and d[2].isdigit():
                    self.level({"department": d[0], "level": int(d[2])})

    def form(self, key: Any) -> None:
        form = self.src.get("forms", {}).get(key)
        if form is None or key in self.forms:
            return
        self.forms.append(key)
        for s in form["sections"]:
            if s.get("hidden_below_level"):
                self.level(s["hidden_below_level"])
            self.audience(s.get("visible_to"))
            for row in s["rows"]:
                for cell in row:
                    self.field(cell["field"])

    def stage(self, stage: Doc) -> None:
        self.department(stage.get("department"))
        for t in _tasks(stage):
            self.performer(t["performer"])
            for who in t.get("go_on_without", []):  # issue 775
                self.performer(who)
            self.form(t.get("form"))
            for key in t.get("show", []):
                self.field(key)
            self.field(t.get("documents_from"))  # issue 557
            for r in [t.get("skip_if"), *(r["when"] for r in t.get("route", []))]:
                self.rule(r)
            if isinstance(to := (t.get("approval") or {}).get("if_all_barred"), dict):  # issue 503
                self.performer(to)
            for step in (t.get("approval") or {}).get("chain", []):
                approver = policy.approver(step)  # #217: a step is {approver, when}
                self.performer(approver)  # a level, a role (issue 509) or a field
                self.rule(step.get("when"))
                self.form(step.get("form"))  # issue 505
        for step in _connectors(stage):
            it = step["integration"]
            for key in [f for v in it["inputs"].values() for f in input_fields(v)]:
                self.field(key)
            for key in (it.get("outputs") or {}).values():
                self.field(key)
        for b in blocks_in(stage["tasks"]):  # a decision's branch rules (#215)
            for br in b.get("branches", []):
                self.rule(br.get("when"))
            self.field(b.get("for_each"))  # issue 218: the list it runs over
            self.rule(b.get("until"))  # issue 262: its early stop
        for ref in _rule_refs(stage):
            self.rule_table(ref["rule"])
        for w in stage.get("watch", []):
            self.watch(w)

    def watch(self, w: Doc) -> None:
        """A watch's rule and whom it notifies (issue 249); its step is one of `_tasks`."""
        self.rule(w.get("when"))
        for n in (w.get("then") or {}).get("notify") or []:
            if isinstance(n.get("to"), dict):
                self.performer(n["to"])

    def flow_policy(self, flow: Doc) -> None:
        for p in _performers(flow.get("repair_by")) + _performers(flow.get("correct_by")):
            self.performer(p)
            only = p.get("only") or {}  # issue 476: what a `correct_by` entry reaches
            for names, need in (
                ("fields", self.field),
                ("forms", self.form),
                ("departments", self.department),
            ):
                for key in only.get(names, []):
                    need(key)
        for p in _policy_entries(flow):  # issue 501: with the fields its condition reads
            self.performer(p)
            self.rule(p.get("when"))
        for p in _extend_rungs(flow):
            self.performer(p)
        for w in flow.get("watch", []):
            self.watch(w)

    def close_fields(self) -> None:
        """Fields a copied field reads (`seed_from`, `default_from`, a `formula`, its limits), and
        the levels, roles and region fields its `pick_from` names (issue 508)."""
        for key in self.fields:  # grows while it runs
            f = self.src["fields"][key]
            self.field(f.get("seed_from"))
            self.field((f.get("default_from") or {}).get("field"))
            for name in [*_idents(f.get("formula")), *limits_from(f.get("validate")).values()]:
                self.field(name)
            for e in picks.entries(f.get("pick_from")):
                self.level({"level": 1, **e})
                self.role(e.get("role"))
                self.field(e.get("region_from"))


def _rename_after(entry: Any, m: _Maps) -> Any:
    """An `after` entry renamed: a stage key (or a `StageRef`), or a milestone's stage and step
    (#409), or each trigger of an `any` (issue 547)."""
    if isinstance(entry, dict) and "any" in entry:
        return entry | {"any": [_rename_after(x, m) for x in entry["any"]]}
    if isinstance(entry, str):
        return m.stages.get(entry, entry)
    out = entry | {"stage": m.stages.get(entry["stage"], entry["stage"])}
    return out | ({"step": m.tasks.get(entry["step"], entry["step"])} if "step" in entry else {})


def _own_triggers(stage: Doc) -> list[str]:
    """Issue 548: a stage copied alone leaves the stages its steps wait for behind, so only the
    triggers on its own steps stay. The steps that lost one."""
    lost = []
    for t in waiting_steps(stage):
        kept = [a for a in t["after"] if set(after_keys([a])) == {stage["key"]}]
        if len(kept) < len(t["after"]):
            lost.append(t["id"])
            t["after"] = kept
        if not kept:
            t.pop("if_not_met", None)
            del t["after"]
    return lost


def _own_apart(stage: Doc) -> list[str]:
    """Issue 504: nor does it bring the steps of other stages its own are kept apart from. Each
    that is left out, as the summary says it: a step of the draft may have the same id."""
    steps = _tasks(stage)
    ids, lost = {t["id"] for t in steps}, []
    for t in steps:
        named = t.get("not_done_by") or []
        lost += [f"{t['id']} (not done by {k})" for k in named if k not in ids]
        if kept := [k for k in named if k in ids]:
            t["not_done_by"] = kept
        else:
            t.pop("not_done_by", None)
    return lost


def _rename_stage(stage: Doc, m: _Maps, *, after: bool) -> Doc:
    """`stage` (a copy) with every id of `m` rewritten; `after` too when it names the pick's own
    stages (a flow's, a sub-flow's), not the draft's."""
    out = copy.deepcopy(stage)
    if "use" in out:
        out["use"] = m.subflows.get(out["use"], out["use"])
    out["key"] = m.stages.get(out["key"], out["key"])
    if after:
        out["after"] = [_rename_after(k, m) for k in out.get("after", [])]
    for t in _tasks(out) if "tasks" in out else []:
        _rename_task(t, m)
        if t.get("after"):  # issue 548
            t["after"] = [_rename_after(a, m) for a in t["after"]]
    for step in steps_in(out.get("tasks")):
        if is_step(step):
            step["id"] = m.tasks.get(step["id"], step["id"])
    for step in _connectors(out):
        _rename_connector(step["integration"], m)
    for ref in _rule_refs(out):
        ref["rule"] = m.rules.get(ref["rule"], ref["rule"])
    for to in _limit_refs(out):
        to["limit"] = m.limits.get(to["limit"], to["limit"])
    for w in out.get("watch", []):
        _rename_watch(w, m)
    for b in blocks_in(out["tasks"]) if "tasks" in out else []:
        if "for_each" in b:  # issue 218
            b["for_each"] = m.fields.get(b["for_each"], b["for_each"])
            if b.get("until") is not None:  # issue 262
                b["until"] = _sub(b["until"], m.fields, m.tasks)
    return out


def _connectors(stage: Doc) -> list[Doc]:
    """The stage's steps a connector runs (#245)."""
    return [s for s in steps_in(stage.get("tasks")) if "integration" in s]


def _rename_connector(it: Doc, m: _Maps) -> None:
    """The fields it reads, in a text's `{{field}}` too, and fills; its `on_error` task. Its
    `connection` keeps its name: the owner sets it up for each client."""
    for key, value in it["inputs"].items():
        if isinstance(value, dict):
            value["field"] = m.fields.get(value["field"], value["field"])
        elif isinstance(value, str):
            it["inputs"][key] = PLACEHOLDER.sub(
                lambda x: "{{" + m.fields.get(x[1], x[1]) + "}}", value
            )
    it["outputs"] = {k: m.fields.get(f, f) for k, f in (it.get("outputs") or {}).items()}
    if it.get("on_error"):
        to = it["on_error"]["to"]
        it["on_error"]["to"] = m.tasks.get(to, to)


def _rename_watch(w: Doc, m: _Maps) -> None:
    """Its key, the fields its typed rule reads, a notice's `from_field` (its step is a task)."""
    w["key"] = m.watches.get(w["key"], w["key"])
    w["when"] = _sub(w["when"], m.fields)
    for n in (w.get("then") or {}).get("notify") or []:
        _rename_performer(n.get("to"), m)


def _watch_keys(doc: Doc) -> set[str]:
    """Every watch key of a draft: they are unique in the whole document."""
    units = [*doc["flows"], *(doc.get("subflows") or {}).values()]
    return {
        w["key"]
        for u in units
        for w in [*u.get("watch", []), *(w for s in u["stages"] for w in s.get("watch", []))]
    }


def _rename_task(t: Doc, m: _Maps) -> None:
    t["id"] = m.tasks.get(t["id"], t["id"])
    if t.get("form") is not None:
        t["form"] = m.forms.get(t["form"], t["form"])
    t["show"] = [m.fields.get(k, k) for k in t.get("show", [])]
    if not t["show"]:
        t.pop("show")
    if t.get("show_unfilled"):
        t["show_unfilled"] = [m.fields.get(k, k) for k in t["show_unfilled"]]
    # shortcut: a document renamed by the prefix keeps its old key among this list's options, so the
    # draft's validation refuses the copy and names it; rename those too if owners meet it
    if t.get("documents_from") is not None:
        t["documents_from"] = m.fields.get(t["documents_from"], t["documents_from"])
    _rename_performer(t["performer"], m)
    if t.get("skip_if") is not None:
        t["skip_if"] = _sub(t["skip_if"], m.fields, m.tasks)
    for r in t.get("route", []):
        r["when"] = _sub(r["when"], m.fields, m.tasks)
        r["to"] = m.tasks.get(r["to"], r["to"])
    for o in t.get("outcomes", []):
        if o.get("to") is not None:
            o["to"] = m.tasks.get(o["to"], o["to"])
    if t.get("undoes") is not None:  # issue 525
        t["undoes"] = m.tasks.get(t["undoes"], t["undoes"])
    if t.get("not_done_by"):  # issue 504
        t["not_done_by"] = [m.tasks.get(k, k) for k in t["not_done_by"]]
    late = (t.get("sla") or {}).get("on_breach") or {}
    if late.get("to") is not None:  # issue 516: the step a late one goes back to
        late["to"] = m.tasks.get(late["to"], late["to"])
    approval = t.get("approval")
    for step in (approval or {}).get("chain", []):
        _rename_performer(policy.approver(step), m)
        if step.get("when") is not None:
            step["when"] = _sub(step["when"], m.fields, m.tasks)
        if step.get("form") is not None:  # issue 505
            step["form"] = m.forms.get(step["form"], step["form"])
    if approval and approval.get("send_back_to") is not None:
        back = approval["send_back_to"]
        approval["send_back_to"] = (
            [m.tasks.get(k, k) for k in back] if isinstance(back, list) else m.tasks.get(back, back)
        )


def _rename_performer(p: Any, m: _Maps) -> None:
    for key in ("from_field", "region_from"):
        if isinstance(p, dict) and key in p:
            p[key] = m.fields.get(p[key], p[key])


def _rename_form(form: Doc, fields: dict[str, str]) -> Doc:
    out = copy.deepcopy(form)
    for s in out["sections"]:
        for row in s["rows"]:
            for cell in row:
                cell["field"] = fields.get(cell["field"], cell["field"])
    return out


def _definition(field: Doc) -> Doc:
    return {k: v for k, v in field.items() if k not in _PUBLISH_MARKS}


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _find(items: list[Doc], key: str) -> int | None:
    return next((i for i, x in enumerate(items) if x["key"] == key), None)


def _cells(doc: Doc, form: Any) -> set[str]:
    sections = (doc.get("forms", {}).get(form) or {"sections": []})["sections"]
    return {c["field"] for s in sections for row in s["rows"] for c in row}


def _filled_by(doc: Doc, entry: Doc) -> set[str]:
    """The fields the forms, connectors and rule steps of a stage (or of a sub-flow use) fill."""
    stages = (
        doc.get("subflows", {}).get(entry["use"], {}).get("stages", [])
        if "use" in entry
        else [entry]
    )
    found = {
        f for s in stages for t in _tasks(s) for k in policy.forms_of(t) for f in _cells(doc, k)
    }
    for s in stages:
        for c in _connectors(s):
            found |= set((c["integration"].get("outputs") or {}).values())
        found |= {f for i in steps_in(s.get("tasks")) if (f := _collected(doc, i))}
    return found


def _collected(doc: Doc, item: Doc) -> str | None:
    """The field a rule step's table fills (issue 557); None for any other step."""
    if "performer" in item or "rule" not in item:
        return None
    return (doc.get("rules") or {}).get(item["rule"], {}).get("into")


def _drop_show(doc: Doc, src: Doc, target: Doc, entry: Doc, after: list[str]) -> list[str]:
    """Remove from the copy of one stage the `show` keys nothing fills before it: the target
    flow's start form, the stages before it (`after`, transitively) or the stage's own earlier
    tasks. A target field the copy would rename is no use either. The dropped keys, in order."""
    by_key = {e["key"]: e for e in target["stages"]}
    seen: set[str] = set()
    todo = list(after)
    while todo:
        k = todo.pop()
        if k not in seen and k in by_key:
            seen.add(k)
            todo.extend(after_keys(by_key[k].get("after", [])))
    have = doc.get("fields", {})
    before = {
        f
        for f in _cells(doc, (target.get("start") or {}).get("form")).union(
            *(_filled_by(doc, by_key[k]) for k in seen)
        )
        if f not in src.get("fields", {})
        or f not in have
        or _definition(have[f]) == _definition(src["fields"][f])
    }
    dropped: list[str] = []

    def walk(items: list[Any], before: set[str]) -> set[str]:
        """Drops what a sequence shows before it is filled; returns what is filled after it. A
        block's sequences each see what came before it; after a parallel block every lane's work
        is done, after a decision only what every way through it did (#215)."""
        before = set(before)
        for item in items:
            if is_block(item):
                ends = [walk(seq, before) for seq in sequences(item)]
                if "for_each" in item:  # issue 218: with no items, none of it ran
                    continue
                before = set.intersection(*ends) if "branches" in item else before.union(*ends)
            elif "integration" in item:  # #245: it fills its outputs
                before |= set((item["integration"].get("outputs") or {}).values())
            elif "rule" in item:  # issue 557: a table that collects fills a field
                before |= {f for f in [_collected(src, item)] if f}
            elif not is_step(item):
                keep = [k for k in item.get("show", []) if k in before]
                for k in item.get("show", []):
                    if k not in before and k not in dropped:
                        dropped.append(k)
                if keep:
                    item["show"] = keep
                else:
                    item.pop("show", None)
                if late := [k for k in item.pop("show_unfilled", []) if k in keep]:
                    item["show_unfilled"] = late
                before = before.union(*(_cells(src, k) for k in policy.forms_of(item)))
        return before

    walk(entry["tasks"], before)
    return dropped


def _sets(
    stage: str = "",
    task: str = "",
    opens: bool = False,
    table: tuple[str, Doc] | None = None,
    limit: str = "",
) -> set[str]:
    """The names the engine uses once a draft has this stage, step, rule table or limit (issue
    485)."""
    tasks = [task] if task else []
    rules = {table[0]: [o["key"] for o in table[1]["outputs"]]} if table else {}
    limits = [limit] if limit else []
    found = reserved_names([stage] if stage else [], tasks, tasks if opens else [], rules, limits)
    return {name for name, whose in found.items() if whose}


def _totals(key: str) -> set[str]:
    """What rules read a line-items field's total and row count as."""
    return {sum_var(key), count_var(key)}


def plan(
    doc: Doc,
    src: Doc,
    pick: Any,
    into: Any,
    prefix: str | None,
    names: Collection[str] = (),
) -> Imported:
    """The import as a patch of `doc`. `pick` has `.flow` or `.stage` (`.flow`, `.key`); `into`
    has `.flow` and `.after`. 404 for a missing pick or target, 422 for a stage inside a sub-flow
    or an impossible `into`, 409 for ids the draft has, with no `prefix`.
    `names`: those no field of the draft may have (issue 485); an id that would give a field one,
    or take one's name for the engine, needs the prefix too."""
    src_subflows = src.get("subflows") or {}
    dropped: list[str] = []
    start: Doc | None = None
    target = -1
    if pick.flow is not None:
        i = _find(src["flows"], pick.flow)
        if i is None:
            raise NotFound(f"No flow '{pick.flow}' to copy")
        flow = src["flows"][i]
        if _find(doc["flows"], into.flow) is not None:
            raise Conflict(f"Flow '{into.flow}' exists already: name a flow that doesn't")
        if into.after:
            raise UnprocessableContent("A copied flow has no 'after': leave it empty")
        entries = copy.deepcopy(flow["stages"])
        start = copy.deepcopy(flow["start"])
    else:
        found = _find(src["flows"], pick.stage.flow)
        if found is None:
            raise NotFound(f"No flow '{pick.stage.flow}' to copy from")
        flow = src["flows"][found]
        entry = next((e for e in flow["stages"] if e["key"] == pick.stage.key), None)
        if entry is None:
            for e in flow["stages"]:
                if "use" in e and any(
                    s["key"] == pick.stage.key
                    for s in src_subflows.get(e["use"], {}).get("stages", [])
                ):
                    raise UnprocessableContent(
                        f"Stage '{pick.stage.key}' is inside sub-flow '{e['key']}':"
                        f" pick '{e['key']}'"
                    )
            raise NotFound(f"No stage '{pick.stage.key}' in flow '{pick.stage.flow}'")
        target_at = _find(doc["flows"], into.flow)
        if target_at is None:
            raise NotFound(f"No flow '{into.flow}' to copy into")
        target = target_at
        entries = [copy.deepcopy(entry)]
        if "tasks" in entries[0]:
            dropped = _drop_show(doc, src, doc["flows"][target], entries[0], list(into.after))
            dropped += [f"{t} (what it waited for)" for t in _own_triggers(entries[0])]
            dropped += _own_apart(entries[0])

    # the sub-flows a pick uses come with it
    used: dict[str, Doc] = {}
    for e in entries:
        if "use" in e:
            if e["use"] not in src_subflows:
                raise NotFound(f"No sub-flow '{e['use']}' to copy")
            used[e["use"]] = copy.deepcopy(src_subflows[e["use"]])

    needs = _Needs(src, (r["key"] for r in doc["org"].get("roles", [])))
    if start is not None:
        needs.form(start["form"])
        for p in _performers(start["performers"]):
            needs.performer(p)
        needs.flow_policy(flow)
    for e in entries:
        if "tasks" in e:
            needs.stage(e)
    for sub in used.values():
        for s in sub["stages"]:
            needs.stage(s)
    needs.close_fields()
    # the limits its rules compare with (issue 494)
    src_limits = src.get("limits") or {}
    read = _limit_refs([flow if pick.flow is not None else entries, *used.values()])
    limits = [k for k in dict.fromkeys(to["limit"] for to in read) if k in src_limits]

    have_levels = {d["key"]: {lv["n"] for lv in d["levels"]} for d in doc["org"]["departments"]}
    for dept_key, n in needs.levels:
        if dept_key in have_levels and n not in have_levels[dept_key]:
            raise UnprocessableContent(f"Department {dept_key} here has no level {n}; add it first")

    # --- collisions: an id the draft has with another definition -----------------------------
    collided: list[str] = []
    have_fields, have_forms = doc.get("fields", {}), doc.get("forms", {})
    have_subs = doc.get("subflows") or {}
    have_rules = doc.get("rules") or {}
    have_limits = doc.get("limits") or {}
    maps = _Maps({}, {}, {}, {}, {}, {}, {}, {})

    reserved: list[str] = []
    shown = {k for k, f in have_fields.items() if not f.get("hidden")}

    def taken(kind: dict[str, str], old: str, why: list[str] = collided) -> None:
        why.append(old)
        kind[old] = f"{prefix}_{old}" if prefix else old

    for key in needs.fields:
        if key in have_fields and _definition(have_fields[key]) != _definition(src["fields"][key]):
            taken(maps.fields, key)
        elif key not in have_fields and (
            key in names
            or (src["fields"][key].get("type") == "line_items" and _totals(key) & shown)
        ):
            taken(maps.fields, key, reserved)
    for key in needs.forms:
        form = _rename_form(src["forms"][key], maps.fields)
        if key in have_forms and have_forms[key] != form:
            taken(maps.forms, key)
    for key in needs.rules:
        if key in have_rules and have_rules[key] != _rename_table(src["rules"][key], maps):
            taken(maps.rules, key)
        elif key not in have_rules and _sets(table=(key, src["rules"][key])) & shown:
            taken(maps.rules, key, reserved)
    for key in limits:
        if key in have_limits and have_limits[key] != src_limits[key]:
            taken(maps.limits, key)
        elif key not in have_limits and _sets(limit=key) & shown:
            taken(maps.limits, key, reserved)
    reused: set[str] = set()
    for key, sub in used.items():
        renamed = {**sub, "stages": [_rename_stage(s, maps, after=False) for s in sub["stages"]]}
        if key in have_subs and have_subs[key] == renamed:
            reused.add(key)
        elif key in have_subs:
            taken(maps.subflows, key)
    stage_keys = {k for f in doc["flows"] for k in _keys(doc, f)}
    # a rule, wait or start-case step's id is a task id too (#228), and so is a watch's step's
    task_ids = {
        t["id"] for f in doc["flows"] for s in flat_stages(doc, f) for t in steps_in(stage_steps(s))
    }
    fresh = list(entries) + [s for k, sub in used.items() if k not in reused for s in sub["stages"]]
    for s in fresh:
        if s["key"] in stage_keys:
            taken(maps.stages, s["key"])
        elif _sets(stage=s["key"]) & shown:
            taken(maps.stages, s["key"], reserved)
        for t in steps_in(stage_steps(s)):
            if t["id"] in task_ids:
                taken(maps.tasks, t["id"])
            elif _sets(task=t["id"], opens="start_case" in t) & shown:
                taken(maps.tasks, t["id"], reserved)
    watch_keys = _watch_keys(doc)
    picked = flow.get("watch", []) if pick.flow is not None else []
    for w in [*picked, *(w for s in fresh for w in s.get("watch", []))]:
        if w["key"] in watch_keys:
            taken(maps.watches, w["key"])
    if collided and not prefix:
        raise Conflict(f"These ids exist already: {', '.join(collided)}. Pass a prefix")
    if reserved and not prefix:
        raise Conflict(
            "A field would have a name the engine uses, and no rule could read it, with these ids:"
            f" {', '.join(reserved)}. Pass a prefix"
        )
    # a generated name must be free too: an `add` would replace what is there
    existing = (
        (maps.fields, have_fields),
        (maps.forms, have_forms),
        (maps.subflows, have_subs),
        (maps.rules, have_rules),
        (maps.stages, stage_keys),
        (maps.tasks, task_ids),
        (maps.watches, watch_keys),
        (maps.limits, have_limits),
    )
    clash = [new for kind, have in existing for new in kind.values() if new in have]
    # and among what comes: two of them under one key would be one
    steps = [t["id"] for s in fresh for t in steps_in(stage_steps(s))]
    coming: tuple[tuple[dict[str, str], Iterable[str]], ...] = (
        (maps.fields, needs.fields),
        (maps.forms, needs.forms),
        (maps.subflows, used),
        (maps.rules, needs.rules),
        (maps.stages, [s["key"] for s in fresh]),
        (maps.tasks, steps),
        (maps.limits, limits),
    )
    for kind, keys in coming:
        kept = {k for k in keys if k not in kind}
        clash += [new for new in kind.values() if new in kept]
    if clash:
        raise Conflict(f"These names exist already: {', '.join(clash)}. Pass another prefix")

    # --- the copies, renamed -----------------------------------------------------------------
    fields = {
        maps.fields.get(k, k): _rename_field(src["fields"][k], maps)
        for k in needs.fields
        if k not in have_fields or k in maps.fields
    }
    forms = {
        maps.forms.get(k, k): _rename_form(src["forms"][k], maps.fields)
        for k in needs.forms
        if k not in have_forms or k in maps.forms
    }
    subflows = {
        maps.subflows.get(k, k): {
            **sub,
            "stages": [_rename_stage(s, maps, after=True) for s in sub["stages"]],
        }
        for k, sub in used.items()
        if k not in reused
    }
    rules = {
        maps.rules.get(k, k): _rename_table(src["rules"][k], maps)
        for k in needs.rules
        if k not in have_rules or k in maps.rules
    }
    new_limits = {
        maps.limits.get(k, k): copy.deepcopy(src_limits[k])
        for k in limits
        if k not in have_limits or k in maps.limits
    }
    new_entries = [_rename_stage(e, maps, after=pick.flow is not None) for e in entries]
    depts = [d for d in src["org"]["departments"] if d["key"] in needs.departments]
    have_depts = {d["key"] for d in doc["org"]["departments"]}
    roles = [r for r in src["org"].get("roles", []) if r["key"] in needs.roles]
    have_roles = {r["key"] for r in doc["org"].get("roles", [])}
    new_depts = [copy.deepcopy(d) for d in depts if d["key"] not in have_depts]
    new_roles = [_rename_role(r, maps) for r in roles if r["key"] not in have_roles]

    patch: list[Doc] = []
    patch += [{"op": "add", "path": "/org/departments/-", "value": d} for d in new_depts]
    if new_roles and "roles" not in doc["org"]:
        patch.append({"op": "add", "path": "/org/roles", "value": new_roles})
    else:
        patch += [{"op": "add", "path": "/org/roles/-", "value": r} for r in new_roles]
    for section, values, have in (
        ("fields", fields, doc.get("fields")),
        ("forms", forms, doc.get("forms")),
        ("subflows", subflows, doc.get("subflows")),
        ("rules", rules, doc.get("rules")),
        ("limits", new_limits, doc.get("limits")),
    ):
        if values and have is None:
            patch.append({"op": "add", "path": f"/{section}", "value": values})
        else:
            for k, v in values.items():
                patch.append({"op": "add", "path": f"/{section}/{_escape(k)}", "value": v})
    if pick.flow is not None:
        new_flow = copy.deepcopy(flow)
        new_flow["key"] = into.flow
        for to in _limit_refs({**new_flow, "stages": []}):  # its stages are renamed already
            to["limit"] = maps.limits.get(to["limit"], to["limit"])
        new_flow["start"] = _rename_start(start, maps)  # type: ignore[arg-type]
        new_flow["stages"] = new_entries
        for w in new_flow.get("watch", []):
            _rename_watch(w, maps)
        _rename_policy(new_flow, maps)
        for r in new_flow.get("unique", []):  # #481: its own cases only; the others didn't come
            r["fields"] = [maps.fields.get(f, f) for f in r["fields"]]
            r.pop("across", None)
        if owner := new_flow.get("belongs_to"):  # issue 728
            owner["field"] = maps.fields.get(owner["field"], owner["field"])
        if of := new_flow["case_code"].get("field"):  # issue 482: only with the rule it needs
            named = maps.fields.get(of, of)
            rules = new_flow.get("unique", [])
            if any(keeps_codes(r["fields"], r.get("on_clash", "refuse"), named) for r in rules):
                new_flow["case_code"]["field"] = named
            else:
                del new_flow["case_code"]["field"]
        patch.append({"op": "add", "path": "/flows/-", "value": new_flow})
    else:
        for e in new_entries:
            e["after"] = list(into.after)
        patch += [
            {"op": "add", "path": f"/flows/{target}/stages/-", "value": e} for e in new_entries
        ]

    # a region field's options are the regions of its own client (issue 508)
    regions, mine = src["org"].get("regions") or [], doc["org"].get("regions") or []
    reads = _region_fields([p["value"] for p in patch])
    theirs = reads & {maps.fields.get(k, k) for k in needs.fields}
    new_regions = regions if reads and not mine else []
    if new_regions:
        patch.append({"op": "add", "path": "/org/regions", "value": copy.deepcopy(regions)})
    elif theirs and {r["key"] for r in regions} != {r["key"] for r in mine}:
        raise Conflict(
            f"The copy reads the case's region from {', '.join(sorted(theirs))}, whose options are"
            f" the source's regions ({', '.join(r['key'] for r in regions)}); this draft's are"
            f" {', '.join(r['key'] for r in mine)}. Give both the same region keys first"
            " (set_regions), or copy without the region"
        )

    added = (
        [f"field {k}" for k in fields]
        + [f"form {k}" for k in forms]
        + [f"department {d['key']}" for d in new_depts]
        + [f"region {r['key']}" for r in new_regions]
        + [f"role {r['key']}" for r in new_roles]
        + [f"subflow {k}" for k in subflows]
        + [f"rule table {k}" for k in rules]
        + [f"limit {k}" for k in new_limits]
    )
    remaps = {
        **maps.fields,
        **maps.forms,
        **maps.subflows,
        **maps.rules,
        **maps.stages,
        **maps.tasks,
        **maps.watches,
        **maps.limits,
    }
    return Imported(patch, added, {k: v for k, v in remaps.items() if k != v}, dropped)


def _keys(doc: Doc, flow: Doc) -> list[str]:
    """Stage keys of a flow as the draft has them, sub-flow uses included."""
    return [s["key"] for s in flat_stages(doc, flow)] + [
        e["key"] for e in flow["stages"] if "use" in e
    ]


def _rename_field(field: Doc, m: _Maps) -> Doc:
    out = {k: copy.deepcopy(v) for k, v in field.items() if k not in _PUBLISH_MARKS}
    if out.get("seed_from") is not None:
        out["seed_from"] = m.fields.get(out["seed_from"], out["seed_from"])
    if out.get("default_from") is not None:
        start = out["default_from"]
        start["field"] = m.fields.get(start["field"], start["field"])
    if out.get("formula") is not None:
        out["formula"] = _sub(out["formula"], m.fields)
    for bound, name in limits_from(out.get("validate")).items():  # issue 480
        out["validate"][bound]["field"] = m.fields.get(name, name)
    for e in picks.entries(out.get("pick_from")):
        if e.get("region_from") is not None:
            e["region_from"] = m.fields.get(e["region_from"], e["region_from"])
    return out


def _rename_table(table: Doc, m: _Maps) -> Doc:
    out = copy.deepcopy(table)
    out["inputs"] = [m.fields.get(k, k) for k in out["inputs"]]
    if out.get("into") is not None:
        out["into"] = m.fields.get(out["into"], out["into"])
    return out


def _rename_role(role: Doc, m: _Maps) -> Doc:
    """A role with the fields its `sees` reads (issue 510) as the draft names them."""
    out = copy.deepcopy(role)
    sees = out.get("sees")
    if isinstance(sees, dict) and "region_from" in sees:
        sees["region_from"] = m.fields.get(sees["region_from"], sees["region_from"])
    elif isinstance(sees, dict) and "when" in sees:
        sees["when"] = _sub(sees["when"], m.fields)
    return out


def _rename_start(start: Doc, m: _Maps) -> Doc:
    out = copy.deepcopy(start)
    out["form"] = m.forms.get(out["form"], out["form"])
    for p in out["performers"]:
        _rename_performer(p, m)
    return out


_LOOK = ("theme", "accent", "backdrop")


def reset_doc(
    src: Doc, current: Doc, published: list[Doc], *, keep_look: bool
) -> tuple[Doc, list[str]]:
    """`src` as the new draft of a client with releases: every published field `src` lacks stays,
    hidden (the union over `published`, newest definition wins), and a published field whose type
    `src` changes keeps its published definition. With `keep_look` (a copy from another client)
    the look stays `current`'s: its theme, accent, background and any brand or logo key under
    `apps`.
    Returns the document and what to tell the owner."""
    doc, notes = copy.deepcopy(src), []
    union: Doc = {}
    for fields in published:
        union.update(fields)
    fields = doc.setdefault("fields", {})
    for key, published_def in union.items():
        if key not in fields:
            fields[key] = {**copy.deepcopy(published_def), "hidden": True}
        elif fields[key].get("type") != published_def.get("type"):
            fields[key] = copy.deepcopy(published_def)
            notes.append(f"kept published field {key} (type {published_def['type']})")
    if keep_look:
        mine = current.get("apps", {})
        apps = doc.setdefault("apps", {})
        for key in _LOOK:
            if key in mine:
                apps[key] = copy.deepcopy(mine[key])
            else:
                apps.pop(key, None)
        for key, value in mine.items():
            if "brand" in key or "logo" in key:
                apps[key] = copy.deepcopy(value)
        notes.append("kept this draft's look")
    return doc, notes

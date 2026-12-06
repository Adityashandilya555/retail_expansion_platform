"""`import_fragment` (#227): the patch that copies a flow or one stage, with what it needs, from
a source workflow into a draft. Pure: `plan` reads two documents and returns an RFC 6902 patch
(the caller applies it with `drafts.apply_change`, which validates the merged draft, logs it and
makes it undoable), so an invalid import changes nothing.

Copied with the pick: every task's form and the fields of those forms; the fields rules
(`route`, `skip_if`) and performers read; the departments and roles it names, only when the
draft lacks them (an existing key is reused, never remapped); a sub-flow a pick uses. An id
(stage, task, field, form, sub-flow) the draft has already with a *different* definition is
renamed `<prefix>_<id>` everywhere the copy refers to it; a field, form or sub-flow with the same
definition is reused.
"""

import copy
from dataclasses import dataclass
from typing import Any

from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_compiler.compile import IDENT
from zm_schema import flat_stages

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


@dataclass
class _Maps:
    fields: dict[str, str]
    forms: dict[str, str]
    subflows: dict[str, str]
    stages: dict[str, str]
    tasks: dict[str, str]


def _tasks(stage: Doc) -> list[Doc]:
    return [t for i in stage["tasks"] for t in i.get("parallel", [i])]


def _idents(rule: Any) -> list[str]:
    return IDENT.findall(rule) if isinstance(rule, str) else []


def _sub(rule: Any, fields: dict[str, str]) -> Any:
    if not isinstance(rule, str) or not fields:
        return rule
    return IDENT.sub(lambda m: fields.get(m.group(), m.group()), rule)


def _performers(value: Any) -> list[Doc]:
    return [p for p in value if isinstance(p, dict)] if isinstance(value, list) else []


class _Needs:
    """What a pick refers to in `src`."""

    def __init__(self, src: Doc) -> None:
        self.src = src
        self.fields: list[str] = []
        self.forms: list[str] = []
        self.departments: list[str] = []
        self.roles: list[str] = []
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
            self.department(self._roles[key].get("department"))

    def performer(self, p: Doc) -> None:
        self.department(p.get("department"))
        self.role(p.get("role"))
        self.field(p.get("from_field"))

    def audience(self, entries: Any) -> None:
        for a in entries or []:
            self.department(str(a).split(":")[0])

    def rule(self, rule: Any) -> None:
        for name in _idents(rule):
            self.field(name)
        if isinstance(rule, dict):
            self.department(rule.get("initiator_at_least", {}).get("department"))

    def form(self, key: Any) -> None:
        form = self.src.get("forms", {}).get(key)
        if form is None or key in self.forms:
            return
        self.forms.append(key)
        for s in form["sections"]:
            if s.get("hidden_below_level"):
                self.department(s["hidden_below_level"].get("department"))
            self.audience(s.get("visible_to"))
            for row in s["rows"]:
                for cell in row:
                    self.field(cell["field"])

    def stage(self, stage: Doc) -> None:
        self.department(stage.get("department"))
        for t in _tasks(stage):
            self.performer(t["performer"])
            self.form(t.get("form"))
            for key in t.get("show", []):
                self.field(key)
            for r in [t.get("skip_if"), *(r["when"] for r in t.get("route", []))]:
                self.rule(r)
            for step in (t.get("approval") or {}).get("chain", []):
                self.department(step.get("department"))

    def flow_policy(self, flow: Doc) -> None:
        for p in _performers(flow.get("repair_by")) + _performers(flow.get("correct_by")):
            self.performer(p)
        by = (flow.get("reassign") or {}).get("by")
        for p in _performers(by):
            self.performer(p)

    def close_fields(self) -> None:
        """Fields a copied field reads (`seed_from`, a computed `formula`)."""
        for key in self.fields:  # grows while it runs
            f = self.src["fields"][key]
            self.field(f.get("seed_from"))
            for name in _idents(f.get("formula")):
                self.field(name)


def _rename_stage(stage: Doc, m: _Maps, *, after: bool) -> Doc:
    """`stage` (a copy) with every id of `m` rewritten; `after` too when it names the pick's own
    stages (a flow's, a sub-flow's), not the draft's."""
    out = copy.deepcopy(stage)
    if "use" in out:
        out["use"] = m.subflows.get(out["use"], out["use"])
    out["key"] = m.stages.get(out["key"], out["key"])
    if after:
        out["after"] = [m.stages.get(k, k) for k in out.get("after", [])]
    for t in _tasks(out) if "tasks" in out else []:
        _rename_task(t, m)
    return out


def _rename_task(t: Doc, m: _Maps) -> None:
    t["id"] = m.tasks.get(t["id"], t["id"])
    if t.get("form") is not None:
        t["form"] = m.forms.get(t["form"], t["form"])
    t["show"] = [m.fields.get(k, k) for k in t.get("show", [])]
    if not t["show"]:
        t.pop("show")
    _rename_performer(t["performer"], m)
    if t.get("skip_if") is not None:
        t["skip_if"] = _sub(t["skip_if"], m.fields)
    for r in t.get("route", []):
        r["when"] = _sub(r["when"], m.fields)
        r["to"] = m.tasks.get(r["to"], r["to"])
    for o in t.get("outcomes", []):
        if o.get("to") is not None:
            o["to"] = m.tasks.get(o["to"], o["to"])
    approval = t.get("approval")
    if approval and approval.get("send_back_to") is not None:
        back = approval["send_back_to"]
        approval["send_back_to"] = (
            [m.tasks.get(k, k) for k in back] if isinstance(back, list) else m.tasks.get(back, back)
        )


def _rename_performer(p: Any, m: _Maps) -> None:
    if isinstance(p, dict) and "from_field" in p:
        p["from_field"] = m.fields.get(p["from_field"], p["from_field"])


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


def plan(doc: Doc, src: Doc, pick: Any, into: Any, prefix: str | None) -> Imported:
    """The import as a patch of `doc`. `pick` has `.flow` or `.stage` (`.flow`, `.key`); `into`
    has `.flow` and `.after`. 404 for a missing pick or target, 422 for a stage inside a sub-flow
    or an impossible `into`, 409 for ids the draft has, with no `prefix`."""
    src_subflows = src.get("subflows") or {}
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

    # the sub-flows a pick uses come with it
    used: dict[str, Doc] = {}
    for e in entries:
        if "use" in e:
            if e["use"] not in src_subflows:
                raise NotFound(f"No sub-flow '{e['use']}' to copy")
            used[e["use"]] = copy.deepcopy(src_subflows[e["use"]])

    needs = _Needs(src)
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

    # --- collisions: an id the draft has with another definition -----------------------------
    collided: list[str] = []
    have_fields, have_forms = doc.get("fields", {}), doc.get("forms", {})
    have_subs = doc.get("subflows") or {}
    maps = _Maps({}, {}, {}, {}, {})

    def taken(kind: dict[str, str], old: str) -> None:
        collided.append(old)
        kind[old] = f"{prefix}_{old}" if prefix else old

    for key in needs.fields:
        if key in have_fields and _definition(have_fields[key]) != _definition(src["fields"][key]):
            taken(maps.fields, key)
    for key in needs.forms:
        form = _rename_form(src["forms"][key], maps.fields)
        if key in have_forms and have_forms[key] != form:
            taken(maps.forms, key)
    reused: set[str] = set()
    for key, sub in used.items():
        renamed = {**sub, "stages": [_rename_stage(s, maps, after=False) for s in sub["stages"]]}
        if key in have_subs and have_subs[key] == renamed:
            reused.add(key)
        elif key in have_subs:
            taken(maps.subflows, key)
    stage_keys = {k for f in doc["flows"] for k in _keys(doc, f)}
    task_ids = {t["id"] for f in doc["flows"] for s in flat_stages(doc, f) for t in _tasks(s)}
    fresh = list(entries) + [s for k, sub in used.items() if k not in reused for s in sub["stages"]]
    for s in fresh:
        if s["key"] in stage_keys:
            taken(maps.stages, s["key"])
        for t in _tasks(s) if "tasks" in s else []:
            if t["id"] in task_ids:
                taken(maps.tasks, t["id"])
    if collided and not prefix:
        raise Conflict(f"These ids exist already: {', '.join(collided)}. Pass a prefix")
    # a generated name must be free too: an `add` would replace what is there
    existing = (
        (maps.fields, have_fields),
        (maps.forms, have_forms),
        (maps.subflows, have_subs),
        (maps.stages, stage_keys),
        (maps.tasks, task_ids),
    )
    clash = [new for kind, have in existing for new in kind.values() if new in have]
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
    new_entries = [_rename_stage(e, maps, after=pick.flow is not None) for e in entries]
    depts = [d for d in src["org"]["departments"] if d["key"] in needs.departments]
    have_depts = {d["key"] for d in doc["org"]["departments"]}
    roles = [r for r in src["org"].get("roles", []) if r["key"] in needs.roles]
    have_roles = {r["key"] for r in doc["org"].get("roles", [])}
    new_depts = [copy.deepcopy(d) for d in depts if d["key"] not in have_depts]
    new_roles = [copy.deepcopy(r) for r in roles if r["key"] not in have_roles]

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
    ):
        if values and have is None:
            patch.append({"op": "add", "path": f"/{section}", "value": values})
        else:
            for k, v in values.items():
                patch.append({"op": "add", "path": f"/{section}/{_escape(k)}", "value": v})
    if pick.flow is not None:
        new_flow = copy.deepcopy(flow)
        new_flow["key"] = into.flow
        new_flow["start"] = _rename_start(start, maps)  # type: ignore[arg-type]
        new_flow["stages"] = new_entries
        patch.append({"op": "add", "path": "/flows/-", "value": new_flow})
    else:
        for e in new_entries:
            e["after"] = list(into.after)
        patch += [
            {"op": "add", "path": f"/flows/{target}/stages/-", "value": e} for e in new_entries
        ]

    added = (
        [f"field {k}" for k in fields]
        + [f"form {k}" for k in forms]
        + [f"department {d['key']}" for d in new_depts]
        + [f"role {r['key']}" for r in new_roles]
        + [f"subflow {k}" for k in subflows]
    )
    remaps = {**maps.fields, **maps.forms, **maps.subflows, **maps.stages, **maps.tasks}
    return Imported(patch, added, {k: v for k, v in remaps.items() if k != v})


def _keys(doc: Doc, flow: Doc) -> list[str]:
    """Stage keys of a flow as the draft has them, sub-flow uses included."""
    return [s["key"] for s in flat_stages(doc, flow)] + [
        e["key"] for e in flow["stages"] if "use" in e
    ]


def _rename_field(field: Doc, m: _Maps) -> Doc:
    out = {k: copy.deepcopy(v) for k, v in field.items() if k not in _PUBLISH_MARKS}
    if out.get("seed_from") is not None:
        out["seed_from"] = m.fields.get(out["seed_from"], out["seed_from"])
    if out.get("formula") is not None:
        out["formula"] = _sub(out["formula"], m.fields)
    return out


def _rename_start(start: Doc, m: _Maps) -> Doc:
    out = copy.deepcopy(start)
    out["form"] = m.forms.get(out["form"], out["form"])
    for p in out["performers"]:
        _rename_performer(p, m)
    return out

"""The agent's tools v1 (#36, S2-04a; blueprint §10): read, org, flow, forms and checks; and
the UI tools (#39, S2-04b): pages, their blocks and the menu, which the draft's validation checks
against the layout and block manifests (catalogue.json, #37). The look (theme preset, accent) is
picked in the owner console, so no tool sets it (D19).

Each tool is a Pydantic model of its arguments, sent to Claude as a JSON schema with no extra
properties and every property required (null only where it means "none"), and a handler. The
edits' schemas are strict, but for the two taking a block's free-form props, which a strict schema
can't hold; the reads' aren't, to stay inside the API's limits. An edit's handler
is a pure function from the draft to an RFC 6902 patch: `drafts.apply_change` builds it from the
locked draft, validates the result and logs it under the tool's name, with undo. An edit names the
`draft_sha256` its last read or edit returned and is refused when the draft has changed since, so
it never overwrites a person's edit it hasn't seen. No tool publishes, migrates, manages people or
takes a client: the caller passes the ClientContext of the console's client. `call` answers
`{ok, summary, errors?}`, plus `data` for a read and `draft_sha256`, cut to a size (`truncated`);
an edit's `summary` is its change chip, and a done edit adds its `change_id` (the log row).
"""

import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal, get_args
from uuid import UUID

import jsonpatch
from jsonpointer import JsonPointer
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from zm_api import drafts, templates
from zm_api.context import ClientContext
from zm_api.errors import ApiError, Conflict, NotFound, UnprocessableContent
from zm_compiler import process_key
from zm_schema import catalogue
from zm_schema.errors import loc_to_path
from zm_schema.models import FieldType

Doc = dict[str, Any]
Patch = drafts.Patch
Result = dict[str, Any]


# --- arguments: strict schemas, every value given (null only where it means "none") -------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class _Edit(_Args):
    draft_sha256: str = Field(exclude=True)
    """The `draft_sha256` your last read or edit returned; if the draft has changed since, the
    edit is refused and you read it again."""


class NoArgs(_Args):
    pass


class TaskRef(_Args):
    task_id: str


class TaskToRemove(_Edit):
    task_id: str


class FormRef(_Args):
    form: str
    """Form key, as a task's `form` names it."""


class TemplateRef(_Edit):
    template: str
    """Template key from list_templates."""


class NewDepartment(_Edit):
    key: str
    """Short key, e.g. `legal`; it names the Operaton groups (`legal__L1`), so it never changes."""
    name: str
    levels: list[str]
    """Level names, L1 (most junior) first."""


class RenameDepartment(_Edit):
    department: str
    name: str


class NewRole(_Edit):
    key: str
    """Lowercase letters, digits and `_`, starting with a letter; it names the Operaton group
    (`role__<key>`), so it never changes."""
    name: str
    department: str | None
    """The department it sits in, shown only; null = none."""


class RoleChanges(_Edit):
    role: str
    name: str
    department: str | None
    """Null = none."""


class RoleRef(_Edit):
    role: str


class LevelIn(_Args):
    name: str
    scope: Literal["own", "department", "all"] | None
    """Which cases people at this level see (#56): `own` (they started, submitted in or have an
    open task in), `department` (own, plus every case that reached their department's stage) or
    `all`. Null keeps the level's scope as it is (a new level: `all`); set it only when asked."""


class Levels(_Edit):
    department: str
    levels: list[LevelIn]
    """Every level, L1 (most junior) first; replaces the ladder."""


class LevelPerformer(_Args):
    department: str
    level: int
    or_above: bool
    """Higher levels of the department may do it too."""


class InitiatorPerformer(_Args):
    initiator: Literal[True]
    """The person who started the case."""


class FieldPerformer(_Args):
    from_field: str
    """A user-type field filled earlier in the case."""


class RolePerformer(_Args):
    role: str
    """A role of the draft's `org.roles`: whoever holds it when the task is created."""


Performer = LevelPerformer | InitiatorPerformer | FieldPerformer | RolePerformer


class NewTask(_Args):
    id: str
    """Unique in the draft: a letter, then letters, digits or `_`."""
    name: str
    performer: Performer
    form: str | None
    """Key of the form it fills; null = none."""
    show: list[str]
    """Fields filled by earlier steps, shown read-only; empty = none."""


class NewStage(_Edit):
    flow: str
    """Flow key, from get_overview."""
    key: str
    name: str
    department: str
    after: list[str]
    """Stage keys that must finish first; empty = it starts with the case."""
    tasks: list[NewTask]
    """At least one, in order."""


StartPerformer = LevelPerformer | RolePerformer
"""Who starts a case: a level only (an initiator or a field means nothing before it exists)."""


class FirstStage(_Args):
    key: str
    name: str
    department: str
    tasks: list[NewTask]
    """At least one, in order."""


class NewFlow(_Edit):
    key: str
    name: str
    case_label: str
    case_code: str
    """e.g. `VN-{seq:4}`; must contain `{seq:N}`."""
    start_performers: list[StartPerformer]
    start_form: str
    """Key of the form that starts a case; a new key makes one titled with `case_label` that asks
    for a Title, an existing one is used as it is."""
    first_stage: FirstStage
    """A flow needs a stage to be saved; add more with add_stage."""


class FlowChanges(_Edit):
    flow: str
    name: str
    case_label: str
    case_code: str


class FlowStart(_Edit):
    flow: str
    performers: list[StartPerformer]
    form: str
    """As `start_form` of add_flow."""


class FlowRef(_Edit):
    flow: str


class StageAfter(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    after: list[str]
    """Stage keys that must all finish first (several = they run in parallel); empty = none."""


class TaskIn(_Edit):
    flow: str
    """Flow key, from get_overview."""
    stage: str
    task: NewTask
    before: str | None
    """Insert before this task of the stage; null = at its end."""


class TaskChanges(_Edit):
    task_id: str
    name: str
    performer: Performer
    form: str | None
    """Null = no form."""
    show: list[str]
    """Empty = none."""


class TaskMove(_Edit):
    task_id: str
    flow: str
    """Flow key, from get_overview."""
    stage: str
    before: str | None
    """Put it before this task of the stage; null = at its end."""


class OutcomeIn(_Args):
    id: str
    label: str
    to: str | None
    """A task of the same stage, `@close` (ends the case) or `@end`; null = the next step."""
    comment_required: bool


class Outcomes(_Edit):
    task_id: str
    outcomes: list[OutcomeIn]
    """The task's decision buttons, replacing any it has; empty = a plain submit."""


class DeptLevel(_Args):
    department: str
    level: int


class ReasonIn(_Args):
    id: str
    """Short id, e.g. `title`; stored with each rejection."""
    label: str


class ApprovalChain(_Edit):
    task_id: str
    chain: list[DeptLevel]
    """Approvers in order; empty removes the task's approval."""
    send_back_to: list[str]
    """Tasks of the same stage an approver can send it back to: [] = the task itself, one = that
    task, several = the approver picks one (#52)."""
    allow_reject: bool
    """Usually true."""
    reject_reasons: list[ReasonIn]
    """Reasons an approver picks one of when rejecting (with a comment); [] = just the comment.
    Needs allow_reject."""


class DocumentSlot(_Edit):
    task_id: str
    """The task whose form gets the slot (the task needs a form)."""
    key: str
    """New field key: lowercase letters, digits and `_`, 2 to 41 characters."""
    label: str
    accept: list[str]
    """File extensions, e.g. `["pdf", "jpg"]`."""
    max_mb: int
    """1 to 100; usually 25."""
    required: bool
    keep_versions: bool


class OptionIn(_Args):
    id: str
    label: str


class NewField(_Edit):
    key: str
    """Lowercase letters, digits and `_`, 2 to 41 characters; it never changes."""
    type: FieldType
    """From list_field_types; a document field comes from add_document_slot."""
    label: str
    required: bool
    options: list[OptionIn]
    """For select and multi_select; empty for the other types."""
    template_rows: list[str]
    """line_items: the labels a new list starts with; empty for any other type."""
    seed_from: str
    """line_items: an earlier line_items field whose rows a new list starts with; "" = none."""
    formula: str
    """computed: arithmetic over this form's number, currency, percent and computed fields, and
    `sum(<line_items field>)`, e.g. `sum(capex) * (1 + gst / 100)`; "" for any other type."""


class FieldChanges(_Edit):
    key: str
    """The field to change; its key itself never changes."""
    label: str
    options: list[OptionIn]
    """Empty = none."""
    required: bool
    template_rows: list[str]
    """line_items: the labels a new list starts with; empty for any other type."""
    seed_from: str
    """line_items: an earlier line_items field whose rows a new list starts with; "" = none
    (sending "" removes it)."""
    formula: str
    """computed: arithmetic over this form's number, currency, percent and computed fields, and
    `sum(<line_items field>)`; "" = none (sending "" removes it)."""


class FieldRef(_Edit):
    key: str


class CellIn(_Args):
    field: str
    span: int
    """Columns out of 12; 12 = the whole row."""


class SectionIn(_Args):
    key: str
    title: str
    rows: list[list[CellIn]]
    """Rows of cells; a row's spans add up to 12 at most."""
    hidden_below_level: DeptLevel | None
    """Hide the section from levels below this one; null = shown to all."""
    visible_to: list[str] | None
    """Who sees the section: `"<dept>"`, `"<dept>:<n>"` (level n or above) or `"*"`; null = all
    (sending null removes a rule the section had). Its fields drop out of the form and the case's
    values for anyone else. Never empty."""


class FormLayout(_Edit):
    form: str
    """Form key; a new key makes a new form (point a task at it with update_task)."""
    sections: list[SectionIn]


class BlockName(_Args):
    block: str
    """From list_blocks."""


class PageRef(_Args):
    page: str
    """Page key, from get_overview."""


class PageIn(_Edit):
    key: str
    """A letter, then letters, digits or `_`; an existing page's key changes that page."""
    layout: str
    """From list_layouts."""
    department: str | None
    """The department the page is for; null = none."""
    flow: str | None
    """Flow key, from get_overview; a `case` page needs one. Null = none."""
    visible_to: list[str] | None
    """Who may open the page, as a nav item's `visible_to`; null = whoever its menu items show
    to, and sending null removes a rule the page had: send its current one (get_page) to keep
    it. Never empty. Not on a `case` page (cases follow scope)."""


class NewBlock(_Edit):
    page: str
    region: str
    """A region of the page's layout that takes the block (list_layouts)."""
    block: str
    """From list_blocks."""
    props: dict[str, Any]
    """As get_block_manifest describes them; {} = the block's defaults."""
    index: int | None
    """Its place in the region, 0 first; null = at the end."""


class BlockAt(_Edit):
    page: str
    region: str
    index: int
    """The block's place in the region, 0 first, as get_page lists them."""


class BlockProps(BlockAt):
    props: dict[str, Any]
    """Every prop, as get_block_manifest describes them; replaces the old ones."""


class NavItem(_Args):
    page: str
    """Page key, from get_overview."""
    label: str
    visible_to: list[str]
    """Who sees the item: `"<dept>"` (any level), `"<dept>:<n>"` (level n or above), or `["*"]`
    for everyone."""


class Nav(_Edit):
    items: list[NavItem]
    """The whole menu, in order."""


# --- where things are in the draft --------------------------------------------------------------


def _ptr(*parts: str | int) -> str:
    return JsonPointer.from_parts(parts).path


def _index(items: list[Doc], key: str, what: str) -> int:
    keys = [x["key"] for x in items]
    if key not in keys:
        raise NotFound(f"No {what} '{key}'")
    return keys.index(key)


def _flow(doc: Doc, flow: str) -> int:
    return _index(doc["flows"], flow, "flow")


def _stage(doc: Doc, flow: str, stage: str) -> str:
    fi = _flow(doc, flow)
    return _ptr("flows", fi, "stages", _index(doc["flows"][fi]["stages"], stage, "stage"))


def _tasks(doc: Doc) -> Iterator[tuple[str, Doc]]:
    """(pointer, task) for every task of every flow."""
    for fi, flow in enumerate(doc["flows"]):
        for si, stage in enumerate(flow["stages"]):
            for i, item in enumerate(stage["tasks"]):
                at = _ptr("flows", fi, "stages", si, "tasks", i)
                if "parallel" in item:
                    yield from ((f"{at}/parallel/{j}", t) for j, t in enumerate(item["parallel"]))
                else:
                    yield at, item


def _task(doc: Doc, task_id: str) -> tuple[str, Doc]:
    found = next(((at, t) for at, t in _tasks(doc) if t["id"] == task_id), None)
    if found is None:
        raise NotFound(f"No task '{task_id}'")
    return found


def _department(doc: Doc, key: str) -> str:
    return _ptr("org", "departments", _index(doc["org"]["departments"], key, "department"))


def _role_uses(doc: Doc) -> dict[str, list[str]]:
    """Role key -> `start of <flow>` / `task <id>`, as `semantics.roles_used`, on the doc dict."""
    out: dict[str, list[str]] = {}
    for flow in doc["flows"]:
        for p in flow["start"]["performers"]:
            if "role" in p:
                out.setdefault(p["role"], []).append(f"start of {flow['key']}")
    for _, t in _tasks(doc):
        if "role" in t["performer"]:
            out.setdefault(t["performer"]["role"], []).append(f"task {t['id']}")
    return out


def _role(doc: Doc, key: str) -> str:
    return _ptr("org", "roles", _index(doc["org"].get("roles", []), key, "role"))


def _field(doc: Doc, key: str) -> str:
    if key not in doc.get("fields", {}):
        raise NotFound(f"No field '{key}'")
    return _ptr("fields", key)


def _form(doc: Doc, key: str) -> Doc:
    if key not in doc.get("forms", {}):
        raise NotFound(f"No form '{key}'")
    return doc["forms"][key]


def _page(doc: Doc, key: str) -> tuple[int, Doc]:
    pages = doc.get("apps", {}).get("pages", [])
    i = _index(pages, key, "page")
    return i, pages[i]


def _block(doc: Doc, a: BlockAt) -> str:
    i, page = _page(doc, a.page)
    if not 0 <= a.index < len(page.get("regions", {}).get(a.region, [])):
        raise NotFound(f"No block {a.index} in region '{a.region}' of page '{a.page}'")
    return _ptr("apps", "pages", i, "regions", a.region, a.index)


def _insert_at(doc: Doc, flow: str, stage: str, before: str | None) -> str:
    """Where a task goes: before `before`, a task of the stage, else at the stage's end."""
    at = _stage(doc, flow, stage)
    if before is None:
        return f"{at}/tasks/-"
    path, _ = _task(doc, before)
    if not path.startswith(f"{at}/tasks/"):
        raise NotFound(f"No task '{before}' in stage '{stage}'")
    return path


def _take(doc: Doc, task_id: str) -> Patch:
    """Takes a task out of its stage; a parallel group left with one task becomes that task."""
    path, _ = _task(doc, task_id)
    group, _, j = path.rpartition("/parallel/")
    siblings = JsonPointer(group).resolve(doc)["parallel"] if group else []
    if len(siblings) == 2:
        return [{"op": "replace", "path": group, "value": siblings[1 - int(j)]}]
    return [{"op": "remove", "path": path}]


def _new_field(doc: Doc, key: str, field: Doc) -> Patch:
    if key in doc.get("fields", {}):
        raise Conflict(f"Field '{key}' already exists (a key is never reused, even when hidden)")
    return [{"op": "add", "path": _ptr("fields", key), "value": field}]


def _levels(names: list[str]) -> list[Doc]:
    return [{"n": n, "name": name} for n, name in enumerate(names, 1)]


def _set(at: str, current: Doc, values: Doc) -> Patch:
    """`add` (sets a member, whether there or not) for each value; a null or empty one removes
    the member, if it is there."""
    return [
        {"op": "add", "path": f"{at}/{k}", "value": v}
        if v not in (None, [])
        else {"op": "remove", "path": f"{at}/{k}"}
        for k, v in values.items()
        if v not in (None, []) or k in current
    ]


# --- edits: draft -> patch (pure) ----------------------------------------------------------------


def load_template(doc: Doc, a: TemplateRef) -> Patch:
    found = {t.key: t.workflow for t in templates.load_templates()}
    if a.template not in found:
        raise NotFound(f"No template '{a.template}'")
    if doc not in found.values():
        raise Conflict("The draft has work in it: a template only replaces an unchanged template")
    return [{"op": "replace", "path": "", "value": found[a.template]}]


def add_department(doc: Doc, a: NewDepartment) -> Patch:
    value = {"key": a.key, "name": a.name, "levels": _levels(a.levels)}
    return [{"op": "add", "path": "/org/departments/-", "value": value}]


def update_department(doc: Doc, a: RenameDepartment) -> Patch:
    return [{"op": "replace", "path": f"{_department(doc, a.department)}/name", "value": a.name}]


def add_role(doc: Doc, a: NewRole) -> Patch:
    roles = doc["org"].get("roles", [])
    if any(r["key"] == a.key for r in roles):
        raise Conflict(f"Role '{a.key}' already exists")
    value = {
        "key": a.key,
        "name": a.name,
        **({} if a.department is None else {"department": a.department}),
    }
    if "roles" in doc["org"]:
        return [{"op": "add", "path": "/org/roles/-", "value": value}]
    return [{"op": "add", "path": "/org/roles", "value": [value]}]


def update_role(doc: Doc, a: RoleChanges) -> Patch:
    at = _role(doc, a.role)
    current = JsonPointer(at).resolve(doc)
    return [
        {"op": "replace", "path": f"{at}/name", "value": a.name},
        *_set(at, current, {"department": a.department}),
    ]


def remove_role(doc: Doc, a: RoleRef) -> Patch:
    at = _role(doc, a.role)
    if used := _role_uses(doc).get(a.role):
        raise Conflict(f"Role '{a.role}' is used by: {', '.join(used)}")
    return [{"op": "remove", "path": at}]


def set_levels(doc: Doc, a: Levels) -> Patch:
    at = _department(doc, a.department)
    dept = next(d for d in doc["org"]["departments"] if d["key"] == a.department)
    # a null scope keeps the level's own, found by its name (a level inserted or removed shifts
    # the numbers), by its number only when it is renamed in place. Memberships hold a number, so
    # an implicit scope is never wider than the one that number had: inserting a level below
    # `own` must not hand its members `all`. Only a scope the owner gave widens anything.
    by_name = {lv["name"]: lv.get("scope", "all") for lv in dept["levels"]}
    by_n = {lv["n"]: lv.get("scope", "all") for lv in dept["levels"]}
    renamed_in_place = len(a.levels) == len(dept["levels"])
    width = {"own": 0, "department": 1, "all": 2}
    levels = []
    for n, lv in enumerate(a.levels, 1):
        if lv.scope is not None:
            scope = lv.scope
        else:
            if lv.name in by_name:
                scope = by_name[lv.name]
            elif renamed_in_place:
                scope = by_n.get(n, "all")
            else:
                scope = "all"  # a new level
            if n in by_n and width[by_n[n]] < width[scope]:
                scope = by_n[n]
        levels.append({"n": n, "name": lv.name, **({} if scope == "all" else {"scope": scope})})
    return [{"op": "replace", "path": f"{at}/levels", "value": levels}]


def add_stage(doc: Doc, a: NewStage) -> Patch:
    value = a.model_dump(exclude={"flow"}, exclude_none=True)
    return [{"op": "add", "path": _ptr("flows", _flow(doc, a.flow), "stages", "-"), "value": value}]


def _start_form(doc: Doc, form: str, label: str) -> Patch:
    """What makes the start form `form` exist: nothing if it does; else a one-row form asking for
    a Title (the field added too, unless the draft has one)."""
    if form in doc.get("forms", {}):
        return []
    title = {"type": "text", "label": "Title", "required": True}
    new = [] if "title" in doc.get("fields", {}) else _new_field(doc, "title", title)
    value = {"sections": [{"key": "main", "title": label, "rows": [[{"field": "title"}]]}]}
    return [*new, {"op": "add", "path": _ptr("forms", form), "value": value}]


def add_flow(doc: Doc, a: NewFlow) -> Patch:
    if a.key in [f["key"] for f in doc["flows"]]:
        raise Conflict(f"Flow '{a.key}' already exists")
    flow = {
        "key": a.key,
        "name": a.name,
        "case_label": a.case_label,
        "case_code": {"pattern": a.case_code},
        "start": {
            "performers": [p.model_dump() for p in a.start_performers],
            "form": a.start_form,
        },
        "stages": [a.first_stage.model_dump(exclude_none=True)],
    }
    form = _start_form(doc, a.start_form, a.case_label)
    return [*form, {"op": "add", "path": "/flows/-", "value": flow}]


def update_flow(doc: Doc, a: FlowChanges) -> Patch:
    at = _ptr("flows", _flow(doc, a.flow))
    return [
        {"op": "replace", "path": f"{at}/name", "value": a.name},
        {"op": "replace", "path": f"{at}/case_label", "value": a.case_label},
        {"op": "replace", "path": f"{at}/case_code", "value": {"pattern": a.case_code}},
    ]


def set_flow_start(doc: Doc, a: FlowStart) -> Patch:
    i = _flow(doc, a.flow)
    start = {"performers": [p.model_dump() for p in a.performers], "form": a.form}
    form = _start_form(doc, a.form, doc["flows"][i]["case_label"])
    return [*form, {"op": "replace", "path": _ptr("flows", i, "start"), "value": start}]


def _kpis_going(doc: Doc, flow: str) -> list[tuple[int, Doc]]:
    """(index, kpi) of the KPIs measuring a stage only `flow` has: validation checks a KPI's
    stages against every flow's, so removing the flow would leave them unknown."""
    keep = {s["key"] for f in doc["flows"] if f["key"] != flow for s in f["stages"]}
    gone = {s["key"] for f in doc["flows"] if f["key"] == flow for s in f["stages"]} - keep
    return [
        (n, k) for n, k in enumerate(doc.get("kpis", [])) if {k.get("from"), k.get("to")} & gone
    ]


def remove_flow(doc: Doc, a: FlowRef) -> Patch:
    """The flow, every page bound to it (case or standard; no `remove_page` could clear one left
    behind) and their menu items; each list's removes run last index first so the pointers hold."""
    i = _flow(doc, a.flow)
    apps = doc.get("apps", {})
    pages = [(n, p["key"]) for n, p in enumerate(apps.get("pages", [])) if p.get("flow") == a.flow]
    gone = {key for _, key in pages}
    nav = [n for n, item in enumerate(apps.get("nav", [])) if item["page"] in gone]
    kpis = _kpis_going(doc, a.flow)
    return [
        *({"op": "remove", "path": _ptr("kpis", n)} for n, _ in reversed(kpis)),
        *({"op": "remove", "path": _ptr("apps", "nav", n)} for n in reversed(nav)),
        *({"op": "remove", "path": _ptr("apps", "pages", n)} for n, _ in reversed(pages)),
        {"op": "remove", "path": _ptr("flows", i)},
    ]


def set_after(doc: Doc, a: StageAfter) -> Patch:
    return [{"op": "add", "path": f"{_stage(doc, a.flow, a.stage)}/after", "value": a.after}]


def add_task(doc: Doc, a: TaskIn) -> Patch:
    value = a.task.model_dump(exclude_none=True)
    return [{"op": "add", "path": _insert_at(doc, a.flow, a.stage, a.before), "value": value}]


def update_task(doc: Doc, a: TaskChanges) -> Patch:
    at, task = _task(doc, a.task_id)
    return _set(at, task, a.model_dump(exclude={"task_id"}))


def move_task(doc: Doc, a: TaskMove) -> Patch:
    _, task = _task(doc, a.task_id)
    out = _take(doc, a.task_id)
    at = _insert_at(jsonpatch.apply_patch(doc, out), a.flow, a.stage, a.before)
    return [*out, {"op": "add", "path": at, "value": task}]


def remove_task(doc: Doc, a: TaskRef) -> Patch:
    return _take(doc, a.task_id)


def set_outcomes(doc: Doc, a: Outcomes) -> Patch:
    value = a.model_dump(exclude_none=True)["outcomes"]
    return [{"op": "add", "path": f"{_task(doc, a.task_id)[0]}/outcomes", "value": value}]


def set_approval_chain(doc: Doc, a: ApprovalChain) -> Patch:
    at, task = _task(doc, a.task_id)
    if a.chain:
        value = a.model_dump(exclude={"task_id", "send_back_to", "reject_reasons"})
        if len(a.send_back_to) == 1:
            value["send_back_to"] = a.send_back_to[0]
        elif a.send_back_to:
            value["send_back_to"] = a.send_back_to
        if a.reject_reasons:
            for x in a.reject_reasons:  # as zm_schema's Option (the strict schema can't say it)
                if not 1 <= len(x.id) <= 80 or not 1 <= len(x.label) <= 200:
                    raise UnprocessableContent(
                        "A reason needs an id of 1-80 and a label of 1-200 characters"
                    )
            value["reject_reasons"] = [x.model_dump() for x in a.reject_reasons]
        return [{"op": "add", "path": f"{at}/approval", "value": value}]
    return [{"op": "remove", "path": f"{at}/approval"}] if "approval" in task else []


def add_document_slot(doc: Doc, a: DocumentSlot) -> Patch:
    _, task = _task(doc, a.task_id)
    if task.get("form") is None:
        raise UnprocessableContent(
            f"Task '{a.task_id}' has no form: arrange one, then set it with update_task"
        )
    rule = a.model_dump(include={"accept", "max_mb", "keep_versions"})
    field = {"type": "document", "label": a.label, "required": a.required, "document": rule}
    last = len(_form(doc, task["form"])["sections"]) - 1
    row = _ptr("forms", task["form"], "sections", last, "rows", "-")
    return [*_new_field(doc, a.key, field), {"op": "add", "path": row, "value": [{"field": a.key}]}]


def add_field(doc: Doc, a: NewField) -> Patch:
    field = a.model_dump(exclude={"key"})
    for empty in ("options", "template_rows", "seed_from", "formula"):
        if not field[empty]:
            del field[empty]
    return _new_field(doc, a.key, field)


def update_field(doc: Doc, a: FieldChanges) -> Patch:
    values = a.model_dump(exclude={"key"})
    for unset in ("seed_from", "formula"):  # "" = none: removed, never stored empty
        values[unset] = values[unset] or None
    return _set(_field(doc, a.key), doc["fields"][a.key], values)


def remove_field(doc: Doc, a: FieldRef) -> Patch:
    """Hides it from new forms (S2-25): the key and stored values stay."""
    return [{"op": "add", "path": f"{_field(doc, a.key)}/hidden", "value": True}]


def arrange_form(doc: Doc, a: FormLayout) -> Patch:
    for section in a.sections:
        _no_empty_audience(section.visible_to, f"Section {section.key}")
    value = a.model_dump(include={"sections"}, exclude_none=True)
    return [{"op": "add", "path": _ptr("forms", a.form), "value": value}]


# ponytail: these take a draft's `apps.pages`/`nav` and a page's `regions` as there (every
# template has them); without them a change is refused as "the patch doesn't apply".
def _no_empty_audience(visible_to: list[str] | None, what: str) -> None:
    # an empty list would be dropped as "no rule" (everyone): refuse it rather than widen access
    if visible_to == []:
        raise UnprocessableContent(f"{what}: visible_to can't be empty; null shows it to everyone")


def set_page(doc: Doc, a: PageIn) -> Patch:
    _no_empty_audience(a.visible_to, f"Page {a.key}")
    if a.key not in [p["key"] for p in doc.get("apps", {}).get("pages", [])]:
        page = {**a.model_dump(exclude_none=True), "regions": {}}
        return [{"op": "add", "path": "/apps/pages/-", "value": page}]
    i, page = _page(doc, a.key)
    return _set(_ptr("apps", "pages", i), page, a.model_dump(exclude={"key"}))


def place_block(doc: Doc, a: NewBlock) -> Patch:
    i, page = _page(doc, a.page)
    placed = [*page.get("regions", {}).get(a.region, [])]
    at = len(placed) if a.index is None else a.index
    if not 0 <= at <= len(placed):
        raise NotFound(f"No position {a.index} in region '{a.region}' of page '{a.page}'")
    placed.insert(at, {"block": a.block, "props": a.props})
    return [{"op": "add", "path": _ptr("apps", "pages", i, "regions", a.region), "value": placed}]


def update_block(doc: Doc, a: BlockProps) -> Patch:
    return [{"op": "add", "path": f"{_block(doc, a)}/props", "value": a.props}]


def remove_block(doc: Doc, a: BlockAt) -> Patch:
    return [{"op": "remove", "path": _block(doc, a)}]


def set_nav(doc: Doc, a: Nav) -> Patch:
    return [{"op": "add", "path": "/apps/nav", "value": a.model_dump()["items"]}]


# --- reads ---------------------------------------------------------------------------------------


async def _draft(ctx: ClientContext) -> tuple[Doc, str]:
    """The draft and the sha256 an edit names to say it read this one."""
    async with ctx.db.connect() as conn:
        return await drafts.read(conn)


def overview(doc: Doc) -> Doc:
    """The pages without their blocks and the menu, first so that a cut overview still names
    them; departments, every flow's stages and tasks, and the fields. get_page, get_task and
    get_form then open them."""

    def brief(t: Doc) -> Doc:
        return {"id": t["id"], "name": t["name"]}

    uses = _role_uses(doc)
    return {
        "pages": [
            {k: v for k, v in p.items() if k != "regions"}
            for p in doc.get("apps", {}).get("pages", [])
        ],
        "nav": doc.get("apps", {}).get("nav", []),
        "departments": [
            {"key": d["key"], "name": d["name"], "levels": [lv["name"] for lv in d["levels"]]}
            for d in doc["org"]["departments"]
        ],
        "roles": [{**r, "used_by": uses.get(r["key"], [])} for r in doc["org"].get("roles", [])],
        "flows": [
            {
                "key": f["key"],
                "name": f["name"],
                "case_label": f["case_label"],
                "case_code": f["case_code"]["pattern"],
                "starters": [
                    f"{p['department']} L{p['level']}{'+' if p.get('or_above') else ''}"
                    if "department" in p
                    else json.dumps(p, separators=(",", ":"))
                    for p in f["start"]["performers"]
                ],
                "stages": [
                    {
                        "key": s["key"],
                        "name": s["name"],
                        "department": s["department"],
                        "after": s.get("after", []),
                        "tasks": [
                            {"parallel": [brief(t) for t in i["parallel"]]}
                            if "parallel" in i
                            else brief(i)
                            for i in s["tasks"]
                        ],
                    }
                    for s in f["stages"]
                ],
            }
            for f in doc["flows"]
        ],
        "fields": {
            k: {x: f[x] for x in ("type", "label", "hidden") if x in f}
            for k, f in doc.get("fields", {}).items()
        },
        "forms": sorted(doc.get("forms", {})),
    }


def _ok(summary: str, data: Any, **more: Any) -> Result:
    return {"ok": True, "summary": summary, "data": data, **more}


async def get_overview(ctx: ClientContext, _: NoArgs) -> Result:
    doc, sha = await _draft(ctx)
    return _ok("The draft", overview(doc), draft_sha256=sha)


async def get_task(ctx: ClientContext, a: TaskRef) -> Result:
    doc, sha = await _draft(ctx)
    return _ok(f"Task {a.task_id}", _task(doc, a.task_id)[1], draft_sha256=sha)


async def get_form(ctx: ClientContext, a: FormRef) -> Result:
    doc, sha = await _draft(ctx)
    form = _form(doc, a.form)
    used = {c["field"] for s in form["sections"] for row in s["rows"] for c in row}
    fields = {k: f for k, f in doc.get("fields", {}).items() if k in used}
    return _ok(f"Form {a.form}", {"form": form, "fields": fields}, draft_sha256=sha)


async def get_page(ctx: ClientContext, a: PageRef) -> Result:
    doc, sha = await _draft(ctx)
    return _ok(f"Page {a.page}", _page(doc, a.page)[1], draft_sha256=sha)


async def list_field_types(_ctx: ClientContext, _: NoArgs) -> Result:
    types = [{"type": t, "v1_renders": t in drafts.FILLABLE} for t in get_args(FieldType)]
    return _ok("Field types", types)


async def list_templates(_ctx: ClientContext, _: NoArgs) -> Result:
    found = [{"key": t.key, "name": t.name} for t in templates.load_templates()]
    return _ok("Templates", found)


def _newest(versions: Doc) -> Doc:
    """A block's newest manifest: a page names no version, and the shell draws the newest."""
    return max(versions.values(), key=lambda m: m["version"])


def _goes_in(block: str) -> Doc:
    """`{layout: [region]}`: where a page takes the block, by each layout's `allowed_blocks`, as
    validation reads them (a manifest's own `regions` name no layout, and only its version's)."""
    return {
        name: found
        for name, layout in catalogue.load()["layouts"].items()
        if (found := [r["key"] for r in layout["regions"] if block in r["allowed_blocks"]])
    }


async def list_layouts(_ctx: ClientContext, _: NoArgs) -> Result:
    return _ok("Layouts", list(catalogue.load()["layouts"].values()))


async def list_blocks(_ctx: ClientContext, _: NoArgs) -> Result:
    found = [
        {
            "name": name,
            "versions": sorted(m["version"] for m in versions.values()),
            "description": _newest(versions)["description"],
            "goes_in": _goes_in(name),
        }
        for name, versions in catalogue.load()["blocks"].items()
    ]
    return _ok("Blocks", found)


async def get_block_manifest(_ctx: ClientContext, a: BlockName) -> Result:
    versions = catalogue.load()["blocks"].get(a.block)
    if not versions:
        raise NotFound(f"No block '{a.block}'")
    manifest = {k: v for k, v in _newest(versions).items() if k != "regions"}
    return _ok(f"Block {a.block}", {**manifest, "goes_in": _goes_in(a.block)})


async def validate_draft(ctx: ClientContext, _: NoArgs) -> Result:
    errors = await drafts.validate_draft(ctx)
    if not errors:
        return {"ok": True, "summary": "The draft is valid"}
    found = [e.model_dump() for e in errors]
    return {"ok": False, "summary": f"{len(errors)} problems in the draft", "errors": found}


async def diff_vs_live(ctx: ClientContext, _: NoArgs) -> Result:
    found = await drafts.diff_vs_live(ctx)
    return _ok("The draft against the live release", found.model_dump())


async def _no_open_cases(ctx: ClientContext, a: FlowRef) -> str:
    n = await ctx.operaton.count_instances(process_key(ctx.client.slug, a.flow))
    if n:
        raise Conflict(f"Flow '{a.flow}' has {n} open cases; remove it once they close")
    doc = (await _draft(ctx))[0]
    gone = doc["flows"][_flow(doc, a.flow)]
    rest = {"flows": [f for f in doc["flows"] if f is not gone]}
    used = {f["start"]["form"] for f in rest["flows"]} | {
        t["form"] for _, t in _tasks(rest) if t.get("form")
    }
    forms = {gone["start"]["form"]} | {
        t["form"] for _, t in _tasks({"flows": [gone]}) if t.get("form")
    }
    unused = sorted(forms - used)
    placed = {  # fields a remaining form places or a remaining task shows
        c["field"]
        for k, form in doc.get("forms", {}).items()
        if k not in unused
        for s in form["sections"]
        for row in s["rows"]
        for c in row
    } | {x for _, t in _tasks(rest) for x in t.get("show", [])}
    fields = sorted(
        {
            c["field"]
            for k in unused
            for s in doc["forms"][k]["sections"]
            for row in s["rows"]
            for c in row
        }
        - placed
    )
    notes = [f"forms {', '.join(unused)}"] if unused else []
    if fields:
        notes.append(
            f"fields {', '.join(fields)} (not placed on any remaining form or shown by a task)"
        )
    parts = [f"Left unused (not removed): {'; '.join(notes)}"] if unused else []
    if kpis := ", ".join(k["key"] for _, k in _kpis_going(doc, a.flow)):
        parts.append(f"Removed KPIs on its stages: {kpis}")
    return ". " + ". ".join(parts) if parts else ""


# --- the registry --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    description: str
    args: type[BaseModel]
    edit: Callable[[Doc, Any], Patch] | None = None
    """Builds the patch from the locked draft."""
    summary: Callable[[Any], str] = lambda _: ""
    """The change chip."""
    read: Callable[[ClientContext, Any], Awaitable[Result]] | None = None
    strict: bool = True
    """False for an edit taking a block's props, or for one past the API's cap of 20 strict tools:
    both are validated in `_call` (and the draft's validation checks a block's props against its
    manifest)."""
    check: Callable[[ClientContext, Any], Awaitable[str]] | None = None
    """Before an edit, once its arguments are valid: raises an ApiError to refuse; else returns a
    note appended to the result's summary ("" = none). A read ignores it."""


TOOLS: dict[str, Tool] = {
    # read
    "get_overview": Tool(
        "The draft at a glance: the pages (layout, department, flow; get_page has their blocks),"
        " the menu, departments and levels, each flow's stages (department, `after`) with their"
        " tasks, every field's type and label, and the form keys.",
        NoArgs,
        read=get_overview,
    ),
    "get_task": Tool("One task as the draft holds it.", TaskRef, read=get_task),
    "get_form": Tool(
        "One form: its sections, rows and cells, and the definitions of the fields on it.",
        FormRef,
        read=get_form,
    ),
    "list_field_types": Tool(
        "The field types a field can have (the §09 catalogue; no other type exists), each with"
        " whether the app can fill it yet.",
        NoArgs,
        read=list_field_types,
    ),
    "list_templates": Tool(
        "The starter templates load_template takes.", NoArgs, read=list_templates
    ),
    "load_template": Tool(
        "Replace the draft with a starter template. Only while the draft is still an unchanged"
        " template.",
        TemplateRef,
        edit=load_template,
        summary=lambda a: f"Loaded template: {a.template}",
    ),
    # org
    "add_department": Tool(
        "Add a department with its level ladder.",
        NewDepartment,
        edit=add_department,
        summary=lambda a: f"Added department: {a.name}",
    ),
    "update_department": Tool(
        "Rename a department (its key stays).",
        RenameDepartment,
        edit=update_department,
        summary=lambda a: f"Renamed department {a.department}: {a.name}",
    ),
    "add_role": Tool(
        "Add a role: a named position (e.g. CFO) a task can be given to. People are assigned to"
        " roles on People by the client admin, never here.",
        NewRole,
        edit=add_role,
        summary=lambda a: f"Added role: {a.name}",
        strict=False,
    ),
    "update_role": Tool(
        "Set a role's name and department, both of them (its key stays); a null department"
        " clears it.",
        RoleChanges,
        edit=update_role,
        summary=lambda a: f"Updated role: {a.role}",
        strict=False,
    ),
    "remove_role": Tool(
        "Remove a role no task or flow start uses.",
        RoleRef,
        edit=remove_role,
        summary=lambda a: f"Removed role: {a.role}",
        strict=False,
    ),
    "set_levels": Tool(
        "Replace a department's level ladder: each level's name and which cases it sees.",
        Levels,
        edit=set_levels,
        summary=lambda a: f"Levels of {a.department}: {', '.join(lv.name for lv in a.levels)}",
    ),
    # flow
    "add_stage": Tool(
        "Add a stage to a flow, with its first tasks.",
        NewStage,
        edit=add_stage,
        summary=lambda a: f"Added stage: {a.name}",
    ),
    "add_flow": Tool(
        "Add a flow (its own kind of case, case code and starters) with its first stage; add more"
        " with add_stage.",
        NewFlow,
        edit=add_flow,
        summary=lambda a: (
            f'Added flow: {a.name}. Add its case page: set_page with layout "case"'
            f' and flow "{a.key}"'
        ),
        strict=False,
    ),
    "update_flow": Tool(
        "Set a flow's name, case label and case code, all of them (start from get_overview).",
        FlowChanges,
        edit=update_flow,
        summary=lambda a: (
            f"Updated flow: {a.flow} (a new case code applies to cases started after the next"
            " publish)"
        ),
        strict=False,
    ),
    "set_flow_start": Tool(
        "Set who starts a flow's cases (levels of a department) and the form they fill.",
        FlowStart,
        edit=set_flow_start,
        summary=lambda a: (
            f"{a.flow} is started by: "
            + ", ".join(
                f"{p.department} L{p.level}{'+' if p.or_above else ''}" for p in a.performers
            )
            + f" with form {a.form}"
        ),
        strict=False,
    ),
    "remove_flow": Tool(
        "Remove a flow, its stages, tasks, every page bound to the flow (case or standard) and"
        " their menu items, and the KPIs measuring its stages; refused while it has open cases."
        " Confirm with the owner first.",
        FlowRef,
        edit=remove_flow,
        summary=lambda a: f"Removed flow: {a.flow}",
        check=_no_open_cases,
        strict=False,
    ),
    "set_after": Tool(
        "Set which stages must finish before a stage starts.",
        StageAfter,
        edit=set_after,
        summary=lambda a: f"{a.stage} starts after: {', '.join(a.after) or 'the start'}",
    ),
    "add_task": Tool(
        "Add a task to a stage.",
        TaskIn,
        edit=add_task,
        summary=lambda a: f"Added task: {a.task.name}",
    ),
    "update_task": Tool(
        "Set a task's name, performer, form and shown fields, all of them (start from get_task):"
        " a null form or empty show clears it. The id never changes.",
        TaskChanges,
        edit=update_task,
        summary=lambda a: f"Updated task: {a.task_id}",
    ),
    "move_task": Tool(
        "Move a task within its stage or to another one.",
        TaskMove,
        edit=move_task,
        summary=lambda a: f"Moved {a.task_id} to {a.stage}",
    ),
    "remove_task": Tool(
        "Remove a task from its stage.",
        TaskToRemove,
        edit=remove_task,
        summary=lambda a: f"Removed task: {a.task_id}",
    ),
    "set_outcomes": Tool(
        "Set a task's decision buttons and where each one leads.",
        Outcomes,
        edit=set_outcomes,
        summary=lambda a: (
            f"Outcomes of {a.task_id}: " + (", ".join(o.label for o in a.outcomes) or "submit")
        ),
    ),
    "set_approval_chain": Tool(
        "Set the levels that approve a task, in order; each can approve, reject or send back.",
        ApprovalChain,
        edit=set_approval_chain,
        summary=lambda a: (
            f"Approval of {a.task_id}: "
            + (" → ".join(f"{c.department} L{c.level}" for c in a.chain) or "none")
        ),
    ),
    "add_document_slot": Tool(
        "Ask for a file at a task: a new document field with its rule, added as a row at the end"
        " of the task's form.",
        DocumentSlot,
        edit=add_document_slot,
        summary=lambda a: f"Added: {a.label}",
    ),
    # forms
    "add_field": Tool(
        "Define a new field; place it on a form with arrange_form.",
        NewField,
        edit=add_field,
        summary=lambda a: f"Added: {a.label}",
    ),
    "update_field": Tool(
        "Set a field's label, options and whether it is required, all of them (start from"
        " get_form): empty options clears them. Its key and type never change.",
        FieldChanges,
        edit=update_field,
        summary=lambda a: f"Updated field: {a.key}",
    ),
    "remove_field": Tool(
        "Hide a field from new forms; its key and the values already stored stay.",
        FieldRef,
        edit=remove_field,
        summary=lambda a: f"Hid field: {a.key}",
    ),
    "arrange_form": Tool(
        "Lay out a form on the 12-column grid: its sections, rows and cells, replacing the old"
        " layout.",
        FormLayout,
        edit=arrange_form,
        summary=lambda a: f"Arranged form: {a.form}",
    ),
    # pages, blocks and the menu, from the layout and block manifests
    "list_layouts": Tool(
        "The page layouts: their regions, the blocks each region takes (and at most how many),"
        " and what a page of the layout needs (`requires`).",
        NoArgs,
        read=list_layouts,
    ),
    "list_blocks": Tool(
        "The blocks a page can show: what each is and where it goes (`goes_in`: each layout's"
        " regions that take it); get_block_manifest gives its props.",
        NoArgs,
        read=list_blocks,
    ),
    "get_block_manifest": Tool(
        "One block's manifest: what it shows, where it goes (`goes_in`, as list_blocks) and the"
        " JSON Schema of its props.",
        BlockName,
        read=get_block_manifest,
    ),
    "get_page": Tool(
        "One page as the draft holds it: its layout, department and flow, and each region's"
        " blocks in order (0 first) with their props.",
        PageRef,
        read=get_page,
    ),
    "set_page": Tool(
        "Add a page, or set a page's layout, department and flow, all of them (start from"
        " get_overview): a null one clears it. Its blocks stay.",
        PageIn,
        edit=set_page,
        summary=lambda a: f"Page {a.key}: {a.layout}",
    ),
    "place_block": Tool(
        "Put a block, with its props, in a region of a page.",
        NewBlock,
        edit=place_block,
        summary=lambda a: f"Placed {a.block} on {a.page}",
        strict=False,
    ),
    "update_block": Tool(
        "Set a placed block's props, all of them (start from get_page).",
        BlockProps,
        edit=update_block,
        summary=lambda a: f"Updated a block on {a.page}",
        strict=False,
    ),
    "remove_block": Tool(
        "Take a block off a page.",
        BlockAt,
        edit=remove_block,
        summary=lambda a: f"Removed a block from {a.page}",
    ),
    "set_nav": Tool(
        "Set the app's menu, replacing it: the pages it opens, in order, and who sees each.",
        Nav,
        edit=set_nav,
        summary=lambda a: "Menu: " + (", ".join(i.label for i in a.items) or "empty"),
    ),
    # checks
    "validate_draft": Tool(
        "Every problem in the draft, each with its path; ok when there is none.",
        NoArgs,
        read=validate_draft,
    ),
    "diff_vs_live": Tool(
        "What publishing the draft would change against the live release.",
        NoArgs,
        read=diff_vs_live,
    ),
}


def definitions() -> list[Doc]:
    """The tools as the Messages API takes them. Only the edits are strict (but those taking a
    block's props): Anthropic caps strict tools and their union and optional parameters per
    request (test_tools checks the totals), and every call is validated here anyway."""
    return [
        {
            "name": name,
            "description": t.description,
            "input_schema": t.args.model_json_schema(),
            "strict": t.edit is not None and t.strict,
        }
        for name, t in TOOLS.items()
    ]


MAX_DATA = 40_000
"""Characters of JSON a result's `data` keeps (about 10k tokens; Matrix Retail's overview is a
quarter of it); past it, `data` is that much of its JSON text."""
MAX_ERRORS = 50


def _fit(result: Result) -> Result:
    """`result` cut to MAX_DATA and MAX_ERRORS, with `truncated` when it was."""
    if len(result.get("errors", [])) > MAX_ERRORS:
        result = {**result, "errors": result["errors"][:MAX_ERRORS], "truncated": True}
    if "data" in result and len(found := json.dumps(result["data"])) > MAX_DATA:
        # no sha for a read the agent couldn't see whole: an edit needs one of a full read
        result = {k: v for k, v in result.items() if k != "draft_sha256"}
        result = {**result, "data": found[:MAX_DATA], "truncated": True}
        cut = "(cut: read the parts with get_task, get_form or get_page)"
        result["summary"] = f"{result.get('summary', '')} {cut}".strip()
    return result


async def call(
    ctx: ClientContext,
    author: UUID,
    name: str,
    args: Any,
    conversation_id: UUID | None = None,
    change_request_id: UUID | None = None,
    via: str | None = None,
) -> Result:
    """Run one tool call for `ctx`'s client; every refusal comes back as `ok: false`. A read of
    the draft and a done edit answer the draft's `draft_sha256`, which the next edit names. An
    edit is logged with the conversation and, when it applies one, the change request (#46);
    `via` (e.g. `mcp`, #179) logs it as `<via>:<tool>`."""
    return _fit(await _call(ctx, author, name, args, conversation_id, change_request_id, via))


async def _call(
    ctx: ClientContext,
    author: UUID,
    name: str,
    args: Any,
    conversation_id: UUID | None,
    change_request_id: UUID | None = None,
    via: str | None = None,
) -> Result:
    tool = TOOLS.get(name)
    if tool is None:
        return {"ok": False, "summary": f"No tool '{name}'"}
    try:
        a = tool.args.model_validate(args)
        if tool.read is not None:
            return await tool.read(ctx, a)
        note = await tool.check(ctx, a) if tool.check else ""
        change = await drafts.apply_change(
            ctx,
            author,
            f"{via}:{name}" if via else name,
            lambda doc: tool.edit(doc, a),
            tool.summary(a),
            conversation_id,
            change_request_id,
            draft_sha256=a.draft_sha256,
        )
    except ValidationError as e:
        errors = [{"path": loc_to_path(x["loc"]), "message": x["msg"]} for x in e.errors()]
        return {"ok": False, "summary": "The arguments don't fit the tool", "errors": errors}
    except ApiError as e:
        found = {"errors": [x.model_dump() for x in e.errors]} if e.errors else {}
        return {"ok": False, "summary": e.detail or "Refused", **found}
    if change is None:  # the draft is still the one the agent read
        return {"ok": True, "summary": "Nothing changed", "draft_sha256": a.draft_sha256}
    return {
        "ok": True,
        "summary": tool.summary(a) + note,
        "draft_sha256": change.after_sha256,
        "change_id": change.id,
    }

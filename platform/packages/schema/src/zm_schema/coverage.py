"""What a draft is missing (#350): validation checks that what exists is consistent, coverage that
nothing the client needs is absent. Each gap names the agent tool that closes it.

Error gaps (a flow nobody can list or open) make Publish refuse; warnings are advice. Coverage
reads the document as JSON, so it works on a draft that isn't valid yet, and a model is read as
its document."""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import ValidationError

from zm_schema.errors import join
from zm_schema.models import FieldDef, RuleCell, WorkflowV1
from zm_schema.paths import paths
from zm_schema.rules import CELL_OPS, _cell_problem

Severity = Literal["error", "warning"]
Doc = Mapping[str, Any]

PAGES_TOOL = CASE_PAGE_TOOL = NAV_TOOL = "add_object_views"
"""It adds whatever of the three a flow lacks (#351), and fills a case page with no case_header."""


PHASES = (
    "Brief",
    "Lifecycle",
    "Steps and forms",
    "Rules",
    "Time and automation",
    "Views",
    "Proof",
    "Rehearse",
    "Release",
)
"""The build procedure (#353), in order, numbered from 1. Edits may come in any order; the phase
is where the agent's next work is."""
BEFORE_PUBLISH = 7
"""Publish needs phases 1 to this one free of errors (Rehearse and Release come after it)."""

RULE_PHASE: dict[str, int] = {
    "brief_open": 1,
    "flow_statuses": 2,
    "list_sources": 3,
    "condition_matrix": 4,
    "repair_by": 4,
    "policy_reach": 4,
    "flow_list_page": 6,
    "flow_case_page": 6,
    "department_page": 6,
    "home_hero": 6,
    "paths_proved": 7,
}
"""Each coverage rule's phase."""

PART_PHASE: dict[str, int] = {
    "objects": 2,
    "actors": 2,
    "lifecycle": 2,
    "steps": 3,
    "data": 3,
    "approvals": 4,
    "conditions": 4,
    "repeats": 4,
    "exits": 4,
    "time": 5,
    "automation": 5,
    "telling": 5,
    "views": 6,
}
"""Each brief part's phase: the phase whose edits its answer becomes. An open item is a gap of
phase 1 whatever its part, since asking comes before building."""


@dataclass(frozen=True)
class Gap:
    rule: str
    severity: Severity
    path: str
    """Where the gap is: the flow, department, page, KPI or field it is about."""
    message: str
    tool: str
    """The agent tool that closes it."""

    @property
    def phase(self) -> int:
        """The build phase this gap belongs to (#353); an unknown rule, the last before Publish."""
        return RULE_PHASE.get(self.rule, BEFORE_PUBLISH)

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "phase": self.phase}


def phases(gaps: list[Gap]) -> list[dict[str, Any]]:
    """Every phase in order with its gaps (as dicts) and the brief parts it builds."""
    return [
        {
            "phase": n,
            "name": name,
            "parts": [part for part, at in PART_PHASE.items() if at == n],
            "gaps": [g.as_dict() for g in gaps if g.phase == n],
        }
        for n, name in enumerate(PHASES, 1)
    ]


def current_phase(gaps: list[Gap]) -> int | None:
    """The first phase with an error gap; None when none has one."""
    return min((g.phase for g in gaps if g.severity == "error"), default=None)


def coverage(doc: WorkflowV1 | Doc, proved: Collection[str] | None = None) -> list[Gap]:
    """Every gap in `doc`, errors first (each in the rules' order). `proved`: the path ids the
    sandbox runs recorded on this draft took (#354); None leaves `paths_proved` out."""
    if isinstance(doc, WorkflowV1):
        doc = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(doc, Mapping):
        return []
    found = [
        *_flow_pages(doc),
        *_department_pages(doc),
        *_home_hero(doc),
        *_flow_statuses(doc),
        *_repair_by(doc),
        *_policy_reach(doc),
        *_list_sources(doc),
        *_condition_matrix(doc),
        *_brief_open(doc),
        *(_paths_proved(doc, proved) if proved is not None else ()),
    ]
    return sorted(found, key=lambda g: g.severity != "error")


# --- reading the document defensively ----------------------------------------------------------


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _str(value: Any) -> str | None:
    """`value` if it is a string: an identifier of any other type (a list, a number…) names
    nothing, and never becomes a dict key or set member."""
    return value if isinstance(value, str) else None


def _stages(doc: Doc, flow: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The flow's stages, each sub-flow use replaced by its sub-flow's stages (as `flat_stages`),
    skipping whatever isn't shaped like one."""
    subflows = _dict(doc.get("subflows"))
    out: list[Mapping[str, Any]] = []
    for entry in _list(flow.get("stages")):
        if not isinstance(entry, Mapping):
            continue
        if "use" not in entry:
            out.append(entry)
            continue
        use = _str(entry.get("use"))
        sub = _dict(subflows.get(use)) if use is not None else {}
        out += [st for st in _list(sub.get("stages")) if isinstance(st, Mapping)]
    return out


def _flows(doc: Doc) -> list[tuple[int, Mapping[str, Any]]]:
    return [(i, f) for i, f in enumerate(_list(doc.get("flows"))) if isinstance(f, Mapping)]


def _pages(doc: Doc) -> list[tuple[int, Mapping[str, Any]]]:
    pages = _list(_dict(doc.get("apps")).get("pages"))
    return [(i, p) for i, p in enumerate(pages) if isinstance(p, Mapping)]


def _nav_pages(doc: Doc) -> list[str]:
    nav = _list(_dict(doc.get("apps")).get("nav"))
    return [n["page"] for n in nav if isinstance(n, Mapping) and isinstance(n.get("page"), str)]


def _blocks(page: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each block placed on the page: its region and the block."""
    for region, placed in _dict(page.get("regions")).items():
        for block in _list(placed):
            if isinstance(block, Mapping):
                yield region, block


def _props(block: Mapping[str, Any]) -> Mapping[str, Any]:
    return _dict(block.get("props"))


# --- the rules ---------------------------------------------------------------------------------


def _flow_pages(doc: Doc) -> Iterator[Gap]:
    """`flow_list_page` and `flow_case_page`: each flow has a page listing all its cases (a
    case_table for it, one naming no flow lists the first, with no `stages` filter, on a page that
    isn't a department's) that a nav item reaches, and a case page (`layout: case` with the flow
    set). A department page's table shows that department's share, so it doesn't count."""
    flows = _flows(doc)
    first = _str(flows[0][1].get("key")) if flows else None
    pages = _pages(doc)
    nav = set(_nav_pages(doc))
    listing: dict[str, list[str]] = {}
    for _, page in pages:
        page_key = _str(page.get("key"))
        if page.get("department") is not None or page_key is None:
            continue
        for _, block in _blocks(page):
            props = _props(block)
            # only an absent `stages` lists every case: the table shows none for `[]` (the
            # browser's inTableScope keeps a case whose stage is one of them)
            if block.get("block") == "case_table" and props.get("stages") is None:
                listed = _str(props.get("flow", first))
                if listed is not None:
                    listing.setdefault(listed, []).append(page_key)
    # the case page the app opens: the first `layout: case` page for the flow (Shell's CaseRoute)
    case_pages: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for pi, page in pages:
        flow_key = _str(page.get("flow"))
        if page.get("layout") == "case" and flow_key is not None:
            case_pages.setdefault(flow_key, (pi, page))
    for fi, flow in flows:
        key = _str(flow.get("key"))
        path = join("flows", fi)
        lists = listing.get(key, []) if key is not None else []
        if not lists:
            yield Gap(
                "flow_list_page",
                "error",
                path,
                f"flow '{key}' has no list page: no page outside the department pages holds a"
                " case_table of all its cases, so nobody can find them",
                PAGES_TOOL,
            )
        elif not nav & set(lists):
            yield Gap(
                "flow_list_page",
                "error",
                path,
                f"flow '{key}' is listed on page {_names(lists)}, but no nav item reaches it",
                NAV_TOOL,
            )
        found = case_pages.get(key) if key is not None else None
        if found is None:
            yield Gap(
                "flow_case_page",
                "error",
                path,
                f"flow '{key}' has no case page (layout case, flow '{key}'), so its cases"
                " can't be opened",
                CASE_PAGE_TOOL,
            )
        elif not _has_case_header(found[1]):
            # issue 350 comment: a case page with every region empty passed, and drew a blank
            # screen in production; the app's built-in page is used only when there is none
            yield Gap(
                "flow_case_page",
                "error",
                join("apps.pages", found[0]),
                f"flow '{key}''s case page '{_str(found[1].get('key'))}' has no case_header in"
                " its header region, so a case opens on an empty page",
                CASE_PAGE_TOOL,
            )


def _has_case_header(page: Mapping[str, Any]) -> bool:
    header = _list(_dict(page.get("regions")).get("header"))
    return any(isinstance(b, Mapping) and b.get("block") == "case_header" for b in header)


def _department_pages(doc: Doc) -> Iterator[Gap]:
    """`department_page`: each department owning a stage has a page (`department` set) and a nav
    item reaching it (the recipe in the agent's configure prompt)."""
    owning: set[str] = set()
    for _, flow in _flows(doc):
        owning |= {d for st in _stages(doc, flow) if (d := _str(st.get("department")))}
    nav = set(_nav_pages(doc))
    pages: dict[str, list[str]] = {}
    for _, page in _pages(doc):
        dept, page_key = _str(page.get("department")), _str(page.get("key"))
        if dept is not None and page_key is not None:
            pages.setdefault(dept, []).append(page_key)
    departments = _list(_dict(doc.get("org")).get("departments"))
    for di, dept in enumerate(departments):
        key = _str(_dict(dept).get("key"))
        if key is None or key not in owning:
            continue
        own = pages.get(key, [])
        if not own:
            message = f"department '{key}' owns stages but has no department page"
        elif not nav & set(own):
            message = f"department '{key}' has page {_names(own)}, but no nav item reaches it"
        else:
            continue
        yield Gap(
            "department_page", "warning", join("org.departments", di), message,
            "add_department_page",
        )  # fmt: skip


def _home_hero(doc: Doc) -> Iterator[Gap]:
    """`home_hero`: Home (the first nav item's page, where the app opens) has a block in its
    `hero` region, and every KPI is shown by a tile (a `kpi` tile, or a trend chart's measure)
    on some page."""
    nav = _nav_pages(doc)
    pages = _pages(doc)
    home = next(((i, p) for i, p in pages if nav and p.get("key") == nav[0]), None)
    if home is not None and not _list(_dict(home[1].get("regions")).get("hero")):
        yield Gap(
            "home_hero",
            "warning",
            join("apps.pages", home[0]),
            f"Home (page '{home[1].get('key')}') has no hero: add a welcome_hero with the"
            " client's figures",
            "place_block",
        )
    shown: set[str | None] = set()
    for _, page in pages:
        for _, block in _blocks(page):
            props = _props(block)
            shown |= {_str(_dict(t).get("kpi")) for t in _list(props.get("tiles"))}
            shown.add(_str(_dict(props.get("measure")).get("kpi")))
    for ki, kpi in enumerate(_list(doc.get("kpis"))):
        key = _str(_dict(kpi).get("key"))
        if key is not None and key not in shown:
            yield Gap(
                "home_hero",
                "warning",
                join("kpis", ki),
                f"KPI '{key}' is computed but no tile shows it",
                "place_block",
            )


def _sets_status(value: Any) -> bool:
    """Whether anything in `value` (a flow, a stage, a task…) sets a business status."""
    if isinstance(value, Mapping):
        if value.get("sets_status"):
            return True
        return any(_sets_status(v) for v in value.values())
    return any(_sets_status(v) for v in _list(value))


def _flow_statuses(doc: Doc) -> Iterator[Gap]:
    """`flow_statuses`: each flow has business statuses, and a stage, step, outcome or approval
    sets one (sub-flow stages count for the flows using them)."""
    for fi, flow in _flows(doc):
        key = flow.get("key")
        path = join("flows", fi)
        if not _list(flow.get("statuses")):
            yield Gap(
                "flow_statuses",
                "warning",
                path,
                f"flow '{key}' has no business statuses: its cases show only open or completed",
                "set_statuses",
            )
            continue
        if not _sets_status(_stages(doc, flow)) and not _sets_status(flow.get("broadcasts")):
            yield Gap(
                "flow_statuses",
                "warning",
                path,
                f"flow '{key}' has statuses but nothing sets them",
                "set_sets_status",
            )


def _repair_by(doc: Doc) -> Iterator[Gap]:
    """`repair_by` (#511): a flow that names nobody who may repair its cases (move one to a stage,
    skip a stage, reopen it) leaves that to platform owners, through the console. No department
    name stands in for it."""
    for fi, flow in _flows(doc):
        if flow.get("repair_by") is None:
            yield Gap(
                "repair_by",
                "warning",
                join("flows", fi),
                f"nobody in the client may move, skip or reopen a case of flow '{flow.get('key')}':"
                " only platform owners can, from the console. Name a department level or a role"
                " in repair_by if someone should",
                "set_flow_policy",
            )


def _policy_reach(doc: Doc) -> Iterator[Gap]:
    """`policy_reach` (issue 501): a `reassign` policy names a role for others' steps, but where
    levels or roles limit who sees which cases, a role that sees none of them never meets one."""
    org = _dict(doc.get("org"))
    levels = [lv for d in _list(org.get("departments")) for lv in _list(_dict(d).get("levels"))]
    roles = {_str(_dict(r).get("key")): _dict(r).get("sees") for r in _list(org.get("roles"))}
    if all(_dict(lv).get("scope", "all") == "all" for lv in levels) and all(
        sees in (None, "all") for sees in roles.values()
    ):
        return  # everyone sees every case
    for fi, flow in _flows(doc):
        policy = _dict(flow.get("reassign"))
        rules = [policy, *(_dict(x) for x in _list(policy.get("exceptions")))]
        named = {_str(_dict(e).get("role")) for r in rules for e in _list(r.get("by"))}
        for role in sorted(r for r in named if r in roles and r is not None):
            if roles[role] in (None, "own"):
                yield Gap(
                    "policy_reach",
                    "warning",
                    join("flows", fi, "reassign"),
                    f"role '{role}' may take over steps of flow '{flow.get('key')}', but sees only"
                    " its holders' own cases: give it a `sees` that covers those cases, unless"
                    " their department levels do",
                    "update_role",
                )


def _list_sources(doc: Doc) -> Iterator[Gap]:
    """`list_sources`: every list a field looks up (`source.list`) or takes its options from
    (`options_from.list`) exists."""
    lists = {_str(_dict(x).get("key")) for x in _list(doc.get("lists"))}
    for fid, field in _dict(doc.get("fields")).items():
        for part in ("options_from", "source"):
            name = _str(_dict(_dict(field).get(part)).get("list"))
            if name is not None and name not in lists:
                yield Gap(
                    "list_sources",
                    "warning",
                    f"fields.{fid}.{part}.list",
                    f"field '{fid}' reads list '{name}', which doesn't exist",
                    "add_list",
                )


def _names(keys: list[Any]) -> str:
    return ", ".join(f"'{k}'" for k in dict.fromkeys(keys))


def _brief_open(doc: Doc) -> Iterator[Gap]:
    """`brief_open` (#352): an item of the brief still `open` stops Publish. A draft with no items
    passes, so a client from before the brief is unaffected."""
    for i, item in enumerate(_list(_dict(doc.get("brief")).get("items"))):
        item = _dict(item)
        if item.get("state", "open") == "open":
            yield Gap(
                "brief_open",
                "error",
                join("brief.items", i),
                f"brief item '{_str(item.get('id')) or i}' is still open: {item.get('ask')}",
                "set_brief",
            )


def _paths_proved(doc: Doc, proved: Collection[str]) -> Iterator[Gap]:
    """`paths_proved` (#354): each path no sandbox run recorded on this draft took, a rule
    table's row (#389) included. A warning, never an error: Publish reports it and doesn't refuse
    (decided on #354). Its tool is the one that proves the path."""
    try:
        found = paths(doc)
    except (AttributeError, KeyError, TypeError, ValueError):
        return
    for p in found:
        if p.id not in proved:
            yield Gap(
                "paths_proved",
                "warning",
                p.where,
                f"{p.what} isn't {'tested' if p.tool == 'test_rule_table' else 'simulated'}"
                " on this draft",
                p.tool,
            )


# --- #388: a matrix of conditions a rule table should hold ------------------------------------

MATRIX_ROWS = 4
"""By default a group of at least this many conditions…"""
MATRIX_FIELDS = 2
"""…reading at least this many fields, every leaf a table cell, is a matrix (`condition_matrix`).
A client sets its own in `checks.condition_matrix` (`min_conditions`, `min_fields`, `enabled`)."""


def _condition_matrix(doc: Doc) -> Iterator[Gap]:
    """`condition_matrix` (#388): a decision's branches (mode `first`), a task's routes, or an
    approval chain's conditional steps that together are one lookup over several fields: a rule
    table holds that policy in one place. Each group is judged once, a sub-flow's however many
    flows use it."""
    setting = _dict(_dict(doc.get("checks")).get("condition_matrix"))
    if setting.get("enabled", True) is False:
        return
    rows, many = (
        setting.get("min_conditions", MATRIX_ROWS),
        setting.get("min_fields", MATRIX_FIELDS),
    )
    limits = (
        rows if isinstance(rows, int) and not isinstance(rows, bool) else MATRIX_ROWS,
        many if isinstance(many, int) and not isinstance(many, bool) else MATRIX_FIELDS,
    )
    fields = _dict(doc.get("fields"))
    seen: set[str] = set()
    for fi, flow in _flows(doc):
        for where, stage in _stage_paths(doc, fi, flow):
            if where not in seen:
                seen.add(where)
                yield from _matrix_items(fields, limits, join(where, "tasks"), stage.get("tasks"))


def _stage_paths(
    doc: Doc, fi: int, flow: Mapping[str, Any]
) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each stage of the flow with its JSON path; a sub-flow use's stages under `subflows`."""
    subflows = _dict(doc.get("subflows"))
    for si, entry in enumerate(_list(flow.get("stages"))):
        if not isinstance(entry, Mapping):
            continue
        if "use" not in entry:
            yield join("flows", fi, "stages", si), entry
            continue
        use = _str(entry.get("use"))
        sub = _dict(subflows.get(use)) if use is not None else {}
        for ssi, st in enumerate(_list(sub.get("stages"))):
            if isinstance(st, Mapping):
                yield join(f"subflows.{use}.stages", ssi), st


def _matrix_items(
    fields: Mapping[str, Any], limits: tuple[int, int], where: str, items: Any
) -> Iterator[Gap]:
    for i, it in enumerate(_list(items)):
        if not isinstance(it, Mapping):
            continue
        at = join(where, i)
        if "branches" in it:
            branches = [_dict(b) for b in _list(it.get("branches"))]
            if it.get("mode", "first") == "first":
                name = f"decision '{_str(it.get('key'))}'"
                yield from _matrix(
                    fields, limits, at, [b.get("when") for b in branches], name, "branches"
                )
            for bi, branch in enumerate(branches):
                yield from _matrix_items(fields, limits, join(at, "branches", bi, "steps"),
                                         branch.get("steps"))  # fmt: skip
            yield from _matrix_items(fields, limits, join(at, "otherwise"), it.get("otherwise"))
        elif "lanes" in it:
            for li, lane in enumerate(_list(it.get("lanes"))):
                yield from _matrix_items(fields, limits, join(at, "lanes", li), lane)
        elif "for_each" in it:
            yield from _matrix_items(fields, limits, join(at, "steps"), it.get("steps"))
        elif "performer" in it:
            task = f"task '{_str(it.get('id'))}'"
            routes = [_dict(r).get("when") for r in _list(it.get("route"))]
            yield from _matrix(
                fields, limits, join(at, "route"), routes, f"{task}'s route", "routes"
            )
            chain = _list(_dict(it.get("approval")).get("chain"))
            whens = [w for link in chain if (w := _dict(link).get("when")) is not None]
            yield from _matrix(fields, limits, join(at, "approval.chain"), whens,
                               f"{task}'s approval chain", "conditional steps")  # fmt: skip


def _matrix(
    fields: Mapping[str, Any],
    limits: tuple[int, int],
    path: str,
    group: list[Any],
    name: str,
    what: str,
) -> Iterator[Gap]:
    """One warning if `group`'s conditions are a matrix: at least `limits` conditions and fields
    (by default `MATRIX_ROWS`, `MATRIX_FIELDS`)."""
    if len(group) < limits[0]:
        return
    read: list[str] = []
    for when in group:
        leaves = _cells(fields, when)
        if leaves is None:
            return
        read += leaves
    if len(set(read)) < limits[1]:
        return
    over = _names(read)
    if what == "conditional steps":
        fix = (
            "use one step whose approver is a rule table's group output ({rule, output}, with a"
            " default row), or yes_no outputs of a rule table that each step's `when` reads"
        )
    else:
        fix = (
            "put the matrix in a rule table (set_rule_table), look it up with a rule step and"
            " branch on its output"
        )
    yield Gap(
        "condition_matrix",
        "warning",
        path,
        f"{name} has {len(group)} {what} over {over}: {fix}",
        "set_rule_table",
    )


def _cells(fields: Mapping[str, Any], cond: Any) -> list[str] | None:
    """The fields `cond`'s leaves read, if each leaf could be a rule table cell: a field compared
    with a literal by an op its type takes in a table, under `all` and `any` only (an `any` is
    several rows). None: some leaf couldn't (a sum, count, outcome, stage, initiator or rule
    leaf, a `{field}` comparison, a `not`)."""
    cond = _dict(cond)
    for key in ("all", "any"):
        if key in cond:
            parts = _list(cond.get(key))
            out: list[str] = []
            for part in parts:
                leaves = _cells(fields, part)
                if leaves is None:
                    return None
                out += leaves
            return out if parts else None
    field = _str(cond.get("field"))
    if field is None or len(cond) > 3 or isinstance(cond.get("value"), Mapping):
        return None
    ftype = _str(_dict(fields.get(field)).get("type"))
    if ftype is None or cond.get("op") not in CELL_OPS.get(ftype, ()):
        return None
    try:  # a value a table cell refuses (a quote in text, say) can't move into a table
        cell = RuleCell(op=cond["op"], value=cond.get("value"))
        defs = {field: FieldDef.model_validate(fields[field])}
    except ValidationError:
        return None
    return None if _cell_problem(cell, field, ftype, defs) else [field]

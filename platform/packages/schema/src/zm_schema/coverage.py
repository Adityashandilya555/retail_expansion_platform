"""What a draft is missing (#350): validation checks that what exists is consistent, coverage that
nothing the client needs is absent. Each gap names the agent tool that closes it.

`RULES` lists every check of the build phases (issue 539), those the API makes on the client's
database included: its phase, and what it stops when nobody set it otherwise. What a gap really
stops for one client is `zm_api.checks`' to say; here an error gap is one that stops Publish by
default. Coverage reads the document as JSON, so it works on a draft that isn't valid yet, and a
model is read as its document."""

import copy
import hashlib
import json
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from zm_schema import process
from zm_schema.errors import join
from zm_schema.models import FieldDef, RuleCell, WorkflowV1
from zm_schema.overwrite import overwrites
from zm_schema.paths import paths
from zm_schema.rules import CELL_OPS, _cell_problem
from zm_schema.semantics import filled_before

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
"""The last phase whose work is on the draft; Rehearse and Release come after its Publish."""

Stop = Literal["publish", "release", "live"]
"""What a check stops by default. `publish`: every Publish. `release`: Release to client, and a
live client's Publish; a client in rehearsal still publishes, so it can be tried. `live`: a live
client's Publish only."""


@dataclass(frozen=True)
class Rule:
    phase: int
    title: str
    """The check in a few words, as the console lists it."""
    stop: Stop | None = None
    """None: it only warns, until the client's owner sets it to stop."""
    passable: bool = True
    """False: nobody can pass it or turn it down, since nothing could run or be trusted."""
    release_only: bool = False
    """Asked only of a client in rehearsal, about going live (issue 542): it may stop Release to
    client, never a Publish."""


RULES: dict[str, Rule] = {
    # the draft doesn't validate (made by the API, from `validate`)
    "invalid": Rule(3, "The draft has errors", "publish", passable=False),
    "page_name": Rule(6, "Pages use names that don't exist", "publish", passable=False),
    "owner_decision": Rule(9, "Decisions waiting in Publish", "publish", passable=False),
    # a rehearsal's cases go with Release to client, so their shared values only warn (issue 481)
    "unique_clash": Rule(9, "Cases that already share a value", "live", passable=False),
    # what the draft lacks
    "brief_empty": Rule(1, "The brief is empty", "publish"),
    "brief_open": Rule(1, "Open questions in the brief", "publish"),
    # a rehearsal may try a template as it is; nobody goes live on answers they never gave
    "brief_example": Rule(1, "The brief is still a template's", "release"),
    "central_object": Rule(2, "What a case is about", "publish"),
    "flow_statuses": Rule(2, "Business statuses"),
    "empty_stage": Rule(3, "Stages with no steps", "publish", passable=False),
    "step_holder": Rule(3, "Steps that may reach nobody", "publish"),
    "list_sources": Rule(3, "Lists that don't exist", "publish"),
    "approver_holder": Rule(4, "Approvals that may reach nobody", "publish"),
    "condition_matrix": Rule(4, "Conditions a rule table should hold"),
    "flow_exits": Rule(4, "Flows whose cases nobody can withdraw or close"),
    "repair_by": Rule(4, "Flows only platform owners can repair"),
    "policy_reach": Rule(4, "Roles that take over steps of cases they can't see"),
    "deadline_nobody": Rule(5, "Deadlines that escalate to nobody", "release"),
    "flow_list_page": Rule(6, "Flows nobody can list", "publish"),
    "flow_case_page": Rule(6, "Cases nobody can open", "publish"),
    "feature_place": Rule(6, "Features with no place on a page", "publish"),
    "department_page": Rule(6, "Department pages"),
    "home_hero": Rule(6, "Home and KPI tiles"),
    "page_reads": Rule(6, "Pages that are hard to read"),
    # issue 644: one a rule may go by and nobody is asked about; the others only advise
    "value_overwrite": Rule(7, "Answers one step replaces for another", "release"),
    "paths_proved": Rule(7, "Paths not proved", "release"),
    # made by the API: the engine that proves a draft, and the client's own database
    "sandbox_engine": Rule(7, "The engine check can't run", "live"),
    "role_holder": Rule(8, "Roles nobody holds", "release"),
    "new_role": Rule(8, "New roles to assign after Publish"),
    "connection_unset": Rule(9, "Connections not set up", "release"),
    "connection_test": Rule(9, "Connections with no test that worked", "release"),
    # what Release to client asks besides (issue 542, `zm_api.ready`)
    "not_published": Rule(8, "Nothing published", "release", passable=False, release_only=True),
    "rehearsal_case": Rule(8, "No full case run in rehearsal", "release", release_only=True),
    "step_nobody": Rule(8, "Open steps nobody can act on", release_only=True),
    "draft_unpublished": Rule(9, "Changes not published", "release", release_only=True),
    # real people are invited only after Release, so it names who is missing
    "real_person": Rule(9, "Levels and roles with no real person", release_only=True),
    # issue 503: a client's people change, so it is asked of a live one too
    "approver_alone": Rule(9, "Steps with too few people"),
    "event_secret_unset": Rule(9, "Events with no secret", "release", release_only=True),
    "email_unset": Rule(9, "Email not set up", release_only=True),
    "email_unchecked": Rule(9, "Email not checked", release_only=True),
}
"""Every check. A new one is a row here and a `Gap` from `coverage` or an API source."""
RULE_PHASE: dict[str, int] = {key: rule.phase for key, rule in RULES.items()}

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
    "central_object": 2,
    "associated_objects": 2,
    "organisation": 2,
    "tasks": 3,
    "roles": 4,
    "deadlines": 5,
    "pages": 6,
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
    name: str = ""
    """A short name for a list of many (a path's id); empty: the message."""
    about: str = ""
    """A fingerprint of what the message doesn't say but the gap depends on."""
    advice: bool = False
    """It stops nothing, whatever its rule does (issue 644)."""

    @property
    def id(self) -> str:
        """Names exactly this problem: an owner who passed it (issue 539) is asked again once it
        reads or means something else, but not because a list position moved."""
        # a path is its id, since a label may be in its message; elsewhere the message says how bad
        # it is, e.g. how many people are left
        said = (self.rule == "paths_proved" and self.name) or self.message
        body = json.dumps([self.rule, said, self.about])
        return hashlib.sha256(body.encode()).hexdigest()

    @property
    def phase(self) -> int:
        """The build phase this gap belongs to (#353); an unknown rule, the last before Publish."""
        return RULE_PHASE.get(self.rule, BEFORE_PUBLISH)

    def as_dict(self) -> dict[str, Any]:
        own = {k: v for k, v in asdict(self).items() if k not in ("name", "about", "advice")}
        return {**own, "phase": self.phase}


class Found(Protocol):
    """A gap, or one decided for a client (`zm_api.checks.Check`)."""

    @property
    def phase(self) -> int: ...

    @property
    def severity(self) -> str: ...


def phases(gaps: Sequence[Found]) -> list[dict[str, Any]]:
    """Every phase in order with how many gaps it has and the brief parts it builds."""
    return [
        {
            "phase": n,
            "name": name,
            "parts": [part for part, at in PART_PHASE.items() if at == n],
            "gaps": sum(g.phase == n for g in gaps),
        }
        for n, name in enumerate(PHASES, 1)
    ]


def current_phase(gaps: Sequence[Found]) -> int | None:
    """The first phase with an error gap; None when none has one."""
    return min((g.phase for g in gaps if g.severity == "error"), default=None)


def coverage(doc: WorkflowV1 | Doc, proved: Collection[str] | None = None) -> list[Gap]:
    """Every gap in `doc`, errors first (each in the rules' order). `proved`: the path ids the
    sandbox runs recorded on its process took (#354, issue 735); None leaves `paths_proved` out."""
    if isinstance(doc, WorkflowV1):
        doc = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(doc, Mapping):
        return []
    found = [
        *_flow_pages(doc),
        *_feature_places(doc),
        *_department_pages(doc),
        *_home_hero(doc),
        *_page_reads(doc),
        *_central_objects(doc),
        *_flow_statuses(doc),
        *_flow_exits(doc),
        *_repair_by(doc),
        *_policy_reach(doc),
        *_list_sources(doc),
        *_empty_stages(doc),
        *_holders(doc),
        *_condition_matrix(doc),
        *_value_overwrites(doc),
        *_brief(doc),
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


HERO_MOST = 4
WIDE = 5
"""Columns from which a table needs the whole page."""


def _wide(props: Mapping[str, Any]) -> bool:
    """A list that opens as a table of many columns; without `columns` it shows its own six."""
    opens = props.get("view") or next(iter(_list(props.get("views"))), "table")
    columns = _list(props.get("columns"))
    return opens == "table" and (not columns or len(columns) >= WIDE)


def _page_reads(doc: Doc) -> Iterator[Gap]:
    """`page_reads` (issue 731): a hero of more than four figures, a wide table squeezed beside a
    side column, and a figure that is on the page twice."""
    for pi, page in _pages(doc):
        regions = _dict(page.get("regions"))
        if page.get("layout") != "standard":
            continue
        name, at = f"page '{page.get('key')}'", join("apps.pages", pi)
        in_hero = [b for b in _list(regions.get("hero")) if isinstance(b, Mapping)]
        tiles = sum(len(_list(_props(b).get("tiles"))) for b in in_hero)
        if tiles > HERO_MOST:
            message = (
                f"{name} has {tiles} figures at its top: keep the {HERO_MOST} that matter most, and"
                " put the others in a strip of their own in main"
            )
            yield Gap("page_reads", "warning", at, message, "update_block")
        if _list(regions.get("aside")):
            for block in _list(regions.get("main")):
                if isinstance(block, Mapping) and block.get("block") == "case_table":
                    if _wide(_props(block)):
                        message = (
                            f"{name} has a wide table beside its side column, which squeezes it:"
                            " put the table in below"
                        )
                        yield Gap("page_reads", "warning", at, message, "place_block")
                        break
        seen: set[str] = set()
        for _, block in _blocks(page):
            props = _props(block)
            for tile in _list(props.get("tiles")):
                asks = {k: v for k, v in _dict(tile).items() if k in ("kind", "stage", "kpi")}
                # what waits for a person is the same whatever the flow of its strip
                flow = None if asks.get("kind") in ("kpi", "awaiting_me") else props.get("flow")
                one = json.dumps([asks, flow], sort_keys=True)
                if one in seen:
                    what = asks.get("kpi") or asks.get("stage") or asks.get("kind")
                    message = f"{name} shows the figure '{what}' twice: take one of them off"
                    yield Gap("page_reads", "warning", at, message, "update_block")
                seen.add(one)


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


def _flow_exits(doc: Doc) -> Iterator[Gap]:
    """`flow_exits` (#526): each flow lets someone of the client withdraw or close a case."""
    for fi, flow in _flows(doc):
        controls = _dict(flow.get("controls"))
        if controls.get("withdraw") is None and controls.get("close") is None:
            yield Gap(
                "flow_exits",
                "warning",
                join("flows", fi),
                f"flow '{flow.get('key')}' has no way to withdraw or close a case: only a"
                " platform owner can end one",
                "set_flow_controls",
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
                    "error",
                    f"fields.{fid}.{part}.list",
                    f"field '{fid}' reads list '{name}', which doesn't exist",
                    "add_list",
                )


def _empty_stages(doc: Doc) -> Iterator[Gap]:
    """`empty_stage` (issue 536): a flow with no stage, or a stage with no step yet. A draft may
    hold one while it is built; it stops the Steps phase and Publish."""
    for fi, flow in _flows(doc):
        if flow.get("stages") == []:
            yield Gap(
                "empty_stage",
                "error",
                join("flows", fi),
                f"flow '{flow.get('key')}' has no stages yet",
                "add_stage",
            )
        for si, stage in enumerate(_list(flow.get("stages"))):
            if isinstance(stage, Mapping) and "use" not in stage and stage.get("tasks") == []:
                yield _no_steps(join("flows", fi, "stages", si), stage, "add_task")
    for key, sub in _dict(doc.get("subflows")).items():
        for si, stage in enumerate(_list(_dict(sub).get("stages"))):
            if isinstance(stage, Mapping) and stage.get("tasks") == []:
                # add_task doesn't reach inside a sub-flow
                yield _no_steps(join("subflows", key, "stages", si), stage, "update_subflow")


def _no_steps(path: str, stage: Mapping[str, Any], tool: str) -> Gap:
    return Gap("empty_stage", "error", path, f"stage '{stage.get('key')}' has no steps yet", tool)


def _names(keys: list[Any]) -> str:
    return ", ".join(f"'{k}'" for k in dict.fromkeys(keys))


def _value_overwrites(doc: Doc) -> Iterator[Gap]:
    """`value_overwrite` (issue 644, `zm_schema.overwrite`); nothing for a draft that isn't valid:
    its errors come first."""
    try:
        wf = WorkflowV1.model_validate(doc, context={"draft": True})
        found = overwrites(wf)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
        return
    for one in found:
        yield Gap(
            "value_overwrite", "warning", one.path, one.message, "add_field",
            advice=not one.silent,
        )  # fmt: skip


def _brief(doc: Doc) -> Iterator[Gap]:
    """`brief_empty` (issue 539): nobody said what the client needs. `brief_open` (#352): an item
    still `open`. `brief_example`: items that are still the template's own words."""
    items = _list(_dict(doc.get("brief")).get("items"))
    if not items:
        yield Gap(
            "brief_empty",
            "error",
            "brief.items",
            "the brief is empty: record what the client's process is, part by part",
            "set_brief",
        )
    for i, item in enumerate(items):
        item = _dict(item)
        if item.get("state", "open") == "open":
            yield Gap(
                "brief_open",
                "error",
                join("brief.items", i),
                f"brief item '{_str(item.get('id')) or i}' is still open: {item.get('ask')}",
                "set_brief",
            )
    mine = [_str(i.get("id")) for i in map(_dict, items) if i.get("state") == "example"]
    if mine:
        yield Gap(
            "brief_example",
            "warning",
            "brief.items",
            f"nobody has answered these for the client, they are the template's: {', '.join(mine)}",
            "set_brief",
        )


def _paths_proved(doc: Doc, proved: Collection[str]) -> Iterator[Gap]:
    """`paths_proved` (#354): each path no sandbox run recorded on this process took, a rule
    table's row (#389) included. Its tool is the one that proves the path."""
    try:
        found = paths(doc)
    except (AttributeError, KeyError, TypeError, ValueError):
        return
    now = process.digest(doc)
    for p in found:
        if p.id not in proved:
            yield Gap(
                "paths_proved",
                "warning",
                p.where,
                f"{p.what} isn't {'tested' if p.tool == 'test_rule_table' else 'simulated'}"
                " on this draft",
                p.tool,
                name=p.id,
                about=now,
            )


# --- issue 539: cases that would name nothing, reach nobody or have no place -------------------


def _placed(doc: Doc, form: Any) -> Iterator[str]:
    """The fields a form places."""
    for section in _list(_dict(_dict(doc.get("forms")).get(_str(form) or "")).get("sections")):
        for row in _list(_dict(section).get("rows")):
            for cell in _list(row):
                if (key := _str(_dict(cell).get("field"))) is not None:
                    yield key


def _central_objects(doc: Doc) -> Iterator[Gap]:
    """`central_object`: a flow whose start form asks nothing, so no case says what it is about.
    A scheduled flow's cases are made by the platform."""
    fields = _dict(doc.get("fields"))
    if doc.get("flows") == []:
        yield Gap("central_object", "error", "flows", "there is no flow yet", "add_flow")
    for fi, flow in _flows(doc):
        start = _dict(flow.get("start"))
        if not start or flow.get("schedule") is not None:
            continue
        asked = (_dict(fields.get(key)) for key in _placed(doc, start.get("form")))
        if not any(
            not f.get("hidden") and f.get("type") not in ("info", "computed") for f in asked
        ):
            yield Gap(
                "central_object",
                "error",
                join("flows", fi, "start.form"),
                f"flow '{_str(flow.get('key'))}' asks nothing when a case starts, so nothing says"
                " what the case is about: ask for its name on the start form",
                "arrange_form",
            )


def _steps(at: str, node: Any) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Every step with a performer inside `node`, with its path."""
    if isinstance(node, Mapping):
        if "performer" in node:
            yield at, node
        for key, value in node.items():
            yield from _steps(join(at, str(key)), value)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _steps(join(at, i), value)


def _named(who: Any) -> str | None:
    """The field that says who does, approves or takes over; None for the initiator, a level or
    a role."""
    named = ("from_field", "people_from_field", "manager_of", "region_from")
    return next((k for a in named if (k := _str(_dict(who).get(a))) is not None), None)


def _all_steps(doc: Doc) -> dict[str, tuple[Mapping[str, Any], set[str | None]]]:
    """Every step by its path, with the fields that say who does or approves a step of its flow:
    the API refuses a form that leaves one of those empty (`tasks.assignee_fields`). A sub-flow's
    steps once: with the fields every flow using it has."""
    out: dict[str, tuple[Mapping[str, Any], set[str | None]]] = {}
    for fi, flow in _flows(doc):
        steps = dict(
            found for at, stage in _stage_paths(doc, fi, flow) for found in _steps(at, stage)
        )
        needed = {
            _named(who)
            for step in steps.values()
            for chain in [_list(_dict(step.get("approval")).get("chain"))]
            for who in (step.get("performer"), *(_dict(x).get("approver") for x in chain))
        }
        out |= {at: (step, out.get(at, (step, needed))[1] & needed) for at, step in steps.items()}
    return out


def _filled_before(doc: Doc) -> dict[str, set[str]]:
    """`semantics.filled_before`; nothing for a draft that isn't whole yet."""
    try:
        return filled_before(WorkflowV1.model_validate(doc, context={"structural_only": True}))
    except ValidationError:
        return {}


def _set_elsewhere(doc: Doc) -> set[str]:
    """The fields something other than a person's answer fills: an event, a connector, a lookup.
    Whether that leaves one empty can't be read from the document."""
    out: set[str | None] = set()
    for event in _list(doc.get("events")):
        out |= {_str(_dict(x).get("field")) for x in _list(_dict(event).get("sets"))}
    for field in _dict(doc.get("fields")).values():
        out |= {_str(_dict(x).get("to")) for x in _list(_dict(field).get("fills"))}
    stack: list[Any] = [doc.get("flows"), doc.get("subflows")]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            if "connector" in node:
                out |= {_str(v) for v in _dict(node.get("outputs")).values()}
            stack += node.values()
        elif isinstance(node, list):
            stack += node
    return {x for x in out if x is not None}


def _holders(doc: Doc) -> Iterator[Gap]:
    """`step_holder`, `approver_holder`, `deadline_nobody`: a step, an approval or an escalation
    goes to whoever a field names, and the field may be empty by then."""
    fields = _dict(doc.get("fields"))
    asked = {key for form in _dict(doc.get("forms")) for key in _placed(doc, form)}
    filled = _filled_before(doc)
    elsewhere = _set_elsewhere(doc)
    not_all_see = {
        _str(_dict(cell).get("field"))
        for form in _dict(doc.get("forms")).values()
        for section in map(_dict, _list(_dict(form).get("sections")))
        if section.get("visible_to") or section.get("hidden_below_level")
        for row in _list(section.get("rows"))
        for cell in _list(row)
    }

    def empty(who: Any, by_then: set[str], needed: Collection[str | None]) -> str | None:
        """Why `who` may be nobody. `by_then`: the fields asked for before `who` is read;
        `needed`: those no form lets anyone leave empty."""
        key = _named(who)
        field = _dict(fields.get(key))
        if not field or key in elsewhere:
            return None  # the initiator, a level, a role; or an unknown field, which validate says
        if key not in asked:
            return f"no form asks for '{key}'"
        if field.get("hidden"):
            return f"'{key}' is hidden, so nobody fills it"
        if key not in by_then:
            return f"no form asks for '{key}' before it"
        if field.get("required") or (key in needed and key not in not_all_see):
            return None
        return f"'{key}' may be left empty: make it required"

    for at, (step, needed) in _all_steps(doc).items():
        name = _str(step.get("id"))
        before = filled.get(at, asked)
        after = before | set(_placed(doc, step.get("form")))
        # issue 505: an approver may be named on the form of one before them
        chain = _list(_dict(step.get("approval")).get("chain"))
        filled_by = [set(_placed(doc, _dict(link).get("form"))) for link in chain]
        if why := empty(step.get("performer"), before, needed):
            message = f"step '{name}' may reach nobody: {why}"
            yield Gap("step_holder", "error", join(at, "performer"), message, "update_field")
        approval = _dict(step.get("approval"))
        for i, link in enumerate(_list(approval.get("chain"))):
            if why := empty(_dict(link).get("approver"), after.union(*filled_by[:i]), needed):
                message = f"approval {i + 1} of step '{name}' may reach nobody: {why}"
                path = join(at, "approval.chain", i, "approver")
                yield Gap("approver_holder", "error", path, message, "update_field")
        for part, sla, by_then in (
            ("sla", step.get("sla"), before),
            ("approval.sla", approval.get("sla"), after),
            *(
                (join("approval.chain", i, "sla"), _dict(link).get("sla"), after)
                for i, link in enumerate(_list(approval.get("chain")))
            ),
        ):
            for i, late in enumerate(_list(_dict(sla).get("escalate"))):
                if why := empty(_dict(late).get("to"), by_then, needed):
                    message = f"the deadline of step '{name}' may escalate to nobody: {why}"
                    path = join(at, part, "escalate", i, "to")
                    yield Gap("deadline_nobody", "warning", path, message, "update_field")


def reaches_nobody(
    doc: Doc, flow_key: str, done: Collection[str], values: Collection[str]
) -> list[tuple[str, str]]:
    """What would go to nobody in a case put into a valid document's flow with the stages `done`
    behind it (#526): each step with the field that says who does or approves it, when the case
    doesn't hold the field (`values`: those it does) and nothing still ahead of the step asks for
    it. A step with a fallback goes to that instead (issue 488)."""
    left = copy.deepcopy(dict(doc))
    flow = next(f for _, f in _flows(left) if f.get("key") == flow_key)
    left["flows"] = [flow]
    # it has started, and what is behind it isn't asked again: a form that asks nothing, no steps
    # but those that clean up after a stage
    flow["start"]["form"] = "zm_started"
    flow["stages"] = [
        {**{k: s["key"] for k in ("key", "name", "department")}, "tasks": []}
        | {k: s[k] for k in ("after", "if_not_met", "cleanup") if k in s}
        if s["key"] in done
        else s
        for s in flow["stages"]
    ]
    filled = filled_before(WorkflowV1.model_validate(left, context={"structural_only": True}))
    out: list[tuple[str, str]] = []
    for where, stage in _stage_paths(left, 0, flow):
        for at, step in _steps(where, stage):
            before = filled.get(at, set()) | set(values)  # a cleanup step isn't in it
            after = before | set(_placed(left, step.get("form")))
            chain = _list(_dict(step.get("approval")).get("chain"))
            who = [(step.get("performer"), before)]
            for link in chain:
                who.append((_dict(link).get("approver"), after))
                after = after | set(_placed(left, _dict(link).get("form")))  # issue 505
            out += [
                (str(step.get("name")), key)
                for named, by_then in who
                if (key := _named(named)) in _dict(left.get("fields"))
                and key not in by_then
                and not (_dict(named).get("fallback") and "manager_of" not in _dict(named))
            ]
    return list(dict.fromkeys(out))


def _feature_places(doc: Doc) -> Iterator[Gap]:
    """`feature_place` (was issue 471): what people do on a case needs its block on the case page:
    its steps `case_tasks`, comments and mentions `case_comments` (a step's own thread goes when
    the step is done), corrections `case_fields`."""
    case_pages: dict[str, tuple[int, Mapping[str, Any]]] = {}
    for pi, page in _pages(doc):
        flow_key = _str(page.get("flow"))
        if page.get("layout") == "case" and flow_key is not None:
            case_pages.setdefault(flow_key, (pi, page))
    for _, flow in _flows(doc):
        key = _str(flow.get("key"))
        found = case_pages.get(key) if key is not None else None
        if found is None:
            continue  # flow_case_page says so
        placed = {_str(block.get("block")) for _, block in _blocks(found[1])}
        needs = [
            ("case_tasks", "the steps of its cases can't be opened"),
            ("case_comments", "a comment or mention can't be read once its step is done"),
        ]
        if flow.get("correct_by"):
            needs.append(("case_fields", "nobody can correct a value, though correct_by is set"))
        for block, why in needs:
            if block not in placed:
                yield Gap(
                    "feature_place",
                    "error",
                    join("apps.pages", found[0]),
                    f"flow '{key}''s case page '{_str(found[1].get('key'))}' has no {block}: {why}",
                    PAGES_TOOL,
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
            routes: dict[str | None, list[Any]] = {}  # each button's are one lookup (issue 496)
            for r in map(_dict, _list(it.get("route"))):
                routes.setdefault(_str(r.get("outcome")), []).append(r.get("when"))
            for whens in routes.values():
                yield from _matrix(
                    fields, limits, join(at, "route"), whens, f"{task}'s route", "routes"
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

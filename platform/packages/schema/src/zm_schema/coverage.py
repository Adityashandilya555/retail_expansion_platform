"""What a draft is missing (#350): validation checks that what exists is consistent, coverage that
nothing the client needs is absent. Each gap names the agent tool that closes it.

Error gaps (a flow nobody can list or open) make Publish refuse; warnings are advice. Coverage
reads the document as JSON, so it works on a draft that isn't valid yet, and a model is read as
its document."""

from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

from zm_schema.errors import join
from zm_schema.models import WorkflowV1
from zm_schema.subflows import flat_stages

Severity = Literal["error", "warning"]
Doc = Mapping[str, Any]

PAGES_TOOL = "add_object_views (or set_page with a case_table, then add_nav_item)"
CASE_PAGE_TOOL = "add_object_views (or set_page with layout case and the flow)"
NAV_TOOL = "add_nav_item"


@dataclass(frozen=True)
class Gap:
    rule: str
    severity: Severity
    path: str
    """Where the gap is: the flow, department, page, KPI or field it is about."""
    message: str
    tool: str
    """The agent tool that closes it."""

    def as_dict(self) -> dict[str, str]:
        return asdict(self)


def coverage(doc: WorkflowV1 | Doc) -> list[Gap]:
    """Every gap in `doc`, errors first (each in the rules' order)."""
    if isinstance(doc, WorkflowV1):
        doc = doc.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not isinstance(doc, Mapping):
        return []
    found = [
        *_flow_pages(doc),
        *_department_pages(doc),
        *_home_hero(doc),
        *_flow_statuses(doc),
        *_list_sources(doc),
    ]
    return sorted(found, key=lambda g: g.severity != "error")


# --- reading the document defensively ----------------------------------------------------------


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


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
    first = flows[0][1].get("key") if flows else None
    pages = _pages(doc)
    nav = set(_nav_pages(doc))
    listing: dict[Any, list[str]] = {}
    for _, page in pages:
        if page.get("department") is not None:
            continue
        for _, block in _blocks(page):
            props = _props(block)
            if block.get("block") == "case_table" and not props.get("stages"):
                listing.setdefault(props.get("flow", first), []).append(page.get("key"))
    case_flows = {p.get("flow") for _, p in pages if p.get("layout") == "case"}
    for fi, flow in flows:
        key = flow.get("key")
        path = join("flows", fi)
        lists = listing.get(key, [])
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
        if key not in case_flows:
            yield Gap(
                "flow_case_page",
                "error",
                path,
                f"flow '{key}' has no case page (layout case, flow '{key}'), so its cases"
                " can't be opened",
                CASE_PAGE_TOOL,
            )


def _department_pages(doc: Doc) -> Iterator[Gap]:
    """`department_page`: each department owning a stage has a page (`department` set) and a nav
    item reaching it (the recipe in the agent's configure prompt)."""
    owning: set[Any] = set()
    for _, flow in _flows(doc):
        try:
            stages = flat_stages(doc, flow)
        except (AttributeError, TypeError):
            continue
        owning |= {st.get("department") for st in stages if isinstance(st, Mapping)}
    nav = set(_nav_pages(doc))
    pages: dict[Any, list[str]] = {}
    for _, page in _pages(doc):
        if page.get("department") is not None:
            pages.setdefault(page["department"], []).append(page.get("key"))
    departments = _list(_dict(doc.get("org")).get("departments"))
    for di, dept in enumerate(departments):
        key = _dict(dept).get("key")
        if key not in owning:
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
    shown: set[Any] = set()
    for _, page in pages:
        for _, block in _blocks(page):
            props = _props(block)
            shown |= {_dict(t).get("kpi") for t in _list(props.get("tiles"))}
            shown.add(_dict(props.get("measure")).get("kpi"))
    for ki, kpi in enumerate(_list(doc.get("kpis"))):
        key = _dict(kpi).get("key")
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
        try:
            stages = flat_stages(doc, flow)
        except (AttributeError, TypeError):
            stages = []
        if not _sets_status(stages) and not _sets_status(flow.get("broadcasts")):
            yield Gap(
                "flow_statuses",
                "warning",
                path,
                f"flow '{key}' has statuses but nothing sets them",
                "set_sets_status",
            )


def _list_sources(doc: Doc) -> Iterator[Gap]:
    """`list_sources`: every list a field looks up (`source.list`) or takes its options from
    (`options_from.list`) exists."""
    lists = {_dict(x).get("key") for x in _list(doc.get("lists"))}
    for fid, field in _dict(doc.get("fields")).items():
        for part in ("options_from", "source"):
            name = _dict(_dict(field).get(part)).get("list")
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

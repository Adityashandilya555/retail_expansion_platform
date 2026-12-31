"""Pages against the UI packages (#37): `validate()` checks each page of `apps` against
`packages/zm-blocks/catalogue.json` and names the page and the region."""

import copy
import json
from typing import Any

import pytest

from zm_schema import WorkflowV1, catalogue, page_names, validate
from zm_schema.semantics import page_warnings


def errors(doc: dict[str, Any], *pages: dict[str, Any]) -> list[str]:
    """The problems of `pages`, behind which a page the menu opens (pages need a menu)."""
    menu = [{"page": "start", "label": "Start", "visible_to": ["*"]}]
    doc["apps"] = {"pages": [*pages, {"key": "start", "layout": "standard"}], "nav": menu}
    return [str(e) for e in validate(doc)]


def test_pages_that_fit_their_layouts_are_valid(minimal: dict[str, Any]) -> None:
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {
            "main": [{"block": "task_inbox", "props": {"scope": "team"}}, {"block": "case_table"}],
            "aside": [{"block": "task_inbox"}],
            "hero": [{"block": "kpi_strip", "props": {"tiles": [{"kind": "done"}] * 2}}],
        },
    }
    site = {
        "key": "site",
        "layout": "case",
        "flow": "site_launch",
        "regions": {
            "header": [{"block": "case_header", "props": {"title_field": "site_name"}}],
            "overview": [{"block": "case_fields"}],
            "tasks": [{"block": "case_tasks"}],
            "activity": [{"block": "case_activity"}],
        },
    }
    assert errors(minimal, home, site) == []


def test_a_kpi_strip_has_2_to_8_tiles_and_in_stage_names_its_stage(minimal: dict[str, Any]) -> None:
    """#94: the manifest's rules hold here as in the shell (an `if`/`then` per tile)."""
    strip = {"block": "kpi_strip", "props": {"tiles": [{"kind": "in_stage"}]}}
    home = {"key": "home", "layout": "standard", "regions": {"hero": [strip]}}
    on = "page 'home', region 'hero': block 'kpi_strip'"
    assert errors(minimal, home) == [
        f"apps.pages[0].regions.hero[0].props.tiles: {on}: [{{'kind': 'in_stage'}}] is too short",
        f"apps.pages[0].regions.hero[0].props.tiles[0]: {on}: 'stage' is a required property",
    ]
    # issue 459: a title, and 8 tiles at most
    strip["props"] = {"title": "Pipeline", "tiles": [{"kind": "done"}] * 8}
    assert errors(minimal, home) == []
    strip["props"]["tiles"] = [{"kind": "done"}] * 9
    [error] = errors(minimal, home)
    assert error.endswith("is too long")


def test_issue_459_older_kpi_strip_versions_keep_their_4_tiles() -> None:
    versions = catalogue.load()["blocks"]["kpi_strip"]
    props = {v: m["props"]["properties"] for v, m in versions.items()}
    assert {v: p["tiles"]["maxItems"] for v, p in props.items()} == {"1": 4, "2": 4, "3": 8, "4": 8}
    assert [v for v, p in props.items() if "title" in p] == ["3", "4"]


def test_kpi_tiles_and_case_table_stages_are_stages_of_their_flow(minimal: dict[str, Any]) -> None:
    """#94: a tile or table scoped to a stage its flow doesn't have would just show nothing."""
    stages = [s["key"] for s in minimal["flows"][0]["stages"]]
    tiles = [{"kind": "in_stage", "stage": stages[0]}, {"kind": "done", "stage": "nowhere"}]
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {
            "hero": [{"block": "kpi_strip", "props": {"tiles": tiles}}],
            "main": [{"block": "case_table", "props": {"stages": [stages[0], "gone"]}}],
        },
    }
    flow = minimal["flows"][0]["key"]
    assert errors(minimal, home) == [
        "apps.pages[0].regions.hero[0].props.tiles[1].stage: page 'home', region 'hero':"
        f" block 'kpi_strip': 'nowhere' is not a stage of flow '{flow}'",
        "apps.pages[0].regions.main[0].props.stages[1]: page 'home', region 'main':"
        f" block 'case_table': 'gone' is not a stage of flow '{flow}'",
    ]
    tiles[1]["stage"] = stages[-1]
    home["regions"]["main"][0]["props"]["stages"] = stages
    assert errors(minimal, home) == []


def test_s3_40_presentation_blocks_name_stages_and_kpis_of_the_document(
    minimal: dict[str, Any],
) -> None:
    """welcome_hero's tiles and trend_chart's measure name a stage of their flow and a KPI."""
    stages = [s["key"] for s in minimal["flows"][0]["stages"]]
    tiles = [{"kind": "in_stage", "stage": "nowhere"}, {"kind": "kpi", "kpi": "nope"}]
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {
            "hero": [{"block": "welcome_hero", "props": {"tiles": tiles, "summary": "tasks"}}],
            "main": [
                {"block": "trend_chart", "props": {"measure": {"stage_done": "gone"}}},
                {"block": "trend_chart", "props": {"measure": {"kpi": "nope"}}},
                {"block": "case_table", "props": {"subtitle_fields": ["site_name"]}},
                {"block": "case_table", "props": {"status_of": "ghosts"}},
            ],
        },
    }
    flow = minimal["flows"][0]["key"]
    hero = "page 'home', region 'hero': block 'welcome_hero'"
    main = "page 'home', region 'main': block 'trend_chart'"
    assert errors(minimal, home) == [
        f"apps.pages[0].regions.hero[0].props.tiles[0].stage: {hero}:"
        f" 'nowhere' is not a stage of flow '{flow}'",
        f"apps.pages[0].regions.hero[0].props.tiles[1].kpi: {hero}: 'nope' is not a KPI",
        f"apps.pages[0].regions.main[0].props.measure.stage_done: {main}:"
        f" 'gone' is not a stage of flow '{flow}'",
        f"apps.pages[0].regions.main[1].props.measure.kpi: {main}: 'nope' is not a KPI",
        "apps.pages[0].regions.main[3].props.status_of: page 'home', region 'main': block"
        " 'case_table': 'ghosts' is not a department",
    ]
    home["regions"]["hero"][0]["props"]["tiles"] = [{"kind": "in_stage", "stage": stages[0]}]
    home["regions"]["main"] = [
        {"block": "trend_chart", "props": {"measure": {"stage_done": stages[-1]}}},
        {"block": "trend_chart", "props": {"measure": {"started": True}, "ranges": [3, 12]}},
    ]
    assert errors(minimal, home) == []


@pytest.mark.parametrize(
    ("kpi", "fits"),
    [
        ({"type": "count", "per": "month"}, True),
        ({"type": "open", "per": "month"}, False),  # a snapshot: adding them up means nothing
        ({"type": "duration", "per": "month"}, False),  # medians
        ({"type": "count", "per": "week"}, False),
        ({"type": "count"}, False),  # no series at all
    ],
)
@pytest.mark.parametrize(
    "chart", [("trend_chart", {}), ("case_chart", {"design": "line"})], ids=lambda c: c[0]
)
def test_s3_40_a_trend_charts_a_monthly_count_kpi_only(
    minimal: dict[str, Any], kpi: dict[str, Any], fits: bool, chart: tuple[str, dict[str, Any]]
) -> None:
    """Review of PR 303: a trend adds up its KPI's monthly points, which only means something
    for a count per month."""
    stages = [s["key"] for s in minimal["flows"][0]["stages"]]
    extra = {"from": stages[0], "to": stages[-1]} if kpi["type"] == "duration" else {}
    to = {} if kpi["type"] == "open" else {"to": stages[-1]}
    minimal["kpis"] = [{"key": "k", "label": "K", **to, **kpi, **extra}]
    block, look = chart
    placed = {"block": block, "props": {"measure": {"kpi": "k"}, **look}}
    home = {"key": "home", "layout": "standard", "regions": {"main": [placed]}}
    found = errors(minimal, home)
    if fits:
        assert found == []
    else:
        assert found == [
            "apps.pages[0].regions.main[0].props.measure.kpi: page 'home', region 'main':"
            f" block '{block}': 'k' is not a count per month: a trend adds it up"
        ]


def test_s3_36_case_table_tabs_validate_on_v2_and_name_stages_of_their_flow(
    minimal: dict[str, Any],
) -> None:
    """S3-36: `tabs` is case_table v2 (a page without it still passes v1, D14); a tab's stage is
    one of its flow's, and an in_stage tab needs one."""
    stages = [s["key"] for s in minimal["flows"][0]["stages"]]
    flow = minimal["flows"][0]["key"]
    tabs: list[dict[str, Any]] = [
        {"kind": "in_stage", "stage": stages[0], "label": "Launching"},
        {"kind": "closed", "stage": "gone"},
    ]
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {"main": [{"block": "case_table", "props": {"tabs": tabs}}]},
    }
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[0].props.tabs[1].stage: page 'home', region 'main':"
        f" block 'case_table': 'gone' is not a stage of flow '{flow}'",
    ]
    tabs[1] = {"kind": "in_stage"}
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[0].props.tabs[1]: page 'home', region 'main':"
        " block 'case_table': 'stage' is a required property",
    ]
    tabs[1] = {"kind": "closed"}
    assert errors(minimal, home) == []


def test_s3_36_two_case_table_tabs_may_not_share_a_kind_and_stage(minimal: dict[str, Any]) -> None:
    """S3-36: two tabs of one kind and stage are one `?tab=`: picking one would pick both."""
    stage = minimal["flows"][0]["stages"][0]["key"]
    tabs: list[dict[str, Any]] = [
        {"kind": "open_cases", "label": "A"},
        {"kind": "closed", "stage": stage},
        {"kind": "open_cases", "label": "B"},
        {"kind": "closed", "stage": stage, "label": "Again"},
    ]
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {"main": [{"block": "case_table", "props": {"tabs": tabs}}]},
    }
    on = "page 'home', region 'main': block 'case_table'"
    assert errors(minimal, home) == [
        f"apps.pages[0].regions.main[0].props.tabs[2]: {on}: tab 2 has the same kind 'open_cases'"
        " as tab 0",
        f"apps.pages[0].regions.main[0].props.tabs[3]: {on}: tab 3 has the same kind 'closed'"
        f" and stage '{stage}' as tab 1",
    ]
    tabs[2:] = [{"kind": "open_cases", "stage": stage}]  # another stage is another tab
    assert errors(minimal, home) == []


def test_a_case_block_naming_no_flow_is_an_error_not_the_first_flow(
    minimal: dict[str, Any],
) -> None:
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {"main": [{"block": "case_table", "props": {"flow": "gone"}}]},
    }
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[0].props.flow: page 'home', region 'main':"
        " block 'case_table': 'gone' is not a flow"
    ]
    home["regions"]["main"][0]["props"]["flow"] = minimal["flows"][0]["key"]
    assert errors(minimal, home) == []


def test_a_block_its_region_doesnt_take_and_a_full_region(minimal: dict[str, Any]) -> None:
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {
            "main": [{"block": "case_header"}, {"block": "kpi_tile"}],
            "hero": [{"block": "task_inbox"}, {"block": "task_inbox"}],
        },
    }
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[0].block: page 'home': region 'main' of layout 'standard'"
        " doesn't take block 'case_header'",
        "apps.pages[0].regions.main[1].block: page 'home': unknown block 'kpi_tile'",
        "apps.pages[0].regions.hero: page 'home': region 'hero' holds at most 1",
        "apps.pages[0].regions.hero[0].block: page 'home': region 'hero' of layout 'standard'"
        " doesn't take block 'task_inbox'",
        "apps.pages[0].regions.hero[1].block: page 'home': region 'hero' of layout 'standard'"
        " doesn't take block 'task_inbox'",
    ]


def test_the_look_is_a_registered_preset_and_accent(minimal: dict[str, Any]) -> None:
    # catalogue.json lists the shell's presets and accents (@zm/ui theme.ts); the shell would only
    # fall back to quartz and the preset's accent for anything else
    minimal["apps"] = {"theme": "warm", "accent": "copper"}
    assert validate(minimal) == []
    minimal["apps"] = {"theme": "neon", "accent": "chartreuse"}
    assert [str(e) for e in validate(minimal)] == [
        "apps.theme: unknown theme preset 'neon'",
        "apps.accent: unknown accent 'chartreuse'",
    ]


def test_a_case_page_needs_a_flow(minimal: dict[str, Any]) -> None:
    site = {"key": "site", "layout": "case", "regions": {"header": [{"block": "case_header"}]}}
    assert errors(minimal, site) == ["apps.pages[0].flow: page 'site': layout 'case' needs flow"]


def case_page(tabs: list[dict[str, Any]] | None) -> dict[str, Any]:
    regions = {"header": [{"block": "case_header"}], "tasks": [{"block": "case_tasks"}]}
    page = {"key": "site", "layout": "case", "flow": "site_launch", "regions": regions}
    return page if tabs is None else page | {"tabs": tabs}


@pytest.mark.parametrize(
    "tabs",
    [
        None,
        [{"region": "tasks"}, {"region": "documents", "label": "Files"}],
        [{"region": "tasks", "label": "Overview"}, {"region": "overview", "label": "Tasks"}],
    ],
)
def test_464_a_case_page_may_order_and_name_its_tabs(
    minimal: dict[str, Any], tabs: list[dict[str, Any]] | None
) -> None:
    assert errors(minimal, case_page(tabs)) == []


@pytest.mark.parametrize(
    ("tabs", "problem"),
    [
        ([{"region": "files"}], "[0].region: page 'site': layout 'case' has no tab 'files'"),
        ([{"region": "header"}], "[0].region: page 'site': layout 'case' has no tab 'header'"),
        (
            [{"region": "tasks"}, {"region": "tasks", "label": "To do"}],
            "[1].region: page 'site': tab 'tasks' is listed twice",
        ),
        (
            [{"region": "tasks", "label": "Work"}, {"region": "documents", "label": "work"}],
            "[1].label: page 'site': two tabs are named 'work'",
        ),
        (  # Activity isn't listed: it comes after the listed ones, under its own name
            [{"region": "documents", "label": "Activity"}],
            "[0].label: page 'site': two tabs are named 'Activity'",
        ),
        ([{"region": "tasks", "label": "  "}], "[0].label: String should have at least 1 char"),
        ([{"region": "tasks", "label": "x" * 31}], "[0].label: String should have at most 30 char"),
        ([], ": List should have at least 1 item"),
    ],
)
def test_464_tabs_that_cant_be_drawn_are_refused(
    minimal: dict[str, Any], tabs: list[dict[str, Any]], problem: str
) -> None:
    [error] = errors(minimal, case_page(tabs))
    assert error.startswith(f"apps.pages[0].tabs{problem}")


def test_464_only_a_case_page_has_tabs(minimal: dict[str, Any]) -> None:
    home = {"key": "home", "layout": "standard", "tabs": [{"region": "main"}]}
    assert errors(minimal, home) == [
        "apps.pages[0].tabs: page 'home': only a page of layout 'case' has tabs"
    ]


def test_an_unknown_layout_or_region(minimal: dict[str, Any]) -> None:
    dash = {"key": "dash", "layout": "dashboard"}
    home = {"key": "home", "layout": "standard", "regions": {"sidebar": [{"block": "task_inbox"}]}}
    assert errors(minimal, dash, home) == [
        "apps.pages[0].layout: page 'dash': unknown layout 'dashboard'",
        "apps.pages[1].regions.sidebar: page 'home': layout 'standard' has no region 'sidebar'",
    ]


def test_props_are_checked_against_the_blocks_manifest(minimal: dict[str, Any]) -> None:
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {"main": [{"block": "task_inbox", "props": {"scope": "all", "color": "red"}}]},
    }
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[0].props: page 'home', region 'main': block 'task_inbox':"
        " Additional properties are not allowed ('color' was unexpected)",
        "apps.pages[0].regions.main[0].props.scope: page 'home', region 'main': block"
        " 'task_inbox': 'all' is not one of ['mine', 'team']",
    ]


def test_props_of_any_registered_version_pass(
    minimal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # task_inbox v2 renames `scope` to `audience`: a page names no version, so one built on v1
    # stays valid (the shell draws v1 for it); props neither version takes get v2's errors.
    ui = copy.deepcopy(catalogue.load())
    v1 = ui["blocks"]["task_inbox"]["1"]
    props = {**v1["props"], "properties": {"audience": {"enum": ["me"]}}}
    ui["blocks"]["task_inbox"] = {"1": v1, "2": {**v1, "version": 2, "props": props}}
    monkeypatch.setattr(catalogue, "load", lambda: ui)
    home = {
        "key": "home",
        "layout": "standard",
        "regions": {
            "main": [
                {"block": "task_inbox", "props": {"scope": "team"}},
                {"block": "task_inbox", "props": {"audience": "me"}},
                {"block": "task_inbox", "props": {"scope": "me"}},
            ]
        },
    }
    assert errors(minimal, home) == [
        "apps.pages[0].regions.main[2].props: page 'home', region 'main': block 'task_inbox':"
        " Additional properties are not allowed ('scope' was unexpected)",
    ]


# --- names in block props (issue 469) --------------------------------------------------------


def named(doc: dict[str, Any], block: str, props: dict[str, Any], **page: Any) -> list[str]:
    """What validation says of one block's props, without the page's own prefix."""
    region = next(
        r["key"]
        for r in catalogue.load()["layouts"][page.get("layout", "standard")]["regions"]
        if block in r["allowed_blocks"]
    )
    placed = {"regions": {region: [{"block": block, "props": props}]}}
    found = errors(doc, {"key": "p", "layout": "standard", **page, **placed})
    prefix = f"apps.pages[0].regions.{region}[0].props."
    return [e.removeprefix(prefix).replace(f"page 'p', region '{region}': ", "") for e in found]


@pytest.fixture
def launch(minimal: dict[str, Any]) -> dict[str, Any]:
    """`minimal` with a CA code and an opening date on the start form, and a second flow."""
    minimal["fields"] |= {
        "ca_code": {"type": "text", "label": "CA code"},
        "opens_on": {"type": "date", "label": "Opens on"},
    }
    form = minimal["forms"][minimal["flows"][0]["start"]["form"]]
    form["sections"][0]["rows"] += [[{"field": "ca_code"}], [{"field": "opens_on"}]]
    minimal["forms"]["visit"] = {
        "sections": [{"key": "visit", "title": "Visit", "rows": [[{"field": "opens_on"}]]}]
    }
    visit = copy.deepcopy(minimal["flows"][0]) | {"key": "visit", "name": "Visit"}
    visit["start"]["form"] = "visit"
    visit["case_code"] = {"pattern": "V-{seq:4}"}
    visit["stages"] = [
        {
            "key": "visiting",
            "name": "Visiting",
            "department": visit["stages"][0]["department"],
            "tasks": [
                {
                    "id": "visit_do",
                    "name": "Visit",
                    "performer": {
                        "department": visit["stages"][0]["department"],
                        "level": 1,
                    },
                }
            ],
        }
    ]
    minimal["flows"].append(visit)
    assert validate(minimal) == []
    return minimal


FIELD = "a field of flow 'site_launch'"


def test_a_misspelt_column_is_refused_with_the_block_and_the_nearest_name(
    launch: dict[str, Any],
) -> None:
    props = {"columns": ["code", "title", "status_label", "ca_code"]}
    assert named(launch, "case_table", props) == []
    assert named(launch, "case_table", {"columns": ["code", "ca_cod"]}) == [
        f"columns[1]: block 'case_table': 'ca_cod' is not {FIELD}; did you mean 'ca_code'?"
    ]
    # a built-in column is suggested too; nothing near is said when nothing is
    assert named(launch, "case_table", {"columns": ["Statuss", "zzz"]}) == [
        f"columns[0]: block 'case_table': 'Statuss' is not {FIELD}; did you mean 'status'?",
        f"columns[1]: block 'case_table': 'zzz' is not {FIELD}",
    ]


def test_a_list_and_a_header_take_any_field_the_flow_fills(launch: dict[str, Any]) -> None:
    """Issue 462: one only a later step fills too, but not one only another flow fills."""
    launch["fields"]["fit_out"] = {"type": "text", "label": "Fit out"}
    launch["forms"]["visit_form"] = {
        "sections": [{"key": "v", "title": "V", "rows": [[{"field": "fit_out"}]]}]
    }
    launch["flows"][1]["stages"][0]["tasks"][0]["form"] = "visit_form"
    table = {"columns": ["fit_out"], "subtitle_fields": ["fit_out"], "filters": ["fit_out"]}
    assert named(launch, "case_table", {"flow": "visit", **table}) == []
    header = {"title_field": "fit_out", "fields": ["fit_out"]}
    assert named(launch, "case_header", header, layout="case", flow="visit") == []
    assert named(launch, "case_table", {"columns": ["fit_out"]}) == [
        f"columns[0]: block 'case_table': 'fit_out' is not {FIELD}"
    ]


@pytest.mark.parametrize(
    ("block", "props", "page", "said"),
    [
        ("case_table", {"subtitle_fields": ["code"]}, {}, f"'code' is not {FIELD}"),
        ("case_table", {"filters": ["ca_cod"]}, {}, f"'ca_cod' is not {FIELD}"),
        ("case_table", {"flow": "visit", "columns": ["ca_code"]}, {}, "field of flow 'visit'"),
        ("case_header", {"title_field": "ca_cod"}, {"flow": "site_launch"}, "'ca_code'?"),
        ("case_header", {"fields": ["ca_code"]}, {"flow": "visit"}, "field of flow 'visit'"),
        ("case_fields", {"sections": ["nope"]}, {"flow": "visit"}, "is not a section on the start"),
        ("document_checklist", {"fields": ["ca_code"]}, {"flow": "visit"}, "not a document field"),
        (
            "trend_chart",
            {"measure": {"started": True}, "planned_field": "ca_code"},
            {},
            "'ca_code' is not a date field on the start form",
        ),
        ("activity_feed", {"flow": "vist"}, {}, "'vist' is not a flow; did you mean 'visit'?"),
        ("flow_map", {"flow": "vist"}, {}, "'vist' is not a flow"),
        ("stage_pipeline", {"flow": "vist"}, {}, "'vist' is not a flow"),
        ("task_inbox", {"flow": "vist"}, {}, "'vist' is not a flow"),
    ],
)
def test_every_kind_of_name_is_checked_in_the_blocks_own_flow(
    launch: dict[str, Any], block: str, props: dict[str, Any], page: dict[str, Any], said: str
) -> None:
    page = {"layout": "case", **page} if "flow" in page else page
    found = named(launch, block, props, **page)
    assert len(found) == 1 and said in found[0], found


def test_names_that_exist_pass(launch: dict[str, Any]) -> None:
    case = {"layout": "case", "flow": "visit"}
    # `_other` is where the case page lists values its form no longer places
    assert named(launch, "case_fields", {"sections": ["visit", "_other"]}, **case) == []
    planned = {"measure": {"started": True}, "planned_field": "opens_on"}
    assert named(launch, "trend_chart", planned) == []
    slot = {"type": "document", "label": "Photo", "document": {"accept": ["jpg"]}}
    launch["fields"]["photo"] = slot
    launch["forms"]["step"] = {
        "sections": [{"key": "s", "title": "S", "rows": [[{"field": "photo"}]]}]
    }
    launch["flows"][1]["stages"][0]["tasks"][0]["form"] = "step"
    assert named(launch, "document_checklist", {"fields": ["photo"]}, **case) == []  # a step's


def test_a_wrong_flow_or_start_form_is_said_once_not_for_every_name_in_it(
    launch: dict[str, Any],
) -> None:
    props = {"flow": "vist", "columns": ["ca_cod"], "stages": ["gone"]}
    assert named(launch, "case_table", props) == [
        "flow: block 'case_table': 'vist' is not a flow; did you mean 'visit'?"
    ]
    page = {"key": "p", "layout": "case", "flow": "vist"}
    page["regions"] = {"header": [{"block": "case_header", "props": {"fields": ["ca_cod"]}}]}
    assert errors(launch, page) == [
        "apps.pages[0].flow: unknown flow 'vist'; did you mean 'visit'?"
    ]
    launch["flows"][0]["start"]["form"] = "gone"
    found = named(launch, "case_table", {"columns": ["ca_code"]})
    assert found and not [e for e in found if e.startswith("columns")]


def test_a_live_release_with_a_wrong_name_still_passes(launch: dict[str, Any]) -> None:
    """`rules=False`, the deploy gate: the page draws, with an empty column."""
    assert named(launch, "case_table", {"columns": ["ca_cod"]})
    assert validate(launch, rules=False) == []


def test_statuses_and_lists_are_checked_once_a_block_names_them(
    launch: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No block takes one yet: a new one is checked by what its manifest declares."""
    ui = copy.deepcopy(catalogue.load())
    ui["blocks"]["board"] = {
        "1": {
            "version": 1,
            "props": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "x-zm-holds": "status"},
                    "list": {"type": "string", "x-zm-holds": "list"},
                    "note": {"type": "string", "x-zm-holds": "text"},
                },
            },
        }
    }
    for region in ui["layouts"]["standard"]["regions"]:
        region["allowed_blocks"].append("board")
    monkeypatch.setattr(catalogue, "load", lambda: ui)
    launch["flows"][0]["statuses"] = [{"key": "with_vendor", "label": "With the vendor"}]
    column = {"key": "city", "label": "City", "type": "text"}
    launch["lists"] = [{"key": "cities", "label": "Cities", "columns": [column]}]
    fits = {"status": "with_vendor", "list": "cities", "note": "anything"}
    assert named(launch, "board", fits) == []
    assert named(launch, "board", {"status": "with_vendr", "list": "citys"}) == [
        "status: block 'board': 'with_vendr' is not a status of flow 'site_launch'; did you mean"
        " 'with_vendor'?",
        "list: block 'board': 'citys' is not a list; did you mean 'cities'?",
    ]


def test_a_name_inside_all_of_or_a_condition_is_checked_too() -> None:
    held = {"type": "string", "x-zm-holds": "list"}
    schema = {
        "properties": {"kind": {"enum": ["a", "b"]}},
        "allOf": [{"properties": {"every": held}}],
        "if": {"properties": {"kind": {"const": "a"}}},
        "then": {"properties": {"one": held}},
        "else": {"properties": {"other": held}},
    }
    values = {"every": "x", "one": "x", "other": "x"}

    def found(kind: str) -> list[Any]:
        return [n.at for n in page_names._walk(schema, {"kind": kind, **values}, ())]

    assert found("a") == [("every",), ("one",)]
    assert found("b") == [("every",), ("other",)]


def test_validation_knows_every_kind_a_manifest_can_declare() -> None:
    meta = json.loads((catalogue.CATALOGUE_FILE.parent / "manifest.schema.json").read_text())
    kinds = set(meta["$defs"]["holds"]["enum"]) - {"text"}
    assert kinds == page_names.IN_DOC.keys() | page_names.IN_FLOW.keys()
    assert page_names.FIELDS < kinds


# --- page warnings (S3-43): advice for a page that doesn't look finished ---------------------


def warnings(doc: dict[str, Any], *pages: dict[str, Any]) -> list[str]:
    menu = [{"page": p["key"], "label": p["key"], "visible_to": ["*"]} for p in pages]
    doc["apps"] = {"pages": list(pages), "nav": menu}
    assert validate(doc) == []  # advice only: the pages themselves are valid
    return [str(e) for e in page_warnings(WorkflowV1.model_validate(doc))]


def page(key: str, **regions: list[dict[str, Any]]) -> dict[str, Any]:
    return {"key": key, "layout": "standard", "regions": regions}


TABLE = {"block": "case_table", "props": {"flow": "site_launch"}}
CARDS = {"block": "case_table", "props": {"view": "cards"}}
HERO = {"block": "welcome_hero", "props": {"tiles": [{"kind": "open_cases"}]}}


def test_a_lone_table_with_no_hero_is_a_warning(minimal: dict[str, Any]) -> None:
    found = warnings(minimal, page("sites", main=[TABLE]), page("empty"))
    assert found == [
        "apps.pages[0]: page 'sites' is a single table with no hero:"
        " add a hero or metric block, or show the cases as cards"
    ]


@pytest.mark.parametrize(
    "regions",
    [
        {"hero": [HERO], "main": [TABLE]},  # a hero above it
        {"main": [TABLE, {"block": "task_inbox"}]},  # not alone
        {"main": [TABLE], "aside": [{"block": "stage_pipeline"}]},
        {"main": [CARDS]},  # cards, not a table
    ],
)
def test_a_table_with_company_is_no_warning(
    minimal: dict[str, Any], regions: dict[str, Any]
) -> None:
    minimal["flows"][0]["stages"][0]["short"] = "Qualify"
    assert warnings(minimal, page("sites", **regions)) == []


def test_a_long_stage_name_with_no_short_one_warns_once_its_flow_shows_cards(
    minimal: dict[str, Any],
) -> None:
    assert warnings(copy.deepcopy(minimal), page("sites", hero=[HERO], main=[TABLE])) == []
    assert warnings(copy.deepcopy(minimal), page("sites", main=[CARDS])) == [
        "flows[0].stages[0].short: stage 'bd_qualification' has no short name:"
        " its strip will show the full name 'BD - Qualification'"
    ]
    stage = minimal["flows"][0]["stages"][0]
    stage["short"] = "Qualify"
    assert warnings(copy.deepcopy(minimal), page("sites", main=[CARDS])) == []
    stage.update(short=None, name="Qualify")  # fits as it is
    assert warnings(minimal, page("sites", main=[CARDS])) == []


def block(name: str, **props: Any) -> dict[str, Any]:
    return {"block": name, "props": props}


def test_what_doesnt_go_together_names_the_page_and_the_block(minimal: dict[str, Any]) -> None:
    """Issue 730. These were rules of the design library that nothing checked on a draft."""
    rail = block("case_search", layout="filter_rail", filters=["stage"], ground="light")
    line = block("case_search", layout="one_line", filters=["stage"], ground="light")
    ranked = {"design": "ranked", "by": "stage"}

    def said(**regions: list[dict[str, Any]]) -> list[str]:
        return warnings(copy.deepcopy(minimal), page("home", **regions))

    at = "apps.pages[0].regions.{}: page 'home', region '{}': block '{}' "
    [two] = said(hero=[rail], main=[rail])
    assert two.startswith(at.format("main[0]", "main", "case_search") + "is a second search")
    strong = [block("case_chart", **ranked, tone=t) for t in ("solid", "deep", "bright", "soft")]
    [third] = said(main=strong)
    assert third.startswith(at.format("main[2]", "main", "case_chart") + "is the third in a strong")
    # the search is in the look's strong colour unless it says light; a map is drawn deep
    bold = block("case_search", layout="filter_rail", filters=["stage"])
    city = block("case_chart", design="map", by="stage")
    assert len(said(main=[bold, city, strong[0]])) == 1 and said(main=[bold, city]) == []
    greet = block("welcome_hero", behind="ripple")
    [moving] = said(hero=[greet], main=[line])
    assert "brings a second moving background" in moving
    assert said(hero=[greet], main=[rail]) == [] and said(main=[line]) == []
    unused = block(rail["block"], **rail["props"], behind="dither")  # a rail draws none
    assert said(hero=[greet], main=[unused]) == []
    [bar] = said(main=[block("case_chart", design="ranked", by="status")])
    assert "always one bar" in bar
    assert said(main=[block("case_chart", design="ranked", by="status", count="all")]) == []


def test_a_case_page_draws_its_own_flow(minimal: dict[str, Any]) -> None:
    first = minimal["flows"][0]["key"]

    def said(**props: str) -> list[str]:
        regions = {"overview": [block("flow_map", **props)]}
        case = {"key": "case", "layout": "case", "flow": first, "regions": regions}
        minimal["apps"] = {"pages": [case]}
        read = WorkflowV1.model_validate(minimal, context={"structural_only": True})
        return [str(e) for e in page_warnings(read)]

    assert said() == [] and said(flow=first) == []
    [other] = said(flow="vendor")
    assert f"draws flow 'vendor' on a case page of flow '{first}'" in other


def test_the_design_library_names_what_the_client_has(minimal: dict[str, Any]) -> None:
    """case_search and case_chart are checked by their manifests (`x-zm-holds`), and a chart takes
    either a measure over time or what it counts by."""
    flow = minimal["flows"][0]["key"]
    field = next(iter(minimal["forms"][minimal["flows"][0]["start"]["form"]]["sections"]))
    name = field["rows"][0][0]["field"]

    def said(block: str, props: dict[str, Any]) -> list[str]:
        regions = {"main": [{"block": block, "props": props}]}
        return errors(minimal, {"key": "home", "layout": "standard", "regions": regions})

    search = {"layout": "filter_rail", "filters": [name, "stage", "status"]}
    assert said("case_search", search) == []
    assert said("case_search", {**search, "filters": ["nowhere"]})[0].startswith(
        "apps.pages[0].regions.main[0].props.filters[0]: page 'home', region 'main': block"
        f" 'case_search': 'nowhere' is not a field of flow '{flow}'"
    )
    assert said("case_search", {**search, "behind": "fireworks"}) != []
    assert said("case_chart", {"design": "ranked", "by": "stage", "tone": "solid"}) == []
    assert said("case_chart", {"design": "skyline", "measure": {"started": True}}) == []
    assert said("case_chart", {"design": "skyline", "by": "stage"}) != []
    assert said("case_chart", {"design": "map", "measure": {"started": True}}) != []

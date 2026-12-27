"""The agent's UI tools (#39): pages, blocks and the menu, checked against the layout and block
manifests (catalogue.json, #37) when the draft validates. test_tools runs a row per tool; these
are the acceptance criteria and the refusals, on the Matrix Retail draft held in memory."""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from zm_api.agent import tools

from ..test_publish_unit import matrix_retail
from .test_tools import ARGS, OWNER, Doc, call, held, page, sent  # noqa: F401 (held: the fixture)

INBOX = {
    "page": "home",
    "region": "main",
    "block": "task_inbox",
    "props": {"scope": "team"},
    "index": None,
}
NEW_PAGE = {
    "key": "store",
    "layout": "standard",
    "department": None,
    "flow": None,
    "visible_to": None,
    "tabs": None,
    "backdrop": None,
}

# (tool, arguments, the problem it is refused with as `path: message`; None = done)
CASES: list[tuple[str, Doc, str | None]] = [
    ("place_block", INBOX, None),
    (
        "place_block",
        {**INBOX, "props": {"scope": "all"}},
        "apps.pages[0].regions.main[2].props.scope: page 'home', region 'main': block"
        " 'task_inbox': 'all' is not one of ['mine', 'team']",
    ),
    (
        "place_block",
        {**INBOX, "region": "sidebar"},
        "apps.pages[0].regions.sidebar: page 'home': layout 'standard' has no region 'sidebar'",
    ),
    (
        "place_block",
        {**INBOX, "region": "aside", "block": "case_table", "props": {}},
        "apps.pages[0].regions.aside[1].block: page 'home': region 'aside' of layout 'standard'"
        " doesn't take block 'case_table'",
    ),
    (
        "place_block",
        {**INBOX, "block": "kpi_tiles", "props": {}},
        "apps.pages[0].regions.main[2].block: page 'home': unknown block 'kpi_tiles'",
    ),
    ("place_block", {**INBOX, "index": 3}, "No position 3 in region 'main' of page 'home'"),
    ("place_block", {**INBOX, "page": "nope"}, "No page 'nope'"),
    (
        "update_block",
        {"page": "home", "region": "main", "index": 0, "props": {"scope": "all"}},
        "apps.pages[0].regions.main[0].props.scope: page 'home', region 'main': block"
        " 'task_inbox': 'all' is not one of ['mine', 'team']",
    ),
    (
        "update_block",
        {"page": "home", "region": "aside", "index": 1, "props": {}},
        "No block 1 in region 'aside' of page 'home'",
    ),
    (
        "remove_block",
        {"page": "home", "region": "main", "index": -1},
        "No block -1 in region 'main' of page 'home'",
    ),
    ("set_page", NEW_PAGE, None),
    (
        "set_page",
        {**NEW_PAGE, "layout": "case"},
        "apps.pages[10].flow: page 'store': layout 'case' needs flow",
    ),
    (
        "set_page",
        {**NEW_PAGE, "layout": "grid"},
        "apps.pages[10].layout: page 'store': unknown layout 'grid'",
    ),
    (
        "set_page",  # the page's blocks stay, and `case` has no `main`
        {**NEW_PAGE, "key": "home", "layout": "case", "flow": "store_launch"},
        "apps.pages[0].regions.main: page 'home': layout 'case' has no region 'main'",
    ),
    (
        "set_page",  # `site` is store_launch's
        {**NEW_PAGE, "layout": "case", "flow": "store_launch"},
        "apps.pages[10].flow: page 'store': flow 'store_launch' already has case page 'site'",
    ),
    (
        "set_nav",
        {"items": [{"page": "nope", "label": "Nope", "icon": "store", "visible_to": ["*"]}]},
        "apps.nav[0].page: unknown page 'nope'",
    ),
    (
        "set_nav",
        {"items": [{"page": "site", "label": "Site", "icon": "store", "visible_to": ["*"]}]},
        "apps.nav[0].page: page 'site' is a case page: it opens on a case, not from the menu",
    ),
    (
        "set_nav",
        {"items": []},
        "apps.nav: the app opens on the menu's first page, so pages need a menu",
    ),
]


def problems(result: Doc) -> list[str]:
    """A refusal's problems as `path: message`, or its summary when it lists none."""
    return [f"{e['path']}: {e['message']}" for e in result.get("errors", [])] or [result["summary"]]


@pytest.mark.parametrize(("tool", "args", "problem"), CASES)
def test_a_ui_edit_is_checked_against_the_manifests(
    held: SimpleNamespace,  # noqa: F811
    tool: str,
    args: Doc,
    problem: str | None,
) -> None:
    result = call(held, tool, sent(tool, args))
    if problem is None:
        assert result["ok"], result
        assert [c["tool"] for c in held.log] == [tool]
    else:  # refused, and the draft is as it was
        assert result["ok"] is False and problem in problems(result), result
        assert held.doc == matrix_retail() and held.log == []


def test_set_page_changes_a_page_and_keeps_its_blocks(held: SimpleNamespace) -> None:  # noqa: F811
    args = {
        "key": "bd",
        "layout": "standard",
        "department": None,
        "flow": "store_launch",
        "visible_to": None,
        "tabs": None,
        "backdrop": None,
    }
    assert call(held, "set_page", sent("set_page", args))["ok"]
    bd = page(matrix_retail(), "bd")
    assert bd["department"] == "bd" and "flow" not in bd
    assert page(held.doc, "bd") == {
        "key": "bd",
        "layout": "standard",
        "flow": "store_launch",
        "regions": bd["regions"],
    }


def test_464_set_page_orders_and_names_a_case_pages_tabs(held: SimpleNamespace) -> None:  # noqa: F811
    site = {**NEW_PAGE, "key": "site", "layout": "case", "flow": "store_launch"}
    tabs = [{"region": "tasks", "label": None}, {"region": "documents", "label": "Files"}]
    assert call(held, "set_page", sent("set_page", {**site, "tabs": tabs}))["ok"]
    kept = [{"region": "tasks"}, {"region": "documents", "label": "Files"}]
    before = page(matrix_retail(), "site")
    assert page(held.doc, "site") == {**before, "tabs": kept}  # its blocks stay
    # get_overview names them, so an edit of the page starts from them
    pages = call(held, "get_overview", {})["data"]["pages"]
    assert [p["tabs"] for p in pages if "tabs" in p] == [kept]
    twice = {**site, "tabs": [tabs[0], tabs[0]]}
    result = call(held, "set_page", sent("set_page", twice))
    assert result["ok"] is False and "listed twice" in str(result)
    for none in (None, []):  # back to the layout's own
        assert call(held, "set_page", sent("set_page", {**site, "tabs": tabs}))["ok"]
        assert call(held, "set_page", sent("set_page", {**site, "tabs": none}))["ok"]
        assert page(held.doc, "site") == before


def test_place_block_puts_it_at_its_index(held: SimpleNamespace) -> None:  # noqa: F811
    assert call(held, "place_block", sent("place_block", {**INBOX, "index": 0}))["ok"]
    assert [b["props"].get("scope") for b in page(held.doc, "home")["regions"]["main"]] == [
        "team",
        "mine",
        None,  # the trend chart (S3-43)
    ]


def test_a_cut_overview_still_names_the_pages_and_get_page_reads_one_whole(
    held: SimpleNamespace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = matrix_retail()["apps"]
    ui = {  # each page without its blocks, and the menu
        "pages": [{k: v for k, v in p.items() if k != "regions"} for p in apps["pages"]],
        "nav": apps["nav"],
    }
    monkeypatch.setattr(tools, "MAX_DATA", len(json.dumps(ui)))  # the overview no longer fits
    overview = call(held, "get_overview", {})
    assert overview["truncated"] is True and "draft_sha256" not in overview
    assert overview["data"].startswith(json.dumps(ui)[:-1])  # the cut keeps them whole
    read = call(held, "get_page", {"page": "management"})
    assert read["data"] == page(matrix_retail(), "management") and "truncated" not in read
    remove = {**ARGS["remove_block"], "draft_sha256": read["draft_sha256"]}
    assert call(held, "remove_block", remove)["ok"]


def test_no_tool_sets_the_theme_or_accent() -> None:
    # D19: the client's theme preset and default accent are picked in the owner console
    schemas = {d["name"]: json.dumps(d["input_schema"]) for d in tools.definitions()}
    assert not [n for n, s in schemas.items() if re.search("theme|accent", n + s)]


def test_an_empty_visible_to_is_refused_not_dropped(held: SimpleNamespace) -> None:  # noqa: F811
    """#56: `_set` drops [] as "no rule" (everyone): set_page refuses it instead."""
    args = {**NEW_PAGE, "key": "bd", "visible_to": []}
    result = call(held, "set_page", sent("set_page", args))
    assert result["ok"] is False and "can't be empty" in str(result)
    assert held.doc == matrix_retail()


def test_an_outside_assistant_puts_home_together_from_the_library(
    held: SimpleNamespace,  # noqa: F811
) -> None:
    """The Home the page recipe describes, over /mcp and with nothing but what its tools answer:
    the recipe with the blocks, the blocks' newest manifests, then one batch."""

    def ask(tool: str, args: Doc) -> Doc:
        result = asyncio.run(tools.call(held.ctx, OWNER, tool, args, via="mcp"))
        assert result["ok"], result
        return result

    found = ask("list_blocks", {})
    recipe = found["recipes"].partition("- Home ")[2].partition("\n- ")[0]
    home = {
        "hero": [("welcome_hero", {"start": True, "find": True, "tiles": [
            {"kind": "open_cases"}, {"kind": "overdue"}, {"kind": "awaiting_me"},
        ]})],
        "main": [
            ("task_inbox", {"scope": "mine", "view": "cards"}),
            ("kpi_strip", {"view": "cards", "title": "Portfolio", "tiles": [
                {"kind": "kpi", "kpi": "sites_launched", "card": "launches_against_plan"},
                {"kind": "kpi", "kpi": "stage_days", "card": "days_in_stage"},
            ]}),
        ],
        "aside": [("case_chart", {"design": "ranked", "by": "stage"}), ("activity_feed", {})],
    }  # fmt: skip
    goes_in = {b["name"]: b["goes_in"].get("standard", []) for b in found["data"]}
    for region, blocks in home.items():
        for block, props in blocks:
            assert f"`{block}`" in recipe and region in goes_in[block]
            taken = ask("get_block_manifest", {"block": block})["data"]["props"]["properties"]
            assert props.keys() <= taken.keys(), block
    at = {"key": "home", "layout": "standard", "department": None, "flow": None}
    ops = [
        *({"tool": "remove_block", "args": {"page": "home", "region": r, "index": 0}}
          for r in ("hero", "main", "main", "aside")),
        {"tool": "set_page", "args": {**at, "visible_to": None, "tabs": None,
                                      "backdrop": {"kind": "light_rays"}}},
        *({"tool": "place_block", "args": {"page": "home", "region": r, "block": b, "props": p}}
          for r, blocks in home.items() for b, p in blocks),
    ]  # fmt: skip
    sha256 = ask("get_page", {"page": "home"})["draft_sha256"]
    ask("apply_batch", {"draft_sha256": sha256, "label": "A new Home", "ops": ops})
    drawn = page(held.doc, "home")
    assert drawn["backdrop"]["kind"] == "light_rays"
    for region, blocks in home.items():
        assert [(b["block"], b["props"]) for b in drawn["regions"][region]] == blocks
    assert [c["tool"] for c in held.log] == ["mcp:apply_batch"]  # one change, one undo

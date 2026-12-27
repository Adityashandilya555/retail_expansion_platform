"""Issue 538: the diff tells every change of a draft in plain words. The first tests walk the
schema itself, so a new setting without words or without a line in the diff fails here."""

import copy
import itertools
import json
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import NoneType, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from zm_api import draft_diff, drafts
from zm_api.agent import tools
from zm_api.templates import load_templates
from zm_schema import models as m
from zm_schema import validate

FIXTURES = Path(__file__).parents[3] / "packages/schema/tests/valid"


def reached(cls: type[BaseModel], seen: set[type[BaseModel]]) -> set[type[BaseModel]]:
    """Every model a workflow document can hold."""

    def inside(hint: Any) -> Iterator[type[BaseModel]]:
        if isinstance(hint, type) and issubclass(hint, BaseModel):
            yield hint
        for arg in get_args(hint):
            yield from inside(arg)

    if cls not in seen:
        seen.add(cls)
        for info in cls.model_fields.values():
            for found in inside(info.annotation):
                reached(found, seen)
    return seen


MODELS = sorted(reached(m.WorkflowV1, set()), key=lambda c: c.__name__)
# told as one phrase, before and after, so their settings need no words of their own
WHOLE = (*draft_diff.SPOKEN, m.OutcomeRef, m.RuleCell)


def test_every_setting_of_the_schema_has_words() -> None:
    """A new setting fails here until `draft_diff.LABELS` (or OWN_LABELS) says what it is."""
    missing = [
        f"{cls.__name__}.{prop}"
        for cls in MODELS
        if cls not in WHOLE
        for prop in cls.model_fields
        if (cls, prop) not in draft_diff.IGNORED
        and not (cls in draft_diff.KINDS and prop in draft_diff.KEYS)
        and (cls, prop) not in draft_diff.OWN_LABELS
        and prop not in draft_diff.LABELS
    ]
    assert missing == []


def test_the_words_name_only_settings_that_exist() -> None:
    settings = {(cls, prop) for cls in MODELS for prop in cls.model_fields}
    for table in ("IGNORED", "OWN_LABELS", "OWN_GROUPS", "UNSET_IS", "UNSET_WORDS"):
        assert set(getattr(draft_diff, table)) <= settings, table
    assert set(draft_diff.LABELS) <= {prop for _, prop in settings}
    assert set(draft_diff.KINDS) <= set(MODELS)


class Filled:
    """A document with every setting of the schema set (unvalidated: a wait step has all three
    kinds of wait), so that a setting added to the schema is in it by itself."""

    def __init__(self, first: int = 0) -> None:
        """`first`: which kind of a union the first place that has one takes."""
        self.first = first
        self.n = itertools.count(1)
        self.turn: dict[str, Iterator[Any]] = {}

    def value(self, hint: Any, within: tuple[type, ...]) -> Any:
        origin, args = get_origin(hint), get_args(hint)
        if origin is Annotated:
            return self.value(args[0], within)
        if origin in (Union, UnionType):
            kinds = [a for a in args if a is not NoneType]
            fits = [k for k in kinds if not self.loops(k, within)] or kinds
            # each place takes the next of the union, so that all of them come up
            turn = self.turn.setdefault(
                repr(fits), itertools.cycle(fits[self.first % len(fits) :] + fits)
            )
            return self.value(next(turn), within)
        if origin is Literal:
            return args[-1]
        if origin is list:
            of = args[0]
            while get_origin(of) is Annotated:
                of = get_args(of)[0]
            many = get_args(of) if get_origin(of) in (Union, UnionType) else (of,)
            if len(within) > 5:  # deep down one kind at a time will do
                return [self.value(args[0], within)]
            return [self.value(a, within) for a in many if not self.loops(a, within)]
        if origin is dict:
            return {f"k{next(self.n)}": self.value(args[1], within)}
        if isinstance(hint, type) and issubclass(hint, BaseModel):
            inner = (*within, hint)
            return hint.model_construct(
                **{p: self.value(i.annotation, inner) for p, i in hint.model_fields.items()}
            )
        plain = {bool: True, int: next(self.n), float: 0.5, date: date(2026, 12, 22)}
        return plain.get(hint, f"v{next(self.n)}")

    def loops(self, hint: Any, within: tuple[type, ...]) -> bool:
        while get_origin(hint) is Annotated:
            hint = get_args(hint)[0]
        return hint in within


def instances(value: Any, at: str = "") -> Iterator[tuple[str, BaseModel]]:
    """Every model in a value, and the setting that holds it."""
    if isinstance(value, BaseModel):
        yield at, value
        for prop in type(value).model_fields:
            yield from instances(getattr(value, prop), f"{type(value).__name__}.{prop}")
    elif isinstance(value, dict | list):
        for v in value.values() if isinstance(value, dict) else value:
            yield from instances(v, at)


def others(was: Any, hint: Any) -> list[Any]:
    """Other values a setting may have. A model is changed through its own settings."""
    if isinstance(was, BaseModel) or "Literal[True]" in str(hint):
        out: list[Any] = []
    elif isinstance(was, list | dict):
        out = [type(was)()]
    elif isinstance(was, bool):
        out = [not was]
    else:
        out = [was + 1000 if isinstance(was, int) else "altered"]
    return out + ([None] if NoneType in get_args(hint) else [])


@pytest.mark.filterwarnings("ignore:Pydantic serializer")
def test_a_change_of_any_setting_is_a_line_of_the_diff() -> None:
    silent, seen, tried = set(), set(), set()
    for first in range(3):  # the later ones for the kinds the first had no place for
        live = Filled(first).value(m.WorkflowV1, ())
        draft = Filled(first).value(m.WorkflowV1, ())
        assert draft_diff.groups(live, draft) == []
        known = set(seen)
        for at, one in instances(draft):
            seen.add(type(one))
            if (at, type(one)) in tried or type(one) in known:  # once for each place it can be
                continue
            tried.add((at, type(one)))
            for prop in type(one).model_fields:
                if (type(one), prop) in draft_diff.IGNORED:
                    continue
                was = getattr(one, prop)
                for value in others(was, type(one).model_fields[prop].annotation):
                    object.__setattr__(one, prop, value)
                    if not draft_diff.groups(live, draft):
                        silent.add(f"{type(one).__name__}.{prop}: {was} → {value}")
                object.__setattr__(one, prop, was)
    assert seen == set(MODELS)  # else a model's settings went untried
    assert silent == set()


# --- what the lines say --------------------------------------------------------------------------


def said(live: dict[str, Any] | None, draft: dict[str, Any]) -> dict[str, list[str]]:
    return {g.key: g.lines for g in drafts.diff(live, draft).groups}


def template(key: str = "matrix-retail") -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == key))


@pytest.fixture
def controlled() -> dict[str, Any]:
    doc = template()
    doc["org"]["roles"] = [{"key": "coo", "name": "COO", "department": "bd"}]
    doc["flows"][0]["controls"] = {"withdraw": {"who": [{"department": "legal", "level": 2}]}}
    assert validate(doc) == []
    return doc


def test_who_may_delete_a_case_for_good_is_always_told_in_full(controlled: dict[str, Any]) -> None:
    """Issue 556: it can't be undone, so whoever publishes reads it, whatever else changed."""
    name = "Flow “Matrix BD - Site lifecycle”"
    bare = copy.deepcopy(controlled)
    del bare["flows"][0]["controls"]
    draft = copy.deepcopy(controlled)
    who = [{"role": "coo"}, {"department": "legal", "level": 2, "or_above": True}]
    draft["flows"][0]["controls"]["delete"] = {"who": who}
    line = (
        f"{name}: cases can be deleted for good, by the COO role; cases can be deleted for good, by"
        " Legal L2 or above; another one of them must agree each time"
    )
    first = said(bare, draft)["people"]
    assert first[0] == line and "withdraw" in first[1]
    assert said(controlled, draft) == {"people": [line]}
    new = draft_diff.groups(None, m.WorkflowV1.model_validate(draft))
    assert next(g for g in new if g.key == "people").lines[0] == line
    gone = f"{name}: nobody may delete its cases for good any more"
    assert said(draft, controlled) == {"people": [gone]}


def test_a_changed_withdraw_control_and_a_moved_role_show(controlled: dict[str, Any]) -> None:
    draft = copy.deepcopy(controlled)
    draft["org"]["roles"][0]["department"] = "legal"
    draft["flows"][0]["controls"]["withdraw"] = {"who": [{"role": "coo"}], "reason_required": True}
    assert said(controlled, draft) == {
        "people": [
            "Role “COO”: department Business development → Legal",
            "Flow “Matrix BD - Site lifecycle”: withdraw: allowed to Legal L2 → the COO role;"
            " withdraw: asks for a reason no → yes",
        ]
    }


def test_the_calendar_and_deadlines_have_their_group() -> None:
    draft = template()
    draft["org"]["calendar"] = {"weekly_off": ["fri", "sat"], "date_on_day_off": "previous"}
    stage = draft["flows"][0]["stages"][0]
    stage["sla_days"] = 9
    stage["tasks"][0]["sla"] = {"due": "P3D"}
    assert said(template(), draft) == {
        "deadlines": [
            "Working calendar: weekly days off Sunday → Friday, Saturday",
            "Working calendar: a deadline's date on a day off the next working day →"
            " the working day before",
            "Stage “BD - Site qualification” in Matrix BD - Site lifecycle: days allowed: 9"
            " (was not set)",
            "Step “Review site draft” in BD - Site qualification: deadline: due 3 days"
            " (was not set)",
        ]
    }


def test_setting_what_an_unset_setting_means_is_no_change() -> None:
    draft = template()
    draft["org"]["calendar"] = {"timezone": "Asia/Kolkata", "weekly_off": ["sun"]}
    draft["org"]["locale"] = m.DEFAULT_LOCALE.model_dump()
    draft["flows"][0]["reassign"] = {"by": "level_above"}
    assert said(template(), draft) == {}


def test_who_takes_over_a_step_reads_with_its_condition() -> None:
    """Issue 501: a changed amount is a change of who may, so it is told."""

    def policy(limit: int) -> dict[str, Any]:
        draft = template()
        draft["org"]["roles"] = [{"key": "cfo", "name": "CFO", "department": "legal"}]
        draft["fields"]["cost"] = {"type": "currency", "label": "Cost"}
        above = {"field": "cost", "op": "gt", "value": limit}
        legal = {"department": "legal", "level": 1}
        step = draft["flows"][0]["stages"][0]["tasks"][0]["id"]
        draft["flows"][0]["reassign"] = {
            "by": [legal, {"role": "cfo", "when": above}],
            "exceptions": [{"step": step, "only": "work", "by": [legal]}],
        }
        return draft

    (line,) = said(policy(5), policy(9))["people"]
    assert line.endswith(
        "Legal L1 or above, the CFO role (if Cost is more than 5)"
        " → Legal L1 or above, the CFO role (if Cost is more than 9)"
    )
    new = said(template(), policy(5))["people"]
    assert any("only work" in x and "Legal L1 or above" in x for x in new), new


def test_who_may_correct_reads_with_what_they_may_correct() -> None:
    """Issue 476."""

    def policy(only: dict[str, Any]) -> dict[str, Any]:
        draft = template()
        legal = {"department": "legal", "level": 1}
        draft["flows"][0]["correct_by"] = [legal | ({"only": only} if only else {})]
        return draft

    (line,) = said(policy({}), policy({"departments": ["legal"]}))["people"]
    assert line.endswith("Legal L1 or above → Legal L1 or above (only what Legal fills in)"), line
    (line,) = said(policy({"fields": ["city"]}), policy({"forms": ["start"]}))["people"]
    start = f"the form “start of {template()['flows'][0]['name']}”"
    assert line.endswith(f"(only City) → Legal L1 or above (only {start})"), line


def test_who_may_be_picked_reads_as_people() -> None:
    draft = template()
    draft["org"]["roles"] = [{"key": "cfo", "name": "CFO", "department": "legal"}]
    region = next(k for k, f in draft["fields"].items() if f["type"] == "select")
    words = draft_diff.Words(draft_diff._read(m.WorkflowV1.model_validate(draft)))
    where = draft["fields"][region]["label"]
    entries = [
        m.PickFrom(department="legal", level=2),
        m.PickFrom(department="legal", or_above=False, region_from=region),
        m.PickRole(role="cfo"),
        m.PickRegion(region_from=region),
    ]
    assert words.items("pick_from", entries) == [
        "Legal L2 or above",
        f"Legal L1 in the region in {where}",
        "the CFO role",
        f"anyone in the region in {where}",
    ]


def test_moves_show_until_they_are_published() -> None:
    draft = template()
    at = {"department": "legal", "level": 2}
    draft["org"]["moves"] = [{"from": at, "to": {**at, "level": 1}}]
    assert said(template(), draft) == {
        "people": ["People who move: Legal L2 → Legal L1 (was not set)"]
    }
    # the release keeps them, publish clears the draft's (issue 332): nothing is left to publish
    assert said(draft, template()) == {}


def test_steps_moved_reordered_and_put_in_a_block() -> None:
    draft = template()
    first, second = draft["flows"][0]["stages"][:2]
    moved = first["tasks"].pop(0)
    second["tasks"].append(moved)
    assert (
        "Step “Review site draft” in BD - LOI: moved from BD - Site qualification to BD - LOI"
        in (said(template(), draft)["flow"])
    )
    draft = template()
    draft["flows"][0]["stages"][0]["tasks"].reverse()
    assert said(template(), draft)["flow"] == [
        "Stage “BD - Site qualification” in Matrix BD - Site lifecycle: the order of the steps"
        " changed"
    ]


def test_a_new_or_removed_step_isnt_a_new_order_of_the_others() -> None:
    draft = template()
    gone = draft["flows"][0]["stages"][0]["tasks"].pop(1)
    lines = said(template(), draft)["flow"]
    assert lines[0] == f"Step removed: {gone['name']} (BD - Site qualification)"
    assert not any("order" in line for line in lines)


def test_every_change_of_the_fixtures_shows_and_no_change_doesnt() -> None:
    for path in FIXTURES.glob("*.json"):
        doc = json.loads(path.read_text())
        assert said(doc, copy.deepcopy(doc)) == {}, path.name
        assert said(None, doc), path.name


def test_a_thing_with_many_changes_gets_more_lines_none_of_them_cut() -> None:
    draft = template()
    f = next(iter(draft["fields"].values()))
    f |= {"label": "Outlet " * 8, "required": True, "help": "Ask the broker. " * 4, "hidden": True}
    f["validate"] = {"min_length": 3, "max_length": 60, "message": "Three letters at least " * 3}
    lines = said(template(), draft)["forms"]
    assert len(lines) > 1 and not any(line.endswith("…") for line in lines)
    assert len({line.split(":")[0] for line in lines}) == 1


def test_a_big_first_draft_stays_short() -> None:
    found = drafts.diff(None, template())
    assert all(len(g.lines) <= 6 for g in found.groups)
    assert max(len(line) for g in found.groups for line in g.lines) <= draft_diff.MAX_LINE


def test_a_long_group_ends_with_how_many_more_and_fits_a_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = template()
    for f in draft["fields"].values():
        f["label"] = "ü" * 150 + f["label"]
    found = drafts.diff(template(), draft)
    [forms] = [g for g in found.groups if g.key == "forms"]
    assert len(forms.lines) == draft_diff.MAX_LINES + 1
    more = len(draft["fields"]) - draft_diff.MAX_LINES
    assert forms.lines[-1].startswith("and ") and str(more) in forms.lines[-1]
    assert "fields" in tools._diff_data(found)
    size = len(json.dumps({"groups": [g.model_dump() for g in found.groups]}))
    monkeypatch.setattr(tools, "MAX_DATA", size)
    data = tools._diff_data(found)  # the words stay whole, the keys go
    assert data == {"groups": [g.model_dump() for g in found.groups]}


def test_a_long_diff_in_another_script_keeps_its_groups_in_a_tool_result() -> None:
    """Each letter is six characters of JSON: 25 lines a group are too many."""
    draft = template()
    for f in draft["fields"].values():
        f["label"] = "दुकान का पता " * 15
    draft["org"]["departments"] = [
        d
        | {
            "name": "विभाग " * 25 + str(i),
            "levels": [lv | {"name": "स्तर " * 30} for lv in d["levels"]],
        }
        for i, d in enumerate(draft["org"]["departments"])
    ]
    for stage in draft["flows"][0]["stages"]:
        stage["name"] = "चरण " * 40
        for t in (t for t in stage["tasks"] if "name" in t):
            t["name"] = "काम " * 40
    found = drafts.diff(template(), draft)
    data = tools._diff_data(found)
    assert len(json.dumps(data)) <= tools.MAX_DATA
    assert [g["key"] for g in data["groups"]] == [g.key for g in found.groups]
    every = draft_diff.compare(*(m.WorkflowV1.model_validate(d) for d in (template(), draft)))
    for g in data["groups"]:
        *told, last = g["lines"]
        left = int(last.split()[1]) if last.startswith("and ") else 0
        assert len(told) + (left or 1) == len(every[g["key"]]), g["key"]


def test_a_manager_and_an_empty_field_read_as_what_they_mean() -> None:
    words = draft_diff.Words(draft_diff._read(m.WorkflowV1.model_validate(template())))
    city = template()["fields"]["city"]["label"]

    def rule(**leaf: Any) -> str:
        return words.spoken(m.FieldCondition.model_validate({"field": "city", **leaf}))

    assert words.spoken(m.ManagerApprover(manager_of="initiator")) == "the manager of the initiator"
    assert words.spoken(m.ManagerApprover(manager_of="city")) == (
        f"the manager of the person in {city}"
    )
    assert rule(op="is_empty") == f"{city} is empty"
    assert rule(op="is_set") == f"{city} is filled"
    assert rule(op="not_in", value=["a_b", "c"]) == f"{city} is none of a_b, c"


def test_a_roles_reach_and_a_deadlines_start_read_as_words(controlled: dict[str, Any]) -> None:
    draft = copy.deepcopy(controlled)
    draft["org"]["roles"][0] |= {"sees": "all", "read_only": True, "may": ["withdraw"]}
    task = draft["flows"][0]["stages"][0]["tasks"][0]
    task["sla"] = {"due": "P2D", "escalate": [{"after": "P1D", "to": "next_level"}]}
    live = copy.deepcopy(draft)
    live["org"]["roles"] = controlled["org"]["roles"]
    task["sla"]["escalate"][0]["from"] = "created"
    lines = said(live, draft)
    assert any("cases they see" in x for x in lines["people"])
    assert any("only looks" in x for x in lines["people"])
    assert any("may do to a case they see" in x for x in lines["people"])
    [line] = lines["deadlines"]
    assert "counted from when it was created" in line


def test_a_kpis_split_reads_as_a_split() -> None:
    """Issue 457: `by` elsewhere says who may reassign."""
    draft = template()
    draft["kpis"].append({"key": "x", "label": "Rent", "type": "sum", "field": "monthly_rent"})
    live = copy.deepcopy(draft)
    draft["kpis"][-1]["by"] = {"field": "city"}
    [line] = said(live, draft)["pages"]
    assert line == "KPI “Rent”: split by: City (was not set)"
    live = copy.deepcopy(draft)
    draft["kpis"][-1] |= {"where": {"field": "city", "value": "pune"}, "range": "1m"}
    lines = said(live, draft)["pages"]
    assert any("only cases where: City is pune" in x for x in lines), lines
    assert any("period: 1m" in x for x in lines), lines


def test_an_approval_steps_own_deadline_reads_as_words(controlled: dict[str, Any]) -> None:
    """Issue 519."""
    new = copy.deepcopy(controlled)
    task = new["flows"][0]["stages"][0]["tasks"][0]
    task["approval"] = {"chain": [{"approver": {"department": "management", "level": 1}}]}
    live = copy.deepcopy(new)
    up = {"after": "P1D", "to": "next_level", "top_level_to": "holders_manager"}
    task["approval"]["chain"][0]["sla"] = {"due": "P2D", "escalate": [up]}
    lines = str(said(live, new))
    assert "its own deadline: due 2 days" in lines


def test_a_case_pages_tabs_read_as_the_tabs_in_order() -> None:
    """Issue 464."""
    live = template()
    [site] = [p for p in live["apps"]["pages"] if p["key"] == "site"]
    draft = copy.deepcopy(live)
    [page] = [p for p in draft["apps"]["pages"] if p["key"] == "site"]
    page["tabs"] = [{"region": "tasks"}, {"region": "documents", "label": "Files"}]
    [line] = said(live, draft)["pages"]
    assert line == "Page “site”: tabs the layout's own → Tasks, Documents as “Files”"
    site["tabs"] = page["tabs"][::-1]
    [line] = said(live, draft)["pages"]
    assert line == "Page “site”: tabs Documents as “Files”, Tasks → Tasks, Documents as “Files”"

"""Issue 844: what a request for a missing approval is, and whom it asks."""

import asyncio
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from zm_api import missing_approvals as ma
from zm_api import recheck
from zm_api.recheck import Run, Verdict

from .test_recheck_unit import FLOW, STEP, appr, asks, by, stage

SURE, UNSURE = Run(None, None, 1, True), Run(None, None, 1, False)


@pytest.mark.parametrize(
    ("was", "verdict", "here", "then"),
    [
        # nothing is written for what the flow asks, asked or decided by itself
        (None, Verdict("before"), {}, "paused"),
        (None, Verdict("asked"), {}, None),
        (None, Verdict("covered"), {}, None),
        (None, Verdict("away"), {}, None),
        (None, Verdict("no"), {}, None),
        (None, Verdict("missing", (SURE,)), {}, "open"),
        (None, Verdict("missing", (UNSURE,)), {}, "watching"),
        # it was sent back to the step while asked: the flow asks, once
        ("open", Verdict("before"), {}, "paused"),
        ("paused", Verdict("asked"), {}, "not_needed"),
        ("paused", Verdict("covered"), {}, "not_needed"),
        ("refused", Verdict("before"), {}, "paused"),
        # at the approval itself, which opened for fewer people
        ("open", Verdict("asked", (SURE,)), {}, "paused"),
        ("paused", Verdict("missing", (SURE,)), {}, "open"),
        # what was asked stays asked, whatever else is read
        ("open", Verdict("missing", (SURE,)), {}, "open"),
        ("refused", Verdict("missing", (SURE,)), {}, "refused"),
        ("to_choose", Verdict("missing", (UNSURE,)), {}, "to_choose"),
        # a value arrived, or was corrected
        ("watching", Verdict("missing", (SURE, UNSURE)), {}, "open"),
        ("open", Verdict("no"), {}, "watching"),
        # a route on that answer leads past it now; the answer may be corrected back
        ("refused", Verdict("away"), {}, "watching"),
        ("watching", Verdict("away"), {}, "watching"),
        # it can't be told, and the site can't go on without knowing
        ("watching", Verdict("missing", (UNSURE,)), {"at_point": True}, "to_choose"),
        # nothing leads the site to the step any more
        ("paused", Verdict("before"), {"at_point": True, "alone": True}, "to_choose"),
        ("paused", Verdict("before"), {"alone": True}, "paused"),
    ],
)
def test_what_a_request_becomes(was: Any, verdict: Verdict, here: Any, then: str | None) -> None:
    assert ma.next_status(was, verdict, **{"at_point": False, "alone": False, **here}) == then


def rule_of(doc: dict[str, Any], step: str) -> recheck.Rule:
    return recheck.flow_rules(doc, FLOW)[("approval", step)]


def asked(link: dict[str, Any], values: dict[str, Any], manager: str | None = None) -> Any:
    """Whom the only approval of `STEP` asks. `manager`: what the People page says."""
    doc = asks(link)
    doc["fields"] |= {
        "picked": {"label": "Picked", "type": "user"},
        "zone": {"label": "Zone", "type": "select"},
    }
    doc["rules"] = {
        "who": {
            "name": "Who approves",
            "inputs": ["ca_amount"],
            "outputs": [{"key": "group", "type": "group"}],
            "rows": [{"when": [{"op": "any"}], "then": {"group": "finance__L2"}}],
        }
    }
    [step] = ma.step_ids(STEP, [link])

    async def managers(*_: Any) -> dict[str, str]:
        return {"picked_manager_1": manager or ""}

    before, ma.tasks.managers = ma.tasks.managers, managers
    try:
        release = SimpleNamespace(workflow=doc)
        found = ma.approver_now(None, release, FLOW, rule_of(doc, step), values, None)  # type: ignore[arg-type]
        return asyncio.run(found)
    finally:
        ma.tasks.managers = before


def link(**who: Any) -> dict[str, Any]:
    return {"approver": who}


def test_every_kind_of_approver_is_the_one_the_flow_would_ask() -> None:
    dev = str(uuid4())
    assert asked(by("legal", 2), {}) == [{"department": "legal", "level": 2}]
    above = link(department="legal", level=2, or_above=True)
    assert [e["level"] for e in asked(above, {})] == [2, 3]
    assert asked(link(role="cfo"), {}) == [{"role": "cfo"}]
    region = link(department="legal", level=2, region_from="zone")
    west = {"department": "legal", "level": 2, "region": "west"}
    assert asked(region, {"zone": "west"}) == [west]
    assert asked(region, {}) == []
    assert asked(link(from_field="picked"), {"picked": dev}) == [{"user": dev}]
    assert asked(link(from_field="picked"), {}) == []
    fallback = {"department": "finance", "level": 1}
    boss = link(manager_of="picked", up=1, fallback=fallback)
    assert asked(boss, {"picked": dev}, manager=dev) == [{"user": dev}]
    assert asked(boss, {"picked": dev}) == [fallback]
    # nobody is picked, so whose manager it is can't be told
    assert asked(boss, {}) == []
    table = link(rule="who", output="group")
    assert asked(table, {"who__group": "legal__L3"}) == [{"department": "legal", "level": 3}]
    # the table wasn't looked up: its default row
    assert asked(table, {}) == [{"department": "finance", "level": 2}]
    up = link(relative="initiator", up=1)
    starts = asks()
    home = ma.tasks._flow(starts, FLOW)["start"]["performers"][0]["department"]  # type: ignore[index]
    assert asked(up, {"initiator_groups": f",{home}__L1,"}) == [{"department": home, "level": 2}]


def test_a_renumbered_level_keeps_the_same_people() -> None:
    moved = {("legal", 3): ("legal", 4)}
    entries = [
        {"department": "legal", "level": 3},
        {"department": "legal", "level": 3, "region": "west"},
        {"role": "cfo"},
        {"user": "u1"},
    ]
    groups = ma.groups_of(entries, moved)
    assert groups == {"legal__L4", "legal__L4__r_west", "role__cfo"}
    assert ma.users_of(entries) == {"u1"}
    doc = asks(by("legal", 2), by("legal", 3))
    assert ma.renamed(doc, appr("legal_L3"), moved) == appr("legal_L4")
    assert ma.renamed(doc, appr("legal_L2"), moved) == appr("legal_L2")


def test_what_was_chosen_holds_per_approval_also_for_a_site_that_finished_meanwhile() -> None:
    doc = asks(by("legal", 2), by("legal", 3))
    two, three = (ma.Passed(rule_of(doc, appr(f"legal_L{n}")), False) for n in (2, 3))
    entry = {"rechecks": [{"rule": appr("legal_L2")}, {"rule": appr("legal_L3")}]}
    entry["asks"] = [appr("legal_L3")]
    assert ma._choice(three, entry | {"choice": "ask"}, {}) == "ask"
    assert ma._choice(two, entry | {"choice": "ask"}, {}) == "keep"
    assert ma._choice(two, entry | {"choice": "reopen"}, {}) == "reopen"
    assert ma._choice(two, None, {}) == "ask"
    group = {two.key: {"choice": "keep"}}
    assert ma._choice(two, None, group) == "keep"
    # its stage is redone for the other approval: this one was still chosen apart
    assert ma._choice(two, entry | {"choice": "reopen"}, group) == "keep"
    # unless the redo was picked for this site itself, which beats its groups
    assert ma._choice(two, entry | {"choice": "reopen"}, group, "reopen") == "reopen"
    # also for an approval of a step it only finished while it moved
    assert ma._choice(two, {"choice": "ask"}, group, "ask") == "ask"
    assert ma._choice(two, None, {}, "keep") == "keep"
    assert ma._choice(three, entry | {"choice": "reopen"}, group) == "reopen"
    # a site that did the step before it was imported has a choice of its own, and is left alone
    before = ma.Passed(two.rule, True)
    assert ma._choice(before, None, {}) == ma._choice(before, {"choice": "keep"}, {}) == "keep"
    assert ma._choice(before, None, {before.key: {"choice": "ask"}}) == "ask"
    assert ma._choice(before, None, {two.key: {"choice": "ask"}}) == "keep"


class Engine:
    """The engine's answers for one case: (process key, activities, values) of each instance."""

    def __init__(self, *runs: tuple[str, list[str], dict[str, Any]]) -> None:
        self.runs = {f"p{i}": r for i, r in enumerate(runs)}

    async def history_instances(self, code: str) -> list[dict[str, Any]]:
        return [
            {"id": i, "processDefinitionKey": k, "processDefinitionId": f"{k}:2", "state": "ACTIVE"}
            for i, (k, _, _) in self.runs.items()
        ] + [{"id": "old", "processDefinitionKey": "x", "endTime": "2026-01-01"}]

    async def activity_instances(self, i: str) -> dict[str, Any]:
        return {"childActivityInstances": [{"activityId": a} for a in self.runs[i][1]]}

    async def values(self, i: str) -> dict[str, Any]:
        return self.runs[i][2]


def stand(*runs: tuple[str, list[str], dict[str, Any]]) -> ma.Standing:
    ctx = SimpleNamespace(operaton=Engine(*runs))
    case = SimpleNamespace(code="A-1", flow="shop", process_instance_id="p0")
    release = SimpleNamespace(process_keys={"shop": "c__shop"})
    return asyncio.run(ma.standing(ctx, case, release))  # type: ignore[arg-type]


def test_where_a_case_stands_is_read_from_its_processes() -> None:
    now = stand(
        ("c__shop", ["call_legal", "hold_fitout"], {"m_bd": "done", "x": 1}),
        ("c__shop__legal", ["sign", "sign__appr_legal_L2#multiInstanceBody"], {"x": 2}),
        ("c__sub__papers", ["holdrule_check"], {"m_files": "done"}),
    )
    assert now.at == {"legal": {"sign", "sign__appr_legal_L2#multiInstanceBody"}}
    assert now.marks == {"bd": "done", "files": "done"}
    assert now.values["x"] == 2  # the running stage's own is the newer
    assert [(p.instance, p.point, p.definition) for p in now.points] == [
        ("p0", "fitout", "c__shop:2"),
        ("p2", "check", "c__sub__papers:2"),
    ]
    assert not now.alone
    waiting = stand(("c__shop", ["hold__end", "join_end"], {}))
    assert waiting.alone and [p.point for p in waiting.points] == ["_end"]


def test_the_department_whose_step_it_is_asks_at_once_only_while_the_site_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = asks(by("legal", 2))
    r = ma.Reading(rule_of(doc, appr("legal_L2")), Verdict("missing", (SURE,)), {})
    release = SimpleNamespace(workflow=doc)
    legal = ma._department(doc, "legal")
    other = next(s["key"] for s in ma.tasks._flow(doc, FLOW)["stages"] if s["department"] != legal)  # type: ignore[index]
    lawyer, cfo = UUID(int=1), UUID(int=2)
    did: set[UUID] = set()

    async def people(_: Any) -> Any:
        return {
            lawyer: (None, {"legal": 2}, set(), {}),
            cfo: (None, {"finance": 2}, set(), {}),
        }

    async def kept_from(*_: Any) -> Any:
        return set(did), [set()]

    monkeypatch.setattr(ma.reassign, "people", people)
    monkeypatch.setattr(ma, "kept_from", kept_from)

    def ask(at: str, groups: set[str]) -> Any:
        now = ma.Standing(at={at: set()})
        case: Any = SimpleNamespace(flow=FLOW)
        return asyncio.run(ma._ask(None, release, case, r, now, None, (groups, set()), {}))  # type: ignore[arg-type]

    both = {"legal__L2", "finance__L2"}
    assert ask("legal", both)[0] == "open"
    assert ask(other, both)[0] == "to_choose"
    assert ask("legal", {"finance__L2"})[0] == "to_choose"  # nobody has that level

    # everyone who could did the work: whoever the approval falls back to, else a client admin
    did.add(lawyer)
    approval = r.rule.item["approval"]
    assert ask("legal", both)[0] == "to_choose"
    approval["if_all_barred"] = {"department": "finance", "level": 2}
    status, asked = ask("legal", both)
    assert (status, ma.groups_of(asked, {})) == ("open", both)
    did.add(cfo)
    assert ask("legal", both)[0] == "to_choose"
    approval["if_all_barred"] = "allow_with_reason"
    assert ask("legal", both)[0] == "open"
    assert stage(doc, "legal")["department"] == legal

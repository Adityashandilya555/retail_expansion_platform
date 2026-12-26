"""Issue 542: what Release to client asks besides the build checks."""

import asyncio
import copy
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import publish, ready
from zm_api.operaton import OperatonError
from zm_api.ready import Person, needs
from zm_api.templates import load_templates

DEPARTMENTS = [
    {"key": "legal", "name": "Legal", "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]},
    {"key": "bd", "name": "BD", "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2)]},
]

ORG = {"departments": DEPARTMENTS}


def level(department: str, n: int, **more: Any) -> dict[str, Any]:
    return {"department": department, "level": n, **more}


def task(performer: dict[str, Any], *chain: dict[str, Any], **more: Any) -> dict[str, Any]:
    approval = {"approval": {"chain": [{"approver": a} if "mode" not in a else a for a in chain]}}
    return {
        "id": "t",
        "name": "Check",
        "performer": performer,
        **(approval if chain else {}),
        **more,
    }


def doc(*tasks: dict[str, Any], start: Any = None, **flow: Any) -> dict[str, Any]:
    stage = {"key": "s", "name": "S", "department": "legal", "tasks": list(tasks)}
    return {
        "org": {
            "departments": DEPARTMENTS,
            "roles": [{"key": "cfo", "name": "CFO"}],
            "regions": [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}],
        },
        "flows": [
            {
                "key": "f",
                "name": "Launch",
                "start": {"performers": start or [level("bd", 1)], "form": "x"},
                "stages": [stage],
                **flow,
            }
        ],
        "fields": {},
    }


def person(role: str | None = None, manager: Any = None, **levels: Any) -> Person:
    """`bd=1`, or `bd=(1, "west")`."""
    at = {d: n if isinstance(n, tuple) else (n, None) for d, n in levels.items()}
    return Person(uuid.uuid4(), at, frozenset([role] if role else ()), manager)


STARTER = person(bd=1)


def missing(workflow: dict[str, Any], *people: Person) -> list[str]:
    return [g.name for g in needs(workflow, [STARTER, *people])]


def test_a_level_with_no_real_person_is_named_with_what_needs_it() -> None:
    wf = doc(task(level("legal", 1), level("legal", 2)))
    found = needs(wf, [STARTER, person(legal=1)])
    assert [(g.rule, g.name) for g in found] == [("real_person", "Legal L2")]
    assert found[0].message == 'Legal L2 has no real person: approval of step "Check"'
    assert missing(wf, person(legal=1), person(legal=2)) == []
    assert needs(doc(task(level("bd", 1))), [])[0].name == "BD L1"  # nobody at all


def test_or_above_is_held_by_a_higher_level_and_an_approval_is_not() -> None:
    assert missing(doc(task(level("legal", 1, or_above=True))), person(legal=3)) == []
    assert missing(doc(task(level("legal", 1, or_above=True)))) == ["Legal L1 or above"]
    assert missing(doc(task(level("bd", 1), level("legal", 1))), person(legal=3)) == ["Legal L1"]


def test_any_of_a_flows_starters_will_do() -> None:
    wf = doc(task(level("bd", 1)), start=[level("legal", 3), {"role": "cfo"}])
    assert missing(wf) == ['Legal L3 or Role "CFO"']
    assert missing(wf, person("cfo")) == []


@pytest.mark.parametrize(
    ("approver", "lacks", "holder"),
    [
        (level("legal", 2, region_from="region"), ["Legal L2 in West", "Legal L2 in East"], None),
        ({"relative": "initiator", "up": 1}, ["BD L2"], person(bd=2)),
        (
            {"manager_of": "initiator", "up": 1},
            ["BD L1 with a manager"],
            person(manager=STARTER.id, bd=1),
        ),
        ({"manager_of": "initiator", "fallback": level("legal", 3)}, ["Legal L3"], person(legal=3)),
        ({"rule": "who", "output": "to"}, ["Legal L3", 'Role "CFO"'], person("cfo", legal=3)),
        ({"role": "cfo"}, ['Role "CFO"'], person("cfo")),  # issue 509
    ],
)
def test_every_kind_of_approver_is_followed_to_its_people(
    approver: dict[str, Any], lacks: list[str], holder: Person | None
) -> None:
    wf = doc(task(level("bd", 1), approver))
    rows = [{"when": [], "then": {"to": g}} for g in ("legal__L3", "role__cfo", "legal__L3")]
    wf["rules"] = {"who": {"name": "Who", "rows": rows}}
    assert missing(wf) == lacks
    holders = [holder] if holder else [person(legal=(2, r)) for r in ("west", "east")]
    assert missing(wf, *holders) == []


def test_who_a_rule_table_asks_must_be_there() -> None:
    """Issue 498: a case no row matches waits for them."""
    wf = doc(task(level("bd", 1)))
    wf["flows"][0]["stages"][0]["tasks"].append({"id": "pick", "name": "Pick", "rule": "who"})
    wf["rules"] = {"who": {"name": "Who", "rows": [], "ask": level("legal", 3)}}
    [found] = needs(wf, [STARTER])
    assert found.message == "Legal L3 has no real person: answering when no row of Who matches"


def test_an_approval_by_several_needs_as_many_people() -> None:
    link = {"approver": level("legal", 2), "mode": "at_least", "k": 2, "of": 3}
    wf = doc(task(level("bd", 1), link))
    [found] = needs(wf, [STARTER, person(legal=2)])
    assert found.message.startswith("Legal L2 needs 2 real people and has 1: ")
    assert missing(wf, person(legal=2), person(legal=2)) == []


def test_escalations_reach_levels_roles_and_managers() -> None:
    late = [
        {"after": "P1D", "to": "next_level"},
        {"after": "P2D", "to": {"role": "cfo"}},
        {"after": "P3D", "to": "holders_manager"},
        {"after": "P4D", "to": "initiator"},
    ]
    wf = doc(task(level("bd", 1), sla={"due": "P1D", "escalate": late}))
    assert missing(wf) == ["BD L2", 'Role "CFO"', "BD L1 with a manager"]
    assert missing(wf, person("cfo", bd=2), person(bd=1, manager=STARTER.id)) == []
    by_hand = doc(task(level("legal", 1)), escalate_to=["next_level", level("bd", 2)])
    assert missing(by_hand, person(legal=1)) == ["Legal L2 or above", "BD L2"]
    assert missing(by_hand, person(legal=1), person(legal=3, bd=2)) == []


def test_a_deadlines_manager_is_that_of_someone_who_may_hold_the_step() -> None:
    """Issue 542: somebody else's manager never hears of it."""
    late = {"due": "P1D", "escalate": [{"after": "P1D", "to": "holders_manager"}]}
    boss = person(bd=2)
    others = [boss, person(bd=1, manager=boss.id), person(legal=1), person(legal=2)]
    lawyer = person(legal=1, manager=boss.id)
    step = doc(task(level("legal", 1), sla=late))
    assert missing(step, *others) == ["Legal L1 with a manager"]
    assert missing(step, *others, lawyer) == []

    approved = task(level("bd", 1), level("legal", 2))
    approved["approval"]["sla"] = late
    assert missing(doc(approved), *others) == ["Legal L2 with a manager"]

    by_manager = task(level("bd", 1), {"manager_of": "initiator", "up": 1})
    by_manager["approval"]["sla"] = late  # the approval is the manager's: theirs hears of it
    assert missing(doc(by_manager), *others) == ["BD L1's manager with a manager"]
    top = person(bd=2)
    above = person(bd=2, manager=top.id)
    assert missing(doc(by_manager), *others, top, above, person(bd=1, manager=above.id)) == []

    picked = doc(task({"from_field": "lawyer"}, sla=late))
    picked["fields"]["lawyer"] = {"type": "user", "label": "Lawyer"}
    assert missing(picked, *others) == ["Somebody in Legal with a manager"]
    own = doc(task({"initiator": True}, sla=late))
    assert missing(own, person(legal=1, manager=STARTER.id)) == ["BD L1 with a manager"]


def test_a_managers_fallback_is_needed_only_by_someone_with_no_manager() -> None:
    fallback = {"manager_of": "initiator", "fallback": level("legal", 3)}
    wf = doc(task(level("bd", 1), fallback))
    boss = person(bd=2)
    assert [g.name for g in needs(wf, [boss, person(bd=1, manager=boss.id)])] == []
    assert missing(wf, boss, person(bd=1, manager=boss.id)) == ["Legal L3"]  # STARTER has none


def test_the_level_above_is_that_of_the_real_starters() -> None:
    wf = doc(
        task(level("bd", 1), {"relative": "initiator", "up": 1}),
        start=[level("legal", 1, or_above=True)],
    )
    four = [*DEPARTMENTS[0]["levels"], {"n": 4, "name": "L4"}]
    wf["org"]["departments"] = [{**DEPARTMENTS[0], "levels": four}, DEPARTMENTS[1]]
    assert missing(wf, person(legal=3), person(legal=4)) == []  # nobody starts it at L1
    assert missing(wf, person(legal=3)) == ["Legal L4"]
    assert missing(wf) == ["Legal L1 or above", "Legal L2"]  # nobody starts it yet


def test_a_person_field_needs_somebody_it_may_pick() -> None:
    wf = doc(task(level("bd", 1)))
    wf["fields"]["lawyer"] = {
        "type": "user",
        "label": "Lawyer",
        "pick_from": [level("legal", 2, region_from="region"), {"role": "cfo"}],
    }
    [found] = needs(wf, [STARTER, person(legal=2)])  # in no region
    assert found.name == 'Legal L2 or above in a region or Role "CFO"'
    assert 'picking "Lawyer"' in found.message
    assert missing(wf, person(legal=(3, "west"))) == []
    wf["fields"]["lawyer"]["hidden"] = True
    assert missing(wf) == []


@pytest.mark.parametrize("how", ["from_field", "people_from_field"])
def test_a_field_that_assigns_a_step_needs_somebody_of_its_stages_department(how: str) -> None:
    """With no `pick_from`, the form offers only that department's members."""
    wf = doc(task({how: "lawyer"}))
    wf["fields"]["lawyer"] = {"type": "user", "label": "Lawyer", "required": True}
    [found] = needs(wf, [STARTER])
    assert found.message == 'Somebody in Legal has no real person: picking "Lawyer"'
    assert missing(wf, person(legal=3)) == []
    boss = task({how: "lawyer"}, {"manager_of": "lawyer", "up": 1})
    wf["flows"][0]["stages"][0]["tasks"] = [boss]
    assert missing(wf, person(legal=3), person(bd=2, manager=STARTER.id)) == [
        "Somebody in Legal with a manager"
    ]


@pytest.mark.parametrize("how", ["from_field", "people_from_field"])
def test_a_fallback_needs_somebody_and_its_deadline_a_manager(how: str) -> None:
    """Issue 488: with the field empty, the step and what is late on it are the fallback's."""
    late = {"due": "P1D", "escalate": [{"after": "P1D", "to": "holders_manager"}]}
    wf = doc(task({how: "lawyer", "fallback": level("bd", 2)}, sla=late))
    wf["fields"]["lawyer"] = {"type": "user", "label": "Lawyer"}
    boss = person(legal=3)
    lawyer = person(legal=1, manager=boss.id)
    assert missing(wf, boss, lawyer) == ["BD L2", "BD L2 with a manager"]
    assert missing(wf, boss, lawyer, person(bd=2, manager=boss.id)) == []
    wf = doc(task({how: "lawyer", "fallback": {"role": "cfo"}}))
    wf["fields"]["lawyer"] = {"type": "user", "label": "Lawyer"}
    assert missing(wf, lawyer) == ['Role "CFO"']


def test_two_teams_of_one_name_are_each_asked_for() -> None:
    wf = doc(task(level("legal", 1)), task(level("law", 1)), task({"role": "cfo"}))
    wf["org"]["departments"] = [*DEPARTMENTS, {**DEPARTMENTS[0], "key": "law"}]
    wf["org"]["roles"].append({"key": "cfo2", "name": "CFO"})
    wf["flows"][0]["escalate_to"] = [{"role": "cfo2"}]
    assert missing(wf, person("cfo", legal=1)) == ["Legal L1", 'Role "CFO"']
    assert missing(wf, person("cfo", legal=1), person("cfo2", law=1)) == []
    lone = [g for g in needs(wf, [STARTER]) if g.name == "Legal L1"]
    assert len({g.id for g in lone}) == 2  # passing one never passes the other


def test_every_template_can_be_read() -> None:
    for t in load_templates():
        assert needs(copy.deepcopy(t.workflow), [])


# --- the draft ------------------------------------------------------------------------------------


def template() -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "qsr"))


def released(draft: dict[str, Any]) -> Any:
    wf, release = publish._compile("qsr", draft, [], {})
    values = publish.release_values(wf, release, [], 1)
    return SimpleNamespace(version=1, workflow=values["workflow"], sha256=values["sha256"])


def rules(live: Any, draft: Any) -> list[str]:
    return [g.rule for g in ready._unpublished("qsr", live, draft, [live.workflow["fields"]])]


def test_the_draft_is_unpublished_only_when_publish_would_make_a_new_version() -> None:
    draft = template()
    live = released(draft)
    assert rules(live, draft) == []
    draft["brief"] = {"items": []}  # never compiled
    assert rules(live, draft) == []
    draft["flows"][0]["stages"][0]["tasks"][0]["name"] = "Another"
    assert rules(live, draft) == ["draft_unpublished"]
    [one] = ready._unpublished("qsr", live, draft, [])
    draft["flows"][0]["stages"][0]["tasks"][0]["name"] = "Yet another"
    [two] = ready._unpublished("qsr", live, draft, [])
    assert one.id != two.id  # a pass is for the change it saw
    draft["flows"][0]["stages"][0]["tasks"] = []
    [broken] = ready._unpublished("qsr", live, draft, [])
    assert broken.rule == "draft_unpublished" and "can't be published" in broken.message


def test_a_change_that_alone_makes_no_new_version_only_warns_and_says_what() -> None:
    """Issue 573: Publish gives back the same release, so the owner couldn't do anything."""
    draft = template()
    live = released(draft)
    draft["flows"][0]["correct_by"] = [{"department": "bd", "level": 1}]
    [found] = ready._unpublished("qsr", live, draft, [])
    assert found.rule == "draft_settings" and "correct" in found.message.lower()


# --- the full case --------------------------------------------------------------------------------


class Rows(list):
    def scalars(self) -> "Rows":
        return self


class Conn:
    def __init__(self, cases: list[str]) -> None:
        self.cases = cases

    async def execute(self, *_: Any) -> Rows:
        return Rows(self.cases)


class Engine:
    def __init__(self, status: dict[str, str] | None) -> None:
        self.status, self.asked = status, 0

    async def history_variables(self, ids: list[str], _names: list[str]) -> list[dict[str, Any]]:
        self.asked += 1
        if self.status is None:
            raise OperatonError("history_variables", None, None)
        return [{"processInstanceId": i, "value": self.status.get(i)} for i in ids]


def ran(cases: list[str], engine: Engine) -> bool:
    ctx: Any = SimpleNamespace(operaton=engine)
    return asyncio.run(ready.full_case(Conn(cases), ctx, 1))  # type: ignore[arg-type]


def test_only_a_completed_case_is_a_full_one() -> None:
    assert not ran([], Engine({}))
    ends = {"a": "closed:legal", "b": "withdrawn", "c": "closing"}
    assert not ran(["a", "b", "c", "d"], Engine(ends))
    many = [str(i) for i in range(ready.BATCH + 1)]
    engine = Engine({many[-1]: "completed"})
    assert ran(many, engine) and engine.asked == 2


def test_a_failed_read_refuses_release_and_only_warns_a_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def none(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(ready.releases, "published_fields", none)
    monkeypatch.setattr(ready, "real_people", none)
    monkeypatch.setattr(ready.outbox, "missing_settings", none)
    monkeypatch.setattr(ready.unreachable, "causes", none)
    ctx: Any = SimpleNamespace(client=SimpleNamespace(slug="qsr"), operaton=Engine(None))
    draft = template()
    live = released(draft)

    def go(strict: bool) -> list[str]:
        conn: Any = Conn(["a"])
        found = ready.gaps(conn, ctx, live, {"org": ORG, "flows": []}, draft, strict=strict)
        return [g.rule for g in asyncio.run(found)]

    with pytest.raises(OperatonError):
        go(strict=True)
    assert go(strict=False) == ["rehearsal_case", "email_unchecked"]


def test_open_steps_nobody_can_act_on_are_told_by_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 530."""
    steps = [SimpleNamespace(step=s) for s in ("Audit", "Fill terms", "Audit")]
    cause = SimpleNamespace(label="Nobody is named", steps=steps, sites=2)

    async def causes(_: Any) -> list[Any]:
        return [cause]

    async def down(_: Any) -> list[Any]:
        raise OperatonError("tasks", None, None)

    ctx: Any = None
    monkeypatch.setattr(ready.unreachable, "causes", causes)
    [gap] = asyncio.run(ready._nobody(ctx, strict=True))
    assert (gap.rule, gap.phase) == ("step_nobody", 8)
    said = (
        'Nobody is named: nobody can act on 3 open steps of 2 cases, "Audit" (2), "Fill terms" (1)'
    )
    assert gap.message.startswith(said)
    monkeypatch.setattr(ready.unreachable, "causes", down)
    [gap] = asyncio.run(ready._nobody(ctx, strict=False))
    assert "didn't answer" in gap.message
    with pytest.raises(OperatonError):
        asyncio.run(ready._nobody(ctx, strict=True))


def test_email_names_what_the_worker_lacks_and_is_never_said_to_work() -> None:
    """Issue 472: the worker reports its missing mail settings; None until its first pass."""
    unset = ready._email(["RESEND_API_KEY", "EMAIL_FROM"])
    assert unset.rule == "email_unset" and "RESEND_API_KEY, EMAIL_FROM" in unset.message
    for said in ([], None):
        assert ready._email(said).rule == "email_unchecked"


def alone(workflow: dict[str, Any], *people: Person, rehearsal: bool = False) -> list[str]:
    return [g.message for g in ready.alone(workflow, [STARTER, *people], rehearsal=rehearsal)]


def test_an_approval_whose_only_approver_may_do_the_work_is_warned_about() -> None:
    """Issue 503: a department with too few people."""
    legal2 = level("legal", 2)
    or_above = task(level("legal", 1, or_above=True), legal2)
    [said] = alone(doc(or_above), person(legal=1), person(legal=2))
    assert "Legal L2" in said and "1 person" in said and 'step "Check"' in said
    assert alone(doc(or_above), person(legal=2), person(legal=2)) == []  # one is left
    # who does the work never approves it, so one approver is enough
    assert alone(doc(task(level("legal", 1), legal2)), person(legal=1), person(legal=2)) == []
    # a level above may approve too (issue 502)
    above = task(level("legal", 1, or_above=True), level("legal", 2, or_above=True))
    assert alone(doc(above), person(legal=2), person(legal=3)) == []
    # someone the flow's policy lets take the step over counts as doing it (issue 501)
    takes = {"by": [{"department": "legal", "level": 2}]}
    [_] = alone(doc(task(level("legal", 1), legal2), reassign=takes), person(legal=2))


def test_an_earlier_approver_counts_and_a_fallback_or_allowing_it_settles_it() -> None:
    chain = doc(task(level("bd", 1), {"role": "cfo"}, level("legal", 2)))
    one = person("cfo", legal=2)
    assert len(alone(chain, one)) == 2  # each step bars them from the other
    assert alone(chain, one, person("cfo"), person(legal=2)) == []
    for setting in ({"if_all_barred": {"role": "cfo"}}, {"allow_self": True}):
        chain["flows"][0]["stages"][0]["tasks"][0]["approval"] |= setting
        assert alone(chain, one) == []
        for key in setting:
            del chain["flows"][0]["stages"][0]["tasks"][0]["approval"][key]


def test_a_step_kept_apart_whose_only_person_may_do_the_other_is_warned_about() -> None:
    """Issue 504."""
    check, verdict = task(level("legal", 1, or_above=True)), task(level("legal", 2))
    wf = doc(check, verdict | {"id": "verdict", "name": "Verdict", "not_done_by": [check["id"]]})
    [said] = alone(wf, person(legal=1), person(legal=2))
    assert 'Legal L2 has 1 person for step "Verdict", who may also do "Check"' in said
    assert alone(wf, person(legal=2), person(legal=2)) == []
    [verdict] = [wf["flows"][0]["stages"][0]["tasks"].pop()]
    assert alone(wf, person(legal=2)) == []
    wf["flows"][0]["broadcasts"] = [{"key": "v", "step": verdict}]  # sent on demand
    [said] = alone(wf, person(legal=2))
    assert 'step "Verdict", who may also do "Check"' in said


def test_a_small_team_that_may_do_both_steps_of_each_item_is_warned_about() -> None:
    """Issue 504: the check of one item keeps its doer from the verdict of every item."""
    check, verdict = task(level("legal", 2)), task(level("legal", 2))
    verdict |= {"id": "verdict", "name": "Verdict", "not_done_by": [check["id"]]}
    wf = doc({"key": "each", "for_each": "sites", "steps": [check, verdict]})
    team = [person(legal=2), person(legal=2)]
    [said] = alone(wf, *team)
    assert 'has 2 people for step "Verdict"' in said and "for any item" in said
    wf["flows"][0]["stages"][0]["tasks"] = [check, verdict]
    assert alone(wf, *team) == []  # once per case, two are enough


def test_a_fallback_nobody_real_holds_is_a_gap() -> None:
    """Issue 503: it would leave the approval waiting all the same."""
    wanted = task(level("bd", 1), level("legal", 2))
    wanted["approval"]["if_all_barred"] = {"role": "cfo"}
    held = [STARTER, person(legal=2)]
    [gap] = ready.needs(doc(wanted), held)
    assert "CFO" in gap.message and "nobody else may" in gap.message
    assert ready.needs(doc(wanted), [*held, person("cfo")]) == []


def test_a_level_with_too_few_for_its_approval_is_named_once_live() -> None:
    """Before Release `real_person` says so."""
    two = {"approver": level("legal", 2), "mode": "all", "of": 2}
    wanted = doc(task(level("bd", 1), two))
    [said] = alone(wanted, person(legal=2))
    assert "Legal L2 has 1 person" in said and "needs 2" in said
    [nobody] = alone(wanted)
    assert "Legal L2 has nobody" in nobody
    assert alone(wanted, rehearsal=True) == []


def test_an_approval_steps_own_deadline_reaches_its_own_target() -> None:
    """Issue 519: each step's, and `top_level_to` for `next_level` at the top."""
    up = {"after": "P1D", "to": "next_level", "top_level_to": {"role": "cfo"}}
    wf = doc(task(level("bd", 1), level("legal", 1), level("bd", 2)))
    chain = wf["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    chain[1]["sla"] = {"due": "P1D", "escalate": [up]}
    people = [person(legal=1), person(bd=2)]
    assert missing(wf, *people) == ['Role "CFO"']
    assert missing(wf, *people, person("cfo")) == []

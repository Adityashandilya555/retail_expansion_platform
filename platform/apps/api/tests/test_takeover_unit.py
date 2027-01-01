"""Issue 501 without the stack: one policy decides who may see, take, reassign and release a step
that isn't theirs, by role, level, stage and condition."""

import asyncio
import copy
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import (
    approvals,
    cases,
    delegation,
    handovers,
    reassign,
    releases,
    sandbox,
    scope,
    takeover,
    tasks,
    team,
)
from zm_api.errors import Conflict, Forbidden, NotFound
from zm_api.takeover import Facts

from .test_delegation_unit import Db, Engine
from .test_reassign_unit import finance

APPROVAL = "capex__appr_finance_L2"
BIG = {"field": "amount", "op": "gt", "value": 1000000}
WEST = {"field": "region", "op": "eq", "value": "west"}
ME, HOLDER = uuid.uuid4(), uuid.uuid4()


def doc(**policy: Any) -> dict[str, Any]:
    """Finance's flow with a capex task Finance L2 approves, a second department's stage, an
    amount and a region."""
    out = finance()
    out["org"]["departments"].append(
        {"key": "ops", "name": "Ops", "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2)]}
    )
    out["org"]["roles"] += [
        {"key": "business_admin", "name": "Business admin"},
        {"key": "region_head", "name": "Region head", "sees": {"region_from": "region"}},
    ]
    out["fields"] = {
        "amount": {"type": "currency", "label": "Amount"},
        "region": {
            "type": "select",
            "label": "Region",
            "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
        },
    }
    flow = out["flows"][0]
    flow |= {"name": "Spend", "start": {"performers": [{"role": "cfo"}], "form": "start"}}
    flow["stages"][0] |= {"name": "Pay"}
    flow["stages"][0]["tasks"].append(
        {
            "id": "capex",
            "performer": {"department": "finance", "level": 1},
            "approval": {"chain": [{"approver": {"department": "finance", "level": 2}}]},
        }
    )
    flow["stages"].append(
        {
            "key": "open",
            "name": "Open",
            "department": "ops",
            "tasks": [{"id": "ops_open", "performer": {"department": "ops", "level": 1}}],
        }
    )
    for s in flow["stages"]:
        for t in s["tasks"]:
            t.setdefault("name", t["id"])
    if policy:
        flow["reassign"] = policy
    return out


def stands(
    wf: dict[str, Any],
    key: str,
    levels: dict[str, int] | None = None,
    roles: tuple[str, ...] = (),
    values: dict[str, Any] | None = None,
    regions: dict[str, set[str]] | None = None,
) -> Any:
    held = {r: frozenset(x) for r, x in (regions or {}).items()}
    flow = tasks._flow(wf, "spend")
    return reassign.standing(wf, flow, key, levels or {}, roles, None, Facts(values or {}, held))


# --- the rule ------------------------------------------------------------------------------------


def test_a_role_takes_over_approvals_above_an_amount_and_nothing_else() -> None:
    """AC 1: 11 lakh is offered to the Business admin, 9 lakh isn't, nor the work itself."""
    by = [{"role": "business_admin", "when": BIG}]
    wf = doc(exceptions=[{"only": "approvals", "by": by}])
    admin = ("business_admin",)
    assert stands(wf, APPROVAL, roles=admin, values={"amount": 1100000}) == "takes"
    assert stands(wf, APPROVAL, roles=admin, values={"amount": 900000}) == "refused"
    assert stands(wf, APPROVAL, roles=admin) == "refused"  # no amount yet
    assert stands(wf, "capex", roles=admin, values={"amount": 1100000}) is None  # the default
    # an approval's list decides alone: the head it doesn't name is out
    assert stands(wf, APPROVAL, {"finance": 3}, values={"amount": 1100000}) == "refused"


def test_no_policy_leaves_it_to_level_two_and_above() -> None:
    """AC 3: None is the default rule, in `may_open` and the lists."""
    for wf in (doc(), doc(by="level_above"), doc(by="level_above", reason_required=False)):
        assert stands(wf, "fin_check", {"finance": 3}) is None
        assert stands(wf, "fin_check", roles=("business_admin",)) is None
        assert takeover.reads(wf, tasks._flow(wf, "spend")) == set()


def test_same_or_above_shows_a_step_to_its_own_level() -> None:
    wf = doc(by="same_or_above")
    assert stands(wf, "fin_init", {"finance": 1}) == "reads"
    assert stands(wf, "fin_init", {"ops": 1}) is None


def test_a_role_that_sees_a_region_acts_only_there() -> None:
    """AC 2: the region the client admin gave them with the role, or the entry's own `when`."""
    wf = doc(by=[{"role": "region_head"}])
    head, west = ("region_head",), {"region_head": {"west"}}
    assert stands(wf, "fin_check", roles=head, values={"region": "west"}, regions=west) == "takes"
    for values in ({"region": "east"}, {"region": None}, {}):
        assert stands(wf, "fin_check", roles=head, values=values, regions=west) == "refused"
    # a head with no region, and a site with none, never meet
    assert stands(wf, "fin_check", roles=head, values={}, regions={}) == "refused"
    wf = doc(by=[{"department": "ops", "level": 2, "when": WEST}])
    assert stands(wf, "fin_check", {"ops": 2}, values={"region": "west"}) == "takes"
    assert stands(wf, "fin_check", {"ops": 2}, values={"region": "east"}) == "refused"
    assert takeover.reads(wf, tasks._flow(wf, "spend")) == {"region"}


def test_a_condition_that_cannot_be_read_admits_nobody() -> None:
    for when in (
        {"not": BIG},
        {"not": {"field": "gone", "op": "eq", "value": "x"}},
        {"field": "amount", "op": "no_such_op", "value": 1},
        {"legacy": "amount > 1"},
        {"not": {"stage": "pay", "is": "rejected"}},
        {},
    ):
        wf = doc(by=[{"role": "business_admin", "when": when}])
        assert stands(wf, "fin_check", roles=("business_admin",)) == "refused", when
        flow = tasks._flow(wf, "spend")
        assert not reassign.may_reassign(wf, flow, "fin_check", {}, {"business_admin"})


def test_the_most_specific_exception_decides() -> None:
    who = {k: [{"role": k}] for k in ("flow", "part", "stage", "stage_part", "step", "step_part")}
    wf = doc(
        by=who["flow"],
        exceptions=[
            {"only": "approvals", "by": who["part"]},
            {"step": "capex", "only": "approvals", "by": who["step_part"]},
            {"step": "capex", "by": who["step"]},
            {"stage": "pay", "by": who["stage"]},
            {"stage": "pay", "only": "work", "by": who["stage_part"]},
        ],
    )
    flow = tasks._flow(wf, "spend")
    pay, ops = flow["stages"]  # type: ignore[index]
    found = {
        (s["key"], key): takeover.by_of(flow, s, key)[0]["role"]  # type: ignore[index]
        for s, key in (
            (pay, APPROVAL),
            (pay, "capex"),
            (pay, "fin_check"),
            (pay, "fin_check__appr_finance_L2"),
            (ops, "ops_open"),
            (ops, "ops_open__appr_ops_L2"),
        )
    }
    assert found == {
        ("pay", APPROVAL): "step_part",
        ("pay", "capex"): "step",
        ("pay", "fin_check"): "stage_part",
        ("pay", "fin_check__appr_finance_L2"): "stage",
        ("open", "ops_open"): "flow",
        ("open", "ops_open__appr_ops_L2"): "part",
    }


def test_the_policy_is_read_out_in_words() -> None:
    wf = doc(
        by=[{"department": "finance", "level": 2}, {"role": "business_admin", "when": BIG}],
        exceptions=[{"stage": "open", "by": "same_or_above"}],
    )
    flow = wf["flows"][0]
    names = {"finance": "Finance"}
    said = sandbox._step_policy(flow, flow["stages"], wf["fields"], names, {})
    assert said[0].startswith("A step that isn't one's own is seen, taken and reassigned only by")
    assert "Finance L2 or above or the business_admin role (if Amount" in said[0]
    assert said[1].startswith("- Except the steps of stage Open: reassigned by")
    assert sandbox._step_policy(doc()["flows"][0], [], {}, {}, {}) == []


# --- opening, taking and reassigning -------------------------------------------------------------


def test_who_may_open_a_step_follows_the_standing() -> None:
    me = tasks.Person(ME, {"finance": 3}, frozenset({"business_admin"}))
    free, held = {"assignee": None}, {"assignee": str(HOLDER)}
    groups = {"finance__L1"}
    assert tasks.may_open(me, free, groups, "finance", (), "takes") is True
    assert tasks.may_open(me, held, groups, "finance", (), "takes") is False
    assert tasks.may_open(me, free, groups, "finance", (), "reads") is False
    with pytest.raises(NotFound):  # 404, level 3 or not: the policy names others
        tasks.may_open(me, held, groups, "finance", (), "refused")
    assert tasks.may_open(me, held, groups, "finance") is False  # no policy: as before
    # a step's own people are never the policy's to refuse
    mine = {"assignee": str(ME)}
    assert tasks.may_open(me, mine, set(), "ops", (), "refused") is True
    assert tasks.may_open(me, free, {"finance__L3"}, "finance", (), "refused") is True


class World:
    """One spend case of 11 lakh in the west with its approval open, and one person."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        wf: dict[str, Any],
        me: tasks.Person,
        *,
        values: dict[str, Any] | None = None,
        holder: uuid.UUID | None = None,
        visible: bool = True,
        regions: dict[str, set[str]] | None = None,
    ) -> None:
        self.wf, self.me = wf, me
        self.case: Any = SimpleNamespace(
            id=uuid.uuid4(), code="SP-1", flow="spend", release_version=1, started_version=1
        )
        self.values = {"amount": 1100000, "region": "west"} if values is None else values
        self.task = {
            "id": "t1",
            "taskDefinitionKey": APPROVAL,
            "formKey": f"zm:{APPROVAL}",
            "processDefinitionId": "p",
            "processInstanceId": "i",
            "created": "2026-12-01T10:00:00.000+0000",
            "assignee": str(holder) if holder else None,
        }
        self.engine = Engine(held=[self.task])
        self.engine.links = [{"groupId": "finance__L2"}]
        self.engine.get_task = self._get_task  # type: ignore[attr-defined]
        self.queries: list[dict[str, Any]] = []
        self.engine.all_tasks = self._all_tasks  # type: ignore[method-assign]
        form = {"schema": {"properties": {}}, "layout": []}
        keys = ("fin_check", "capex", APPROVAL, "ops_open", "start:spend")
        release = SimpleNamespace(version=1, workflow=wf, forms={k: form for k in keys})
        held = {r: frozenset(x) for r, x in (regions or {}).items()}

        def gives(value: Any) -> Any:
            async def answer(*_: Any, **__: Any) -> Any:
                return value

            return answer

        async def items(ctx: Any, raw: Any, flow: Any, **__: Any) -> list:
            return [(self.item(t), self.case, tasks._flow(wf, "spend")["stages"][0]) for t in raw]  # type: ignore[index]

        monkeypatch.setattr(tasks, "person", gives(me))
        monkeypatch.setattr(tasks, "_items", items)
        monkeypatch.setattr(tasks, "_workflows", gives({1: wf}))
        monkeypatch.setattr(tasks, "decisions", gives([]))
        monkeypatch.setattr(tasks, "names_of", gives({}))
        monkeypatch.setattr(tasks, "latest_values", self._latest)
        monkeypatch.setattr(releases, "active_release", gives(release))
        monkeypatch.setattr(releases, "release_for_task", gives(release))
        monkeypatch.setattr(scope, "holdings", gives(held))
        monkeypatch.setattr(cases, "visible", gives(visible))
        seen = scope.Viewer("all") if visible else scope.Viewer("own")
        monkeypatch.setattr(scope, "viewer", gives(seen))
        policies = [SimpleNamespace(workflow=wf, forms=list(release.forms))]
        self.db = Db(
            {
                "jsonb_path_exists": policies
                if "reassign" in wf["flows"][0] or any(n >= 2 for n in me.levels.values())
                else [],
                "distinct on (case_id, field)": [
                    SimpleNamespace(case_id=self.case.id, field=k, value=v)
                    for k, v in self.values.items()
                ],
            }
        )
        self.ctx: Any = SimpleNamespace(
            db=self.db, operaton=self.engine, client=SimpleNamespace(slug="x")
        )

    async def _get_task(self, task_id: str) -> dict[str, Any]:
        return self.task

    async def _latest(self, conn: Any, case_id: Any, fields: list[str]) -> dict[str, Any]:
        return {k: v for k, v in self.values.items() if k in fields}

    async def _all_tasks(self, query: dict[str, Any]) -> list[dict]:
        self.queries.append(query)
        if "taskDefinitionKeyIn" in query:
            return [self.task] if APPROVAL in query["taskDefinitionKeyIn"] else []
        return [self.task] if "finance__L2" in query.get("candidateGroups", []) else []

    def item(self, t: dict[str, Any]) -> tasks.TaskItem:
        return tasks.TaskItem(
            id=t["id"],
            name="Approve",
            flow="spend",
            case_code="SP-1",
            stage="pay",
            created=tasks.time_of(t["created"]),
            assignee=t["assignee"],
            form_key=t["formKey"],
        )

    def open(self) -> tasks.TaskView:
        return asyncio.run(tasks.open_task(self.ctx, self.me.id, "t1"))

    def team(self) -> list[tuple[str, bool]]:
        found = asyncio.run(delegation.team_tasks(self.ctx, self.me.id))
        return [(t.item.id, t.can_take) for t in found]


ADMIN = tasks.Person(ME, {}, frozenset({"business_admin"}))
ABOVE_10L = doc(exceptions=[{"only": "approvals", "by": [{"role": "business_admin", "when": BIG}]}])


def test_the_business_admin_sees_lists_and_takes_an_11_lakh_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 1, the whole way: opened as theirs to do, on their Team page, and taken."""
    w = World(monkeypatch, ABOVE_10L, ADMIN)
    assert w.open().editable is True
    assert w.team() == [("t1", True)]
    held = asyncio.run(delegation.claim(w.ctx, ME, "t1"))
    assert held.assignee == str(ME) and ("claim", "t1", str(ME)) in w.engine.calls


def test_a_9_lakh_approval_is_not_there_for_them(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, ABOVE_10L, ADMIN, values={"amount": 900000})
    assert w.team() == []  # they have the page, and it isn't on it
    for act in (
        lambda: w.open(),
        lambda: asyncio.run(delegation.claim(w.ctx, ME, "t1")),
        lambda: asyncio.run(delegation.unclaim(w.ctx, ME, "t1")),
        lambda: asyncio.run(reassign.reassignable(w.ctx, ME, "t1")),
    ):
        with pytest.raises(NotFound):  # never 403: the step isn't theirs to know of
            act()
    assert w.engine.calls == []


def test_a_lead_has_the_steps_a_person_field_assigns_in_their_department(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 499: such a step has no candidates, only its holder; the others' leads don't see it."""
    wf = doc()
    task = wf["flows"][0]["stages"][0]["tasks"][0]
    task["performer"] = {"from_field": "payer"}

    def team_of(levels: dict[str, int]) -> list[tuple[str, bool]]:
        w = World(monkeypatch, wf, tasks.Person(ME, levels), holder=HOLDER)
        w.task["taskDefinitionKey"] = task["id"]

        async def all_tasks(query: dict[str, Any]) -> list[dict]:
            return [w.task] if task["id"] in query.get("taskDefinitionKeyIn", []) else []

        w.engine.all_tasks = all_tasks  # type: ignore[method-assign]
        return w.team()

    assert team_of({"finance": 2}) == [("t1", False)]
    assert team_of({"ops": 2}) == []


def test_a_role_head_sees_only_their_regions_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC 2."""
    wf = doc(by=[{"role": "region_head"}])
    head = tasks.Person(ME, {}, frozenset({"region_head"}))
    west = {"region_head": {"west"}}
    assert World(monkeypatch, wf, head, regions=west).team() == [("t1", True)]
    east = World(monkeypatch, wf, head, values={"region": "east"}, regions=west)
    assert east.team() == []
    with pytest.raises(NotFound):
        east.open()


def test_with_no_policy_the_departments_heads_act_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC 3: Finance L3 reads and reassigns the L2 approval and can't take it; L1 of another
    department and a role's holder have nothing, and only the steps a person field assigns are
    looked up by their key."""
    lead = World(monkeypatch, doc(), tasks.Person(ME, {"finance": 3}), holder=HOLDER)
    assert lead.open().editable is False
    assert lead.team() == [("t1", False)]
    fields = {
        t["id"] for t in doc()["flows"][0]["stages"][0]["tasks"] if "from_field" in t["performer"]
    }
    assert {k for q in lead.queries for k in q.get("taskDefinitionKeyIn", [])} == fields
    free = World(monkeypatch, doc(), tasks.Person(ME, {"finance": 3}))
    with pytest.raises(Forbidden):
        asyncio.run(delegation.claim(free.ctx, ME, "t1"))
    for other in (tasks.Person(ME, {"ops": 1}), ADMIN):
        w = World(monkeypatch, doc(), other)
        with pytest.raises(NotFound):
            w.open()
        with pytest.raises(Forbidden):
            w.team()


def test_a_list_leaves_out_the_heads_it_does_not_name(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, ABOVE_10L, tasks.Person(ME, {"finance": 3}))
    assert w.team() == []
    with pytest.raises(NotFound):
        w.open()


def test_a_policy_never_reaches_past_the_cases_someone_sees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, ABOVE_10L, ADMIN, visible=False)
    assert w.team() == []
    with pytest.raises(NotFound):
        w.open()


def test_taking_over_a_held_step_is_reassigning_it_to_oneself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, ABOVE_10L, ADMIN, holder=HOLDER)
    assert w.open().editable is False and w.team() == [("t1", False)]
    who = tasks.Candidate(str(ME), "Priya", "p@x")
    other = tasks.Candidate(str(uuid.uuid4()), "Ravi", "r@x")

    async def people(ctx: Any) -> dict:
        return {ME: (who, {}, {"business_admin"}, {})}

    async def eligible(*_: Any) -> list:
        return [other]

    monkeypatch.setattr(reassign, "people", people)
    monkeypatch.setattr(reassign, "eligible", eligible)
    found = asyncio.run(reassign.reassignable(w.ctx, ME, "t1"))
    assert found.pickable.people == [who, other] and found.taking == str(ME)

    async def barred(*_: Any) -> set:  # separation of duties (#217) still holds
        return {ME}

    monkeypatch.setattr(tasks, "_barred", barred)
    found = asyncio.run(reassign.reassignable(w.ctx, ME, "t1"))
    assert found.pickable.people == [other] and found.taking is None


def test_taking_over_again_after_a_lost_answer_is_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first request made them the holder: the same one again still finds them."""
    w = World(monkeypatch, ABOVE_10L, ADMIN, holder=ME)
    who = tasks.Candidate(str(ME), "Priya", "p@x")

    async def people(ctx: Any) -> dict:
        return {ME: (who, {}, {"business_admin"}, {})}

    async def eligible(*_: Any) -> list:
        return []

    monkeypatch.setattr(reassign, "people", people)
    monkeypatch.setattr(reassign, "eligible", eligible)
    found = asyncio.run(reassign.reassignable(w.ctx, ME, "t1", ME))
    assert found.pickable.people == [who] and found.taking == str(ME)


def test_take_is_not_offered_where_it_would_be_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Separation of duties, or already one of the step's approvers: listed, without Take."""

    async def me(*_: Any) -> set:
        return {ME}

    for check in ("_barred", "_deciders"):
        with monkeypatch.context() as m:
            w = World(m, ABOVE_10L, ADMIN)
            m.setattr(tasks, check, me)
            assert w.team() == [("t1", False)], check


def test_a_lead_without_a_policy_is_not_offered_the_step_themselves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, doc(), tasks.Person(ME, {"finance": 3}), holder=HOLDER)

    async def eligible(*_: Any) -> list:
        return []

    monkeypatch.setattr(reassign, "eligible", eligible)
    assert asyncio.run(reassign.reassignable(w.ctx, ME, "t1")).pickable.people == []


@pytest.mark.parametrize("group", ["finance__L2", None, "ops__L2"])
def test_a_fallbacks_step_is_its_groups_and_goes_back_to_it(
    monkeypatch: pytest.MonkeyPatch, group: str | None
) -> None:
    """Issue 488: with the field empty the fallback's group has the step. Filled, the step is that
    person's, also when a deadline offered it to another group."""
    wf = doc()
    step = next(t for t in tasks._flow_tasks(wf["flows"][0]) if t["id"] == "fin_check")
    step["performer"] = {"from_field": "payer", "fallback": {"department": "finance", "level": 2}}
    w = World(monkeypatch, wf, tasks.Person(ME, {"finance": 3}), holder=HOLDER)
    w.task |= {"taskDefinitionKey": "fin_check", "formKey": "zm:fin_check"}
    w.engine.links = [{"groupId": group}] if group else []
    theirs = tasks.Candidate(str(uuid.uuid4()), "Ravi", "r@x")

    async def eligible(*_: Any) -> list:
        return [theirs]

    async def listed(*_: Any) -> Any:
        return tasks.Pickable("Finance", [])

    monkeypatch.setattr(reassign, "eligible", eligible)
    monkeypatch.setattr(tasks, "_people_on", listed)
    found = asyncio.run(reassign.reassignable(w.ctx, ME, "t1"))
    back = reassign._check(w.ctx, ME, "t1", None, True, False)
    if group == "finance__L2":
        assert (found.field, found.pickable.people) == (None, [theirs])
        assert asyncio.run(back).group == group
    else:
        assert (found.field, found.pickable.people) == ("payer", [])
        with pytest.raises(Conflict, match="person field"):
            asyncio.run(back)


def test_a_holder_the_viewer_may_not_know_is_not_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A step assigned from a field hidden from them: listed without its holder, and not among
    those they may reassign, which would be refused."""
    wf = doc(by=[{"role": "business_admin"}])
    w = World(monkeypatch, wf, ADMIN, holder=HOLDER)
    monkeypatch.setattr(reassign, "assigned_from", lambda *_: "payer")
    monkeypatch.setattr(tasks, "hidden_fields", lambda *_: {"payer"})
    found = asyncio.run(team.find(w.ctx, ME))
    assert found is not None
    (step,) = found.steps
    assert (step.item.assignee, step.item.assignee_name, step.may) == (None, None, False)
    assert w.team() == []


@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.parametrize("decides", ["people_from_field", "manager_of"])
def test_the_chosen_people_arent_named_to_who_may_not_see_the_field(
    monkeypatch: pytest.MonkeyPatch, decides: str, hidden: bool
) -> None:
    """Issue 712: on Team and in the dialog, as in the case list. The step is still theirs to
    give."""
    wf = doc(by=[{"role": "business_admin"}])
    w = World(monkeypatch, wf, ADMIN)
    stage = wf["flows"][0]["stages"][0]
    if decides == "people_from_field":
        stage["tasks"][0]["performer"] = {"people_from_field": "payer"}
        key = stage["tasks"][0]["id"]
        w.task |= {"taskDefinitionKey": key, "formKey": f"zm:{key}"}
    else:
        approver = {"manager_of": "payer"}
        next(t for t in stage["tasks"] if t["id"] == "capex")["approval"]["chain"] = [
            {"approver": approver}
        ]
        key = approvals.step_ids(next(t for t in stage["tasks"] if t["id"] == "capex"))[0]
        w.task |= {"taskDefinitionKey": key, "formKey": f"zm:{key}"}

    async def all_tasks(query: dict[str, Any]) -> list[dict]:
        return [w.task]

    async def given_to(ctx: Any, ids: Any) -> dict[str, list[str]]:
        return {i: ["Bina", "Chitra"] for i in ids}

    async def reassignable(*_: Any) -> Any:
        view: Any = SimpleNamespace(
            task=w.task,
            case=w.case,
            release=SimpleNamespace(workflow=wf),
            hidden=frozenset({"payer"} if hidden else ()),
        )
        return reassign.Reassignable(view, None, tasks.Pickable("Finance", []))

    w.engine.all_tasks = all_tasks  # type: ignore[method-assign]
    monkeypatch.setattr(team, "_reach", lambda *_: {key})
    monkeypatch.setattr(handovers, "given_to", given_to)
    monkeypatch.setattr(reassign, "reassignable", reassignable)
    monkeypatch.setattr(tasks, "hidden_fields", lambda *_: {"payer"} if hidden else set())
    names = [] if hidden else ["Bina", "Chitra"]
    (listed,) = asyncio.run(delegation.team_tasks(w.ctx, ME))
    assert list(listed.offered_to) == names
    assert asyncio.run(reassign.candidates(w.ctx, ME, "t1")).offered_to == names


# --- who has a team list -------------------------------------------------------------------------


def test_who_has_a_team_page() -> None:
    wf = copy.deepcopy(ABOVE_10L)
    assert team.leads(wf, ADMIN)
    assert team.leads(wf, tasks.Person(ME, {"ops": 2}))
    assert not team.leads(wf, tasks.Person(ME, {"ops": 1}, frozenset({"cfo"})))
    assert not team.leads(doc(), ADMIN) and not team.leads(None, ADMIN)
    peers = doc(by="same_or_above")
    assert team.leads(peers, tasks.Person(ME, {"ops": 1})) and not team.leads(peers, ADMIN)


def test_the_steps_looked_up_are_the_flows_that_name_them() -> None:
    forms = ["capex", APPROVAL, "ops_open", "start:spend", "elsewhere"]
    assert team._reach(ABOVE_10L, forms, ADMIN, None) == {"capex", APPROVAL, "ops_open"}
    assert team._reach(ABOVE_10L, forms, ADMIN, "other") == set()
    assert team._reach(ABOVE_10L, forms, tasks.Person(ME, {"finance": 1}), None) == set()

"""Issue 503: an approval everyone who could take it is kept from, by separation of duties or
because they decided it already. A level or a role gets it, or whoever did the work may approve
with a reason; with nothing set the client admin hears of it, and the step says why."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import (
    barred,
    cases,
    comments,
    errors,
    handovers,
    hooks,
    reassign,
    releases,
    tasks,
    unreachable,
)
from zm_api.errors import NotFound

from .test_tasks_unit import _with_approval

SAM, ANA, CFO = (uuid.UUID(int=n) for n in (1, 2, 3))
NAMES = {SAM: "Sam", ANA: "Ana", CFO: "Cora"}
T0 = datetime(2026, 12, 1, tzinfo=UTC)
CHAIN = [{"approver": {"department": "bd", "level": 2}}]


class Conn:
    async def __aenter__(self) -> "Conn":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None


class Engine:
    def __init__(self, task: dict[str, Any], groups: list[str]) -> None:
        self.task, self.groups = task, groups
        self.linked = 0

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        if "candidateGroups" in query:  # every group here has an active holder
            return [dict(self.task)] if set(self.groups) & set(query["candidateGroups"]) else []
        if query.get("unassigned") and self.task["assignee"]:
            return []
        return [dict(self.task)]

    async def get_task(self, task_id: str) -> dict[str, Any]:
        if task_id != self.task["id"]:
            raise NotFound("No such task")
        return self.task

    async def identity_links(self, _id: str) -> list[dict[str, Any]]:
        self.linked += 1
        held = self.task["assignee"]
        return [{"type": "candidate", "groupId": g} for g in self.groups] + (
            [{"type": "assignee", "userId": held}] if held else []
        )

    async def add_candidate_group(self, _id: str, group: str) -> None:
        self.groups.append(group)

    async def hand(self, _id: str, user: str | None) -> None:
        self.task["assignee"] = user

    async def restore_holder(self, task: dict[str, Any]) -> None:
        self.task["assignee"] = task["assignee"]


class World:
    """One case at the approval of what Sam submitted, by BD L2: Sam alone, unless `people` says
    who else is active."""

    def __init__(
        self,
        mp: pytest.MonkeyPatch,
        if_all_barred: Any = None,
        *,
        people: dict[uuid.UUID, Any] | None = None,
        chain: list[dict[str, Any]] = CHAIN,
        history: list[tuple[str, uuid.UUID]] | None = None,
        holder: uuid.UUID | None = None,
        groups: list[str] | None = None,
        takes: Any = None,
        sees: Any = "all",
        values: dict[str, Any] | None = None,
    ) -> None:
        """`takes`: the flow's `reassign.by`; `sees`: the cases a CFO sees; `values`: the case's."""
        more = {} if if_all_barred is None else {"if_all_barred": if_all_barred}
        self.wf, self.tid = _with_approval(chain, **more)
        self.wf["org"]["roles"] = [{"key": "cfo", "name": "CFO", "sees": sees}]
        if takes is not None:
            self.wf["flows"][0]["reassign"] = {"by": takes}
        self.key = f"{self.tid}__appr_bd_L2" if chain is CHAIN else f"{self.tid}__appr_by_boss"
        if chain is not CHAIN and "department" in chain[0]["approver"]:
            self.key = f"{self.tid}__appr_bd_L2"
        self.task = {
            "id": "t",
            "taskDefinitionKey": self.key,
            "processDefinitionId": "p",
            "assignee": str(holder) if holder else None,
        }
        self.engine = Engine(self.task, ["bd__L2"] if groups is None else groups)
        everyone = {SAM: ({"bd": 2}, set())} | (people or {})
        self.recorded: list[dict[str, Any]] = []
        self.told: list[dict[str, Any]] = []
        case = SimpleNamespace(
            id=uuid.uuid4(), code="S-1", flow=self.wf["flows"][0]["key"], started_version=1,
            release_version=1,
        )  # fmt: skip
        comment = {"type": "string", "title": "Comment"}
        form = {
            "schema": {
                "properties": {f"zm:{self.key}_comment": comment},
                "required": [f"zm:{self.key}_outcome"],
            },
            "layout": [],
        }
        release = SimpleNamespace(workflow=self.wf, forms={f"zm:{self.key}": form})
        seen = [
            {"task_def_key": k or self.tid, "submitted_by": by}
            for k, by in (history or [("", SAM)])
        ]
        item = SimpleNamespace(
            id="t", name="LOI: BD L2 approval", assignee_name=None, case_code="S-1", created=T0
        )

        def gives(value: Any) -> Any:
            async def give(*_: Any, **__: Any) -> Any:
                return value

            return give

        async def person(_conn: Any, who: uuid.UUID) -> tasks.Person:
            levels, roles = everyone[who]
            return tasks.Person(who, levels, frozenset(roles))

        async def record(_conn: Any, view: Any, key: str, task_id: str, by: Any, **kw: Any) -> None:
            self.recorded.append({"case": view.case.code, "key": key, "by": by, **kw})

        async def tell(_conn: Any, *a: Any) -> None:
            self.told.append({"to": a[-1]})

        members = {
            uid: comments.Member(
                NAMES[uid], levels, frozenset(roles), False, {}, dict.fromkeys(roles, frozenset())
            )
            for uid, (levels, roles) in everyone.items()
        }
        self.directories = 0

        async def directory(*_: Any) -> comments.Directory:
            self.directories += 1
            return comments.Directory(members, frozenset(by for _, by in history or [("", SAM)]),
                                      self.wf)  # fmt: skip

        mp.setattr(comments, "_directory", directory)
        mp.setattr(comments, "_latest", gives(values or {}))
        mp.setattr(cases, "_reached", gives(set()))
        mp.setattr(tasks, "decisions", gives(seen))
        mp.setattr(tasks, "decisions_of", gives({case.id: seen}))
        mp.setattr(tasks, "person", person)
        mp.setattr(tasks, "_items", gives([(item, case, {"department": "bd", "name": "BD"})]))
        mp.setattr(tasks, "_workflows", gives({1: self.wf}))
        mp.setattr(tasks, "_form_key", lambda t: f"zm:{self.key}")
        mp.setattr(tasks, "binding", lambda form, *_: form)
        mp.setattr(tasks, "visible_form", lambda form, *_: form)
        mp.setattr(tasks, "hidden_fields", lambda *_: set())
        mp.setattr(tasks, "names_of", gives({str(k): v for k, v in NAMES.items()}))
        mp.setattr(releases, "release_for_task", gives(release))
        mp.setattr(releases, "active_release", gives(None))
        mp.setattr(reassign, "record", record)
        mp.setattr(barred, "_tell", tell)
        mp.setattr(handovers, "given_to", gives({}))
        mp.setattr(barred, "_apart_keys", gives([]))
        mp.setattr(hooks, "_system_user", gives(uuid.UUID(int=99)))
        mp.setattr(
            reassign,
            "people",
            gives(
                {
                    uid: (tasks.Candidate(str(uid), NAMES[uid], ""), levels, roles, {})
                    for uid, (levels, roles) in everyone.items()
                }
            ),
        )
        db = SimpleNamespace(connect=Conn, begin=Conn)
        client = SimpleNamespace(slug="pilot")
        self.ctx: Any = SimpleNamespace(operaton=self.engine, db=db, client=client)

    def view(self, who: uuid.UUID) -> tasks.TaskView:
        return asyncio.run(tasks.open_task(self.ctx, who, "t"))

    def pass_(self) -> int:
        return self.passed().get("fell_back", 0)

    def passed(self) -> dict[str, int]:
        return {k: n for k, n in asyncio.run(barred.fall_back(self.ctx)).items() if n}


ANA_L2 = {ANA: ({"bd": 2}, set())}
CORA = {CFO: ({}, {"cfo"})}


@pytest.mark.parametrize(
    ("to", "group"),
    [({"role": "cfo"}, "role__cfo"), ({"department": "legal", "level": 2}, "legal__L2")],
)
def test_the_only_supervisor_did_the_work_so_the_approval_goes_to_the_fallback(
    monkeypatch: pytest.MonkeyPatch, to: dict[str, Any], group: str
) -> None:
    """The acceptance criterion, for a role and for a level."""
    w = World(monkeypatch, to, people=CORA)
    assert w.pass_() == 1
    assert w.engine.groups == ["bd__L2", group]  # BD L2 keeps it: someone new there may take it
    [row] = w.recorded
    assert (row["by"], row["to_group"], row["kind"]) == (uuid.UUID(int=99), group, "admin")
    assert row["reason"] == barred.WHY
    assert w.pass_() == 0  # it has gone there
    if "role" in to:
        assert w.view(CFO).editable
        # Sam still may not, and is told that someone else must
        assert w.view(SAM).read_only_reason == tasks.SELF_APPROVAL


def test_a_step_someone_else_can_still_do_stays_where_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, {"role": "cfo"}, people=ANA_L2 | CORA)
    assert w.pass_() == 0 and w.engine.groups == ["bd__L2"] and w.recorded == []
    assert w.engine.linked == 0  # no level is wholly barred, so the engine isn't asked again
    assert w.view(SAM).read_only_reason == tasks.SELF_APPROVAL


def test_a_named_approver_who_did_the_work_hands_it_to_the_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = [{"approver": {"from_field": "boss"}}]
    w = World(monkeypatch, {"role": "cfo"}, people=CORA, chain=chain, holder=SAM, groups=[])
    assert w.pass_() == 1
    assert w.task["assignee"] is None and w.engine.groups == ["role__cfo"]
    assert w.recorded[0]["from_user"] == SAM


@pytest.mark.parametrize("to", [None, {"role": "cfo"}, "allow_with_reason"])
def test_a_holder_who_became_barred_gives_the_step_back_to_the_others(
    monkeypatch: pytest.MonkeyPatch, to: Any
) -> None:
    """Issue 692: Sam corrected a value while he held the approval; Ana could do it."""

    @asynccontextmanager
    async def handing(*_: Any) -> Any:
        yield SimpleNamespace(begin=Conn)

    monkeypatch.setattr(handovers, "handing", handing)
    w = World(monkeypatch, to, people=ANA_L2 | CORA, holder=SAM)
    assert asyncio.run(barred.stuck(w.ctx)) == []  # not one nobody can do
    w.task["suspended"] = True
    assert w.passed() == {} and w.task["assignee"] == str(SAM)  # its case is on hold
    del w.task["suspended"]
    read = dict(w.task)
    record = reassign.record

    async def fails(*_: Any, **__: Any) -> None:
        assert w.task["assignee"] is None
        raise RuntimeError("the database went away")

    monkeypatch.setattr(reassign, "record", fails)
    with pytest.raises(RuntimeError):
        w.passed()
    assert w.task["assignee"] == str(SAM)  # his again, so the next pass tries again
    monkeypatch.setattr(reassign, "record", record)
    assert w.passed() == {"given_back": 1}
    assert w.task["assignee"] is None and w.engine.groups == ["bd__L2"]
    [row] = w.recorded
    assert (row["from_user"], row["to_group"], row["kind"]) == (SAM, "bd__L2", "unclaim")
    assert row["reason"] == barred.WHY_BACK
    assert w.passed() == {} and w.view(ANA).editable

    w.task["assignee"] = str(ANA)  # given to her since the step was read
    w.engine.all_tasks = _async([read])  # type: ignore[method-assign]
    assert w.passed() == {} and w.task["assignee"] == str(ANA)


def test_a_holder_who_may_do_the_step_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, {"role": "cfo"}, people=ANA_L2 | CORA, holder=ANA)
    assert w.passed() == {} and w.task["assignee"] == str(ANA)


def test_a_step_given_to_someone_since_it_was_read_stays_theirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain = [{"approver": {"from_field": "boss"}}]
    w = World(monkeypatch, {"role": "cfo"}, people=CORA, chain=chain, holder=SAM, groups=[])
    w.engine.all_tasks = _async([dict(w.task)])  # type: ignore[method-assign]
    w.task["assignee"] = str(ANA)  # a client admin gave it to her
    assert w.pass_() == 0
    assert w.task["assignee"] == str(ANA) and w.engine.groups == []


def test_a_step_moves_only_once_its_history_is_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """Else the next pass would find it done, and nobody would ever be told."""
    w = World(monkeypatch, {"role": "cfo"}, people=CORA)
    record = reassign.record

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(reassign, "record", fails)
    with pytest.raises(RuntimeError):
        w.pass_()
    assert w.engine.groups == ["bd__L2"]
    monkeypatch.setattr(reassign, "record", record)
    assert w.pass_() == 1 and w.engine.groups == ["bd__L2", "role__cfo"] and len(w.told) == 1


def test_an_approval_several_must_give_falls_back_once_all_of_them_have(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 218: two of BD L2 must approve; Sam did the work and Ana gave the first."""
    two = [{**CHAIN[0], "mode": "all", "of": 2}]
    w = World(monkeypatch, {"role": "cfo"}, people=ANA_L2 | CORA, chain=two)
    assert w.pass_() == 0
    w = World(
        monkeypatch,
        {"role": "cfo"},
        people=ANA_L2 | CORA,
        chain=two,
        history=[("", SAM), (w.key, ANA)],
    )
    assert w.pass_() == 1


def test_a_held_case_waits_for_its_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, {"role": "cfo"}, people=CORA)
    w.task["suspended"] = True
    assert w.pass_() == 0 and w.engine.groups == ["bd__L2"]


def test_allow_with_a_reason_lets_them_approve_only_when_nobody_else_can(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, "allow_with_reason")
    view = w.view(SAM)
    assert view.editable and view.read_only_reason is None and view.own_work
    comment = f"zm:{w.key}_comment"
    assert comment in view.form["schema"]["required"]  # the reason
    for blank in ("", "   "):
        with pytest.raises(errors.UnprocessableContent) as refused:
            tasks._validate(view.form, {f"zm:{w.key}_outcome": "approve", comment: blank})
        assert {"path": f"/{comment}", "message": "Required"} in [
            {"path": e.path, "message": e.message} for e in refused.value.errors or []
        ]
    assert w.pass_() == 0 and w.engine.groups == ["bd__L2"]
    monkeypatch.setattr(unreachable, "held", _held({"bd__L1", "bd__L2"}))
    assert asyncio.run(unreachable.causes(w.ctx)) == []  # someone can take it

    w = World(monkeypatch, "allow_with_reason", people=ANA_L2)
    view = w.view(SAM)
    assert not view.editable and view.read_only_reason == tasks.SELF_APPROVAL
    ana = w.view(ANA)  # she did none of it: no reason asked
    assert ana.editable and not ana.own_work
    assert comment not in ana.form["schema"]["required"]


CFO_TAKES = [{"role": "cfo"}]
IN_PUNE = [{"role": "cfo", "when": {"field": "city", "op": "eq", "value": "Pune"}}]


def test_nobody_approves_their_own_work_while_the_policy_lets_someone_else_take_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 503: Cora is no candidate, but the flow's `reassign.by` names her, so she may take the
    free step and approve it: Sam may not, and it isn't one nobody can do."""
    w = World(monkeypatch, "allow_with_reason", people=CORA, takes=CFO_TAKES)
    view = w.view(SAM)
    assert not view.editable and view.read_only_reason == tasks.SELF_APPROVAL and not view.own_work
    monkeypatch.setattr(cases, "visible", _async(True))
    assert w.view(CFO).editable and not w.view(CFO).own_work

    w = World(monkeypatch, {"department": "legal", "level": 2}, people=CORA, takes=CFO_TAKES)
    assert asyncio.run(barred.stuck(w.ctx)) == [] and w.pass_() == 0
    assert w.view(SAM).read_only_reason == tasks.SELF_APPROVAL
    monkeypatch.setattr(unreachable, "held", _held({"bd__L1", "bd__L2"}))
    assert asyncio.run(unreachable.causes(w.ctx)) == []


@pytest.mark.parametrize(
    "world",
    [
        {"takes": CFO_TAKES, "history": [("", SAM), ("", CFO)]},  # she did the work too
        {"takes": IN_PUNE, "values": {"city": "Delhi"}},
        {"takes": IN_PUNE},  # not known yet: a policy never admits on a guess
        {"takes": CFO_TAKES, "sees": "own"},  # the case isn't in her scope
        {"takes": [{"department": "legal", "level": 2}]},  # names nobody active
        {"takes": "same_or_above"},  # they hand it on, never take it
        {},
    ],
    ids=["barred too", "condition false", "condition unknown", "case unseen", "nobody", "reads",
         "no policy"],
)  # fmt: skip
def test_someone_the_policy_doesnt_let_take_this_step_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]
) -> None:
    w = World(monkeypatch, "allow_with_reason", people=CORA, **world)
    view = w.view(SAM)
    assert view.editable and view.own_work
    w = World(monkeypatch, None, people=CORA, **world)
    assert [s.task["id"] for s in asyncio.run(barred.stuck(w.ctx))] == ["t"]
    assert (w.view(SAM).read_only_reason or "").startswith(barred.WHY)


def test_the_policys_condition_is_read_on_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, "allow_with_reason", people=CORA, takes=IN_PUNE, values={"city": "Pune"})
    assert w.view(SAM).read_only_reason == tasks.SELF_APPROVAL


def test_a_step_someone_holds_cant_be_taken_by_the_policys_people(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tasks.may_open`: they take a free step only, so the fallback still gets this one."""
    chain = [{"approver": {"from_field": "boss"}}]
    more: dict[str, Any] = {"people": CORA, "chain": chain, "holder": SAM, "groups": []}
    w = World(monkeypatch, "allow_with_reason", takes=CFO_TAKES, **more)
    assert w.view(SAM).own_work
    monkeypatch.setattr(cases, "visible", _async(True))
    monkeypatch.setattr(reassign, "_memberships", _async({}))
    assert not w.view(CFO).editable
    w = World(monkeypatch, {"role": "cfo"}, takes=CFO_TAKES, **more)
    assert w.pass_() == 1


def test_the_policys_people_are_looked_up_only_for_a_step_its_own_cant_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, "allow_with_reason", people=ANA_L2 | CORA, takes=CFO_TAKES)
    assert asyncio.run(barred.stuck(w.ctx)) == [] and not w.view(SAM).editable
    assert w.directories == 0


def test_the_refusal_before_the_engine_is_told_reads_the_step_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, "allow_with_reason")
    asyncio.run(tasks.refuse_self_approval(w.ctx, w.view(SAM), SAM))
    w = World(monkeypatch)
    with pytest.raises(errors.Forbidden, match="someone else must approve"):
        asyncio.run(tasks.refuse_self_approval(w.ctx, w.view(SAM), SAM))


def test_with_nothing_set_the_step_says_why_and_the_client_admin_hears_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch)
    why = w.view(SAM).read_only_reason
    assert why is not None and why.startswith(barred.WHY) and "client admin" in why
    assert w.pass_() == 0
    monkeypatch.setattr(unreachable, "held", _held({"bd__L1", "bd__L2"}))
    [cause] = asyncio.run(unreachable.causes(w.ctx))
    assert (cause.kind, cause.department, cause.level) == ("barred", "bd", 2)
    assert cause.key == "barred:bd__L2" and "did the work" in cause.label
    assert [s.task_id for s in cause.steps] == ["t"]


def test_a_fallback_who_did_the_work_too_is_told_to_the_client_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, {"role": "cfo"}, people={SAM: ({"bd": 2}, {"cfo"})})
    assert w.pass_() == 1 and w.pass_() == 0
    assert "client admin" in (w.view(SAM).read_only_reason or "")
    monkeypatch.setattr(unreachable, "held", _held({"bd__L1", "bd__L2", "role__cfo"}))
    [cause] = asyncio.run(unreachable.causes(w.ctx))
    assert cause.key == "barred:bd__L2,role__cfo" and "Role: CFO" in cause.label


def test_an_approval_of_named_people_who_all_did_the_work_is_found_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named as candidates, with nobody's level wholly barred: Ana has Sam's."""
    boss = [{"approver": {"from_field": "boss"}}]
    w = World(monkeypatch, people=ANA_L2, chain=boss, groups=[])
    links = [{"type": "candidate", "userId": str(SAM)}]
    w.engine.identity_links = _async(links)  # type: ignore[method-assign]
    [found] = asyncio.run(barred.stuck(w.ctx))
    assert found.cause == f"barred:{SAM}"


def test_given_to_several_who_are_all_barred_it_is_listed_and_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 712: Ana of its group could do it, once a supervisor opens it to the group again."""
    w = World(monkeypatch, {"role": "cfo"}, people=ANA_L2 | CORA, groups=[])
    links = [{"type": "candidate", "userId": str(SAM)}]
    w.engine.identity_links = _async(links)  # type: ignore[method-assign]
    assert asyncio.run(barred.stuck(w.ctx)) == []  # not seen, were it not known to be given
    monkeypatch.setattr(handovers, "given_to", _async({"t": ["Sam"]}))
    [found] = asyncio.run(barred.stuck(w.ctx))
    assert found.cause == f"barred:{SAM}"
    assert w.pass_() == 0 and w.recorded == []
    assert "client admin" in (w.view(SAM).read_only_reason or "")  # and is promised to nobody


def test_the_head_of_the_group_it_was_taken_from_still_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 712: a Legal step in BD's stage, given to several people by name."""
    w = World(monkeypatch, people={ANA: ({"legal": 2}, set())}, groups=[], history=[("x", CFO)])
    links = [{"type": "candidate", "userId": str(SAM)}]
    w.engine.identity_links = _async(links)  # type: ignore[method-assign]
    monkeypatch.setattr(cases, "visible", _async(True))
    monkeypatch.setattr(handovers, "first_of", _async(None))
    with pytest.raises(NotFound):
        w.view(ANA)
    links_before = {"groupId": {"legal__L1"}, "userId": set()}
    first = handovers.First(links_before, None, frozenset({str(SAM)}))
    monkeypatch.setattr(handovers, "first_of", _async(first))
    assert w.view(ANA).editable is False
    assert w.view(SAM).editable is True


def _async(value: Any) -> Any:
    async def give(*_: Any) -> Any:
        return value

    return give


def _held(groups: set[str]) -> Any:
    async def held(_conn: Any) -> Any:
        return groups, {str(SAM)}, set()

    return held


# --- issue 504: a step that isn't an approval, kept from whoever did an earlier one ---------------


class Apart(World):
    """One case at its verdict, `not_done_by` the checklist's doer: Sam did that one."""

    def __init__(self, mp: pytest.MonkeyPatch, **more: Any) -> None:
        super().__init__(mp, history=[("", SAM)], **more)
        first = next(t for s in self.wf["flows"][0]["stages"] for t in s["tasks"]
                     if t["id"] == self.tid)  # fmt: skip
        first["name"] = "Checklist"
        del first["approval"]
        verdict = {**first, "id": "verdict", "name": "Verdict", "not_done_by": [self.tid]}
        self.wf["flows"][0]["stages"][0]["tasks"].append(verdict)
        self.key = self.task["taskDefinitionKey"] = "verdict"
        forms = asyncio.run(releases.release_for_task(self.ctx, "p")).forms
        forms["zm:verdict"] = {"schema": {"properties": {}}, "layout": []}
        mp.setattr(barred, "_apart_keys", _async(["verdict"]))


def test_whoever_did_the_checklist_cant_take_or_be_given_its_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The acceptance criterion."""
    w = Apart(monkeypatch, people=ANA_L2)
    view = w.view(SAM)
    why = "Whoever did “Checklist” can't do this step; someone else must"
    assert not view.editable and view.read_only_reason == why
    assert w.view(ANA).editable
    assert asyncio.run(tasks.barred_approvers(w.ctx, w.view(ANA))) == {SAM}
    with pytest.raises(errors.Forbidden, match="someone else must"):
        asyncio.run(tasks.refuse_self_approval(w.ctx, view, SAM))
    monkeypatch.setattr(reassign, "supervises", _async(True))
    able = asyncio.run(reassign.reassignable(w.ctx, ANA, "t")).pickable.people
    assert [p.id for p in able] == [str(ANA)]
    with pytest.raises(errors.UnprocessableContent, match="Checklist"):
        asyncio.run(reassign._check(w.ctx, ANA, "t", SAM, False, False))
    assert asyncio.run(barred.stuck(w.ctx)) == []


@pytest.mark.parametrize("holder", [None, SAM])
def test_a_step_only_its_barred_doer_could_do_is_under_needs_attention(
    monkeypatch: pytest.MonkeyPatch, holder: uuid.UUID | None
) -> None:
    w = Apart(monkeypatch, holder=holder)
    assert w.view(SAM).read_only_reason == f"{barred.WHY_STEP}. {barred.ASK_ADMIN}"
    assert w.pass_() == 0 and w.recorded == []  # it has no fallback
    monkeypatch.setattr(unreachable, "held", _held({"bd__L1", "bd__L2"}))
    [cause] = asyncio.run(unreachable.causes(w.ctx))
    assert cause.kind == "barred" and [s.task_id for s in cause.steps] == ["t"]


def test_a_step_that_names_none_is_kept_from_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    w = Apart(monkeypatch)
    del w.wf["flows"][0]["stages"][0]["tasks"][-1]["not_done_by"]
    assert w.view(SAM).editable and asyncio.run(barred.stuck(w.ctx)) == []


def test_the_steps_to_look_for_are_read_from_the_releases() -> None:
    step = {"id": "verdict", "not_done_by": ["check"]}
    flow = {"stages": [{"tasks": [{"id": "check"}, {"lanes": [[step]]}]}, {"use": "x"}]}
    sub = {"stages": [{"tasks": [step | {"id": "again"}, {"id": "last", "not_done_by": []}]}]}
    sent = {"broadcasts": [{"step": step | {"id": "sent"}}], "stages": []}
    rows = [({"flows": [flow, sent], "subflows": {"x": sub}},), ({"flows": [flow]},)]
    conn: Any = SimpleNamespace(execute=_async(rows))
    # and the steps they are kept apart from: one may be reopened on its own
    assert asyncio.run(barred._apart_keys(conn)) == ["again", "check", "sent", "verdict"]


@pytest.mark.parametrize(
    ("done", "marks", "kept"),
    [
        (["check", "verdict"], {"m_b": "done"}, {ANA}),  # its stage is over: nobody asks it again
        (["check", "verdict"], {"m_b": None}, set()),  # it starts again, and so does the verdict
        (["check"], {"m_b": "running"}, set()),
        (["check", "verdict", "check"], {"m_b": "done"}, {ANA}),  # reopened again: it still stands
        ([], {}, set()),
    ],
)
def test_a_step_reopened_on_its_own_isnt_for_whoever_judged_it(
    done: list[str], marks: dict[str, Any], kept: set[uuid.UUID]
) -> None:
    """Shrey on #647: Ana gave the verdict on Sam's check, which a supervisor reopens (#550)."""
    level = {"performer": {"department": "bd", "level": 1}}
    check, later = {"id": "check", "name": "Check", **level}, {"id": "later", "name": "L", **level}
    verdict = {"id": "verdict", "name": "Verdict", "not_done_by": ["check"], **level}
    stages = [{"key": "a", "tasks": [check, later]}, {"key": "b", "tasks": [verdict]}]
    wf = {"flows": [{"key": "f", "stages": stages}], "org": {}}
    who = {"check": SAM, "verdict": ANA}
    seen: Any = [{"task_def_key": k, "submitted_by": who[k]} for k in done]
    ctx: Any = SimpleNamespace(operaton=SimpleNamespace(values=_async(marks)))
    case: Any = SimpleNamespace(id=uuid.uuid4(), flow="f", process_instance_id="p")
    assert asyncio.run(tasks._barred(ctx, wf, "check", case, seen)) == kept
    assert tasks.bar_reason(wf, "check") == (
        "Whoever did “Verdict” can't do this step; someone else must"
    )
    # in one stage the verdict always comes again, after it
    stages[0]["tasks"].append(stages.pop()["tasks"][0])
    assert asyncio.run(tasks._barred(ctx, wf, "check", case, seen)) == set()


def test_of_a_lists_verdicts_only_each_items_last_one_bars() -> None:
    """Greptile on #647: the stage ran again, and Cora gave site 1's verdict anew."""
    level = {"performer": {"department": "bd", "level": 1}}
    verdict = {"id": "verdict", "name": "Verdict", "not_done_by": ["check"], **level}
    each = {"key": "each", "for_each": "sites", "steps": [verdict]}
    stages = [{"key": "a", "tasks": [{"id": "check", "name": "Check", **level}]},
              {"key": "b", "tasks": [each]}]  # fmt: skip
    wf = {"flows": [{"key": "f", "stages": stages}], "org": {}}
    ctx: Any = SimpleNamespace(operaton=SimpleNamespace(values=_async({"m_b": "done"})))
    case: Any = SimpleNamespace(id=uuid.uuid4(), flow="f", process_instance_id="p")
    seen: Any = [{"task_def_key": "check", "submitted_by": SAM, "item": None}]
    seen += [{"task_def_key": "verdict", "submitted_by": u, "item": i}
             for u, i in ((ANA, "1"), (SAM, "2"), (CFO, "1"))]  # fmt: skip
    assert asyncio.run(tasks._barred(ctx, wf, "check", case, seen)) == {SAM, CFO}
    for d in seen:  # not known which item each was for: nobody's is taken for replaced
        d["item"] = None
    assert asyncio.run(tasks._barred(ctx, wf, "check", case, seen)) == {ANA, SAM, CFO}


def test_steps_someone_else_can_do_cost_no_engine_call_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = Apart(monkeypatch, people=ANA_L2)
    assert asyncio.run(barred.stuck(w.ctx)) == [] and w.engine.linked == 0
    # nobody else holds the level: that one is looked at, though not to fall back
    alone = Apart(monkeypatch)
    assert alone.pass_() == 0 and alone.engine.linked == 0
    assert len(asyncio.run(barred.stuck(alone.ctx))) == 1 and alone.engine.linked == 1

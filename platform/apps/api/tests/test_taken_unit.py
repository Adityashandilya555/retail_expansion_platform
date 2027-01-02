"""The "Taken by <name>" status (issue 500) without the stack: who sees it, on what, and what it
never does."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import approvals, cases, sandbox, taken, tasks
from zm_api.errors import NotFound

from .test_takeover_unit import APPROVAL, ME, World, doc

BOSS, OTHER = uuid.uuid4(), uuid.uuid4()
L1 = tasks.Person(ME, {"finance": 1})
L2 = tasks.Person(ME, {"finance": 2})  # the approval's group
NOBODY_ELSE = [{"role": "business_admin"}]


class Steps(World):
    """The world's approval, held by `holder`; `lost`: the outbox says the person had it."""

    def __init__(self, *args: Any, lost: bool = False, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.db.answer("from app.events", ["t1"] if lost else [])
        self.asked: list[dict[str, Any]] = []

    async def _all_tasks(self, query: dict[str, Any]) -> list[dict]:
        self.asked.append(query)
        if "taskIdIn" in query:
            return [self.task] if self.task["id"] in query["taskIdIn"] else []
        return await super()._all_tasks(query)

    def seen(self, case: str | None = "SP-1") -> list[tuple[str, str | None]]:
        found = asyncio.run(taken.find(self.ctx, self.me.id, case))
        return [(t.name, t.by_name) for t in found]


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> None:
    from .test_delegation_unit import Result

    monkeypatch.setattr(Result, "scalars", lambda self: self.rows, raising=False)


def world(mp: pytest.MonkeyPatch, me: tasks.Person, wf: dict[str, Any], **kw: Any) -> Steps:
    w = Steps(mp, wf, me, **{"holder": BOSS} | kw)

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        return {c: w.case for c in codes if c == "SP-1"}

    async def names_of(conn: Any, ids: Any) -> dict[str, str]:
        return {str(i): "Boss" for i in ids if i == BOSS}

    mp.setattr(tasks, "_cases_by_code", by_code)
    mp.setattr(tasks, "names_of", names_of)
    return w


SAID_BY_PAYER: list[dict[str, Any]] = [
    {"from_field": "payer"},
    {"manager_of": "payer", "up": 1},
    {"department": "finance", "level": 2, "region_from": "payer"},
    {"rule": "who", "output": "group"},
]


def decided_by(approver: dict[str, Any], **approval: Any) -> tuple[dict[str, Any], str]:
    """The world's flow with its approval step given to `approver`, and that step's id."""
    wf = doc()
    wf["rules"] = {"who": {"name": "Who", "inputs": ["payer"]}}
    (task,) = [t for t in tasks._flow_tasks(wf["flows"][0]) if t["id"] == "capex"]
    task["approval"] = {"chain": [{"approver": approver}], **approval}
    (key,) = approvals.step_ids(task)
    return wf, key


def test_whoever_held_it_sees_who_has_it_and_still_opens_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the inbox and on the case, though a list policy refuses them and the case left their
    scope with the step: the step itself is a 404."""
    w = world(monkeypatch, L1, doc(by=NOBODY_ELSE), lost=True, visible=False)
    assert w.seen(None) == w.seen() == [("Approve", "Boss")]
    with pytest.raises(NotFound):
        w.open()


def test_an_old_lost_step_is_found_however_many_came_after(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, L1, doc(by=NOBODY_ELSE), lost=True)
    # the ids sort before and after it: it is on neither the first page nor the last
    many = [f"a{n}" for n in range(300)] + ["t1"] + [f"z{n}" for n in range(300)]
    w.db.answer("from app.events", many)
    assert w.seen(None) == [("Approve", "Boss")]
    pages = [q["taskIdIn"] for q in w.asked if "taskIdIn" in q]
    assert sorted(t for p in pages for t in p) == sorted(many)
    assert max(len(p) for p in pages) <= taken.PAGE


def test_someone_who_neither_held_it_nor_is_offered_it_learns_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for policy in ({}, {"by": NOBODY_ELSE}):
        assert world(monkeypatch, L1, doc(**policy)).seen() == []
    # level 3 of the department neither: they have the team's list, if the policy lets them
    assert world(monkeypatch, tasks.Person(ME, {"finance": 3}), doc()).seen() == []


def test_its_group_sees_it_on_a_case_in_their_scope_only(monkeypatch: pytest.MonkeyPatch) -> None:
    w = world(monkeypatch, L2, doc())
    assert w.seen() == [("Approve", "Boss")]
    assert w.seen(None) == []  # the inbox lists only what they lost, not all their colleagues have
    assert world(monkeypatch, L2, doc(), visible=False).seen() == []
    assert w.seen("SP-404") == []


def test_the_flow_says_who_sees_it(monkeypatch: pytest.MonkeyPatch) -> None:
    for shown, before, group in (
        (["previous_holder"], 1, 0),
        (["group"], 0, 1),
        ([], 0, 0),
        (None, 1, 1),
    ):
        wf = doc()
        wf["flows"][0]["taken_visible_to"] = shown
        assert len(world(monkeypatch, L1, wf, lost=True).seen()) == before
        assert len(world(monkeypatch, L2, wf).seen()) == group


def test_a_step_that_is_mine_or_nobodys_is_not_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    assert world(monkeypatch, L2, doc(), lost=True, holder=None).seen() == []
    assert world(monkeypatch, L2, doc(), lost=True, holder=ME).seen() == []
    w = world(monkeypatch, L2, doc(), lost=True, holder=OTHER)
    w.task |= {"owner": str(ME), "delegationState": "PENDING"}  # I asked a colleague
    assert w.seen() == []
    w.task["owner"] = str(BOSS)  # Boss asked them: still Boss's
    assert w.seen() == [("Approve", "Boss")]


def test_a_holder_who_is_a_hidden_fields_value_is_not_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step is an approval: its approver's person, manager or region field, an input of its rule
    table, or the person its SLA hands it to."""
    late = {"escalate": [{"after": "P1D", "to": {"from_field": "payer"}, "action": "reassign"}]}
    level = {"department": "finance", "level": 2}
    flows = [decided_by(a) for a in SAID_BY_PAYER] + [decided_by(level, sla=late)]
    # hidden on every form, or only on the start form (issue 804)
    for unseen, start, name in (
        (set(), set(), "Boss"),
        ({"payer"}, set(), None),
        (set(), {"payer"}, None),
    ):
        monkeypatch.setattr(tasks, "hidden_fields", lambda wf, levels, unseen=unseen: unseen)
        monkeypatch.setattr(cases, "hidden_start_fields", lambda form, levels, start=start: start)
        for wf, key in flows:
            w = world(monkeypatch, L1, wf, lost=True)
            w.task |= {"taskDefinitionKey": key, "formKey": f"zm:{key}"}
            assert w.seen() == [("Approve", name)], (key, unseen)


# --- the case's history --------------------------------------------------------------------------


def question(**changes: Any) -> Any:
    at = tasks.time_of("2026-12-01T10:00:00.000+0000")
    given = {"task_def_key": APPROVAL, "owner": ME, "delegate": BOSS, "at": at, "resolved_at": at}
    named = {"answered": True, "owner_name": "Asha", "delegate_name": "Bina"}
    return SimpleNamespace(**given | named | changes)


def test_history_says_who_asked_and_who_answered() -> None:
    wf = doc()
    flow = tasks._flow(wf, "spend") or {}
    lines = cases.question_events([question()], wf, flow, set())
    assert [(e.kind, e.by_name, e.to_name) for e in lines] == [
        ("help_asked", "Asha", "Bina"),
        ("help_answered", "Bina", "Asha"),
    ]
    assert all(e.task == APPROVAL and e.reason is None for e in lines)
    # a question the step's moving on ended was never answered
    lines = cases.question_events([question(answered=False)], wf, flow, set())
    assert [e.kind for e in lines] == ["help_asked"]


def test_history_hides_who_asked_when_the_field_that_says_it_is_hidden() -> None:
    wf = doc()
    flow = tasks._flow(wf, "spend") or {}
    flow["stages"][0]["tasks"][0]["performer"] = {"from_field": "payer"}
    key = flow["stages"][0]["tasks"][0]["id"]
    asked, answered = cases.question_events([question(task_def_key=key)], wf, flow, {"payer"})
    assert (asked.by, asked.by_name, asked.to_name) == (None, None, "Bina")
    assert (answered.by_name, answered.to_name) == ("Bina", None)


def test_history_hides_the_asker_of_an_approval_a_hidden_field_decides() -> None:
    for approver in SAID_BY_PAYER:
        wf, key = decided_by(approver)
        flow = tasks._flow(wf, "spend") or {}
        rows = [question(task_def_key=key)]
        asked, answered = cases.question_events(rows, wf, flow, {"payer"})
        assert (asked.by, asked.by_name, answered.to_name) == (None, None, None), approver
        assert cases.question_events(rows, wf, flow, set())[0].by_name == "Asha", approver


def test_history_hides_who_asked_for_more_time_when_a_hidden_field_says_who_holds_it() -> None:
    """Issue 720: whoever asked may hold the step; whoever decided looks after it."""
    wf, key = decided_by(SAID_BY_PAYER[0])
    flow = tasks._flow(wf, "spend") or {}
    at = tasks.time_of("2026-12-01T10:00:00.000+0000")
    asked = SimpleNamespace(
        task_ids=["t1"], task_key=key, step_name="Approve", item=None, state="done", reason="away",
        asked_by=ME, asker="Asha", asked_at=at, decided_by=BOSS, decider="Boss", decided_at=at,
        old_due=at, asked_due=at, new_due=at, answer="fine", closed_at=None,
    )  # fmt: skip
    themselves = SimpleNamespace(**vars(asked) | {"decided_by": ME, "decider": "Asha"})

    def names(hidden: set[str], known: set[str] = frozenset()) -> list[Any]:
        rows = cases.more_time_events([asked, themselves], wf, flow, hidden, known)
        return [(e.action, e.by, e.by_name, e.reason) for e in rows]

    told = [
        ("asked", ME, "Asha", "away"),
        ("given", BOSS, "Boss", "fine"),
        ("given", ME, "Asha", "away"),
    ]
    assert names(set()) == names({"payer"}, {key}) == told
    assert names({"payer"}) == [
        ("asked", None, None, "away"),
        ("given", BOSS, "Boss", "fine"),
        ("given", None, None, "away"),
    ]


def test_the_setting_is_read_out_in_words() -> None:
    wf = doc()
    assert "Taken by" not in sandbox.explain(wf, "spend")
    wf["flows"][0]["taken_visible_to"] = ["previous_holder"]
    said = sandbox.explain(wf, "spend")
    assert "on a step someone else has is shown to whoever held it before." in said
    wf["flows"][0]["taken_visible_to"] = []
    assert "is shown to nobody." in sandbox.explain(wf, "spend")

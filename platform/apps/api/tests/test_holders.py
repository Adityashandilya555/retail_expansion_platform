"""Who holds each open step of the listed cases (issue 460), without the stack: the two queries,
the helper-isn't-the-holder rule, the masking and the preview. On a real engine:
test_holders_integration.py."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import (
    approvals,
    archives,
    case_controls,
    cases,
    cases_routes,
    holders,
    preview,
    preview_mock,
    releases,
    scope,
    tasks,
)
from zm_api.context import Preview
from zm_api.holders import Department, Holder, OpenStep
from zm_compiler import ESCALATION_TASK

from .test_ui import matrix_retail, release

ASHA, BINA = str(uuid.uuid4()), str(uuid.uuid4())
NAMES = {ASHA: "Asha", BINA: "Bina"}
AT = datetime(2026, 12, 1, tzinfo=UTC)
DESIGN, FINANCE = Department("design", "Design"), Department("finance", "Finance")


def step(sid: str, **performer: Any) -> dict[str, Any]:
    return {"id": sid, "name": sid.title(), "form": "f", "performer": performer}


def workflow() -> dict[str, Any]:
    """Design and Finance side by side, with a step of each kind of performer and approver."""

    def approved(sid: str, *approvers: dict[str, Any]) -> dict[str, Any]:
        chain = [{"approver": a} for a in approvers]
        return {**step(sid, department="design", level=1), "approval": {"chain": chain}}

    design = [
        step("draw", department="design", level=1),
        step("site_visit", from_field="architect"),
        step("survey", people_from_field="surveyors"),
        step("open_store", role="manager"),
        approved(
            "plan",
            {"department": "finance", "level": 2},
            {"from_field": "architect"},
            {"department": "design", "level": 1, "region_from": "region"},
            {"manager_of": "architect", "up": 1},
            {"manager_of": "initiator", "up": 1},
            {"rule": "who", "output": "group"},
        ),
    ]
    return {
        "schema_version": 3,
        "org": {
            "departments": [
                {"key": k, "name": k.title(), "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2)]}
                for k in ("design", "finance")
            ],
            "roles": [{"key": "manager", "name": "Store manager"}],
        },
        "fields": {
            "architect": {"type": "user", "label": "Architect"},
            "surveyors": {"type": "user", "label": "Surveyors"},
            "region": {"type": "select", "label": "Region"},
            "amount": {"type": "number", "label": "Amount"},
        },
        "rules": {"who": {"name": "Who approves", "inputs": ["amount"]}},
        "forms": {},
        "flows": [
            {
                "key": "launch",
                "stages": [
                    {"key": "drawing", "name": "Drawing", "department": "design", "tasks": design},
                    {
                        "key": "budget",
                        "name": "Budget",
                        "department": "finance",
                        "tasks": [step("pay", department="finance", level=1)],
                    },
                ],
            }
        ],
    }


def held(key: str, who: str | None = None, *groups: str, hidden: tuple[str, ...] = ()) -> Holder:
    doc = workflow()
    opened = OpenStep("MX-1", key, who, groups)
    return holders.holder_of(doc, doc["flows"][0], opened, hidden, NAMES)


# --- who holds one step -------------------------------------------------------------------------


def test_a_step_given_to_several_names_them_and_stays_with_its_department() -> None:
    doc = workflow()
    given = OpenStep("MX-1", "pay", None, (), (BINA, ASHA), ("finance__L1",))
    assert holders.people([given]) == {uuid.UUID(ASHA), uuid.UUID(BINA)}
    told = holders.holder_of(doc, doc["flows"][0], given, (), NAMES)
    assert told.group == "Asha or Bina"
    assert [d.key for d in told.departments] == ["finance"]


def test_a_step_is_held_by_a_person_or_waits_for_its_group() -> None:
    taken = held("draw", ASHA, "design__L1")
    assert taken == Holder("taken", (DESIGN,), user_id=ASHA, name="Asha")
    assert held("draw", None, "design__L1") == Holder("not_taken", (DESIGN,), group="Design · L1")
    above = held("draw", None, "design__L1", "design__L2")
    assert above.group == "Design · L1, L2"
    role = held("open_store", None, "role__manager")
    assert role == Holder("not_taken", (DESIGN,), group="Role: Store manager")
    assert held("draw", str(uuid.uuid4()), "design__L1").name == tasks.UNKNOWN_PERSON
    # an assignee set in the engine by hand must not break the list, whose ids are UUIDs
    by_hand = held("draw", "demo", "design__L1")
    assert (by_hand.user_id, by_hand.name) == (None, tasks.UNKNOWN_PERSON)


def test_an_approval_belongs_to_the_department_it_is_offered_to_not_its_stages() -> None:
    assert held("plan__appr_finance_L2", None, "finance__L2").departments == (FINANCE,)
    assert held("plan__appr_finance_L2", BINA, "finance__L2").departments == (FINANCE,)


def test_an_escalation_says_whom_it_was_raised_to() -> None:
    assert held(ESCALATION_TASK, None, "finance__L2").group == "Finance · L2"


def test_people_a_step_names_are_not_listed_until_one_takes_it() -> None:
    assert held("survey") == Holder("not_taken", (DESIGN,))
    assert held("plan__appr_mgr_initiator_1") == Holder("not_taken", (DESIGN,))


@pytest.mark.parametrize(
    ("key", "field"),
    [
        ("site_visit", "architect"),
        ("survey", "surveyors"),
        ("plan__appr_by_architect", "architect"),
        ("plan__appr_design_L1_r_region", "region"),
        ("plan__appr_mgr_architect_1", "architect"),
        ("plan__appr_rule_who_group", "amount"),
    ],
)
def test_a_step_a_hidden_field_decides_reads_the_same_taken_or_not(key: str, field: str) -> None:
    secret = Holder("hidden", (DESIGN,))
    group = "design__L2__r_west"
    assert held(key, ASHA, hidden=(field,)) == held(key, hidden=(field,)) == secret
    # nor does the group it went to show, or its department
    assert held(key, None, "finance__L2", hidden=(field,)) == secret
    assert held(key, ASHA).name == "Asha"
    assert held(key, None, group).group == "Design · L2"  # never the region
    assert held("draw", ASHA, "design__L1", hidden=(field,)).name == "Asha"


def test_a_step_its_sla_may_give_to_a_hidden_person_names_no_holder() -> None:
    doc = workflow()
    pay = doc["flows"][0]["stages"][1]["tasks"][0]
    late = {"after": "P1D", "to": {"from_field": "architect"}, "action": "reassign"}
    pay["sla"] = {"escalate": [late]}

    def told(who: str | None, *hidden: str) -> Holder:
        opened = OpenStep("MX-1", "pay", who, ("finance__L1",))
        return holders.holder_of(doc, doc["flows"][0], opened, hidden, NAMES)

    assert told(ASHA, "architect") == Holder("hidden", (FINANCE,))
    assert told(ASHA).name == "Asha"
    assert told(None, "architect").group == "Finance · L1"  # nobody to give away


def test_a_step_the_release_does_not_have_says_nothing() -> None:
    assert held("gone", ASHA, "design__L1") == Holder("hidden", ())
    assert held("draw__appr_design_L9", ASHA).state == "hidden"


# --- the queries --------------------------------------------------------------------------------


class Engine:
    def __init__(self, found: list[dict[str, Any]]) -> None:
        self.found, self.calls = found, []  # type: ignore[var-annotated]

    async def all_tasks(self, query: dict[str, Any], *, page: int = 200) -> list[dict[str, Any]]:
        self.calls.append(query)
        return self.found


def task(n: int, key: str, assignee: str | None = None, **more: Any) -> dict[str, Any]:
    return {"id": f"t{n}", "taskDefinitionKey": key, "assignee": assignee, **more}


class Conn:
    """Answers the case list's queries; `offered`: task id → (case code, groups)."""

    def __init__(self, found: list[Any], offered: dict[str, tuple[str, list[str]]]) -> None:
        self.rows, self.offered = found, offered
        self.reads: list[str] = []

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        sql = str(stmt)
        if "operaton.act_hi_actinst" in sql:  # when stages ended (issue 710)
            return []
        self.reads.append(sql)
        if "operaton.act_ru_identitylink" in sql:
            return [
                SimpleNamespace(task_id=t, code=code, groups=groups, people=[], given=None)
                for t, (code, groups) in self.offered.items()
                if t in params["ids"]
            ]
        if "from app.users" in sql:
            return [SimpleNamespace(id=i, name=NAMES[str(i)]) for i in params["ids"]]
        if "from app.memberships" in sql:
            return [SimpleNamespace(user_id=i, department="design", level=2) for i in params["ids"]]
        if "from app.case_values" in sql or "from app.case_stage_imports" in sql:
            return []
        if "from app.case_statuses where case_id = any" in sql:
            return []
        if "from app.cases" in sql:
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: self.rows))
        raise AssertionError(sql)


class Db:
    def __init__(self, conn: Conn) -> None:
        self.conn = conn

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self.conn


def test_a_colleague_asked_to_help_is_not_the_holder() -> None:
    asked = task(1, "draw", BINA, owner=ASHA, delegationState="PENDING")
    answered = task(2, "draw", ASHA, owner=ASHA, delegationState="RESOLVED")
    late = task(3, "draw")  # completed between the two queries
    engine = Engine([asked, answered, late])
    conn = Conn([], {"t1": ("MX-1", ["design__L1"]), "t2": ("MX-2", [])})
    ctx: Any = SimpleNamespace(operaton=engine, db=Db(conn))
    found = asyncio.run(holders.open_steps(ctx, ["MX-2", "MX-1"]))
    assert found == [
        OpenStep("MX-1", "draw", ASHA, ("design__L1",)),
        OpenStep("MX-2", "draw", ASHA),
    ]
    assert holders.people(found) == {uuid.UUID(ASHA)}
    assert engine.calls[0]["processInstanceBusinessKeyIn"] == ["MX-1", "MX-2"]


def test_no_cases_ask_nothing() -> None:
    assert asyncio.run(holders.open_steps(SimpleNamespace(), [])) == []  # type: ignore[arg-type]


def test_the_list_shows_both_holders_from_one_query_each(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC 1, and the cost: 60 cases with two open steps each ask no more than one would."""
    doc, live = workflow(), release()
    rows = [
        {
            "id": uuid.uuid4(),
            "code": f"MX-{i:04d}",
            "flow": "launch",
            "release_version": 1,
            "process_instance_id": f"p{i}",
            "created_at": AT,
            "started_version": 1,
        }
        for i in range(60)
    ]
    found, offered = [], {}
    for i, r in enumerate(rows):
        found += [task(2 * i, "draw", ASHA), task(2 * i + 1, "pay")]
        offered[f"t{2 * i}"] = (r["code"], ["design__L1"])
        offered[f"t{2 * i + 1}"] = (r["code"], ["finance__L1"])
    conn, engine = Conn(rows, offered), Engine(found)

    def answer(value: Any) -> Any:
        async def fake(*_: Any, **__: Any) -> Any:
            return value

        return fake

    async def history(ctx: Any, ids: list[str], names: Any) -> list[dict[str, Any]]:
        return [{"processInstanceId": i, "name": "case_status", "value": "open"} for i in ids]

    monkeypatch.setattr(tasks, "list_tasks", answer([]))
    monkeypatch.setattr(tasks, "person", answer(SimpleNamespace(levels={"bd": 1})))
    monkeypatch.setattr(tasks, "_workflows", answer({1: doc}))
    monkeypatch.setattr(releases, "active_release", answer(live))
    monkeypatch.setattr(cases, "viewer", answer(scope.Viewer("all")))
    monkeypatch.setattr(cases, "_start_forms", answer({}))
    monkeypatch.setattr(cases, "start_fields", lambda *_: [])
    monkeypatch.setattr(cases, "history_variables", history)
    monkeypatch.setattr(cases, "_cleaning_up", answer(set()))
    monkeypatch.setattr(cases.pauses, "of_cases", answer({}))
    ctx: Any = SimpleNamespace(
        db=Db(conn), operaton=engine, client=SimpleNamespace(slug="pilot-local")
    )
    listed, _ = asyncio.run(cases.list_cases(ctx, uuid.uuid4()))
    assert len(listed) == 60
    assert len(engine.calls) == 1
    assert sum("act_ru_identitylink" in q for q in conn.reads) == 1
    assert sum("from app.users" in q for q in conn.reads) == 1
    for row in listed:
        assert row.open_tasks == 2
        assert row.holders == [
            Holder("taken", (DESIGN,), user_id=ASHA, name="Asha"),
            Holder("not_taken", (FINANCE,), group="Finance · L1"),
        ]
    sent = cases_routes.CaseRow(**cases_routes._row(listed[0])).model_dump(mode="json")["holders"]
    assert [(h["state"], h["name"], h["group"]) for h in sent] == [
        ("taken", "Asha", None),
        ("not_taken", None, "Finance · L1"),
    ]
    assert sent[1]["departments"] == [{"key": "finance", "name": "Finance"}]


# --- a case's own page (issue 463) ---------------------------------------------------------------


def page(doc: dict[str, Any], hidden: tuple[str, ...] = (), **levels: int) -> list[holders.Line]:
    """The case's lines: Asha has the drawing (Bina helps), the architect's visit is Bina's, and
    Finance's payment waits."""
    due = datetime(2026, 12, 9, tzinfo=UTC)
    found = [
        task(1, "draw", BINA, owner=ASHA, delegationState="PENDING"),
        task(2, "site_visit", BINA),
        task(3, "pay"),
    ]
    offered = {"t1": ("MX-1", ["design__L1"]), "t2": ("MX-1", []), "t3": ("MX-1", ["finance__L1"])}

    async def items(ctx: Any, raw: list[Any], flow: Any) -> list[Any]:
        return [
            (
                tasks.TaskItem(
                    id=t["id"],
                    name=t["taskDefinitionKey"].title(),
                    flow="launch",
                    case_code="MX-1",
                    stage=None,
                    created=AT,
                    assignee=t["assignee"],
                    form_key=None,
                    due=due,
                    item="Shop 4",
                ),
                None,
                None,
            )
            for t in raw
        ]

    ctx: Any = SimpleNamespace(operaton=Engine(found), db=Db(Conn([], offered)))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tasks, "_items", items)
        me = tasks.Person(uuid.UUID(int=99), levels, frozenset())
        case = holders.Viewed(uuid.UUID(int=1), doc, doc["flows"][0], hidden)
        return asyncio.run(holders.lines(ctx, "MX-1", case, me))


def test_every_open_step_reads_with_its_holder_and_deadline() -> None:
    """AC 1: a Design person sees Finance's open step too; the owner shows, not who helps."""
    draw, visit, pay = page(workflow(), design=1)
    assert (draw.name, draw.holder.name, draw.own_department) == ("Draw", "Asha", True)
    assert (visit.holder.name, visit.own_department) == ("Bina", True)
    assert pay.holder == Holder("not_taken", (FINANCE,), group="Finance · L1")
    assert pay.due is not None and not pay.due_hidden and not pay.own_department


def test_a_line_hides_what_a_hidden_field_decides() -> None:
    doc = workflow()
    pay = doc["flows"][0]["stages"][1]["tasks"][0]
    pay["sla"] = {"due": {"field": "opening"}}
    doc["flows"][0]["stages"][1]["tasks"] = [
        {"key": "each", "for_each": "shops", "steps": [pay], "order": "parallel"}
    ]
    _, visit, paid = page(doc, ("architect", "opening", "shops"), finance=1)
    assert visit.holder == Holder("hidden", (DESIGN,))
    assert (paid.due, paid.due_hidden, paid.item) == (None, True, None)
    _, _, open_ = page(doc, finance=1)
    assert open_.due is not None and open_.item == "Shop 4"


def test_whoever_may_reassign_a_step_is_told_who_has_it() -> None:
    """Issue 712: also when a field hidden from them decides it. Above its holder, by default."""
    hidden = ("architect",)
    for levels, name in (({"design": 3}, "Bina"), ({"design": 2}, None), ({"finance": 3}, None)):
        _, visit, _ = page(workflow(), hidden, **levels)
        assert visit.holder.name == name, levels


@pytest.mark.parametrize("open_too", [False, True])  # another item's, of a for-each block
@pytest.mark.parametrize(("had", "told"), [({ASHA}, True), ({ASHA, BINA}, False), (set(), True)])
def test_the_activity_of_a_done_step_follows_who_had_it(
    monkeypatch: pytest.MonkeyPatch, had: set[str], told: bool, open_too: bool
) -> None:
    """Issue 712: a level 2 isn't told of a step one of their own level had, done or open."""

    async def levels(_: Any, people: Any) -> dict[uuid.UUID, dict[str, int]]:
        return {p: {"design": 2 if str(p) == BINA else 1} for p in people}

    async def still_open(*_: Any) -> list[OpenStep]:
        return [OpenStep("MX-1", "site_visit", ASHA)] if open_too else []

    monkeypatch.setattr(holders.team, "_levels", levels)
    monkeypatch.setattr(holders, "open_steps", still_open)
    doc = workflow()
    me = tasks.Person(uuid.UUID(int=99), {"design": 2}, frozenset())
    case = holders.Viewed(uuid.UUID(int=1), doc, doc["flows"][0], {"architect"})
    ctx: Any = SimpleNamespace(db=Db(Conn([], {})))
    named = {"site_visit": had}
    found = asyncio.run(cases._looked_after(ctx, "MX-1", case, me, named))  # type: ignore[arg-type]
    assert found == ({"site_visit"} if told else set())


def test_the_api_gives_a_task_id_only_to_who_has_the_task() -> None:
    row = cases.CaseRow("MX-1", "launch", "MX-1", "open", [], {}, 3, 1, AT, 1)
    mine = cases.OpenTask("t1", "Draw", "drawing", ASHA, True)
    detail = cases.CaseDetail(row, open_tasks=[mine], open_steps=page(workflow(), design=1))
    sent = [cases_routes.OpenStepOut(**s) for s in cases_routes._steps(detail)]
    assert [(s.name, s.task) for s in sent] == [("Draw", "t1"), ("Site_Visit", None), ("Pay", None)]


def test_an_automatic_escalation_names_whom_it_went_to() -> None:
    doc = workflow()
    flow = doc["flows"][0]
    stage = flow["stages"][0]["tasks"]
    stage[0]["sla"] = {"escalate": [{"to": {"from_field": "architect"}}, {"to": "initiator"}]}
    stage[1]["sla"] = {"escalate": [{"to": "holders_manager"}]}

    def told(key: str, group: str | None = None, *hidden: str) -> str | None:
        return holders.escalated_to(doc, flow, key, group, None if group else "Ravi", hidden)

    assert told("draw", "finance__L2") == "Finance · L2"
    assert told("draw") == told("site_visit") == "Ravi"
    assert told("draw", None, "architect") is None
    # the holder is hidden, so their manager would point at them
    assert told("site_visit", None, "architect") is None
    assert told("pay") is None  # nothing says how that person was chosen


def test_a_holder_of_several_steps_is_listed_once() -> None:
    doc = workflow()
    steps = [OpenStep("MX-1", "draw", ASHA, ("design__L1",))] * 3
    assert len(holders.of_case(doc, doc["flows"][0], steps, (), NAMES)) == 1


# --- the preview --------------------------------------------------------------------------------


def test_the_preview_shows_who_holds_its_mock_cases_steps() -> None:
    who = Preview.of("bd", 2, "BD L2")
    built = preview.build("pilot-local", matrix_retail())
    data = preview_mock.dataset("pilot-local", built.workflow, who.seed, date(2026, 12, 1))
    seen = preview.View("pilot-local", built, preview.persona(built.workflow, who), data)
    rows = preview.list_cases(seen, None, None)
    assert all(bool(r.holders) == bool(r.open_tasks) for r in rows)
    states = {h.state for r in rows for h in r.holders}
    assert {"taken", "not_taken"} <= states
    assert all(h.name for r in rows for h in r.holders if h.state == "taken")
    # issue 463: a case's own page has a line for each open step, whoever may act on it
    pages = [preview.get_case(seen, r.code) for r in rows]
    assert all(len(p.open_steps) == p.row.open_tasks for p in pages)
    assert [p.row.holders for p in pages] == [r.holders for r in rows]
    assert any(len(p.open_steps) > len(p.open_tasks) for p in pages)
    ids = {s.id for p in pages for s in p.open_steps}
    assert {t.id for p in pages for t in p.open_tasks} <= ids


def test_an_approval_steps_own_deadline_is_the_one_read() -> None:
    """Issue 519: by the page, a hold, an archive and the readiness check alike."""
    doc = workflow()
    flow = doc["flows"][0]
    plan = next(t for t in flow["stages"][0]["tasks"] if t["id"] == "plan")
    chain = plan["approval"]["chain"]
    plan["approval"]["sla"] = {"due": {"field": "opens"}}
    up = {"after": "P1D", "to": "next_level", "top_level_to": "holders_manager"}
    chain[0]["sla"] = {"due": "P1D", "count": "working", "escalate": [up]}
    chain[1]["sla"] = {}  # none, whatever the approval's says
    first, second, third = approvals.step_ids(plan)[:3]
    slas = case_controls.task_slas(doc)
    assert (slas[first]["due"], slas[second], slas[third]["due"]) == (
        "P1D", {}, {"field": "opens"},
    )  # fmt: skip
    assert slas[first]["escalate"][0]["to"] == "holders_manager"  # finance L2 is its top
    assert first not in archives.dated(doc) and third in archives.dated(doc)
    assert holders.escalated_to(doc, flow, first, None, "Ravi", ()) == "Ravi"
    assert holders.escalated_to(doc, flow, second, None, "Ravi", ()) is None

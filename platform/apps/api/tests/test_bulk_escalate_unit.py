"""Issue 248 without the stack: escalate a step by hand, select cases by a filter, hold and resume
many cases in one engine batch, and broadcast a step, against a fake database and a fake engine."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import bulk, case_controls, cases, escalate, tasks
from zm_api.errors import Conflict, Forbidden, UnprocessableContent
from zm_compiler import ESCALATE_MESSAGE, ESCALATION_TASK, broadcast_message

ASHA = uuid.uuid4()
ORG = {
    "departments": [
        {"key": "legal", "name": "Legal", "levels": [{"n": 1}, {"n": 2}, {"n": 3}]},
        {"key": "bd", "name": "BD", "levels": [{"n": 1}, {"n": 2}]},
    ],
    "roles": [{"key": "cfo", "name": "CFO"}],
}
STAGES = [
    {"key": "bd", "name": "BD", "department": "bd", "tasks": [{"id": "bd_task", "name": "BD"}]},
    {
        "key": "legal",
        "name": "Legal",
        "department": "legal",
        "tasks": [{"id": "legal_l1", "name": "Legal L1 review"}],
    },
]
RECHECK = {
    "key": "fssai",
    "label": "Re-check FSSAI",
    "stages": ["legal"],
    "step": {"id": "fssai_recheck", "name": "Re-check FSSAI"},
}


def workflow(**flow: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "flows": [
            {
                "key": "launch",
                "start": {"form": "start"},
                "stages": STAGES,
                "broadcasts": [RECHECK],
                **flow,
            }
        ],
        "forms": {"start": {"sections": [{"rows": [[{"field": "city"}, {"field": "site"}]]}]}},
    }


def case(n: int) -> tasks.Case:
    return tasks.Case(
        id=uuid.uuid4(),
        code=f"MX-{n:04d}",
        flow="launch",
        release_version=1,
        process_instance_id=f"main-{n}",
        created_at=None,  # type: ignore[arg-type]
    )


class FakeDb:
    def __init__(self) -> None:
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.cases: dict[str, tasks.Case] = {}

    @asynccontextmanager
    async def connect(self) -> Any:
        db = self

        class Conn:
            async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
                sql = str(stmt)
                if sql.startswith("insert"):
                    db.writes.append((sql, params or {}))
                    return None
                raise AssertionError(sql)

        yield Conn()

    begin = connect


# --- escalate -----------------------------------------------------------------------------------


def test_next_level_is_the_level_above_the_steps_lowest_group() -> None:
    wf = workflow()
    assert escalate.next_level(wf, ["legal__L1", "legal__L2", "legal__L3"], None) == ("legal", 2)
    assert escalate.next_level(wf, ["role__cfo"], ("bd", 1)) == ("bd", 2)
    assert escalate.next_level(wf, ["legal__L3"], None) is None  # the top has no level above
    assert escalate.next_level(wf, [], None) is None


def test_a_target_resolves_to_its_level_and_those_above_or_a_roles_group() -> None:
    wf = workflow()
    target = {"department": "legal", "level": 2}
    assert escalate.resolve(wf, target, None) == (["legal__L2", "legal__L3"], "Legal L2")
    assert escalate.resolve(wf, {"role": "cfo"}, None) == (["role__cfo"], "CFO")
    assert escalate.resolve(wf, "next_level", ("legal", 3)) == (["legal__L3"], "Legal L3")
    with pytest.raises(UnprocessableContent):
        escalate.resolve(wf, "next_level", None)


class EscEngine:
    def __init__(self, *, correlates: bool = True) -> None:
        self.correlates = correlates
        self.calls: list[tuple[Any, ...]] = []

    async def identity_links(self, task_id: str) -> list[dict]:
        return [{"groupId": "legal__L1", "type": "candidate"}]

    async def correlate(self, message: str, instance: str, values: dict) -> bool:
        self.calls.append(("correlate", message, instance, values))
        return self.correlates

    async def list_tasks(self, query: dict, *, max_results: int = 200) -> list[dict]:
        self.calls.append(("list", query))
        return [{"id": "esc-task-1"}]


def esc_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    flow: dict[str, Any] | None = None,
    suspended: bool = False,
    engine: EscEngine | None = None,
    form_key: str = "legal_l1",
) -> Any:
    wf = workflow(
        **({"escalate_to": ["next_level", {"department": "legal", "level": 3}]} | (flow or {}))
    )
    c = case(1)
    view = SimpleNamespace(
        task={
            "id": "t-1",
            "taskDefinitionKey": "legal_l1",
            "processInstanceId": "stage-legal-1",
            "assignee": str(ASHA),
            "suspended": suspended,
        },
        item=SimpleNamespace(name="Legal L1 review", stage="legal"),
        case=c,
        release=SimpleNamespace(workflow=wf),
        form_key=form_key,
    )

    async def open_task(ctx: Any, uid: Any, task_id: str) -> Any:
        return view

    monkeypatch.setattr(tasks, "open_task", open_task)
    return SimpleNamespace(
        db=FakeDb(), operaton=engine or EscEngine(), client=SimpleNamespace(slug="acme")
    ), c


def test_escalating_a_legal_l1_step_to_legal_l3_opens_a_task_and_leaves_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1 (the API's half): the message goes to the step's own stage instance with
    Legal L3's group and the reason; nothing completes, claims or reassigns the step; the
    escalation is recorded for the activity, with the actor."""
    ctx, c = esc_world(monkeypatch)
    body = escalate.EscalateIn(
        target=escalate.LevelTarget(department="legal", level=3), reason=" Landlord silent "
    )
    out = asyncio.run(escalate.escalate(ctx, ASHA, "t-1", body))
    assert out.task_id == "esc-task-1" and out.target_label == "Legal L3"
    kind, message, instance, values = ctx.operaton.calls[0]
    assert (kind, message, instance) == ("correlate", ESCALATE_MESSAGE, "stage-legal-1")
    assert values["zm_esc_groups"] == "legal__L3"
    assert values["zm_esc_reason"] == "Landlord silent"
    assert values["zm_esc_name"] == "Escalation: Legal L1 review on MX-0001"
    assert values["zm_esc_id"] == str(out.id)
    listed = ctx.operaton.calls[1][1]
    assert listed["taskDefinitionKey"] == ESCALATION_TASK
    assert listed["taskVariables"][0]["value"] == str(out.id)
    assert [c[0] for c in ctx.operaton.calls] == ["correlate", "list"]  # the step is untouched
    ((sql, row),) = ctx.db.writes
    assert "app.case_escalations" in sql
    assert row["c"] == c.id and row["u"] == ASHA and row["k"] == "legal_l1"
    assert row["e"] == "esc-task-1" and row["label"] == "Legal L3" and row["s"] == "legal"


def test_next_level_from_a_legal_l1_step_is_legal_l2(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch)
    out = asyncio.run(
        escalate.escalate(ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x"))
    )
    assert out.target_label == "Legal L2"
    assert ctx.operaton.calls[0][3]["zm_esc_groups"] == "legal__L2,legal__L3"


def test_a_target_the_flow_doesnt_list_is_422_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, _ = esc_world(monkeypatch)
    body = escalate.EscalateIn(target=escalate.RoleTarget(role="cfo"), reason="x")
    with pytest.raises(UnprocessableContent) as e:
        asyncio.run(escalate.escalate(ctx, ASHA, "t-1", body))
    assert e.value.errors[0].path == "/target"
    assert ctx.operaton.calls == [] and ctx.db.writes == []


def test_a_flow_without_escalate_to_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, flow={"escalate_to": None})
    with pytest.raises(Forbidden):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )


def test_a_held_case_or_a_stage_without_the_event_is_409(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, suspended=True)
    with pytest.raises(Conflict, match="on hold"):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )
    ctx, _ = esc_world(monkeypatch, engine=EscEngine(correlates=False))
    with pytest.raises(Conflict, match="doesn't take escalations"):
        asyncio.run(
            escalate.escalate(
                ctx, ASHA, "t-1", escalate.EscalateIn(target="next_level", reason="x")
            )
        )
    assert ctx.db.writes == []


def test_an_escalation_task_cant_be_escalated_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch, form_key=ESCALATION_TASK)
    with pytest.raises(Conflict):
        asyncio.run(escalate.targets(ctx, ASHA, "t-1"))


def test_the_targets_are_labelled_with_the_next_level(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, _ = esc_world(monkeypatch)

    async def person(conn: Any, uid: Any) -> Any:
        return SimpleNamespace(levels={"legal": 1})

    monkeypatch.setattr(tasks, "person", person)
    found = asyncio.run(escalate.targets(ctx, ASHA, "t-1"))
    assert [t.label for t in found] == ["Next level up (Legal L2)", "Legal L3"]


# --- the filter ---------------------------------------------------------------------------------


def test_a_filter_names_the_flows_own_stages_and_start_fields() -> None:
    wf = workflow()
    bulk.check_filter(
        wf, bulk.CaseFilter(flow="launch", stage="legal", fields={"city": "Bengaluru"})
    )
    for f, path in (
        (bulk.CaseFilter(flow="nope"), "/filter/flow"),
        (bulk.CaseFilter(flow="launch", stage="nope"), "/filter/stage"),
        (bulk.CaseFilter(flow="launch", fields={"budget": 1}), "/filter/fields/budget"),
    ):
        with pytest.raises(UnprocessableContent) as e:
            bulk.check_filter(wf, f)
        assert e.value.errors[0].path == path


def test_select_reads_each_fields_latest_value_with_bound_parameters() -> None:
    seen: dict[str, Any] = {}

    class Conn:
        async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
            seen["sql"], seen["params"] = str(stmt), params
            return SimpleNamespace(mappings=lambda: [])

    f = bulk.CaseFilter(flow="launch", fields={"city": "Bengaluru", "site": "A'1"})
    assert asyncio.run(bulk.select(Conn(), f)) == []  # type: ignore[arg-type]
    assert "c.flow_key = :flow" in seen["sql"] and "Bengaluru" not in seen["sql"]
    assert seen["sql"].count("from app.case_values v") == 2
    assert seen["params"] == {
        "flow": "launch",
        "max": bulk.MAX_CASES,
        "f0": "city",
        "v0": "Bengaluru",
        "f1": "site",
        "v1": "A'1",
    }


# --- bulk hold and resume -----------------------------------------------------------------------


class BulkEngine:
    def __init__(self, held: set[str] = set(), stage: str = "legal") -> None:  # noqa: B006
        self.held = held
        self.stage = stage
        self.calls: list[tuple[Any, ...]] = []

    async def find_instances(self, query: dict) -> list[dict]:
        code = query["businessKey"]
        n = int(code.split("-")[1])
        suspended = code in self.held
        return [
            {
                "id": f"stage-{n}",
                "definitionKey": f"zm_acme__launch__{self.stage}",
                "suspended": suspended,
            },
            {"id": f"main-{n}", "definitionKey": "zm_acme__launch", "suspended": suspended},
        ]

    async def history_variables(self, ids: list[str], names: list[str]) -> list[dict]:
        return [{"processInstanceId": ids[0], "name": "case_status", "value": "open"}]

    async def set_variables(self, instance: str, values: dict) -> None:
        self.calls.append(("vars", instance, values))

    async def suspend_async(self, ids: list[str], suspended: bool) -> dict:
        self.calls.append(("batch", ids, suspended))
        return {"id": "batch-1"}


def bulk_world(monkeypatch: pytest.MonkeyPatch, found: list[tasks.Case], engine: BulkEngine) -> Any:
    async def selected(ctx: Any, f: Any) -> list[tasks.Case]:
        return found

    monkeypatch.setattr(bulk, "selected", selected)
    return SimpleNamespace(db=FakeDb(), operaton=engine, client=SimpleNamespace(slug="acme"))


def test_a_bulk_hold_of_five_cases_suspends_every_main_and_stage_instance_in_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 3 (the API's half): one suspended-async batch with each case's main and stage
    instances (so their tasks refuse a submit, issue 220's check), the flag on each main one, and
    each case's hold recorded with the reason."""
    five = [case(n) for n in range(1, 6)]
    ctx = bulk_world(monkeypatch, five, BulkEngine())
    body = bulk.BulkIn(
        filter=bulk.CaseFilter(flow="launch", fields={"city": "Pune"}), reason="City launch freeze"
    )
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, body, True))
    assert out.cases == [c.code for c in five] and out.batch_id == "batch-1" and not out.skipped
    batches = [c for c in ctx.operaton.calls if c[0] == "batch"]
    assert len(batches) == 1
    _, ids, suspended = batches[0]
    assert suspended is True
    assert sorted(ids) == sorted(
        [f"main-{n}" for n in range(1, 6)] + [f"stage-{n}" for n in range(1, 6)]
    )
    flags = [c for c in ctx.operaton.calls if c[0] == "vars"]
    assert flags == [("vars", f"main-{n}", {case_controls.ON_HOLD: True}) for n in range(1, 6)]
    assert len(ctx.db.writes) == 5
    for (sql, row), c in zip(ctx.db.writes, five, strict=True):
        assert "app.case_controls" in sql
        assert row == {"c": c.id, "a": "hold", "r": "City launch freeze", "u": ASHA}


def test_bulk_resume_skips_cases_not_on_hold_and_activates_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    two = [case(1), case(2)]
    ctx = bulk_world(monkeypatch, two, BulkEngine(held={"MX-0001"}))
    body = bulk.BulkIn(filter=bulk.CaseFilter(flow="launch"), reason="Freeze over")
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, body, False))
    assert out.cases == ["MX-0001"] and [s.code for s in out.skipped] == ["MX-0002"]
    assert ("batch", ["main-1", "stage-1"], False) in ctx.operaton.calls  # main first
    assert ctx.db.writes[0][1]["a"] == "resume"


def test_a_stage_filter_acts_only_on_cases_in_that_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = bulk_world(monkeypatch, [case(1)], BulkEngine(stage="bd"))
    body = bulk.BulkIn(filter=bulk.CaseFilter(flow="launch", stage="legal"), reason="x")
    out = asyncio.run(bulk.bulk_hold(ctx, ASHA, body, True))
    assert out.cases == [] and ctx.operaton.calls == [] and ctx.db.writes == []


def test_a_failed_batch_puts_the_flags_back(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = BulkEngine()

    async def refuse(ids: list[str], suspended: bool) -> dict:
        raise Conflict("engine said no")

    engine.suspend_async = refuse  # type: ignore[method-assign]
    ctx = bulk_world(monkeypatch, [case(1)], engine)
    with pytest.raises(Conflict):
        asyncio.run(
            bulk.bulk_hold(
                ctx, ASHA, bulk.BulkIn(filter=bulk.CaseFilter(flow="launch"), reason="x"), True
            )
        )
    assert engine.calls[-1] == ("vars", "main-1", {case_controls.ON_HOLD: False})
    assert ctx.db.writes == []


# --- broadcasts ---------------------------------------------------------------------------------


class CastEngine:
    def __init__(self, in_legal: set[str]) -> None:
        self.in_legal = in_legal
        self.calls: list[tuple[Any, ...]] = []

    async def correlate_all(self, message: str, business_key: str, values: dict) -> int:
        self.calls.append(("one", message, business_key))
        return 1 if business_key in self.in_legal else 0

    async def correlate_everywhere(self, message: str) -> list[str]:
        self.calls.append(("all", message))
        return ["stage-7"]

    async def process_instances(self, ids: list[str]) -> list[dict]:
        return [{"id": "stage-7", "businessKey": "MX-0007"}]


def cast_world(
    monkeypatch: pytest.MonkeyPatch, chosen: list[tasks.Case], engine: CastEngine
) -> Any:
    db = FakeDb()

    async def active(ctx: Any) -> Any:
        return SimpleNamespace(workflow=workflow())

    async def select(conn: Any, f: Any) -> list[tasks.Case]:
        return chosen

    known = {c.code: c for c in chosen} | {"MX-0007": case(7)}

    async def by_code(conn: Any, codes: Any) -> dict:
        return {k: v for k, v in known.items() if k in set(codes)}

    monkeypatch.setattr(bulk, "_active", active)
    monkeypatch.setattr(bulk, "select", select)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    return SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="acme"))


def test_a_broadcast_filtered_to_bengaluru_in_legal_reaches_exactly_those_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2 (the API's half): the filter selects Bengaluru's cases from our tables; a
    message goes to each by its code, and only the ones in Legal take it (and are recorded)."""
    bengaluru = [case(1), case(2), case(3)]
    engine = CastEngine(in_legal={"MX-0001", "MX-0003"})
    ctx = cast_world(monkeypatch, bengaluru, engine)
    f = bulk.CaseFilter(flow="launch", stage="legal", fields={"city": "Bengaluru"})
    out = asyncio.run(bulk.broadcast(ctx, ASHA, "client", "fssai", f))
    assert out.cases == ["MX-0001", "MX-0003"]
    message = broadcast_message("launch", "fssai", "legal")
    assert engine.calls == [("one", message, c.code) for c in bengaluru]
    assert [row["c"] for _, row in ctx.db.writes] == [bengaluru[0].id, bengaluru[2].id]
    assert all(
        row["u"] == ASHA and row["k"] == "client" and row["l"] == "Re-check FSSAI"
        for _, row in ctx.db.writes
    )


def test_a_broadcast_without_a_filter_is_one_message_to_every_waiting_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = CastEngine(in_legal=set())
    ctx = cast_world(monkeypatch, [], engine)
    out = asyncio.run(bulk.broadcast(ctx, None, "owner", "fssai", bulk.CaseFilter(flow="launch")))
    assert engine.calls == [("all", broadcast_message("launch", "fssai", "legal"))]
    assert out.cases == ["MX-0007"]
    ((_, row),) = ctx.db.writes
    assert row["u"] is None and row["k"] == "owner"


def test_an_unknown_broadcast_or_a_stage_it_skips_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = cast_world(monkeypatch, [], CastEngine(set()))
    from zm_api.errors import NotFound

    with pytest.raises(NotFound):
        asyncio.run(bulk.broadcast(ctx, ASHA, "client", "nope", bulk.CaseFilter(flow="launch")))
    with pytest.raises(UnprocessableContent):
        asyncio.run(
            bulk.broadcast(ctx, ASHA, "client", "fssai", bulk.CaseFilter(flow="launch", stage="bd"))
        )


def test_the_activity_shows_escalations_and_broadcasts() -> None:
    assert "escalated" in cases.EventKind.__args__ and "broadcast" in cases.EventKind.__args__
    assert cases.task_name(workflow(), ESCALATION_TASK) == "Escalation"
    assert cases.task_name(workflow(), "fssai_recheck") == "Re-check FSSAI"
    assert tasks.stage_of(workflow(), "fssai_recheck")["key"] == "legal"  # type: ignore[index]

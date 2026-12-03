"""#186 without the stack: which steps can be reassigned, and by whom."""

import asyncio
from types import SimpleNamespace

import httpx
import respx

from zm_api import reassign, tasks
from zm_api.operaton import OperatonClient

from .test_tasks_unit import matrix_retail


def test_only_a_step_assigned_from_a_field_is_reassignable_and_only_by_its_stage_l2() -> None:
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.assigned_from(flow, "design_recce") == "design_exec"
    assert reassign.assigned_from(flow, "design_recce_review") is None  # a group's step
    assert reassign.assigned_from(flow, "nowhere") is None
    assert reassign.may_reassign(doc, flow, "design_recce", {"design": 2})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"design": 1})
    assert not reassign.may_reassign(doc, flow, "design_recce", {"legal": 2})  # another stage
    assert not reassign.may_reassign(doc, flow, "design_recce_review", {"design": 2})
    assert not reassign.may_reassign(doc, None, "design_recce", {"design": 2})


def test_the_field_changes_only_for_an_l2_of_every_department_it_assigns_steps_in() -> None:
    """project_exec assigns Project's steps and Management's fc_actuals: a Management L2 moving
    fc_actuals moves that step only, never who does the Project steps."""
    doc = matrix_retail()
    flow = tasks._flow(doc, "store_launch")
    assert flow is not None
    assert reassign.field_departments(doc, flow, "project_exec") == {"project", "management"}
    assert reassign.field_departments(doc, flow, "design_exec") == {"design"}
    assert reassign.may_reassign(doc, flow, "fc_actuals", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"management": 2})
    assert not reassign.changes_the_field(doc, flow, "project_exec", {"project": 2})
    assert reassign.changes_the_field(doc, flow, "project_exec", {"project": 2, "management": 3})
    assert reassign.changes_the_field(doc, flow, "design_exec", {"design": 2})


class FakeEngine:
    """Records the undo's calls; `fail` names calls that raise."""

    def __init__(self, fail: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.calls: list[tuple] = []
        self.fail = fail

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        self.calls.append(("assignee", task_id, user_id))
        if task_id in self.fail:
            raise RuntimeError("engine down")

    async def set_variables(self, instance_id: str, values: dict) -> None:
        self.calls.append(("variables", instance_id, values))
        if instance_id in self.fail:
            raise RuntimeError("engine down")


def test_the_undo_gives_steps_back_and_each_instance_its_own_value() -> None:
    """A later call failed: every step moved goes back to its holder, and each instance gets the
    value it had (the root's null, a stage's Asha), not the case's. One undo call failing doesn't
    stop the rest."""
    engine = FakeEngine(fail={"t1"})
    done = reassign._Done(
        holder="asha",
        latest="asha",
        moved=["t1", "t2"],
        changed=[("root", None), ("design", "asha")],
    )
    asyncio.run(reassign._undo(SimpleNamespace(operaton=engine), "design_exec", done))  # type: ignore[arg-type]
    assert engine.calls == [
        ("assignee", "t1", "asha"),
        ("assignee", "t2", "asha"),
        ("variables", "root", {"design_exec": None}),
        ("variables", "design", {"design_exec": "asha"}),
    ]


@respx.mock
def test_variable_reads_one_value_and_none_when_unset() -> None:
    base = "http://operaton.test/engine-rest"
    respx.get(f"{base}/process-instance/p1/variables/design_exec").mock(
        return_value=httpx.Response(200, json={"type": "String", "value": "asha"})
    )
    respx.get(f"{base}/process-instance/p2/variables/design_exec").mock(
        return_value=httpx.Response(404, json={"type": "InvalidRequestException", "message": "x"})
    )

    async def go() -> list:
        op = OperatonClient(base, auth=("zm-service", "pw"), client="pilot-local")
        try:
            return [await op.variable(p, "design_exec") for p in ("p1", "p2")]
        finally:
            await op.aclose()

    assert asyncio.run(go()) == ["asha", None]

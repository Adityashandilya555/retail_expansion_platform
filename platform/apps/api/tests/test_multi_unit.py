"""Multi-person steps in the API (issue 218): an N-of-M step's one-decision-per-person rule, the
for-each count sent to the engine, items on tasks, and the retry of a parallel completion."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import errors, reassign, sending, tasks
from zm_api.context import Resolver
from zm_api.main import create_app
from zm_api.operaton import OperatonError
from zm_api.registry import Client

from .conftest import bearer, token
from .test_tasks_unit import FakeRegistry, _with_approval

N_OF_M = [{"approver": {"department": "bd", "level": 2}, "mode": "at_least", "of": 3, "k": 2}]


def _step(chain: list[dict[str, Any]]) -> tuple[dict[str, Any], str, str]:
    wf, tid = _with_approval(chain, allow_self=True)
    return wf, tid, f"{tid}__appr_bd_L2"


def _decisions(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, uuid.UUID]]) -> None:
    async def decisions(_ctx: Any, _case: Any) -> list[dict[str, Any]]:
        return [{"task_def_key": k, "submitted_by": by} for k, by in rows]

    monkeypatch.setattr(tasks, "decisions", decisions)


def test_each_person_decides_one_instance_of_this_round(monkeypatch: pytest.MonkeyPatch) -> None:
    wf, tid, step = _step(N_OF_M)
    me, ana = uuid.uuid4(), uuid.uuid4()
    case = SimpleNamespace(id=uuid.uuid4())
    # an earlier round (before the task was submitted again) doesn't count
    _decisions(monkeypatch, [(tid, ana), (step, me), (tid, ana), (step, me), (step, ana)])
    got = asyncio.run(tasks._deciders(None, wf, step, case))  # type: ignore[arg-type]
    assert got == {me: 1, ana: 1}
    plain, _, one = _step([{"approver": {"department": "bd", "level": 2}}])
    assert asyncio.run(tasks._deciders(None, plain, one, case)) == {}  # type: ignore[arg-type]


def _open_fakes(
    monkeypatch: pytest.MonkeyPatch, wf: dict[str, Any], step: str, me: uuid.UUID
) -> SimpleNamespace:
    task = {"id": "t2", "taskDefinitionKey": step, "processDefinitionId": "p", "assignee": None}
    case = SimpleNamespace(id=uuid.uuid4(), flow=wf["flows"][0]["key"], started_version=1)
    release = SimpleNamespace(workflow=wf, forms={f"zm:{step}": {"schema": {}, "layout": []}})

    async def _items(*_: Any) -> list[Any]:
        return [(SimpleNamespace(assignee_name=None), case, {"department": "bd"})]

    async def release_for_task(*_: Any) -> Any:
        return release

    async def person(*_: Any) -> tasks.Person:
        return tasks.Person(me, {"bd": 2})

    async def nothing(*_: Any) -> Any:
        return None

    class Engine:
        async def get_task(self, _id: str) -> dict[str, Any]:
            return task

        async def identity_links(self, _id: str) -> list[dict[str, str]]:
            return [{"groupId": "bd__L2"}]

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    async def people(*_: Any) -> dict[uuid.UUID, Any]:  # someone else has the level too
        return {who: (None, {"bd": 2}, set(), {}) for who in (me, uuid.uuid4())}

    monkeypatch.setattr(reassign, "people", people)
    monkeypatch.setattr(tasks, "_items", _items)
    monkeypatch.setattr(tasks, "person", person)
    monkeypatch.setattr(tasks, "_form_key", lambda t: f"zm:{step}")
    monkeypatch.setattr(tasks.releases, "release_for_task", release_for_task)
    monkeypatch.setattr(tasks.releases, "active_release", nothing)
    monkeypatch.setattr(tasks, "_submission", lambda *_: nothing())
    monkeypatch.setattr(tasks, "binding", lambda form, *_: form)
    monkeypatch.setattr(tasks, "visible_form", lambda form, *_: form)
    monkeypatch.setattr(tasks, "hidden_fields", lambda *_: set())
    return SimpleNamespace(operaton=Engine(), db=SimpleNamespace(connect=lambda: Conn()))


def test_the_same_user_on_a_second_instance_reads_it_and_gets_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 218: Ana approved one of the three instances; the second is read-only to her, and
    submitting it is refused."""
    wf, tid, step = _step(N_OF_M)
    me = uuid.uuid4()
    ctx = _open_fakes(monkeypatch, wf, step, me)
    _decisions(monkeypatch, [(tid, uuid.uuid4()), (step, me)])
    view = asyncio.run(tasks.open_task(ctx, me, "t2"))  # type: ignore[arg-type]
    assert view.editable is False and view.read_only_reason == tasks.ALREADY_DECIDED
    with pytest.raises(errors.Forbidden, match="already decided"):
        asyncio.run(
            tasks.submit(ctx, me, "t2", {}, outcome="approve", idempotency_key="k")  # type: ignore[arg-type]
        )
    _decisions(monkeypatch, [(tid, uuid.uuid4()), (step, uuid.uuid4())])  # someone else's
    assert asyncio.run(tasks.open_task(ctx, me, "t2")).editable is True  # type: ignore[arg-type]


def test_a_form_filling_a_for_each_field_sends_its_count_as_a_long() -> None:
    values = {
        "stores": ["s1", "s2", "s3"],
        "checks": {"a": "yes", "b": "no", "c": "yes"},
        "rows": [{"label": "x", "amount": 1}],
        "empty": None,
    }
    counts = ["stores_count", "checks_count", "rows_count", "empty_count", "other_count"]
    assert tasks.routing_values(counts, values, counts=counts) == {
        "stores_count": 3,
        "checks_count": 2,
        "rows_count": 1,
        "empty_count": 0,  # cleared: no item, not "keep the old count"
    }
    # a real field named `<x>_count`, left empty, keeps its value: it's no for-each's count
    assert tasks.routing_values(["stores_count"], values) == {}


def test_the_count_names_are_the_for_each_fields() -> None:
    wf, _, _ = _step([{"approver": {"department": "bd", "level": 2}}])
    assert tasks.count_names(wf) == set()
    stage = wf["flows"][0]["stages"][0]
    stage["tasks"] = [{"key": "each", "for_each": "stores", "steps": stage["tasks"][:1]}]
    assert tasks.count_names(wf) == {"stores_count"}
    # #214: and what a `{sum}` or `{count}` rule reads, however nested; a for-each's stays apart
    stage["tasks"].append(
        {
            "id": "t9",
            "performer": {"initiator": True},
            "skip_if": {
                "all": [
                    {"not": {"sum": "capex", "op": "gt", "value": 1}},
                    {"count": "quotes", "op": "eq", "value": 0},
                ]
            },
        }
    )
    assert tasks.count_names(wf) == {"stores_count", "capex_sum", "quotes_count"}
    assert tasks.for_each_names(wf) == {"stores_count"}


def test_a_form_filling_a_list_a_rule_sums_sends_its_total() -> None:
    names = ["capex_sum", "half_sum", "none_sum", "other_sum"]
    values = {
        "capex": [{"label": "a", "amount": 60}, {"label": "b", "amount": 40.5}],
        "half": [{"label": "a", "amount": 60}, {"label": "b"}],
        "none": [],
    }
    assert tasks.routing_values(names, values, counts=names) == {
        "capex_sum": 100.5,
        "half_sum": None,  # a row has no amount yet
        "none_sum": 0,
    }


def test_a_case_that_got_the_list_before_the_rule_gets_its_total_and_count() -> None:
    """#214: a move to a release with a new rule, or a reopen, reads the latest value."""
    filled, empty = uuid.uuid4(), uuid.uuid4()
    rows = [{"label": "a", "amount": 2}, {"label": "b", "amount": 3}]
    asked: dict[str, Any] = {}

    class Conn:
        async def execute(self, _sql: Any, params: dict[str, Any]) -> list[Any]:
            asked.update(params)
            return [SimpleNamespace(case_id=filled, field="capex", value=rows)]

    rule = {
        "any": [
            {"sum": "capex", "op": "gt", "value": 1},
            {"count": "capex", "op": "gt", "value": 1},
        ]
    }
    step = {"id": "t", "performer": {"initiator": True}, "skip_if": rule}
    wf = {"flows": [{"key": "f", "stages": [{"key": "s", "tasks": [step]}]}]}
    found = asyncio.run(tasks.case_counts(Conn(), [filled, empty], wf))  # type: ignore[arg-type]
    assert set(asked["f"]) == {"capex"}
    assert found[filled] == {"capex_sum": 5, "capex_count": 2}
    assert found[empty] == {"capex_sum": None, "capex_count": 0}


def test_a_task_inside_a_for_each_is_named_with_its_item() -> None:
    wf, tid, _ = _step([{"approver": {"department": "bd", "level": 2}}])
    stage = wf["flows"][0]["stages"][0]
    stage["tasks"] = [{"key": "each", "for_each": "stores", "steps": stage["tasks"][:1]}]
    wf["fields"]["stores"] = {
        "type": "multi_select",
        "label": "Stores",
        "options": [{"id": "s1", "label": "Pune"}, {"id": "s2", "label": "Goa"}],
    }
    assert tasks.for_each_field(wf, tid) == "stores"
    assert tasks.for_each_field(wf, f"{tid}__appr_bd_L2") == "stores"  # its approval too
    case = SimpleNamespace(id=uuid.uuid4(), release_version=7, archived_at=None)

    class Engine:
        async def task_variable(self, task_id: str, name: str) -> int:
            assert (task_id, name) == ("t1", "loopCounter")
            return 1

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, *_: Any) -> list[Any]:
            return [SimpleNamespace(case_id=case.id, field="stores", value=["s2", "s1"])]

    ctx = SimpleNamespace(operaton=Engine(), db=SimpleNamespace(connect=lambda: Conn()))
    item = tasks.TaskItem(
        "t1", "Review", "f", "C-1", None, tasks.datetime.now(tasks.UTC), None, None
    )
    out = asyncio.run(
        tasks._for_each_items(ctx, [(item, case, None)], {7: wf}, {"t1": "stores"})  # type: ignore[arg-type]
    )
    assert out[0][0].item == "Pune"  # the second picked: s1
    assert out[0][0].item_key == "s1"  # issue 474
    # issue 262: one item at a time, so the task names its place too
    out = asyncio.run(
        tasks._for_each_items(ctx, [(item, case, None)], {7: wf}, {"t1": "stores"}, {"t1"})  # type: ignore[arg-type]
    )
    assert out[0][0].item == "Item 2 of 2: Pune"
    assert out[0][0].item_key == "s1"  # its place may change on a later round


def test_an_items_key_is_never_another_items() -> None:
    """Issue 474: a row without a label is known by what it holds, not its place; two alike only
    while the list is the same."""
    # two options may share a label: picked in different rounds, they are still two
    stores = {"options": [{"id": i, "label": "Store"} for i in ("s1", "s2")]}
    assert [tasks.item_key(stores, [i], 0) for i in ("s1", "s2")] == ["s1", "s2"]
    assert tasks.item_key(stores, {"s1": "no", "s2": "yes"}, 0) == "s2"  # a checklist's
    blank = [{"amount": 1}, {"amount": 2}]
    first, second = (tasks.item_key({}, blank, n) for n in (0, 1))
    assert first != second
    assert tasks.item_key({}, blank[1:], 0) == second  # the first row was taken out
    twins = [{"label": "A", "amount": 1}, {"label": "A", "amount": 2}]
    keys = [tasks.item_key({}, twins, n) for n in (0, 1)]
    assert len({*keys, tasks.item_key({}, twins[1:], 0)}) == 3
    assert keys == [tasks.item_key({}, twins, n) for n in (0, 1)]


def test_only_a_sequential_blocks_tasks_are_labelled_with_their_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 262, through `_items`: a sequential block's task goes to `in_order`, a parallel
    block's doesn't."""
    wf, tid, _ = _step([{"approver": {"department": "bd", "level": 2}}])
    stage = wf["flows"][0]["stages"][0]
    first = stage["tasks"][0]
    second = {**first, "id": "other"}
    stage["tasks"] = [
        {"key": "a", "for_each": "stores", "steps": [first], "order": "sequential"},
        {"key": "b", "for_each": "stores", "steps": [second]},
    ]
    case = SimpleNamespace(
        id=uuid.uuid4(),
        code="C-1",
        flow=wf["flows"][0]["key"],
        release_version=7,
        archived_at=None,
    )
    seen: list[Any] = []

    async def cases_by_code(*_: Any) -> dict[str, Any]:
        return {"C-1": case}

    async def workflows(*_: Any) -> dict[int, Any]:
        return {7: wf}

    async def names(*_: Any) -> dict[str, str]:
        return {}

    async def labelled(_ctx: Any, found: Any, _wfs: Any, keys: Any, in_order: Any) -> Any:
        seen.append((dict(keys), set(in_order)))
        return found

    class Engine:
        async def process_instances(self, _ids: Any) -> list[dict[str, Any]]:
            return [{"id": "pi", "businessKey": "C-1"}]

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    monkeypatch.setattr(tasks, "_cases_by_code", cases_by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(tasks, "names_of", names)
    monkeypatch.setattr(tasks, "_for_each_items", labelled)
    ctx = SimpleNamespace(operaton=Engine(), db=SimpleNamespace(connect=lambda: Conn()))
    now = "2026-12-09T10:00:00.000+0000"
    found = [
        {"id": i, "taskDefinitionKey": k, "processInstanceId": "pi", "created": now}
        for i, k in (("t1", tid), ("t2", "other"))
    ]
    asyncio.run(tasks._items(ctx, found, None))  # type: ignore[arg-type]
    assert seen == [({"t1": "stores", "t2": "stores"}, {"t1"})]


def test_a_parallel_completion_is_tried_again_after_an_optimistic_lock() -> None:
    calls: list[tuple[str, Any]] = []
    sub = SimpleNamespace(id="s", operaton_task_id="t")

    class Engine:
        async def complete(self, task_id: str, values: Any) -> None:
            calls.append((task_id, values))
            if len(calls) == 1:
                lost = OperatonError("complete", 500, "RestException")
                lost.upstream_code = 1  # what the engine sends for a lost lock
                raise lost

    asyncio.run(tasks._complete(SimpleNamespace(operaton=Engine()), sub, {"a": 1}))  # type: ignore[arg-type]
    assert calls == [("t", {"a": 1, "zm:submission": "s"})] * 2

    class Refusing:
        async def complete(self, task_id: str, _values: Any) -> None:
            raise OperatonError("complete", 400, "ProcessEngineException")

    with pytest.raises(OperatonError):
        asyncio.run(tasks._complete(SimpleNamespace(operaton=Refusing()), sub, {}))  # type: ignore[arg-type]


def test_a_failing_item_lookup_leaves_the_task_unlabelled() -> None:
    """Issue 218 review: one engine error must not fail the whole inbox."""
    wf, tid, _ = _step([{"approver": {"department": "bd", "level": 2}}])
    wf["fields"]["stores"] = {"type": "multi_select", "label": "Stores", "options": []}

    class Engine:
        async def task_variable(self, _task_id: str, _name: str) -> Any:
            raise OperatonError("task_variable", 502, None)

    item = SimpleNamespace(id="t1")
    case = SimpleNamespace(id=uuid.uuid4(), release_version=7)

    class Conn:
        async def execute(self, *_a: Any, **_k: Any) -> list[Any]:
            return []

    class Db:
        def connect(self) -> Any:
            class Ctx:
                async def __aenter__(self) -> Conn:
                    return Conn()

                async def __aexit__(self, *_a: Any) -> None:
                    return None

            return Ctx()

    ctx = SimpleNamespace(operaton=Engine(), db=Db())
    out = asyncio.run(
        tasks._for_each_items(ctx, [(item, case, None)], {7: wf}, {"t1": "stores"})  # type: ignore[arg-type]
    )
    assert out == [(item, case, None)]


def _round(tid: str, step: str, *outcomes: str) -> list[dict[str, Any]]:
    """The task submitted, then one decision of `step` per outcome, oldest first."""
    rows = [{"id": "s0", "task_def_key": tid, "outcome": None}]
    return rows + [
        {
            "id": f"s{i}",
            "task_def_key": step,
            "outcome": o,
            "submitted_by": uuid.uuid4(),
            "name": f"P{i}",
            "created_at": None,
        }
        for i, o in enumerate(outcomes, 1)
    ]


def test_only_the_kth_approval_ends_an_n_of_m_step_and_sets_approved() -> None:
    """Review of issue 218: 2 of 3 is approved at the second approval, not the first."""
    from zm_api import approvals, notifications

    wf, tid, step = _step(N_OF_M)
    s = approvals.step_of(wf, step)
    assert s is not None
    seen = _round(tid, step, "approve", "approve", "approve")
    assert [approvals.ends_step(s, step, seen, f"s{i}") for i in (1, 2, 3)] == [
        False,
        True,
        False,
    ]
    flow = wf["flows"][0]["key"]
    assert notifications.effects(wf, flow, step, "approve", ends=False).kinds == []
    assert notifications.effects(wf, flow, step, "approve").kinds == ["approved"]
    assert notifications.effects(wf, flow, step, "reject").kinds == ["rejected"]


def test_an_n_of_m_step_shows_pending_until_its_kth_approval() -> None:
    """Review of issue 218: one approval of 2-of-3 isn't the step approved."""
    from zm_api import approvals

    wf, tid, step = _step(N_OF_M)
    s = approvals.step_of(wf, step)
    assert s is not None
    [one] = approvals.chain(s, _round(tid, step, "approve"))
    assert one.status == "pending" and one.by is None
    seen = _round(tid, step, "approve", "approve")
    [two] = approvals.chain(s, seen)
    assert two.status == "approved" and two.by == seen[2]["submitted_by"]
    [no] = approvals.chain(s, _round(tid, step, "approve", "reject"))
    assert no.status == "rejected"


def test_one_items_approval_inside_a_for_each_doesnt_approve_the_case() -> None:
    from zm_api import notifications

    wf, tid, step = _step([{"approver": {"department": "bd", "level": 2}}])
    stage = wf["flows"][0]["stages"][0]
    stage["tasks"] = [{"key": "each", "for_each": "stores", "steps": stage["tasks"][:1]}]
    flow = wf["flows"][0]["key"]
    assert notifications.effects(wf, flow, step, "approve").kinds == []
    assert notifications.effects(wf, flow, step, "reject").kinds == ["rejected"]


def test_a_pending_approval_doesnt_count_toward_the_kth() -> None:
    """Review of issue 218: an approval the engine hasn't taken (and may refuse) doesn't make the
    next one the k-th; the step ends with the second approval the engine took."""
    from zm_api import approvals

    wf, tid, step = _step(N_OF_M)
    s = approvals.step_of(wf, step)
    assert s is not None
    seen = _round(tid, step, "approve", "approve", "approve")
    seen[1]["status"] = "pending"
    assert [approvals.ends_step(s, step, seen, f"s{i}") for i in (1, 2, 3)] == [
        False,
        False,
        True,
    ]


def _quote_per_store() -> tuple[dict[str, Any], str, str]:
    """bd_review_draft inside a for-each over stores, filling `amount` on its form, approved by
    BD L2."""
    wf, tid, step = _step([{"approver": {"department": "bd", "level": 2}}])
    stage = wf["flows"][0]["stages"][0]
    stage["tasks"] = [{"key": "each", "for_each": "stores", "steps": stage["tasks"][:1]}]
    stage["tasks"][0]["steps"][0]["form"] = "quote"
    wf["fields"]["amount"] = {"type": "number", "label": "Amount"}
    wf["forms"]["quote"] = {
        "sections": [{"key": "q", "title": "Q", "rows": [[{"field": "amount"}]]}]
    }
    return wf, tid, step


def test_the_fields_a_for_each_fills_are_its_tasks_and_approvals() -> None:
    wf, tid, step = _quote_per_store()
    assert tasks.each_filled(wf, tid) == {"amount"}
    assert tasks.each_filled(wf, step) == {"amount"}
    plain, other, _ = _step([{"approver": {"department": "bd", "level": 2}}])
    assert tasks.each_filled(plain, other) == set()


def test_a_for_each_approval_never_shows_another_items_answer(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of issue 218: the panel reads the case's latest value, which may be another item's;
    a release compiled before the compiler left the block's fields off still lists them."""
    wf, _, step = _quote_per_store()
    asked: list[list[str]] = []

    async def newest(ctx: Any, case_id: Any, fields: list[str], defs: Any) -> tuple[dict, dict]:
        asked.append(fields)
        row = SimpleNamespace(id=1, value=1, at=when, by_name=None)
        return dict.fromkeys(fields, row), dict.fromkeys(fields, 1)

    async def no_delegation(*_: Any) -> None:
        return None

    when = tasks.datetime.now(tasks.UTC)
    item = tasks.TaskItem("t1", "Approve", "f", "C-1", None, when, None, f"zm:{step}")
    case = tasks.Case(uuid.uuid4(), "C-1", wf["flows"][0]["key"], 1, "p1", when)
    form = {"schema": {"properties": {}, "x-zm-show": ["site_name", "amount"]}, "layout": []}
    view = tasks.TaskView(
        item=item,
        task={"id": "t1", "taskDefinitionKey": step},
        case=case,
        release=SimpleNamespace(workflow=wf),  # type: ignore[arg-type]
        me=tasks.Person(uuid.uuid4(), {"bd": 2}),
        editable=True,
        form_key=step,
        form=form,
    )

    async def open_task(*_: Any) -> tasks.TaskView:
        return view

    from zm_api import delegation, returned, step_drafts

    async def first_round(*_: Any) -> returned.Returned:
        return returned.Returned()

    monkeypatch.setattr(tasks, "newest_named", newest)
    monkeypatch.setattr(tasks, "open_task", open_task)
    monkeypatch.setattr(delegation, "for_task", no_delegation)
    monkeypatch.setattr(step_drafts, "for_view", no_delegation)  # issue 478: nothing saved
    monkeypatch.setattr(returned, "for_view", first_round)  # issue 474: nothing earlier
    monkeypatch.setattr(tasks, "unsaved", _nothing_unsaved)  # issue 446
    monkeypatch.setattr(sending, "marked", _none_marked)  # issue 747
    with TestClient(create_app(Resolver(FakeRegistry(rows)))) as http:
        detail = http.get("/app/tasks/t1", headers=bearer(token())).json()
    assert asked == [["site_name"]]
    assert detail["show"] == {"site_name": 1}
    assert detail["watched"].keys() == {"site_name"}
    assert tasks.on_page(view).judged == ["site_name"]  # nor does it stop the decision


async def _none_marked(ctx: Any, uid: Any, items: Any) -> Any:
    return items


async def _nothing_unsaved(*_: Any) -> bool:
    return False

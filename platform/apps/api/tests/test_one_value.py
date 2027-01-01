"""The engine's copies of a value follow the case's (`zm_api.one_value`), on a made-up engine. The
real one: test_one_value_integration.py."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import one_value
from zm_api.operaton import OperatonError

ROOT, SUB, DESIGN, COSTING = "root", "sub", "design", "costing"


class Engine:
    """`has`: each running instance's variables. `parents`: the one above each. `wrote`: every
    write, in order. `locks`: how many writes lose an optimistic lock first."""

    def __init__(self, *instances: str, locks: int = 0) -> None:
        self.has: dict[str, dict[str, Any]] = {i: {"area": 1} for i in instances}
        self.parents = {SUB: ROOT, DESIGN: ROOT, COSTING: SUB}
        self.wrote: list[tuple[str, dict[str, Any]]] = []
        self.locks = locks
        self.ends: dict[str, str] = {}
        """instance → the one that ends when this one is told."""

    async def values(self, instance: str) -> dict[str, Any]:
        if instance not in self.has:
            raise OperatonError("values", 404, "NotFound")
        return dict(self.has[instance])

    async def set_variables(self, instance: str, values: dict[str, Any]) -> None:
        if self.locks:
            self.locks -= 1
            raise OperatonError("set", 500, "OptimisticLockingException")
        self.has[instance] |= values
        self.wrote.append((instance, values))
        self.has.pop(self.ends.get(instance, ""), None)

    async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        if (below := query.get("subProcessInstance")) is not None:
            return [{"id": self.parents[below]}]
        return [{"id": i} for i in self.has]


def tell(engine: Engine, own: str | None, **more: Any) -> one_value.Told:
    told = one_value.Told()
    asyncio.run(one_value.tell_case(engine, ROOT, own, {"area": 5}, told, **more))  # type: ignore[arg-type]
    return told


def test_only_what_two_steps_send_is_shared() -> None:
    routing = {
        "start:launch": ["city", "area"],
        "measure": ["area", "shots"],
        "photo": ["shots", "photo_outcome"],
        "event:signed": ["area"],
        "report": ["city"],
    }
    assert one_value.shared(routing, {"flows": []}) == {"area", "shots"}


def test_what_a_stages_watch_reads_is_shared_though_one_step_sends_it() -> None:
    """Issue 753: a list's total or count by the name the engine has it under, and a sub-flow's
    stage too. A flow's own watch is in each stage that fills its field, so it adds nothing; nor
    does a watched field no step sends."""

    def stage(**when: Any) -> dict[str, Any]:
        rule = {"op": "gt", "value": 1, **when}
        return {"key": "s", "watch": [{"key": "w", "when": rule, "then": {"end_stage": True}}]}

    workflow = {
        "flows": [
            {
                "key": "f",
                "stages": [
                    stage(field="verdict"),
                    stage(sum="costs"),
                    {"key": "plain"},
                    {"use": "x"},
                ],
                "watch": [{"key": "a", "when": {"field": "city", "op": "is_set"}, "then": {}}],
            }
        ],
        "subflows": {"x": {"name": "X", "stages": [stage(count="photos"), stage(field="unsent")]}},
    }
    routing = {
        "start:f": ["city", "unsent"],
        "check": ["verdict", "city", "rent"],
        "cost": ["costs_sum", "costs_count"],
        "shoot": ["photos_count"],
    }
    assert one_value.shared(routing, workflow) == {"verdict", "costs_sum", "photos_count"}


def test_the_cases_process_is_told_before_a_step_and_put_back() -> None:
    engine = Engine(ROOT, DESIGN)
    told = tell(engine, DESIGN)
    # not the stage: its watch waits until the step is complete
    assert engine.has == {ROOT: {"area": 5}, DESIGN: {"area": 1}}
    asyncio.run(one_value.put_back(engine, told))  # type: ignore[arg-type]
    assert engine.has[ROOT] == {"area": 1}


def test_a_side_steps_own_process_is_the_cases() -> None:
    engine = Engine(ROOT, DESIGN)
    assert tell(engine, ROOT).before == [] and engine.wrote == []


def test_a_sub_flow_between_them_is_told_too() -> None:
    engine = Engine(ROOT, SUB, COSTING)
    tell(engine, COSTING, nested=True)
    assert [i for i, _ in engine.wrote] == [ROOT, SUB]


def test_the_others_get_only_what_they_dont_have() -> None:
    """Set again, a value would open a watch's step twice."""
    engine = Engine(ROOT, DESIGN, COSTING)
    engine.has[ROOT] = {"area": 5}
    asyncio.run(one_value.tell_others(engine, "MX-1", {"area": 5}))  # type: ignore[arg-type]
    assert engine.wrote == [(DESIGN, {"area": 5}), (COSTING, {"area": 5})]


def test_an_instance_that_ends_meanwhile_is_skipped() -> None:
    engine = Engine(ROOT, DESIGN, COSTING)
    engine.ends = {DESIGN: COSTING}
    asyncio.run(one_value.tell_others(engine, "MX-1", {"area": 5}))  # type: ignore[arg-type]
    assert [i for i, _ in engine.wrote] == [ROOT, DESIGN]


def test_a_stage_an_older_release_can_not_end_on_a_write_goes_on() -> None:
    """Issue 753: Operaton fails when a stop rule compiled without a job ends the process it is
    writing to. The submission is saved all the same, and the other stages are told."""

    class Old(Engine):
        async def set_variables(self, instance: str, values: dict[str, Any]) -> None:
            if instance == DESIGN and values.get("verdict") == "negative":
                raise OperatonError("set", 500, "NullPointerException")
            await super().set_variables(instance, values)

    engine = Old(ROOT, DESIGN, COSTING)
    both = {"area": 5, "verdict": "negative", "shots": 2}
    asyncio.run(one_value.tell_others(engine, "MX-1", both))  # type: ignore[arg-type]
    assert engine.has[ROOT] == engine.has[COSTING] == both
    # the engine takes the whole write back: the stage still gets the values its rule doesn't read
    assert engine.has[DESIGN] == {"area": 5, "shots": 2}


def test_a_lost_lock_is_tried_again_but_not_for_ever() -> None:
    engine = Engine(ROOT, DESIGN, locks=2)
    tell(engine, DESIGN)
    assert engine.has[ROOT] == {"area": 5}
    engine = Engine(ROOT, DESIGN, locks=9)
    with pytest.raises(OperatonError):
        tell(engine, DESIGN)


@pytest.mark.parametrize(
    ("answer", "case", "stage"),
    [
        ("took", 5, 5),
        ("nothing waited", 1, 1),
        ("refused", 1, 1),
        ("no answer", 5, 1),  # it may have it: the next try says so
    ],
)
def test_around_a_step_no_person_submits(
    monkeypatch: pytest.MonkeyPatch, answer: str, case: int, stage: int
) -> None:
    async def shared_of(ctx: Any, version: int, values: Any) -> tuple[dict[str, Any], bool]:
        return dict(values), False

    async def current(ctx: Any, case_id: Any, version: int, names: Any) -> dict[str, Any]:
        return {"area": 5}  # saved after the 3 of the step's first try

    monkeypatch.setattr(one_value, "shared_of", shared_of)
    monkeypatch.setattr(one_value, "current", current)
    engine = Engine(ROOT, DESIGN)
    ctx: Any = SimpleNamespace(operaton=engine, client=SimpleNamespace(slug="acme"))
    of: Any = SimpleNamespace(
        id=uuid.uuid4(), code="MX-1", release_version=1, process_instance_id=ROOT
    )

    async def run() -> None:
        async with one_value.everywhere(ctx, of, [DESIGN], {"area": 3}) as told:
            assert told.values == {"area": 5}
            assert engine.has[ROOT] == {"area": 5}
            told.taken = answer != "nothing waited"
            if answer == "refused":
                raise OperatonError("complete", 500, "RestException")
            if answer == "no answer":
                raise OperatonError("complete", None, None)

    if answer in ("refused", "no answer"):
        with pytest.raises(OperatonError):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert (engine.has[ROOT]["area"], engine.has[DESIGN]["area"]) == (case, stage)

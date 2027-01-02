"""Steps with a trigger of their own (issue 548) as the API sees them, on the local pilot engine:
`pytest -m integration` after scripts/dev-up.sh. A move to a release that changed what a waiting
step waits for, a stage skipped by a repair, a held case, Start anyway, a reject."""

import asyncio
import copy
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from zm_api import attention, cases, notifications, repair, sandbox, step_gates, tasks
from zm_api.errors import Conflict
from zm_api.operaton import OperatonClient

pytestmark = pytest.mark.integration

# the helpers that deploy two releases and move a case between them
_FILE = Path(__file__).with_name("test_milestone_moves_integration.py")
_spec = spec_from_file_location("moves", _FILE)
assert _spec and _spec.loader
_moves = module_from_spec(_spec)
_spec.loader.exec_module(_moves)
AUTH, REST, complete, draft, eventually, move, open_gates, open_keys, releases = (
    _moves.AUTH, _moves.REST, _moves.complete, _moves.draft, _moves.eventually, _moves.move,
    _moves.open_gates, _moves.open_keys, _moves.releases,
)  # fmt: skip

ME = {"initiator": True}
A1, A2 = {"stage": "a", "step": "a1"}, {"stage": "a", "step": "a2"}
B1 = {"stage": "b", "step": "b1"}


def step(key: str, **more: Any) -> dict[str, Any]:
    return {"id": key, "name": key.upper(), "performer": ME, **more}


def doc(**b2: Any) -> dict[str, Any]:
    """A: a1 and a2 at once. B beside it: b1 at once, and b2 in a lane of its own, with `b2`."""
    out = draft(False)

    def stage(key: str, *steps: dict[str, Any]) -> dict[str, Any]:
        lanes = {"key": f"{key}_lanes", "lanes": [[s] for s in steps]}
        return {"key": key, "name": key.upper(), "department": "bd", "tasks": [lanes]}

    # a button on each, so a step can be done without the outcome a trigger names
    choice = {"outcomes": [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]}
    out["flows"][0]["stages"] = [
        stage("a", step("a1", **choice), step("a2", **choice)),
        stage("b", step("b1", **choice), step("b2", **b2)),
    ]
    return copy.deepcopy(out)


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


@pytest.fixture
def world(rest: httpx.Client) -> Iterator[Callable[..., SimpleNamespace]]:
    """Two releases with these settings of b2, and a case of the first; gone afterwards."""
    made: list[Any] = []

    def make(
        v1: dict[str, Any],
        v2: dict[str, Any] | None = None,
        change: Callable[[dict[str, Any]], None] | None = None,
    ) -> SimpleNamespace:
        drafts = doc(**v1), doc(**(v2 or v1))
        for d in drafts if change else ():
            change(d)
        found = releases(rest, *drafts)
        made.append(found)
        w = next(found)
        params = {"deploymentId": w.old.deployment_id, "key": w.old.process_keys["store_launch"]}
        [definition] = rest.get("/process-definition", params=params).json()
        w.key = f"T-{uuid4().hex[:6]}"
        who = {"initiator": "asha", "initiator_groups": ",bd__L1,", "site_name": ""}
        body = {k: {"value": v, "type": "String"} for k, v in who.items()}
        started = rest.post(
            f"/process-definition/{definition['id']}/start",
            json={"businessKey": w.key, "variables": body},
        )
        assert started.status_code == 200, started.text
        w.main, w.main_key = started.json()["id"], w.old.process_keys["store_launch"]
        eventually(lambda: open_keys(rest, w.key), lambda k: {"a1", "a2", "b1"} <= set(k))
        if "after" in v1:
            gate = {"activityIdIn": ["b2__after"], "businessKey": w.key}
            eventually(lambda: rest.post("/process-instance", json=gate).json())
            assert open_keys(rest, w.key) == ["a1", "a2", "b1"]
        return w

    yield make
    for found in made:
        next(found, None)


def ask[T](do: Callable[[OperatonClient], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = OperatonClient(REST, auth=AUTH, client="test", timeout=30)
        try:
            return await do(engine)
        finally:
            await engine.aclose()

    return asyncio.run(run())


def opens(w: SimpleNamespace, *want: str) -> None:
    found = eventually(lambda: open_keys(w.rest, w.key), lambda k: k == sorted(want))
    assert found == sorted(want)


@pytest.mark.parametrize("before", [True, False])
def test_a_waiting_step_follows_what_the_new_release_says(world: Any, before: bool) -> None:
    """b2 waits for a2 on v1 and for a1 on v2, which v1 never marked. a1 done before the move opens
    it as the case moves; done after it, then."""
    w = world({"after": [A2], "if_not_met": "skip"}, {"after": [A1], "if_not_met": "skip"})
    if before:
        complete(w.rest, w.key, "a1", a1_outcome="yes")
    move(w, w.key)
    assert open_gates(w, w.key, w.main) == []
    if not before:
        opens(w, "a1", "a2", "b1")
        complete(w.rest, w.key, "a1", a1_outcome="yes")
    opens(w, "a2", "b1", "b2")


@pytest.mark.parametrize(("said", "then"), [("yes", ["a1", "a2", "b2"]), ("no", ["a1", "a2"])])
def test_a_step_moved_to_wait_for_a_lane_that_ended_is_told(
    world: Any, said: str, then: list[str]
) -> None:
    """On v2 b2 waits for b1's "yes", beside it: b1 was done before the move, either way."""
    v2 = {"after": [B1 | {"outcome": "yes"}], "if_not_met": "skip"}
    w = world({"after": [A2], "if_not_met": "skip"}, v2)
    complete(w.rest, w.key, "b1", b1_outcome=said)
    move(w, w.key)
    open_gates(w, w.key, w.main)
    opens(w, *then)


def test_a_repair_that_skips_a_stage_wakes_the_steps_waiting_for_it(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world({"after": ["a"], "if_not_met": "start"})
    call = w.rest.get(f"/process-instance/{w.main}/activity-instances").json()
    [a] = [x["id"] for x in call["childActivityInstances"] if x["activityId"] == "call_a"]
    mark = {"m_a": {"value": "skipped", "type": "String"}}
    done = w.rest.post(
        f"/process-instance/{w.main}/modification",
        json={"instructions": [
            {"type": "startAfterActivity", "activityId": "call_a", "variables": mark},
            {"type": "cancel", "activityInstanceId": a},
        ]},
    )  # fmt: skip
    assert done.status_code == 204, done.text
    opens(w, "b1")  # the engine doesn't tell the other process
    monkeypatch.setattr(repair, "process_key", lambda slug, flow: w.main_key)
    case = SimpleNamespace(release_version=1, flow="store_launch", code=w.key)
    ask(lambda e: repair._wake(context(e, w, monkeypatch), case, w.main, w.old.workflow))  # type: ignore[arg-type]
    opens(w, "b1", "b2")


def test_a_held_case_goes_on_waiting_once_it_is_resumed(world: Any) -> None:
    w = world({"after": [A1], "if_not_met": "skip"})
    ids = [i["id"] for i in w.rest.post("/process-instance", json={"businessKey": w.key}).json()]
    for held in (True, False):
        for i in ids:
            w.rest.put(f"/process-instance/{i}/suspended", json={"suspended": held})
    complete(w.rest, w.key, "a1", a1_outcome="yes")
    opens(w, "a2", "b1", "b2")


def context(engine: OperatonClient, w: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    @asynccontextmanager
    async def connect() -> Any:
        async def execute(*_: Any) -> Any:
            return SimpleNamespace(scalars=lambda: [1])

        yield SimpleNamespace(execute=execute)

    async def by_code(conn: Any, codes: Any) -> dict[str, Any]:
        case = SimpleNamespace(
            code=w.key,
            flow="store_launch",
            release_version=1,
            process_instance_id=w.main,
            archived_at=None,
        )
        return {w.key: case} if w.key in codes else {}

    async def workflows(conn: Any, versions: Any) -> dict[int, Any]:
        return {1: w.old.workflow}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(attention, "process_key", lambda slug, flow: w.main_key)
    return SimpleNamespace(
        db=SimpleNamespace(connect=connect), operaton=engine, client=SimpleNamespace(slug="t")
    )


@pytest.mark.parametrize("ref", [A1, B1], ids=["another stage's step", "a step beside it"])
def test_a_step_nothing_can_start_any_more_is_listed_and_started_by_hand(
    world: Any, monkeypatch: pytest.MonkeyPatch, ref: dict[str, str]
) -> None:
    w = world({"after": [ref | {"outcome": "yes"}], "if_not_met": "wait"})

    def items() -> list[attention.AttentionItem]:
        return ask(lambda e: attention.waiting_step_items(context(e, w, monkeypatch)))

    assert items() == []  # it can still happen
    name = ref["step"]
    complete(w.rest, w.key, name, **{f"{name}_outcome": "no"})
    if ref is A1:  # a step of another stage fails once its stage is over
        complete(w.rest, w.key, "a2", a2_outcome="yes")
    [item] = eventually(items)
    assert (item.kind, item.stage, item.step, item.start) == ("waiting", "B", "B2", "b2")
    where = "A" if ref is A1 else "B"
    want = f"It waits for {name.upper()} in {where} (Yes), which can't happen any more"
    assert item.message == want

    async def start(engine: OperatonClient, what: str) -> None:
        ctx = context(engine, w, monkeypatch)
        await attention.start_waiting(ctx, item.id, what, "an admin")

    with pytest.raises(Conflict):
        ask(lambda e: start(e, "b1"))
    ask(lambda e: start(e, "b2"))
    assert "b2" in eventually(lambda: open_keys(w.rest, w.key), lambda k: "b2" in k)
    assert items() == []


def test_a_case_its_steps_trigger_rejected_says_why(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    how = {"reason": "No title"}
    w = world({"after": [B1 | {"outcome": "yes"}], "if_not_met": how})

    async def told(engine: OperatonClient) -> list[tuple[Any, ...]]:
        found = await cases.step_rejection(
            context(engine, w, monkeypatch),
            w.old.workflow,
            w.old.workflow["flows"][0],
            {"case_status": "rejected:b"},
            await engine.history_activities(w.main),
        )
        return [(e.kind, e.stage, e.task, e.task_name, e.by, e.reason) for e in found]

    assert ask(told) == []
    complete(w.rest, w.key, "b1", b1_outcome="no")
    opens(w)
    assert ask(told) == [("rejected", "b", "b2", "B2", None, "No title")]


@pytest.mark.parametrize("to", ["@reject", "@close"])
def test_a_route_that_ends_the_case_is_found_and_says_why(
    world: Any, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    """Issue 495: b1's Yes is followed by a rule that ends the case; nobody gave a reason."""
    w = world({}, change=lambda d: d["flows"][0]["stages"][1]["tasks"][0]["lanes"][0][0].update(
        route=[{"when": {"initiator_at_least": {"department": "bd", "level": 1}}, "to": to,
                "label": "Too low", "outcome": "yes"}]))  # fmt: skip
    find = {"businessKey": w.key, "processDefinitionKey": f"{w.main_key}__b"}
    [stage] = w.rest.post("/process-instance", json=find).json()

    async def told(engine: OperatonClient) -> tuple[Any, ...]:
        ctx, workflow = context(engine, w, monkeypatch), w.old.workflow
        route = await notifications.route_that_ended(
            ctx, workflow, "store_launch", "b1", instance=stage["id"]
        )
        ended = {"case_status": "rejected:b"}
        acts = await engine.history_activities(w.main)
        found = await cases.step_rejection(ctx, workflow, workflow["flows"][0], ended, acts)
        return route and route["label"], [(e.kind, e.stage, e.task, e.by, e.reason) for e in found]

    assert ask(told) == (None, [])
    complete(w.rest, w.key, "b1", b1_outcome="yes")
    opens(w)
    why = [("rejected", "b", "b1", None, "Too low")] if to == "@reject" else []
    assert ask(told) == ("Too low", why)


@pytest.mark.parametrize("ref", [A1, B1], ids=["another stage's step", "a step beside it"])
def test_a_stage_may_end_as_its_last_waiting_step_is_skipped(
    world: Any, ref: dict[str, str]
) -> None:
    """The write that tells the step ends its process: nothing else may be written with it."""
    w = world({"after": [ref | {"outcome": "yes"}], "if_not_met": "skip"})
    complete(w.rest, w.key, "b1", b1_outcome="no")
    if ref is A1:
        opens(w, "a1", "a2")
        complete(w.rest, w.key, "a1", a1_outcome="no")
        complete(w.rest, w.key, "a2", a2_outcome="yes")
        opens(w)
    else:
        opens(w, "a1", "a2")
    stage = {"processDefinitionKey": f"{w.main_key}__b", "businessKey": w.key}
    assert (
        eventually(lambda: w.rest.post("/process-instance", json=stage).json(), lambda i: not i)
        == []
    )


def test_the_sandbox_sees_both_ways_a_steps_trigger_ends(world: Any) -> None:
    """Issue 490's paths: the other stage as the step started, or that it couldn't."""
    seen = {}
    for said in ("yes", "no"):
        w = world({"after": [A1 | {"outcome": "yes"}], "if_not_met": "skip"})

        async def run(engine: OperatonClient, w: Any = w, said: str = said) -> list[str]:
            release: Any = None
            case = sandbox._Case(engine, w.old.workflow, release, w.key, w.main, "store_launch")
            await case.watch_triggers()
            assert case.triggers == []
            await asyncio.to_thread(complete, w.rest, w.key, "a1", a1_outcome=said)
            if said == "no":
                await asyncio.to_thread(complete, w.rest, w.key, "a2", a2_outcome="yes")
            for _ in range(50):
                await case.watch_triggers()
                if case.triggers:
                    break
                await asyncio.sleep(0.2)
            return case.triggers

        seen[said] = ask(run)
    assert seen == {"yes": ["b/b2:a:a1:yes:open"], "no": ["b/b2:a:a1:yes:not_met"]}


def test_only_a_flow_with_waiting_steps_is_woken() -> None:
    assert step_gates.waiting(doc(), "store_launch") == {}
    assert list(step_gates.waiting(doc(after=[A1]), "store_launch")) == ["b"]


def reader(engine: OperatonClient, w: SimpleNamespace) -> Any:
    slug = w.main_key.removeprefix("zm_").split("__")[0]
    return SimpleNamespace(operaton=engine, client=SimpleNamespace(slug=slug))


def test_the_case_says_what_a_step_still_waits_for(world: Any) -> None:
    """Issue 549: b2 of the open stage B waits for a1 and for b1 beside it. What is done goes from
    the list, what can't be any more says so, and an open step isn't in it."""
    w = world({"after": [{**A1, "outcome": "yes"}, B1], "if_not_met": "wait"})
    [flow] = w.old.workflow["flows"]

    def left() -> list[tuple[str, str, bool, list[tuple[str, str | None]]]]:
        found = ask(
            lambda engine: step_gates.still_waiting(
                reader(engine, w), w.old.workflow, flow, w.main, {"bd": 1}
            )
        )
        return [
            (s.name, s.stage, s.own_department, [(t.waits_for, t.state) for t in s.triggers])
            for s in found
        ]

    assert left() == [("B2", "b", True, [("A1 in A", "open"), ("B1 in B", "open")])]
    complete(w.rest, w.key, "b1", b1_outcome="yes")
    eventually(left, lambda x: x and len(x[0][3]) == 1)
    assert left() == [("B2", "b", True, [("A1 in A", "open")])]
    complete(w.rest, w.key, "a1", a1_outcome="no")
    complete(w.rest, w.key, "a2", a2_outcome="yes")
    eventually(left, lambda x: x and x[0][3][0][1] == "failed")
    assert left() == [("B2", "b", True, [("A1 in A", "failed")])]


def test_a_step_that_opened_waits_for_nothing(world: Any) -> None:
    w = world({"after": [A1], "if_not_met": "skip"})
    [flow] = w.old.workflow["flows"]
    complete(w.rest, w.key, "a1", a1_outcome="yes")
    opens(w, "a2", "b1", "b2")
    asked = step_gates.still_waiting
    assert ask(lambda e: asked(reader(e, w), w.old.workflow, flow, w.main, {})) == []

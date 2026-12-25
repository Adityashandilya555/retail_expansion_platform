"""A step that doesn't hold its stage (issue 507), on the local pilot engine: `pytest -m
integration` after scripts/dev-up.sh. One case per way its stage, or the case, can end."""

import copy
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import case_controls, endings, repair, tasks
from zm_api.errors import Conflict
from zm_compiler import withdraw_message

from . import test_milestone_moves_integration as _moves
from . import test_rework_integration as _rework
from .test_milestone_moves_integration import (
    AUTH,
    REST,
    complete,
    draft,
    eventually,
    open_keys,
    releases,
)

pytestmark = pytest.mark.integration

ME = {"initiator": True}


def doc(at_stage_end: str = "stay_open", **photo: Any) -> dict[str, Any]:
    """Survey: measure, then a photo that holds nothing, then report. Build after it: one step."""
    out = draft(False)

    def step(key: str, **more: Any) -> dict[str, Any]:
        return {"id": key, "name": key.title(), "performer": ME, **more}

    side = step("photo", holds_stage=False, at_stage_end=at_stage_end, **photo)
    out["flows"][0]["stages"] = [
        {"key": "survey", "name": "Survey", "department": "bd",
         "tasks": [step("measure"), side, step("report")]},
        {"key": "build", "name": "Build", "department": "bd", "after": ["survey"],
         "tasks": [step("fit")]},
    ]  # fmt: skip
    return copy.deepcopy(out)


@pytest.fixture
def rest() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=REST, auth=AUTH, timeout=30) as client:
        yield client


@pytest.fixture
def world(rest: httpx.Client) -> Iterator[Callable[..., SimpleNamespace]]:
    made: list[Any] = []

    def make(*docs: dict[str, Any]) -> SimpleNamespace:
        found = releases(rest, *docs)
        made.append(found)
        w = next(found)
        params = {"deploymentId": w.old.deployment_id, "key": w.old.process_keys["store_launch"]}
        [definition] = rest.get("/process-definition", params=params).json()
        w.key = f"T-{uuid.uuid4().hex[:6]}"
        who = {"initiator": "asha", "initiator_groups": ",bd__L1,"}
        started = rest.post(
            f"/process-definition/{definition['id']}/start",
            json={
                "businessKey": w.key,
                "variables": {k: {"value": v, "type": "String"} for k, v in who.items()},
            },
        )
        assert started.status_code == 200, started.text
        w.main, w.main_key = started.json()["id"], w.old.process_keys["store_launch"]
        opens(w, "measure")
        return w

    yield make
    for found in made:
        next(found, None)


def opens(w: SimpleNamespace, *want: str) -> None:
    found = eventually(lambda: open_keys(w.rest, w.key), lambda k: k == sorted(want))
    assert found == sorted(want)


def value(w: SimpleNamespace, name: str) -> Any:
    params = {"processInstanceId": w.main, "variableName": name}
    found = w.rest.get("/history/variable-instance", params=params).json()
    return found[0]["value"] if found else None


def ended(w: SimpleNamespace) -> bool:
    return bool(w.rest.get(f"/history/process-instance/{w.main}").json()["endTime"])


def to_build(w: SimpleNamespace) -> None:
    complete(w.rest, w.key, "measure")
    opens(w, "photo", "report")
    complete(w.rest, w.key, "report")


def test_the_next_stage_starts_and_the_side_step_stays_open(world: Any) -> None:
    w = world(doc())
    to_build(w)
    opens(w, "fit", "photo")
    assert value(w, "m_survey") == "done"
    complete(w.rest, w.key, "photo")
    opens(w, "fit")
    complete(w.rest, w.key, "fit")
    assert eventually(lambda: ended(w))
    assert value(w, "case_status") == "completed"
    assert value(w, "zm_side_photo") == "done"


def test_a_side_step_nobody_did_ends_with_the_case(world: Any) -> None:
    w = world(doc())
    to_build(w)
    opens(w, "fit", "photo")
    complete(w.rest, w.key, "fit")
    assert eventually(lambda: ended(w))
    opens(w)
    assert value(w, "case_status") == "completed"


def test_a_side_step_can_close_with_its_stage(world: Any) -> None:
    w = world(doc("close"))
    to_build(w)
    opens(w, "fit")
    complete(w.rest, w.key, "fit")
    assert eventually(lambda: ended(w))


def test_a_side_step_moved_to_the_case_holds_only_its_end(world: Any) -> None:
    w = world(doc("move_to_case"))
    to_build(w)
    opens(w, "fit", "photo")
    complete(w.rest, w.key, "fit")
    opens(w, "photo")
    assert not ended(w)
    assert value(w, "case_status") == "open"
    complete(w.rest, w.key, "photo")
    assert eventually(lambda: ended(w))
    assert value(w, "case_status") == "completed"


# --- the case ends some other way, or goes back -------------------------------------------------


class _Vault(_rework.Vault):  # type: ignore[name-defined,misc]
    """With what a reopen writes and reads."""

    def __init__(self) -> None:
        super().__init__()
        self.now = ""

    async def execute(self, statement: Any, p: Any = None) -> Any:
        sql = str(statement)
        if "insert into app.case_instances" in sql:
            return None
        if "update app.cases set process_instance_id" in sql:
            self.now = p["i"]
            return None
        if "select routing_vars" in sql:
            return SimpleNamespace(scalar_one=dict)
        return await super().execute(statement, p)


@pytest.fixture
def start(rest: httpx.Client, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    made: list[Any] = []

    async def counts(_conn: Any, ids: Any, _wf: Any) -> dict[Any, Any]:
        return {i: {} for i in ids}

    monkeypatch.setattr(tasks, "case_counts", counts)

    def one(document: dict[str, Any]) -> Any:
        made.append(releases(rest, document))
        case = _rework.Case(rest, next(made[-1]).old, monkeypatch)
        case.vault = _Vault()
        case.opens("measure")
        return case

    yield one
    for m in made:
        next(m, None)


def close(c: Any) -> None:
    """As `endings._stop`."""

    async def stop(ctx: Any) -> None:
        await endings._stop(ctx, c.case, "open")

    c.on(stop)
    c.opens()


def reopen(c: Any, stage: str) -> Any:
    # Vault has no case values, so nothing is unique in it
    told = c.on(lambda x: repair.plan(x, c.case, "reopen", stage))
    c.on(lambda x: repair._reopen(x, c.case, told))
    c.main = c.vault.now
    c.case = replace(c.case, process_instance_id=c.main)
    return told


def test_moving_the_case_back_never_opens_a_side_step_twice(start: Any) -> None:
    c = start(doc())
    c.done("measure", "report")
    c.opens("fit", "photo")
    before = c.ids()["photo"]
    told = c.do("move", "survey")
    assert [x.name for x in told.cancels] == ["Fit"]
    c.opens("measure", "photo")
    c.done("measure")
    c.opens("report", "photo")
    assert c.ids()["photo"] == before
    c.done("photo", "report")
    c.opens("fit")
    c.do("move", "survey")  # done before: the stage opens it again
    c.done("measure")
    c.opens("photo", "report")


def test_a_side_step_that_closes_with_its_stage_opens_again_with_it(start: Any) -> None:
    c = start(doc("close"))
    c.done("measure", "report")
    c.opens("fit")
    c.do("move", "survey")
    c.done("measure")
    c.opens("photo", "report")
    before = c.ids()["photo"]
    body = repair.RepairIn(action="move", stage="survey", reason="Again")
    owner = uuid.uuid4()
    c.on(lambda x: repair.repair(x, owner, "owner", c.code, body, restart_running=True))
    c.opens("measure", "photo")  # the stage starts again, it didn't end
    assert c.ids()["photo"] == before
    told = c.do("skip", "survey")
    assert sorted(x.name for x in told.cancels) == ["Measure", "Photo"]
    c.opens("fit")
    c.finish()


def test_one_step_opens_again_beside_the_side_step(start: Any) -> None:
    c = start(doc())
    c.done("measure")
    c.opens("photo", "report")
    before = c.ids()["photo"]
    told = c.do("step", "survey", "measure")
    assert "These come again after it: Report" in told.notes
    c.opens("measure", "photo")
    c.done("measure")
    c.opens("photo", "report")
    assert c.ids()["photo"] == before
    c.done("photo")
    with pytest.raises(Conflict, match="doesn't hold its stage"):
        c.do("step", "survey", "photo")
    assert c.steps() == ["measure"]


@pytest.mark.parametrize("how", ["stay_open", "move_to_case"])
def test_a_closed_case_reopened_past_the_stage_opens_the_side_step_again(
    start: Any, how: str
) -> None:
    c = start(doc(how))
    c.done("measure", "report")
    c.opens("fit", "photo")
    close(c)
    told = reopen(c, "build")
    c.opens("fit", "photo")
    assert "Photo opens again" in told.notes
    c.done("photo", "fit")
    assert c.finish() == []


def test_a_closed_case_reopened_at_the_stage_opens_the_side_step_in_its_turn(start: Any) -> None:
    c = start(doc("move_to_case"))
    c.done("measure", "report")
    c.opens("fit", "photo")
    close(c)
    reopen(c, "survey")
    c.opens("measure")
    c.done("measure")
    c.opens("photo", "report")
    c.done("report", "fit")
    c.opens("photo")
    c.done("photo")
    assert c.finish() == []


@pytest.mark.parametrize("cleanup", [False, True])
@pytest.mark.parametrize("how", ["reject", "withdraw"])
def test_a_case_that_ends_another_way_takes_the_side_step_with_it(
    start: Any, how: str, cleanup: bool
) -> None:
    d = doc("move_to_case")
    if cleanup:
        undo = {"id": "undo", "name": "Undo", "performer": ME}
        d["flows"][0]["stages"][0]["cleanup"] = [undo]
    if how == "reject":
        no = {"id": "no", "label": "No", "to": "@reject"}
        d["flows"][0]["stages"][1]["tasks"][0]["outcomes"] = [{"id": "ok", "label": "OK"}, no]
    else:
        d["flows"][0]["controls"] = {"withdraw": {"who": [{"department": "bd", "level": 1}]}}
    c = start(d)
    c.done("measure", "report")
    c.opens("fit", "photo")
    if how == "reject":
        c.done(("fit", {"fit_outcome": "no"}))
    else:
        message = withdraw_message(c.row.process_keys["store_launch"])
        values = case_controls.withdraw_values("Changed our mind", "asha")
        assert c.on(lambda x: x.operaton.correlate(message, c.main, values))
    if cleanup:
        c.opens("undo")
        c.done("undo")
    c.opens()
    w = SimpleNamespace(rest=c.rest, main=c.main)
    assert eventually(lambda: ended(w))
    assert str(value(w, "case_status")).startswith("rejected" if how == "reject" else "withdrawn")


def test_a_side_step_keeps_its_approval_and_its_deadline_after_the_stage(start: Any) -> None:
    approval = {"chain": [{"approver": {"department": "legal", "level": 1}}],
                "allow_reject": False}  # fmt: skip
    sla = {"due": "PT1H"}
    c = start(doc(approval=approval, sla=sla))
    c.done("measure", "report")
    c.opens("fit", "photo")
    due = next(t for t in c.tasks() if t["taskDefinitionKey"] == "photo")["due"]
    assert due is not None
    c.done("photo")
    c.opens("fit", "photo__appr_legal_L1")
    c.done(("photo__appr_legal_L1", {"photo__appr_legal_L1_outcome": "send_back"}))
    c.opens("fit", "photo")
    c.done("photo", ("photo__appr_legal_L1", {"photo__appr_legal_L1_outcome": "approve"}))
    c.opens("fit")
    assert c.finish() == ["fit"]


def test_what_a_side_step_fills_is_not_lost_when_a_stage_ends(start: Any) -> None:
    """Build copied the case as it began, with the field empty."""
    d = doc()
    d["fields"]["shots"] = {"type": "number", "label": "Shots"}
    rows = [[{"field": "shots"}]]
    d["forms"]["photo"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    stages = d["flows"][0]["stages"]
    stages[0]["tasks"][1]["form"] = "photo"
    # a rule reads it, so the engine holds it: the photo's own approval is asked for only then
    when = {"field": "shots", "op": "gt", "value": 100}
    chain = [{"approver": {"department": "legal", "level": 1}, "when": when}]
    stages[0]["tasks"][1]["approval"] = {"chain": chain, "allow_reject": False}
    last = {"key": "last", "name": "Last", "department": "bd", "after": ["build"]}
    stages.append({**last, "tasks": [{"id": "z", "name": "Z", "performer": ME}]})
    c = start(d)
    c.rest.put(f"/process-instance/{c.main}/variables/shots", json={"value": None})
    c.done("measure", "report")
    c.opens("fit", "photo")
    body = {"variables": {"shots": {"value": 5, "type": "Integer"}}}
    c.rest.post(f"/task/{c.ids()['photo']}/complete", json=body).raise_for_status()
    c.opens("fit")
    c.done("fit")
    c.opens("z")
    assert value(SimpleNamespace(rest=c.rest, main=c.main), "shots") == 5


def sharing() -> dict[str, Any]:
    """Measure and report fill the photo's own field; a rule reads it, so the engine holds it."""
    d = doc()
    d["fields"]["shots"] = {"type": "number", "label": "Shots"}
    rows = [[{"field": "shots"}]]
    d["forms"]["photo"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    survey, build = d["flows"][0]["stages"]
    for t in survey["tasks"]:
        t["form"] = "photo"
    small = {"field": "shots", "op": "lt", "value": 3}
    other = {"id": "other", "name": "Other", "performer": ME}
    build["tasks"].append({**other, "skip_if": small})
    return d


def fill(c: Any, step: str, shots: int | None) -> None:
    """None: the submit leaves the field out. Sent again when the engine was still at work on the
    case (error code 1, an optimistic lock), as the platform does (`tasks._complete`)."""
    sent = {} if shots is None else {"shots": {"value": shots, "type": "Integer"}}
    path = f"/task/{c.ids()[step]}/complete"
    for _ in range(3):
        answer = c.rest.post(path, json={"variables": sent})
        if answer.is_success or answer.json().get("code") != 1:
            break
        time.sleep(0.1)
    assert answer.is_success, answer.text


@pytest.mark.parametrize(
    ("order", "want"),
    [
        ([("photo", 5), ("report", None)], 5),
        ([("photo", 5), ("report", 2)], 2),
        ([("report", 2), ("photo", 5)], 5),
    ],
)
def test_the_last_step_to_fill_a_shared_field_wins(
    start: Any, order: list[tuple[str, int | None]], want: int
) -> None:
    c = start(sharing())
    c.rest.put(f"/process-instance/{c.main}/variables/shots", json={"value": None})
    fill(c, "measure", 1)
    c.opens("photo", "report")
    for step, shots in order:
        fill(c, step, shots)
    c.opens("fit")
    assert value(SimpleNamespace(rest=c.rest, main=c.main), "shots") == want
    c.done("fit")
    c.finish()


def test_a_shared_field_done_in_the_stage_after_the_side_step(start: Any) -> None:
    """Photo is done while its stage still has a step open that doesn't fill the field."""
    d = sharing()
    d["flows"][0]["stages"][0]["tasks"][2].pop("form")
    c = start(d)
    c.rest.put(f"/process-instance/{c.main}/variables/shots", json={"value": None})
    fill(c, "measure", 1)
    c.opens("photo", "report")
    fill(c, "photo", 5)
    c.done("report")
    c.opens("fit")
    assert value(SimpleNamespace(rest=c.rest, main=c.main), "shots") == 5
    c.done("fit")
    c.opens("other")


def two_of() -> dict[str, Any]:
    """The photo's approval: one yes of two."""
    link = {"approver": {"department": "legal", "level": 1}, "mode": "at_least", "of": 2, "k": 1}
    return {"chain": [link], "allow_reject": False}


def test_a_side_steps_approval_is_kept_as_its_stage_ends(start: Any) -> None:
    approval = {"chain": [{"approver": {"department": "legal", "level": 1}}], "allow_reject": False}
    c = start(doc(approval=approval))
    said = "photo__appr_legal_L1_outcome"
    c.rest.put(f"/process-instance/{c.main}/variables/{said}", json={"value": None})
    c.done("measure", "photo", ("photo__appr_legal_L1", {said: "approve"}), "report")
    c.opens("fit")
    assert value(SimpleNamespace(rest=c.rest, main=c.main), said) == "approve"


def test_a_side_step_that_was_done_stays_done_when_the_case_reopens(start: Any) -> None:
    """Its approval took one yes of two: the engine cancelled the other one's task."""
    c = start(doc(approval=two_of()))
    c.done("measure", "report", "photo")
    c.opens("fit", *["photo__appr_legal_L1"] * 2)
    yes = {"photo__appr_legal_L1_outcome": {"value": "approve"}}
    path = f"/task/{c.ids()['photo__appr_legal_L1']}/complete"
    c.rest.post(path, json={"variables": yes}).raise_for_status()
    c.opens("fit")
    close(c)
    told = reopen(c, "build")
    assert "Photo opens again" not in told.notes
    c.opens("fit")


def test_a_side_step_in_a_lane_from_a_watch_and_skipped(start: Any) -> None:
    d = doc()
    d["fields"]["budget"] = {"type": "number", "label": "Budget"}
    rows = [[{"field": "budget"}]]
    d["forms"]["measure"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    survey = d["flows"][0]["stages"][0]
    measure, photo, report = survey["tasks"]
    big = {"field": "budget", "op": "gt", "value": 10}
    never = {**photo, "id": "never", "name": "Never", "skip_if": big}
    measure["form"] = "measure"
    survey["tasks"] = [measure, {"key": "both", "lanes": [[photo], [never, report]]}]
    asked = {**photo, "id": "asked", "name": "Asked"}
    survey["watch"] = [{"key": "w", "when": big, "then": {"add_step": asked}}]
    c = start(d)
    body = {"variables": {"budget": {"value": 20, "type": "Integer"}}}
    c.rest.post(f"/task/{c.ids()['measure']}/complete", json=body).raise_for_status()
    c.opens("asked", "photo", "report")
    c.done("report")
    c.opens("asked", "fit", "photo")
    c.done("asked", "photo", "fit")
    assert c.finish() == []


def test_a_side_step_can_be_escalated_by_hand_and_runs_beside_a_sub_flow(start: Any) -> None:
    d = doc()
    flow = d["flows"][0]
    flow["escalate_to"] = [{"department": "legal", "level": 1}]
    tasks_ = [{"id": "s1", "name": "S1", "performer": ME}]
    inner = {"key": "s", "name": "S", "department": "legal", "tasks": tasks_}
    d["subflows"] = {"sub": {"name": "Sub", "stages": [inner]}}
    flow["stages"].append({"key": "u", "use": "sub", "after": ["build"]})
    c = start(d)
    c.done("measure", "report", "fit")
    c.opens("photo", "s1")
    [photo] = [t for t in c.tasks() if t["taskDefinitionKey"] == "photo"]
    values = {
        "zm_esc_groups": "legal__L1",
        "zm_esc_name": "Escalation",
        "zm_esc_reason": "Late",
        "zm_esc_id": "1",
    }
    assert c.on(lambda x: x.operaton.correlate("zm_escalate", photo["processInstanceId"], values))
    c.opens("photo", "s1", "zm_escalate__task")
    c.done("photo", "zm_escalate__task")
    c.done("s1")
    assert c.finish() == []


# --- a new release ------------------------------------------------------------------------------


def moved(w: SimpleNamespace) -> list[str]:
    _moves.move(w, w.key)
    return _moves.open_gates(w, w.key, w.main)


def test_a_case_moves_with_its_side_step_open(world: Any) -> None:
    w = world(doc("close"), doc("close"))
    complete(w.rest, w.key, "measure")
    opens(w, "photo", "report")
    assert moved(w) == []
    complete(w.rest, w.key, "report")
    opens(w, "fit")  # it still closes with its stage


def test_a_side_step_done_before_the_move_counts_for_the_stage_that_waits_for_it_now(
    world: Any,
) -> None:
    new = doc()
    survey, build = new["flows"][0]["stages"]
    survey["tasks"][1] = {"id": "photo", "name": "Photo", "performer": ME}
    build["after"] = [{"stage": "survey", "step": "photo"}]
    w = world(doc(), new)
    complete(w.rest, w.key, "measure")
    opens(w, "photo", "report")
    complete(w.rest, w.key, "photo")
    opens(w, "report")
    assert moved(w) == ["build"]
    opens(w, "fit", "report")

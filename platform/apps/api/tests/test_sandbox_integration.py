"""The sandbox engine (#226) for real, on compose's operaton-sandbox: simulations at once never
meet, and none leaves a deployment behind."""

import asyncio
import dataclasses
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zm_api import sandbox
from zm_api.agent import tools
from zm_api.operaton import OperatonError
from zm_compiler import compile
from zm_schema import migrate

from .test_publish_unit import matrix_retail

pytestmark = pytest.mark.integration
SCHEMA_VALID = Path(__file__).parents[3] / "packages" / "schema" / "tests" / "valid"


@pytest.fixture(autouse=True)
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    port = os.environ.get("OPERATON_SANDBOX_PORT", "8082")
    monkeypatch.setenv("SANDBOX_OPERATON_URL", f"http://localhost:{port}/engine-rest")
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv(
        "SANDBOX_OPERATON_PASSWORD",
        os.environ.get("ZM_SANDBOX_ADMIN_USER_PASSWORD", "zm-sandbox-local-only"),
    )


def step(task: str | None = None, *, auto: bool = False) -> sandbox.ScriptStep:
    return sandbox.ScriptStep(task=task, values={}, outcome=None, auto=auto, advance=None)


async def two_at_once() -> tuple[sandbox.Trace, sandbox.Trace]:
    draft = matrix_retail()
    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(migrate(draft), "pilot")
    junior = sandbox.Script(start={}, initiator_groups=["bd__L1"], steps=[step("bd_review_draft")])
    senior = sandbox.Script(start={}, initiator_groups=["bd__L2"], steps=[])

    async def one(script: sandbox.Script) -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(
                engine, "pilot", workflow, release, "store_launch", script
            )
        finally:
            await engine.aclose()

    a, b = await asyncio.gather(one(junior), one(senior))
    return a, b


def test_simulations_at_once_stay_apart_and_leave_nothing() -> None:
    junior, senior = asyncio.run(two_at_once())
    # an L1 initiator's draft is reviewed by L2, then they fill the details
    assert [(s.task, s.groups) for s in junior.steps] == [("bd_review_draft", ["bd__L2"])]
    assert [t.task for t in junior.open_tasks] == ["bd_site_details"]
    # an L2 initiator skips the review: their case never saw the other's task
    assert senior.steps == [] and [t.task for t in senior.open_tasks] == ["bd_site_details"]
    assert "Review site draft" in junior.path and "Review site draft" not in senior.path
    found = sandbox.settings.sandbox_operaton()
    assert found is not None
    url, auth = found
    left = httpx.get(f"{url}/deployment", params={"source": sandbox.SOURCE}, auth=auth)
    assert left.json() == []


def test_check_release_takes_the_template() -> None:
    release = compile(migrate(matrix_retail()), "pilot")
    assert asyncio.run(sandbox.check_release("pilot", release)) == []


# One conditional flow out of an exclusive gateway: the engine refuses it (ENGINE-09005), as it
# did the one-button tasks before issue 213. The compiler no longer emits it, so the release
# is spoiled by hand.
REFUSED = b"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://www.omg.org/spec/BPMN/20100524/MODEL"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    targetNamespace="http://zm.test/refused">
  <process id="zm_pilot__store_launch__legal" isExecutable="true">
    <startEvent id="s"/>
    <sequenceFlow id="f1" sourceRef="s" targetRef="ma_note_gw"/>
    <exclusiveGateway id="ma_note_gw"/>
    <sequenceFlow id="f3" sourceRef="ma_note_gw" targetRef="e">
      <conditionExpression xsi:type="tFormalExpression">${true}</conditionExpression>
    </sequenceFlow>
    <endEvent id="e"/>
  </process>
</definitions>
"""


def refused_release() -> object:
    """The compiled release with a legal.bpmn the engine will not parse."""
    good = compile(migrate(matrix_retail()), "pilot")
    return dataclasses.replace(good, bpmn={"zm_pilot__store_launch__legal.bpmn": REFUSED})


def deployments_left() -> list:
    found = sandbox.settings.sandbox_operaton()
    assert found is not None
    url, auth = found
    return httpx.get(f"{url}/deployment", params={"source": sandbox.SOURCE}, auth=auth).json()


def test_b10_check_publish_names_the_refused_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's own refusal (ENGINE-09005) reaches the agent with the element it names."""

    async def compiled(_ctx: object) -> tuple[dict, object]:
        return {}, refused_release()

    monkeypatch.setattr(tools, "_compiled", compiled)
    ctx = SimpleNamespace(client=SimpleNamespace(slug="pilot"))
    result = asyncio.run(tools.check_publish(ctx, tools.NoArgs()))  # type: ignore[arg-type]
    assert result["ok"] is False and result["summary"] == "The process engine refused the draft"
    (found,) = result["engine"]
    assert found["resource"] == "zm_pilot__store_launch__legal.bpmn"
    assert "ma_note_gw" in found["elements"]  # the engine also names its flow (f3)
    assert "only one outgoing sequence flow" in found["message"]

    # the same refusal's headline is the engine's ENGINE-09005
    async def raw() -> OperatonError:
        engine = sandbox.client()
        assert engine is not None
        try:
            await engine.deploy("sandbox-b10", {"x.bpmn": REFUSED}, source=sandbox.SOURCE)
        except OperatonError as e:
            return e
        finally:
            await engine.aclose()
        raise AssertionError("the engine took a gateway with one conditional flow")

    assert "ENGINE-09005" in (asyncio.run(raw()).upstream_message or "")
    assert deployments_left() == []  # a refused deploy persists nothing


def in_order() -> dict:
    """Issue 262: BD picks three stores; Legal visits them one at a time and stops at the first
    whose `site_ok` is yes, then reviews."""
    legal = {"department": "legal", "level": 1, "or_above": True}
    visit = {"id": "visit", "name": "Visit", "performer": legal, "form": "visit"}
    return {
        "schema_version": 9,
        "org": {
            "departments": [
                {"key": d, "name": d.upper(), "levels": [{"n": 1, "name": "Exec"}]}
                for d in ("bd", "legal")
            ]
        },
        "flows": [
            {
                "key": "store_launch",
                "name": "Store launch",
                "case_label": "Site",
                "case_code": {"pattern": "T-{seq:3}"},
                "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
                "stages": [
                    {
                        "key": "legal",
                        "name": "Legal",
                        "department": "legal",
                        "tasks": [
                            {
                                "key": "each_store",
                                "for_each": "stores",
                                "order": "sequential",
                                "until": {"field": "site_ok", "op": "is_true"},
                                "steps": [visit],
                            },
                            {"id": "review", "name": "Review", "performer": legal},
                        ],
                    }
                ],
            }
        ],
        "fields": {
            "stores": {
                "type": "multi_select",
                "label": "Stores",
                "options": [{"id": f"s{i}", "label": f"Store {i}"} for i in (1, 2, 3)],
            },
            "site_ok": {"type": "yes_no", "label": "Site OK"},
        },
        "forms": {
            "start": {"sections": [{"key": "s", "title": "S", "rows": [[{"field": "stores"}]]}]},
            "visit": {"sections": [{"key": "v", "title": "V", "rows": [[{"field": "site_ok"}]]}]},
        },
    }


def test_a_simulated_sequential_for_each_stops_early() -> None:
    """Issue 262: the second store's yes ends the loop; the third is never visited."""
    model = migrate(in_order())
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(model, "pilot")

    def visit(ok: bool) -> sandbox.ScriptStep:
        return sandbox.ScriptStep(task="visit", values={"site_ok": ok}, outcome=None, auto=False)

    script = sandbox.Script(
        start={"stores": ["s1", "s2", "s3"]},
        initiator_groups=["bd__L1"],
        steps=[visit(False), visit(True)],
    )

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(
                engine, "pilot", workflow, release, "store_launch", script
            )
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    assert [s.task for s in trace.steps] == ["visit", "visit"]
    assert [t.task for t in trace.open_tasks] == ["review"]
    assert deployments_left() == []


def test_a_script_answers_a_connectors_step_for_the_other_system() -> None:
    """#245: no worker runs on the sandbox. Refused, the case goes to `on_error`; then it works,
    and the code it gave skips the step that asks for it."""
    from .test_connectors_integration import WORKFLOW

    model = migrate(WORKFLOW)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(model, "pilot")

    def move(task: str, outcome: str | None = None, **values: str) -> sandbox.ScriptStep:
        return sandbox.ScriptStep(task=task, values=values, outcome=outcome, auto=False)

    gst = move("gst", gstin="27AAPFU0939F1ZV")
    steps = [gst, move("create_vendor", "refused"), gst]
    steps += [move("create_vendor", vendor_code="V-1"), move("letter")]
    script = sandbox.Script(start={"name": "Phoenix"}, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, "vendor", script)
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    assert [(s.task, s.outcome) for s in trace.steps] == [
        ("gst", None),
        ("create_vendor", "refused"),
        ("gst", None),
        ("create_vendor", None),
        ("letter", None),
    ]
    assert [t.task for t in trace.open_tasks] == ["confirm"]
    assert "Create vendor" in trace.path and deployments_left() == []


def test_a_skeleton_script_run_on_the_sandbox_proves_its_path() -> None:
    """#354: the normal path's skeleton (`auto`), its start filled in, walks the blank template to
    its end on the real sandbox, and the trace proves the path."""
    from zm_api.templates import load_templates
    from zm_schema import paths

    draft = next(t.workflow for t in load_templates() if t.key == "blank")
    [normal] = paths.paths(draft)
    assert normal.id == "flow:main:normal"
    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(migrate(draft), "pilot")
    script = sandbox.Script.model_validate({**normal.script, "start": {"title": "First case"}})

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, normal.flow, script)
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    run_ = paths.Run(
        flow=normal.flow,
        activities=trace.activities,
        outcomes=[(s.task, s.outcome) for s in trace.steps],
        case_status=trace.case_status,
    )
    assert trace.case_status == "completed", trace
    assert paths.taken(draft, run_) == ["flow:main:normal"]
    assert trace.activities  # by id, as the paths name them


# --- #389: each row's generated script matches its own row on the engine ------------------------

RENT_ROWS = {
    "first": [
        (["eq", "kiosk"], ["lt", 100000], ["any"]),
        (["eq", "kiosk"], ["between", [0, 300000]], ["any"]),  # its low end is row 1's
        (["ne", "kiosk"], ["gte", 200000], ["is_true"]),
        (["in", ["btc_cafe", "btc_cafe_plus"]], ["any"], ["is_false"]),
        (["any"], ["any"], ["any"]),
    ],
    "unique": [
        (["eq", "kiosk"], ["any"], ["any"]),
        (["ne", "kiosk"], ["lt", 100000], ["any"]),
        (["ne", "kiosk"], ["gte", 100000], ["any"]),
    ],
}


def rule_cell(spec: list[Any]) -> dict[str, Any]:
    return {"op": spec[0]} if len(spec) == 1 else {"op": spec[0], "value": spec[1]}


@pytest.mark.parametrize("hit", ["first", "unique"])
def test_each_rule_rows_script_matches_that_row_on_the_engine(hit: str) -> None:
    from zm_schema.paths import paths

    draft = matrix_retail()
    draft["rules"] = {
        "rent": {
            "name": "Rent",
            "inputs": ["store_model", "monthly_rent", "dd_title_doc"],
            "outputs": [{"key": "who", "type": "text"}],
            "hit": hit,
            "rows": [
                {"when": [rule_cell(c) for c in row], "then": {"who": f"row{n}"}}
                for n, row in enumerate(RENT_ROWS[hit], 1)
            ],
        }
    }
    last = draft["flows"][0]["stages"][-1]["tasks"]
    last.append({"id": "pick_rent", "name": "Pick", "rule": "rent"})
    release = compile(migrate(draft), "pilot")
    found = [p for p in paths(draft) if p.id.startswith("rule:")]
    assert len(found) == len(RENT_ROWS[hit])

    async def run() -> list[Any]:
        engine = sandbox.client()
        assert engine is not None
        try:
            return [
                (await sandbox.test_rule(engine, "pilot", release, "rent", p.script["values"]))[
                    "row"
                ]
                for p in found
            ]
        finally:
            await engine.aclose()

    assert asyncio.run(run()) == [int(p.id.rsplit(":", 1)[1]) for p in found]


# --- issue 391: events, watches and broadcasts on the engine -------------------------------------


def walk(
    draft: dict[str, Any], *moves: dict[str, Any], flow: str = "store_launch"
) -> tuple[sandbox.Trace, list[str]]:
    """Runs `moves` on a case of the draft's `flow` and the paths the run proves."""
    from zm_schema import paths

    workflow = migrate(draft).model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(migrate(draft), "pilot")
    steps = [sandbox.ScriptStep(**m) for m in moves]
    script = sandbox.Script(start={"site_name": "Indiranagar"}, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, flow, script)
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    proved = paths.taken(draft, sandbox.run_of(flow, trace))
    assert deployments_left() == []
    return trace, proved


AUTO = {"auto": True}
SIGNED = {"event": "vendor_signed", "values": {"vendor_signed_on": "2026-12-01"}}


def test_an_event_received_proves_its_path_and_the_stage_goes_on() -> None:
    from .test_sandbox_unit import eventful

    trace, proved = walk(eventful(), AUTO, SIGNED, AUTO)
    assert trace.refused == [] and trace.case_status == "completed", trace
    assert "event:signed" in proved and "Legal review" in trace.path
    # without it, the case waits: reaching the wait proves nothing
    trace, proved = walk(eventful(), AUTO)
    assert trace.case_status != "completed" and "signed" in trace.activities
    assert not {"event:signed", "wait:signed"} & set(proved)


def test_a_remind_wait_proves_its_timer_or_its_event_not_both() -> None:
    from .test_sandbox_unit import eventful

    remind = eventful(timeout="P2D", on_timeout="remind")
    _, proved = walk(remind, AUTO, {"advance": "P3D"})
    assert "wait:signed" in proved and "event:signed" not in proved
    _, proved = walk(remind, AUTO, SIGNED, AUTO)
    assert "event:signed" in proved and "wait:signed" not in proved


@pytest.mark.parametrize(
    ("verdict", "left", "money", "case"),
    [
        (1, {"w_file"}, "done", "open"),
        (2, {"w_file", "w_cost"}, "in progress", "open"),
        (3, set(), "done", "closed:w_money"),
    ],
)
def test_a_stages_stop_rule_hears_another_stages_answer_as_in_production(
    verdict: int, left: set[str], money: str, case: str
) -> None:
    """Issue 753: only Papers asks for the verdict; Money, open beside it, stops on a 1 and closes
    the case on a 3."""
    from .test_one_value_integration import workflow as watched

    check = {"task": "w_check", "values": {"verdict": verdict}}
    trace, _ = walk(watched(), check, flow="watched")
    assert {t.task for t in trace.open_tasks} == left, trace
    assert (trace.stages["w_money"], trace.case_status) == (money, case), trace


@pytest.mark.parametrize(("budget", "fires"), [(6_000_000, True), (500, False)])
def test_a_watch_is_proved_when_a_submitted_value_fires_it(budget: int, fires: bool) -> None:
    from .test_sandbox_unit import eventful

    bd = {"task": "bd_task", "values": {"bud_total": budget}}
    trace, proved = walk(eventful(), bd)
    assert ("cfo_ok" in [t.task for t in trace.open_tasks]) is fires
    assert ("watch:bud_high" in proved) is fires


def test_a_broadcast_proves_its_stage_only_while_the_case_is_in_it() -> None:
    from .test_sandbox_unit import eventful

    recheck = {"broadcast": "fssai", "stage": "legal"}
    bd = {"task": "bd_task", "values": {}}
    trace, proved = walk(eventful(), bd, recheck)
    assert trace.refused == []
    assert "fssai_recheck" in [t.task for t in trace.open_tasks]
    assert "broadcast:store_launch:fssai:legal" in proved and trace.broadcasts == ["fssai:legal"]
    # sent while the case is still in BD: refused, and the run goes on
    trace, proved = walk(eventful(), recheck, bd)
    assert [r.model_dump() for r in trace.refused] == [
        {"step": 1, "why": "fssai opened nowhere: the case isn't in legal"}
    ]
    assert [s.task for s in trace.steps] == ["bd_task"]
    assert "broadcast:store_launch:fssai:legal" not in proved


def test_an_event_nothing_waits_for_yet_is_refused_and_the_run_goes_on() -> None:
    from .test_sandbox_unit import eventful

    trace, proved = walk(eventful(), SIGNED, AUTO)
    assert [r.model_dump() for r in trace.refused] == [
        {"step": 1, "why": "nothing waits for vendor_signed"}
    ]
    assert [s.task for s in trace.steps] == ["bd_task"]  # the `auto` after it ran
    assert "event:signed" not in proved


# --- issue 405: hold, resume and withdraw on the engine ---------------------------------------


def test_a_held_case_refuses_its_task_until_resumed() -> None:
    from .test_sandbox_unit import controlled

    bd = {"task": "bd_task", "values": {}}
    trace, _ = walk(controlled(), {"control": "hold"}, bd, {"control": "resume"}, bd)
    assert [r.model_dump() for r in trace.refused] == [{"step": 2, "why": "the case is on hold"}]
    assert [s.task for s in trace.steps] == ["bd_task"]  # the second one went through


def test_a_held_case_refuses_auto_and_a_second_hold() -> None:
    from .test_sandbox_unit import controlled

    trace, _ = walk(controlled(), {"control": "hold"}, {"control": "hold"}, AUTO)
    assert [r.why for r in trace.refused] == [
        "the case is already on hold",
        "the case is on hold",
    ]
    assert trace.steps == []
    trace, _ = walk(controlled(), {"control": "resume"})
    assert [r.why for r in trace.refused] == ["the case isn't on hold"]


def test_a_held_timer_waits_and_fires_once_resumed() -> None:
    """Issue 521: with its two days still to go, or at once when the hold lets the clock run."""
    from .test_sandbox_unit import controlled

    bd = {"task": "bd_task", "values": {}}
    held = walk(controlled(), bd, {"control": "hold"}, {"advance": "P3D"})[0]
    assert held.timers == [] and "pause" not in held.ended
    resumed = ({"control": "hold"}, {"advance": "P3D"}, {"control": "resume"})
    assert walk(controlled(), bd, *resumed, {"advance": "P1D"})[0].timers == []
    late = walk(controlled(), bd, *resumed, {"advance": "P2D"})[0]
    assert len(late.timers) == 1 and "pause" in late.ended
    running = controlled()
    running["flows"][0]["controls"]["hold"]["clock"] = "keep_running"
    assert len(walk(running, bd, *resumed)[0].timers) == 1
    trace, proved = walk(controlled(), bd, *resumed, {"advance": "P2D"}, AUTO)
    assert len(trace.timers) == 1 and "pause" in trace.ended and "wait:pause" in proved
    assert trace.case_status == "completed", trace


@pytest.mark.parametrize("hold_first", [False, True])
def test_a_withdrawn_case_ends_withdrawn_and_proves_its_path(hold_first: bool) -> None:
    from .test_sandbox_unit import controlled

    moves = [{"control": "hold"}] if hold_first else []
    trace, proved = walk(controlled(), *moves, {"control": "withdraw"}, AUTO)
    assert trace.refused == [] and trace.case_status == "withdrawn", trace
    assert trace.open_tasks == [] and "withdraw:store_launch" in proved


def test_a_control_the_flow_doesnt_offer_is_the_scripts_mistake() -> None:
    from zm_api.errors import BadRequest

    from .test_sandbox_unit import controlled

    who = [{"initiator": True}]
    with pytest.raises(BadRequest, match="no `hold` control"):
        walk(controlled(withdraw={"who": who}), {"control": "hold"})
    assert deployments_left() == []


def test_the_withdraw_paths_skeleton_proves_it_on_a_flow_of_tasks_only() -> None:
    """Greptile on #407: the skeleton began with `auto`, which ran such a case to its end, so its
    withdraw came too late and the path stayed unproved."""
    from zm_schema import paths

    from .test_sandbox_unit import controlled

    draft = controlled()
    draft["flows"][0]["stages"][1]["tasks"].pop(0)  # Legal reviews at once: no wait stops `auto`
    [p] = [p for p in paths.paths(draft) if p.id == "withdraw:store_launch"]
    trace, proved = walk(draft, *p.script["steps"])
    assert trace.refused == [] and "withdraw:store_launch" in proved, trace


def test_a_closing_case_refuses_hold_and_withdraw_as_production_does() -> None:
    """Greptile on #407: while a close's cleanup runs, production refuses both
    (`case_controls._not_closing`); the cleanup then ends the case withdrawn."""
    from .test_sandbox_unit import controlled

    draft = controlled()
    undo = {"id": "bd_undo", "name": "Undo the budget", "performer": {"initiator": True}}
    draft["flows"][0]["stages"][0]["cleanup"] = [undo]
    bd = {"task": "bd_task", "values": {}}
    hold, withdraw = {"control": "hold"}, {"control": "withdraw"}
    trace, _ = walk(draft, bd, withdraw, hold, withdraw, AUTO)
    assert [(r.step, r.why) for r in trace.refused] == [
        (3, sandbox.CLOSING_WHY),
        (4, sandbox.CLOSING_WHY),
    ], trace
    assert trace.case_status == "withdrawn" and "bd_undo" in [s.task for s in trace.steps]


def test_a_held_cases_connector_step_is_refused_and_answered_once_resumed() -> None:
    """Greptile on #407: the engine hands out no suspended external task, so a held case's
    connector step isn't among the open ones; it is refused as on hold, not a script error."""
    import copy

    from .test_connectors_integration import WORKFLOW

    draft = copy.deepcopy(WORKFLOW)
    draft["flows"][0]["controls"] = {"hold": {"who": [{"initiator": True}]}}
    model = migrate(draft)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(model, "pilot")

    def move(**fields: Any) -> sandbox.ScriptStep:
        return sandbox.ScriptStep(**{"auto": False, **fields})

    vendor = move(task="create_vendor", values={"vendor_code": "V-1"})
    steps = [move(task="gst", values={"gstin": "27AAPFU0939F1ZV"}), move(control="hold"), vendor]
    steps += [move(control="resume"), vendor, move(task="letter")]
    script = sandbox.Script(start={"name": "Phoenix"}, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, "vendor", script)
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    assert [(r.step, r.why) for r in trace.refused] == [(3, sandbox.HELD_WHY)]
    assert [s.task for s in trace.steps] == ["gst", "create_vendor", "letter"]


def test_a_held_case_still_says_a_connector_it_isnt_at_isnt_open() -> None:
    """Greptile on #421: only a connector step the held case is at (its external task there,
    suspended) is refused as on hold; one it hasn't reached is still the script's mistake."""
    import copy

    from zm_api.errors import BadRequest

    from .test_connectors_integration import WORKFLOW

    draft = copy.deepcopy(WORKFLOW)
    draft["flows"][0]["controls"] = {"hold": {"who": [{"initiator": True}]}}
    model = migrate(draft)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(model, "pilot")
    steps = [
        sandbox.ScriptStep(control="hold", auto=False),
        sandbox.ScriptStep(task="create_vendor", values={"vendor_code": "V-1"}, auto=False),
    ]  # the case is at `gst`: create_vendor comes later
    script = sandbox.Script(start={"name": "Phoenix"}, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, "vendor", script)
        finally:
            await engine.aclose()

    with pytest.raises(BadRequest, match="'create_vendor' isn't open \\(step 2\\)"):
        asyncio.run(run())


def test_auto_on_a_case_held_at_a_connector_step_says_it_is_on_hold() -> None:
    """Audit of issue 405: the engine hands out no suspended external task, so a held case at
    a connector step looks like it has nothing open; `auto` records it as on hold."""
    import copy

    from .test_connectors_integration import WORKFLOW

    draft = copy.deepcopy(WORKFLOW)
    draft["flows"][0]["controls"] = {"hold": {"who": [{"initiator": True}]}}
    model = migrate(draft)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    release = compile(model, "pilot")
    steps = [
        sandbox.ScriptStep(task="gst", values={"gstin": "27AAPFU0939F1ZV"}),
        sandbox.ScriptStep(control="hold"),  # at create_vendor, a connector step
        sandbox.ScriptStep(auto=True),
    ]
    script = sandbox.Script(start={"name": "Phoenix"}, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            return await sandbox.simulate(engine, "pilot", workflow, release, "vendor", script)
        finally:
            await engine.aclose()

    trace = asyncio.run(run())
    assert [r.model_dump() for r in trace.refused] == [{"step": 3, "why": "the case is on hold"}]
    assert [s.task for s in trace.steps] == ["gst"] and deployments_left() == []


def test_an_events_value_reaches_the_case_and_a_rule_reads_it() -> None:
    """Audit of issue 391: the case reads what the event set. A decision after the wait on
    `vendor_signed_on` takes its Signed branch only when the event carried the date."""
    from .test_sandbox_unit import eventful

    draft = eventful()
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    draft["flows"][0]["stages"][1]["tasks"][1] = {
        "key": "signed_check",
        "name": "Signed?",
        "branches": [
            {
                "label": "Signed",
                "when": {"field": "vendor_signed_on", "op": "is_set"},
                "steps": [{"id": "legal_review", "name": "Legal review", "performer": legal1}],
            }
        ],
        "otherwise": [{"id": "chase", "name": "Chase the vendor", "performer": legal1}],
    }
    trace, proved = walk(draft, AUTO, SIGNED, AUTO)
    assert "decision:store_launch:legal:signed_check:0" in proved, trace
    assert "decision:store_launch:legal:signed_check:otherwise" not in proved
    _, proved = walk(draft, AUTO, {"event": "vendor_signed", "values": {}}, AUTO)
    assert "decision:store_launch:legal:signed_check:otherwise" in proved  # sent without the date


def test_a_person_cleared_later_no_longer_matches_a_row() -> None:
    """Review of #620: the engine kept the groups of whoever the field named before, so a draft's
    test matched a row that a live submit, which clears them, does not."""
    doc = in_order()
    legal = {"department": "legal", "level": 1, "or_above": True}
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    doc["forms"]["who"] = {"sections": [{"key": "w", "title": "W", "rows": [[{"field": "owner"}]]}]}
    of_legal = {"op": "is", "value": {"department": "legal"}}
    doc["rules"] = {
        "team": {
            "name": "Team",
            "inputs": ["owner"],
            "outputs": [{"key": "is", "type": "text"}],
            "hit": "first",
            "rows": [{"when": [of_legal], "then": {"is": "legal"}}],
            "ask": {"department": "bd", "level": 1},
        }
    }
    doc["flows"][0]["stages"][0]["tasks"] = [
        {"id": "name", "name": "Name", "performer": legal, "form": "who"},
        {"id": "change", "name": "Change", "performer": legal, "form": "who"},
        {"id": "pick", "name": "Pick", "rule": "team"},
        {"id": "after", "name": "After", "performer": legal},
    ]
    named = {"task": "name", "values": {"owner": {"department": "legal", "level": 1}}}
    for changed, open_now in (({}, "after"), ({"owner": None}, "pick__ask")):
        trace, _ = walk(doc, named, {"task": "change", "values": changed})
        assert [t.task for t in trace.open_tasks] == [open_now]


# ── a rule that asks for an empty field (issue 492, review of #624) ──


def asking_workflow() -> dict[str, Any]:
    """One stage that decides by an amount, the first branch asking Finance L2 for it and the
    second Finance L3, then skips a step by a checklist it asks for, then one by the owner."""
    doc = json.loads((SCHEMA_VALID / "rule_tables.json").read_text())
    who = {"department": "finance", "level": 2}
    lead = {"department": "finance", "level": 3}
    papers = [{"id": "gst", "label": "GST"}, {"id": "pan", "label": "PAN"}]
    doc["fields"] |= {
        "early": {"type": "yes_no", "label": "Early"},
        "cost": {"type": "currency", "label": "Cost"},
        "papers": {"type": "checklist", "label": "Papers", "options": papers},
    }
    flow = doc["flows"][0]
    rows = [[{"field": k}] for k in ("early", "cost", "papers")]
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {"key": "more", "title": "More", "rows": rows}
    )

    def named(key: str, **more: Any) -> dict[str, Any]:
        return {"id": key, "name": key.title(), "performer": who, **more}

    def big(ask: dict[str, Any]) -> dict[str, Any]:
        return {"field": "cost", "op": "gt", "value": 100, "if_empty": {"ask": ask}}

    early = {"all": [{"field": "early", "op": "is_true"}, big(who)]}
    has_gst = {"field": "papers", "op": "contains", "value": "gst", "if_empty": {"ask": who}}
    branches = [
        {"label": "Early", "when": early, "steps": [named("quick")]},
        {"label": "Big", "when": big(lead), "steps": [named("cfo")]},
    ]
    flow["stages"][0]["tasks"] = [
        named("intake"),
        {"key": "size", "name": "Size", "branches": branches, "otherwise": [named("file")]},
        named("chase", skip_if=has_gst),
        named("wrap"),
    ]
    flow["stages"] = flow["stages"][:1]
    return doc


def asked(
    start: dict[str, Any], *done: tuple[str, dict[str, Any]], doc: dict[str, Any] | None = None
) -> sandbox.Trace:
    doc = doc or asking_workflow()
    steps = [
        sandbox.ScriptStep(task=k, values=v, outcome=None, auto=False, advance=None)
        for k, v in (("intake", {}), *done)
    ]
    script = sandbox.Script(start=start, initiator_groups=[], steps=steps)

    async def run() -> sandbox.Trace:
        engine = sandbox.client()
        assert engine is not None
        try:
            release = compile(migrate(doc), "pilot")
            return await sandbox.simulate(engine, "pilot", doc, release, "capex", script)
        finally:
            await engine.aclose()

    return asyncio.run(run())


def test_the_rule_that_needs_a_value_asks_whom_it_names() -> None:
    early = asked({"early": True})
    assert [(t.task, t.groups) for t in early.open_tasks] == [("size__ask0_cost", ["finance__L2"])]
    # the first branch doesn't turn on the cost here: the second asks its own person
    late = asked({"early": False})
    assert [(t.task, t.groups) for t in late.open_tasks] == [("size__ask0_1_cost", ["finance__L3"])]
    on = asked({"early": False}, ("size__ask0_1_cost", {"cost": 500}))
    assert [t.task for t in on.open_tasks] == ["cfo"]


def test_a_checklist_answered_with_nothing_ticked_isnt_asked_for_again() -> None:
    start = {"early": False, "cost": 5}
    # `{}`: a form nobody answered it on
    for papers in ({}, {"papers": {}}):
        found = asked(start | papers, ("file", {}))
        assert [t.task for t in found.open_tasks] == ["chase__ask0_papers"]
    answers = ("chase__ask0_papers", {"papers": {"gst": "no", "pan": "na"}})
    on = asked(start, ("file", {}), answers)
    assert [t.task for t in on.open_tasks] == ["chase"]  # no GST: it isn't skipped
    ticked = asked(start | {"papers": {"gst": "yes"}}, ("file", {}))
    assert [t.task for t in ticked.open_tasks] == ["wrap"]


def test_a_second_stage_with_the_same_decision_key_asks_in_its_own_step() -> None:
    """Review of #624: the release wouldn't compile. The step's id names its stage."""
    doc = asking_workflow()
    first = doc["flows"][0]["stages"][0]
    size = first["tasks"][1]
    first["tasks"] = [first["tasks"][0], size | {"branches": size["branches"][:1]}]
    who = {"department": "finance", "level": 2}
    big = [{"id": "cfo_2", "name": "CFO", "performer": who}]
    branch = size["branches"][1] | {"steps": big}
    again = size | {"branches": [branch], "otherwise": []}
    doc["flows"][0]["stages"].append(
        {"key": "second", "name": "Second", "department": "finance", "after": [first["key"]]}
        | {"tasks": [again]}
    )
    key = "size__ask0_cost.capex.second"
    found = asked({"early": False}, ("file", {}), doc=doc)
    assert [(t.task, t.groups) for t in found.open_tasks] == [(key, ["finance__L3"])]
    on = asked({"early": False}, ("file", {}), (key, {"cost": 500}), doc=doc)
    assert [t.task for t in on.open_tasks] == ["cfo_2"]
    # and in the first stage, under the name it always had
    early = asked({"early": True}, doc=doc)
    assert [t.task for t in early.open_tasks] == ["size__ask0_cost"]

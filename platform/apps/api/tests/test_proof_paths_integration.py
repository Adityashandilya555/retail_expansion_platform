"""Issue 490 on a real sandbox engine: every way through a draft that Proof lists is proved by a
simulated case, and simulating each leaves nothing to prove."""

import asyncio
import copy
import json
import os
from pathlib import Path
from typing import Any

import pytest

from zm_api import sandbox
from zm_api.errors import BadRequest
from zm_compiler import compile
from zm_schema import coverage, migrate, validate
from zm_schema.paths import paths, taken

pytestmark = pytest.mark.integration

TEMPLATES = Path(__file__).resolve().parents[3] / "packages" / "templates"
ME = {"department": "ops", "level": 1}
BOSS = {"department": "ops", "level": 2}
AUTO = {"auto": True}


@pytest.fixture(autouse=True)
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    port = os.environ.get("OPERATON_SANDBOX_PORT", "8082")
    url = os.environ.get("SANDBOX_OPERATON_URL", f"http://localhost:{port}/engine-rest")
    monkeypatch.setenv("SANDBOX_OPERATON_URL", url)
    monkeypatch.setenv("SANDBOX_OPERATON_USER", "zm-sandbox")
    monkeypatch.setenv(
        "SANDBOX_OPERATON_PASSWORD",
        os.environ.get("ZM_SANDBOX_ADMIN_USER_PASSWORD", "zm-sandbox-local-only"),
    )


def task(tid: str, **more: Any) -> dict[str, Any]:
    return {"id": tid, "name": tid, "performer": ME, **more}


def over(n: int) -> dict[str, Any]:
    return {"field": "amount", "op": "gt", "value": n}


def stage(key: str, *tasks: Any, **more: Any) -> dict[str, Any]:
    return {"key": key, "name": key, "department": "ops", "tasks": list(tasks), **more}


def doc(*stages: dict[str, Any], **flow: Any) -> dict[str, Any]:
    out = json.loads((TEMPLATES / "blank" / "workflow.json").read_text())
    levels = [{"n": 1, "name": "One"}, {"n": 2, "name": "Two"}]
    out["org"]["departments"] = [{"key": "ops", "name": "Ops", "levels": levels}]
    out["fields"] |= {
        "amount": {"type": "currency", "label": "Amount", "required": True},
        "score": {"type": "number", "label": "Score"},
    }
    rows = [[{"field": "title"}], [{"field": "amount"}]]
    out["forms"]["start"]["sections"][0]["rows"] = rows
    out["forms"]["scoring"] = {
        "sections": [{"key": "s", "title": "S", "rows": [[{"field": "score"}]]}]
    }
    start = {"performers": [{**ME, "or_above": True}], "form": "start"}
    out["flows"][0] |= {"start": start, "stages": list(stages), **flow}
    assert validate(out) == []
    return out


def walk(
    draft: dict[str, Any], amount: int, *moves: dict[str, Any], groups: list[str] | None = None
) -> tuple[sandbox.Trace, set[str]]:
    """One simulated case, and the paths it proves."""
    model = migrate(draft)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    script = sandbox.Script(
        start={"title": "One", "amount": amount},
        initiator_groups=groups or [],
        steps=[sandbox.ScriptStep(**m) for m in moves],
    )
    flow = draft["flows"][0]["key"]

    async def run() -> sandbox.Trace:
        client = sandbox.client()
        assert client is not None
        try:
            return await sandbox.simulate(
                client, "pilot", workflow, compile(model, "pilot"), flow, script
            )
        finally:
            await client.aclose()

    trace = asyncio.run(run())
    return trace, set(taken(draft, sandbox.run_of(flow, trace)))


def listed(draft: dict[str, Any]) -> set[str]:
    return {p.id for p in paths(draft)}


def do(tid: str, outcome: str | None = None, **values: Any) -> dict[str, Any]:
    return {"task": tid, "outcome": outcome, "values": values}


APPR = "sign__appr_ops_L2"


def launch() -> dict[str, Any]:
    """Legal signs, then files; Fit-out starts once Legal's `sign` is approved. Routes, two of
    them to one step, a skip rule, buttons that jump, a conditional stage, a send-back."""
    legal = stage(
        "legal",
        task(
            "score",
            form="scoring",
            route=[
                {"when": {"field": "score", "op": "gt", "value": 9}, "to": "sign", "label": "A"},
                {"when": {"field": "score", "op": "gt", "value": 5}, "to": "sign", "label": "B"},
            ],
        ),
        task("explain"),
        task(
            "sign",
            skip_if=over(100),
            approval={
                "chain": [{"approver": BOSS}],
                "send_back_to": ["score", "sign"],
                "on_reject": "end_stage",
            },
        ),
        task(
            "file",
            outcomes=[
                {"id": "filed", "label": "Filed"},
                {"id": "again", "label": "Again", "to": "explain"},
                {"id": "drop", "label": "Drop", "to": "@close"},
            ],
        ),
        cleanup=[task("undo", skip_if=over(50))],
    )
    fitout = stage("fitout", task("build"), after=[{"stage": "legal", "step": "sign"}],
                   if_not_met="start")  # fmt: skip
    ended = {"stage": "legal", "needs": "ended"}
    audit = stage("audit", task("check"), after=[ended], run_if=over(10))
    return doc(legal, fitout, audit)


def test_a_normal_case_leaves_the_triggers_not_met_path_unproved() -> None:
    draft = launch()
    trace, proved = walk(draft, 5, AUTO)
    assert trace.case_status == "completed"
    assert proved == {
        "flow:main:normal",
        "route:score:otherwise",
        "skip:sign:done",
        "trigger:main:fitout:legal:sign:open",
        "stage:main:audit:skipped",
    }
    left = {g.message.split()[1] for g in coverage(draft, proved) if g.rule == "paths_proved"}
    assert left == listed(draft) - proved and "trigger:main:fitout:legal:sign:not_met" in left


def test_each_listed_path_is_proved_and_then_proof_has_no_gap() -> None:
    draft = launch()
    runs = [
        (5, [AUTO], {"flow:main:normal", "trigger:main:fitout:legal:sign:open"}),
        # two routes lead to `sign`: each run proves its own only
        (5, [do("score", score=10)], {"route:score:0", "skip:sign:done"}),
        (5, [do("score", score=7), do("sign"), do(APPR, "send_back__score")],
         {"route:score:1", "skip:sign:done", "send_back:sign:score"}),
        (5, [do("score", score=7), do("sign"), do(APPR, "send_back__sign")],
         {"route:score:1", "skip:sign:done", "send_back:sign:sign"}),
        # rejected for good, Legal ends unsigned: Fit-out starts all the same
        (20, [do("score", score=7), do("sign"), do(APPR, "reject")],
         {"route:score:1", "skip:sign:done", "reject:sign:end_stage", "stage:main:audit:runs",
          "trigger:main:fitout:legal:sign:not_met"}),
        # skipped: not met only once Legal ends
        (200, [do("score", score=7), do("file", "again")],
         {"route:score:1", "skip:sign:skipped", "outcome:file:again"}),
        (200, [do("score", score=7), do("file")],
         {"route:score:1", "skip:sign:skipped", "stage:main:audit:runs",
          "trigger:main:fitout:legal:sign:not_met"}),
        (5, [do("score", score=7), do("sign"), do(APPR), do("file", "drop")],
         {"route:score:1", "skip:sign:done", "outcome:file:drop",
          "trigger:main:fitout:legal:sign:open"}),
    ]  # fmt: skip
    proved: set[str] = set()
    for amount, moves, want in runs:
        trace, got = walk(draft, amount, *moves)
        assert want <= got, (trace, got)
        if moves != [AUTO]:
            assert got == want, trace  # nothing else is claimed
        proved |= got
    assert proved == listed(draft)
    assert [g for g in coverage(draft, proved) if g.rule == "paths_proved"] == []


def test_a_watchs_step_a_cleanup_and_a_withdrawal_have_their_ways_proved() -> None:
    watch = {
        "key": "high",
        "when": {"field": "score", "op": "gt", "value": 5},
        "then": {"add_step": task("extra", skip_if=over(50))},
    }
    draft = doc(
        stage("a", task("rate", form="scoring"), task("t"), watch=[watch],
              cleanup=[task("undo", skip_if=over(50))]),
        stage("b", task("u"), after=["a"]),
        controls={"withdraw": {"who": [ME]}},
    )  # fmt: skip
    proved: set[str] = set()
    for amount in (5, 80):
        moves = [do("rate", score=8), do("t"), *([do("extra")] if amount == 5 else [])]
        trace, got = walk(draft, amount, *moves, {"control": "withdraw"}, AUTO)
        assert trace.case_status == "withdrawn", trace
        proved |= got
    proved |= walk(draft, 5, AUTO)[1]
    assert proved == listed(draft)
    assert {
        "skip:extra:skipped",
        "skip:extra:done",
        "skip:undo:skipped",
        "skip:undo:done",
    } <= proved


def test_a_step_that_opens_a_case_is_answered_and_the_flow_goes_on() -> None:
    """Without an answer nothing after the step could ever be proved."""
    draft = doc(stage("a", task("t")))
    child = copy.deepcopy(draft["flows"][0]) | {"key": "visit", "name": "Visit"}
    child["stages"] = [stage("visiting", task("look"))]
    opens = {"id": "visit_it", "name": "Visit",
             "start_case": {"flow": "visit", "map": {"title": "title", "amount": "amount"},
                            "wait": True}}  # fmt: skip
    failed = {"outcome": {"task": "visit_it", "is": "rejected"}}
    draft["flows"][0]["stages"] = [
        stage("a", {**opens}, task("fix", skip_if={"not": failed}), task("t"))
    ]
    draft["flows"].append(child)
    assert validate(draft) == []
    trace, good = walk(draft, 5, AUTO)
    assert trace.case_status == "completed" and "skip:fix:skipped" in good
    trace, bad = walk(draft, 5, do("visit_it", "rejected"))
    assert [t.task for t in trace.open_tasks] == ["fix"] and bad == {"skip:fix:done"}
    with pytest.raises(BadRequest, match="opens a case"):
        walk(draft, 5, do("visit_it", "refused"))


def test_a_subflows_conditional_stage_is_proved_from_the_flow_using_it() -> None:
    senior = {"initiator_at_least": {"department": "ops", "level": 2}}
    draft = doc(stage("a", task("t")))
    draft["subflows"] = {
        "vet": {"name": "Vet", "stages": [stage("deep", task("dig"), run_if=senior),
                                          stage("light", task("look"), after=["deep"],
                                                if_not_met="start")]}
    }  # fmt: skip
    draft["flows"][0]["stages"].append({"use": "vet", "key": "vetting", "after": ["a"]})
    assert validate(draft) == []
    junior = walk(draft, 5, AUTO)[1]
    boss = walk(draft, 5, AUTO, groups=["ops__L2"])[1]
    assert junior - boss == {"stage:subflows.vet:deep:skipped"}
    assert boss - junior == {"stage:subflows.vet:deep:runs"}
    assert junior | boss == listed(draft)


@pytest.mark.parametrize("key", ["qsr", "matrix-retail"])
def test_every_path_of_a_shipped_template_can_be_proved(key: str) -> None:
    """Each path's skeleton, with the steps before it filled in: the first step of the skeleton is
    reached by the first button of each step before it."""
    draft = json.loads((TEMPLATES / key / "workflow.json").read_text())
    model = migrate(draft)
    workflow = model.model_dump(mode="json", by_alias=True, exclude_unset=True)
    flow = draft["flows"][0]["key"]
    all_ok = {f"lic_{x}": True for x in ("fssai", "health_trade", "shops_estab", "fire_noc",
                                        "storage")}  # fmt: skip
    # a step some run must steer to, before the one its path is about
    steer = {
        "legal_change_request": {"legal_dd_verdict": "negative"},
        "legal_review_cr": {"legal_dd_verdict": "negative", "legal_change_request": "raise"},
    }

    async def one(script: sandbox.Script) -> sandbox.Trace:
        client = sandbox.client()
        assert client is not None
        try:
            return await sandbox.simulate(
                client, "pilot", workflow, compile(model, "pilot"), flow, script
            )
        finally:
            await client.aclose()

    def moves_to(order: list[str], last: dict[str, Any]) -> list[sandbox.ScriptStep]:
        want = last["task"]
        picks = steer.get(want, {})
        before = order[: order.index(want)] if want in order else order
        if want in steer:
            before = order[: order.index("legal_dd_verdict") + 1]
            before += [k for k in picks if k != "legal_dd_verdict"]
        out = [do(t, picks.get(t), **(all_ok if t == "legal_licensing" else {})) for t in before]
        return [sandbox.ScriptStep(**m) for m in [*out, last]]

    # the normal way on: `auto`, but for the licences, whose route comes back until all are cleared
    start = {"site_name": "One", "store_name": "One"}
    auto = sandbox.ScriptStep(auto=True)
    trace = asyncio.run(one(sandbox.Script(start=start, initiator_groups=[], steps=[auto])))
    if "legal_licensing" in (order := [s.task for s in trace.steps]):
        order = order[: order.index("legal_licensing")]
        steps = [
            sandbox.ScriptStep(**m) for m in [*map(do, order), do("legal_licensing", **all_ok)]
        ]
        script = sandbox.Script(start=start, initiator_groups=[], steps=[*steps, auto])
        trace = asyncio.run(one(script))
        order = [s.task for s in trace.steps]
    proved: set[str] = set()
    assert trace.case_status == "completed"
    proved |= set(taken(draft, sandbox.run_of(flow, trace)))

    for p in paths(draft):
        if p.id in proved:
            continue
        last = p.script["steps"][0]
        groups = []
        if p.id.startswith("route:"):
            last = do("legal_licensing")
        elif p.id.startswith("skip:"):
            last, groups = AUTO, ["bd__L2"]
        if last == AUTO:
            steps = []
        else:
            steps = moves_to(order, {k: last[k] for k in ("task", "outcome", "values")})
        script = sandbox.Script(start=start, initiator_groups=groups, steps=steps)
        got = set(taken(draft, sandbox.run_of(flow, asyncio.run(one(script)))))
        assert p.id in got, p.id
        proved |= got
    assert proved == listed(draft)
    assert [g for g in coverage(draft, proved) if g.rule == "paths_proved"] == []

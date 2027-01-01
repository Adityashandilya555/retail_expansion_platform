"""Issue 490: a path per way through (routes, buttons that jump, skip rules, conditional stages,
send-backs, step triggers), and none for a way no case can take."""

import copy
import json
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from zm_schema import WorkflowV1, coverage, validate
from zm_schema.paths import Run, paths, taken

BLANK = Path(__file__).resolve().parents[2] / "templates" / "blank" / "workflow.json"
ME = {"department": "ops", "level": 1}


SENIOR = {"initiator_at_least": {"department": "ops", "level": 2}}


def over(n: int, op: str = "gt") -> dict[str, Any]:
    return {"field": "amount", "op": op, "value": n}


def task(tid: str, **more: Any) -> dict[str, Any]:
    return {"id": tid, "name": tid, "performer": ME, **more}


def approval(**more: Any) -> dict[str, Any]:
    return {"chain": [{"approver": {"department": "ops", "level": 2}}], **more}


def stage(key: str, *tasks: Any, **more: Any) -> dict[str, Any]:
    return {"key": key, "name": key, "department": "ops", "tasks": list(tasks), **more}


FIELDS = {
    "amount": {"type": "currency", "label": "Amount", "required": True, "validate": {"min": 0}},
    "note": {"type": "text", "label": "Note"},
    "size": {
        "type": "select",
        "label": "Size",
        "required": True,
        "options": [{"id": "s", "label": "S"}, {"id": "l", "label": "L"}],
    },
    "later": {"type": "number", "label": "Later", "required": True},
}


def doc(*stages: dict[str, Any], **flow: Any) -> dict[str, Any]:
    out = json.loads(BLANK.read_text())
    levels = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    out["org"]["departments"] = [{"key": "ops", "name": "Ops", "levels": levels}]
    out["fields"] |= copy.deepcopy(FIELDS)

    def form(*fields: str) -> dict[str, Any]:
        rows = [[{"field": f}] for f in fields]
        return {"sections": [{"key": "s", "title": "S", "rows": rows}]}

    out["forms"] = {"start": form("title", "amount", "size", "note"), "more": form("later")}
    start = {"performers": [{**ME, "or_above": True}], "form": "start"}
    out["flows"][0] |= {"start": start, "stages": list(stages), **flow}
    return out


def ids(d: dict[str, Any], *kinds: str) -> list[str]:
    from zm_schema import validate

    assert validate(d) == [], "the test's draft must be a valid one"
    found = [p.id for p in paths(d)]
    return [i for i in found if not kinds or i.startswith(tuple(f"{k}:" for k in kinds))]


# --- the new paths --------------------------------------------------------------------------------


def test_each_route_and_the_way_on_are_paths_told_apart_by_the_gateway() -> None:
    d = doc(
        stage(
            "s",
            task("t", route=[{"when": over(9), "to": "z", "label": "A"},
                             {"when": over(5), "to": "z", "label": "B"}]),
            task("u"),
            task("z"),
        )
    )  # fmt: skip
    assert ids(d, "route") == ["route:t:0", "route:t:1", "route:t:otherwise"]
    # both routes lead to `z`: only the way out of the gateway says which
    assert taken(d, Run("main", ["t", "z"], ways=["t_gw:1"])) == ["route:t:1"]
    assert taken(d, Run("main", ["t", "u"], ways=["t_gw:2"])) == ["route:t:otherwise"]


def test_a_buttons_routes_and_its_own_way_are_paths_and_the_step_they_reach_is_too() -> None:
    """Issue 496: only `yes`'s routes lead to `z`, so its approval is a path as well."""
    d = doc(
        stage(
            "s",
            task("t", outcomes=[{"id": "no", "label": "No", "to": "@close"},
                                {"id": "yes", "label": "Yes", "to": "@end"}],
                 route=[{"when": over(9), "to": "z", "label": "A", "outcome": "yes"},
                        {"when": over(20), "to": "z", "label": "B", "outcome": "yes"},
                        {"when": over(5), "to": "z", "label": "C", "outcome": "yes"}]),
            task("u", outcomes=[{"id": "stop", "label": "Stop", "to": "@close"}]),
            task("z", approval=approval()),
        )
    )  # fmt: skip
    # B never holds where A failed; nothing leads to `u`, so its button is none
    assert ids(d, "route", "outcome") == [
        "outcome:t:no",
        "route:t:0",
        "route:t:2",
        "route:t:yes:otherwise",
    ]
    assert ids(d, "send_back", "reject")
    # the gateway's ways: No, A, B, C, Yes
    yes = [("t", "yes")]
    assert taken(d, Run("main", [], yes, ways=["t_gw:1"])) == ["route:t:0"]
    assert taken(d, Run("main", [], yes, ways=["t_gw:4"])) == ["route:t:yes:otherwise"]
    script = {p.id: p.script for p in paths(d)}["route:t:0"]
    assert (script["steps"][0]["task"], script["steps"][0]["outcome"]) == ("t", "yes")


def test_a_live_releases_route_that_names_no_button_is_no_path() -> None:
    d = doc(
        stage("s", task("t", outcomes=[{"id": "ok", "label": "Ok"}],
                        route=[{"when": over(9), "to": "z", "label": "A"}]), task("z"))
    )  # fmt: skip
    assert not [p.id for p in paths(d) if p.id.startswith(("route:", "outcome:"))]


def test_a_skip_rule_and_a_conditional_stage_are_two_paths_each() -> None:
    d = doc(
        stage("a", task("t", skip_if=over(9)), task("u")),
        stage("b", task("v"), after=["a"], run_if=over(5)),
    )
    assert ids(d, "skip", "stage") == [
        "skip:t:skipped",
        "skip:t:done",
        "stage:main:b:runs",
        "stage:main:b:skipped",
    ]
    run = Run("main", [], ways=["t_skip:1", "run_b:0"])
    assert taken(d, run) == ["skip:t:skipped", "stage:main:b:runs"]


def test_a_send_back_is_a_path_per_target() -> None:
    d = doc(
        stage("s", task("t"), task("u", approval=approval(send_back_to=["t", "u"]))),
        stage("z", task("v", approval=approval()), after=["s"]),
    )
    assert ids(d, "send_back") == ["send_back:u:t", "send_back:u:u", "send_back:v:v"]
    appr = "u__appr_ops_L2"
    assert taken(d, Run("main", [], [(appr, "send_back__t")])) == ["send_back:u:t"]
    assert taken(d, Run("main", [], [("v__appr_ops_L2", "send_back")])) == ["send_back:v:v"]
    script = {p.id: p.script for p in paths(d)}["send_back:u:t"]
    assert (script["steps"][0]["task"], script["steps"][0]["outcome"]) == (appr, "send_back__t")


def test_the_steps_a_watch_adds_and_a_cleanup_have_their_paths() -> None:
    watch = {"key": "w", "when": over(5), "then": {"add_step": task("extra", skip_if=over(9))}}
    d = doc(
        stage("a", task("t"), watch=[watch], cleanup=[task("undo", skip_if=over(9))]),
        stage("b", task("u"), after=["a"]),
        controls={"withdraw": {"who": [ME]}},
    )
    assert ids(d, "skip") == [
        "skip:extra:skipped", "skip:extra:done", "skip:undo:skipped", "skip:undo:done",
    ]  # fmt: skip
    del d["flows"][0]["controls"]  # nothing closes the case any more: no cleanup ever runs
    assert ids(d, "skip") == ["skip:extra:skipped", "skip:extra:done"]
    # issue 552: a button that rejects the case ends it too
    failed = [{"id": "ok", "label": "Ok"}, {"id": "no", "label": "Failed", "to": "@reject"}]
    d["flows"][0]["stages"][1]["tasks"][0]["outcomes"] = failed
    assert "skip:undo:done" in ids(d, "skip")


def test_a_cleanup_step_that_undoes_one_runs_though_its_stage_never_ended() -> None:
    """Issue 525: the only stage closes the case itself: what waits for its end never runs."""
    ends = [{"id": "ok", "label": "Ok"}, {"id": "no", "label": "Close", "to": "@close"}]
    undo = [task("whole", skip_if=over(9)), task("undo", undoes="t", skip_if=over(9))]
    d = doc(stage("a", task("t"), task("u", outcomes=ends), cleanup=undo))
    assert ids(d, "skip") == ["skip:undo:skipped", "skip:undo:done"]


def test_a_cleanup_step_reads_only_what_was_filled_once_the_step_it_undoes_was_done() -> None:
    """Issue 525: the case may close before the stage's later steps filled their fields."""
    d = doc(
        stage("a", task("t", form="now"), task("u", form="after"), cleanup=[task("undo")]),
        stage("b", task("v"), after=["a"]),
        controls={"withdraw": {"who": [ME]}},
    )

    def form(field: str) -> dict[str, Any]:
        return {"sections": [{"key": "s", "title": "S", "rows": [[{"field": field}]]}]}

    d["fields"]["first"] = {"type": "number", "label": "First", "required": True}
    d["forms"] |= {"now": form("first"), "after": form("later")}
    [undo] = d["flows"][0]["stages"][0]["cleanup"]

    def told(field: str) -> list[str]:
        undo["skip_if"] = {"field": field, "op": "gt", "value": 1}
        return [e.message for e in validate(d) if ".cleanup[0]" in e.path]

    assert told("later") == told("first") == []
    undo["undoes"] = "t"
    assert told("first") == []
    assert any("later" in m for m in told("later"))
    # issue 507: nor does a side step wait for the ones after it
    d["flows"][0]["stages"][0]["tasks"][0]["holds_stage"] = False
    assert told("first") == []
    assert any("later" in m for m in told("later"))


def lanes(*steps: Any) -> dict[str, Any]:
    return {"key": "both", "lanes": [[s] for s in steps]}


PAST = [{"id": "ok", "label": "Ok"}, {"id": "later", "label": "Later", "to": "t2"}]
T1, T2 = task("t1"), task("t2")
C1, C2 = task("c1", form="got", undoes="t1"), task("c2", undoes="t2")
LATE = {"due": "P1D", "on_breach": {"after": "P1D", "do": "end_stage", "from": "due"}}


@pytest.mark.parametrize(
    ("steps", "cleanup", "sees"),
    [
        ([T1, T2], [C1, C2], True),
        ([lanes(T1, task("x")), T2], [C1, C2], True),  # after both lanes
        ([T1, T2], [C1, C1 | {"id": "c3", "form": None, "undoes": "t2"}, C2], True),
        ([T1, T2], [C1, task("c2")], True),  # the whole stage finished: `t1` was done
        ([T1 | {"skip_if": SENIOR}, T2], [C1, C2], False),
        ([T1 | {"outcomes": PAST}, T2], [C1, C2], False),  # a button leads past it
        ([T1 | {"sla": LATE}, T2], [C1, task("c2")], False),  # late, it ends the stage undone
        ([lanes(T1, T2)], [C1, C2], False),
        ([T1, T2], [C1 | {"skip_if": SENIOR}, C2], False),
        ([T1, T2], [C2, C1], False),
        ([T2, T1], [C1, C2], False),  # `t1` may not be done yet
        ([T1, T2], [C1 | {"undoes": None}, C2], False),  # nor the stage finished
    ],
)
def test_a_cleanup_step_reads_what_one_surely_done_before_it_filled(
    steps: list[Any], cleanup: list[Any], sees: bool
) -> None:
    """Issue 525."""
    d = doc(
        stage("a", *steps, cleanup=copy.deepcopy(cleanup)),
        stage("b", task("v"), after=[{"stage": "a", "needs": "ended"}]),
        controls={"withdraw": {"who": [ME]}},
    )
    d["fields"]["refund"] = {"type": "number", "label": "Refund", "required": True}
    rows = [[{"field": "refund"}]]
    d["forms"]["got"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    undo = d["flows"][0]["stages"][0]["cleanup"]
    assert validate(d) == []
    reader = next(c for c in undo if c["id"] == "c2")
    reader["show"] = ["refund"]
    assert (validate(d) == []) is sees
    del reader["show"]
    reader["skip_if"] = {"field": "refund", "op": "gt", "value": 1}
    assert (validate(d) == []) is sees


def test_a_watch_that_ends_the_stage_may_do_so_before_what_a_cleanup_step_undoes() -> None:
    watch = {"key": "w", "when": over(5), "then": {"end_stage": True}}
    for watches, sees in (([], True), ([watch], False)):
        cleanup = [C1, task("c2", show=["later"])]
        d = doc(stage("a", T1, T2, cleanup=cleanup, watch=watches), stage("b", task("v")))
        rows = [[{"field": "later"}]]
        d["forms"]["got"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
        assert any("later" in e.message for e in validate(d)) is not sees


def test_a_conditional_stage_of_a_subflow_is_proved_by_any_flow_using_it() -> None:
    d = doc({"use": "vet", "key": "vetting"})
    d["subflows"] = {"vet": {"name": "Vet", "stages": [stage("a", task("t"), run_if=SENIOR)]}}
    assert ids(d, "stage") == ["stage:subflows.vet:a:runs", "stage:subflows.vet:a:skipped"]
    assert taken(d, Run("main", [], ways=["run_a:1"])) == ["stage:subflows.vet:a:skipped"]
    assert taken(d, Run("other", [], ways=["run_a:1"])) == []


# --- step triggers ------------------------------------------------------------------------------


def triggered(*tasks: Any, outcome: str | None = None, **source: Any) -> dict[str, Any]:
    """`fit` starts after step `sign` of `legal`."""
    ref = {"stage": "legal", "step": "sign"} | ({"outcome": outcome} if outcome else {})
    fit = stage("fit", task("build"), after=[ref], if_not_met="start")
    return doc(stage("legal", *tasks, **source), fit)


OPEN, NOT_MET = "trigger:main:fit:legal:sign:open", "trigger:main:fit:legal:sign:not_met"


def test_a_trigger_has_two_paths_and_the_normal_case_leaves_not_met_unproved() -> None:
    d = triggered(task("sign", skip_if=over(9)), task("file"))
    assert ids(d, "trigger") == [OPEN, NOT_MET]
    normal = Run("main", ["sign", "file", "build"], [("sign", None)], "completed",
                 ways=["sign_skip:0"], triggers=["fit:legal:sign:open"])  # fmt: skip
    proved = taken(d, normal)
    assert OPEN in proved and "flow:main:normal" in proved
    left = [g.message for g in coverage(d, set(proved)) if g.rule == "paths_proved"]
    assert f"path {NOT_MET} isn't simulated on this draft" in left
    assert taken(d, Run("main", [], triggers=["fit:legal:sign:not_met"])) == [NOT_MET]
    assert taken(d, Run("other", [], triggers=["fit:legal:sign:not_met"])) == []


@pytest.mark.parametrize(
    ("tasks", "more", "want"),
    [
        ([task("sign"), task("file")], {}, [OPEN]),  # every case signs
        ([task("sign", skip_if=over(9))], {}, [NOT_MET]),  # the stage's last step
        ([task("sign")], {}, []),
        # a reject that closes the case never starts the other stage; one that ends the stage does
        ([task("sign", approval=approval()), task("file")], {}, [OPEN]),
        ([task("sign", approval=approval(on_reject="end_stage")), task("file")], {},
         [OPEN, NOT_MET]),
        ([task("sign"), task("file")], {"run_if": over(5)}, [OPEN, NOT_MET]),
        ([task("a", outcomes=[{"id": "x", "label": "X"}, {"id": "y", "label": "Y", "to": "file"}]),
          task("sign"), task("file")], {}, [OPEN, NOT_MET]),
        # sent back, a case still signs before it ends
        ([task("a"), task("b", approval=approval(send_back_to="a")), task("sign")], {}, []),
        ([{"key": "p", "lanes": [[task("sign")], [task("file")]]}], {}, [OPEN]),
        ([{"key": "d", "name": "D", "branches": [
            {"label": "Big", "when": over(9), "steps": [task("sign")]}]}], {}, [NOT_MET]),
        # a step no case ever does is never open: after it, beside it, or added by a watch
        ([task("sign"), task("file", skip_if=over(0, "gte"))], {}, []),
        ([{"key": "p", "lanes": [[task("sign")], [task("file", skip_if=over(0, "gte"))]]}], {}, []),
        ([task("sign")], {"watch": [{"key": "w", "when": over(5), "then": {
            "add_step": task("extra", skip_if=over(0, "gte"))}}]}, []),
        ([task("sign")], {"watch": [{"key": "w", "when": over(5), "then": {
            "add_step": task("extra")}}]}, [OPEN]),
    ],
)  # fmt: skip
def test_a_trigger_lists_only_what_its_stage_can_do(
    tasks: list[Any], more: dict[str, Any], want: list[str]
) -> None:
    assert ids(triggered(*tasks, **more), "trigger") == want


def test_a_trigger_on_an_outcome_isnt_met_by_another_button() -> None:
    buttons = [{"id": "signed", "label": "Signed"}, {"id": "later", "label": "Later"}]
    d = triggered(task("sign", outcomes=buttons), task("file"), outcome="signed")
    tid = "trigger:main:fit:legal:sign:signed"
    assert ids(d, "trigger") == [f"{tid}:open", f"{tid}:not_met"]


def test_a_trigger_whose_stage_must_end_first_never_starts_beside_it() -> None:
    ref = {"stage": "legal", "step": "sign"}
    d = doc(
        stage("legal", task("sign", skip_if=over(9)), task("file")),
        stage("mid", task("m"), after=["legal"]),
        stage("fit", task("build"), after=["mid", ref], if_not_met="start"),
    )
    assert ids(d, "trigger") == [NOT_MET]


# --- ways no case can take ----------------------------------------------------------------------


def test_what_the_start_form_always_fills_leaves_no_way_for_the_rest() -> None:
    def pick(when: Any, tid: str) -> dict[str, Any]:
        return {"label": tid, "when": when, "steps": [task(tid)]}

    def size(v: str) -> dict[str, Any]:
        return {"field": "size", "op": "eq", "value": v}

    split = {"key": "d", "name": "D", "branches": [pick(size("s"), "a"), pick(size("l"), "b")],
             "otherwise": [task("c", skip_if=over(9))]}  # fmt: skip
    d = doc(stage("s", split, task("z")))
    assert ids(d, "decision", "skip") == ["decision:main:s:d:0", "decision:main:s:d:1"]
    d["fields"]["size"]["required"] = False  # now it may be empty
    assert ids(d, "decision", "skip") == [
        "decision:main:s:d:0", "decision:main:s:d:1", "decision:main:s:d:otherwise",
        "skip:c:skipped", "skip:c:done",
    ]  # fmt: skip


def test_a_route_an_earlier_one_always_wins_is_no_path() -> None:
    routes = [
        {"when": over(5), "to": "z", "label": "A"},
        {"when": over(9), "to": "z", "label": "B"},
    ]
    assert ids(doc(stage("s", task("t", route=routes), task("u"), task("z"))), "route") == [
        "route:t:0",
        "route:t:otherwise",
    ]


def test_a_rule_inside_a_branch_that_already_answers_it_has_one_side() -> None:
    inner = task("t", skip_if=over(50))
    branch = {"label": "Big", "when": over(100), "steps": [inner]}
    d = doc(stage("s", {"key": "d", "name": "D", "branches": [branch]}, task("z")))
    assert ids(d, "skip") == ["skip:t:skipped"]
    # once a step in between may change the amount, both are possible again
    branch["steps"] = [task("edit", form="start"), inner]
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]


def test_the_fields_own_limits_and_the_starters_level_count() -> None:
    d = doc(stage("s", task("t", skip_if=over(0, "gte")), task("z")))
    assert ids(d, "skip") == ["skip:t:skipped"]  # required, and never under 0
    [key] = [k for k, f in d["fields"].items() if "validate" in f]
    d["fields"]["least"] = {"type": "number", "label": "Least", "required": True}
    d["forms"]["start"]["sections"][0]["rows"].append([{"field": "least"}])
    d["fields"][key]["validate"] = {"min": {"field": "least"}}  # issue 480: not known here
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]
    d["fields"][key]["validate"] = {"min": 0}
    d = doc(stage("s", task("t", skip_if=SENIOR), task("z")))
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]
    d["flows"][0]["start"]["performers"] = [{"department": "ops", "level": 2, "or_above": True}]
    assert ids(d, "skip") == ["skip:t:skipped"]
    for f in d["fields"].values():
        f["required"] = False
    d["flows"][0]["schedule"] = {"every": "P1M"}  # started by itself: it has no such level
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]


def test_an_answer_a_field_doesnt_accept_is_no_way_through() -> None:
    """Issue 479: KYC must be Yes, so no case can go the way of a No and none need prove it."""
    options = [{"id": i, "label": i} for i in ("a", "b", "c")]
    ticked = {"field": "ok", "op": "contains", "value": "a"}
    accepts: list[tuple[dict[str, Any], list[str], dict[str, Any]]] = [
        ({"type": "yes_no"}, ["yes"], {"field": "ok", "op": "is_false"}),
        ({"type": "select", "options": options}, ["a", "b"],
         {"field": "ok", "op": "eq", "value": "c"}),
        ({"type": "multi_select", "options": options}, ["a"], {"not": ticked}),
        ({"type": "checklist", "options": options}, ["yes"], {"not": ticked}),
    ]  # fmt: skip
    for field, must, rule in accepts:
        d = doc(stage("s", task("t", skip_if=rule), task("z")))
        d["fields"]["ok"] = {"label": "OK", "required": True, **field}
        d["forms"]["start"]["sections"][0]["rows"].append([{"field": "ok"}])
        assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"], field
        d["fields"]["ok"]["validate"] = {"must_be": must}
        assert ids(d, "skip") == ["skip:t:done"], field


def test_a_repeated_answer_counts_once() -> None:
    """Greptile on #611: Yes given twice still asks for a Yes on every item."""
    boxes = {"type": "checklist", "label": "C", "required": True}
    boxes["options"] = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
    has_a = {"field": "ok", "op": "contains", "value": "a"}
    both = ["skip:t:skipped", "skip:t:done"]
    for when, must, found in (
        (has_a, ["yes"], ["skip:t:skipped"]),
        (has_a, ["yes", "yes"], ["skip:t:skipped"]),
        ({"field": "ok", "op": "is_empty"}, ["yes", "yes"], ["skip:t:done"]),
        (has_a, ["yes", "no"], both),
        (has_a, ["no", "yes", "yes"], both),
    ):
        d = doc(stage("s", task("t", skip_if=when), task("z")))
        d["fields"]["ok"] = {**boxes, "validate": {"must_be": must}}
        d["forms"]["start"]["sections"][0]["rows"].append([{"field": "ok"}])
        assert ids(d, "skip") == found, (when, must)


def test_a_checklist_nobody_may_tick_never_holds_an_item() -> None:
    """Issue 479: only a `yes` ticks an item, so with `no` and `na` alone none ever is, and the
    checklist reads as empty."""
    boxes = {"type": "checklist", "label": "C", "required": True}
    boxes["options"] = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
    has_a = {"field": "ok", "op": "contains", "value": "a"}
    for when, must, found in (
        (has_a, ["no", "na"], ["skip:t:done"]),
        (has_a, ["yes", "no"], ["skip:t:skipped", "skip:t:done"]),
        ({"field": "ok", "op": "is_empty"}, ["no"], ["skip:t:skipped"]),
    ):
        d = doc(stage("s", task("t", skip_if=when), task("z")))
        d["fields"]["ok"] = {**boxes, "validate": {"must_be": must}}
        d["forms"]["start"]["sections"][0]["rows"].append([{"field": "ok"}])
        assert ids(d, "skip") == found, must


def test_fields_compared_with_each_other_can_be_equal_or_in_any_order() -> None:
    """Their limits differ, so neither's own values say what both can hold."""

    def routed(fields: dict[str, Any], *whens: Any) -> list[str]:
        d = doc(stage("s", task("t", route=[{"when": w, "to": "z", "label": "A"} for w in whens]),
                      task("u"), task("z")))  # fmt: skip
        d["fields"] |= {k: {"label": k, "required": True, **f} for k, f in fields.items()}
        rows = d["forms"]["start"]["sections"][0]["rows"]
        rows += [[{"field": k}] for k in fields]
        return ids(d, "route")

    def than(a: str, op: str, b: Any) -> dict[str, Any]:
        return {"field": a, "op": op, "value": {"field": b} if isinstance(b, str) else b}

    wide = {"type": "number", "validate": {"min": 0, "max": 100}}
    narrow = {"type": "number", "validate": {"min": 40, "max": 60}}
    pair = {"na": wide, "nb": narrow}
    for op in ("eq", "ne", "gt", "lt"):
        assert routed(pair, than("na", op, "nb")) == ["route:t:0", "route:t:otherwise"], op
    apart = pair | {"nb": {"type": "number", "validate": {"min": 101}}}
    assert routed(apart, than("na", "gte", "nb")) == ["route:t:otherwise"]  # still ruled out
    # each below the next, all of them between two limits
    four = dict.fromkeys(("na", "nb", "nc", "nd"), narrow)
    up = {"all": [than("na", "lt", "nb"), than("nb", "lt", "nc"), than("nc", "lt", "nd"),
                  than("na", "gt", 50)]}  # fmt: skip
    assert "route:t:0" in routed(four, up)
    dates = dict.fromkeys(("na", "nb", "nc"), {"type": "date"})
    before = {"all": [than("na", "before", "nb"), than("nb", "before", "nc"),
                      {"field": "nc", "op": "before", "value": "2026-06-01"}]}  # fmt: skip
    assert "route:t:0" in routed(dates, before)


def test_choices_compared_with_each_other_can_be_the_same_or_differ() -> None:
    """Issue 491: fixed options, and a list's rows, which no rule names."""
    fixed = {"type": "select", "options": [{"id": i, "label": i} for i in ("a", "b")]}
    rows = {"type": "select", "options_from": {"list": "models", "label": "name"}}

    def than(a: str, op: str, b: str) -> dict[str, Any]:
        return {"field": a, "op": op, "value": {"field": b}}

    def routed(choice: dict[str, Any], when: Any) -> list[str]:
        route = [{"when": when, "to": "z", "label": "A"}]
        d = doc(stage("s", task("t", route=route), task("u"), task("z")))
        cols = [{"key": "name", "label": "Name", "type": "text"}]
        d["lists"] = [{"key": "models", "label": "Models", "columns": cols}]
        d["fields"] |= {k: {"label": k, "required": True, **choice} for k in ("na", "nb", "nc")}
        d["forms"]["start"]["sections"][0]["rows"] += [[{"field": k}] for k in ("na", "nb", "nc")]
        return ids(d, "route")

    for choice in (fixed, rows):
        for op in ("eq", "ne"):
            assert routed(choice, than("na", op, "nb")) == ["route:t:0", "route:t:otherwise"], op
    # each of three its own: a list may have that many rows, two options can't
    apart = {"all": [than("na", "ne", "nb"), than("nb", "ne", "nc"), than("na", "ne", "nc")]}
    assert "route:t:0" in routed(rows, apart)
    assert routed(fixed, apart) == ["route:t:otherwise"]


def test_a_required_checklist_with_nothing_ticked_is_empty() -> None:
    d = doc(stage("s", task("t", skip_if={"field": "kit", "op": "is_empty"}), task("u")))
    options = [{"id": "keys", "label": "Keys"}, {"id": "meter", "label": "Meter"}]
    kit = {"type": "checklist", "label": "Kit", "required": True, "options": options}
    d["fields"]["kit"] = kit
    d["forms"]["start"]["sections"][0]["rows"].append([{"field": "kit"}])
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]
    d["fields"]["kit"] = kit | {"type": "multi_select"}  # a required one has an item
    assert ids(d, "skip") == ["skip:t:done"]


def test_an_outcome_that_closes_the_case_is_never_read_later() -> None:
    buttons = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No", "to": "@close"}]
    said = {"outcome": {"task": "ask", "is": "yes"}}
    d = doc(stage("s", task("ask", outcomes=buttons), task("t", skip_if=said), task("z")))
    assert ids(d, "skip") == ["skip:t:skipped"]
    buttons.append({"id": "maybe", "label": "Maybe"})
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]


def test_a_stage_that_cant_be_rejected_never_runs_its_rejected_branch() -> None:
    gone = {"stage": "a", "is": "rejected"}
    d = doc(
        stage("a", task("t", approval=approval())),
        stage("b", task("u", outcomes=[{"id": "x", "label": "X", "to": "@close"}]),
              after=[{"stage": "a", "needs": "ended"}], run_if=gone),
    )  # fmt: skip
    assert ids(d, "stage", "outcome") == ["stage:main:b:skipped"]
    d["flows"][0]["stages"][0]["tasks"][0]["approval"]["on_reject"] = "end_stage"
    assert ids(d, "stage", "outcome") == [
        "stage:main:b:runs", "stage:main:b:skipped", "outcome:u:x",
    ]  # fmt: skip


def test_a_watch_of_a_stage_that_never_runs_ends_nothing() -> None:
    ends = {"key": "w", "when": over(5), "then": {"end_stage": True}}
    d = doc(
        stage("a", task("t"), run_if=over(0, "lt"), watch=[ends]),
        stage(
            "b",
            task("u"),
            after=[{"stage": "a", "needs": "ended"}],
            run_if={"stage": "a", "is": "rejected"},
        ),
    )
    assert ids(d, "stage") == ["stage:main:a:skipped", "stage:main:b:skipped"]
    d["flows"][0]["stages"][0]["run_if"] = over(5)
    assert "stage:main:b:runs" in ids(d, "stage")


def test_a_text_that_holds_another_without_being_it_is_tried() -> None:
    def note(op: str, v: Any) -> dict[str, Any]:
        return {"field": "note", "op": op, "value": v}

    both = {"all": [note("contains", "foo"), note("ne", "foo")]}
    d = doc(stage("s", task("t", skip_if=both), task("z")))
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]
    never = {"all": [note("eq", "foo"), {"not": note("contains", "fo")}]}
    d = doc(stage("s", task("t", skip_if=never), task("z")))
    assert ids(d, "skip") == ["skip:t:done"]
    # two texts compared with each other: may differ, though the rule names no text
    d = doc(stage("s", task("t", skip_if=note("ne", {"field": "title"})), task("z")))
    assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]


def test_more_groups_than_it_tries_are_never_listed_out() -> None:
    """4 ** 12 of them would fill the memory before the first is tried."""
    keys = [f"d{i}" for i in range(12)]
    rule = {"any": [{"initiator_at_least": {"department": k, "level": 2}} for k in keys]}
    d = doc(stage("s", task("t", skip_if=rule), task("z")))
    levels = d["org"]["departments"][0]["levels"]
    d["org"]["departments"] += [{"key": k, "name": k, "levels": levels} for k in keys]
    tracemalloc.start()
    try:
        assert ids(d, "skip") == ["skip:t:skipped", "skip:t:done"]
        assert tracemalloc.get_traced_memory()[1] < 50_000_000
    finally:
        tracemalloc.stop()


def test_an_approval_no_button_leads_to_has_no_paths() -> None:
    buttons = [{"id": "a", "label": "A", "to": "z"}, {"id": "b", "label": "B", "to": "@close"}]
    d = doc(stage("s", task("t", outcomes=buttons, approval=approval()), task("z")))
    assert ids(d, "reject", "send_back") == []


def test_what_it_cant_decide_stays_listed() -> None:
    many = {"any": [{"field": f"f{i}", "op": "is_true"} for i in range(12)]}
    d = doc(stage("s", task("t", form="yn"), task("u", skip_if=many), task("z")))
    d["fields"] |= {f"f{i}": {"type": "yes_no", "label": "F"} for i in range(12)}
    rows = [[{"field": f"f{i}"}] for i in range(12)]
    d["forms"]["yn"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    assert ids(d, "skip") == ["skip:u:skipped", "skip:u:done"]
    broken = copy.deepcopy(d)
    del broken["org"]
    assert "skip:u:done" in [p.id for p in paths(broken)]


def test_a_draft_with_none_of_these_keeps_the_ids_it_had() -> None:
    """Proofs already recorded name paths by id: a kind added beside them renames none."""
    lanes = {"key": "p", "lanes": [[task("a")], [task("b")]]}
    d = doc(stage("s", lanes, task("t", approval=approval())))
    assert set(ids(d)) - set(ids(d, "send_back")) == {
        "flow:main:normal", "lane:main:s:p:0", "lane:main:s:p:1", "reject:t:reject_case",
    }  # fmt: skip


# --- issue 520: a stage's target against its steps' deadlines -------------------------------------


def due(days: str, count: str = "working") -> dict[str, Any]:
    return {"due": days, "count": count}


def tight(d: dict[str, Any]) -> list[tuple[str, str]]:
    from zm_schema import validate
    from zm_schema.reach import tight_targets

    assert validate(d) == [], "the test's draft must be a valid one"
    found = tight_targets(WorkflowV1.model_validate(d))
    return [(e.path, e.message.split("add up to ")[1].split(":")[0]) for e in found]


def test_steps_of_3_and_4_working_days_in_a_row_are_too_long_for_a_5_day_target() -> None:
    steps = [task("a", sla=due("P3D")), task("b", sla=due("P4D"))]
    d = doc(stage("s", *steps, sla_days=5, sla_count="working"))
    assert tight(d) == [
        ("flows[0].stages[0].sla_days", "7 working days, more than the 5 the stage may take")
    ]
    # a calendar target: 7 working days of a week with a Sunday off take 8.2 days
    calendar = stage("s", *steps, sla_days=8)
    assert [m.split(",")[0] for _, m in tight(doc(calendar))] == ["8.2 days"]
    assert tight(doc(calendar | {"sla_days": 9})) == []
    assert tight(doc(stage("s", *steps, sla_days=7, sla_count="working"))) == []
    assert tight(doc(stage("s", *steps))) == []  # no target


def test_only_the_longest_way_through_a_stage_counts_and_no_way_back() -> None:
    lanes = {"key": "both", "lanes": [[task("a", sla=due("P3D"))], [task("b", sla=due("P4D"))]]}
    assert tight(doc(stage("s", lanes, sla_days=4, sla_count="working"))) == []
    chain = [
        {"approver": {"department": "ops", "level": 2}},
        {"approver": {"department": "ops", "level": 3}, "sla": due("P2D", "calendar")},
    ]
    back = task(
        "z",
        sla=due("P1D", "calendar"),
        approval={"chain": chain, "sla": due("PT12H", "calendar"), "send_back_to": "a"},
    )
    # `yes` jumps past `long`; z is a day, its approvals half a day and two, and it may go back to a
    outcomes = [{"id": "yes", "label": "Yes", "to": "z"}, {"id": "no", "label": "No", "to": "@end"}]
    first = task("a", sla=due("P1D", "calendar"), outcomes=outcomes)
    wait = {"id": "w", "name": "Wait", "wait": {"after": "P1D"}}
    jump = stage("s", first, task("long", sla=due("P9D")), back, wait, sla_days=5)
    assert [m.split(",")[0] for _, m in tight(doc(jump))] == ["5.5 days"]
    assert tight(doc(jump | {"sla_days": 6})) == []


def test_steps_in_lanes_that_wait_for_each_other_take_their_time_one_after_the_other() -> None:
    """Greptile on #635: b waits for a (issue 548), whatever lane it is in."""

    def lanes(after: list[Any]) -> list[tuple[str, str]]:
        steps = [task("a", sla=due("P3D")), task("b", sla=due("P4D"), after=after)]
        both = {"key": "both", "lanes": [[steps[0]], [steps[1]], [task("c", sla=due("P2D"))]]}
        return tight(doc(stage("s", both, sla_days=5, sla_count="working")))

    a, c = ({"stage": "s", "step": x} for x in "ac")
    assert [m.split(",")[0] for _, m in lanes([a])] == ["7 working days"]
    assert lanes([]) == []
    # the first of the two is enough, or both are needed
    assert [m.split(",")[0] for _, m in lanes([{"any": [a, c]}])] == ["6 working days"]
    assert [m.split(",")[0] for _, m in lanes([{"any": [a, c], "at_least": 2}])] == [
        "7 working days"
    ]


def test_a_step_the_stage_doesnt_wait_for_takes_none_of_its_time() -> None:
    """Greptile on #635 (issue 507)."""
    side = task("side", sla=due("P10D"), holds_stage=False)
    d = stage("s", side, task("a", sla=due("P1D")), sla_days=5, sla_count="working")
    assert tight(doc(d)) == []
    assert tight(doc(d | {"sla_days": 1})) == []


def test_a_step_repeated_one_item_at_a_time_counts_for_each_option_of_its_list() -> None:
    """0advia's case on #635: 3 options, 2 working days each, a 5-day target."""
    options = [{"id": x, "label": x} for x in "abc"]
    areas = {"type": "multi_select", "label": "Areas", "required": True, "options": options}

    def each(target: int, order: str = "sequential", areas: dict[str, Any] = areas) -> Any:
        steps = [task("check", sla=due("P2D"))]
        block = {"key": "all", "for_each": "areas", "order": order, "steps": steps}
        d = doc(stage("s", block, sla_days=target, sla_count="working"))
        d["fields"]["areas"] = areas
        d["forms"]["start"]["sections"][0]["rows"].append([{"field": "areas"}])
        return d

    assert [m.split(",")[0] for _, m in tight(each(5))] == ["6 working days"]
    assert tight(each(6)) == []
    assert tight(each(5, "parallel")) == []  # all at once

    # rows people add themselves: how many isn't known, and a warning says so
    rows = {"type": "line_items", "label": "Areas"}
    from zm_schema.reach import tight_targets

    assert tight(each(2, areas=rows)) == []
    [found] = tight_targets(WorkflowV1.model_validate(each(1, areas=rows)))
    assert "add up to 2 working days" in found.message
    assert "for each of 'areas' are counted once" in found.message
    [known] = tight_targets(WorkflowV1.model_validate(each(5)))
    assert "counted once" not in known.message


# --- a route back no case gets out of (issue 487) -------------------------------------------------


def endless(d: dict[str, Any]) -> list[str]:
    from zm_schema import validate

    found = validate(d)
    assert all("sent back every time" in e.message for e in found), found
    return [e.path for e in found]


def back(when: Any, to: str = "a") -> list[dict[str, Any]]:
    return [{"when": when, "to": to, "label": "Again"}]


ROUTE = "flows[0].stages[0].tasks[{}].route[{}].to"


@pytest.mark.parametrize(
    ("ends", "result"),
    [
        ({"route": [{"when": over(9), "to": "@reject_stage", "label": "Dear"}]}, "rejected"),
        ({"route": [{"when": over(9), "to": "@end", "label": "Dear"}]}, "completed"),
        ({"outcomes": [{"id": "no", "label": "No", "to": "@reject_stage"}]}, "rejected"),
    ],
)
def test_a_stage_ends_as_what_ends_it_says(ends: dict[str, Any], result: str) -> None:
    """Issue 552: B only runs for one result of A; a case that A ended with the other never gets to
    its route back."""
    for runs_if in ("rejected", "completed"):
        a = stage("a", task("a1", **ends), *([task("a2")] if "route" in ends else []))
        after = [{"stage": "a", "needs": "ended"}]
        gate = {"run_if": {"stage": "a", "is": runs_if}, "after": after}
        d = doc(a, stage("b", task("b1"), task("b2", route=back(over(9), "b1")), **gate))
        want = [ROUTE.replace("stages[0]", "stages[1]").format(1, 0)] if runs_if == result else []
        assert endless(d) == want, runs_if


def test_a_route_back_must_read_what_the_loop_changes() -> None:
    """`amount` is filled on the start form, `later` by the form `more`."""
    later = {"field": "later", "op": "gt", "value": 9}
    d = doc(stage("s", task("a"), task("t", route=back(over(9))), task("z")))
    assert endless(d) == [ROUTE.format(1, 0)]
    assert endless(doc(stage("s", task("t", route=back(over(9), "t")), task("z")))) == [
        ROUTE.format(0, 0)
    ]
    # a step of the loop fills it again: the first one, or the one that routes
    assert endless(doc(stage("s", task("a", form="more"), task("t", route=back(later))))) == []
    assert endless(doc(stage("s", task("a"), task("t", form="more", route=back(later))))) == []
    # filled before the loop only
    d = doc(stage("s", task("b", form="more"), task("a"), task("t", route=back(later))))
    assert endless(d) == [ROUTE.format(2, 0)]
    # on: a way forward is no loop
    assert endless(doc(stage("s", task("t", route=back(over(9), "z")), task("a"), task("z")))) == []


def test_an_earlier_route_that_changes_ends_the_loop_a_later_one_does_not() -> None:
    later = {"when": {"field": "later", "op": "gt", "value": 9}, "to": "z", "label": "On"}
    north = back(over(9))[0]
    steps = [task("a", form="more"), task("z")]
    d = doc(stage("s", steps[0], task("t", route=[later, north]), task("u"), steps[1]))
    assert endless(d) == []
    d = doc(stage("s", steps[0], task("t", route=[north, later]), task("u"), steps[1]))
    assert endless(d) == [ROUTE.format(1, 0)]


def test_a_loop_behind_rules_on_many_fields_is_left_undecided() -> None:
    """Greptile on #612: five values each of twelve fields would take hours to try."""
    d = doc(stage("s", task("a"), task("t", route=back(over(9))), task("z")))
    keys = [f"n{i}" for i in range(12)]
    d["fields"] |= {k: {"type": "number", "label": k, "required": True} for k in keys}
    d["forms"]["start"]["sections"][0]["rows"] += [[{"field": k}] for k in keys]
    assert endless(d) == [ROUTE.format(1, 0)]
    every = {"all": [{"field": k, "op": "gte", "value": 0} for k in keys]}
    branch = {"when": every, "label": "All", "steps": [task("b")]}
    choice = {"key": "d", "name": "D", "branches": [branch]}
    d["flows"][0]["stages"][0]["tasks"].insert(0, choice)
    assert endless(d) == []


def test_a_loop_that_reads_a_percent_another_field_limits() -> None:
    """Issue 480 beside 487: the limit isn't known here, and the check goes on without it."""
    d = doc(stage("s", task("a"), task("t", route=back(over(9) | {"field": "share"})), task("z")))
    limit = {"max": {"field": "amount"}}
    share = {"type": "percent", "label": "Share", "required": True, "validate": limit}
    d["fields"]["share"] = share
    d["forms"]["start"]["sections"][0]["rows"].append([{"field": "share"}])
    assert endless(d) == [ROUTE.format(1, 0)]


def test_another_way_out_of_the_loop_is_enough() -> None:
    """A button past the step that routes, or a branch or skip rule that reads a new answer. To
    close the case is no way out: it never gets on."""
    route = back(over(9))
    ok = {"id": "ok", "label": "OK"}

    def with_button(to: str) -> dict[str, Any]:
        a = task("a", outcomes=[ok, {"id": "x", "label": "X", "to": to}])
        return doc(stage("s", a, task("t", route=route), task("z")))

    assert endless(with_button("z")) == []
    assert endless(with_button("@end")) == []
    assert endless(with_button("@close")) == [ROUTE.format(1, 0)]
    # a button whose own route leads out (issue 496): whoever chooses it may do so the next time
    leads = [{"label": "Out", "outcome": "x", "when": over(5), "to": "z"}]
    a = task("a", outcomes=[ok, {"id": "x", "label": "X"}], route=leads)
    assert endless(doc(stage("s", a, task("t", route=route), task("z")))) == []
    again = {"outcome": {"task": "a", "is": "no"}}
    a = task("a", outcomes=[ok, {"id": "no", "label": "No"}])
    assert endless(doc(stage("s", a, task("t", skip_if=again, route=route), task("z")))) == []
    d = doc(stage("s", a, task("t", skip_if=over(99), route=route), task("z")))
    assert endless(d) == [ROUTE.format(1, 0)]  # the skip rule's answer never changes either
    choice = {
        "key": "d",
        "name": "D",
        "branches": [{"when": again, "label": "No", "steps": [task("t", route=route)]}],
    }
    assert endless(doc(stage("s", a, choice, task("z")))) == []


def test_the_deadline_of_the_step_that_routes_is_a_way_out() -> None:
    """Greptile on #612: left open until it is late, the stage ends, and the case goes on."""

    def late(do: str, *before: Any, **breach: Any) -> list[str]:
        sla = {"due": "P5D", "on_breach": {"do": do, "after": "PT0S", **breach}}
        t = task("t", route=back(over(9)), sla=sla)
        return endless(doc(stage("s", *before, task("a"), t, task("z"))))

    yes = [ROUTE.format(1, 0)]
    assert late("end_stage") == []
    assert late("close_case") == late("reject_case") == yes  # never gets on
    assert late("send_back", to="a") == yes  # round again
    # back to a step before the loop: only round again too, unless that one changes something
    yes = [ROUTE.format(2, 0)]
    assert late("send_back", task("b"), to="b") == yes
    d = doc(stage("s", task("b"), task("a"), task("t"), task("z")))
    form = copy.deepcopy(d["forms"]["start"])
    sla = {"due": "P5D", "on_breach": {"do": "send_back", "after": "PT0S", "to": "b"}}
    d["flows"][0]["stages"][0]["tasks"][2] |= {"route": back(over(9)), "sla": sla}
    assert endless(d) == yes
    d["forms"]["again"] = form
    d["flows"][0]["stages"][0]["tasks"][0]["form"] = "again"
    assert endless(d) == []
    out = [{"id": "on", "label": "On"}, {"id": "out", "label": "Out", "to": "z"}]
    assert late("send_back", task("b", outcomes=out), to="b") == []


def test_a_route_that_ends_the_stage_is_a_way_out_one_that_ends_the_case_is_none() -> None:
    """Issue 495: as a button's `@end`, `@close` and `@reject`."""
    later = {"field": "later", "op": "gt", "value": 9}

    def on_the_way(when: Any, to: str) -> list[str]:
        a = task("a", form="more", route=[{"when": when, "to": to, "label": "Out"}])
        return endless(doc(stage("s", a, task("t", route=back(over(9))), task("z"))))

    yes = [ROUTE.format(1, 0)]
    assert on_the_way(later, "@end") == []
    assert on_the_way(later, "@close") == on_the_way(later, "@reject") == yes
    for to in ("@end", "@close", "@reject"):  # its answer never changes
        assert on_the_way(over(99), to) == yes
        assert on_the_way(over(5), to) == []  # the case ends before it is sent back
        # the same for one tried before the route back
        for when, found in ((over(99), [ROUTE.format(1, 1)]), (over(5), [])):
            first = {"when": when, "to": to, "label": "Out"}
            t = task("t", route=[first, *back(over(9))])
            assert endless(doc(stage("s", task("a"), t, task("z")))) == found


def test_what_runs_beside_the_loop_may_end_it() -> None:
    """Another stage at the same time, or another lane, fills what the rule waits for."""
    wait = {"field": "later", "op": "gt", "value": 9}
    loop = [task("a"), task("t", route=back(wait))]
    other = stage("o", task("f", form="more"), after=["b"])
    d = doc(stage("s", *loop, after=["b"]), other, stage("b", task("g", form="more")))
    assert endless(d) == []
    d["flows"][0]["stages"][1]["after"] = ["s"]  # after the loop: too late
    assert endless(d) == [ROUTE.format(1, 0)]
    lanes = {"key": "p", "lanes": [loop, [task("f", form="more")]]}
    assert endless(doc(stage("s", task("g", form="more"), lanes, task("z")))) == []


def test_a_route_no_case_takes_is_no_loop() -> None:
    """Greptile on #612: the start form asks for 0 or more, so nothing is ever sent back."""
    d = doc(stage("s", task("a"), task("t", route=back(over(0, "lt"))), task("z")))
    assert endless(d) == []
    d["fields"]["amount"] = {"type": "number", "label": "Amount", "required": True}
    assert endless(d) == [ROUTE.format(1, 0)]


def test_a_loop_is_only_one_when_some_case_can_go_round_it_for_good() -> None:
    """An error that stops a publish: when no case is found that goes round, it isn't said."""
    big, small = over(9), over(5, "lte")
    on = {"when": small, "to": "t", "label": "Small"}
    loop = [task("a"), task("t", route=back(big)), task("z")]
    assert endless(doc(stage("s", *loop))) == [ROUTE.format(1, 0)]
    # only a small amount gets to `t`, and only a big one is sent back
    other = {"when": over(5), "to": "z", "label": "Big"}
    assert endless(doc(stage("s", task("a", route=[other]), *loop[1:]))) == []
    d = doc(stage("s", task("a", route=[on, other]), *loop[1:]))
    assert endless(d) == []
    # a big one never leaves the stage before
    closes = {"key": "w", "when": over(5), "then": {"close_case": True}}
    d = doc(stage("b", task("f"), watch=[closes]), stage("s", *loop, after=["b"]))
    assert endless(d) == []
    d["flows"][0]["stages"][0]["watch"][0]["when"] = over(50)
    assert endless(d) == ["flows[0].stages[1].tasks[1].route[0].to"]
    # or its result keeps a big one out of this one
    d["flows"][0]["stages"][0] |= {"watch": [], "run_if": big}
    d["flows"][0]["stages"][1]["after"] = [{"stage": "b", "needs": "ended"}]
    d["flows"][0]["stages"][1]["run_if"] = {"stage": "b", "is": "skipped"}
    assert endless(d) == []
    d["flows"][0]["stages"][1]["run_if"]["is"] = "completed"
    assert endless(d) == ["flows[0].stages[1].tasks[1].route[0].to"]
    # sent back, it takes a way out that was not on its way there
    out = task("a", route=[{"when": big, "to": "z", "label": "Out"}])
    first = task("f", route=[{"when": over(0, "gte"), "to": "t", "label": "On"}])
    assert endless(doc(stage("s", first, out, *loop[1:]))) == []
    out["route"][0]["when"] = over(99)
    assert endless(doc(stage("s", first, out, *loop[1:]))) == [ROUTE.format(2, 0)]
    # a watch on the same amount ends it at once
    for then in ({"end_stage": True}, {"close_case": True}):
        watch = [{"key": "w", "when": over(5), "then": then}]
        assert endless(doc(stage("s", *loop, watch=watch))) == []


def test_a_loop_is_found_whatever_its_stage_waits_for() -> None:
    """0advia on #612: with an `any` (issue 547) the check gave up, as if there were no loop."""
    loop = [task("a"), task("t", route=back(over(9))), task("z")]
    before = [stage(k, task(f"in_{k}")) for k in ("p", "q", "r")]
    yes = ["flows[0].stages[3].tasks[1].route[0].to"]
    step = {"stage": "q", "step": "in_q"}
    for after in (
        ["p"],
        [step],
        [{"any": ["p", "q"]}],
        [{"any": ["p", step, "r"], "at_least": 2}],
        ["r", {"any": ["p", step]}],
    ):
        assert endless(doc(*before, stage("s", *loop, after=after))) == yes, after
        # a step of the loop, or the one that routes, may wait too (issue 548)
        for n in (0, 1):
            steps = copy.deepcopy(loop)
            for how in ({}, {"if_not_met": "skip"}):
                steps[n] |= {"after": after, **how}
                assert endless(doc(*before, stage("s", *steps))) == yes, (n, after, how)
    # one of them may fill what the rule reads while the case goes round
    later = {"field": "later", "op": "gt", "value": 9}
    loop[1]["route"] = back(later)
    before[1]["tasks"][0]["form"] = "more"
    assert endless(doc(*before, stage("s", *loop, after=[{"any": ["p", "q"]}]))) == []


def test_a_case_whose_trigger_fails_gets_to_no_loop() -> None:
    """Only a small amount runs `b`, and only a big one is sent back in what waits for it."""
    small = stage("b", task("f"), run_if=over(5, "lte"))
    loop = [task("a"), task("t", route=back(over(9))), task("z")]
    yes = "flows[0].stages[{}].tasks[1].route[0].to"
    other = stage("o", task("g"), run_if=over(5, "lte"))
    for after, stages in ((["b"], [small]), ([{"any": ["b", "o"]}], [small, other])):
        n = len(stages)
        for how, found in (("skip", []), ({"reason": "No"}, []), ("start", [yes.format(n)])):
            d = doc(*stages, stage("s", *loop, after=after, if_not_met=how))
            assert endless(d) == found, (after, how)
        # the same for a step on the way there: skipped, it isn't done, and the case goes on
        steps = [task("a", after=after, if_not_met="skip"), *loop[1:]]
        d = doc(*stages, stage("s", *steps, after=[{"stage": "b", "needs": "ended"}]))
        assert endless(d) == ([yes.format(n)] if n == 1 else [])


def test_a_step_whose_trigger_cannot_fail_is_not_skipped() -> None:
    """`x` lets no big amount on to the loop."""
    out = [{"when": over(9), "to": "z", "label": "Out"}]
    x = task("x", after=["b"], if_not_met="skip", route=out)
    loop = [task("a"), task("t", route=back(over(9))), task("z")]
    assert endless(doc(stage("b", task("f")), stage("s", x, *loop))) == []


def test_what_a_step_waits_for_is_not_taken_as_still_empty() -> None:
    """Once `a` opens, `o` has filled `later` with less than 5, or closed the case."""
    small = {"when": {"field": "later", "op": "lt", "value": 5}, "label": "Small"}
    waits = task("a", after=[{"stage": "o", "step": "m"}], route=[{**small, "to": "z"}])
    d = doc(
        stage(
            "o",
            task("f", form="more", route=[{**small, "to": "m"}]),
            task("y", outcomes=[{"id": "stop", "label": "Stop", "to": "@close"}]),
            task("m"),
        ),
        stage("s", waits, task("b"), task("t", route=back(over(9), "b")), task("z")),
    )
    assert endless(d) == []


def test_a_mistake_in_the_loop_check_is_no_missing_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from zm_schema import reach

    d = doc(stage("s", task("a"), task("t", route=back(over(9))), task("z")))

    def broken(*_: Any) -> Any:
        raise TypeError("a mistake")

    monkeypatch.setattr(reach._Trip, "_next", broken)
    with pytest.raises(TypeError, match="a mistake"):
        endless(d)


def test_a_loop_on_an_answer_no_form_takes_is_left_alone() -> None:
    from zm_schema import validate

    def draft(when: Any, **field: Any) -> dict[str, Any]:
        d = doc(stage("s", task("a"), task("t", route=back(when)), task("z")))
        d["fields"]["xx"] = {"label": "X", "required": True, **field}
        d["forms"]["start"]["sections"][0]["rows"].append([{"field": "xx"}])
        return d

    yes = [ROUTE.format(1, 0)]
    rate = {"field": "xx", "op": "gt", "value": 100}
    assert endless(draft(rate, type="percent")) == []
    assert endless(draft({**rate, "value": 90}, type="percent")) == yes
    code = {"field": "xx", "op": "eq", "value": "abc"}
    assert endless(draft(code, type="text", validate={"pattern": "[A-Z]+"})) == []
    for bad in ("[", "(a+)+b"):  # validation names it: it neither stops this check nor holds it up
        slow = {**code, "value": "a" * 40}
        found = validate(draft(slow, type="text", validate={"pattern": bad}))
        assert [e.path for e in found] == ["fields.xx.validate.pattern"]
    assert endless(draft(code, type="text")) == yes
    options = [{"id": "a", "label": "A"}]
    no_a = {"not": {"field": "xx", "op": "contains", "value": "a"}}
    assert endless(draft(no_a, type="multi_select", options=options)) == []
    options = [*options, {"id": "b", "label": "B"}]
    assert endless(draft(no_a, type="multi_select", options=options)) == yes
    # a total can't be followed, nor a field that some cases aren't asked for
    total = {"sum": "xx", "op": "gt", "value": 9}
    assert endless(draft(total, type="line_items")) == []
    asked = {"visible_if": over(5, "lt")}
    assert endless(draft({**rate, "value": 90}, type="percent", **asked)) == []


def test_a_watch_that_ends_the_stage_is_a_way_out() -> None:
    """Greptile on #612: when it reads what the loop fills. To close the case never gets on."""
    later = {"field": "later", "op": "gt", "value": 9}

    def watched(when: Any, **then: Any) -> dict[str, Any]:
        steps = [task("a", form="more"), task("t", route=back(over(9))), task("z")]
        return doc(stage("s", *steps, watch=[{"key": "w", "when": when, "then": then}]))

    assert endless(watched(later, end_stage=True)) == []
    assert endless(watched(later, close_case=True)) == [ROUTE.format(1, 0)]
    assert endless(watched(over(99), end_stage=True)) == [ROUTE.format(1, 0)]


def test_a_rule_table_answers_anew_only_when_an_input_does() -> None:
    table = {
        "name": "Size",
        "inputs": ["later"],
        "outputs": [{"key": "again", "type": "text"}],
        "rows": [
            {"when": [{"op": "gt", "value": 9}], "then": {"again": "yes"}},
            {"when": [{"op": "any"}], "then": {"again": "no"}},
        ],
    }
    when = {"rule": "size", "output": "again", "is": "yes"}
    look = {"id": "look", "name": "Look", "rule": "size"}
    steps = [task("a"), look, task("t", route=back(when)), task("z")]
    d = doc(stage("s", task("f", form="more"), *steps))
    d["rules"] = {"size": table}
    assert endless(d) == [ROUTE.format(3, 0)]
    d["flows"][0]["stages"][0]["tasks"][1]["form"] = "more"  # `a`, in the loop
    assert endless(d) == []


def test_a_published_loop_still_deploys() -> None:
    from zm_schema import validate

    d = doc(stage("s", task("a"), task("t", route=back(over(9))), task("z")))
    assert validate(d, rules=False) == []


# --- issue 497: rules on today --------------------------------------------------------------------


def expiry(op: str, value: Any = "today") -> dict[str, Any]:
    return {"field": "expiry", "op": op, "value": value}


def dated(*tasks: Any, **more: Any) -> dict[str, Any]:
    d = doc(stage("s", *tasks, **more))
    d["fields"]["expiry"] = {"type": "date", "label": "Expiry", "required": True}
    d["forms"]["start"]["sections"][0]["rows"].append([{"field": "expiry"}])
    return d


@pytest.mark.parametrize("value", ["2026-12-26", "today", "P30D", "-P1M"])
def test_a_route_back_on_a_date_that_stays_before_today_is_endless(value: str) -> None:
    def draft(when: Any) -> dict[str, Any]:
        return dated(task("a"), task("t", route=back(when)), task("z"))

    yes = [ROUTE.format(1, 0)]
    assert endless(draft(expiry("before", value))) == yes
    assert endless(draft({"not": expiry("on_or_after", value)})) == yes
    if value[0] != "2":  # the day comes: the case gets out, whatever date it has
        assert endless(draft(expiry("after", value))) == []


def test_a_date_that_comes_is_no_way_out_of_a_rule_that_holds_all_the_same() -> None:
    """Greptile on #654: the stage takes only cases whose date is ahead."""

    def draft(when: Any) -> dict[str, Any]:
        return dated(task("a"), task("t", route=back(when)), task("z"), run_if=expiry("after"))

    assert endless(draft({"any": [over(100), expiry("after")]})) == [ROUTE.format(1, 0)]
    assert endless(draft({"all": [over(100), expiry("after")]})) == []
    assert endless(draft({"any": [expiry("before"), expiry("on_or_after")]})) == [
        ROUTE.format(1, 0)
    ]


def test_a_rule_on_today_rules_out_only_what_no_day_allows() -> None:
    def skips(run_if: Any, skip_if: Any) -> list[str]:
        return ids(dated(task("t", skip_if=skip_if), task("z"), run_if=run_if), "skip")

    both, before = ["skip:t:skipped", "skip:t:done"], expiry("before")
    assert skips(before, before) == ["skip:t:skipped"]
    assert skips(expiry("on_or_after"), before) == both  # it runs out on the way
    assert skips(before, expiry("on_or_after")) == ["skip:t:done"]
    assert skips(expiry("before", "P30D"), before) == both
    assert skips(before, expiry("before", "P30D")) == ["skip:t:skipped"]
    assert skips(before, expiry("before", "P1M")) == ["skip:t:skipped"]
    # which of a month and 30 days is longer isn't told
    assert skips(expiry("before", "P30D"), expiry("before", "P1M")) == both
    assert skips(before, expiry("before", "2026-12-26")) == both  # nor a fixed date and today

"""Watch rules: react when a value changes mid-stage (issue 249)."""

import copy
import re

import pytest

from zm_compiler import compile
from zm_schema import validate
from zm_schema.approvals import relative_ups
from zm_schema.semantics import watch_warnings

from .conftest import TWO_STAGE, doc, watched

BD = "zm_t__store_launch__bd.bpmn"
INITIATOR = {"initiator": True}
NOTIFY = {"notify": [{"to": "initiator", "channel": "in_app"}]}
LEGAL = "zm_t__store_launch__legal.bpmn"


def test_a_stage_watch_is_a_non_interrupting_conditional_event_subprocess() -> None:
    r = compile(doc(watched()), "t")
    xml = r.bpmn[BD].decode()
    sub = re.search(r'<bpmn:subProcess id="watch__bud_high".*?</bpmn:subProcess>', xml, re.S)
    assert sub is not None
    body = sub[0]
    assert 'triggeredByEvent="true"' in body
    # the flag, first, on the case's main instance (a stage's own reaches it only at its end)
    case = "execution.getRootProcessInstanceId(), 'zm_watch_bud_high_fired'"
    assert f"getRuntimeService().setVariable({case}, 'true')" in body
    assert 'isInterrupting="false"' in body
    assert 'operaton:variableName="bud_total"' in body
    assert 'operaton:variableEvents="create, update"' in body
    assert (
        "${((bud_total != null &amp;&amp; bud_total &gt; 5000000)) &amp;&amp; "
        f"execution.getProcessEngineServices().getRuntimeService().getVariable({case}) != 'true'}}"
    ) in body
    # the step, inside it, between its start and end
    assert '<bpmn:userTask id="cfo_ok" name="CFO approval"' in body
    assert 'sourceRef="watch__bud_high-start" targetRef="cfo_ok"' in body
    assert 'sourceRef="cfo_ok" targetRef="watch__bud_high-end"' in body
    # the stage's own flow doesn't touch it
    assert 'sourceRef="bd_revise" targetRef="done"' in xml
    # the field reaches the engine from both forms, and the step has a form of its own
    assert "bud_total" in r.routing_vars["bd_task"]
    assert "bud_total" in r.routing_vars["bd_revise"]
    assert "cfo_ok" in r.forms


def test_repeat_drops_the_flag() -> None:
    xml = compile(doc(watched(repeat=True)), "t").bpmn[BD].decode()
    assert "zm_watch_bud_high_fired" not in xml
    assert "${(bud_total != null &amp;&amp; bud_total &gt; 5000000)}" in xml


def test_a_flow_watch_notifies_from_the_stages_that_fill_its_field() -> None:
    data = watched()
    del data["flows"][0]["stages"][0]["watch"]
    data["flows"][0]["watch"] = [
        {
            "key": "bud_note",
            "when": {"field": "bud_total", "op": "gt", "value": 5000000},
            "then": {"notify": [{"to": "initiator", "channel": "in_app"}]},
        }
    ]
    r = compile(doc(data), "t")
    bd = r.bpmn[BD].decode()
    assert 'sourceRef="watch__bud_note-start" targetRef="watch__bud_note-end"' in bd
    assert b"watch__" not in r.bpmn[LEGAL]  # Legal fills no budget


def test_a_draft_without_watches_compiles_as_before() -> None:
    assert all(b"watch__" not in x for x in compile(doc(TWO_STAGE), "t").bpmn.values())


def errors(data: dict) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(data)]


def test_the_watch_is_valid() -> None:
    assert errors(watched()) == []


@pytest.mark.parametrize(
    ("change", "found"),
    [
        (
            {"when": {"outcome": {"task": "bd_task", "is": "x"}}},
            "a watch reads only fields",
        ),
        ({"when": {"field": "nope", "op": "gt", "value": 1}}, "unknown field 'nope'"),
        (
            {
                "when": {
                    "all": [
                        {"field": "bud_total", "op": "gt", "value": 1},
                        {"field": "site_name", "op": "is_set"},
                    ]
                },
                "repeat": True,
            },
            "repeat needs a rule that reads one field",
        ),
        (  # one field, but two engine variables: it would run on every write (#214)
            {
                "when": {
                    "all": [
                        {"sum": "quotes", "op": "gt", "value": 1},
                        {"count": "quotes", "op": "gte", "value": 3},
                    ]
                },
                "repeat": True,
            },
            "repeat needs a rule that reads one field",
        ),
        (
            {"then": {"notify": [{"to": "performer", "channel": "email"}]}},
            "a watch has no performer",
        ),
        (
            {
                "then": {
                    "add_step": {"id": "bd_task", "name": "X", "performer": {"initiator": True}}
                }
            },
            "task id 'bd_task' already used",
        ),
        (
            {
                "then": {
                    "add_step": {
                        "id": "cfo_ok",
                        "name": "CFO",
                        "performer": {"initiator": True},
                        "outcomes": [{"id": "a", "label": "A", "to": "bd_revise"}],
                    }
                }
            },
            "'bd_revise' is in another lane or branch",
        ),
        (
            {
                "then": {
                    "add_step": {
                        "id": "cfo_ok",
                        "name": "CFO",
                        "performer": {"initiator": True},
                        "outcomes": [{"id": "a", "label": "A", "to": "@end"}],
                    }
                }
            },
            "can't end the stage",
        ),
    ],
)
def test_watch_errors(change: dict, found: str) -> None:
    data = watched(**change)
    data["fields"]["quotes"] = {"type": "line_items", "label": "Quotes"}
    assert any(found in e for e in errors(data)), errors(data)


def test_a_repeat_watch_may_read_one_total_of_a_list() -> None:
    data = watched(when={"sum": "quotes", "op": "gt", "value": 1}, repeat=True)
    data["fields"]["quotes"] = {"type": "line_items", "label": "Quotes"}
    data["forms"]["budget"]["sections"][0]["rows"].append([{"field": "quotes"}])
    assert errors(data) == []
    assert 'operaton:variableName="quotes_sum"' in compile(doc(data), "t").bpmn[BD].decode()


def test_a_step_can_not_jump_into_a_watch() -> None:
    data = watched()
    data["flows"][0]["stages"][0]["tasks"][0]["outcomes"] = [
        {"id": "a", "label": "A", "to": "cfo_ok"}
    ]
    assert any("'cfo_ok' is in another lane or branch" in e for e in errors(data))


def test_a_flow_watch_can_not_add_a_step_and_keys_are_unique() -> None:
    data = watched()
    data["flows"][0]["watch"] = [copy.deepcopy(data["flows"][0]["stages"][0]["watch"][0])]
    data["flows"][0]["watch"][0]["then"]["add_step"]["id"] = "other"
    found = errors(data)
    assert any("a flow's watch only notifies" in e for e in found)
    assert any("watch key 'bud_high' already used" in e for e in found)


def test_warnings_say_what_a_watch_can_not_see() -> None:
    """A stage's watch sees only its own stage's writes; a flow's watch runs only in its own
    stages that fill a field it reads."""
    data = watched(when={"field": "site_name", "op": "is_set"})
    assert errors(data) == []  # only the start form fills it: valid, but it warns
    (w,) = watch_warnings(doc(data))
    assert w.path == "flows[0].stages[0].watch[0].when"
    assert w.message == "this stage doesn't fill 'site_name': the watch sees it only as it starts"
    assert watch_warnings(doc(watched())) == []
    # Legal's watch on the budget BD fills: Legal never sees BD's writes
    data = watched()
    data["flows"][0]["stages"][1]["watch"] = data["flows"][0]["stages"][0].pop("watch")
    data["flows"][0]["stages"][1]["watch"][0]["then"]["add_step"]["id"] = "cfo_ok"
    assert [w.path for w in watch_warnings(doc(data))] == ["flows[0].stages[1].watch[0].when"]
    # a flow's watch on a field only the start form fills is compiled into no stage
    data = watched()
    del data["flows"][0]["stages"][0]["watch"]
    data["flows"][0]["watch"] = [
        {"key": "s", "when": {"field": "site_name", "op": "is_set"}, "then": NOTIFY}
    ]
    (w,) = watch_warnings(doc(data))
    assert w.message == "no stage of this flow fills 'site_name': this watch never sees it change"


def test_a_watch_step_counts_as_maybe_for_later_stages() -> None:
    """Its form fills nothing a later stage may rely on: it runs only if the rule ever holds."""
    data = watched()
    data["fields"]["cfo_note"] = {"type": "text", "label": "Note"}
    data["forms"]["cfo"] = {
        "sections": [{"key": "c", "title": "C", "rows": [[{"field": "cfo_note"}]]}]
    }
    data["flows"][0]["stages"][0]["watch"][0]["then"]["add_step"]["form"] = "cfo"
    data["flows"][0]["stages"][1]["tasks"][0]["show"] = ["cfo_note"]
    assert any("'cfo_note' is not filled by an earlier step" in e for e in errors(data))


def test_watch_node_ids_are_reserved() -> None:
    data = watched()
    data["flows"][0]["stages"][0]["tasks"][1]["id"] = "watch__bud_high"
    assert any("'watch__' is reserved for watch rules" in e for e in errors(data))


@pytest.mark.parametrize("other", ["bud_high_start", "bud_high_end"])
@pytest.mark.parametrize("on_flow", [False, True])
def test_watch_keys_that_extend_another_compile(other: str, on_flow: bool) -> None:
    """Review of issue 249: watch `bud_high` and watch `bud_high_start` (or `_end`), both on the
    stage or one on the flow compiled into it, made the same BPMN id; a key can't hold the
    separator of the start and end ids, so they never do."""
    data = watched()
    extra = {"key": other, "when": {"field": "bud_total", "op": "gt", "value": 1}, "then": NOTIFY}
    if on_flow:
        data["flows"][0]["watch"] = [extra]
    else:
        data["flows"][0]["stages"][0]["watch"].append(extra)
    assert errors(data) == []
    xml = compile(doc(data), "t").bpmn[BD].decode()
    for key in ("bud_high", other):
        assert f'<bpmn:subProcess id="watch__{key}"' in xml
        assert f'<bpmn:startEvent id="watch__{key}-start"' in xml
        assert f'<bpmn:endEvent id="watch__{key}-end"' in xml


def test_watch_of_start_reads_the_key_back() -> None:
    from zm_schema.semantics import watch_of_start, watch_start

    assert watch_of_start(watch_start("bud_high_start")) == "bud_high_start"
    assert watch_of_start("watch__bud_high") is None
    assert watch_of_start("bd_task-start") is None


def test_repeat_refuses_a_step_that_fills_what_it_watches() -> None:
    data = watched(repeat=True)
    data["flows"][0]["stages"][0]["watch"][0]["then"]["add_step"]["form"] = "budget"
    assert any("its own step fills a field it reads" in e for e in errors(data))


def test_a_watch_steps_relative_approver_is_set_at_start_but_not_sure() -> None:
    """Its `initiator_up_<n>` is set when the case starts; it may never run, so a case is not
    refused for having nobody that far up."""
    data = watched()
    step = data["flows"][0]["stages"][0]["watch"][0]["then"]["add_step"]
    step["approval"] = {"chain": [{"approver": {"relative": "initiator", "up": 1}}]}
    wf = doc(data).model_dump(mode="json", by_alias=True)
    assert relative_ups(wf, wf["flows"][0]) == [1]
    assert relative_ups(wf, wf["flows"][0], sure=True) == []


def test_a_watch_beside_a_for_each_and_a_wait_compiles_each_in_its_own_scope() -> None:
    """Issues 249, 218 and 220 together: one sub-process mechanism serves the for-each's
    embedded sub-process and the watch's event subprocess; each is drawn collapsed on a plane
    of its own, and a wait step sits in the stage's own flow."""
    data = watched()
    data["fields"]["stores"] = {
        "type": "multi_select",
        "label": "Stores",
        "options": [{"id": "s1", "label": "Store 1"}],
    }
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "stores"}])
    bd = data["flows"][0]["stages"][0]
    revise = bd["tasks"].pop()
    bd["tasks"] += [
        {"id": "pause", "name": "Pause", "wait": {"after": "P1D"}},
        {"key": "each", "for_each": "stores", "steps": [revise]},
    ]
    assert errors(data) == []
    xml = compile(doc(data), "t").bpmn[BD].decode()
    each = re.search(r'<bpmn:subProcess id="each".*?</bpmn:subProcess>', xml, re.S)
    watch = re.search(r'<bpmn:subProcess id="watch__bud_high".*?</bpmn:subProcess>', xml, re.S)
    assert each is not None and watch is not None
    assert '<bpmn:userTask id="bd_revise"' in each[0] and "cfo_ok" not in each[0]
    assert '<bpmn:userTask id="cfo_ok"' in watch[0] and "bd_revise" not in watch[0]
    assert 'sourceRef="bd_task" targetRef="pause"' in xml
    assert 'sourceRef="pause" targetRef="each"' in xml
    for plane in ("each", "watch__bud_high"):
        assert f'id="plane_{plane}" bpmnElement="{plane}"' in xml
        assert f'bpmnElement="{plane}" isExpanded="false"' in xml


def test_a_wait_steps_id_may_not_use_the_watch_prefix() -> None:
    data = watched()
    data["flows"][0]["stages"][0]["tasks"].append(
        {"id": "watch__x", "name": "Pause", "wait": {"after": "P1D"}}
    )
    assert any("'watch__' is reserved for watch rules" in e for e in errors(data))


# --- #392: a watch that ends the stage or closes the case --------------------------------------


def exit_watch(then: dict) -> dict:
    return watched(then=then)


def test_a_closing_watch_interrupts_and_ends_as_a_close_case_reject() -> None:
    data = exit_watch({"close_case": True})
    assert errors(data) == []
    xml = compile(doc(data), "t").bpmn[BD].decode()
    sub = re.search(r'<bpmn:subProcess id="watch__bud_high".*?</bpmn:subProcess>', xml, re.S)
    assert sub is not None
    body = sub[0]
    assert 'isInterrupting="true"' in body and 'isInterrupting="false"' not in body
    assert "zm_watch_bud_high_fired" in body  # once per case
    # the same error end a reject with close_case throws: the call activity's boundary catches it
    assert 'errorRef="Error_CLOSED"' in body
    end = '<bpmn:endEvent id="watch__bud_high-start_end" name="Closed" operaton:asyncBefore="true">'
    assert end in body  # issue 753: on a write of variables the engine fails without it
    assert "watch__bud_high-end" not in xml and "cfo_ok" not in xml


def test_an_ending_watch_ends_the_stage_rejected() -> None:
    data = exit_watch({"end_stage": True})
    data["flows"][0]["stages"][1]["after"] = [{"stage": "bd", "needs": "ended"}]
    assert errors(data) == []
    xml = compile(doc(data), "t").bpmn[BD].decode()
    body = re.search(r'<bpmn:subProcess id="watch__bud_high".*?</bpmn:subProcess>', xml, re.S)
    assert body is not None
    assert 'isInterrupting="true"' in body[0]
    assert "<bpmn:terminateEventDefinition" in body[0]
    assert "bd_result" in body[0] and "rejected" in body[0]
    assert 'name="Rejected" operaton:asyncBefore="true"' in body[0]  # issue 753, as above
    # the stage now sets a result at all (#216's gate): a normal end reads `completed`
    assert "setVariable('bd_result', 'completed')" in xml
    assert "bd_result" not in compile(doc(watched()), "t").bpmn[BD].decode()


@pytest.mark.parametrize(
    ("then", "found"),
    [
        ({"close_case": True, "notify": [{"to": "initiator", "channel": "in_app"}]},
         "a watch does exactly one thing"),
        ({"end_stage": True, "close_case": True}, "a watch does exactly one thing"),
    ],
)  # fmt: skip
def test_an_exit_watch_does_one_thing(then: dict, found: str) -> None:
    assert any(found in e for e in errors(exit_watch(then)))


def test_an_exit_watch_fires_once_and_only_on_a_stage() -> None:
    data = watched(then={"close_case": True}, repeat=True)
    assert any("a watch that ends the stage or the case fires once" in e for e in errors(data))
    data = watched()
    del data["flows"][0]["stages"][0]["watch"]
    data["flows"][0]["watch"] = [
        {"key": "w", "when": {"field": "bud_total", "op": "gt", "value": 1},
         "then": {"end_stage": True}}
    ]  # fmt: skip
    assert any("a flow's watch can't close the case or end a stage" in e for e in errors(data))


def test_watches_without_an_exit_compile_as_before() -> None:
    assert 'isInterrupting="true"' not in compile(doc(watched()), "t").bpmn[BD].decode()

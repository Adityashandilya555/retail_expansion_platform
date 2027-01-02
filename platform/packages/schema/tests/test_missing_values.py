"""Issue 488: a value a step relies on is filled on every path that leads there."""

from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.missing import Placed, missing_values
from zm_schema.overwrite import overwrites
from zm_schema.semantics import roles_used

Doc = dict[str, Any]
OWNER = {"from_field": "owner"}
L1 = {"department": "bd", "level": 1}
SKIP = {"field": "size", "op": "gt", "value": 5}


def step(sid: str, form: str | None = None, performer: Any = None, **more: Any) -> Doc:
    out = {"id": sid, "name": sid.title(), "performer": performer or L1, **more}
    return out | ({"form": form} if form else {})


def build(*stages: Any, start: str = "size", **changed: Any) -> Doc:
    """Stages (a list of steps, or a whole stage) after one another. Forms: one per field, of its
    name. `size` and `city` are required, on the start form; `changed`: fields' other settings."""
    fields: dict[str, Any] = {
        "size": {"type": "number", "label": "Size", "required": True},
        "owner": {"type": "user", "label": "Owner", "required": True},
        "amount": {"type": "currency", "label": "Amount", "required": True},
        "note": {"type": "text", "label": "Note"},
    }
    for key, more in changed.items():
        fields[key] = fields.get(key, {"label": key}) | more
    whole = []
    for i, st in enumerate(stages):
        base = {"key": f"s{i}", "name": f"S{i}", "department": "bd"}
        base |= {"after": [{"stage": f"s{i - 1}", "needs": "ended"}]} if i else {}
        whole.append(base | (st if isinstance(st, dict) else {"tasks": st}))
    return {
        "schema_version": 9,
        "org": {
            "departments": [
                {
                    "key": "bd",
                    "name": "BD",
                    "levels": [{"n": 1, "name": "E"}, {"n": 2, "name": "M"}],
                }
            ],
            "roles": [{"key": "cfo", "name": "CFO"}],
        },
        "flows": [
            {
                "key": "site",
                "name": "Site",
                "case_label": "Site",
                "case_code": {"pattern": "S-{seq:4}"},
                "start": {"performers": [L1], "form": start},
                "stages": whole,
            }
        ],
        "fields": fields,
        "forms": {
            k: {"sections": [{"key": "main", "title": "Main", "rows": [[{"field": k}]]}]}
            for k in fields
        },
    }


def warnings(doc: Doc) -> list[str]:
    assert validate(doc) == []
    return [e.message for e in missing_values(WorkflowV1.model_validate(doc))]


def errors(doc: Doc) -> list[str]:
    return [e.message for e in validate(doc)]


# ── who does a step ──


def test_an_optional_person_field_cant_assign_a_step() -> None:
    doc = build([step("pick", "owner"), step("visit", performer=OWNER)], owner={"required": False})
    [error] = validate(doc)
    assert error.path == "flows[0].stages[0].tasks[1].performer.from_field"
    assert "step 'visit'" in error.message and "'owner'" in error.message
    assert "it is optional in step 'pick'" in error.message and "fallback" in error.message


@pytest.mark.parametrize("fallback", [{"department": "bd", "level": 2}, {"role": "cfo"}])
def test_a_fallback_settles_it(fallback: Doc) -> None:
    doc = build(
        [step("pick", "owner"), step("visit", performer=OWNER | {"fallback": fallback})],
        owner={"required": False},
    )
    assert warnings(doc) == []
    uses = {"cfo": ["task visit"]} if "role" in fallback else {}
    assert roles_used(WorkflowV1.model_validate(doc)) == uses


def test_a_fallback_names_a_level_or_role_that_exists() -> None:
    at = "flows[0].stages[0].tasks[1].performer.fallback"
    for fallback, where in (({"department": "bd", "level": 7}, ".level"), ({"role": "cto"}, "")):
        doc = build([step("pick", "owner"), step("a", performer=OWNER | {"fallback": fallback})])
        assert [e.path for e in validate(doc)] == [at + where]


def test_only_a_step_takes_a_fallback() -> None:
    to = OWNER | {"fallback": {"role": "cfo"}}
    sla = {"due": "P1D", "escalate": [{"after": "P2D", "to": to}]}
    assert validate(build([step("pick", "owner"), step("a", sla=sla)])) != []


def test_several_people_from_an_optional_field() -> None:
    several = {"required": False, "multiple": True}
    who = {"people_from_field": "owner"}
    assert len(errors(build([step("pick", "owner"), step("a", performer=who)], owner=several))) == 1
    who["fallback"] = {"role": "cfo"}  # type: ignore[assignment]
    assert errors(build([step("pick", "owner"), step("a", performer=who)], owner=several)) == []


def test_a_person_field_nobody_fills_before() -> None:
    [message] = errors(build([step("visit", performer=OWNER), step("pick", "owner")]))
    assert "no earlier step fills it" in message


def approved(approver: Doc, **link: Any) -> Doc:
    return {"chain": [{"approver": approver, **link}]}


def test_an_approver_from_an_optional_field() -> None:
    optional = {"required": False}
    [message] = errors(build([step("pick", "owner", approval=approved(OWNER))], owner=optional))
    assert "approval of step 'pick'" in message and "is_set" in message
    # the way out: ask the person only when there is one, a level when there isn't
    chain = [
        {"approver": OWNER, "when": {"field": "owner", "op": "is_set"}},
        {"approver": L1, "when": {"not": {"field": "owner", "op": "is_set"}}},
    ]
    assert warnings(build([step("pick", "owner", approval={"chain": chain})], owner=optional)) == []


def test_an_approver_the_task_itself_fills() -> None:
    assert warnings(build([step("pick", "owner", approval=approved(OWNER))])) == []


def test_the_manager_of_an_optional_person() -> None:
    boss = {"manager_of": "owner", "fallback": {"department": "bd", "level": 2}}
    doc = build([step("pick", "owner", approval=approved(boss))], owner={"required": False})
    assert "manager_of" in validate(doc)[0].path


# ── the paths ──

READS = {"field": "amount", "op": "gt", "value": 10}


def test_a_rule_reading_a_field_one_path_skips_names_the_rule_and_the_path() -> None:
    doc = build([step("price", "amount", skip_if=SKIP), step("check", skip_if=READS)])
    [message] = warnings(doc)
    assert "the skip rule of step 'check'" in message and "'amount'" in message
    assert "step 'price' is skipped" in message


def test_a_skipped_step_leaves_an_assignee_empty() -> None:
    [m] = errors(build([step("pick", "owner", skip_if=SKIP), step("visit", performer=OWNER)]))
    assert "step 'pick' is skipped" in m


def test_a_button_that_jumps_past_the_step() -> None:
    first = step("ask", outcomes=[{"id": "go", "label": "Go"},
                                  {"id": "no", "label": "Not now", "to": "visit"}])  # fmt: skip
    [m] = errors(build([first, step("pick", "owner"), step("visit", performer=OWNER)]))
    assert "step 'ask' goes to 'visit' ('Not now')" in m


def test_every_button_jumps_past_the_step() -> None:
    first = step("ask", outcomes=[{"id": "go", "label": "Go", "to": "visit"}])
    [m] = errors(build([first, step("pick", "owner"), step("visit", performer=OWNER)]))
    assert "step 'ask' goes to 'visit' ('Go')" in m


def test_a_buttons_route_that_jumps_past_the_step() -> None:
    """Issue 496: the button goes on, but one of its routes doesn't."""
    ok = [{"id": "ok", "label": "Ok"}, {"id": "no", "label": "No", "to": "@close"}]
    big = {"when": SKIP, "to": "visit", "label": "Big", "outcome": "ok"}
    steps = [step("pick", "owner"), step("visit", performer=OWNER)]
    assert errors(build([step("ask", outcomes=ok), *steps])) == []
    [error] = errors(build([step("ask", outcomes=ok, route=[big]), *steps]))
    assert "step 'visit'" in error and "'Big'" in error


def test_a_button_that_rejects_the_case_leads_to_no_step() -> None:
    no = {"id": "no", "label": "No", "to": "@reject"}
    first = step("ask", outcomes=[{"id": "ok", "label": "Ok"}, no])
    assert errors(build([first, step("pick", "owner"), step("visit", performer=OWNER)])) == []


def test_a_route_that_ends_the_case_or_the_stage() -> None:
    """Issue 495: none runs in a case it ends; a later stage still does."""
    for to, wrong in (("@reject", 0), ("@close", 0), ("@end", 1)):
        first = step("ask", route=[{"when": SKIP, "to": to, "label": "Big"}])
        found = errors(build([first, step("pick", "owner")], [step("visit", performer=OWNER)]))
        assert len(found) == wrong, to
        assert all("ends early at step 'ask'" in m for m in found)


def test_a_route_that_jumps_past_the_step() -> None:
    first = step("ask", route=[{"when": SKIP, "to": "visit", "label": "Big"}])
    [m] = errors(build([first, step("pick", "owner"), step("visit", performer=OWNER)]))
    assert "step 'ask' goes to 'visit' ('Big')" in m


def test_a_stage_that_may_not_run() -> None:
    first = {"tasks": [step("pick", "owner")], "run_if": SKIP}
    [m] = errors(build(first, [step("visit", performer=OWNER)]))
    assert "stage 's0' is skipped" in m


@pytest.mark.parametrize(
    "ends",
    [
        {"approval": approved(L1) | {"on_reject": "end_stage"}},
        {"outcomes": [{"id": "a", "label": "A"}, {"id": "b", "label": "Stop", "to": "@end"}]},
    ],
)
def test_a_stage_that_ends_early(ends: Doc) -> None:
    doc = build([step("ask", **ends), step("pick", "owner")], [step("visit", performer=OWNER)])
    [m] = errors(doc)
    assert "stage 's0' ends early at step 'ask'" in m


def test_a_watch_that_ends_the_stage() -> None:
    first = {
        "tasks": [step("pick", "owner")],
        "watch": [{"key": "big", "when": SKIP, "then": {"end_stage": True}}],
    }
    [m] = errors(build(first, [step("visit", performer=OWNER)]))
    assert "watch 'big' ends stage 's0'" in m


def test_a_wait_that_times_out_past_the_step() -> None:
    wait = {"event": "signed", "timeout": "P1D", "on_timeout": {"to": "visit"}}
    doc = build(
        [
            {"id": "w", "name": "W", "wait": wait},
            step("pick", "owner"),
            step("visit", performer=OWNER),
        ]
    )
    doc["events"] = [{"key": "signed", "label": "Signed", "case_code_from": "case"}]
    [m] = errors(doc)
    assert "step 'w' goes to 'visit' (timed out)" in m


def test_an_optional_field_shown_or_read_is_a_warning() -> None:
    doc = build([step("write", "note"), step("read", show=["note"])])
    [m] = warnings(doc)
    assert "step 'read' shows 'note'" in m and "it is optional in step 'write'" in m


def test_a_limit_reads_only_what_is_surely_filled_before() -> None:
    """Issue 480: an empty limit would let anything through."""

    def told(*first: Doc, **amount: Any) -> list[str]:
        cost = {"type": "currency", "validate": {"max": {"field": "amount"}}}
        return errors(build([*first, step("b", "cost")], cost=cost, amount=amount))

    assert told(step("a", "amount")) == []
    [optional] = told(step("a", "amount"), required=False)
    assert "the limit of 'cost' on step 'b' reads 'amount', which may be empty" in optional
    [skipped] = told(step("a", "amount", skip_if=SKIP))
    assert "step 'a' is skipped" in skipped
    [never] = told()
    assert "no earlier step fills" in never


def test_a_computed_limit_is_as_sure_as_what_an_earlier_step_gives_it() -> None:
    """Greptile on #622: the form that places the limit places the computed field too."""

    def told(required: bool, formula: str = "size * amount", *first: Doc) -> list[str]:
        due = {"type": "computed", "formula": formula}
        cost = {"type": "currency", "validate": {"max": {"field": "due"}}}
        more = (
            {"twice": {"type": "computed", "formula": "amount * 2"}} if "twice" in formula else {}
        )
        doc = build(
            [*(first or [step("a", "amount")]), step("b", "cost")],
            cost=cost,
            due=due,
            amount={"required": required},
            **more,
        )
        rows = doc["forms"]["cost"]["sections"][0]["rows"]
        rows += [[{"field": k}] for k in ("due", *more)]
        return errors(doc)

    assert told(True) == told(True, "twice + size") == []
    [said] = told(False)
    assert "limit of 'cost' on step 'b' reads 'due', computed from 'amount', which may be" in said
    assert "it is optional in step 'a'" in said
    [through] = told(False, "twice + size")
    assert "reads 'due', computed from 'amount'" in through
    [skipped] = told(True, "size * amount", step("a", "amount", skip_if=SKIP))
    assert "step 'a' is skipped" in skipped


def test_a_limit_the_same_form_may_leave_empty_is_warned_of() -> None:
    """Greptile on #622: while `amount` is blank, `cost` takes anything. Advice: the owner may
    mean it, as for a date after an optional one."""

    def told(limit: str = "amount", cost: Any = None, **amount: Any) -> list[str]:
        fields = {
            "cost": {"type": "currency", "validate": {"max": {"field": limit}}, **(cost or {})},
            "due": {"type": "computed", "formula": "amount * 2"},
            "amount": amount,
        }
        doc = build([step("a", "cost")], **fields)
        rows = doc["forms"]["cost"]["sections"][0]["rows"]
        rows += [[{"field": k}] for k in ("amount", "due", "size")]
        doc["forms"] = {k: doc["forms"][k] for k in ("size", "cost")}
        return warnings(doc)

    assert told() == told("due") == []
    [blank] = told(required=False)
    assert "the limit of 'cost' on step 'a' reads 'amount', which may be empty" in blank
    assert "it is optional in step 'a'" in blank
    [through] = told("due", required=False)
    assert "reads 'due'" in through and "computed from 'amount'" in through
    # shown together, or not at all: whenever `cost` is asked for, `amount` is there
    [hidden] = told(visible_if=SKIP)
    assert "it isn't always shown" in hidden
    assert told(cost={"visible_if": SKIP}, visible_if=SKIP) == []


def test_a_locked_field_is_filled_when_the_one_it_starts_from_is() -> None:
    """Issue 475: nobody can clear it; an editable one, somebody can."""
    read = step("b", show=["agreed"])

    def told(edit: str, required: bool = True) -> list[str]:
        start = {"field": "amount", "edit": edit}
        changed = {
            "agreed": {"type": "currency", "default_from": start},
            "amount": {"required": required},
        }
        return warnings(build([step("a", "amount")], [step("c", "agreed"), read], **changed))

    assert told("locked") == []
    assert len(told("editable")) == len(told("locked", required=False)) == 1


def test_a_computed_field_is_empty_when_an_earlier_one_it_reads_is() -> None:
    """Issue 475: a formula may read an earlier step."""

    def told(required: bool) -> list[str]:
        twice = {"type": "computed", "formula": "amount * 2"}
        read = [step("c", "twice"), step("b", show=["twice"])]
        doc = build([step("a", "amount")], read, twice=twice, amount={"required": required})
        return warnings(doc)

    assert told(True) == []
    [said] = told(False)
    assert "computed from 'amount'" in said


def test_a_draft_may_make_the_warnings_errors() -> None:
    doc = build([step("write", "note"), step("read", show=["note"])])
    doc["checks"] = {"missing_values": "error"}
    [error] = validate(doc)
    assert error.path == "flows[0].stages[0].tasks[1].show[0]"
    assert validate(doc, rules=False) == []  # a live release keeps running


def test_a_live_release_still_loads() -> None:
    doc = build([step("pick", "owner"), step("visit", performer=OWNER)], owner={"required": False})
    assert validate(doc) != [] and validate(doc, rules=False) == []


def test_a_decision_a_table_and_a_stage_rule_read_it_too() -> None:
    decide = {
        "key": "d",
        "name": "D",
        "branches": [{"label": "Dear", "when": READS, "steps": [step("a")]}],
    }
    table = {
        "name": "T",
        "inputs": ["amount"],
        "outputs": [{"key": "o", "type": "yes_no"}],
        "rows": [{"when": [{"op": "gt", "value": 5}], "then": {"o": True}}],
    }
    doc = build(
        [step("price", "amount"), decide, {"id": "look", "name": "Look", "rule": "t"}],
        {"tasks": [step("b")], "run_if": READS},
        amount={"required": False},
    )
    doc["rules"] = {"t": table}
    found = warnings(doc)
    assert len(found) == 3
    assert "the rule of branch 'Dear' of decision 'd'" in found[0]
    assert "rule table 't'" in found[1] and "the run_if of stage 's1'" in found[2]


def test_a_sub_flow_reads_what_its_caller_filled() -> None:
    doc = build([step("pick", "owner")], {"tasks": [step("last")], "after": ["used"]})
    doc["flows"][0]["stages"].insert(1, {"use": "sub", "key": "used", "after": ["s0"]})
    inner = {"key": "in", "name": "In", "department": "bd", "tasks": [step("v", performer=OWNER)]}
    doc["subflows"] = {"sub": {"name": "Sub", "stages": [inner]}}
    assert errors(doc) == []
    doc["fields"]["owner"]["required"] = False
    [error] = validate(doc)
    assert error.path == "subflows.sub.stages[0].tasks[0].performer.from_field"


# ── a stage started early (#394) ──


def early(doc: Doc, stage: str = "s1", **more: Any) -> Doc:
    rule = {"key": "now", "label": "Start now", "opens": {"stage": stage}, "who": [L1], **more}
    doc["flows"][0].setdefault("start_rules", []).append(rule)
    return doc


def picks_then_visits(**changed: Any) -> Doc:
    return build([step("ask"), step("pick", "owner")], [step("visit", performer=OWNER)], **changed)


def test_a_stage_started_early_finds_what_the_ones_before_it_fill_empty() -> None:
    assert errors(picks_then_visits()) == []
    [m] = errors(early(picks_then_visits()))
    assert "step 'visit' is assigned from 'owner'" in m
    assert "start rule 'now' can open stage 's1' early" in m
    assert errors(early(build([step("a")], [step("visit", performer=OWNER)], start="owner"))) == []


def test_a_start_rules_own_conditions_may_settle_it() -> None:
    assert errors(early(picks_then_visits(), when={"field": "owner", "op": "is_set"})) == []
    # `last` opens once `pick` is done; `pick` itself is open before
    doc = build([step("pick", "owner"), step("last")], [step("visit", performer=OWNER)])
    assert errors(early(doc, while_pending=["last"])) == []
    doc["flows"][0]["start_rules"] = []
    assert len(errors(early(doc, while_pending=["last", "pick"]))) == 1


def test_a_stage_after_an_early_one_runs_before_the_first_ends_too() -> None:
    """As compiled: s2 waits only for s1, which no longer waits for s0."""
    stages = [[step("pick", "owner")], [step("a")], [step("visit", performer=OWNER)]]
    assert len(errors(early(build(*stages)))) == 1
    both = {"tasks": [step("visit", performer=OWNER)], "after": ["s0", "s1"]}
    assert errors(early(build(*stages[:2], both))) == []


# ── work side by side that clears a field ──


def beside(*other: Doc) -> list[Doc]:
    """`amount`, on the start form, cleared in one lane if its form's rule hides it."""
    return [
        {"key": "p", "lanes": [[step("again", "clear")], list(other)]},
        step("a", skip_if=READS),
    ]


def clearing(*stages: Any) -> Doc:
    doc = build(*stages, start="both", both={"type": "text"}, clear={"type": "text"})
    rows = [[{"field": "size"}], [{"field": "amount"}]]
    doc["forms"]["both"]["sections"][0]["rows"] = rows
    hides = {"key": "main", "title": "Main", "rows": [[{"field": "amount"}]], "visible_if": SKIP}
    asks = {"key": "size", "title": "Size", "rows": [[{"field": "size"}]]}
    doc["forms"]["clear"]["sections"] = [asks, hides]
    return doc


def test_a_lane_that_clears_a_field_counts_beside_one_that_leaves_it() -> None:
    for other in ([step("b")], [step("b", "amount")]):  # the clear may come last
        [m] = warnings(clearing(beside(*other)))
        assert "'amount'" in m and "it isn't always shown in step 'again'" in m
    # filled again after the lanes, or read only where it was shown
    lanes, reader = beside(step("b"))
    assert warnings(clearing([lanes, step("fill", "amount"), reader])) == []
    shown = {"all": [SKIP, READS]}
    assert warnings(clearing([lanes, step("a", skip_if=shown)])) == []


def test_stages_side_by_side_that_clear_a_field() -> None:
    first, clears, other = [step("go")], [step("again", "clear")], [step("b")]
    fills = [step("b", "amount")]
    after = {"tasks": [step("a", skip_if=READS)], "after": ["s1", "s2"]}
    for left in (other, fills):
        doc = clearing(first, clears, {"tasks": left, "after": ["s0"]}, after)
        [m] = warnings(doc)
        assert "it isn't always shown in step 'again'" in m
    # cleared before both: the one that fills it again settles it
    other = [step("c")]
    assert warnings(clearing(clears, fills, {"tasks": other, "after": ["s0"]}, after)) == []


# ── no false alarms ──


def quiet(*stages: Any, **changed: Any) -> None:
    assert warnings(build(*stages, **changed)) == []


def test_a_field_every_path_fills() -> None:
    quiet([step("pick", "owner"), step("price", "amount"), step("visit", performer=OWNER)])


def test_a_step_sent_back_and_done_again() -> None:
    back = approved(L1) | {"send_back_to": "pick"}
    quiet([step("pick", "owner"), step("price", "amount"),
           step("visit", performer=OWNER, approval=back)])  # fmt: skip


def test_lanes_and_branches_that_all_fill_it() -> None:
    lanes = {"key": "p", "lanes": [[step("pick", "owner")], [step("price", "amount")]]}
    quiet([lanes, step("visit", performer=OWNER, skip_if=READS)])
    decide = {
        "key": "d",
        "name": "D",
        "branches": [{"label": "Big", "when": SKIP, "steps": [step("p1", "owner")]}],
        "otherwise": [step("p2", "owner")],
    }
    quiet([decide, step("visit", performer=OWNER)])


def test_a_reader_skipped_by_the_same_rule() -> None:
    quiet([step("pick", "owner", skip_if=SKIP), step("visit", performer=OWNER, skip_if=SKIP)])
    # the opposite rule, written the other way round
    small = {"field": "size", "op": "lte", "value": 5}
    branch = {"label": "Small", "when": small, "steps": [step("visit", performer=OWNER)]}
    quiet([step("pick", "owner", skip_if=SKIP), {"key": "d", "name": "D", "branches": [branch]}])


def test_the_same_rule_answers_otherwise_once_its_field_changed() -> None:
    pick, again = step("pick", "owner", skip_if=SKIP), step("again", "size")
    [m] = errors(build([pick, again, step("visit", performer=OWNER, skip_if=SKIP)]))
    assert "step 'pick' is skipped" in m


def test_a_send_back_goes_past_the_skip_rule() -> None:
    back = approved(L1) | {"send_back_to": "visit"}
    steps = [step("pick", "owner", skip_if=SKIP), step("visit", performer=OWNER, skip_if=SKIP)]
    assert len(errors(build([*steps, step("last", approval=back)]))) == 1


def test_a_stage_skipped_by_the_same_rule_or_by_the_others_result() -> None:
    first = {"tasks": [step("pick", "owner")], "run_if": SKIP}
    quiet(first, {"tasks": [step("visit", performer=OWNER)], "run_if": SKIP})
    ran = {"stage": "s0", "is": "completed"}
    quiet(first, {"tasks": [step("visit", performer=OWNER)], "run_if": ran})


def test_a_branch_on_the_button_that_led_past_the_step() -> None:
    ask = step("ask", outcomes=[{"id": "go", "label": "Go"},
                                {"id": "no", "label": "No", "to": "last"}])  # fmt: skip
    went = {"outcome": {"task": "ask", "is": "go"}}
    branch = {"label": "Went", "when": went, "steps": [step("visit", performer=OWNER)]}
    quiet(
        [ask, step("pick", "owner"), step("last"), {"key": "d", "name": "D", "branches": [branch]}]
    )


def test_a_rule_that_checks_for_empty_itself() -> None:
    empty = {"field": "amount", "op": "is_empty"}
    quiet([step("price", "amount"), step("a", skip_if={"any": [empty, READS]}),
           step("b", skip_if=empty)], amount={"required": False})  # fmt: skip
    # two tests of one field don't vouch for each other
    low = {"field": "amount", "op": "lt", "value": 90}
    doc = build([step("price", "amount"), step("a", skip_if={"all": [READS, low]})],
                amount={"required": False})  # fmt: skip
    assert len(warnings(doc)) == 1


def test_a_step_skipped_when_the_person_is_empty() -> None:
    empty = {"not": {"field": "owner", "op": "is_set"}}
    quiet([step("pick", "owner"), step("visit", performer=OWNER, skip_if=empty)],
          owner={"required": False})  # fmt: skip


def test_a_field_required_by_the_rule_that_reads_it() -> None:
    """A field asked only of some cases, read only for them."""
    doc = build(
        [step("price", "both"), step("a", skip_if={"all": [READS, SKIP]})],
        both={"type": "text"},
        amount={"required": False, "required_if": SKIP},
    )
    del doc["forms"]["amount"]
    doc["forms"]["both"]["sections"][0]["rows"] = [[{"field": "size"}], [{"field": "amount"}]]
    assert warnings(doc) == []


def test_a_count_of_no_rows_is_zero() -> None:
    rule = {"count": "rows", "op": "gt", "value": 2}
    quiet([step("list", "rows"), step("a", skip_if=rule)], rows={"type": "line_items"})


# ── what a rule answers when its field is empty (issue 492) ──

ASK = {"ask": {"department": "bd", "level": 2}}
BIG = {"field": "amount", "op": "gt", "value": 1_000_000}
OPTIONAL = {"amount": {"required": False}}


def told(when: Doc, **changed: Any) -> list[str]:
    """What the draft is told of a step skipped by `when`, `amount` being optional before it."""
    doc = build([step("a", "amount"), step("b", skip_if=when)], **(OPTIONAL | changed))
    return [e.message for e in validate(doc)] or warnings(doc)


def test_a_rule_that_says_what_an_empty_field_means_isnt_warned_about() -> None:
    [message] = told(BIG)
    assert "'amount', which may be empty" in message and "`if_empty`" in message
    for said in ("match", "no_match", ASK):
        assert told(BIG | {"if_empty": said}) == []


def test_a_field_a_rule_asked_for_is_filled_after_it() -> None:
    """Behind a rule that asked, or that a value was needed to pass, `amount` has one."""
    later = step("c", skip_if=BIG)

    def after(empty: Any) -> list[str]:
        branch = {"label": "Big", "when": BIG | {"if_empty": empty}, "steps": [later]}
        decision = {"key": "d", "name": "D", "branches": [branch], "otherwise": []}
        return warnings(build([step("a", "amount"), decision], **OPTIONAL))

    assert after(ASK) == [] and after("no_match") == []
    assert len(after("match")) == 1  # the branch an empty amount takes


def test_only_a_rule_a_case_can_wait_at_asks() -> None:
    asks = BIG | {"if_empty": ASK}
    after = {"tasks": [step("c")], "run_if": asks}
    [error] = validate(build([step("a", "amount")], after, **OPTIONAL))
    assert error.path == "flows[0].stages[1].run_if" and "can't wait here" in error.message
    routed = step("a", "amount", route=[{"label": "Big", "when": asks, "to": "b"}])
    linked = step("b", approval={"chain": [{"approver": L1, "when": asks}]})
    assert validate(build([routed, linked], **OPTIONAL)) == []


@pytest.mark.parametrize(
    ("changed", "ask", "why"),
    [
        ({}, {"department": "bd", "level": 7}, "level 7"),
        ({"amount": {"hidden": True}}, ASK["ask"], "nobody can be asked for 'amount'"),
        (
            {"amount": {"type": "computed", "formula": "size * 2", "required": False}},
            ASK["ask"],
            "it is computed",
        ),
    ],
)
def test_who_is_asked_exists_and_can_answer(changed: Any, ask: Doc, why: str) -> None:
    said = told(BIG | {"if_empty": {"ask": ask}}, **changed)
    assert any(why in m for m in said), said


def test_who_is_asked_sees_the_field() -> None:
    asks = BIG | {"if_empty": {"ask": L1}}
    doc = build([step("a", "amount"), step("b", skip_if=asks)], **OPTIONAL)
    for section in doc["forms"]["amount"]["sections"]:
        section["visible_to"] = ["bd:2"]
    assert any("bd L1 is asked for 'amount'" in e.message for e in validate(doc))


def test_one_rule_asks_one_person_for_a_field() -> None:
    """Two rules may ask different people (a step each); within one, nobody can tell whom."""
    other = BIG | {"value": 5, "if_empty": {"ask": L1}}
    said = told({"any": [BIG | {"if_empty": ASK}, other]})
    assert any("one rule asks two different people for 'amount'" in m for m in said), said
    assert told({"any": [BIG | {"if_empty": ASK}, other | {"if_empty": ASK}]}) == []


@pytest.mark.parametrize("name", ["b__ask0_amount", "b__ask0_1_amount"])
def test_no_step_takes_the_name_of_one_that_asks(name: str) -> None:
    doc = build([step(name)])
    assert any("'__ask<n>_' is reserved" in e.message for e in validate(doc))


# ── two steps that may be open at once and fill the same field (issue 477) ──

BRANCH = {"field": "size", "op": "gt", "value": 1}


def clashes(doc: Doc) -> list[str]:
    assert validate(doc) == []
    found = overwrites(WorkflowV1.model_validate(doc))
    return [f"{o.path}: {o.message}" for o in found if o.kind == "at_once"]


A, B = step("a", "amount"), step("b", "amount")
LANES: Doc = {"key": "both", "lanes": [[A], [B]]}


def decision(mode: str) -> Doc:
    return {
        "key": "d",
        "name": "D",
        "mode": mode,
        "branches": [
            {"label": "A", "when": BRANCH, "steps": [A]},
            {"label": "B", "when": BRANCH | {"value": 2}, "steps": [B]},
        ],
        "otherwise": [],
    }


BESIDE = [{"tasks": [step("x", "note")]}, {"tasks": [A]}, {"tasks": [B], "after": ["s0"]}]


@pytest.mark.parametrize(
    ("stages", "where"),
    [
        ([[LANES]], "flows[0].stages[0].tasks[0].lanes[1][0]"),
        ([[decision("all")]], "flows[0].stages[0].tasks[0].branches[1].steps[0]"),
        (BESIDE, "flows[0].stages[2].tasks[0]"),
        (
            [
                {
                    "tasks": [A],
                    "watch": [{"key": "w", "when": BRANCH, "then": {"add_step": B}}],
                }
            ],
            "flows[0].stages[0].watch[0].then.add_step",
        ),
        # the milestone's stage goes on: `b` comes after its step, `a` after that
        (
            [
                {"tasks": [step("x", "note"), A]},
                {"tasks": [B], "after": [{"stage": "s0", "step": "x"}]},
            ],
            "flows[0].stages[1].tasks[0]",
        ),
    ],
)
def test_two_steps_open_at_once_are_warned_of(stages: list[Any], where: str) -> None:
    (one,) = clashes(build(*stages))
    assert one.startswith(f"{where}: ")
    assert "'a' and 'b' may be open at once and both fill 'amount'" in one


@pytest.mark.parametrize(
    "stages",
    [
        [[A, B]],
        [[A], [B]],
        [{"tasks": [A]}, {"tasks": [B], "after": [{"stage": "s0", "needs": "ended"}]}],
        [[decision("first")]],
        # over before the milestone lets `b` start
        [
            {"tasks": [A, step("x", "note"), step("y")]},
            {"tasks": [B], "after": [{"stage": "s0", "step": "x"}]},
        ],
    ],
)
def test_steps_one_after_the_other_are_not(stages: list[Any]) -> None:
    assert clashes(build(*stages)) == []


def test_a_field_the_last_one_wins_is_not() -> None:
    assert clashes(build([LANES], amount={"on_conflict": "last_wins"})) == []


def test_a_stage_a_start_rule_opens_early() -> None:
    doc = build([A], [B])
    assert clashes(doc) == []
    rule = {"key": "soon", "label": "Start B", "opens": {"stage": "s1"}, "who": [{"role": "cfo"}]}
    doc["flows"][0]["start_rules"] = [rule]
    assert len(clashes(doc)) == 1


def test_a_stage_after_some_of_several_runs_beside_the_others() -> None:
    """Issue 547: only what each way to meet the `any` waited for is over."""
    start, one, two = [step("x")], [A], [step("c", "note")]
    side = {"after": ["s0"]}

    def told(need: int, **last: Any) -> list[str]:
        after = {"after": [{"any": ["s1", "s2"], "at_least": need}], **last}
        stages = [{"tasks": one} | side, {"tasks": two} | side, {"tasks": [B]} | after]
        return clashes(build(start, *stages))

    assert len(told(1)) == 1  # `c` was enough: `a` may still be open
    assert told(2) == []
    start = [A]  # before them all, whichever was enough
    one = [step("d", "note")]
    two = [step("c")]
    assert told(1) == []


def test_a_step_that_waits_for_another_is_not_open_with_it() -> None:
    """Issue 548: a step's own `after`, in a stage beside or in a lane of the same one."""

    def waits(sid: str, *after: Any, **more: Any) -> Doc:
        triggers = [x if "any" in x else {"needs": "ended"} | x for x in after]
        return step(sid, "amount", after=triggers, **more)

    a, x, start = {"stage": "s1", "step": "a"}, {"stage": "s1", "step": "x"}, [step("w")]
    first = {"tasks": [A, step("x", "note")], "after": ["s0"]}

    def beside(*last: Any) -> list[str]:
        return clashes(build(start, first, {"tasks": list(last), "after": ["s0"]}))

    assert len(beside(B)) == 1
    assert beside(waits("b", a)) == []
    assert beside(waits("b", x)) == []  # `a` comes before `x`
    assert beside(waits("b", {"stage": "s1"})) == []
    assert beside(step("c", None, after=[{**a, "needs": "ended"}]), B) == []  # as `b` after it
    assert len(beside(B, step("c", None, after=[{**a, "needs": "ended"}]))) == 1

    # in a branch, `c` may not have run, and so not have waited
    c = step("c", None, after=[{**a, "needs": "ended"}])
    maybe = decision("first") | {"branches": [{"label": "C", "when": BRANCH, "steps": [c]}]}
    assert len(beside(maybe, B)) == 1

    # some of several: only what each way to meet it is past
    other = {"stage": "s0", "step": "w"}
    assert len(beside(waits("b", {"any": [a, x]}, if_not_met="skip"))) == 0
    assert len(beside(waits("b", {"any": [a, other]}, if_not_met="skip"))) == 1

    # lanes of one stage
    mine = {"stage": "s0", "step": "a"}
    lanes = LANES | {"lanes": [[A], [waits("b", mine)]]}
    assert clashes(build([lanes])) == []


def test_a_side_step_is_beside_what_comes_after_it() -> None:
    """Greptile on #623: the case goes on past it as it opens (issue 507), and its stage ends
    without it."""
    side = A | {"holds_stage": False}

    def warned(*stages: Any) -> bool:
        found = clashes(build(*stages))
        assert all("may be open at once and both fill 'amount'" in m for m in found)
        return len(found) == 1

    assert warned([side, B])
    assert warned([side, step("x", "note"), B])
    assert not warned([B, side])  # it opens once `b` is done
    lanes = {"key": "p", "lanes": [[side], [step("x", "note")]]}
    assert warned([lanes, B])
    # its stage is over: it is open still, unless that closes it
    assert warned([side], [B]) and warned([side], [step("x", "note")], [B])
    assert warned([side | {"at_stage_end": "move_to_case"}], [B])
    closed = side | {"at_stage_end": "close"}
    assert warned([closed, B]) and not warned([closed], [B])
    # a step after it lets the next stage start: its own stage may go on, and it with it
    early = {"tasks": [B], "after": [{"stage": "s0", "step": "x"}]}
    assert warned({"tasks": [closed, step("x", "note"), step("y")]}, early)
    # a watch's step, too
    watch = {"key": "w", "when": BRANCH, "then": {"add_step": side}}
    assert warned({"tasks": [step("x", "note")], "watch": [watch]}, [B])


def test_a_broadcast_is_beside_its_stages() -> None:
    doc = build([A], [step("c", "note")])
    doc["flows"][0]["broadcasts"] = [
        {"key": "again", "label": "Again", "stages": ["s0"], "step": B}
    ]
    (one,) = clashes(doc)
    assert one.startswith("flows[0].broadcasts[0].step: ")
    doc["flows"][0]["broadcasts"][0]["stages"] = ["s1"]
    assert clashes(doc) == []


def test_a_broadcast_is_beside_the_stages_beside_its_own() -> None:
    """`b` opens in s1, which runs with s2, where `a` fills the same field."""
    beside = {"after": ["s0"]}
    doc = build([step("x")], {"tasks": [step("c", "note")]} | beside, {"tasks": [A]} | beside)
    sent = {"key": "again", "label": "Again", "stages": ["s1"], "step": B}
    doc["flows"][0]["broadcasts"] = [sent]
    (one,) = clashes(doc)
    assert "'b' and 'a' may be open at once and both fill 'amount'" in one
    doc["flows"][0]["stages"][2]["after"] = ["s1"]  # one after the other: over by then
    assert clashes(doc) == []
    doc["flows"][0]["stages"][2]["after"] = ["s0"]
    sent["stages"] = ["s0"]
    assert clashes(doc) == []


def test_cleanups_of_different_stages_are_beside_each_other() -> None:
    """Greptile on #623: the close opens each finished stage's at once; one stage's go in order."""
    doc = build(
        {"tasks": [step("x", "note")], "cleanup": [step("c", "note"), A]},
        {"tasks": [step("y")], "cleanup": [B]},
    )
    (one,) = clashes(doc)
    assert one.startswith("flows[0].stages[1].cleanup[0]: ")
    assert "'a' and 'b' may be open at once and both fill 'amount'" in one
    # one after the other, and a step of a stage is over or gone once the case closes
    assert clashes(build({"tasks": [step("x", "amount")], "cleanup": [A, B]}, [step("y")])) == []


def test_only_an_answer_can_be_settled() -> None:
    twice = {
        "type": "computed",
        "label": "Twice",
        "formula": "size * 2",
        "on_conflict": "last_wins",
    }
    doc = build([step("a", "size")], twice=twice)
    assert "on_conflict" in str(validate(doc))


# ── a deadline that ends a step (issue 516) ──


def late(do: str, **more: Any) -> Doc:
    return {"sla": {"due": "P1D", "on_breach": {"after": "P9D", "do": do, **more}}}


def test_a_step_its_deadline_answers_leaves_its_form_empty() -> None:
    buttons = {"outcomes": [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No"}]}
    pick, visit = step("pick", "owner", **buttons), step("visit", performer=OWNER)
    assert errors(build([pick, visit])) == []
    [message] = errors(build([pick | late("outcome", outcome="no"), visit]))
    assert "step 'pick' passes its deadline" in message
    # filled before it, or the case goes no further: nothing to say
    twice = [step("first", "owner"), pick | late("outcome", outcome="no"), visit]
    assert errors(build(twice)) == errors(build([pick | late("reject_case"), visit])) == []


def test_a_stage_its_deadline_ends_leaves_the_rest_empty() -> None:
    pick, visit = step("pick", "owner"), step("visit", performer=OWNER)
    [message] = errors(build([pick | late("end_stage")], [visit]))
    assert "step 'pick' passes its deadline" in message
    chain = {"approval": {**approved({"department": "bd", "level": 2}), **late("end_stage")}}
    other = step("other", "amount", **chain)
    [message] = errors(build([other, pick], [visit]))
    assert "the approval of step 'other' passes its deadline" in message


def test_a_step_sent_back_late_is_asked_again() -> None:
    first, pick = step("first"), step("pick", "owner") | late("send_back", to="first")
    assert errors(build([first, pick, step("visit", performer=OWNER)])) == []
    [message] = errors(build([first, step("visit", performer=OWNER), pick]))
    assert "no earlier step fills it" in message


# ── a case placed past an allocation (issue 530) ──


def placed(doc: Doc, done: set[str], **values: Any) -> dict[str, list[str]]:
    assert validate(doc) == []
    return Placed(WorkflowV1.model_validate(doc), "site").without_holder(done, values)


def test_a_case_past_its_allocation_names_each_step_nobody_would_have() -> None:
    doc = build(
        [step("allot", "owner")],
        [step("visit", performer=OWNER)],
        [step("audit", performer=OWNER), step("file")],
    )
    assert placed(doc, {"s0"}) == {"owner": ["Visit", "Audit"]}
    assert placed(doc, {"s0", "s1"}, owner="") == {"owner": ["Audit"]}
    assert placed(doc, {"s0"}, owner="u-1") == {}
    assert placed(doc, set()) == {}  # its own allocation is still to come
    assert placed(doc, {"s0", "s1", "s2"}) == {}


def test_a_fallback_or_a_later_allocation_holds_the_step() -> None:
    fallback = {**OWNER, "fallback": {"role": "cfo"}}
    doc = build(
        [step("allot", "owner")],
        [step("visit", performer=fallback)],
        [step("again", "owner"), step("audit", performer=OWNER)],
    )
    assert placed(doc, {"s0"}) == {}


def test_a_later_step_that_asks_again_after_the_reader_is_too_late() -> None:
    doc = build(
        [step("allot", "owner")], [step("visit", performer=OWNER)], [step("again", "owner")]
    )
    assert placed(doc, {"s0"}) == {"owner": ["Visit"]}


def test_the_values_a_case_came_with_decide_what_it_skips() -> None:
    doc = build([step("allot", "owner")], [step("visit", performer=OWNER, skip_if=SKIP)])
    assert placed(doc, {"s0"}, size=9) == {}
    assert placed(doc, {"s0"}, size=2) == {"owner": ["Visit"]}
    assert placed(doc, {"s0"}) == {"owner": ["Visit"]}  # an empty size skips nothing


def test_a_rule_on_today_decides_what_a_placed_case_skips() -> None:
    """Issue 497: a row whose licence runs for years needs no one to renew it."""
    runs = {"field": "expiry", "op": "on_or_after", "value": "P30D"}
    expiry = {"type": "date", "label": "Expiry"}
    last = [step("visit", performer=OWNER, skip_if=runs)]
    doc = build([step("allot", "owner")], last, start="expiry", expiry=expiry)
    assert placed(doc, {"s0"}, expiry="2099-01-01") == {}
    assert placed(doc, {"s0"}, expiry="2020-01-01") == {"owner": ["Visit"]}


def test_an_empty_field_of_any_type_doesnt_count_as_filled() -> None:
    known = {"field": "size", "op": "is_set"}
    doc = build([step("allot", "owner")], [step("visit", performer=OWNER, skip_if=known)])
    assert placed(doc, {"s0"}) == {"owner": ["Visit"]}
    assert placed(doc, {"s0"}, size=0) == {}


def test_a_total_of_an_empty_field_doesnt_count_as_filled() -> None:
    known = {"field": "total", "op": "is_set"}
    last = [step("sum", "total"), step("visit", performer=OWNER, skip_if=known)]
    total = {"type": "computed", "label": "Total", "formula": "size * 2"}
    hidden = {"hidden": True}
    doc = build([step("allot", "owner")], last, start="amount", size=hidden, total=total)
    doc["forms"]["total"]["sections"][0]["rows"].append([{"field": "size"}])
    assert placed(doc, {"s0"}) == {"owner": ["Visit"]}
    assert placed(doc, {"s0"}, size=3) == {}


def test_rows_alike_to_every_rule_are_looked_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = build([step("allot", "owner")], [step("visit", performer=OWNER, skip_if=SKIP)])
    many = Placed(WorkflowV1.model_validate(doc), "site")
    looked, look = [], many._look
    monkeypatch.setattr(many, "_look", lambda *a: looked.append(a) or look(*a))
    found = [many.without_holder({"s0"}, {"size": n / 100}) for n in range(1, 1001)]
    assert len(looked) == 2 and [bool(f) for f in found] == [n <= 500 for n in range(1, 1001)]


def test_an_approver_named_by_a_field_counts_as_a_holder() -> None:
    chain = [{"approver": OWNER, "when": {"field": "owner", "op": "is_set"}}]
    sure = [{"approver": OWNER}]
    for links, found in ((chain, {}), (sure, {"owner": ["Visit"]})):
        doc = build([step("allot", "owner")], [step("visit", "note", approval={"chain": links})])
        assert placed(doc, {"s0"}) == found


@pytest.mark.parametrize(
    "entry, unmet, warned",
    [
        ({"stage": "s0", "step": "pick"}, "skip", 0),
        ({"stage": "s0", "step": "pick"}, "start", 1),
        ({"stage": "s0", "step": "pick"}, "wait", 1),  # someone may start it without
        ({"stage": "s0", "step": "pick", "needs": "ended"}, None, 1),
        ("s0", {"reason": "No owner"}, 0),
        ("s0", "start", 1),
        ({"stage": "s0", "needs": "ended"}, None, 1),
    ],
)
def test_what_a_stage_can_read_once_its_trigger_is_met(entry: Any, unmet: Any, warned: int) -> None:
    """Issues 546 and 483: a whole stage that completed, or a step that went on, handed over what
    it filled."""
    chain = {"chain": [{"approver": {"department": "bd", "level": 2}}], "on_reject": "end_stage"}
    pick = (
        [step("pick", "owner", skip_if=SKIP)]
        if isinstance(entry, dict) and "step" in entry
        else [step("check", approval=chain), step("pick", "owner")]
    )
    last = {"tasks": [step("last", performer=OWNER)], "after": [entry]}
    doc = build(pick, last | ({"if_not_met": unmet} if unmet else {}))
    assert len(errors(doc)) == warned


def after_step(name: str, **more: Any) -> Doc:
    return {"after": [{"stage": "s0", "step": name, **more}], "if_not_met": "skip"}


def test_a_trigger_its_deadline_may_answer_leaves_its_form_empty() -> None:
    """Issue 483: such a step goes on without its form, unless another button is waited for."""
    buttons = {"outcomes": [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No"}]}
    pick = step("pick", "owner", **buttons) | late("outcome", outcome="no")
    visit = {"tasks": [step("visit", performer=OWNER)]}
    [message] = errors(build([pick, step("beside")], visit | after_step("pick")))
    assert "step 'pick' passes its deadline" in message
    assert errors(build([pick, step("beside")], visit | after_step("pick", outcome="ok"))) == []


def test_a_later_step_may_empty_what_the_trigger_filled() -> None:
    """Issue 483: the trigger's stage goes on, and may write the field again."""
    visit = {"tasks": [step("visit", performer=OWNER)]} | after_step("pick")
    assert errors(build([step("pick", "owner"), step("again", "owner")], visit)) == []
    doc = build([step("pick", "owner"), step("again")], visit)
    doc["fields"]["owner"]["required"] = False
    assert "optional in step 'pick'" in errors(doc)[0]


def test_a_field_shown_as_not_filled_yet_isnt_warned_of() -> None:
    first = [step("check", "amount", skip_if=SKIP)]
    show = step("see", show=["amount"])
    assert len(warnings(build(first, [show]))) == 1
    assert warnings(build(first, [show | {"show_unfilled": ["amount"]}])) == []


def test_a_stage_skipped_for_an_unmet_trigger_filled_nothing() -> None:
    """Issue 546: what the skipped stage would have filled may be missing after it."""
    first = [step("check", skip_if=SKIP)]
    mid = {"tasks": [step("pick", "owner")], "after": [{"stage": "s0", "step": "check"}],
           "if_not_met": "skip"}  # fmt: skip
    ended = {"tasks": [step("last", performer=OWNER)], "after": [{"stage": "s1", "needs": "ended"}]}
    met = ended | {"after": ["s1"], "if_not_met": "skip"}
    assert len(errors(build(first, mid, ended))) == 1
    assert errors(build(first, mid, met)) == []


@pytest.mark.parametrize(
    ("fill", "at_least", "warned"),
    [
        (("s1",), 1, 1),  # s2 alone may have started it
        (("s1", "s2"), 1, 1),
        (("s1", "s2", "s3"), 1, 0),
        (("s1", "s2"), 2, 0),  # any two of the three hold one that filled it
        (("s1",), 2, 1),
        (("s1",), 3, 0),
    ],
)
def test_after_some_of_several_only_what_every_way_in_filled_is_there(
    fill: tuple[str, ...], at_least: int, warned: int
) -> None:
    """Issue 547."""
    some = [
        {"tasks": [step(f"p{i}", "owner" if f"s{i}" in fill else "note")], "after": ["s0"]}
        for i in (1, 2, 3)
    ]
    last = {"tasks": [step("last", performer=OWNER)],
            "after": [{"any": ["s1", "s2", "s3"], "at_least": at_least}]}  # fmt: skip
    assert len(errors(build([step("first")], *some, last))) == warned


@pytest.mark.parametrize("unmet", ["skip", "start", "wait"])
@pytest.mark.parametrize(
    ("at_least", "skipped", "warned"),
    [
        (3, None, 0),  # none can fail: all three are always waited for
        (3, "s2", 1),  # s2 skipped answers it before s1 filled it
        (3, "s1", 1),
        (2, "s2", 1),  # met by s2 and s3
    ],
)
def test_only_a_trigger_that_can_fail_starts_a_stage_without_the_others(
    unmet: str, at_least: int, skipped: str | None, warned: int
) -> None:
    """Issue 547. `skip` starts it on success only."""
    some = [
        {"tasks": [step(f"p{i}", "owner" if i == 1 else "note")], "after": ["s0"]}
        | ({"run_if": SKIP} if skipped == f"s{i}" else {})
        for i in (1, 2, 3)
    ]
    last = {"tasks": [step("last", performer=OWNER)], "if_not_met": unmet,
            "after": [{"any": ["s1", "s2", "s3"], "at_least": at_least}]}  # fmt: skip
    if unmet == "skip" and at_least == 3:
        warned = 0
    assert len(errors(build([step("first")], *some, last))) == warned


@pytest.mark.parametrize(("unmet", "warned"), [("skip", 0), ("start", 1), ("wait", 1)])
def test_a_stage_that_starts_without_its_step_doesnt_have_what_it_fills(
    unmet: str, warned: int
) -> None:
    """Issues 483 and 547: only a trigger that is met hands over what its step filled."""
    after = {"stage": "s0", "step": "allot"}
    for entry in (after, {"any": [after]}):
        last = {"tasks": [step("last", performer=OWNER)], "after": [entry], "if_not_met": unmet}
        doc = build([step("allot", "owner", skip_if=SKIP), step("rest")], last)
        assert len(errors(doc)) == warned, entry


def test_a_button_in_a_choice_hands_over_what_its_step_filled() -> None:
    """Issues 483 and 547."""
    yes = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]
    after = [{"any": [{"stage": "s0", "step": "allot", "outcome": "yes"}]}]
    last = {"tasks": [step("last", performer=OWNER)], "after": after, "if_not_met": "skip"}
    assert errors(build([step("allot", "owner", outcomes=yes)], last)) == []


@pytest.mark.parametrize(("at_least", "nobody"), [(1, True), (2, True), (3, False)])
def test_a_stage_behind_a_placed_case_counts_as_one_of_several(at_least: int, nobody: bool) -> None:
    """Issues 530 and 547: s1 is over without an owner. At least 1: enough. 2: s3 may be the other,
    which fills none. 3: s2 has to be."""
    fills = (1, 2, 3) if at_least == 1 else (1, 2)
    some = [
        {"tasks": [step(f"p{i}", "owner" if i in fills else "note")], "after": ["s0"]}
        for i in (1, 2, 3)
    ]
    last = {"tasks": [step("last", performer=OWNER)],
            "after": [{"any": ["s1", "s2", "s3"], "at_least": at_least}]}  # fmt: skip
    found = placed(build([step("first")], *some, last), {"s0", "s1"})
    assert found == ({"owner": ["Last"]} if nobody else {})

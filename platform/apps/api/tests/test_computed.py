"""#53: computed fields are computed by the API from the form's values, whatever was sent."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from zm_api import connections, corrections, imports, tasks

FORM = {
    "schema": {
        "properties": {
            "items": {"type": "array", "x-zm-type": "line_items"},
            "rate": {"type": "number", "x-zm-type": "number"},
            "total": {
                "type": "number",
                "x-zm-type": "computed",
                "x-zm-formula": "sum(items) * rate",
            },
            "doubled": {"type": "number", "x-zm-type": "computed", "x-zm-formula": "total * 2"},
            "free": {"type": "number", "x-zm-type": "computed"},
        }
    }
}


def test_computed_values_replace_what_was_sent_and_chain() -> None:
    sent = {
        "items": [{"label": "A", "amount": 10}, {"label": "B", "amount": 5}],
        "rate": 2,
        "total": 999,
        "doubled": -1,
    }
    assert tasks.with_computed(FORM, sent) == {
        "items": sent["items"],
        "rate": 2,
        "total": 30.0,
        "doubled": 60.0,
    }


def test_a_value_that_cant_be_computed_is_null_so_no_older_one_stays_latest() -> None:
    """#53 review: a blank input stores null, not nothing, so a rework that blanks it doesn't
    leave the last value standing as the latest."""
    assert tasks.with_computed(FORM, {"items": [], "total": 5}) == {
        "items": [],
        "total": None,
        "doubled": None,
    }
    # a computed field without a formula (before #53) has no value: one sent isn't taken
    assert "free" not in tasks.with_computed(FORM, {"free": 3})


def test_an_absent_line_items_list_is_unknown_not_zero() -> None:
    """#53 review: `with_computed(F, {"rate": 2})` stored `total: 0.0`. Only an explicit `[]`
    sums to 0."""
    found = tasks.with_computed(FORM, {"rate": 2})
    assert found["total"] is None
    assert tasks.with_computed(FORM, {"items": [], "rate": 2})["total"] == 0.0


def test_a_computed_field_reading_a_field_hidden_from_the_sender_keeps_its_stored_value() -> None:
    """#53 review: L1 can't send `items` (hidden from them), so their submit leaves `total` and
    `doubled` (which reads it) alone instead of overwriting the real values."""
    shown = {"rate", "total", "doubled"}
    assert tasks.with_computed(FORM, {"rate": 2, "total": 7}, shown) == {"rate": 2}
    # with `items` on their form, it is theirs
    assert tasks.with_computed(FORM, {"rate": 2, "items": []}, shown | {"items"})["doubled"] == 0.0


def test_an_int_too_big_for_a_float_or_an_infinite_result_is_no_value_not_a_crash() -> None:
    """#53 review: a number field sent as 10**400 (JSON allows it) or a product past 1e308
    must store no number, never raise (OverflowError) or store Infinity."""
    big = {"items": [{"label": "A", "amount": 10**400}], "rate": 2}
    assert tasks.with_computed(FORM, big)["total"] is None
    huge = {"items": [{"label": "A", "amount": 1e308}], "rate": 10}
    assert tasks.with_computed(FORM, huge)["total"] is None


def test_values_sent_for_computed_fields_never_reach_validation() -> None:
    assert tasks.without_computed(FORM, {"rate": 1, "total": 5, "free": 2}) == {"rate": 1}


def case_forms(**each: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """A budget step, then an actuals step whose variance reads both; `each`: the budget step's
    for-each."""
    number = {"type": "number", "x-zm-type": "number"}
    computed = {"type": "number", "x-zm-type": "computed"}
    budget = {"budget": number, "budget_gst": {**computed, "x-zm-formula": "budget * 1.18"}}
    actual = {
        "actual": number,
        "variance": {**computed, "x-zm-formula": "actual - budget_gst"},
        "double": {**computed, "x-zm-formula": "variance * 2"},
    }
    forms = {k: {"schema": {"properties": p}} for k, p in (("t1", budget), ("t2", actual))}
    steps: list[Any] = [{"id": "t1", "name": "T1", "form": "f1"}]
    workflow = {
        "forms": {"f1": {"sections": [{"rows": [[{"field": f} for f in budget]]}]}},
        "flows": [
            {"key": "f", "stages": [{"key": "s", "tasks": [{**each, "steps": steps}]}]}
            if each
            else {"key": "f", "stages": [{"key": "s", "tasks": steps}]}
        ],
    }
    return workflow, forms


def test_a_variance_over_two_steps_is_right_after_each_submit() -> None:
    """Issue 475."""
    workflow, forms = case_forms()
    case: dict[str, Any] = {}

    def submit(step: str, **values: Any) -> dict[str, Any]:
        own = tasks.with_computed(forms[step], values)
        case.update(own | tasks.recomputed(workflow, forms, step, own, case))
        return case

    submit("t1", budget=100)
    assert case == {"budget": 100, "budget_gst": 118.0}  # nothing of a step nobody did yet
    submit("t2", actual=130)
    assert (case["variance"], case["double"]) == (12.0, 24.0)
    submit("t1", budget=50)  # sent back and changed: the later step's variance follows
    assert (case["variance"], case["double"]) == (71.0, 142.0)
    submit("t1", budget=None)
    assert (case["variance"], case["double"]) == (None, None)
    submit("t1", budget=100)
    submit("t2", actual=118)
    assert case["variance"] == 0.0


def test_an_earlier_step_changes_only_what_reads_it_and_what_is_shown() -> None:
    workflow, forms = case_forms()
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    assert tasks.recomputed(workflow, forms, "t1", {"budget": 100, "budget_gst": 118.0}, case) == {}
    # hidden by its form's rule, it was stored as null, and stays it
    forms["t2"]["schema"]["properties"]["double"]["x-zm-visible-if"] = {
        "field": "actual",
        "op": "gt",
        "value": 1000,
    }
    changed = {"budget": 200, "budget_gst": 236.0}
    found = tasks.recomputed(workflow, forms, "t1", changed, case | {"double": None})
    assert found == {"variance": -106.0}


def test_a_result_no_form_shows_any_more_is_cleared() -> None:
    """Greptile on #619: a rule that hides it leaves no old value for later rules to read."""
    workflow, forms = case_forms()
    hidden = {"field": "budget", "op": "gt", "value": 90}
    forms["t2"]["schema"]["properties"]["variance"]["x-zm-visible-if"] = hidden
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    found = tasks.recomputed(workflow, forms, "t1", {"budget": 50, "budget_gst": 59.0}, case)
    assert found == {"variance": None, "double": None}
    # on its own step too, and shown again it is worked out
    own = {"actual": 118}
    assert tasks.recomputed(workflow, forms, "t2", own, case | {"budget": 50}) == {
        "variance": None,
        "double": None,
    }
    again = tasks.recomputed(
        workflow, forms, "t1", {"budget": 100, "budget_gst": 118.0}, case | dict.fromkeys(found)
    )
    assert again == {"variance": 12.0, "double": 24.0}
    # one nothing changed of is left as it is
    assert tasks.recomputed(workflow, forms, "sync", {"other": 1}, case | {"budget": 50}) == {}


def test_a_formula_over_an_older_field_without_one_is_left_as_it_was() -> None:
    """Greptile on #622: computed fields from before formulas are still read (#53)."""
    workflow, forms = case_forms()
    props = forms["t1"]["schema"]["properties"]
    props["free"] = {"type": "number", "x-zm-type": "computed"}
    props["total"] = {**props["free"], "x-zm-formula": "free * 2"}
    case = {"budget": 100, "budget_gst": 118.0, "free": 3, "total": 6}
    found = tasks.recomputed(workflow, forms, "t1", {"budget": 50, "budget_gst": 59.0}, case)
    assert found == {}


def test_another_items_value_is_never_read() -> None:
    """Inside a for-each the case's latest value may be another item's (issue 218)."""
    workflow, forms = case_forms(for_each="sites")
    forms["t1"]["schema"]["properties"]["share"] = {
        "type": "number",
        "x-zm-type": "computed",
        "x-zm-formula": "budget * 2",
    }
    # `budget` is hidden from this sender: the case's is another item's
    assert tasks.recomputed(workflow, forms, "t1", {}, {"budget": 7}) == {}


def connector_forms() -> tuple[dict[str, Any], dict[str, Any]]:
    """`case_forms` with a budget only a connector fills: no form has it."""
    workflow, forms = case_forms()
    del forms["t1"]["schema"]["properties"]["budget"]
    return workflow, forms


def test_a_formula_reads_a_field_only_a_connector_fills() -> None:
    """Greptile on #619: the submit crashed on it."""
    workflow, forms = connector_forms()
    case = {"budget": 100, "budget_gst": 118.0}
    own = tasks.with_computed(forms["t2"], {"actual": 130})
    found = tasks.recomputed(workflow, forms, "t2", own, case)
    assert found == {"variance": 12.0, "double": 24.0}
    # the connector runs again: what reads it follows
    case |= {"actual": 130, **found}
    again = tasks.recomputed(workflow, forms, "sync", {"budget": 50}, case)
    assert again == {"budget_gst": 59.0, "variance": 71.0, "double": 142.0}


def test_a_correction_and_an_import_read_a_connectors_field_too() -> None:
    _, forms = connector_forms()
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    found: Any = SimpleNamespace(forms=forms, current=case)
    assert corrections._recomputed(found, "actual", 118) == {"variance": 0.0, "double": 0.0}
    row: Any = SimpleNamespace(values={"budget": 100, "actual": 130})
    imports.with_formulas(forms, [row])
    assert (row.values["budget_gst"], row.values["variance"]) == (118.0, 12.0)


def test_a_blank_answer_is_read_as_empty_not_as_what_the_case_had() -> None:
    """Greptile on #619: the browser leaves a cleared field out."""
    workflow, forms = case_forms()
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    found = tasks.recomputed(workflow, forms, "t2", {}, case, blank={"actual"})
    assert found == {"variance": None, "double": None}
    # inside a for-each too, where the case's value may be another item's
    workflow, forms = case_forms(for_each="sites")
    forms["t1"]["schema"]["properties"]["rate"] = {"type": "number", "x-zm-type": "number"}
    forms["t1"]["schema"]["properties"]["budget_gst"]["x-zm-formula"] = "budget * tax"
    found = tasks.recomputed(workflow, forms, "t1", {}, {"tax": 2, "budget": 7}, blank={"budget"})
    assert found["budget_gst"] is None


def follow(case: dict[str, Any], answered: set[str], key: str, **values: Any) -> dict[str, Any]:
    """`tasks.follow` for a submit of step `key`, whose form showed all its fields, on a case that
    has `case`; `answered`: the fields that step had answered before."""
    workflow, forms = case_forms()

    class Conn:
        async def execute(self, sql: Any, params: dict[str, Any]) -> list[Any]:
            if "app.submissions" in str(sql):
                assert params["k"] == key
                return [SimpleNamespace(field=f) for f in sorted(answered & set(params["f"]))]
            return [SimpleNamespace(field=f, value=v) for f, v in case.items() if f in params["f"]]

    asked = forms[key]["schema"]["properties"]
    conn: Any = Conn()
    of: Any = SimpleNamespace(id=1)
    release = SimpleNamespace(workflow=workflow, forms=forms)
    own = tasks.with_computed(forms[key], values)
    return asyncio.run(tasks.follow(conn, of, key, own, release, asked))


def test_a_cleared_answer_is_cleared_on_the_case_and_every_later_formula() -> None:
    """The step's earlier answer goes too: the next submit of another step would read it again."""
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    sent = follow(case, {"actual"}, "t2")
    assert sent == {"actual": None, "variance": None, "double": None}
    later = follow(case | sent, {"budget"}, "t1", budget=50)
    assert later == {"budget": 50, "budget_gst": 59.0}  # still nothing to compare
    # the earlier step's input, cleared: the later step's variance follows
    sent = follow(case, {"budget"}, "t1")
    assert sent == {"budget": None, "budget_gst": None, "variance": None, "double": None}


def test_a_field_left_blank_that_only_another_step_answered_keeps_its_value() -> None:
    case = {"budget": 100, "budget_gst": 118.0, "actual": 130, "variance": 12.0, "double": 24.0}
    # this step's own formula is blank, as its form showed it; the case's `actual` stands
    assert follow(case, set(), "t2") == {"variance": None, "double": None}


class Case:
    """A case's saved values, for `tasks._followed`; `levels`: the submitter's memberships."""

    def __init__(self, forms: Any, workflow: Any, values: dict[str, Any]) -> None:
        self.release = SimpleNamespace(workflow=workflow, forms=forms)
        self.values, self.levels = values, {"bd": 1}
        self.locked = False

    async def execute(self, query: Any, params: dict[str, Any]) -> Any:
        sql = str(query)
        if "from app.releases" in sql:
            return SimpleNamespace(one=lambda: self.release)
        if "from app.cases" in sql:
            assert "for no key update" in sql
            self.locked = True
            named = dict.fromkeys(("id", "code", "flow", "release_version", "created_at"), 1)
            row = {**named, "process_instance_id": "p"}
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))
        if "from app.memberships" in sql:
            return [SimpleNamespace(department=d, level=n) for d, n in self.levels.items()]
        assert self.locked and "from app.case_values" in sql, sql
        if "app.submissions" in sql:
            return []
        return [SimpleNamespace(field=f, value=self.values[f]) for f in params["f"]
                if f in self.values]  # fmt: skip

    def sent(self, key: str, hidden: frozenset[str] = frozenset(), **answers: Any) -> Any:
        """A step's submission as `submit` records it, worked out from what the case has now."""
        form, r = self.release.forms[key], self.release
        shown = form["schema"]["properties"].keys() - hidden
        own = tasks.with_computed(form, answers, shown)
        blank = shown - own.keys()
        more = tasks.recomputed(r.workflow, r.forms, key, own, self.values, blank)
        return SimpleNamespace(release_version=1, case_id=1, submitted_by=1, form_key=key,
                               created_at=None,
                               values=own | more)  # fmt: skip

    def save(self, sub: Any) -> dict[str, Any]:
        self.locked = False
        saved = asyncio.run(tasks._followed(self, sub))  # type: ignore[arg-type]
        self.values = self.values | saved
        return saved


def shown_forms(**each: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    workflow, forms = case_forms(**each)
    return workflow, {k: {**f, "layout": []} for k, f in forms.items()}


def test_steps_submitted_at_once_leave_the_formulas_right_whichever_is_saved_last() -> None:
    """Codex on #622: each was worked out before the other was saved."""
    workflow, forms = shown_forms()
    for order in ((0, 1), (1, 0)):
        case = Case(forms, workflow, {})
        for sub in (case.sent("t1", budget=100), case.sent("t2", actual=130)):
            case.save(sub)
        assert case.values["variance"] == 12
        both = case.sent("t1", budget=50), case.sent("t2", actual=80)
        assert both[0].values["variance"] == 71 and both[1].values["variance"] == -38
        for i in order:
            case.save(both[i])
        assert (case.values["variance"], case.values["double"]) == (21, 42)


def test_a_submission_saved_alone_is_saved_as_it_was_sent() -> None:
    workflow, forms = shown_forms()
    case = Case(forms, workflow, {"budget": 100, "budget_gst": 118.0, "actual": 130, "rate": 2})
    for key, answers in (("t2", {"actual": 130}), ("t2", {}), ("t1", {"budget": 50})):
        sub, before = case.sent(key, **answers), dict(case.values)
        assert before | case.save(sub) == before | sub.values
    # a field hidden from the sender is read from the case, not as an answer left blank
    section = {"rows": [[{"field": "actual"}]], "visible_to": ["legal"]}
    forms["t2"] |= {"layout": [section]}
    sub = case.sent("t2", hidden=frozenset({"actual"}))
    assert sub.values["variance"] == 71
    assert case.save(sub)["variance"] == 71
    # one its form's rule hides stays empty
    forms["t2"] |= {"layout": []}
    rule = {"field": "actual", "op": "gt", "value": 1000}
    forms["t2"]["schema"]["properties"]["variance"]["x-zm-visible-if"] = rule
    sub = case.sent("t2", actual=80)
    sub.values |= {"variance": None, "double": None}  # as `check` clears them
    assert case.save(sub)["variance"] is None


def test_without_a_formula_the_case_is_not_held() -> None:
    workflow, forms = shown_forms()
    for f in forms.values():
        for p in f["schema"]["properties"].values():
            p.pop("x-zm-formula", None)
    case = Case(forms, workflow, {})
    assert case.save(case.sent("t1", budget=1)) == {"budget": 1} and not case.locked


def test_a_submissions_values_are_as_new_as_their_writing() -> None:
    """One that waited for the case's lock is newer than what it waited for; a start's have the
    case's own time."""
    said: list[str] = []

    class Conn:
        async def execute(self, query: Any, rows: Any) -> None:
            said.append(str(query))

    conn: Any = Conn()
    for submission in (uuid.UUID(int=2), None):
        asyncio.run(tasks._insert_values(conn, uuid.UUID(int=1), {"a": 1}, 1, submission))
    assert ["clock_timestamp()" in s for s in said] == [True, False]


START = {
    "schema": {
        "properties": {
            "launch_rent": {
                "type": "number",
                "x-zm-type": "currency",
                "x-zm-default-from": {"field": "loi_rent", "edit": "editable"},
            },
            "agreed": {
                "type": "string",
                "x-zm-type": "text",
                "x-zm-default-from": {"field": "terms", "edit": "locked"},
            },
        }
    }
}


def test_a_field_opens_with_the_other_fields_latest_value() -> None:
    """Issue 475: the field's own value, once the case has one, before the other's; a locked
    field always has the other's, and is typed by hand only while the case has none."""
    assert tasks.starts_from(START) == {"launch_rent", "loi_rent", "agreed", "terms"}
    found = {"loi_rent": 100, "terms": "T", "agreed": "old"}
    assert tasks.starting(START, found) == ({"launch_rent": 100}, {"agreed": "T"})
    assert tasks.starting(START, found | {"launch_rent": 120})[0] == {"launch_rent": 120}
    assert tasks.starting(START, {"loi_rent": None}) == ({}, {})
    assert tasks.starting(START, {"loi_rent": "gone wrong", "terms": 5}) == ({}, {})
    # an option this release no longer has isn't locked in: it is picked by hand
    pick = {"enum": ["a", "b"], "x-zm-default-from": {"field": "was", "edit": "locked"}}
    held = {"schema": {"properties": {"now": pick}}}
    assert tasks.starting(held, {"was": "a"}) == ({}, {"now": "a"})
    assert tasks.starting(held, {"was": "gone"}) == ({}, {})
    # hidden from the user, or another item's: not read
    assert tasks.starting(START, found, unsure={"loi_rent", "terms"}) == ({}, {})
    marked = tasks.with_locked(START, {"agreed": "T"})["schema"]["properties"]
    assert marked["agreed"]["readOnly"] is True and "readOnly" not in marked["launch_rent"]
    assert "readOnly" not in START["schema"]["properties"]["agreed"]


def test_what_a_rule_table_fills_again_takes_the_formulas_over_it_along(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 557 beside 475: a case sent back runs the table again, after a later step recorded a
    result that reads its field."""
    kept: list[Any] = []

    async def follow(conn: Any, case: Any, key: str, values: Any) -> Any:
        return {**values, "fee": values["risk"] * 100}

    async def save_step(conn: Any, case: Any, **more: Any) -> Any:
        kept.append(more["values"])
        return None if len(kept) > 1 else "s1"

    async def run_of(conn: Any, task_id: str) -> Any:
        return connections.Run(kept[0], None, None)

    async def routing(conn: Any, case: Any, key: str, values: Any) -> Any:
        return values

    async def hold(conn: Any, case: Any) -> None:
        return None

    monkeypatch.setattr(tasks, "follow", follow)
    monkeypatch.setattr(tasks, "save_step", save_step)
    monkeypatch.setattr(tasks, "step_routing", routing)
    monkeypatch.setattr(connections, "_hold", hold)
    monkeypatch.setattr(connections, "run_of", run_of)

    @asynccontextmanager
    async def begin(*_: Any) -> Any:
        yield None

    monkeypatch.setattr(connections.uniques, "said", begin)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(begin=begin))
    case: Any = SimpleNamespace(id=uuid4())

    def run(risk: int) -> Any:
        return asyncio.run(connections.save_rule(ctx, case, "score", "x1", "risk", risk, uuid4()))

    assert run(16) == kept[0] == {"risk": 16, "fee": 1600}
    assert run(5) == {"risk": 16, "fee": 1600}  # tried again: what the first try saved


@pytest.mark.parametrize(
    ("op", "sent", "total"),
    [
        ("on_or_before", 26, None),
        ("on_or_before", 27, 6),
        ("on_or_after", 27, 6),  # shown when it was sent, hidden by the time it is saved
        ("on_or_after", 28, None),
    ],
)
def test_a_late_commit_reads_a_rule_on_today_as_when_it_was_sent(
    monkeypatch: pytest.MonkeyPatch, op: str, sent: int, total: int | None
) -> None:
    """Greptile on #654: hidden until the 27th, the total was sent as null on the 26th, and the
    engine has it so; saved days later, it isn't worked out again."""
    number = {"type": "number"}
    shown = {"field": "opens", "op": op, "value": "today"}
    fields = {
        "opens": {"type": "date", "label": "Opens"},
        "a": {**number, "label": "A"},
        "b": {**number, "label": "B"},
        "total": {"type": "computed", "label": "Total", "formula": "a + b", "visible_if": shown},
    }
    rule = {"x-zm-visible-if": shown, "x-zm-timezone": "Asia/Kolkata"}
    kinds = {"opens": {"x-zm-type": "date"}, "a": {"x-zm-type": "number"}}
    computed = {"x-zm-type": "computed", "x-zm-formula": "a + b", **rule}
    form = {"schema": {"properties": {**kinds, "total": computed}}, "layout": []}
    other = {"schema": {"properties": {"b": {"x-zm-type": "number"}}}, "layout": []}
    release = SimpleNamespace(workflow={"fields": fields}, forms={"k": form, "o": other})
    case = dict.fromkeys(tasks.Case.__dataclass_fields__)

    class Conn:
        async def execute(self, sql: Any, _: Any) -> Any:
            if "app.releases" in str(sql):
                return SimpleNamespace(one=lambda: release)
            if "app.memberships" in str(sql) or "group by form_key" in str(sql):
                return []
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: case))

    async def latest(*_: Any) -> dict:
        return {"b": 5}

    monkeypatch.setattr(tasks, "latest_values", latest)
    sub: Any = SimpleNamespace(
        values={"opens": "2026-10-27", "a": 1, "total": total},
        release_version=1, case_id="c", submitted_by="u", form_key="k",
        created_at=datetime(2026, 10, sent, 12, tzinfo=UTC),
    )  # fmt: skip
    assert asyncio.run(tasks._followed(Conn(), sub))["total"] == total  # type: ignore[arg-type]


def test_days_going_by_never_empty_a_saved_total() -> None:
    """The fee was shown when its step was sent; the rate changes once its date rule has turned."""
    start = {"field": "opens", "op": "on_or_after", "value": "today"}
    fee = {"x-zm-type": "computed", "x-zm-formula": "area * rate"}
    fee |= {"x-zm-visible-if": start, "x-zm-timezone": "Asia/Kolkata"}
    number = {"x-zm-type": "number"}
    first = {"opens": {"x-zm-type": "date"}, "area": number, "fee": fee}
    forms = {
        "a": {"schema": {"properties": first}, "layout": []},
        "b": {"schema": {"properties": {"rate": number}}, "layout": []},
    }
    case = {"opens": "2020-12-10", "area": 100, "rate": 5, "fee": 500}
    then = {"a": datetime(2020, 12, 1, tzinfo=UTC)}
    found = tasks.recomputed({"fields": {}}, forms, "b", {"rate": 6}, case, sent_at=then)
    assert found == {"fee": 600}
    # and one hidden when its step was sent stays so
    late = {"a": datetime(2020, 12, 11, tzinfo=UTC)}
    assert tasks.recomputed({"fields": {}}, forms, "b", {"rate": 6}, case, sent_at=late) == {
        "fee": None
    }

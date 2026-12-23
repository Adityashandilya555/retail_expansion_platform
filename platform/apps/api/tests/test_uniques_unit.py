"""Unique fields (#481) without the stack: what a sheet refuses, sample sites that would clash,
the words people read, and the clashes an owner's decision holds for. The rest runs on a real
database and engine (`test_uniques_integration`)."""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import imports, rehearsal, uniques
from zm_api.auth import RateLimit
from zm_api.errors import TooManyRequests
from zm_schema.uniques import Rule, fingerprint, rules_of

WORKFLOW: dict[str, Any] = {
    "fields": {
        "ca": {"type": "text", "label": "CA code"},
        "city": {"type": "text", "label": "City"},
        "no": {"type": "number", "label": "Plot number"},
    }
}


def rule(*fields: str, **more: Any) -> Rule:
    flow = {"key": "f", "unique": [{"key": "r", "fields": list(fields or ("ca",)), **more}]}
    return rules_of({**WORKFLOW, "flows": [flow]})[0]


def rows(*values: dict[str, Any]) -> list[imports.Planned]:
    return [
        imports.Planned(imports.RowPlan(row=n, ref=f"R-{n}", action="import"), values=v)
        for n, v in enumerate(values, 2)
    ]


def test_every_row_that_shares_a_value_is_refused_with_the_reason() -> None:
    planned = rows({"ca": "A1"}, {"ca": "a-1"}, {"ca": "B1"}, {"ca": "C1"}, {})
    held = {(rule().id, str(fingerprint(rule(), {"ca": "b1"}))): "MX-0004"}
    assert imports.shared_values(planned, [rule()], held) == []
    assert [p.plan.action for p in planned] == ["refuse", "refuse", "refuse", "import", "import"]
    assert [p.plan.errors for p in planned[:3]] == [
        ["CA code is also on row 3"],
        ["CA code is also on row 2"],
        ["CA code is already used by MX-0004"],
    ]


def test_a_row_skipped_already_takes_no_part_and_a_warning_refuses_nothing() -> None:
    planned = rows({"ca": "A1"}, {"ca": "A1"})
    planned[0].plan.action = "skip"
    assert imports.shared_values(planned, [rule()], {}) == []
    assert planned[1].plan.action == "import"
    planned = rows({"ca": "A1"}, {"ca": "A1"})
    said = imports.shared_values(planned, [rule(on_clash="warn")], {})
    assert len(said) == 2 and "an approver must accept it" in said[0]
    assert all(p.plan.action == "import" for p in planned)


def test_made_up_sites_never_clash() -> None:
    planned = rows({"ca": "A"}, {"ca": "A"}, {"ca": "B"})
    held = {(rule().id, str(fingerprint(rule(), {"ca": "b"}))): "MX-0001"}
    rehearsal.told_apart(WORKFLOW, planned, [rule()], held)
    assert [p.values["ca"] for p in planned] == ["A", "R-3", "R-4"]
    numbers = rows({"no": 1}, {"no": 1})
    rehearsal.told_apart(WORKFLOW, numbers, [rule("no")], {})
    assert [p.values for p in numbers] == [{"no": 1}, {}]


def test_the_other_case_is_named_only_to_who_may_see_it() -> None:
    both = rule("ca", "city", label="Site address")
    clash = uniques.Clash(both, uniques.Holder(uuid.uuid4(), "MX-0009"))
    seen = uniques.errors([clash], {"ca", "city"}, {"MX-0009"})
    assert [e.path for e in seen] == ["/ca", "/city"]
    assert seen[0].message == "Site address is already used by MX-0009"
    [hidden] = uniques.errors([clash], {"ca"}, set())
    assert hidden.message == "Site address is already used by another case"
    assert [e.path for e in uniques.errors([clash], {"ca"}, set(), "/value")] == ["/value"]


def test_a_form_names_only_its_own_unique_fields() -> None:
    form = {"schema": {"type": "object", "properties": {"ca": {}, "no": {}}}, "layout": []}
    assert uniques.marked(form, [rule("ca", "city")])["schema"]["x-zm-unique"] == ["ca"]
    assert uniques.marked(form, []) == form


def test_only_a_changed_rule_is_checked_again_and_a_decision_is_for_what_was_seen() -> None:
    def doc(*rules: dict[str, Any]) -> dict[str, Any]:
        return {**WORKFLOW, "flows": [{"key": "f", "unique": list(rules)}]}

    ca, no = {"key": "ca", "fields": ["ca"]}, {"key": "no", "fields": ["no"]}
    fresh, gone = uniques.changed(doc(ca, no), doc(ca | {"on_clash": "warn"}))
    assert (fresh, gone) == ([], ["f.no"])  # refuse or warn needs no second look
    fresh, _ = uniques.changed(doc(ca), doc(ca | {"match": "exact"}, no))
    assert [r.id for r in fresh] == ["f.ca", "f.no"]
    assert len(uniques.changed(None, doc(ca))[0]) == 1

    def found(*codes: tuple[str, str]) -> uniques.Found:
        return uniques.Found(rule(), [uniques.Held(uuid.uuid4(), c, v) for c, v in codes])

    two = found(("MX-1", "x"), ("MX-2", "x"), ("MX-3", "y"))
    assert two.groups == [["MX-1", "MX-2"]]
    assert uniques.summary(two) == (
        "CA code: 1 value is held by more than one case (MX-1 and MX-2)"
    )
    assert two.seen == found(("MX-1", "x"), ("MX-2", "x")).seen
    assert two.seen != found(("MX-1", "x"), ("MX-2", "x"), ("MX-3", "x")).seen


def test_a_person_cannot_probe_values_without_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check tells whether a value exists, in cases the person may not see too."""

    async def nothing(*_: Any, **__: Any) -> list[uniques.UniqueClashOut]:
        return []

    monkeypatch.setattr(uniques, "check_form", nothing)
    state = SimpleNamespace(unique_limit=RateLimit(2, 60.0))
    request: Any = SimpleNamespace(app=SimpleNamespace(state=state))
    ctx: Any = SimpleNamespace(client=SimpleNamespace(id="c"))
    body = uniques.UniqueCheckIn(flow="f", values={"ca": "A1"})
    asha, bob = uuid.uuid4(), uuid.uuid4()

    def ask(uid: uuid.UUID) -> list[uniques.UniqueClashOut]:
        return asyncio.run(uniques.check_unique(body, ctx, uid, request))

    assert ask(asha) == ask(asha) == []
    with pytest.raises(TooManyRequests):
        ask(asha)
    assert ask(bob) == []

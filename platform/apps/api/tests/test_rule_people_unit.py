"""Rule tables over dates and people, and who one asks (issue 498): the API's side."""

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import attention, cases, migration, recheck, sandbox, tasks, words
from zm_api.errors import BadRequest
from zm_compiler import compile
from zm_schema import migrate

VALID = Path(__file__).parents[3] / "packages" / "schema" / "tests" / "valid" / "rule_tables.json"


def workflow() -> dict[str, Any]:
    """The table reads `owner`, and asks Finance L3 when no row matches."""
    doc = json.loads(VALID.read_text())
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    doc["forms"]["request"]["sections"][0]["rows"].append([{"field": "owner"}])
    table = doc["rules"]["approver_matrix"]
    table["inputs"].append("owner")
    for row in table["rows"]:
        row["when"].append({"op": "is", "value": {"department": "finance"}})
    table["ask"] = {"department": "finance", "level": 3}
    return doc


class Conn:
    """Answers the membership query with one person's memberships."""

    def __init__(self, person: str) -> None:
        self.person, self.asked = person, 0

    async def execute(self, _: Any, params: dict[str, Any]) -> list[SimpleNamespace]:
        self.asked += 1
        held = [("finance", 3, "west"), ("bd", 1, None)] if self.person in params["ids"] else []
        return [
            SimpleNamespace(id=self.person, department=d, level=n, region=r) for d, n, r in held
        ]


def test_a_person_a_table_reads_goes_to_the_engine_with_their_groups() -> None:
    doc, person = workflow(), str(uuid.uuid4())
    conn: Any = Conn(person)

    def sent(values: dict[str, Any]) -> dict[str, Any]:
        found = asyncio.run(tasks.with_groups(conn, doc, values))
        return tasks.routing_values(["amount", "owner_groups"], found)

    assert sent({"amount": 5, "owner": person}) == {
        "amount": 5,
        "owner_groups": ",bd__L1,finance__L3,finance__L3__r_west,",
    }
    assert sent({"owner": None}) == {"owner_groups": None}  # cleared: the old groups go too
    assert sent({"owner": str(uuid.uuid4())}) == {"owner_groups": ",,"}  # nobody known: no row
    asked = conn.asked
    assert sent({"amount": 5}) == {"amount": 5} and conn.asked == asked  # nothing to look up


def test_the_ask_step_is_a_step_of_its_stage() -> None:
    doc = workflow()
    [flow] = doc["flows"]
    [stage] = [s for s in flow["stages"] if any("rule" in t for t in s["tasks"])]
    [step] = [t for t in stage["tasks"] if "rule" in t]
    key = f"{step['id']}__ask"
    assert (tasks.stage_of(doc, key) or {})["key"] == stage["key"]
    assert cases.task_name(doc, key) == step["name"]
    assert migration._position(stage["tasks"], key) == stage["tasks"].index(step)
    assert attention.where(doc, flow["key"], "", key) == (stage["name"], step["name"])
    assert tasks.field_labels(doc, ["approver_matrix__level", "amount"]) == {
        "approver_matrix__level": f"{doc['rules']['approver_matrix']['name']}: level",
        "amount": doc["fields"]["amount"]["label"],
    }
    # a case starts with its answer null, as with every value a form gives
    release = compile(migrate(doc), "pilot")
    names = tasks.flow_routing_names(release.routing_vars, flow)
    assert {"approver_matrix__level", "owner_groups"} <= names


def test_who_a_rule_step_asks_inside_a_for_each_answers_for_the_item() -> None:
    doc = workflow()
    stage = next(s for s in doc["flows"][0]["stages"] if any("rule" in t for t in s["tasks"]))
    inside = [t for t in stage["tasks"] if "rule" in t]
    inside += [{"id": "legal__ask", "name": "Ask Legal", "form": "request"}]  # its own id
    stage["tasks"] = [
        *(t for t in stage["tasks"] if "rule" not in t),
        {"key": "each", "for_each": "shops", "steps": inside},
    ]
    filled = {c["field"] for s in doc["forms"]["request"]["sections"] for r in s["rows"] for c in r}
    for key in (f"{inside[0]['id']}__ask", "legal__ask", "legal__ask__appr_legal_L2"):
        assert tasks.for_each_field(doc, key) == "shops", key
        assert tasks.each_filled(doc, key) == filled
        assert (tasks.stage_of(doc, key) or {})["key"] == stage["key"]
    assert tasks.for_each_field(workflow(), f"{inside[0]['id']}__ask") is None


def test_a_script_names_a_person_by_their_place() -> None:
    doc = workflow()
    place = {"department": "finance", "level": 3, "region": "west"}
    assert sandbox.with_places(doc, {"owner": place, "amount": 1}) == {
        "owner": "sim-owner",
        "owner_groups": ",finance__L3,finance__L3__r_west,",
        "amount": 1,
    }
    # cleared: the groups of whoever it named before go too, as `with_groups` sends them (#624)
    for cleared in (None, ""):
        sent = sandbox.with_places(doc, {"owner": cleared})
        assert sent == {"owner": None, "owner_groups": None}
        assert tasks.routing_values(["owner", "owner_groups"], sent) == sent
    for wrong in ("a-user-id", {"department": "finance"}, {**place, "title": "cfo"}):
        with pytest.raises(BadRequest, match="a place in the org"):
            sandbox.with_places(doc, {"owner": wrong})


STEP = "confirm"


def person_rules() -> dict[str, Any]:
    """Issue 493: a rule on the person in `owner`, and one on whoever did the first step."""
    doc = json.loads(VALID.read_text())
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    held = {"person": {"field": "owner"}, "is": {"role": "cfo"}}
    did = {"person": {"did": STEP}, "is": {"department": "finance"}}
    doc["flows"][0]["watch"] = []
    doc["flows"][0]["stages"][0]["run_if"] = {"any": [held, {"not": did}]}
    return doc


class Records:
    """Answers the membership, role and last-submission queries for one person."""

    def __init__(self, person: str, case: uuid.UUID) -> None:
        self.person, self.case = person, case

    async def execute(self, sql: Any, params: dict[str, Any]) -> list[SimpleNamespace]:
        said = str(sql)
        if "app.submissions" in said:
            assert params["t"] == [STEP]
            row = SimpleNamespace(case_id=self.case, task_def_key=STEP, submitted_by=self.person)
            return [row]
        if "app.case_values" in said or self.person not in params["ids"]:
            return []
        if "role_holders" in said:
            return [SimpleNamespace(id=self.person, role="cfo")]
        return [SimpleNamespace(id=self.person, department="finance", level=3, region=None)]


def test_a_rule_reads_the_groups_of_whoever_did_a_step() -> None:
    """Issue 493: sent with the step's own submission, roles too; and worked out from the last one
    for a case that did the step before a release read it."""
    doc, person, case = person_rules(), uuid.uuid4(), uuid.uuid4()
    conn: Any = Records(str(person), case)
    groups = ",finance__L3,role__cfo,"

    def sent(key: str, values: dict[str, Any]) -> dict[str, Any]:
        return dict(asyncio.run(tasks.with_groups(conn, doc, values, (key, person))))

    assert sent(STEP, {}) == {f"zm_did__{STEP}": groups}
    assert sent("another", {"amount": 1}) == {"amount": 1}
    assert sent("another", {"owner": str(person)})["owner_groups"] == groups
    [found] = asyncio.run(tasks.case_counts(conn, [case], doc)).values()
    assert found[f"zm_did__{STEP}"] == groups and found["owner_groups"] is None


def test_a_script_says_who_did_a_step() -> None:
    assert sandbox.place_groups({"role": "cfo"}) == ",role__cfo,"
    place = {"department": "finance", "level": 3, "role": "cfo"}
    assert sandbox.place_groups(place) == ",finance__L3,role__cfo,"
    with pytest.raises(ValueError, match="`by` belongs to a `task` step"):
        sandbox.ScriptStep(advance="P1D", by=place)


def test_a_rule_on_a_person_in_words() -> None:
    fields = {"owner": {"label": "Owner"}}
    legal, step = {"legal": "Legal"}, {"check": "Licence check"}
    said = lambda who, is_, **more: words.rule_words(  # noqa: E731
        {"person": who, "is": is_, **more}, fields, legal, step
    )
    at = {"department": "legal", "level": 2, "or_above": True}
    assert said("initiator", at) == "the initiator is in Legal L2 or above"
    assert said({"did": "check"}, {"role": "cfo"}) == (
        "whoever did Licence check is a holder of the cfo role"
    )
    assert said({"field": "owner"}, {"region": "west"}, if_empty="match") == (
        "the person in Owner is in any department, region west (yes when there is nobody)"
    )


def test_a_changed_rule_on_a_person_is_checked_on_running_cases() -> None:
    """The recheck of a move reads the same groups, and says nothing when a case has none kept."""
    rule = {"person": {"did": "check"}, "is": {"department": "finance"}}
    facts = lambda **v: recheck.Facts(v, {}, {"finance": [1, 3]})  # noqa: E731
    assert facts(zm_did__check=",finance__L3,").holds(rule) is True
    assert facts(zm_did__check=",bd__L1,").holds(rule) is False
    assert facts().holds(rule) is None
    assert recheck.names({"person": "initiator", "is": {"level": 3}}) == {"initiator_groups"}


def test_the_flow_in_words_says_who_answers_when_no_row_matches() -> None:
    doc = workflow()
    said = sandbox.explain(doc, doc["flows"][0]["key"])
    assert "When no row of approver_matrix matches, Finance L3 gives its outputs." in said


def test_who_is_asked_sees_who_started_it_and_the_groups_the_table_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = workflow()
    doc["org"]["regions"] = [{"key": "west", "name": "West"}]
    doc["rules"]["approver_matrix"]["inputs"].append("initiator")
    starter, asked = str(uuid.uuid4()), []
    held = {
        "initiator": starter,
        "initiator_groups": ",role__cfo,",
        "owner_groups": ",finance__L3,finance__L3__r_west,bd__L1,",
    }

    class Engine:
        async def variable(self, process: str, name: str) -> Any:
            asked.append((process, name))
            return held.get(name)

    async def names_of(_: Any, ids: Any) -> dict[str, str]:
        return {str(i): "Asha" for i in ids}

    monkeypatch.setattr(tasks, "names_of", names_of)

    class Connected:
        async def __aenter__(self) -> None: ...

        async def __aexit__(self, *_: Any) -> None: ...

    ctx: Any = SimpleNamespace(operaton=Engine(), db=SimpleNamespace(connect=Connected))
    view: Any = SimpleNamespace(
        release=SimpleNamespace(workflow=doc), task={"processInstanceId": "s1"}
    )
    fields = ["amount", "initiator", "initiator_groups", "owner", "owner_groups"]
    assert asyncio.run(tasks.table_people(ctx, view, fields)) == {
        "initiator": {"id": starter, "name": "Asha"},
        "initiator_groups": "In no department",
        "owner_groups": "Business development · L1, Finance · L3 · West",
    }
    assert {p for p, _ in asked} == {"s1"}  # the stage's own process, which ran the table
    labels = tasks.field_labels(doc, fields)
    assert labels["initiator"] == "Started by"
    assert labels["initiator_groups"] == "Started by: department and level"
    assert labels["owner_groups"] == "Owner: department and level"
    # any other step's panel asks the engine nothing
    asked.clear()
    assert asyncio.run(tasks.table_people(ctx, view, ["amount", "owner"])) == {}
    assert asked == []

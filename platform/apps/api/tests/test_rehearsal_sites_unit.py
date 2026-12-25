"""Sample sites (#360) without a database: mock cases as import rows, placed where the mock says,
holding only the values of the forms they have passed, and list-backed fields picked from the
sample list rows."""

import uuid
from datetime import date
from typing import Any

from zm_api import imports, preview_mock, rehearsal, tasks

from .test_rehearsal_cast_unit import matrix_retail

FLOW = "store_launch"


def mocks(workflow: dict[str, Any], n: int = 20) -> list[preview_mock.MockCase]:
    data = preview_mock.dataset("pilot", workflow, 7, date(2026, 12, 1), per_flow=n)
    return sorted((c for c in data.cases if c.flow == FLOW), key=lambda c: c.n)


def test_twenty_samples_sit_at_mixed_stages_as_an_import_places_them() -> None:
    wf = matrix_retail()
    planned = [rehearsal.planned_site(wf, FLOW, m, f"S-{m.n}", {}) for m in mocks(wf)]
    assert len(planned) == 20 and all(p.plan.action == "import" for p in planned)
    assert {p.plan.outcome for p in planned} == {"open", "completed", "closed"}
    assert len({tuple(p.plan.stages) for p in planned if p.plan.outcome == "open"}) > 3
    stages = imports.flow_stages(wf, FLOW)
    for p in planned:
        if p.plan.outcome == "open":
            assert (p.before, p.done) == imports.stage_tokens(stages, p.plan.stages)
        elif p.plan.outcome == "closed":
            assert p.before == [f"closed_{p.plan.stages[0]}_end"]
        else:
            assert (p.before, len(p.done)) == (["completed_end"], len(stages))
        assert set(p.dates) <= set(p.done)


def test_a_sample_holds_only_what_its_passed_forms_ask_and_no_files() -> None:
    wf = matrix_retail()
    flow = tasks._flow(wf, FLOW)
    assert flow is not None
    starts = rehearsal.form_fields(wf, [flow["start"]["form"]])
    for m in mocks(wf):
        p = rehearsal.planned_site(wf, FLOW, m, "S", {})
        done = {s.key for s in m.stages if s.state == "done"}
        assert set(p.values) <= rehearsal.site_fields(wf, flow, done)
        assert starts & set(m.values) <= set(p.values)  # a site always has its start values
        assert not any(wf["fields"][k]["type"] == "document" for k in p.values)


def test_list_backed_fields_pick_a_sample_row_and_a_lookup_copies_its_fills() -> None:
    wf = matrix_retail()
    wf["lists"] = [
        {
            "key": "landlords",
            "name": "Landlords",
            "columns": [
                {"key": "name", "label": "Landlord name"},
                {"key": "phone", "label": "Phone"},
            ],
        }
    ]
    wf["fields"]["landlord"] = {
        "type": "lookup",
        "label": "Landlord",
        "source": {"list": "landlords"},
        "show": ["name"],
        "fills": [{"from": "phone", "to": "landlord_phone"}],
    }
    wf["fields"]["landlord_phone"] = {"type": "text", "label": "Landlord phone"}
    wf["fields"]["agent"] = {
        "type": "select",
        "label": "Agent",
        "options_from": {"list": "landlords", "label": "name"},
    }
    start = wf["flows"][0]["start"]["form"]
    wf["forms"][start]["sections"][0]["rows"].append([{"field": "landlord"}, {"field": "agent"}])
    made = rehearsal.sample_list_rows(wf, ["landlords"], 7)["landlords"]
    assert len(made) == rehearsal.LIST_ROWS and all(v["name"] and v["phone"] for v, _ in made)
    rows = {"landlords": [(f"r{i}", v) for i, (v, _) in enumerate(made)]}
    p = rehearsal.planned_site(wf, FLOW, mocks(wf, 1)[0], "S", rows)
    row_id, values = next(r for r in rows["landlords"] if r[0] == p.values["landlord"]["id"])
    pick = {"source": "list:landlords", "id": row_id, "label": values["name"]}
    assert p.values["landlord"] == pick
    assert p.values["landlord_phone"] == values["phone"]
    assert p.values["agent"] in {v["name"] for _, v in rows["landlords"]}
    assert "landlord" not in rehearsal.planned_site(wf, FLOW, mocks(wf, 1)[0], "S", {}).values


def cast(wf: dict[str, Any]) -> list[tasks.Active]:
    """One person per persona, as the rehearsal cast makes them."""
    return [
        tasks.Active(
            uuid.uuid5(uuid.NAMESPACE_URL, m["email"]),
            m["name"],
            m["email"],
            [
                ":".join(str(x) for x in (s["department"], s["level"], s["region"]) if x)
                for s in m["memberships"]
            ],
            m["roles"],
        )
        for m in rehearsal.cast_of("pilot", wf)
    ]


def given(wf: dict[str, Any], managers: dict[uuid.UUID, uuid.UUID]) -> list[imports.Planned]:
    """30 samples over every stage (seed 0), with their people."""
    data = preview_mock.dataset("pilot", wf, 0, date(2026, 12, 1), per_flow=30)
    flow, placed = tasks._flow(wf, FLOW), imports.placed_in(wf, FLOW)
    assert flow is not None
    out = []
    for m in (c for c in data.cases if c.flow == FLOW):
        out.append(p := rehearsal.planned_site(wf, FLOW, m, f"S-{m.n}", {}))
        rehearsal.give_people(wf, flow, placed, p, m, cast(wf), managers)
    opened = {k for p in out if p.plan.outcome == "open" for k in p.plan.stages}
    assert opened == {s["key"] for s in imports.flow_stages(wf, FLOW)}
    imports.refuse_unheld(wf, placed, out)
    return out


def test_every_sample_past_an_allocation_has_someone_of_the_cast_the_field_may_pick() -> None:
    """Issue 530."""
    wf = matrix_retail()
    planned = given(wf, {})
    assert [p.plan.errors for p in planned] == [[]] * 30
    project = {str(a.id) for a in cast(wf) if any(m.startswith("project:") for m in a.memberships)}
    named = {p.values["project_exec"] for p in planned if "project" in p.done}
    assert named and named <= project
    assert all("project_exec" not in p.values for p in planned if "project" not in p.done)


def test_a_sample_nobody_in_the_cast_fits_says_so() -> None:
    wf = matrix_retail()
    wf["fields"]["project_exec"]["pick_from"] = {"role": "nobody_holds_it"}
    [error] = {e for p in given(wf, {}) for e in p.plan.errors}
    assert error == "No Project executive: nobody would have Enter actuals vs GFC"


def test_a_field_whose_manager_approves_gets_someone_with_a_manager() -> None:
    wf = matrix_retail()
    closure = next(s for s in wf["flows"][0]["stages"] if s["key"] == "closure")
    chain = [{"approver": {"manager_of": "project_exec"}, "when": None}]
    next(t for t in closure["tasks"] if t["id"] == "fc_actuals")["approval"] = {"chain": chain}
    boss, *_ = people = [
        a.id for a in cast(wf) if any(m.startswith("project:") for m in a.memberships)
    ]
    managers = {people[-1]: boss}
    named = {p.values.get("project_exec") for p in given(wf, managers) if "project" in p.done}
    assert named == {str(people[-1])}

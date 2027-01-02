"""S3-59 without the stack: where an imported case starts (`stage_tokens` on linear, parallel and
join flows), the dry run of a 36-site sheet, people and list rows, and the mappings."""

import asyncio
import base64
import io
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl.utils import get_column_letter
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import imports, sheets, tasks
from zm_api.errors import FormInvalid, ServiceUnavailable, UnprocessableContent
from zm_schema.models import Department, Region

from .test_tasks_unit import matrix_retail
from .test_ui import release as ui_release

LINEAR = [{"key": "a", "after": []}, {"key": "b", "after": ["a"]}, {"key": "c", "after": ["b"]}]
# a → (legal, finance) → design → launch; matrix-retail's shape
JOINED = [
    {"key": "bd", "after": []},
    {"key": "legal", "after": ["bd"]},
    {"key": "finance", "after": ["bd"]},
    {"key": "design", "after": ["legal", "finance"]},
    {"key": "launch", "after": ["design"]},
]
# two last stages, joined at the end
FORKED = [{"key": "a", "after": []}, {"key": "x", "after": ["a"]}, {"key": "y", "after": ["a"]}]


def test_linear_flow_starts_at_its_stage_with_the_earlier_ones_done() -> None:
    assert imports.stage_tokens(LINEAR, ["b"]) == (["call_b"], ["a"])
    assert imports.stage_tokens(LINEAR, ["a"]) == (["call_a"], [])


def test_parallel_stages_start_together_and_the_join_waits_for_both() -> None:
    assert imports.stage_tokens(JOINED, ["legal", "finance"]) == (
        ["call_legal", "call_finance"],
        ["bd"],
    )


def test_legal_open_with_finance_done_puts_a_token_on_designs_join() -> None:
    before, done = imports.stage_tokens(JOINED, ["legal"])
    assert done == ["bd", "finance"]
    assert before == ["call_legal", "join_design"]


def test_a_join_end_gets_a_token_per_done_last_stage() -> None:
    assert imports.stage_tokens(FORKED, ["x"]) == (["call_x", "join_end"], ["a", "y"])
    assert imports.stage_tokens(FORKED, ["x", "y"]) == (["call_x", "call_y"], ["a"])


# #409: Fit-out waits for one step of Legal, at a gate of its own from the case's start
GATED = [
    {"key": "bd", "after": []},
    {"key": "legal", "after": ["bd"]},
    {"key": "fit", "after": [{"stage": "legal", "step": "sign_loi"}]},
]


def test_a_stage_waiting_for_a_step_gets_a_token_at_its_gate() -> None:
    assert imports.stage_tokens(GATED, ["legal"]) == (["call_legal", "after_fit"], ["bd"])
    # Legal doesn't lead to Fit-out: both end the case, so a done Legal gives the end its token
    assert imports.stage_tokens(GATED, ["fit"]) == (["call_fit", "join_end"], ["bd", "legal"])


def test_a_started_case_holds_the_marks_of_the_steps_behind_it() -> None:
    """Issue 546: without its step's mark, the trigger of a stage still ahead would read as failed
    and `if_not_met` would skip it, or reject the case."""
    stages = [
        {"key": "legal", "tasks": [{"id": "sign_loi"}]},
        {"key": "design", "tasks": []},
        {"key": "fit", "after": [GATED[2]["after"][0], "design"], "if_not_met": "skip"},
        {"key": "open", "after": ["fit"], "if_not_met": "wait"},
    ]
    rule = {"key": "now", "opens": {"stage": "open"}}
    workflow = {"flows": [{"key": "f", "stages": stages, "start_rules": [rule]}]}
    workflow["schema_version"] = 9
    before, done = imports.stage_tokens(imports.flow_stages(workflow, "f"), ["design"])
    # each gate at the element its stage compiles to (#394: one a start rule opens has its own);
    # no stage follows Legal, so the end waits for its token
    assert before == ["call_design", "after_fit", "early_open", "join_end"] and done == ["legal"]
    assert imports.done_marks(workflow, "f", done) == {
        "m_legal": "done",
        "zm_ok_sign_loi": "true",
        "zm_gate": 0,
    }
    stages[2]["after"] = [{"any": stages[2]["after"]}]  # issue 547
    assert imports.done_marks(workflow, "f", done)["zm_ok_sign_loi"] == "true"
    stages[1]["tasks"] = [{"id": "draw", "after": stages[2].pop("after")}]  # issue 548: a step
    assert imports.done_marks(workflow, "f", done)["zm_ok_sign_loi"] == "true"


STATUSES = {
    "LOI signed": imports.StatusMap(stages=["legal", "finance"]),
    "Legal": imports.StatusMap(stages=["legal"]),
    "Launched": imports.StatusMap(outcome="completed"),
    "Dropped": imports.StatusMap(outcome="closed", stages=["legal"]),
}
MAPPING = imports.ImportMapping(
    columns={"Site": "site_name", "City": "city", "Rent": "monthly_rent", "Model": "store_model"},
    id_column="ID",
    status_column="Status",
    statuses=STATUSES,
    dates={
        "bd_loi": imports.StageDates(ended="LOI date"),
        "launch": imports.StageDates(started="Launch start", ended="Launch date"),
    },
)
HEADERS = [
    "ID",
    "Site",
    "City",
    "Rent",
    "Model",
    "Status",
    "LOI date",
    "Launch start",
    "Launch date",
]


def site(n: int, status: str, **more: Any) -> dict[str, Any]:
    return {
        "ID": f"S-{n:02}",
        "Site": f"Site {n}",
        "City": "Bengaluru",
        "Rent": "2,20,000",
        "Model": "Kiosk",
        "Status": status,
        "LOI date": "05/03/2025",
        **more,
    }


def sheet36() -> list[dict[str, Any]]:
    rows = [site(n, "LOI signed") for n in range(1, 21)]
    rows += [site(n, "Launched", **{"Launch date": "2025-06-15"}) for n in range(21, 33)]
    rows += [site(n, "Dropped") for n in range(33, 37)]
    return rows


def test_the_36_site_dry_run_lists_every_row_and_places_it() -> None:
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", MAPPING, HEADERS, sheet36(), set()
    )
    out = imports.summary(planned, [])
    assert (len(out.rows), out.ready, out.refused, out.skipped) == (36, 36, 0, 0)
    loi = planned[0]
    assert loi.plan.outcome == "open" and loi.plan.stages == ["legal", "finance"]
    assert loi.before == ["call_legal", "call_finance"]
    assert loi.done == ["bd_qualification", "bd_loi"]
    assert loi.values == {
        "site_name": "Site 1",
        "city": "Bengaluru",
        "monthly_rent": 220000,
        "store_model": "kiosk",
    }
    assert loi.dates == {"bd_loi": (None, date(2025, 3, 5))}
    launched = planned[20]
    assert launched.plan.outcome == "completed" and launched.before == ["completed_end"]
    assert "closure" in launched.done and launched.dates["launch"] == (None, date(2025, 6, 15))
    dropped = planned[35]
    assert dropped.before == ["closed_legal_end"]
    assert dropped.done == ["bd_qualification", "bd_loi", "finance"]


def test_the_same_sheet_again_imports_nothing() -> None:
    refs = {f"S-{n:02}" for n in range(1, 37)}
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, sheet36(), refs)
    out = imports.summary(planned, [])
    assert (out.ready, out.skipped) == (0, 36)
    assert out.rows[0].errors == ["Imported before"]


def test_an_unmapped_status_refuses_the_row_and_names_it() -> None:
    rows = [site(1, "On hold"), site(2, ""), site(3, "Legal", **{"ID": None})]
    rows.append(site(4, "Legal", **{"ID": "S-04", "Rent": "lots", "Model": "Kiosk XL"}))
    rows.append(site(5, "Legal", **{"ID": "S-04", "LOI date": "someday"}))
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set())
    errors = [p.plan.errors for p in planned]
    assert all(p.plan.action == "refuse" for p in planned)
    assert errors[0] == ["The status 'On hold' isn't mapped to a stage"]
    assert errors[1] == ["No status"]
    assert errors[2] == ["No ID"]
    assert errors[3] == [
        "Rent: 'lots' isn't a number",
        "Model: 'Kiosk XL' isn't an option of Store model",
    ]
    assert errors[4] == ["The ID S-04 is also on row 5", "LOI date: 'someday' isn't a date"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"id_column": None}, "Pick the column with each site's ID"),
        ({"status_column": None}, "Pick the column with each site's status"),
        ({"status_column": "Nope"}, "No column 'Nope' in the sheet"),
        ({"columns": {"Gone": "city"}}, "No column 'Gone' in the sheet"),
        ({"statuses": {"X": imports.StatusMap(stages=["nope"])}}, "no stage nope"),
        ({"statuses": {"X": imports.StatusMap()}}, "pick the stage(s)"),
        ({"statuses": {"X": imports.StatusMap(outcome="closed")}}, "the one stage"),
        ({"dates": {"nope": imports.StageDates()}}, "Dates: no stage nope"),
        ({"dates": {"bd_loi": imports.StageDates(ended="Gone")}}, "No column 'Gone'"),
    ],
)
def test_a_mapping_that_cant_work_is_refused_whole(change: dict[str, Any], message: str) -> None:
    mapping = MAPPING.model_copy(update=change)
    with pytest.raises(UnprocessableContent) as e:
        imports.plan_cases(matrix_retail(), "store_launch", mapping, HEADERS, sheet36(), set())
    assert message in str(e.value.detail)


def test_a_column_mapped_to_no_field_is_a_row_error() -> None:
    mapping = MAPPING.model_copy(update={"columns": {"Site": "nope"}})
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", mapping, HEADERS, [site(1, "Legal")], set()
    )
    assert planned[0].plan.errors == ["Site: no field nope"]


def test_unknown_flow_is_404() -> None:
    with pytest.raises(imports.NotFound):
        imports.flow_stages(matrix_retail(), "nope")


def test_rule_warnings_count_rows_lacking_a_rule_field() -> None:
    rows = [site(1, "Legal"), site(2, "Legal", Rent=None), site(3, "Legal", Rent=None)]
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set())
    found = imports.rule_warnings(
        planned, ["monthly_rent", "carpet_area"], {"monthly_rent": "Rent"}
    )
    assert found == [
        "S-01, S-02, S-03 lack carpet_area, which a rule uses",
        "S-02, S-03 lack Rent, which a rule uses",
    ]
    one = imports.rule_warnings(planned[:2], ["monthly_rent"], {})
    assert one == ["S-02 lacks monthly_rent, which a rule uses"]


def test_rule_warnings_name_ten_rows_then_count_the_rest() -> None:
    """Issue 346: the rows are named so the sheet can be fixed before the import."""
    rows = [site(n, "Legal", Rent=None) for n in range(1, 14)]
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set())
    (found,) = imports.rule_warnings(planned, ["monthly_rent"], {"monthly_rent": "Rent"})
    named = ", ".join(f"S-{n:02}" for n in range(1, 11))
    assert found == f"{named} and 3 more lack Rent, which a rule uses"


RENT_PER_SQFT = {
    "type": "object",
    "properties": {
        "monthly_rent": {"type": "number", "x-zm-type": "currency"},
        "carpet_area": {"type": "number", "x-zm-type": "number"},
        "rent_per_sqft": {
            "type": "number",
            "readOnly": True,
            "x-zm-type": "computed",
            "x-zm-formula": "monthly_rent / carpet_area",
        },
    },
}


def test_formula_fields_are_computed_from_the_mapped_values() -> None:
    """Issue 346: a formula field is computed on import, as on a step submit, so a rule reading it
    holds and no "lack" warning is given for it; a row lacking an input gets none and is named."""
    mapping = MAPPING.model_copy(update={"columns": {**MAPPING.columns, "Area": "carpet_area"}})
    rows = [site(1, "Legal", Area="1000"), site(2, "Legal", Area="200"), site(3, "Legal")]
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", mapping, [*HEADERS, "Area"], rows, set()
    )
    forms = {"start:store_launch": {"schema": {"properties": {}}}, "x": {"schema": RENT_PER_SQFT}}
    imports.with_formulas(forms, planned)
    assert [p.values.get("rent_per_sqft") for p in planned] == [220, 1100, None]
    assert imports.rule_warnings(
        planned, ["rent_per_sqft"], {"rent_per_sqft": "Rent per sq ft"}
    ) == ["S-03 lacks Rent per sq ft, which a rule uses"]


def test_a_computed_field_is_never_taken_from_the_sheet() -> None:
    """Review of #346: a value mapped onto a computed field is replaced by its formula, and a column
    mapped onto a field a sheet can't fill (computed, lookup, document) refuses the row."""
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", MAPPING, HEADERS, [site(1, "Legal")], set()
    )
    planned[0].values |= {"carpet_area": 1000, "rent_per_sqft": "1"}
    forms = {"x": {"schema": RENT_PER_SQFT}}
    imports.with_formulas(forms, planned)
    assert planned[0].values["rent_per_sqft"] == 220
    wf = matrix_retail()
    wf["fields"]["owner"] = {"type": "lookup", "label": "Owner"}
    mapping = MAPPING.model_copy(update={"columns": {**MAPPING.columns, "Owner": "owner"}})
    rows = [site(1, "Legal", Owner="anyone")]
    (got,) = imports.plan_cases(wf, "store_launch", mapping, [*HEADERS, "Owner"], rows, set())
    assert got.plan.action == "refuse"
    assert "Owner: owner can't be imported from a sheet" in got.plan.errors
    # grouped too, so the dry run lists it and offers the problems sheet (Greptile on #377)
    [problem] = imports.problems([got])
    assert (problem.kind, problem.count) == ("unsupported_field", 1)


def test_a_sites_sheet_is_mapped_by_its_headers() -> None:
    found = imports.suggest_cases(
        matrix_retail(), ["Site ID", "Site name", "City", "Status", "LOI signed on"]
    )
    assert found.id_column == "Site ID" and found.status_column == "Status"
    assert found.columns == {
        "Site name": "site_name",
        "City": "city",
        "LOI signed on": "loi_signed_on",
    }
    fields = {f.key for f in imports.case_fields(matrix_retail())}
    assert "site_name" in fields and "loi_file" not in fields  # a document can't come from a cell


DEPTS = [
    Department.model_validate(
        {
            "key": "bd",
            "name": "Business development",
            "levels": [
                {"n": 1, "name": "Executive"},
                {"n": 2, "name": "Supervisor", "scope": "department"},
            ],
        }
    )
]
PEOPLE = imports.ImportMapping(
    columns={
        "Name": "name",
        "Email": "email",
        "Dept": "department",
        "Level": "level",
        "Manager": "manager_email",
        "Region": "region",
    }
)


def person(n: int, **more: Any) -> dict[str, Any]:
    return {"Name": f"P{n}", "Email": f"p{n}@x.in", "Dept": "BD", "Level": 1, **more}


def test_people_are_invited_with_department_level_and_manager() -> None:
    boss = uuid.uuid4()
    rows = [
        person(1, Manager="boss@x.in", Region="North"),
        person(2, Level="Supervisor", Dept="Business development", Manager="p1@x.in"),
        person(3, Email="Boss@X.in"),
    ]
    planned = imports.plan_people(DEPTS, [], PEOPLE, rows, {"boss@x.in": boss})
    first, second, third = planned
    assert first.plan.action == "import"
    m = first.values["membership"]
    assert (m.department, m.level, m.scope, m.region) == (
        "bd",
        1,
        "all",
        None,
    )  # no regions: ignored
    assert first.values["manager"] == "boss@x.in"
    assert second.values["membership"].scope == "department"
    assert second.values["manager"] == "p1@x.in"  # someone in the same sheet
    assert third.plan.action == "skip" and third.plan.errors == ["Already here"]


def test_people_rows_that_cant_be_invited_say_why() -> None:
    regions = [Region.model_validate({"key": "north", "name": "North"})]
    rows = [
        person(1, Email="nope", Name=None),
        person(2, Dept="Ops"),
        person(3, Level=7),
        person(4, Manager="p4@x.in"),
        person(5, Manager="ghost@x.in", Region="Mars"),
        person(6, Email="p5@x.in"),
        person(7, Email=None, Dept=None),
        person(8, Region="north"),
    ]
    planned = imports.plan_people(DEPTS, regions, PEOPLE, rows, {})
    assert [p.plan.errors for p in planned] == [
        ["'nope' isn't an email", "No name"],
        ["No department 'Ops'"],
        ["Business development has no level '7'"],
        ["Someone can't be their own manager"],
        ["No region 'Mars'", "No one with the email ghost@x.in"],
        ["p5@x.in is also on row 6"],
        ["No email"],
        [],
    ]
    assert planned[7].values["membership"].region == "north"


COLUMNS = [
    {"key": "name", "label": "Name"},
    {"key": "budget", "label": "Budget", "type": "currency"},
    {"key": "open", "label": "Open", "type": "yes_no"},
]
LIST = imports.ImportMapping(columns={"Name": "name", "Budget": "budget", "Open": "open"})


def test_list_rows_load_with_types_and_skip_repeats() -> None:
    rows = [
        {"Name": "CC-1", "Budget": "1.5 L", "Open": "yes"},
        {"Name": "CC-2", "Budget": "x", "Open": None},
        {"Name": "CC-1", "Budget": "1.5 L", "Open": "yes"},
        {"Name": "CC-3", "Budget": None, "Open": None},
        {"Name": None, "Budget": None, "Open": None},
    ]
    planned = imports.plan_list(COLUMNS, LIST, rows, {"cc-3"})
    assert planned[0].values == {"name": "CC-1", "budget": 150000, "open": True}
    assert planned[0].plan.ref == "CC-1 150000 True"
    assert planned[1].plan.errors == ["Budget: 'x' isn't a number"]
    assert planned[2].plan.errors == ["The same as row 2"]
    assert [p.plan.action for p in planned] == ["import", "refuse", "refuse", "import", "refuse"]
    assert planned[4].plan.errors == ["Fill at least one column"]
    bad = imports.plan_list(
        COLUMNS, imports.ImportMapping(columns={"Name": "nope"}), rows[:1], set()
    )
    assert bad[0].plan.errors == ["Name: no column nope in this list"]
    skip = imports.plan_list(COLUMNS, LIST, rows[:1], {"CC-1 150000 True"})
    assert skip[0].plan.action == "skip"


def test_a_saved_mapping_drops_the_columns_this_sheet_lacks() -> None:
    kept = imports._kept(MAPPING.model_dump(), ["ID", "Site"])
    assert kept.columns == {"Site": "site_name"} and kept.id_column == "ID"
    assert kept.status_column is None


# --- issue 355: value mapping, the template sheet, grouped problems -----------------------------


def with_city_options() -> dict[str, Any]:
    wf = matrix_retail()
    wf["fields"]["city"] |= {
        "type": "select",
        "options": [{"id": "bengaluru", "label": "Bengaluru"}, {"id": "mumbai", "label": "Mumbai"}],
    }
    return wf


def test_a_value_that_isnt_an_option_is_matched_by_the_admins_choice() -> None:
    wf = with_city_options()
    rows = [site(1, "Legal", City="Bangalore"), site(2, "Legal", City="Mumbai")]
    planned = imports.plan_cases(wf, "store_launch", MAPPING, HEADERS, rows, set())
    assert planned[0].plan.errors == ["City: 'Bangalore' isn't an option of City"]
    assert imports.problems(planned)[0].kind == "not_an_option"
    chosen = MAPPING.model_copy(update={"values": {"city": {"Bangalore": "bengaluru"}}})
    planned = imports.plan_cases(wf, "store_launch", chosen, HEADERS, rows, set())
    assert [p.values["city"] for p in planned] == ["bengaluru", "mumbai"]
    empty = MAPPING.model_copy(update={"values": {"city": {"Bangalore": None}}})
    (first, _) = imports.plan_cases(wf, "store_launch", empty, HEADERS, rows, set())
    assert first.plan.action == "import" and "city" not in first.values


def test_values_suggest_the_likely_option_and_list_the_unmatched_first() -> None:
    release = ui_release(workflow=with_city_options())
    rows = [site(1, "Legal", City="Mumbai"), site(2, "Legal", City="Mumbai")]
    rows += [site(3, "Legal", City="Bangalore"), site(4, "Legal", City="Bombay")]
    found = imports.value_columns(release, "cases", MAPPING, rows)
    city = next(c for c in found if c.field == "city")
    assert city.column == "City" and [o.id for o in city.options] == ["bengaluru", "mumbai"]
    assert [(v.value, v.rows, v.suggested, v.exact) for v in city.values] == [
        ("Bangalore", 1, "bengaluru", False),
        ("Bombay", 1, None, False),
        ("Mumbai", 2, "mumbai", True),
    ]
    model = next(c for c in found if c.field == "store_model")  # Kiosk is an option's label
    assert [(v.value, v.suggested, v.exact) for v in model.values] == [("Kiosk", "kiosk", True)]


def test_a_required_start_field_with_no_value_is_one_problem_for_all_its_rows() -> None:
    rows = [site(n, "Legal", Site=None) for n in range(1, 31)]
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set(), ["site_name"]
    )
    out = imports.summary(planned, [])
    assert out.refused == 30
    (problem,) = out.problems
    assert (problem.kind, problem.count) == ("required_missing", 30)
    assert problem.rows == list(range(2, 22))  # the first 20
    assert problem.message.startswith("No ")


def test_the_template_has_a_column_per_start_field_and_maps_itself() -> None:
    from openpyxl import load_workbook

    release = ui_release(workflow=matrix_retail())
    data = imports.template_sheet(release, "store_launch", None)
    book = load_workbook(io.BytesIO(data))
    sheet = book["Import"]
    headers = [c.value for c in sheet[1]]
    stages = imports.flow_stages(release.workflow, "store_launch")
    assert headers[0] == "ID" and "Status" in headers
    assert headers[-len(stages) :] == [f"{s['name']} done" for s in stages]
    model = headers.index("Store model") + 1
    (rule,) = sheet.data_validations.dataValidation
    assert str(rule.sqref).startswith(f"{get_column_letter(model)}2:")
    assert book["Options"].sheet_state == "hidden"
    assert [c.value for c in book["Options"][get_column_letter(model)]] == [
        "BTC Cafe",
        "BTC Cafe+",
        "Kiosk",
    ]
    # uploaded again, every column maps with no guessing
    found = imports.suggest_cases(release.workflow, headers, "store_launch")
    assert (found.id_column, found.status_column) == ("ID", "Status")
    people = ["design_exec", "pe_exec", "project_exec"]  # who does a later step (issue 530)
    starts = ["site_name", "city", "address", "store_model"]
    assert sorted(found.columns.values()) == sorted([*starts, *people])
    assert {k: d.ended for k, d in found.dates.items()} == {
        s["key"]: f"{s['name']} done" for s in stages
    }
    # a filled row comes back through the reader and plans with that mapping
    filled = dict.fromkeys(headers) | {
        "ID": "T-1",
        "Site name": "Indiranagar",
        "City": "Bengaluru",
        "Address": "12th Main",
        "Store model": "Kiosk",
        "Status": "Legal",
        f"{stages[0]['name']} done": date(2025, 3, 5),
    }
    sheet.append([filled[h] for h in headers])
    out = io.BytesIO()
    book.save(out)
    read = imports.sheets.read("sites.xlsx", out.getvalue())
    found.statuses = {"Legal": imports.StatusMap(stages=["legal"])}
    (row,) = imports.plan_cases(
        release.workflow, "store_launch", found, read.headers, read.rows, set(), ["site_name"]
    )
    assert row.plan.action == "import", row.plan.errors
    assert row.values["store_model"] == "kiosk" and row.values["site_name"] == "Indiranagar"
    assert row.dates[stages[0]["key"]] == (None, date(2025, 3, 5))


def test_the_problems_sheet_marks_the_refused_rows() -> None:
    from openpyxl import load_workbook

    rows = [site(1, "Legal"), site(2, "On hold")]
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set())
    batch = imports.Batch(
        id=uuid.uuid4(),
        kind="cases",
        target="store_launch",
        file_name="sites.xlsx",
        headers=HEADERS,
        rows=rows,
        mapping=MAPPING.model_dump(),
        status="ready",
        total=2,
        position=0,
        imported=0,
        skipped=0,
        failed=0,
        errors=[],
        created_at=datetime.now(UTC),
    )
    sheet = load_workbook(io.BytesIO(imports.problems_sheet(batch, planned))).active
    assert [c.value for c in sheet[1]][-1] == "Problem"
    assert [r[-1].value for r in sheet.iter_rows(min_row=2)] == [
        None,
        "The status 'On hold' isn't mapped to a stage",
    ]


def test_the_upload_says_which_stages_run_together_and_counts_each_value() -> None:
    """#357: "In several stages" offers only stages that can run at once (Legal and Finance in
    Matrix Retail); each status shows its rows."""
    release = ui_release(workflow=matrix_retail())
    rows = [site(1, "Legal"), site(2, "Legal"), site(3, "Launched")]
    batch = imports.Batch(
        id=uuid.uuid4(),
        kind="cases",
        target="store_launch",
        file_name="sites.xlsx",
        headers=HEADERS,
        rows=rows,
        mapping=None,
        status="ready",
        total=3,
        position=0,
        imported=0,
        skipped=0,
        failed=0,
        errors=[],
        created_at=datetime.now(UTC),
    )
    out = imports._out(batch, release, MAPPING)
    parallel = {s.key: s.parallel for s in out.stages}
    assert parallel["legal"] == ["finance"] and parallel["finance"] == ["legal"]
    assert parallel["bd_qualification"] == []
    assert out.counts["Status"] == {"Legal": 2, "Launched": 1}


def test_a_saved_choice_no_longer_an_option_refuses_the_row() -> None:
    """Review of #355: a mapping saved before a release removed the option isn't taken as is."""
    chosen = MAPPING.model_copy(update={"values": {"city": {"Bangalore": "chennai"}}})
    rows = [site(1, "Legal", City="Bangalore")]
    (row,) = imports.plan_cases(with_city_options(), "store_launch", chosen, HEADERS, rows, set())
    assert row.plan.errors == ["City: 'chennai' is no longer an option of City"]
    # Greptile on #377: a field whose last option went refuses a saved choice too
    none_left = with_city_options()
    none_left["fields"]["city"]["options"] = []
    (row,) = imports.plan_cases(none_left, "store_launch", chosen, HEADERS, rows, set())
    assert row.plan.errors == ["City: 'chennai' is no longer an option of City"]
    # and one whose options come from a data list, once its row is gone (issue 744)
    listed = with_city_options()
    listed["fields"]["city"] |= {"options": [], "options_from": {"list": "cities"}}
    (row,) = imports.plan_cases(listed, "store_launch", chosen, HEADERS, rows, set())
    assert row.plan.errors == ["City: 'chennai' is no longer an option of City"]
    listed["fields"]["city"]["options"] = [{"id": "chennai", "label": "chennai"}]
    (row,) = imports.plan_cases(listed, "store_launch", chosen, HEADERS, rows, set())
    assert row.plan.errors == [] and row.values["city"] == "chennai"


def test_leave_empty_invites_a_person_without_a_department() -> None:
    """Review of #355: a department matched to "Leave empty" is no department, not the cell's."""
    left = PEOPLE.model_copy(update={"values": {"department": {"BD": None}}})
    (p,) = imports.plan_people(DEPTS, [], left, [person(1)], {})
    assert p.plan.action == "import" and "membership" not in p.values
    # a level left empty: a membership needs one, and the refusal says so (not "has no level '1'")
    no_level = PEOPLE.model_copy(update={"values": {"level": {"1": None}}})
    (p,) = imports.plan_people(DEPTS, [], no_level, [person(1)], {})
    assert p.plan.action == "refuse"
    assert p.plan.errors == ["Business development needs a level: the Level column is empty"]


def test_a_field_shown_only_by_a_rule_is_not_required_on_import() -> None:
    """Review of #355: the form requires a `visible_if` field only while it shows."""
    schema = {
        "properties": {
            "site_name": {"type": "string"},
            "city": {"type": "string", "x-zm-visible-if": {"field": "x", "op": "eq", "value": 1}},
        },
        "required": ["site_name", "city"],
    }
    release = ui_release(workflow=matrix_retail())
    release.forms["start:store_launch"] = {"schema": schema}
    assert imports.start_required(release, "store_launch") == ["site_name"]


def test_template_headers_stay_distinct() -> None:
    """Review of #355: a field labelled like another column, or two stages sharing a name, get
    their keys, and the sheet still maps itself."""
    wf = matrix_retail()
    wf["fields"]["city"]["label"] = "Status"
    flow = next(f for f in wf["flows"] if f["key"] == "store_launch")
    flow["stages"][1]["name"] = flow["stages"][0]["name"]
    release = ui_release(workflow=wf)
    from openpyxl import load_workbook

    headers = [
        c.value
        for c in load_workbook(io.BytesIO(imports.template_sheet(release, "store_launch", None)))[
            "Import"
        ][1]
    ]
    assert len(headers) == len(set(headers)) and "Status (city)" in headers
    found = imports.suggest_cases(wf, headers, "store_launch")
    assert found.status_column == "Status"
    assert len(found.dates) == len(flow["stages"])


def test_downloads_are_safe_for_any_name_and_cell() -> None:
    """Review of #355: a non-latin-1, quoted or multi-line name still gives a valid header, and a
    sheet cell starting with "=" comes back as text, not a formula."""
    for name in ["Sites – Dec.xlsx", 'a"b.xlsx', "a\r\nb.xlsx"]:
        value = imports._attachment(name)["Content-Disposition"]
        value.encode("latin-1")
        assert "\r" not in value and "\n" not in value and value.count('"') == 2
    from openpyxl import load_workbook

    rows = [site(1, "On hold", Site='=HYPERLINK("http://x")')]
    planned = imports.plan_cases(matrix_retail(), "store_launch", MAPPING, HEADERS, rows, set())
    batch = imports.Batch(
        id=uuid.uuid4(),
        kind="cases",
        target="store_launch",
        file_name="s.csv",
        headers=[*HEADERS, "=1+1"],  # a header too (Greptile, #377)
        rows=rows,
        mapping=None,
        status="ready",
        total=1,
        position=0,
        imported=0,
        skipped=0,
        failed=0,
        errors=[],
        created_at=datetime.now(UTC),
    )
    sheet = load_workbook(io.BytesIO(imports.problems_sheet(batch, planned))).active
    assert {c.data_type for c in sheet[2]} <= {"s", "n"}
    assert {c.data_type for c in sheet[1]} == {"s"}


def test_an_open_status_in_stages_that_dont_run_together_is_refused() -> None:
    """Review of #357: the server checks what the page's "several stages" pick does. BD LOI runs
    before Legal, so a case can't be in both; Legal and Finance run at once."""
    mapping = MAPPING.model_copy(
        update={
            "statuses": {**MAPPING.statuses, "Legal": imports.StatusMap(stages=["bd_loi", "legal"])}
        }
    )
    with pytest.raises(imports.UnprocessableContent, match="don't run at the same time"):
        imports.plan_cases(
            matrix_retail(), "store_launch", mapping, HEADERS, [site(1, "Legal")], set()
        )
    ok = MAPPING.model_copy(
        update={
            "statuses": {
                **MAPPING.statuses,
                "Legal": imports.StatusMap(stages=["legal", "finance"]),
            }
        }
    )
    (row,) = imports.plan_cases(
        matrix_retail(), "store_launch", ok, HEADERS, [site(1, "Legal")], set()
    )
    assert row.plan.action == "import"


def test_a_field_in_a_section_shown_only_by_a_rule_is_not_required_on_import() -> None:
    """Greptile on #377: a section's `visible_if` hides its fields as a field's own does, so a
    lease date shown only for rented sites doesn't refuse an owned site's row."""
    rented = {"field": "tenure", "op": "eq", "value": "rented"}
    schema = {
        "properties": {"site_name": {"type": "string"}, "city": {"type": "string"}},
        "required": ["site_name", "city"],
        "x-zm-layout": [
            {"rows": [[{"field": "site_name"}]]},
            {"visible_if": rented, "rows": [[{"field": "city"}]]},
        ],
    }
    release = ui_release(workflow=matrix_retail())
    release.forms["start:store_launch"] = {"schema": schema}
    assert imports.start_required(release, "store_launch") == ["site_name"]


# --- person columns and steps with nobody (issue 530) ---------------------------------------------

STAFF = [
    tasks.Active(uuid.UUID(int=1), "Asha Rao", "asha@x.test", ["project:1"], []),
    tasks.Active(uuid.UUID(int=2), "Ravi Das", "ravi@x.test", ["project:2:west"], ["pm"]),
    tasks.Active(uuid.UUID(int=3), "Ravi Das", "ravi.d@x.test", ["project:1:east"], []),
    tasks.Active(uuid.UUID(int=4), "Lee", "lee@x.test", ["legal:1"], []),
]
OWNED = MAPPING.model_copy(
    update={
        "columns": {"Exec": "project_exec", **MAPPING.columns},
        "statuses": {**STATUSES, "Closing": imports.StatusMap(stages=["closure"])},
    }
)


def with_exec(wf: dict[str, Any], *cells: Any, status: str = "Closing") -> list[imports.Planned]:
    rows = [site(n, status, Exec=cell) for n, cell in enumerate(cells, start=1)]
    headers = [*HEADERS, "Exec"]
    found = imports.plan_cases(wf, "store_launch", OWNED, headers, rows, set(), (), STAFF)
    imports.refuse_unheld(wf, imports.placed_in(wf, "store_launch"), found)
    return found


def test_a_row_past_an_allocation_without_it_is_refused_with_the_steps_nobody_would_have() -> None:
    (row,) = with_exec(matrix_retail(), None)
    assert row.plan.action == "refuse"
    [error] = row.plan.errors
    assert error == "No Project executive: nobody would have Enter actuals vs GFC"
    assert [p.kind for p in imports.problems([row])] == ["no_holder"]
    # nothing of a finished case opens, and a case before Project is given its executive there
    for status in ("Launched", "Dropped", "Legal"):
        (row,) = with_exec(matrix_retail(), None, status=status)
        assert row.plan.action == "import", row.plan.errors


def test_a_fallback_lets_the_empty_allocation_in() -> None:
    wf = matrix_retail()
    [step] = [
        t
        for s in wf["flows"][0]["stages"]
        if s["key"] == "closure"
        for t in s["tasks"]
        if t["id"] == "fc_actuals"
    ]
    step["performer"]["fallback"] = {"department": "project", "level": 1}
    (row,) = with_exec(wf, None)
    assert (row.plan.action, row.plan.errors) == ("import", [])


def test_a_person_column_takes_an_email_or_a_name_the_field_may_pick() -> None:
    rows = with_exec(
        matrix_retail(), "ASHA@x.test", " asha rao", "Ravi Das", "ravi.d@x.test", "Lee"
    )
    asha, ravi = str(uuid.UUID(int=1)), str(uuid.UUID(int=3))
    assert [p.values.get("project_exec") for p in rows] == [asha, asha, None, ravi, None]
    assert rows[2].plan.errors == ["Exec: 2 people are named 'Ravi Das': write their email"]
    # Lee is in Legal, and the field assigns Project's steps
    assert rows[4].plan.errors == ["Exec: 'Lee' isn't someone Project executive may name"]


def test_a_person_column_keeps_to_the_rows_region_and_splits_several() -> None:
    wf = matrix_retail()
    wf["fields"]["zone"] = {
        "type": "select",
        "label": "Zone",
        "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
    }
    limit = {"department": "project", "region_from": "zone"}
    wf["fields"]["crew"] = {"type": "user", "label": "Crew", "multiple": True, "pick_from": limit}
    mapping = MAPPING.model_copy(update={"columns": {"Crew": "crew", "Zone": "zone"}})
    rows = [
        site(1, "Legal", Crew="Ravi Das; ", Zone="West"),
        site(2, "Legal", Crew="ravi.d@x.test, Ravi Das", Zone="East"),
        site(3, "Legal", Crew="ravi@x.test", Zone="East"),
        site(4, "Legal", Crew="ravi@x.test"),
    ]
    headers = [*HEADERS, "Crew", "Zone"]
    found = imports.plan_cases(wf, "store_launch", mapping, headers, rows, set(), (), STAFF)
    assert [p.values.get("crew") for p in found] == [
        [str(uuid.UUID(int=2))],
        [str(uuid.UUID(int=3))],
        None,
        None,
    ]
    assert [p.plan.action for p in found] == ["import", "import", "refuse", "refuse"]


# --- issue 744: a sheet's values are checked like a form's ---------------------------------------


def checked_workflow() -> dict[str, Any]:
    """Matrix Retail with checks on fields of its start form, and a rule that shows one."""
    wf = matrix_retail()
    f = wf["fields"]
    f["site_name"]["validate"] = {"max_length": 20}
    f["monthly_rent"]["validate"] = {"min": 1000, "max": {"field": "rent_cap"}}
    f["rent_cap"] = {"type": "currency", "label": "Rent cap", "required": True}
    f["rev_share"] = {"type": "percent", "label": "Revenue share"}
    f["owned"] = {"type": "yes_no", "label": "Owned"}
    f["pan"] = {
        "type": "text",
        "label": "PAN",
        "validate": {"pattern": "[A-Z]{5}[0-9]{4}[A-Z]", "message": "Enter a PAN"},
    }
    f["deposit"] = {"type": "currency", "label": "Deposit", "validate": {"min": 1}}
    form = wf["forms"][wf["flows"][0]["start"]["form"]]
    on = {c["field"] for form in wf["forms"].values() for s in form["sections"]
          for r in s["rows"] for c in r}  # fmt: skip
    more = [k for k in ("monthly_rent",) if k not in on]
    form["sections"][0]["rows"] += [
        [{"field": k}] for k in ("rent_cap", "rev_share", "owned", "pan", *more)
    ]
    form["sections"].append(
        {
            "key": "leased",
            "title": "Leased",
            "visible_if": {"field": "owned", "op": "is_false"},
            "rows": [[{"field": "deposit"}]],
        }
    )
    return wf


MORE = {
    "Cap": "rent_cap",
    "Share": "rev_share",
    "Owned": "owned",
    "PAN": "pan",
    "Deposit": "deposit",
}
CHECKED = MAPPING.model_copy(update={"columns": {**MAPPING.columns, **MORE}})


def checked(*rows: dict[str, Any], wf: dict[str, Any] | None = None) -> list[imports.Planned]:
    release = ui_release(workflow=wf or checked_workflow())
    planned = imports.plan_cases(
        release.workflow, "store_launch", CHECKED, [*HEADERS, *MORE], list(rows), set()
    )
    imports.with_formulas(release.forms, planned)
    imports.refuse_unfit(release.forms, CHECKED, planned)
    return planned


@pytest.mark.parametrize(
    ("cells", "error"),
    [
        ({"Rent": -5}, "Rent: At least 1000"),
        ({"Site": "x" * 400}, "Site: At most 20 characters"),
        ({"Rent": 5000, "Cap": 4000}, "Rent: At most 4000"),
        ({"Share": "180%"}, "Share: At most 100"),
        ({"PAN": "abc"}, "PAN: Enter a PAN"),
        ({"Owned": "no", "Deposit": 0}, "Deposit: At least 1"),
    ],
)
def test_a_value_the_form_would_refuse_is_refused_in_its_words(
    cells: dict[str, Any], error: str
) -> None:
    [row] = checked(site(1, "Legal", **cells))
    assert (row.plan.action, row.plan.errors) == ("refuse", [error])
    assert [p.message for p in imports.problems([row])] == [error]
    # the form's own answer to the same value
    release = ui_release(workflow=checked_workflow())
    key = CHECKED.columns[error.split(":")[0]]
    form = next(f for f in release.forms.values() if key in f["schema"]["properties"])
    with pytest.raises(FormInvalid) as said:
        tasks._validate(form, row.values, only={key}, given=row.values)
    assert [x.message for x in said.value.errors or []] == [error.split(": ")[1]]


def test_a_value_the_form_takes_or_wouldnt_ask_for_comes_in() -> None:
    rows = checked(
        site(1, "Legal", Rent=5000),  # no cap: a bound another field gives holds once it has one
        site(2, "Legal", Rent=5000, Cap=5000, PAN="ABCDE1234F", Share="18%"),
        site(3, "Legal", Owned="yes", Deposit=0),  # its section is hidden: the form asks for none
        site(4, "Legal", Rent=None),
    )
    assert [p.plan.errors for p in rows] == [[], [], [], []]
    assert rows[1].values["rev_share"] == 18


def test_a_sections_rule_says_what_the_rules_after_it_read() -> None:
    """PR 838 review: `deposit`, hidden with its section, reads as empty, so the form asks for
    `pan`."""
    wf = checked_workflow()
    wf["fields"]["pan"]["visible_if"] = {"field": "deposit", "op": "is_empty"}
    rows = checked(
        site(1, "Legal", Owned="yes", Deposit=500, PAN="abc"),
        site(2, "Legal", Owned="no", Deposit=500, PAN="abc"),  # hidden: nobody is asked for it
        wf=wf,
    )
    assert [p.plan.errors for p in rows] == [["PAN: Enter a PAN"], []]


def test_a_field_on_two_forms_is_checked_by_the_one_that_shows_it_and_refused_once() -> None:
    wf = checked_workflow()
    first = wf["flows"][0]["start"]["form"]
    other = next(f for k, f in wf["forms"].items() if k != first)
    other["sections"][0]["rows"] += [[{"field": "deposit"}], [{"field": "pan"}]]
    rows = checked(site(1, "Legal", Owned="yes", Deposit=0, PAN="abc"), wf=wf)
    assert rows[0].plan.errors == ["Deposit: At least 1", "PAN: Enter a PAN"]


def test_a_row_imported_before_is_skipped_whatever_the_form_says_now() -> None:
    release = ui_release(workflow=checked_workflow())
    planned = imports.plan_cases(
        release.workflow, "store_launch", MAPPING, HEADERS, [site(1, "Legal", Rent=1)], {"S-01"}
    )
    imports.refuse_unfit(release.forms, MAPPING, planned)
    assert (planned[0].plan.action, planned[0].plan.errors) == ("skip", ["Imported before"])


def test_a_whole_percent_column_under_1_is_warned_about() -> None:
    wf = checked_workflow()

    def warned(*cells: Any) -> list[str]:
        rows = [site(n, "Legal", Share=c) for n, c in enumerate(cells)]
        return imports.percent_warnings(wf, CHECKED, rows)

    [said] = warned(None, 0, 0.18, "0.2")
    assert said.startswith("Share: every value is under 1, so 0.18 comes in as 0.18 %")
    assert said.endswith("18%")
    assert warned(0.18, 12) == warned("0.5%", "0.1 %") == warned(0, None) == warned("x") == []


@pytest.mark.parametrize(
    ("body", "row", "headers", "why"),
    [
        # a title that is a column's name, over headers the client doesn't know
        (b"City\nTown,Grade\nPune,2\n", 2, ["Town", "Grade"], "Row 2 has more cells"),
        # a title over as many rows as a sheet may have
        (b"City\nTown\n" + b"Pune\n" * sheets.MAX_ROWS, 2, ["Town"], "The sheet has more than"),
        # the headers are right and a row below is too wide: said, as it was when that was refused
        (b"City,Tier\nPune,2\nGoa,1,x\nAgra,2\n", 3, ["Goa", "1", "x"], "Row 3 has more cells"),
        (b"City,Tier\nPune,2\n", 1, ["City", "Tier"], None),
    ],
    ids=["title", "full", "wide", "fits"],
)
def test_a_first_guess_that_cant_be_the_headers_still_reaches_the_picker(
    body: bytes, row: int, headers: list[str], why: str | None
) -> None:
    """PR 838 review."""
    lines = sheets.lines("x.csv", body).lines
    sheet, problem = imports._headed(lines, ["City", "Tier"], None)
    assert (sheet.header_row, sheet.headers) == (row, headers)
    assert problem is None if why is None else str(problem).startswith(why)


def test_headers_no_row_can_be_or_the_person_picked_are_refused() -> None:
    lines = sheets.lines("x.csv", b"City,Tier\nPune,2\nGoa,1,x\n").lines  # the last is too wide
    for row in (None, 1):
        with pytest.raises(UnprocessableContent, match="Row 3 has more cells"):
            imports._headed(lines, ["City", "Tier"], row)


def test_messages_and_the_problems_sheet_use_the_sheets_row_numbers() -> None:
    from openpyxl import load_workbook

    body = "Sites 2026\n\nID,Site,Status\n\n\nS-1,A,On hold\n\nS-1,B,Legal\n"
    sheet = sheets.headed(sheets.lines("x.csv", body.encode()).lines, ["Site", "Status"])
    mapping = MAPPING.model_copy(update={"columns": {"Site": "site_name"}, "dates": {}})
    rows = sheet.stored()
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", mapping, sheet.headers, rows, set()
    )
    assert [p.plan.row for p in planned] == [6, 8]
    assert planned[1].plan.errors == ["The ID S-1 is also on row 6"]
    batch = imports.Batch(
        **{k: None for k in imports.Batch.__annotations__}
        | {"headers": sheet.headers, "rows": rows}
    )
    made = load_workbook(io.BytesIO(imports.problems_sheet(batch, planned))).active
    assert [made.cell(n, 1).value for n in (5, 6, 7, 8)] == ["ID", "S-1", None, "S-1"]
    assert made.cell(8, 4).value == "The ID S-1 is also on row 6"
    # an import uploaded before rows kept their number goes on by their place
    old = [{k: v for k, v in r.items() if k != sheets.ROW} for r in rows]
    planned = imports.plan_cases(
        matrix_retail(), "store_launch", mapping, sheet.headers, old, set()
    )
    assert [p.plan.row for p in planned] == [2, 3]
    people = imports.plan_people(DEPTS, [], PEOPLE, [person(1) | {sheets.ROW: 9}], {})
    assert people[0].plan.row == 9


def test_a_lists_person_column_takes_a_name_or_an_email() -> None:
    columns = [{"key": "city", "label": "City"}, {"key": "head", "label": "Head", "type": "user"}]
    mapping = imports.ImportMapping(columns={"City": "city", "Head": "head"})
    cells = ["Asha Rao", "RAVI@x.test", "Ravi Das", "Nobody", None]
    rows = [{"City": f"C{n}", "Head": c, sheets.ROW: n + 4} for n, c in enumerate(cells)]
    planned = imports.plan_list(columns, mapping, rows, set(), STAFF)
    asha, ravi = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
    assert [p.values.get("head") for p in planned] == [asha, ravi, None, None, None]
    assert [p.plan.action for p in planned] == ["import", "import", "refuse", "refuse", "import"]
    assert planned[2].plan.errors == ["Head: 2 people are named 'Ravi Das': write their email"]
    assert planned[3].plan.row == 7


def test_a_long_lists_options_are_matched_without_comparing_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = [imports.ImportOption(id=x, label=x) for x in ("Pune", "PUNE", "Bengaluru")]
    rows = [{"City": c} for c in ("pune", "PUNE", "Bangalore", "Bangalore", "Mysore")]
    found = imports._matches("City", "city", "City", options, rows)
    assert {v.value: v.suggested for v in found.values} == {
        "pune": "Pune",
        "PUNE": "PUNE",
        "Bangalore": "Bengaluru",
        "Mysore": None,
    }
    monkeypatch.setattr(imports, "MAX_LIKELY", 0)
    found = imports._matches("City", "city", "City", options, rows)
    assert [v.suggested for v in found.values if not v.exact] == [None, None]


def test_a_refused_sheet_is_422() -> None:
    """Issue 675: before anything of the client's is read, whatever is wrong with the file."""
    for name, data, said in (
        ("x.xlsx", b"PK", sheets.NOT_XLSX),
        ("x.csv", b"a,b\n", "no rows"),
        ("x.csv", None, "didn't arrive whole"),
    ):
        content = "*" if data is None else base64.b64encode(data).decode()
        body = imports.SheetIn(kind="people", file_name=name, content=content)
        with pytest.raises(UnprocessableContent) as refused:
            asyncio.run(imports.upload(body, None, uuid.uuid4()))  # type: ignore[arg-type]
        assert said in str(refused.value.detail)


def test_other_requests_run_while_a_sheet_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    started, go = threading.Event(), threading.Event()

    def slow(*_: Any) -> Any:
        started.set()
        assert go.wait(10)
        raise sheets.SheetError("done")

    monkeypatch.setattr(sheets, "read_apart", slow)

    async def both() -> str:
        body = imports.SheetIn(kind="people", file_name="x.csv", content="")
        reading = asyncio.create_task(imports.upload(body, None, uuid.uuid4()))  # type: ignore[arg-type]
        assert await asyncio.to_thread(started.wait, 10)  # the loop goes on meanwhile
        assert not reading.done()
        go.set()
        with pytest.raises(UnprocessableContent) as refused:
            await reading
        return str(refused.value.detail)

    assert asyncio.run(both()) == "done"


def test_only_a_few_sheets_wait_to_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next upload is turned away at once; every place is free again after."""
    go = threading.Event()

    def slow(*_: Any) -> Any:
        assert go.wait(10)
        raise sheets.SheetError("done")

    monkeypatch.setattr(sheets, "read_apart", slow)

    async def many() -> list[Any]:
        body = imports.SheetIn(kind="people", file_name="x.csv", content="")
        sent = [
            asyncio.create_task(imports.upload(body, None, uuid.uuid4()))  # type: ignore[arg-type]
            for _ in range(imports.MAX_READING)
        ]
        await asyncio.sleep(0)  # each has taken its place
        with pytest.raises(ServiceUnavailable) as full:
            await imports.upload(body, None, uuid.uuid4())  # type: ignore[arg-type]
        assert full.value.headers == {"Retry-After": "60"}
        go.set()
        return await asyncio.gather(*sent, return_exceptions=True)

    ended = asyncio.run(many())
    assert [type(e) for e in ended] == [UnprocessableContent] * imports.MAX_READING
    assert imports._reading == 0


def test_a_row_without_a_connection_ends_the_batch_there(monkeypatch: pytest.MonkeyPatch) -> None:
    """#749: the rows before it are counted, and the next call goes on from it."""
    rows = [SimpleNamespace(plan=SimpleNamespace(row=i, action="import")) for i in range(5)]
    saved: list[dict[str, Any]] = []
    full = {3}

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield self

        begin = connect

        async def execute(self, _: Any, p: dict[str, Any]) -> Any:
            saved.append(p)
            row = SimpleNamespace(imported=p["i"], skipped=0, failed=p["f"], errors=p["e"])
            return SimpleNamespace(one=lambda: row)

    async def plan(*_: Any) -> Any:
        return rows, None, None

    async def person(*_: Any) -> None: ...

    async def start(_c: Any, _r: Any, _t: Any, _i: Any, p: Any, _b: Any) -> None:
        if p.plan.row in full:
            raise PoolTimeout("QueuePool limit")

    monkeypatch.setattr(imports, "plan", plan)
    monkeypatch.setattr(imports.tasks, "person", person)
    monkeypatch.setattr(imports, "start_imported", start)

    def run(position: int) -> Any:
        batch = SimpleNamespace(
            id=uuid.uuid4(), kind="cases", target="f", mapping={}, position=position, total=5
        )
        monkeypatch.setattr(imports, "ImportMapping", dict)
        return asyncio.run(imports.run_batch(SimpleNamespace(db=Db()), uuid.uuid4(), batch))  # type: ignore[arg-type]

    out = run(0)
    assert (out.position, out.imported, out.failed, out.done) == (3, 3, 0, False)
    assert (saved[-1]["pos"], saved[-1]["st"]) == (3, "running")
    with pytest.raises(PoolTimeout):  # nothing done this time: "Busy, try again"
        run(3)
    full.clear()
    out = run(3)
    assert (out.position, out.imported, out.done) == (5, 2, True)

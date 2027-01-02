"""Imports from a sheet (S3-59) against the local stack: `pytest -m integration` after dev-up.sh.

pilot runs Matrix Retail with a Cities list. A 36-site sheet is imported through the API: 18
sites in Legal and Finance ("LOI signed"), 2 in Legal with Finance done, 12 launched with their
launch dates and 4 dropped in Legal. Then the same sheet again, a small batch undone, people
invited and list rows loaded.
"""

import argparse
import asyncio
import base64
import io
import json
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import Workbook

from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users

from .conftest import eventually
from .test_cases_integration import LEGAL, USERS, World, engine_client, env_vars
from .test_publish import INI, VAULTS, platform_sql, register, vault_sql
from .test_tasks import Stack
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration

DOMAIN = "imports.test"
FLOW = "store_launch"
HEADERS = [
    "Site ID",
    "Site",
    "City",
    "Rent",
    "Status",
    "LOI date",
    "Launch date",
    "Address",
    "Model",
]
REQUIRED = ["12th Main", "Kiosk"]  # the start form's required Address and Store model (#355)
STATUSES = {
    "LOI signed": {"stages": ["legal", "finance"]},
    "Legal": {"stages": ["legal"]},
    "Launched": {"outcome": "completed"},
    "Dropped": {"outcome": "closed", "stages": ["legal"]},
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = matrix_retail()
    # issue 346: a formula field a rule reads; Finance's first step is skipped over 1,000 a sq ft
    doc["fields"]["rent_per_sqft"] = {
        "type": "computed",
        "label": "Rent per sq ft",
        "formula": "monthly_rent / carpet_area",
    }
    doc["forms"]["bd_site_details"]["sections"][0]["rows"].append([{"field": "rent_per_sqft"}])
    finance = next(s for s in doc["flows"][0]["stages"] if s["key"] == "finance")
    entry = next(t for t in finance["tasks"] if t.get("id") == "fin_ca_entry")
    entry["skip_if"] = {"field": "rent_per_sqft", "op": "gt", "value": 1000}
    doc["lists"] = [
        {
            "key": "cities",
            "label": "Cities",
            "columns": [
                {"key": "name", "label": "Name"},
                {"key": "tier", "label": "Tier", "type": "number"},
                {"key": "head", "label": "Head", "type": "user"},
            ],
        }
    ]
    # issue 744: a choice from that list, a percent and a bound, on the start form
    doc["fields"] |= {
        "zone": {
            "type": "select",
            "label": "Zone",
            "options_from": {"list": "cities", "label": "name"},
        },
        "rev_share": {"type": "percent", "label": "Revenue share"},
        "deposit": {"type": "currency", "label": "Deposit", "validate": {"min": 1000}},
    }
    doc["forms"]["start"]["sections"][0]["rows"] += [
        [{"field": k}] for k in ("zone", "rev_share", "deposit")
    ]
    return doc


def clear() -> None:
    for table in (
        "app.cases",
        "app.case_counters",
        "app.list_rows",
        "app.imports",
        "app.import_mappings",
        "app.releases",
        "app.drafts",
    ):
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("pilot", "pilot")
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                seeded = await seed_users(
                    ctx,
                    [
                        {"email": f"{u}@{DOMAIN}", "name": u.title(), "department": d, "level": n}
                        for u, (d, n) in {**USERS, "admin": ("management", 1)}.items()
                    ],
                )
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        vault_sql(
            "pilot", "update app.users set is_client_admin = true where id = %s", users["admin"]
        )
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, users, {})
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def xlsx(rows: list[list[Any]]) -> bytes:
    book = Workbook()
    for r in rows:
        book.active.append(r)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def sites(prefix: str = "S") -> bytes:
    rows: list[list[Any]] = [HEADERS]
    for n in range(1, 37):
        status = (
            "LOI signed"
            if n <= 18
            else "Legal"
            if n <= 20
            else "Launched"
            if n <= 32
            else "Dropped"
        )
        launch = f"15/{(n % 6) + 1:02}/2025" if status == "Launched" else None
        rows.append(
            [
                f"{prefix}-{n:02}",
                f"Site {n}",
                "Bengaluru",
                "2,20,000",
                status,
                "05/03/2025",
                launch,
                *REQUIRED,
            ]
        )
    return xlsx(rows)


def post(w: World, path: str, body: Any = None, status: int = 200) -> Any:
    response = w.http.post(path, json=body, headers=w.auth("admin"))
    assert response.status_code == status, response.text
    return response.json()


def upload(
    w: World, kind: str, target: str | None, name: str, data: bytes, status: int = 201, **more: Any
) -> dict[str, Any]:
    body = {
        "kind": kind,
        "target": target,
        "file_name": name,
        "content": base64.b64encode(data).decode(),
        **more,
    }
    return post(w, "/app/admin/imports", body, status)


def run_all(w: World, import_id: str) -> dict[str, Any]:
    while not (progress := post(w, f"/app/admin/imports/{import_id}/run"))["done"]:
        assert progress["position"] > 0
    return progress


def site_mapping(found: dict[str, Any]) -> dict[str, Any]:
    """What the admin confirms: the suggested columns, the two headers too short to suggest a
    field for ("Rent" could be Monthly rent or Rent terms), the statuses and the dates."""
    return {
        **found["mapping"],
        "columns": {
            **found["mapping"]["columns"],
            "Site": "site_name",
            "Rent": "monthly_rent",
            "Address": "address",
            "Model": "store_model",
        },
        "statuses": STATUSES,
        "dates": {"bd_loi": {"ended": "LOI date"}, "launch": {"ended": "Launch date"}},
    }


def codes(prefix: str) -> dict[str, str]:
    rows = vault_sql(
        "pilot",
        "select imported_ref, code from app.cases where imported_ref like %s",
        f"{prefix}-%",
    )
    return dict(rows)


def open_keys(code: str) -> set[str]:
    with engine_client() as op:
        found = op.get("task", params={"processInstanceBusinessKey": code}).json()
    return {t["taskDefinitionKey"] for t in found}


@pytest.fixture(scope="module")
def imported(world: World) -> dict[str, str]:
    found = upload(world, "cases", FLOW, "sites.xlsx", sites())
    assert found["total"] == 36 and found["mapping"]["id_column"] == "Site ID"
    assert set(found["values"]["Status"]) == set(STATUSES)
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", site_mapping(found))
    assert (len(dry["rows"]), dry["ready"], dry["refused"]) == (36, 36, 0)
    done = run_all(world, found["id"])
    assert (done["imported"], done["failed"], done["status"]) == (36, 0, "done")
    world.codes = codes("S")
    world.codes["import"] = found["id"]
    return world.codes


def test_loi_signed_sites_have_open_legal_tasks(world: World, imported: dict[str, str]) -> None:
    code = imported["S-01"]
    keys = eventually(lambda: open_keys(code), lambda k: "legal_dd_checklist" in k)
    assert "legal_dd_checklist" in keys and "fin_ca_entry" in keys
    case = world.get("bd1", f"/app/cases/{code}")
    states = {s["key"]: s["state"] for s in case["stages"]}
    assert states["bd_loi"] == "done" and states["legal"] == states["finance"] == "open"
    # the case page's fields are the start form's; a later stage's value is in the field's history
    assert (case["fields"]["site_name"], case["fields"]["city"]) == ("Site 1", "Bengaluru")
    rent = world.get("bd1", f"/app/cases/{code}/history", field="monthly_rent")["entries"]
    assert [e["new"] for e in rent] == [220000]


def test_launched_sites_are_completed_and_counted_in_their_launch_month(
    world: World, imported: dict[str, str]
) -> None:
    case = world.get("bd1", f"/app/cases/{imported['S-21']}")
    assert case["status"] == "completed"
    assert {s["state"] for s in case["stages"]} == {"done"}
    months = vault_sql(
        "pilot",
        "select to_char(ended_at, 'YYYY-MM'), count(*) from app.wh_v2_stages('-infinity')"
        " where stage = 'launch' group by 1 order by 1",
    )
    assert sum(n for _, n in months) == 12
    assert all(m.startswith("2025-0") for m, _ in months)
    dropped = world.get("bd1", f"/app/cases/{imported['S-33']}")
    assert dropped["status"] == "closed"


def test_legal_with_finance_done_reaches_design(world: World, imported: dict[str, str]) -> None:
    code = imported["S-19"]
    eventually(lambda: open_keys(code), lambda k: "legal_dd_checklist" in k)
    assert "fin_ca_entry" not in open_keys(code)
    for user, task, body in LEGAL:
        world.do(user, task, code, **body)
    assert eventually(lambda: open_keys(code), lambda k: "design_allocate" in k) == {
        "design_allocate"
    }


def test_the_same_sheet_twice_imports_nothing(world: World, imported: dict[str, str]) -> None:
    found = upload(world, "cases", FLOW, "sites.xlsx", sites())
    assert found["mapping"]["statuses"]  # the saved mapping comes back
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", site_mapping(found))
    assert (dry["ready"], dry["skipped"]) == (0, 36)
    done = run_all(world, found["id"])
    assert (done["imported"], done["skipped"]) == (0, 36)


def test_an_unmapped_status_is_refused_by_name(world: World, imported: dict[str, str]) -> None:
    data = xlsx([HEADERS, ["X-1", "Odd", "Pune", 1, "On hold", None, None, *REQUIRED]])
    found = upload(world, "cases", FLOW, "odd.xlsx", data)
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", site_mapping(found))
    assert dry["refused"] == 1
    assert dry["rows"][0]["errors"] == ["The status 'On hold' isn't mapped to a stage"]


def test_a_formula_field_is_computed_on_import_and_its_rule_routes(
    world: World, imported: dict[str, str]
) -> None:
    """Issue 346: Rent per sq ft (= Rent / Area) is computed from the sheet, stored with the
    import's values and sent to the engine, so Finance's skip rule over it holds for R-1 only."""
    headers = [*HEADERS, "Area"]
    data = xlsx(
        [
            headers,
            ["R-1", "R1", "Pune", "2,20,000", "LOI signed", None, None, *REQUIRED, 200],
            ["R-2", "R2", "Pune", "2,20,000", "LOI signed", None, None, *REQUIRED, 1000],
        ]
    )
    found = upload(world, "cases", FLOW, "rent.xlsx", data)
    mapping = site_mapping(found)
    mapping["columns"] = {**mapping["columns"], "Area": "carpet_area"}
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", mapping)
    assert dry["ready"] == 2
    assert not [w for w in dry["warnings"] if "Rent per sq ft" in w], dry["warnings"]
    run_all(world, found["id"])
    made = codes("R")
    stored = vault_sql(
        "pilot",
        "select c.imported_ref, v.value, v.import_id::text from app.case_values v"
        " join app.cases c on c.id = v.case_id"
        " where v.field = 'rent_per_sqft' and c.imported_ref like 'R-%%'",
    )
    assert {ref: value for ref, value, _ in stored} == {"R-1": 1100, "R-2": 220}
    assert {i for _, _, i in stored} == {found["id"]}  # so Undo removes them
    high = eventually(lambda: open_keys(made["R-1"]), lambda k: "legal_dd_checklist" in k)
    low = eventually(lambda: open_keys(made["R-2"]), lambda k: "fin_ca_entry" in k)
    assert "fin_ca_entry" not in high and "fin_ca_entry" in low


def test_an_untouched_batch_is_undone_and_a_worked_one_isnt(
    world: World, imported: dict[str, str]
) -> None:
    """A running and an ended instance: both gone, with their history."""
    small = upload(
        world,
        "cases",
        FLOW,
        "u1.xlsx",
        xlsx([HEADERS, ["U-1", "U1", "Pune", 1, "Legal", None, None, *REQUIRED]]),
    )
    launched = ["U-2", "U2", "Pune", 1, "Launched", None, "01/01/2025", *REQUIRED]
    found = upload(world, "cases", FLOW, "u2.xlsx", xlsx([HEADERS, launched]))
    for f in (found, small):
        post(world, f"/app/admin/imports/{f['id']}/dry-run", site_mapping(f))
        run_all(world, f["id"])
    made = codes("U")
    instances = [
        r[0]
        for r in vault_sql(
            "pilot", "select process_instance_id from app.cases where imported_ref like 'U-%%'"
        )
    ]
    assert post(world, f"/app/admin/imports/{small['id']}/undo")["count"] == 1
    assert post(world, f"/app/admin/imports/{found['id']}/undo")["count"] == 1
    assert codes("U") == {} and len(made) == 2
    with engine_client() as op:
        for i in instances:
            assert op.get(f"history/process-instance/{i}").status_code == 404
    # the big batch has had Legal's steps done since (the join test): it stays
    world.http.post(f"/app/admin/imports/{imported['import']}/undo", headers=world.auth("admin"))
    assert len(codes("S")) == 36


def test_an_undo_waits_for_the_batch_importing(world: World) -> None:
    """Review of #376: a batch holds the import's lock while it adds rows; an undo then is refused
    rather than overwritten by the batch's status, and goes through once the batch is in."""
    found = upload(
        world,
        "cases",
        FLOW,
        "w.xlsx",
        xlsx([HEADERS, ["W-1", "W1", "Pune", 1, "Legal", None, None, *REQUIRED]]),
    )
    post(world, f"/app/admin/imports/{found['id']}/dry-run", site_mapping(found))
    run_all(world, found["id"])
    dsn = f"postgresql://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    with psycopg.connect(dsn, autocommit=True) as batch:  # a batch importing: it holds the lock
        batch.execute("select pg_advisory_lock(hashtext(%s))", (f"zm_import:{found['id']}",))
        refused = post(world, f"/app/admin/imports/{found['id']}/undo", status=409)
        assert "importing" in refused["detail"]
        assert len(codes("W")) == 1
    assert post(world, f"/app/admin/imports/{found['id']}/undo")["count"] == 1
    assert codes("W") == {}


def test_people_are_invited_with_department_level_and_manager(world: World) -> None:
    body = (
        "Name,Email,Department,Level,Manager email\n"
        f"Asha,asha@{DOMAIN},Legal,1,legal2@{DOMAIN}\n"
        f"Ravi,ravi@{DOMAIN},bd,2,asha@{DOMAIN}\n"
    ).encode()
    found = upload(world, "people", None, "people.csv", body)
    assert found["mapping"]["columns"]["Manager email"] == "manager_email"
    assert "region" not in {f["key"] for f in found["fields"]}  # no regions here
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", found["mapping"])
    assert dry["ready"] == 2
    assert run_all(world, found["id"])["imported"] == 2
    rows = vault_sql(
        "pilot",
        "select u.email, u.status, m.department, m.level, b.email from app.users u"
        " join app.memberships m on m.user_id = u.id left join app.users b on b.id = u.reports_to"
        " where u.email in (%s, %s) order by u.email",
        f"asha@{DOMAIN}",
        f"ravi@{DOMAIN}",
    )
    assert rows == [
        (f"asha@{DOMAIN}", "invited", "legal", 1, f"legal2@{DOMAIN}"),
        (f"ravi@{DOMAIN}", "invited", "bd", 2, f"asha@{DOMAIN}"),
    ]


def test_list_rows_load_once_and_undo_deactivates_them(world: World) -> None:
    body = b"City,Tier\nPune,2\nMysuru,3\n"
    found = upload(world, "list", "cities", "cities.csv", body)
    assert found["mapping"]["columns"] == {"City": "name", "Tier": "tier"} or found["mapping"][
        "columns"
    ] == {"Tier": "tier"}
    mapping = {"columns": {"City": "name", "Tier": "tier"}}
    post(world, f"/app/admin/imports/{found['id']}/dry-run", mapping)
    assert run_all(world, found["id"])["imported"] == 2
    again = upload(world, "list", "cities", "cities.csv", body)
    assert post(world, f"/app/admin/imports/{again['id']}/dry-run", mapping)["skipped"] == 2
    listed = world.http.get("/app/admin/imports", headers=world.auth("admin")).json()
    assert listed[0]["id"] == again["id"]
    assert listed[0]["by"] == "Admin"  # issue 346: the Import page says who ran each
    assert post(world, f"/app/admin/imports/{found['id']}/undo")["count"] == 2
    [(active,)] = vault_sql("pilot", "select count(*) from app.list_rows where active")
    assert active == 0


def test_a_title_named_as_a_column_still_lets_the_person_pick_the_headers(world: World) -> None:
    """PR 838 review: the first guess is the title, which a wider row below rules out."""
    body = b"City\nTown,Grade\nPune,2\n"
    found = upload(world, "list", "cities", "cities.csv", body)
    assert (found["header_row"], found["headers"]) == (2, ["Town", "Grade"])
    assert found["header_problem"] == "Row 2 has more cells than the header row"
    assert [x["row"] for x in found["first_lines"]] == [1, 2, 3]
    picked = upload(world, "list", "cities", "cities.csv", body, header_row=2)
    assert (picked["header_row"], picked["header_problem"]) == (2, None)
    upload(world, "list", "cities", "cities.csv", body, 422, header_row=1)


def test_a_sheets_values_are_checked_as_its_form_checks_them(world: World) -> None:
    """Issue 744: a list's choices and people, percents, bounds and the sheet's own row numbers."""
    cities = b"City,Tier,Head\nPune,2,Admin\nGoa,1,nobody\n"
    found = upload(world, "list", "cities", "cities.csv", cities)
    mapping: dict[str, Any] = {"columns": {"City": "name", "Tier": "tier", "Head": "head"}}
    dry = post(world, f"/app/admin/imports/{found['id']}/dry-run", mapping)
    assert dry["rows"][1]["errors"] == ["Head: 'nobody' isn't someone Head may name"]
    assert run_all(world, found["id"])["imported"] == 1
    assert vault_sql("pilot", "select \"values\" ->> 'head' from app.list_rows where active") == [
        (str(world.users["admin"]),)
    ]

    book = Workbook()
    book.active.title = "Cover"
    book.active.append(["Our sites"])
    tab = book.create_sheet("Sites")
    tab.append(["Sites under way, 2026"])
    tab.append(
        ["Site ID", "Site", "Status", "Address", "Model", "Zone", "Share", "Deposit", "City"]
    )
    for at, zone, share, deposit in ((5, "pune", 0.18, 1000), (7, "Punee", 0.18, -5)):
        cells = [f"V-{at}", f"Site {at}", "Legal", *REQUIRED, zone, share, deposit, "Pune"]
        for n, value in enumerate(cells, start=1):
            tab.cell(at, n, value)
        tab.cell(at, 7).number_format = "0%"
    out = io.BytesIO()
    book.save(out)

    found = upload(world, "cases", FLOW, "v.xlsx", out.getvalue())
    assert (found["tab"], found["tabs"], found["header_row"]) == ("Sites", ["Cover", "Sites"], 2)
    assert [x["row"] for x in found["first_lines"]] == [1, 2, 5, 7]
    picked = upload(world, "cases", FLOW, "v.xlsx", out.getvalue(), header_row=5, tab="Sites")
    assert (picked["header_row"], picked["headers"][0], picked["total"]) == (5, "V-5", 1)
    upload(world, "cases", FLOW, "v.xlsx", out.getvalue(), 422, tab="Cover")
    upload(world, "cases", FLOW, "v.xlsx", out.getvalue(), 422, header_row=3)

    mapping = {
        "id_column": "Site ID",
        "status_column": "Status",
        "statuses": STATUSES,
        "columns": {
            "Site": "site_name",
            "Address": "address",
            "Model": "store_model",
            "Zone": "zone",
            "Share": "rev_share",
            "Deposit": "deposit",
            "City": "city",
        },
    }
    path = f"/app/admin/imports/{found['id']}"
    zone = next(c for c in post(world, f"{path}/values", mapping) if c["field"] == "zone")
    assert [(v["value"], v["suggested"], v["exact"]) for v in zone["values"]] == [
        ("Punee", "Pune", False),
        ("pune", "Pune", True),
    ]
    dry = post(world, f"{path}/dry-run", mapping)
    assert [(r["row"], r["action"], r["errors"]) for r in dry["rows"]] == [
        (5, "import", []),
        (7, "refuse", ["Zone: 'Punee' isn't an option of Zone", "Deposit: At least 1000"]),
    ]
    done = run_all(world, found["id"])
    assert (done["imported"], done["failed"]) == (1, 1) and done["errors"][0].startswith("Row 7: ")
    values = vault_sql(
        "pilot",
        "select v.field, v.value from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.imported_ref = 'V-5' and v.field in ('zone', 'rev_share', 'deposit') order by 1",
    )
    assert values == [("deposit", 1000), ("rev_share", 18), ("zone", "Pune")]


def test_an_import_uploaded_before_rows_had_numbers_goes_on(world: World) -> None:
    """Issue 744: started by the API before, continued by this one."""
    sheet = xlsx([HEADERS, *([f"O-{n}", f"Old {n}", *[None] * 5, *REQUIRED] for n in range(22))])
    found = upload(world, "cases", FLOW, "old.xlsx", sheet)
    vault_sql(
        "pilot",
        "update app.imports set sheet_rows ="
        " (select jsonb_agg(r - ' row' order by n) from jsonb_array_elements(sheet_rows)"
        " with ordinality x(r, n)) where id = %s",
        found["id"],
    )
    post(world, f"/app/admin/imports/{found['id']}/dry-run", site_mapping(found))
    done = run_all(world, found["id"])
    assert (done["failed"], done["total"]) == (22, 22)
    assert [e.split(":")[0] for e in done["errors"]] == [f"Row {n + 2}" for n in range(22)]

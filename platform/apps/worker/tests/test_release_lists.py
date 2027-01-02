"""Release to client keeps the client's own lists (issue 736), on a vault database of its own in the
pg-iso cluster (`-m integration`); its engine is empty, as the engine's purge has its own test."""

import asyncio
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import release
from zm_worker import vault_migrate

from .test_release_step import PG_ISO, ROLES

pytestmark = pytest.mark.integration


class Vault:
    def __init__(self, admin: str, api: str) -> None:
        self.admin, self.api = admin, api
        self.tester, self.person = str(uuid.uuid4()), str(uuid.uuid4())

    def sql(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.admin, autocommit=True) as db:
            found = db.execute(query, params)
            return found.fetchall() if found.description else []

    def imported(self, kind: str, target: str, file: str) -> str:
        return self.sql(
            "insert into app.imports (kind, target, file_name, created_by)"
            " values (%s, %s, %s, %s) returning id",
            (kind, target, file, self.tester),
        )[0][0]

    def rows(self, key: str, prefix: str, n: int, source: str | None = None) -> None:
        self.sql(
            "insert into app.list_rows (list_key, label, import_id, updated_by)"
            " select %s, %s || g, %s, %s from generate_series(1, %s) g",
            (key, prefix, source, self.tester, n),
        )

    def left(self, key: str = "vendors") -> dict[str, int]:
        return dict(
            self.sql(
                "select rtrim(label, '0123456789'), count(*) from app.list_rows"
                " where list_key = %s group by 1",
                (key,),
            )
        )


@pytest.fixture
def vault() -> Iterator[Vault]:
    name = f"zm_lists_{uuid.uuid4().hex[:8]}"
    server = f"postgresql://postgres:postgres@localhost:{PG_ISO}"
    with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
        pg.execute(f'create database "{name}"')
    try:
        vault_migrate.apply(f"{server}/{name}", ROLES)
        v = Vault(
            f"{server}/{name}", f"postgresql://zm_api:{ROLES['zm_api']}@localhost:{PG_ISO}/{name}"
        )
        for user, rehearsal in ((v.tester, True), (v.person, False)):
            v.sql(
                "insert into app.users (id, email, name, status, rehearsal)"
                " values (%s, %s, 'U', 'active', %s)",
                (user, f"{user}@x.test", rehearsal),
            )
        # the issue's own numbers: 40 of the client's, 5 samples, 1 typed by hand
        v.rows("vendors", "own ", 40, v.imported("list", "vendors", "our-vendors.xlsx"))
        v.rows("vendors", "sample ", 5, v.imported("cases", "launch", "Sample 20 Store launch"))
        v.rows("vendors", "typed ", 1)
        yield v
    finally:
        with psycopg.connect(f"{server}/postgres", autocommit=True) as pg:
            pg.execute(f'drop database if exists "{name}" with (force)')


def purge(v: Vault, *args: Any) -> None:
    async def go() -> None:
        db = create_async_engine(v.api.replace("postgresql:", "postgresql+asyncpg:"))
        try:
            await release.purge_vault(db, *args)
        finally:
            await db.dispose()

    asyncio.run(go())


def preview(v: Vault) -> release.ReleasePreview:
    async def go() -> release.ReleasePreview:
        db = create_async_engine(v.api.replace("postgresql:", "postgresql+asyncpg:"))
        ctx: Any = SimpleNamespace(operaton=Engine(), db=db)
        try:
            return await release.preview(ctx)
        finally:
            await db.dispose()

    return asyncio.run(go())


def test_the_clients_own_rows_stay_and_the_samples_go(vault: Vault) -> None:
    purge(vault)
    assert vault.left() == {"own ": 40, "typed ": 1}


def test_a_kept_row_loses_its_import_and_test_person_and_can_still_be_changed(vault: Vault) -> None:
    by_person = vault.sql(
        "insert into app.list_rows (list_key, label, updated_by) values ('cities', 'Pune', %s)"
        " returning updated_by",
        (vault.person,),
    )
    purge(vault)
    assert vault.sql(
        "select distinct import_id, updated_by from app.list_rows where list_key = 'vendors'"
    ) == [(None, None)]
    assert vault.sql("select updated_by from app.list_rows where list_key = 'cities'") == by_person
    # as the API writes it: an edit, and switched off
    with psycopg.connect(vault.api, autocommit=True) as db:
        changed = db.execute(
            "update app.list_rows set label = 'renamed', active = false, updated_by = %s"
            " where label = 'own 1'",
            (vault.person,),
        )
        assert changed.rowcount == 1


def test_a_list_chosen_to_go_loses_its_imported_rows_and_no_other_list_does(vault: Vault) -> None:
    vault.rows("cities", "own ", 3, vault.imported("list", "cities", "cities.xlsx"))
    purge(vault, ["vendors"])
    assert vault.left() == {"typed ": 1}  # typed by hand: never in the switch
    assert vault.left("cities") == {"own ": 3}


def test_a_row_whose_import_is_not_clearly_ours_stays(vault: Vault) -> None:
    vault.rows("vendors", "unclear ", 2, vault.imported("cases", "launch", "old-sites.xlsx"))
    vault.rows("vendors", "named ", 2, vault.imported("list", "vendors", "Sample vendors.xlsx"))
    purge(vault)
    assert vault.left() == {"own ": 40, "typed ": 1, "unclear ": 2, "named ": 2}


class Engine:
    """An engine with nothing left on it."""

    async def count(self, _resource: str, **_query: Any) -> int:
        return 0

    async def delete_user(self, _user: str) -> None: ...

    async def authorizations_of(self, _user: str) -> list[dict[str, Any]]:
        return []


@pytest.mark.parametrize(
    ("chosen", "left"), [([], {"own ": 40, "typed ": 1}), (["vendors"], {"typed ": 1})]
)
@pytest.mark.parametrize("dies_in", ["purge_vault", "purge_bucket"])
def test_a_release_that_dies_in_the_middle_leaves_the_same_rows_when_run_again(
    vault: Vault,
    monkeypatch: pytest.MonkeyPatch,
    chosen: list[str],
    left: dict[str, int],
    dies_in: str,
) -> None:
    """Before the vault's purge, and after it, when nothing says any more where a row came from."""

    async def wait() -> None: ...

    async def go() -> None:
        db = create_async_engine(vault.api.replace("postgresql:", "postgresql+asyncpg:"))
        ctx: Any = SimpleNamespace(operaton=Engine(), db=db, storage=None)
        try:
            await release.run(ctx, wait, lambda: None, chosen)
        finally:
            await db.dispose()

    async def killed(*_args: Any) -> None:
        raise RuntimeError("worker killed")

    with monkeypatch.context() as patched:
        patched.setattr(release, dies_in, killed)
        with pytest.raises(RuntimeError, match="worker killed"):
            asyncio.run(go())
    asyncio.run(go())
    assert vault.left() == left
    assert vault.sql("select count(*) from app.imports") == [(0,)]
    assert vault.sql("select count(*) from app.users where rehearsal") == [(0,)]


def test_a_row_that_had_to_go_and_is_still_there_stops_the_purge(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted before the imports go, as only they say where a row came from; all or nothing."""
    without = tuple(s for s in release.PURGE if not s.startswith("delete from app.list_rows"))
    monkeypatch.setattr(release, "PURGE", without)
    with pytest.raises(RuntimeError, match="list rows 5"):
        purge(vault)
    with pytest.raises(RuntimeError, match="list rows 45"):
        purge(vault, ["vendors"])
    assert vault.left() == {"own ": 40, "sample ": 5, "typed ": 1}
    assert vault.sql("select count(*) from app.imports") == [(2,)]


def test_an_undone_imports_rows_go_but_not_one_brought_back(vault: Vault) -> None:
    wrong = vault.imported("list", "vendors", "wrong.xlsx")
    vault.rows("vendors", "wrong ", 40, wrong)
    vault.sql("update app.imports set status = 'undone' where id = %s", (wrong,))
    vault.sql("update app.list_rows set active = false where import_id = %s", (wrong,))
    vault.sql("update app.list_rows set active = true, label = 'back 1' where label = 'wrong 7'")
    vault.sql("update app.list_rows set active = false where label = 'own 1'")  # only switched off
    found = preview(vault)
    assert found.list_rows == 44  # 39 undone, 5 samples
    [vendors] = found.lists
    assert (vendors.imported, vendors.imported_active) == (41, 40)
    purge(vault)
    assert vault.left() == {"own ": 40, "typed ": 1, "back ": 1}


def test_a_kept_row_no_longer_names_a_test_person(vault: Vault) -> None:
    def add(values: dict[str, Any], label: str) -> None:
        vault.sql(
            "insert into app.list_rows (list_key, \"values\", label) values ('centres', %s, %s)",
            (Jsonb(values), label),
        )

    t, p = vault.tester, vault.person
    add({"name": "Pune", "owner": t, "deputy": t.upper(), "code": 7}, f"Pune {t} {t.upper()} 7")
    add({"name": "Delhi", "owner": p}, f"Delhi {p}")
    add({"name": f"see {t}"}, f"see {t}")  # words that hold an id aren't a person's value
    purge(vault)
    assert vault.sql(
        "select \"values\", label from app.list_rows where list_key = 'centres' order by label"
    ) == [
        ({"name": "Delhi", "owner": p}, f"Delhi {p}"),
        ({"name": "Pune", "code": 7}, "Pune 7"),
        ({"name": f"see {t}"}, f"see {t}"),
    ]


def test_the_preview_says_whose_rows_they_are_and_which_list_a_compulsory_field_needs(
    vault: Vault,
) -> None:
    vault.sql("update app.list_rows set active = false where label in ('own 1', 'own 2')")
    vault.rows("cities", "sample ", 5, vault.imported("cases", "launch", "Sample 5 Store launch"))
    vault.rows("unused", "sample ", 5, vault.imported("cases", "launch", "Sample 6 Store launch"))
    vault.rows("dropped", "typed ", 2)
    vault.rows("unused", "typed ", 12)
    vault.sql(
        "update app.list_rows set \"values\" = jsonb_build_object('name', label, 'bank', '9876')"
    )
    workflow = {
        "lists": [
            {
                "key": k,
                "label": k.title(),
                "columns": [{"key": c, "label": c} for c in ("name", "bank")],
            }
            for k in ("vendors", "cities", "zones", "brands", "areas", "unused")
        ],
        "fields": {
            "vendor": {"type": "lookup", "source": {"list": "vendors"}, "show": ["name"]},
            "city": {"type": "select", "options_from": {"list": "cities", "label": "name"}},
            "zone": {"type": "select", "options_from": {"list": "zones", "label": "name"}},
            "area": {"type": "select", "options_from": {"list": "areas", "label": "name"}},
            "brand": {"type": "select", "options_from": {"list": "brands", "label": "name"}},
        },
    }
    forms = {
        "start:launch": {"schema": {"properties": {}, "required": ["vendor", "city"]}},
        "legal": {
            "schema": {
                "properties": {"zone": {"x-zm-required-if": {}}, "area": {}, "brand": {}},
                "required": [],
                "x-zm-layout": [
                    {"required_if": {}, "rows": [[{"field": "area"}]]},
                    {"rows": [[{"field": "brand"}]]},
                ],
            }
        },
    }
    vault.sql(
        "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
        " process_keys, sha256, active) values (1, 'd', %s, %s, '{}', '{}', '{}', 'x', true)",
        (Jsonb(workflow), Jsonb(forms)),
    )

    found = preview(vault)
    assert found.list_rows == 15  # the samples
    lists = {x.key: x.model_dump(exclude={"key"}) for x in found.lists}
    typed = lists["unused"].pop("typed_rows")
    assert len(typed) == release.TYPED_SHOWN and set(typed) <= {f"typed {n}" for n in range(1, 13)}
    none = {"imported": 0, "imported_active": 0, "files": [], "typed": 0, "typed_active": 0}
    assert lists == {
        "vendors": {
            "label": "Vendors",
            "imported": 40,
            "imported_active": 38,
            "files": ["our-vendors.xlsx"],
            "typed": 1,
            "typed_active": 1,
            "typed_rows": ["typed 1"],
            "compulsory": True,
        },
        "cities": {"label": "Cities", **none, "typed_rows": [], "compulsory": True},
        "zones": {"label": "Zones", **none, "typed_rows": [], "compulsory": True},
        # only through its section's rule
        "areas": {"label": "Areas", **none, "typed_rows": [], "compulsory": True},
        "unused": {"label": "Unused", **none, "typed": 12, "typed_active": 12, "compulsory": False},
        # no longer in the release: kept, so shown, but nothing says which column is its name
        "dropped": {
            "label": "dropped",
            **none,
            "typed": 2,
            "typed_active": 2,
            "typed_rows": [],
            "compulsory": False,
        },
    }


def test_a_row_that_names_only_test_people_goes_and_a_blank_one_stays(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add(label: str, values: dict[str, Any], source: str | None = None) -> None:
        vault.sql(
            'insert into app.list_rows (list_key, label, "values", import_id)'
            " values ('approvers', %s, %s, %s)",
            (label, Jsonb(values), source),
        )

    t, p = vault.tester, vault.person
    add(f"{t}", {"first": t})
    add(f"{t} {t}", {"first": t, "second": t.upper()}, vault.imported("list", "approvers", "a.csv"))
    add("blank before", {})
    add("with a name", {"first": t, "region": "North"})
    add("with a real person", {"first": t, "second": p})
    found = preview(vault)
    assert found.list_rows == 7  # with the 5 samples
    [approvers] = [x for x in found.lists if x.key == "approvers"]
    assert (approvers.imported, approvers.typed, approvers.typed_active) == (0, 3, 3)

    with monkeypatch.context() as patched:  # the check counts them too
        without = tuple(s for s in release.PURGE if not s.startswith("delete from app.list_rows"))
        patched.setattr(release, "PURGE", without)
        with pytest.raises(RuntimeError, match="list rows 7"):
            purge(vault)

    purge(vault)
    assert vault.left("approvers") == {"blank before": 1, "with a name": 1, "with a real person": 1}


def test_an_import_that_stopped_part_way_says_so(vault: Vault) -> None:
    part = vault.imported("list", "vendors", "more.xlsx")
    vault.rows("vendors", "more ", 200, part)
    vault.sql(
        "update app.imports set status = 'running', position = 200, total = 500 where id = %s",
        (part,),
    )
    [vendors] = preview(vault).lists
    assert vendors.imported == 240
    assert vendors.files == ["more.xlsx (import not finished: 200 of 500)", "our-vendors.xlsx"]


def test_only_a_list_the_client_has_can_be_chosen(vault: Vault) -> None:
    async def go() -> list[str]:
        db = create_async_engine(vault.api.replace("postgresql:", "postgresql+asyncpg:"))
        try:
            return await release.unknown_lists(db, ["vendors", "vendorz"])
        finally:
            await db.dispose()

    assert asyncio.run(go()) == ["vendorz"]

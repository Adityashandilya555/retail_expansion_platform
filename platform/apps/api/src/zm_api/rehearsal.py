"""The rehearsal cast (#359): test people for a client that isn't live yet.

`POST /owner/clients/{id}/rehearsal/cast` makes one member per persona the preview knows
(`preview.people_of`: each department level, each region approver, each role holder), seeded with
the client's test password (#358) and mirrored into its Operaton by `users.seed_users`; managers
are the next level up in the department, and the first top-level "admin" persona is the test
client admin. Each member's email comes from its persona, so running it again creates nobody.
Every route is a 409 unless the client's stage is `rehearsal`.

Sample sites (#360): `POST .../rehearsal/sites` makes cases with `preview_mock.dataset` (values and
stage positions) and starts each through the import path (`imports.start_imported`) as the test
client admin, under one `app.imports` row, so the Sites import's Undo removes the batch. The data
lists the flow's lookups and list-backed selects read get sample rows under the same import.
"""

import random
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from zm_api import imports, lists, lookups, people, preview, preview_mock, release, tasks
from zm_api.context import ClientContext, Preview, owner_router
from zm_api.drafts import owner_client
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    FormInvalid,
    NotFound,
    UnprocessableContent,
)
from zm_api.people import Name, UserOut
from zm_api.users import seed_users
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.uniques import Rule, fingerprint, rules_for

NOT_REHEARSAL = "Only a client in rehearsal has a rehearsal cast"


async def rehearsal_client(ctx: Annotated[ClientContext, Depends(owner_client)]) -> ClientContext:
    if ctx.client.stage != "rehearsal":
        raise Conflict(NOT_REHEARSAL)
    return ctx


RehearsalClient = Annotated[ClientContext, Depends(rehearsal_client)]


def email_of(slug: str, *parts: object) -> str:
    """`legal.l1.west@pilot.rehearsal.test`: `.test` never delivers mail."""
    local = re.sub(r"[^a-z0-9]+", ".", ".".join(str(p) for p in parts if p).lower()).strip(".")
    return f"{local or 'member'}@{slug}.rehearsal.test"


def cast_of(slug: str, workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    """`seed_users` rows, one per persona."""
    departments = {d["key"]: d for d in workflow["org"]["departments"]}

    def email(p: Preview) -> str:
        return email_of(slug, p.department, f"l{p.level}", p.region, p.role)

    def above(department: str, level: int) -> int | None:
        return min(
            (lv["n"] for lv in departments[department]["levels"] if lv["n"] > level), default=None
        )

    def top(p: Preview) -> bool:
        return p.region is None and p.role is None and above(p.department, p.level) is None

    found = preview.people_of(workflow)
    tops = [p for p in found if top(p)]
    named = [p for p in tops if "admin" in _level_name(departments, p).lower()]
    admin = (named or tops)[0]
    return [
        {
            "email": email(p),
            "name": p.label,
            "department": p.department,
            "level": p.level,
            "region": p.region,
            "role": p.role,
            "reports_to": email(Preview(p.department, up, ""))
            if (up := above(p.department, p.level)) is not None
            else None,
            "admin": p is admin,
        }
        for p in found
    ]


def _level_name(departments: Mapping[str, Any], p: Preview) -> str:
    return next(
        lv.get("name", "") for lv in departments[p.department]["levels"] if lv["n"] == p.level
    )


async def members(ctx: ClientContext) -> list[UserOut]:
    async with ctx.db.connect() as conn:
        return await people._users(conn, "u.rehearsal")


routes = owner_router()


@routes.post("/clients/{client_id}/rehearsal/cast")
async def create_cast(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """One rehearsal member per persona of the draft, with the test password (409 until set);
    again, it creates nobody new. Answers every member. 422 when the draft can't be published."""
    password = people.rehearsal_password(ctx.client)
    workflow = (await preview.draft_release(ctx)).workflow
    await seed_users(ctx, cast_of(ctx.client.slug, workflow), password=password, rehearsal=True)
    return await members(ctx)


@routes.get("/clients/{client_id}/rehearsal/members")
async def list_members(client_id: UUID, ctx: RehearsalClient) -> list[UserOut]:
    """The rehearsal's people, by name."""
    return await members(ctx)


class MemberIn(BaseModel):
    name: Name
    department: str
    level: int
    role: str | None = None
    """A key of the draft's `org.roles`."""
    region: str | None = None
    """A key of the draft's `org.regions`."""
    manager: UUID | None = None
    """Another rehearsal member."""
    admin: bool = False
    """A test client admin too (the cast makes one; the owner may add more)."""


@routes.post("/clients/{client_id}/rehearsal/members", status_code=201)
async def add_member(client_id: UUID, body: MemberIn, ctx: RehearsalClient) -> UserOut:
    """One more rehearsal member, checked against the draft (422); the email comes from the name
    (409 when someone has it)."""
    password = people.rehearsal_password(ctx.client)
    org = (await preview.draft_release(ctx)).workflow["org"]
    department = next((d for d in org["departments"] if d["key"] == body.department), None)
    errors = []
    if department is None:
        errors.append(FieldError(path="/department", message="The draft has no such department"))
    elif body.level not in {lv["n"] for lv in department["levels"]}:
        errors.append(FieldError(path="/level", message="The department has no such level"))
    if body.role and body.role not in {r["key"] for r in org.get("roles", [])}:
        errors.append(FieldError(path="/role", message="The draft has no such role"))
    if body.region and body.region not in {r["key"] for r in org.get("regions", [])}:
        errors.append(FieldError(path="/region", message="The draft has no such region"))
    email = email_of(ctx.client.slug, body.name)
    async with ctx.db.connect() as conn:
        manager = (
            await conn.execute(
                text("select email from app.users where id = :id and rehearsal"),
                {"id": body.manager},
            )
        ).scalar_one_or_none()
    if body.manager and manager is None:
        errors.append(FieldError(path="/manager", message="No such rehearsal member"))
    if errors:
        raise UnprocessableContent("The member doesn't fit the draft", errors=errors)
    row = {**body.model_dump(exclude={"manager"}), "email": email, "reports_to": manager}
    try:  # the insert decides: two adds of one name at once give one 201 and one 409
        [seeded] = await seed_users(ctx, [row], password=password, rehearsal=True, only_new=True)
    except Conflict:
        raise Conflict(
            "Email taken",
            errors=[FieldError(path="/name", message=f"{email} is taken: pick another name")],
        ) from None
    async with ctx.db.connect() as conn:
        return (await people._users(conn, "u.id = :id", id=seeded.id))[0]


@routes.get("/clients/{client_id}/release/preview")
async def release_preview(client_id: UUID, ctx: RehearsalClient) -> release.ReleasePreview:
    """What Release (issue 363) removes: the console's confirmation shows it."""
    return await release.preview(ctx)


# --- sample sites (#360) -------------------------------------------------------------------------

SAMPLE = "Sample "
"""A sample batch's `app.imports.file_name` starts with it: "Sample 20 Store launch"."""
LIST_ROWS = 5
"""Sample rows each data list a sample batch reads gets."""

ListRow = tuple[str, dict[str, Any]]
"""A data list row: its id and values."""


def form_fields(workflow: Mapping[str, Any], form_keys: Iterable[str]) -> set[str]:
    forms = workflow.get("forms", {})
    return {
        c["field"]
        for k in form_keys
        for section in forms.get(k, {}).get("sections", [])
        for row in section["rows"]
        for c in row
    }


def site_fields(workflow: Mapping[str, Any], flow: Mapping[str, Any], done: set[str]) -> set[str]:
    """What a site has filled in by now: its start form and the forms of the stages it finished.
    `flow` flattened (`tasks.flat_flow`), `done` its stage keys."""
    steps = [t for s in flow["stages"] if s["key"] in done for t in tasks_in(stage_steps(s))]
    keys = [flow["start"]["form"], *(t["form"] for t in steps if "form" in t)]
    return form_fields(workflow, keys)


def sample_list_rows(
    workflow: Mapping[str, Any], list_keys: Iterable[str], seed: int
) -> dict[str, list[tuple[dict[str, Any], str]]]:
    """`LIST_ROWS` rows per list, as `lists.checked` takes them: (values, label)."""
    out: dict[str, list[tuple[dict[str, Any], str]]] = {}
    defs = {x["key"]: x for x in workflow.get("lists", [])}
    for key in list_keys:
        columns = defs[key]["columns"]
        rows: list[tuple[dict[str, Any], str]] = []
        for n in range(1, LIST_ROWS + 1):
            rng = preview_mock._rng("sample-list", seed, key, n)
            ctx = preview_mock.Context(preview_mock.place(rng), datetime.now(UTC), n=n)
            raw = {
                c["key"]: preview_mock.value({**c, "type": c.get("type", "text")}, ctx, rng)
                for c in columns
            }
            try:
                row = lists.checked(columns, {k: v for k, v in raw.items() if v is not None})
            except FormInvalid:
                continue  # a column type mock data can't fill: the row is left out
            if row[1] not in {label for _, label in rows}:
                rows.append(row)
        out[key] = rows
    return out


def _picked(
    workflow: Mapping[str, Any], key: str, rows: Mapping[str, list[ListRow]], rng: random.Random
) -> dict[str, Any]:
    """A list-backed field's value picked from its list's rows, with a lookup's fills; {} when it
    has no rows to pick from, or reads another flow's cases."""
    src = lookups.source_of(workflow, key)
    if src is None or src.kind != "list" or not rows.get(src.key):
        return {}
    row_id, values = rng.choice(rows[src.key])
    f = workflow["fields"][key]
    if f["type"] == "lookup":  # as a submit stores a pick (`lookups`)
        label = lookups._found(row_id, values, src.show).label
        fills = {to: values[c] for c, to in src.fills if values.get(c) is not None}
        return {key: {"source": src.name, "id": row_id, "label": label}, **fills}
    text_ = values.get(src.show[0])
    if text_ is None:
        return {}
    return {key: text_ if f["type"] == "select" else [text_]}


def planned_site(
    workflow: Mapping[str, Any],
    flow_key: str,
    mock: preview_mock.MockCase,
    ref: str,
    rows: Mapping[str, list[ListRow]],
) -> imports.Planned:
    """A mock case as an import row: its stage positions as `plan_cases` places a sheet row's, its
    values those of the forms it has passed (no files: a sample has none)."""
    flow = tasks._flow(workflow, flow_key)
    assert flow is not None
    own = imports.flow_stages(workflow, flow_key)
    main = {s.key: s.via or s.key for s in mock.stages}  # a sub-flow's stage runs in its use
    p = imports.Planned(imports.RowPlan(row=mock.n, ref=ref, action="import", outcome=mock.status))
    if mock.status == "open":
        p.plan.stages = list(dict.fromkeys(main[s.key] for s in mock.stages if s.state == "open"))
        p.before, p.done = imports.stage_tokens(own, p.plan.stages)
    elif mock.status == "closed":
        closed = next(main[s.key] for s in mock.stages if s.state == "closed")
        p.plan.stages = [closed]
        p.done = imports._closed_done(own, closed)
        p.before = [f"closed_{closed}_end"]
    else:
        p.done = [s["key"] for s in own]
        p.before = ["completed_end"]
    for k in p.done:
        runs = [s for s in mock.stages if main[s.key] == k]
        starts = [s.started_at for s in runs if s.started_at]
        ends = [s.ended_at for s in runs if s.ended_at]
        if starts or ends:
            p.dates[k] = (
                min(starts).date() if starts else None,
                max(ends).date() if ends else None,
            )
    finished = {s.key for s in mock.stages if s.state == "done"}
    defs = workflow.get("fields", {})
    rng = preview_mock._rng("sample-pick", ref)
    for key in sorted(site_fields(workflow, flow, finished)):
        kind = defs.get(key, {}).get("type")
        if kind in ("lookup", "select", "multi_select") and lookups.source_of(workflow, key):
            p.values |= {k: v for k, v in _picked(workflow, key, rows, rng).items() if k in defs}
        elif kind != "document" and key in mock.values:
            p.values.setdefault(key, mock.values[key])
    return p


def told_apart(
    workflow: Mapping[str, Any],
    planned: list[imports.Planned],
    rules: Sequence[Rule],
    taken: Mapping[tuple[str, str], str],
) -> None:
    """Made-up values repeat: a sample whose unique value (#481) another sample or a case already
    has gets its own, by its ref in the rule's first text field, or goes without one."""
    defs = workflow.get("fields", {})
    for rule in rules:
        if rule.on_clash != "refuse":
            continue
        used: set[str] = set()
        for p in planned:
            value = fingerprint(rule, p.values)
            if value is None:
                continue
            if value in used or (rule.id, value) in taken:
                words = next((f for f in rule.fields if defs[f]["type"] in TEXTS), None)
                if words is None:
                    p.values.pop(rule.fields[0])
                    continue
                p.values[words] = p.plan.ref
                value = fingerprint(rule, p.values) or value
            used.add(value)


TEXTS = ("text", "textarea")


class SitesIn(BaseModel):
    flow: str
    count: int = Field(20, ge=1, le=50)


async def test_admin(ctx: ClientContext) -> UUID:
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(
                    "select id from app.users where rehearsal and is_client_admin"
                    " and status = 'active' order by created_at limit 1"
                )
            )
        ).scalar_one_or_none()
    if found is None:
        raise Conflict("Create the cast first: sample sites are started by its test client admin")
    return found


async def sample_batches(ctx: ClientContext, import_id: UUID | None = None) -> list[Any]:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select i.id, i.kind, i.target, i.file_name, i.status, i.total, i.imported,"
                " i.skipped, i.failed, i.created_at, coalesce(nullif(u.name, ''), u.email) as by"
                " from app.imports i left join app.users u on u.id = i.created_by"
                " where i.kind = 'cases' and starts_with(i.file_name, :s)"
                " and (cast(:id as uuid) is null or i.id = :id)"
                " order by i.created_at desc limit 50"
            ),
            {"s": SAMPLE, "id": import_id},
        )
        return [imports.PastImport(**r) for r in rows.mappings()]


@routes.get("/clients/{client_id}/rehearsal/sites")
async def list_samples(client_id: UUID, ctx: RehearsalClient) -> list[imports.PastImport]:
    """The sample batches, newest first, with Undo."""
    return await sample_batches(ctx)


@routes.post("/clients/{client_id}/rehearsal/sites", status_code=201)
async def add_samples(client_id: UUID, body: SitesIn, ctx: RehearsalClient) -> imports.PastImport:
    """`count` sample sites of `flow` on the latest release, at mixed stages, started as the test
    client admin through the import path (409 without the cast); the data lists their lookups
    read get sample rows. One batch: the Undo of the import removes it all."""
    admin = await test_admin(ctx)
    async with ctx.db.begin() as conn:
        rel = await imports._release(conn)
        flow = tasks._flow(rel.workflow, body.flow)
        if flow is None or body.flow not in rel.process_keys:
            raise NotFound("No such flow")
        importer = await tasks.person(conn, admin)
        import_id = (
            await conn.execute(
                text(
                    "insert into app.imports (kind, target, file_name, status, total, created_by)"
                    " values ('cases', :t, :n, 'running', :total, :u) returning id"
                ),
                {
                    "t": body.flow,
                    "n": f"{SAMPLE}{body.count} {flow.get('name', body.flow)}",
                    "total": body.count,
                    "u": admin,
                },
            )
        ).scalar_one()
    wf = rel.workflow
    seed = import_id.int % 2**31
    data = preview_mock.dataset(
        ctx.client.slug, wf, seed, datetime.now(UTC).date(), per_flow=body.count
    )
    mocks = [c for c in data.cases if c.flow == body.flow]
    used = {k for s in flow["stages"] for k in site_fields(wf, flow, {s["key"]})}
    sources = [lookups.source_of(wf, k) for k in sorted(used)]
    list_keys = sorted({s.key for s in sources if s is not None and s.kind == "list"})
    rows: dict[str, list[ListRow]] = {}
    async with ctx.db.begin() as conn:
        for key, made in sample_list_rows(wf, list_keys, seed).items():
            rows[key] = []
            for values, label in made:
                row_id = (
                    await conn.execute(
                        text(
                            'insert into app.list_rows (list_key, "values", label, updated_by,'
                            " import_id) values (:k, :v, :l, :u, :i) returning id"
                        ).bindparams(bindparam("v", type_=JSONB)),
                        {"k": key, "v": values, "l": label, "u": admin, "i": import_id},
                    )
                ).scalar_one()
                rows[key].append((str(row_id), values))
    short = str(import_id)[:6].upper()
    planned = [
        planned_site(wf, body.flow, m, f"SAMPLE-{short}-{m.n:02d}", rows)
        for m in sorted(mocks, key=lambda c: c.n)
    ]
    imports.with_formulas(rel.forms, planned)
    binding = rules_for(wf, body.flow)
    if binding:
        async with ctx.db.connect() as conn:
            taken = await imports._taken(conn, planned, binding)
        told_apart(wf, planned, binding, taken)
    imported = failed = 0
    errors: list[str] = []
    for p in planned:
        try:
            await imports.start_imported(ctx, rel, body.flow, importer, p, import_id)
            imported += 1
        except ApiError as e:
            failed += 1
            errors.append(f"Sample {p.plan.row}: {e.detail}")
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.imports set status = 'done', position = total, imported = :i,"
                " failed = :f, errors = :e, finished_at = now() where id = :id"
            ).bindparams(bindparam("e", type_=JSONB)),
            {"i": imported, "f": failed, "e": errors, "id": import_id},
        )
    return (await sample_batches(ctx, import_id))[0]


@routes.post("/clients/{client_id}/rehearsal/sites/{import_id}/undo")
async def undo_samples(client_id: UUID, import_id: UUID, ctx: RehearsalClient) -> lists.Count:
    """The batch's cases gone from the app and the engine, its list rows deactivated: the Sites
    import's Undo, done as the test client admin, whatever was done on them since."""
    if not await sample_batches(ctx, import_id):
        raise NotFound("No such sample batch")
    admin = await test_admin(ctx)
    async with ctx.db.begin() as lock:
        await imports._hold(lock, import_id, "This batch is busy")
        batch = await imports._batch(lock, import_id)
        return lists.Count(count=await imports.undo(ctx, batch, admin, samples=True))

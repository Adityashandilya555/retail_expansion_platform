"""Publish (#23): the client's draft → a release on that client's own Operaton.

1. Compile the draft (`zm_compiler.compile`, #19), refuse a required field the client app can't
   fill (#172, `drafts.fill_errors`) and check it against every published release's fields
   (S2-25, `zm_api.versioning`).
2. Make sure its level groups (`<dept>__L<n>`) exist in the client's Operaton.
3. Deploy every BPMN resource plus `zm-release.json` as one deployment named `<slug>-release`,
   with duplicate filtering and `deploy-changed-only=false`: an unchanged draft gives back the
   existing deployment (no new version); any change, a form label included (it changes
   `zm-release.json`), redeploys every resource, which the stage call activities bound with
   `calledElementBinding="deployment"` need (DeployCmd.java:207-263, CallableElementUtil:94-96).
4. Record the release as the next active version, unless that deployment is already recorded,
   and on the draft as its `base_version`. A new release's workflow is stamped: `since` on the
   fields it adds, `required_from_version` on those it makes required (unless the owner decided
   they bind running sites too, #66); a type change waits for the owner's decision, and the
   decisions are cleared once a new release carries them.
   Steps 1-4 run in one client-database transaction under a per-client advisory lock, so two
   publishes at once deploy and number their versions in the same order.
5. Index it in `platform.releases` (idempotent, so a retried publish repairs a missing row), and
   ship the client's approved change requests whose edits a release carries (S2-24b,
   `cr_review.ship`): `shipped`, with the first release that carried them as
   `shipped_in_version`. A retried publish ships what the failed one didn't.

Operaton failing in steps 2-3 raises before anything is written (502); a database failure after
the deploy is a 503, and publishing again completes it (the deploy is then a duplicate).
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import cr_review, decisions, drafts, releases, sandbox, versioning
from zm_api.clients import forget_overview
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.errors import (
    BadRequest,
    Conflict,
    EngineMessage,
    NotFound,
    ServiceUnavailable,
    UnprocessableContent,
)
from zm_api.operaton import OperatonError
from zm_api.registry import get_client
from zm_compiler import CompileError, Release, compile, process_key
from zm_schema import SchemaVersionError, migrate
from zm_schema import rules as rule_tables
from zm_schema.semantics import roles_used

RELEASE_RESOURCE = "zm-release.json"
SOURCE = "zm-publish"


@dataclass(frozen=True)
class PublishResult:
    version: int
    deployment_id: str
    created: bool
    """False when the draft was unchanged and the existing release came back."""
    sha256: str
    warnings: tuple[str, ...] = ()
    """Roles a flow uses that no active user holds, rule table rows no case reaches: the publish
    goes ahead."""


def role_warnings(wf: Any, held: set[str]) -> tuple[str, ...]:
    """One warning for each role in use that nobody holds; they never block a publish."""
    names = {r.key: r.name for r in wf.org.roles}
    return tuple(
        f'Nobody holds the role "{names[key]}" ({key}), used by {", ".join(uses)}; its steps'
        " reach no one until a client admin assigns it on People"
        for key, uses in roles_used(wf).items()
        if key not in held and key in names
    )


def rule_warnings(wf: Any) -> tuple[str, ...]:
    """Rows of a `first` rule table that no case reaches (issue 228): never blocking."""
    return tuple(
        f"Rule table {key}: {p.message}"
        for key, table in wf.rules.items()
        for p in rule_tables.table_problems(table, wf.fields, set())
        if p.warning
    )


def release_json(release: Release) -> bytes:
    """What the deployment carries besides BPMN: deterministic, so an unchanged release gives the
    same bytes and Operaton's duplicate filter keeps the existing deployment."""
    body = {
        "digest": release.digest(),
        "forms": {k: {"schema": f.schema, "layout": f.layout} for k, f in release.forms.items()},
        "ui": release.ui,
        "routing_vars": release.routing_vars,
        "process_keys": release.process_keys,
    }
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def blocks_used(ui: dict[str, Any]) -> dict[str, None]:
    """Block name → manifest version; versions arrive with block manifests (#30, #92)."""
    names = {
        block["block"]
        for page in ui.get("pages", [])
        for region in page.get("regions", {}).values()
        for block in region
    }
    return dict.fromkeys(sorted(names))


def _compile(
    slug: str,
    draft: dict[str, Any],
    published: Sequence[dict[str, Any]] = (),
    decided: versioning.Decisions | None = None,
) -> tuple[Any, Release]:
    """`published`: every release's fields, which the draft may only add to; `decided`: the
    owner's migration decisions (#66), which a compatible type change waits for (None: don't
    wait, as preview doesn't)."""
    try:
        wf = migrate(draft)
        release = compile(wf, slug)
    except (SchemaVersionError, ValueError, CompileError) as e:  # ValidationError is a ValueError
        raise UnprocessableContent(f"The draft can't be published: {e}") from None
    # every problem at once, as /validate lists them
    errors = (
        drafts.fill_errors(draft, published)
        + versioning.errors(published, draft)
        # preview (decided None) shows a draft whose type change still waits for the owner
        + (versioning.pending(published, draft, decided) if decided is not None else [])
    )
    if errors:
        raise UnprocessableContent(
            "The draft can't be published: fix the problems listed", errors=drafts._errors(errors)
        )
    return wf, release


def release_values(
    wf: Any,
    release: Release,
    published: Sequence[dict[str, Any]],
    version: int,
    decided: versioning.Decisions | None = None,
) -> dict[str, Any]:
    """What a release row holds besides who deployed it and where: publish records it, and
    preview (#42) shows the draft through the very same values."""
    # the document as published, after any schema migration (D14), stamped (S2-25)
    workflow = wf.model_dump(mode="json", by_alias=True, exclude_unset=True)
    versioning.stamp(published, workflow, version, decided)
    return {
        "workflow": workflow,
        "forms": {k: {"schema": f.schema, "layout": f.layout} for k, f in release.forms.items()},
        "ui": release.ui,
        "routing_vars": release.routing_vars,
        "process_keys": release.process_keys,
        "blocks_used": blocks_used(release.ui),
        "sha256": release.digest(),
    }


async def _deploy(operaton: Any, slug: str, files: dict[str, str]) -> dict[str, Any]:
    """Deploy the release; the engine's parse report becomes a 400 that lists its messages."""
    try:
        return await operaton.deploy(f"{slug}-release", files, source=SOURCE)
    except OperatonError as e:
        messages = engine_messages(e.details) if e.details is not None else []
        if not messages:  # no parse report we can read: keep the engine's own error
            raise
        raise BadRequest("The process engine refused the release", engine=messages) from None


def engine_messages(details: dict[str, Any]) -> list[EngineMessage]:
    """Operaton's parse report (engine-rest `ParseExceptionDto`), one entry per error (#213)."""
    return [
        EngineMessage(
            resource=resource,
            message=str(problem.get("message") or ""),
            elements=[str(e) for e in problem.get("elementIds") or []],
        )
        for resource, report in details.items()
        if isinstance(report, dict)
        for problem in report.get("errors") or []
        if isinstance(problem, dict)
    ]


async def _ensure_groups(ctx: ClientContext, release: Release) -> None:
    """Reads before it writes: creating a group twice is refused by Operaton (400 "The group
    already exists"; a true insert race can surface as another error). If our create is refused,
    the group must exist now; a renamed level updates the group's name."""
    for group in release.groups:
        try:
            current = await ctx.operaton.group(group.id)
        except NotFound:
            try:
                await ctx.operaton.create_group(group.id, group.name)
            except OperatonError:
                await ctx.operaton.group(group.id)  # created meanwhile, else the real error
            continue
        if current.get("name") != group.name:
            await ctx.operaton.update_group(group.id, group.name)


async def _refuse_dropped_flows_with_open_cases(ctx: ClientContext, conn: Any, wf: Any) -> None:
    """A flow the live release has and the draft dropped (remove_flow) can't ship while cases
    run on it: they'd have no flow, case page or KPIs. The edit's own check may be days old."""
    live = await releases.active_release(conn)
    if live is None:
        return
    kept = {f.key for f in wf.flows}
    for flow in live.workflow.get("flows", []):
        if flow["key"] in kept:
            continue
        n = await ctx.operaton.count_instances(process_key(ctx.client.slug, flow["key"]))
        if n:
            raise Conflict(
                f"Flow '{flow['key']}' has {n} open cases on the live release;"
                " publish once they close"
            )


def _index_conflict_sql() -> str:
    # a reset vault restarts at v1: the index follows the vault rather than keeping a stale row
    return (
        "insert into platform.releases (client_id, version, deployment_id, published_by,"
        " workflow_sha256) values (:c, :v, :d, :by, :sha)"
        " on conflict (client_id, version) do update set deployment_id = excluded.deployment_id,"
        " published_by = excluded.published_by, workflow_sha256 = excluded.workflow_sha256,"
        " published_at = now() where platform.releases.deployment_id <> excluded.deployment_id"
    )


async def publish(
    ctx: ClientContext, platform: AsyncEngine, published_by: UUID | None
) -> PublishResult:
    slug = ctx.client.slug
    try:
        # One transaction holds the per-client lock from reading the draft to recording the
        # release, so concurrent publishes deploy and number their versions in the same order.
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"zm_publish:{slug}"}
            )
            # locked: the release's last_change_id (0011) is exactly what it carries
            draft = await releases.get_draft(conn, lock=True)
            if draft is None:
                raise Conflict("This client has no draft to publish yet")
            published = await releases.published_fields(conn)
            decided = await decisions.load(conn)
            wf, release = _compile(slug, draft, published, decided)
            await _refuse_dropped_flows_with_open_cases(ctx, conn, wf)
            # the sandbox (#226) tries the release first: a refusal leaves no group or deployment;
            # a sandbox that is down or slow is skipped (fail_open), the engine below still refuses
            messages = await sandbox.check_release(slug, release, fail_open=True)
            if messages:
                raise BadRequest("The process engine refused the release", engine=messages)

            await _ensure_groups(ctx, release)
            files = {**release.bpmn, RELEASE_RESOURCE: release_json(release)}
            deployment = await _deploy(ctx.operaton, slug, files)
            deployment_id = deployment["id"]

            row = await releases.release_by_deployment(conn, deployment_id)
            created = row is None
            if row is None:
                version = await releases.next_version(conn)
                row = await releases.insert_release(
                    conn,
                    {
                        "deployment_id": deployment_id,
                        **release_values(wf, release, published, version, decided),
                        "published_by": published_by,
                    },
                )
                await decisions.clear(conn)  # the new release carries them (#66)
            elif not row.active:  # Operaton's latest is an older release: make it current again
                row = await releases.activate(conn, row.version)
            await conn.execute(
                text("update app.drafts set base_version = :v where id = 1"), {"v": row.version}
            )
            # read on every publish, not only a new release: a retry after the control plane
            # failed still ships them (`ship` only touches approved requests)
            shipping = await cr_review.carried(conn)
            held = set(
                (
                    await conn.execute(
                        text(
                            "select distinct h.role from app.role_holders h"
                            " join app.users u on u.id = h.user_id where u.status = 'active'"
                        )
                    )
                ).scalars()
            )
            warnings = role_warnings(wf, held) + rule_warnings(wf)

        async with platform.begin() as conn:
            await conn.execute(
                text(_index_conflict_sql()),
                {
                    "c": ctx.client.id,
                    "v": row.version,
                    "d": row.deployment_id,
                    "by": row.published_by,
                    "sha": row.sha256,
                },
            )
            await cr_review.ship(conn, ctx.client.id, shipping)
    except (SQLAlchemyError, OSError) as e:
        # Operaton may already hold the deployment; publishing again is safe and completes it.
        raise ServiceUnavailable("Couldn't record the release; publish again to retry") from e
    return PublishResult(row.version, row.deployment_id, created, row.sha256, warnings)


# --- API: POST /owner/clients/{client_id}/publish ---------------------------------------------


class PublishOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    version: int
    deployment_id: str
    created: bool
    """False when nothing changed since the last publish (no new version)."""
    sha256: str
    warnings: list[str] = []
    """Roles a flow uses that nobody holds yet, rule table rows no case reaches; shown after
    Publish, never blocking."""


routes = owner_router()


@routes.post("/clients/{client_id}/publish")
async def publish_client(client_id: UUID, owner: OwnerCtx, request: Request) -> PublishOut:
    """Publish the client's draft as its next release (a person clicks Publish, never the agent)."""
    platform = request.app.state.platform.engine()
    async with platform.connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    ctx = await request.app.state.resolver.context(row)
    result = await publish(ctx, platform, owner.owner_id)
    forget_overview(request)  # the dashboard shows the new release
    return PublishOut(**result.__dict__)

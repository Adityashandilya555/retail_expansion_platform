"""Publish (#23): the client's draft → a release on that client's own Operaton.

1. Compile the draft (`zm_compiler.compile`, #19), refuse a required field the client app can't
   fill (#172, `drafts.fill_errors`) and check it against every published release's fields
   (S2-25, `zm_api.versioning`).
   The build phases' checks (issue 539, `zm_api.checks`) refuse it next, unless a person passed
   what stops it; step 5 keeps their reason on the release.
   Then the sandbox engine tries it (`_engine_check`, #531): when that can't run, a live client's
   Publish is refused unless the owner gave a reason, which step 5 records.
2. Make sure its level groups (`<dept>__L<n>`) exist in the client's Operaton.
3. Deploy every BPMN resource plus `zm-release.json` as one deployment named `<slug>-release`,
   with duplicate filtering and `deploy-changed-only=false`: an unchanged draft gives back the
   existing deployment (no new version); any change, a form label or a setting the engine never
   sees included (it changes `zm-release.json`, which holds the digest of the whole workflow,
   issue 573), redeploys every resource, which the stage call activities bound with
   `calledElementBinding="deployment"` need (DeployCmd.java:207-263, CallableElementUtil:94-96).
4. Record the release as the next active version, unless that deployment is already recorded,
   and on the draft as its `base_version`. A new release's workflow is stamped: `since` on the
   fields it adds, `required_from_version` on those it makes required (unless the owner decided
   they bind running sites too, #66); a type change waits for the owner's decision, and the
   decisions are cleared once a new release carries them.
   Steps 1-4 run in one client-database transaction under a per-client advisory lock, so two
   publishes at once deploy and number their versions in the same order.
   A new release that carries org moves (issue 332, `zm_api.org_moves`) moves the memberships they
   name in the same transaction, records them, plans its open tasks' candidate-group changes and
   clears the draft's moves. A draft whose only change is its moves, or its brief (#352, which
   the compiler ignores), is refused (409): the deployment would be the existing release's, and
   moves go out with the org change they serve, the brief with the draft's next change.
5. Index it in `platform.releases`, just before step 4 commits: should the index fail, nothing
   goes live. Should the client's own commit fail after it, the console lists a version the client
   doesn't have until the next publish writes that row again. Then
   ship the client's approved change requests whose edits a release carries (S2-24b,
   `cr_review.ship`): `shipped`, with the first release that carried them as
   `shipped_in_version`. A retried publish ships what the failed one didn't.
   The release records the owner's "Move running sites" choice (`move_running`, issue 333);
   checked, it opens a release change (issue 434, `release_change`) with what the owner answered
   about the approvals running sites missed (issue 844), which the worker carries out.
6. Mirror the people the moves moved into Operaton and apply the planned task changes; either
   failing is a warning, not a failed publish (the reconciler finishes both), and publishing
   again finishes the task changes too. People still in a department or level the release lacks
   are a warning (`moved.unplaced`).

Operaton failing in steps 2-3 raises before anything is written (502); a database failure after
the deploy is a 503, and publishing again completes it (the deploy is then a duplicate).
"""

import json
import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import (
    checks,
    client_log,
    cr_review,
    decisions,
    drafts,
    missing_approvals,
    org_moves,
    release_change,
    releases,
    sandbox,
    uniques,
    users,
    versioning,
)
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

RELEASE_RESOURCE = "zm-release.json"
SOURCE = "zm-publish"
NIL_OWNER = UUID(int=0)
"""Logs the draft change that clears carried moves when no owner published (the CLI)."""
ONLY_MOVES = (
    "Only the org moves changed, so the release would be v{version} again: moves go out with the"
    " org change they serve"
)
ONLY_BRIEF = (
    "Only the brief changed, so the release would be v{version} again: the brief is kept in the"
    " draft and goes out with your next change"
)
"""#373 review: the compiler ignores the brief, so a brief-only draft gives back the existing
deployment; refused like a moves-only one rather than reported as a release."""

_log = logging.getLogger("zm_api.publish")


class Moved(BaseModel):
    """What the release's org moves did (issue 332)."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    people: int = 0
    """People whose memberships this publish moved."""
    unplaced: int = 0
    """People still in a department or level the release lacks ("Needs a department")."""


@dataclass(frozen=True)
class PublishResult:
    version: int
    deployment_id: str
    created: bool
    """False when the draft was unchanged and the existing release came back."""
    sha256: str
    warnings: tuple[str, ...] = ()
    """What the checks found and didn't stop, rule table rows no case reaches: the publish goes
    ahead."""
    moved: Moved = field(default_factory=Moved)


def rule_warnings(wf: Any) -> tuple[str, ...]:
    """Rows no case reaches (issue 228) and combinations no row covers (issue 498): never
    blocking."""
    return tuple(
        f"Rule table {key}: {p.message}"
        for key, table in wf.rules.items()
        for p in rule_tables.table_problems(table, wf.fields, wf.org)
        if p.warning
    )


def _brief_items(workflow: Any) -> list[Any]:
    """A workflow's brief items (#352); none for one from before schema v6."""
    brief = workflow.get("brief") if isinstance(workflow, dict) else None
    items = brief.get("items") if isinstance(brief, dict) else None
    return items if isinstance(items, list) else []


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
    wait, as preview doesn't). What the draft is missing isn't refused here but by Publish itself
    (`checks.at_publish`): the sandbox tools compile a draft whose pages aren't done yet."""
    if empty := drafts.empty_errors(draft):  # before migrate, whose message is pydantic's
        raise UnprocessableContent(
            "The draft can't be published or run yet: "
            + "; ".join(e.message for e in empty[:5])
            + (f"; and {len(empty) - 5} more" if len(empty) > 5 else ""),
            errors=drafts._errors(empty),
        )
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


async def _refuse_dropped_flows_with_open_cases(
    ctx: ClientContext, live: releases.ReleaseRow | None, wf: Any
) -> None:
    """A flow the live release has and the draft dropped (remove_flow) can't ship while cases
    run on it: they'd have no flow, case page or KPIs. The edit's own check may be days old."""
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
                " close them or move them to another flow in Publish first"
            )


async def _engine_check(
    ctx: ClientContext, release: Release, reason: str | None, waits: bool
) -> str | None:
    """The sandbox's check of the release: BadRequest with its messages when it refuses. When it
    can't run (#531), a client in rehearsal goes on (it tries the flow on its own engine, and
    Release removes its cases); any other `waits` (`checks`' `sandbox_engine`) for the owner's
    `reason` for this one Publish.
    Answers why the check was skipped, for the release log; None when it ran."""
    try:
        messages = await sandbox.check_release(
            ctx.client.slug, release, per_call=sandbox.PUBLISH_TIMEOUT
        )
    except sandbox.Unavailable as e:
        if reason:
            return reason
        if not waits:
            return str(e)
        raise ServiceUnavailable(
            f"{e}. Publish again once it's back, or give a reason to publish without it",
            code=NO_ENGINE_CHECK,
        ) from None
    if messages:
        raise BadRequest("The process engine refused the release", engine=messages)
    return None


def _index_conflict_sql() -> str:
    # a reset vault restarts at v1: the index follows the vault rather than keeping a stale row.
    # `created`: the vault had no such release yet, so a row here is of a publish that failed after
    # writing it, with that attempt's check (#531)
    return (
        "insert into platform.releases (client_id, version, deployment_id, published_by,"
        " workflow_sha256, engine_check_skipped, tried_by, tried_at, urgent_reason)"
        " values (:c, :v, :d, :by, :sha, :skipped, :tried_by, :tried_at, :urgent)"
        " on conflict (client_id, version) do update set deployment_id = excluded.deployment_id,"
        " published_by = excluded.published_by, workflow_sha256 = excluded.workflow_sha256,"
        " engine_check_skipped = excluded.engine_check_skipped, checks_passed = '[]',"
        " tried_by = excluded.tried_by, tried_at = excluded.tried_at,"
        " urgent_reason = excluded.urgent_reason,"
        " published_at = now()"
        " where platform.releases.deployment_id <> excluded.deployment_id or :created"
    )


async def publish(
    ctx: ClientContext,
    platform: AsyncEngine,
    published_by: UUID | None,
    move_running: bool = False,
    without_sandbox: str | None = None,
    pass_reason: str | None = None,
    *,
    changed: Mapping[str, release_change.Choice] | None = None,
    draft_sha256: str | None = None,
    tried: tuple[str | None, datetime | None] = (None, None),
    urgent: str | None = None,
) -> PublishResult:
    """`changed` and `draft_sha256` as in `PublishIn`. `pass_reason`: the command line's, which
    passes every check that stops a local stack's first Publish; a person passes them one by one in
    the console (`zm_api.checks`). `tried`: who tried it on a copy and when, or `urgent`, why
    nobody did (issue 748): in the release's record before the client has the release."""
    from zm_api import junk  # which imports this module

    slug = ctx.client.slug
    try:
        # One transaction holds the per-client lock from reading the draft to recording the
        # release, so concurrent publishes deploy and number their versions in the same order.
        async with ctx.db.begin() as conn:
            await checks.hold(conn, slug)
            ctx = await checks.fresh(ctx, platform)
            # locked: the release's last_change_id (0011) is exactly what it carries
            draft = await releases.get_draft(conn, lock=True)
            if draft is None:
                raise Conflict("This client has no draft to publish yet")
            if draft_sha256 and draft_sha256 != (await drafts.read(conn))[1]:
                raise Conflict(drafts.STALE)
            published = await releases.published_fields(conn)
            decided = await decisions.load(conn)
            wf, release = _compile(slug, draft, published, decided)
            live = await releases.active_release(conn)
            await _refuse_dropped_flows_with_open_cases(ctx, live, wf)
            moves = org_moves.moves_of(draft)
            if moves and live is not None:  # before anything is deployed (issue 332)
                problems = org_moves.problems(
                    moves, live.workflow, draft, await org_moves.held_levels(conn)
                )
                if problems:
                    raise UnprocessableContent(org_moves.REFUSED + "; ".join(problems))
            # #481: cases that already break a new unique rule; a rehearsal's only warn (Release
            # removes them), a live client's wait for the owner
            _, waiting = await uniques.undecided(conn, live.workflow if live else None, draft)
            if waiting and checks.stops_at("unique_clash", checks.Kept(), ctx.client.stage):
                uniques.refuse_undecided(waiting)
            # issue 539: what the build phases' checks stop, unless the owner passed it
            checked, waits = await checks.at_publish(conn, ctx, draft, live, pass_reason)
            # the sandbox (#226) tries the release first: a refusal leaves no group or deployment
            skipped = await _engine_check(ctx, release, without_sandbox, waits)

            await _ensure_groups(ctx, release)
            files = {**release.bpmn, RELEASE_RESOURCE: release_json(release)}
            deployment = await _deploy(ctx.operaton, slug, files)
            deployment_id = deployment["id"]

            row = await releases.release_by_deployment(conn, deployment_id)
            created = row is None
            applied = org_moves.Applied()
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
                # issue 332: the release carries its moves; the people and their tasks follow now
                applied = await org_moves.apply(
                    ctx, conn, row.version, row.workflow, live.workflow if live else None
                )
                await _clear_moves(conn, draft, row.version, published_by)
            elif moves:
                raise Conflict(ONLY_MOVES.format(version=row.version))
            elif _brief_items(draft) != _brief_items(row.workflow):
                raise Conflict(ONLY_BRIEF.format(version=row.version))
            elif not row.active:  # Operaton's latest is an older release: make it current again
                row = await releases.activate(conn, row.version)
            clashing = await uniques.apply(ctx, conn, live.workflow if live else None, row.workflow)
            await conn.execute(
                text("update app.drafts set base_version = :v where id = 1"), {"v": row.version}
            )
            # issue 333: the release's record of the choice, written on every publish
            await conn.execute(
                text("update app.releases set move_running = :m where version = :v"),
                {"m": move_running, "v": row.version},
            )
            if move_running:  # issue 434: a release change, in place of one open
                await release_change.open_on_publish(conn, row.version, changed or {}, published_by)
            # read on every publish, not only a new release: a retry after the control plane
            # failed still ships them (`ship` only touches approved requests)
            shipping = await cr_review.carried(conn)
            await checks.forget_fixed(conn, checked)
            warnings = checks.warnings(checked) + rule_warnings(wf) + clashing
            if skipped is not None:
                checked = [*checked, *await checks.unchecked(conn, ctx, skipped)]
            unplaced = await org_moves.unplaced(conn, row.workflow)
            await junk.lapse(conn)  # of whoever this release, or its moves, let delete no more

            # the release log first: should it fail, nothing goes live, and the retry's own engine
            # check is the one the log keeps (#531). A row whose release then isn't recorded here
            # is repaired by publishing again
            async with platform.begin() as log:
                await log.execute(
                    text(_index_conflict_sql()),
                    {
                        "c": ctx.client.id,
                        "v": row.version,
                        "d": row.deployment_id,
                        "by": row.published_by,
                        "sha": row.sha256,
                        "skipped": skipped,
                        "created": created,
                        "tried_by": tried[0],
                        "tried_at": tried[1],
                        "urgent": urgent,
                    },
                )
                await checks.log(log, ctx.client.id, row.version, "publish", checked)

        async with platform.begin() as conn:
            await cr_review.ship(conn, ctx.client.id, shipping)
            # only now is the release in the client's own database; a retry adds it if this fails
            await client_log.add(
                conn, ctx.client.id, "published", row.published_by, f"v{row.version}",
                at=row.published_at,
            )  # fmt: skip
    except (SQLAlchemyError, OSError) as e:
        # Operaton may already hold the deployment; publishing again is safe and completes it.
        raise ServiceUnavailable("Couldn't record the release; publish again to retry") from e
    if skipped is not None:
        warnings += ("The engine check was skipped: the sandbox engine couldn't run it",)
    warnings += await _follow_moves(ctx, applied)
    if unplaced:
        warnings += (org_moves.unplaced_warning(unplaced, row.version),)
    moved = Moved(people=len(applied.people), unplaced=len(unplaced))
    return PublishResult(row.version, row.deployment_id, created, row.sha256, warnings, moved)


async def _clear_moves(conn: Any, draft: Any, version: int, by: UUID | None) -> None:
    """The next draft starts with no moves: the release just recorded carries them (issue 332).
    Logged as a draft change whose undo restores nothing, so the people never move twice."""
    found = org_moves.clear_patch(draft)
    if found is None:
        return
    patch, undo = found
    after = drafts._apply(draft, patch)
    await drafts._log(
        conn,
        after,
        {
            "author_owner_id": by or NIL_OWNER,
            "tool": "publish",
            "patch": patch,
            "inverse": undo,
            "summary": f"Published v{version}: its org moves are done",
        },
    )


async def _follow_moves(ctx: ClientContext, applied: org_moves.Applied) -> tuple[str, ...]:
    """After the commit: mirror the moved people and apply every planned task change (this
    publish's, and any a failed one left). Neither fails the publish: `unsynced_since` brings the
    reconciler's resync, and the reconciler and publishing again finish the tasks."""
    warnings: list[str] = []
    failed = 0
    for user_id in applied.people:
        try:
            await users.sync_user(ctx, user_id)
        except Exception:  # engine down: the reconciler mirrors them later
            _log.exception(
                "mirroring moved user %s failed", user_id, extra={"client": ctx.client.slug}
            )
            failed += 1
    if failed:
        warnings.append(
            f"{failed} moved people aren't in their new groups yet; this is retried shortly"
        )
    try:
        counts = await org_moves.finish(ctx)
    except (SQLAlchemyError, OSError):
        _log.exception("moving open tasks failed", extra={"client": ctx.client.slug})
        counts = Counter(task_move_failed=1)
    if counts["task_move_failed"]:
        warnings.append(
            "Some open tasks haven't followed their people yet; publish again or wait for the retry"
        )
    return tuple(warnings)


# --- API: POST /owner/clients/{client_id}/publish ---------------------------------------------


NO_ENGINE_CHECK = "no_engine_check"
"""`Problem.code` of a Publish refused because the sandbox can't check it: the console then asks
for a reason."""
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class PublishIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    move_running: bool = False
    """Issue 333: move running sites of older releases to this release once it is live (the
    worker moves those that move cleanly; the rest stay, listed under Running sites). No body
    means false."""
    without_sandbox: Reason | None = None
    """Issue 531: why this one Publish may go on if the sandbox engine can't check the release,
    kept on the release (`ReleaseOut.engine_check_skipped`). Ignored when the check runs. Without
    it a live client's Publish is a 503 with code `no_engine_check`."""
    changed: dict[release_change.Group, release_change.Choice] | None = Field(None, max_length=200)
    """With `move_running`: what to do with the sites that missed an approval this release adds
    (issue 844), by the `key` `GET …/publish/missing-approvals` gave it. One not named: `ask`, or
    `keep` for sites that did the step before they were imported."""
    draft_sha256: str | None = Field(None, max_length=64)
    """The draft those answers were given for: 409 when it has changed since."""
    urgent: Reason | None = None
    """Issue 748: why a live client's change goes out though nobody tried it on a copy, kept on the
    release. Without it that is a 409 with code `try_first`."""


class PublishOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    version: int
    deployment_id: str
    created: bool
    """False when nothing changed since the last publish (no new version)."""
    sha256: str
    warnings: list[str] = []
    """What the checks found and didn't stop, or a person passed (issue 539), rule table rows no
    case reaches, people the org moves left without a department; shown after Publish, never
    blocking."""
    moved: Moved = Moved()
    """What the release's org moves did (issue 332)."""


routes = owner_router()


class PublishAskOut(BaseModel):
    """An approval the draft adds to a step that running sites have already done."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    key: str
    """What `PublishIn.changed` names it by."""
    approval: str
    """e.g. "Agreement check: Legal L3 approval"."""
    step: str
    sites: list[str]
    """The codes of the running sites past the step."""
    imported: bool
    """They did it before they were imported."""
    choice: release_change.Choice
    """What Publish does when it is told nothing."""


class PublishAsksOut(BaseModel):
    draft_sha256: str
    asks: list[PublishAskOut]


@routes.get("/clients/{client_id}/publish/missing-approvals")
async def publish_asks(client_id: UUID, ctx: drafts.OwnedClient) -> PublishAsksOut:
    """What moving the running sites to the draft would ask of whom (issue 844), for the question
    before Publish: `PublishIn.changed` takes the answers."""
    from zm_api import preview  # which imports this module

    async with ctx.db.connect() as conn:
        draft, sha = await drafts.read(conn)
        published = await releases.published_fields(conn)
        active = await releases.active_release(conn)
        version = await releases.next_version(conn)
    new = preview.build(ctx.client.slug, draft, published, active, version)
    found = await missing_approvals.on_publish(ctx, new)
    return PublishAsksOut(
        draft_sha256=sha,
        asks=[
            PublishAskOut(
                key=p.key,
                approval=missing_approvals.title(new.workflow, p.rule),
                step=p.rule.item["name"],
                sites=p.codes,
                imported=p.imported,
                choice="keep" if p.imported else "ask",
            )
            for p in found
        ],
    )


@routes.post("/clients/{client_id}/publish")
async def publish_client(
    client_id: UUID, owner: OwnerCtx, request: Request, body: PublishIn | None = None
) -> PublishOut:
    """Publish the client's draft as its next release (a person clicks Publish, never the agent).
    With `move_running`, running sites follow it (issue 333)."""
    platform = request.app.state.platform.engine()
    async with platform.connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    ctx = await request.app.state.resolver.context(row)
    asked = body or PublishIn()
    from zm_api import trials  # which imports this module

    allowed = await trials.let(request, ctx, asked.draft_sha256, asked.urgent)
    result = await publish(
        ctx,
        platform,
        owner.owner_id,
        asked.move_running,
        asked.without_sandbox,
        changed=asked.changed,
        draft_sha256=allowed.sha,  # what was tried, and nothing that came in since
        tried=(allowed.tried_by, allowed.tried_at),
        urgent=allowed.urgent,
    )
    await trials.after(platform, client_id, allowed, result.version, owner.owner_id)
    forget_overview(request)  # the dashboard shows the new release
    return PublishOut(**result.__dict__)

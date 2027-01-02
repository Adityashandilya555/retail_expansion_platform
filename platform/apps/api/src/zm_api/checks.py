"""What the build phases' checks stop for one client (issue 539).

A check is a row of `zm_schema.coverage.RULES`; each problem it finds is a `Gap`, from the document
(`coverage`), its validation, the sandbox engine, or one of `SOURCES`, which read the client's
database. A new check is a row there and a gap from one of these: nothing else changes.

`decide` is the one place that says what a gap stops, so `next_steps`, Publish and Release can't
disagree. In rehearsal Publish stops only for what would keep the client from trying its flow
(`Rule.stop` `publish`); the rest stops Release to client, and once live, Publish. What only going
live needs (`Rule.release_only`, found by `zm_api.ready`) stops Release and never a Publish.

A person in the owner console may set a check to stop or warn, or pass a stopped one with a reason.
Both are kept in the client's database, never in the draft, which agents edit; and only `/owner`
routes write them, which an assistant's token can't reach. Turning a check down needs a reason too,
and each release that goes out with a problem it would have stopped keeps it. A pass names each
problem it saw (`Gap.id`), so a new or different one stops again. It shows until a Publish no longer
finds the problem, and stays on each release it let through (`platform.releases.checks_passed`).

The engine check's own reason (issue 531) goes with each Publish (`PublishIn.without_sandbox`): the
engine being out says nothing about the next time.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Path, Query, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import connections, drafts, handovers, ready, releases, sandbox
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict, FieldError, NotFound, UnprocessableContent
from zm_schema import PHASES, Gap, SchemaVersionError, WorkflowV1, connectors, coverage
from zm_schema.coverage import RULES
from zm_schema.semantics import roles_used
from zm_schema.versioning import upgrade
from zm_schema.ways import names_of

Step = Literal["publish", "release"]
Mode = Literal["stop", "warn"]
STOPPED = "checks"
"""`Problem.code` of a Publish or a Release its checks stopped."""
ENGINE = "sandbox_engine"
SHOWN = 3
NAMED = 5
"""How many problems of one check a line spells out, and how many it names by a short name."""


@dataclass(frozen=True)
class Pass:
    reason: str
    by: UUID | None
    by_name: str
    at: datetime


@dataclass(frozen=True)
class Kept:
    """What the client's owner decided."""

    modes: Mapping[str, str] = field(default_factory=dict)
    passes: Mapping[str, Pass] = field(default_factory=dict)
    """By problem (`Gap.id`)."""
    relaxed: Mapping[str, Pass] = field(default_factory=dict)
    """By check: who made one that stops by default only warn, and why."""


@dataclass(frozen=True)
class Check:
    """One problem, decided."""

    gap: Gap
    stops: Step | None
    """The first step it stops, whether or not it is passed; None: it only warns."""
    passed: Pass | None = None
    relaxed: tuple[Step, Pass] | None = None
    """The step it would have stopped, had the check not been set to warn."""

    def let(self, step: Step) -> Pass | None:
        """Whose word let `step` go on with this problem, for the release's log."""
        if self.relaxed is not None:
            at, by = self.relaxed
            return by if at in ("publish", step) else None
        return self.passed if self.stops in ("publish", step) else None

    def stop(self, step: Step) -> bool:
        """What stops Publish stops Release too."""
        return self.passed is None and self.stops in ("publish", step)

    @property
    def phase(self) -> int:
        return self.gap.phase

    @property
    def severity(self) -> str:
        """As the agent reads it: an `error` stops Publish now."""
        return "error" if self.stop("publish") else "warning"

    def as_dict(self) -> dict[str, Any]:
        out = self.gap.as_dict() | {
            "severity": self.severity,
            "stops": self.stops if self.passed is None else None,
        }
        return out | ({"passed": self.passed.reason} if self.passed else {})


# --- the decision --------------------------------------------------------------------------------


def default_mode(rule: str) -> Mode:
    return "stop" if RULES[rule].stop else "warn"


def mode_of(rule: str, kept: Kept) -> Mode:
    if not RULES[rule].passable or RULES[rule].firm:
        return "stop"
    return "warn" if kept.modes.get(rule, default_mode(rule)) == "warn" else "stop"


def stops_at(rule: str, kept: Kept, stage: str) -> Step | None:
    """The first step the check stops on this client."""
    if mode_of(rule, kept) == "warn":
        return None
    if RULES[rule].release_only:
        return "release"
    at = RULES[rule].stop or "publish"  # one the owner made stop
    if stage != "rehearsal":  # live, or on its way there
        return "publish"
    return None if at == "live" else at


def decide(gaps: Sequence[Gap], kept: Kept, stage: str) -> list[Check]:
    """Each gap with what it stops, those stopping Publish first."""
    found = []
    for gap in gaps:
        passed = kept.passes.get(gap.id) if RULES[gap.rule].passable else None
        stops, relaxed = stops_at(gap.rule, kept, stage), None
        at, by = stops_at(gap.rule, Kept(), stage), kept.relaxed.get(gap.rule)
        if gap.advice:
            stops = at = None
        if stops is None and at and by:
            relaxed = (at, by)
        found.append(Check(gap, stops, passed, relaxed))
    return sorted(found, key=lambda c: (not c.stop("publish"), not c.stop("release")))


def by_rule(checks: Sequence[Check]) -> dict[str, list[Check]]:
    out: dict[str, list[Check]] = {}
    for check in checks:
        out.setdefault(check.gap.rule, []).append(check)
    return out


def summary(checks: Sequence[Check]) -> str:
    """One check's problems in a line: "38 paths not proved: a, b, c and 35 more"."""
    gaps = [c.gap for c in checks]
    if len(gaps) == 1:
        return gaps[0].message
    if all(g.name for g in gaps):
        title = RULES[gaps[0].rule].title
        rest = f" and {len(gaps) - NAMED} more" if len(gaps) > NAMED else ""
        names = ", ".join(g.name for g in gaps[:NAMED])
        return f"{len(gaps)} {title[0].lower()}{title[1:]}: {names}{rest}"
    rest = f"; and {len(gaps) - SHOWN} more" if len(gaps) > SHOWN else ""
    return "; ".join(g.message for g in gaps[:SHOWN]) + rest


def refuse(checks: Sequence[Check], step: Step) -> None:
    """422 naming each check that stops `step`."""
    stopping = by_rule([c for c in checks if c.stop(step)])
    if not stopping:
        return
    what = "This can't be published yet" if step == "publish" else "This can't be released yet"
    raise UnprocessableContent(
        f"{what}: fix what stops it, or pass it with a reason in the console",
        errors=[
            FieldError(path=f"checks.{rule}", message=summary(found))
            for rule, found in stopping.items()
        ],
        code=STOPPED,
    )


def warnings(checks: Sequence[Check]) -> tuple[str, ...]:
    """What a Publish that went on says: each check that would stop by default and doesn't stop
    now, or was passed; and roles to assign. Plain advice stays in the draft's own checks."""
    out = []
    for rule, found in by_rule(checks).items():
        if passed := [c for c in found if c.passed]:
            out.append(f"Passed by {passed[0].passed.by_name}: {summary(passed)}")  # type: ignore[union-attr]
        left = [c for c in found if not c.passed]
        if left and (RULES[rule].stop or rule == "new_role"):
            out.append(summary(left))
    return tuple(out)


# --- what the client's database says -------------------------------------------------------------


@dataclass(frozen=True)
class Subject:
    """What is checked: the draft, or the release about to go to the client."""

    ctx: ClientContext
    wf: WorkflowV1
    doc: dict[str, Any]
    live: Mapping[str, Any] | None
    """The live release's workflow."""


Source = Callable[[AsyncConnection, Subject], Awaitable[list[Gap]]]


def _escalations(doc: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """(where, to) of every escalation a deadline or a person can make."""
    out: list[tuple[str, Any]] = []

    def walk(node: Any, step: str) -> None:
        if isinstance(node, Mapping):
            step = str(node.get("id")) if "performer" in node else step
            for late in node.get("escalate") or []:
                for to in (late.get("to"), late.get("top_level_to")):
                    if to is not None:
                        out.append((f"the deadline of task {step}", to))
            for to in node.get("escalate_to") or []:
                out.append((f"escalations by hand in {node.get('key')}", to))
            for value in node.values():
                walk(value, step)
        elif isinstance(node, list):
            for value in node:
                walk(value, step)

    walk([doc.get("flows"), list((doc.get("subflows") or {}).values())], "")
    return out


async def _roles(conn: AsyncConnection, at: Subject) -> list[Gap]:
    """`role_holder`: a role a flow uses that no active person holds (a test person counts in a
    rehearsal). On a live client a role its release doesn't have yet can't be given to anybody
    before Publish, so it only warns there (`new_role`)."""
    names = {r.key: r.name for r in at.wf.org.roles}
    if not names:
        return []
    rows = await conn.execute(
        text(
            "select distinct h.role from app.role_holders h"
            " join app.users u on u.id = h.user_id where u.status = 'active'"
        )
    )
    held = set(rows.scalars())
    uses = roles_used(at.wf)
    for where, to in _escalations(at.doc):
        if isinstance(to, Mapping) and to.get("role"):
            uses.setdefault(to["role"], []).append(where)
    given = {r["key"] for r in ((at.live or {}).get("org") or {}).get("roles") or []}
    out = []
    for key, where in uses.items():
        if key in held or key not in names:
            continue
        # issue 508: only person fields use it
        only_picks = all(w.startswith("field ") for w in where)
        what = "nobody can be picked by it" if only_picks else "its steps reach no one"
        rule = "new_role" if at.ctx.client.stage != "rehearsal" and key not in given else None
        out.append(
            Gap(
                rule or "role_holder",
                "warning",
                "org.roles",
                f'Nobody holds the role "{names[key]}" ({key}), used by'
                f" {', '.join(dict.fromkeys(where))}; {what} until it is assigned on People",
                "",
            )
        )
    return out


async def _managers(conn: AsyncConnection, at: Subject) -> list[Gap]:
    """`deadline_nobody`: a deadline escalates to the holder's manager and nobody has an
    active one."""
    where = [w for w, to in _escalations(at.doc) if to == "holders_manager"]
    if not where:
        return []
    found = await conn.execute(
        text(  # as `reminders` looks for them: a manager who was deactivated is told nothing
            "select 1 from app.users u join app.users m on m.id = u.reports_to"
            " and m.status = 'active' where u.status = 'active' limit 1"
        )
    )
    if found.first() is not None:
        return []
    said = ", ".join(dict.fromkeys(where))
    message = f"Nobody has a manager on People, so {said} escalates to nobody"
    return [Gap("deadline_nobody", "warning", "flows", message, "")]


async def _connections(conn: AsyncConnection, at: Subject) -> list[Gap]:
    """`connection_unset`: a step sends to a connection nobody set up (or that no longer opens).
    `connection_test`: the owner's last test of it (issue 533) failed, or there is none since it was
    set; nothing is called here. A rehearsal's connectors are answered in the other system's place,
    so it still publishes."""
    named = connectors.connections(at.doc)
    found = await connections.set_up(conn) if named else {}
    out = []
    for key, steps in sorted(named.items()):
        it = found.get(key)
        if it is not None and it.test is not None and it.test.ok:
            continue
        if it is None:
            rule, what, then = "connection_unset", "isn't set up", "set it"
        else:
            why = f"failed its test ({it.test.said})" if it.test else "hasn't been tested"
            rule, what, then = "connection_test", why, "test it"
        message = (
            f"Connection '{key}' {what}, used by {', '.join(steps)}: {then} under Connections in"
            " the console"
        )
        # set again, it is another problem: a pass of the old one doesn't cover it
        about = it.at.isoformat() if it else ""
        out.append(Gap(rule, "warning", f"connections.{key}", message, "", about=about))
    return out


async def _alone(conn: AsyncConnection, at: Subject) -> list[Gap]:
    """`approver_alone` (issue 503)."""
    people = await ready.real_people(conn)
    return ready.alone(at.doc, people, rehearsal=at.ctx.client.stage == "rehearsal")


SOURCES: tuple[Source, ...] = (_roles, _managers, _connections, _alone)
"""Each reads the client's database on the connection it is given, never a second one: Publish
holds its lock on it."""


async def load(conn: AsyncConnection) -> Kept:
    modes = (
        await conn.execute(
            text("select rule, mode, reason, set_by, set_name, set_at from app.check_settings")
        )
    ).all()
    passes = await conn.execute(
        text("select problem, reason, passed_by, passed_name, passed_at from app.check_passes")
    )
    return Kept(
        {r.rule: r.mode for r in modes},
        {r.problem: Pass(r.reason, r.passed_by, r.passed_name, r.passed_at) for r in passes},
        {
            r.rule: Pass(
                f"Set to warn: {r.reason or 'no reason was kept'}",
                r.set_by,
                r.set_name or "An owner",
                r.set_at,
            )
            for r in modes
            if r.mode == "warn"
        },
    )


# --- looking -------------------------------------------------------------------------------------


def _read(doc: Any) -> tuple[Any, WorkflowV1 | None]:
    """The document as every check reads it, so a draft and its release name a problem alike, and
    its model; None when it isn't valid."""
    try:
        doc = upgrade(dict(doc))
        wf = WorkflowV1.model_validate(doc, context={"draft": True})
    except (SchemaVersionError, ValueError, TypeError):
        return doc, None
    return wf.model_dump(mode="json", by_alias=True, exclude_unset=True), wf


async def _look(
    conn: AsyncConnection,
    ctx: ClientContext,
    doc: Any,
    proved: Collection[str],
    live: Mapping[str, Any] | None,
    kept: Kept,
    broken: Sequence[Mapping[str, str]],
) -> list[Gap]:
    doc, wf = _read(doc)
    if kept.modes.get("condition_matrix") == "stop" and isinstance(doc, dict):
        doc = {k: v for k, v in doc.items() if k != "checks"}  # the draft can't turn it down
    found = [*coverage(doc, proved), *_broken(doc, broken)]
    if wf is not None:
        for source in SOURCES:
            found += await source(conn, Subject(ctx, wf, doc, live))
    return found


def _broken(doc: Any, runs: Sequence[Mapping[str, str]]) -> list[Gap]:
    """`path_broken` (issue 697): where a run failed on the draft itself."""
    names = {k: v["name"] for k, v in names_of(doc).items()} if runs else {}
    out = []
    for run in runs:
        step = run["step"]
        if not step:
            where = "The process engine refuses this draft"
        elif step.startswith("start:"):
            where = f"A case of '{step.removeprefix('start:')}' fails as it starts"
        else:
            where = f"A case fails after '{names.get(step, step)}'"
        out.append(
            Gap(
                "path_broken",
                "warning",
                f"steps.{step}" if step else "flows",
                f"{where}: {run['why']}. Mend it and run that path again",
                "simulate_case",
                about=run["at"],
            )
        )
    return out


def _invalid(found: drafts.Findings) -> list[Gap]:
    """The draft's own errors, which Publish refuses as they are: nobody can pass one."""
    out = []
    for e in found.problems:
        page = e.path.startswith("apps.pages")
        rule, tool = ("page_name", "set_page") if page else ("invalid", "validate_draft")
        out.append(Gap(rule, "error", e.path, f"{e.path}: {e.message}", tool))
    for e in found.waiting:
        rule = "unique_clash" if e.path.startswith("unique.") else "owner_decision"
        out.append(Gap(rule, "error", e.path, e.message, ""))
    return out


async def of_draft(ctx: ClientContext, doc: Any, sha: str) -> list[Check]:
    """The draft `doc` (hashed `sha`), as Publish will take it: what `next_steps` and the console
    show. A client admin's private copy (`ctx.working`) is never published, so only what the
    document itself says counts, without the brief it doesn't show."""
    if ctx.working is not None:
        gaps = [g for g in coverage(_read(doc)[0]) if not g.rule.startswith("brief_")]
        return decide(gaps, Kept(), "live")
    stage = ctx.client.stage
    found = _invalid(await drafts.findings(ctx))
    if why := await sandbox.unavailable():
        found.append(Gap(ENGINE, "warning", "", why, "check_publish"))
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        proved = await drafts.proved(conn, doc, sha)
        kept = await load(conn)
        broken = await drafts.broken(conn, doc)
        found += await _look(conn, ctx, doc, proved, live.workflow if live else None, kept, broken)
        found += await _going_live(conn, ctx, live, doc, strict=False)
    if live and stage == "rehearsal":
        found += await ready.nobody(ctx, strict=False)
    return decide(found, kept, stage)


async def _going_live(
    conn: AsyncConnection,
    ctx: ClientContext,
    live: releases.ReleaseRow | None,
    draft: Any,
    *,
    strict: bool,
) -> list[Gap]:
    """What Release to client asks besides, of a client still in rehearsal (`zm_api.ready`)."""
    if ctx.client.stage != "rehearsal":
        return []
    doc = _read(live.workflow)[0] if live else {}
    return await ready.gaps(conn, ctx, live, doc, draft, strict=strict)


async def _of_release(
    conn: AsyncConnection, ctx: ClientContext
) -> tuple[releases.ReleaseRow | None, list[Gap], Kept]:
    """The published release, as Release to client will take it, but for `ready.nobody`. The brief
    is the draft's: it is never compiled, so a release may hold an older one."""
    live = await releases.active_release(conn)
    kept = await load(conn)
    draft = await releases.get_draft(conn)
    going = await _going_live(conn, ctx, live, draft, strict=True)
    if live is None:
        return None, going, kept
    brief = draft.get("brief") if isinstance(draft, dict) else None
    doc = {**live.workflow, "brief": brief or {}}
    proved = await drafts.proved_release(conn, live.workflow, live.sha256)
    broken = await drafts.broken(conn, live.workflow, release_sha256=live.sha256)
    gaps = await _look(conn, ctx, doc, proved, live.workflow, kept, broken)
    return live, gaps + going, kept


# --- Publish and Release -------------------------------------------------------------------------


async def fresh(ctx: ClientContext, platform: AsyncEngine) -> ClientContext:
    """`ctx` with the client's stage as it is now. Publish asks once it holds its lock: a Release
    that finished while it waited has made the client's Publish stricter."""
    async with platform.connect() as conn:
        stage = (
            await conn.execute(
                text("select stage from platform.clients where id = :id"), {"id": ctx.client.id}
            )
        ).scalar_one_or_none()
    return ctx if stage is None else replace(ctx, client=replace(ctx.client, stage=stage))


async def at_publish(
    conn: AsyncConnection,
    ctx: ClientContext,
    draft: dict[str, Any],
    live: releases.ReleaseRow | None,
    reason: str | None = None,
) -> tuple[list[Check], bool]:
    """In Publish's transaction: its checks, refused (422) when one stops it; and whether Publish
    waits for the engine check. `reason` (the command line's) passes whatever stops it."""
    kept = await load(conn)
    proved = await drafts.proved(conn, draft)
    broken = await drafts.broken(conn, draft)
    gaps = await _look(conn, ctx, draft, proved, live.workflow if live else None, kept, broken)
    found = decide(gaps, kept, ctx.client.stage)
    if reason:
        by = Pass(reason, None, "the command line", datetime.now(UTC))
        await _keep(conn, [c.gap for c in found if c.stop("publish")], by)
        found = decide(gaps, await load(conn), ctx.client.stage)
    refuse(found, "publish")
    return found, stops_at(ENGINE, kept, ctx.client.stage) == "publish"


async def unchecked(conn: AsyncConnection, ctx: ClientContext, why: str) -> list[Check]:
    """The engine check Publish went on without, for the release's log: who set it to only warn,
    if someone did."""
    gap = Gap(ENGINE, "warning", "", why, "check_publish")
    return decide([gap], await load(conn), ctx.client.stage)


async def forget_fixed(conn: AsyncConnection, found: Sequence[Check]) -> None:
    """Drop the passes of problems this Publish no longer finds: back again, they stop again. It
    doesn't look for what only Release asks, so those stay."""
    await conn.execute(
        text(
            "delete from app.check_passes"
            " where not problem = any(:found) and not rule = any(:release)"
        ),
        {
            "found": [c.gap.id for c in found],
            "release": [key for key, rule in RULES.items() if rule.release_only],
        },
    )


async def log(
    conn: AsyncConnection, client_id: UUID, version: int, step: Step, found: Sequence[Check]
) -> None:
    """Keep on the release (control plane) each check a person passed, or set to only warn, that
    would have stopped `step`, once."""
    entries = []
    for rule, checks in by_rule(found).items():
        by: dict[Pass, list[Check]] = {}
        for c in checks:
            if said := c.let(step):
                by.setdefault(said, []).append(c)
        for passed, let in by.items():
            entries.append(
                {
                    "step": step,
                    "rule": rule,
                    "title": RULES[rule].title,
                    "summary": summary(let),
                    "problems": len(let),
                    "reason": passed.reason,
                    "by": str(passed.by) if passed.by else None,
                    "by_name": passed.by_name,
                    "passed_at": passed.at.isoformat(),
                }
            )
    if not entries:
        return
    where = {"c": client_id, "v": version}
    kept = (
        await conn.execute(
            text(
                "select checks_passed from platform.releases"
                " where client_id = :c and version = :v for update"
            ),
            where,
        )
    ).scalar_one_or_none()
    if kept is None:
        return
    new = [e for e in entries if e not in kept]
    if new:
        await conn.execute(
            text(
                "update platform.releases set checks_passed = cast(:p as jsonb)"
                " where client_id = :c and version = :v"
            ),
            {**where, "p": json.dumps([*kept, *new])},
        )


@dataclass(frozen=True)
class Gate:
    """A Release its checks let go on."""

    version: int | None
    checks: list[Check]


@asynccontextmanager
async def release_gate(ctx: ClientContext) -> AsyncIterator[Gate]:
    """Checks the published release, 422 when one stops it, and holds Publish off until the caller
    has set the client's stage: another release can't slip in between unchecked. It asks the engine
    while it holds, so a slow one makes a Publish wait, as another Publish does. Its caller knows
    the client is in rehearsal; a `ctx` a moment old must not skip what only going live asks."""
    ctx = replace(ctx, client=replace(ctx.client, stage="rehearsal"))
    async with ctx.db.begin() as conn:
        await hold(conn, ctx.client.slug)
        live, gaps, kept = await _of_release(conn, ctx)
        if live:
            gaps += await ready.nobody(handovers.reading(ctx, conn), strict=True)
        found = decide(gaps, kept, ctx.client.stage)
        refuse(found, "release")
        yield Gate(live.version if live else None, found)


async def hold(conn: AsyncConnection, slug: str) -> None:
    """The client's publish lock, until the transaction ends."""
    await conn.execute(
        text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"zm_publish:{slug}"}
    )


async def _keep(conn: AsyncConnection, gaps: Sequence[Gap], by: Pass) -> None:
    rows = [
        {"p": g.id, "r": g.rule, "why": by.reason, "by": by.by, "name": by.by_name}
        for g in {g.id: g for g in gaps}.values()
    ]
    if rows:
        await conn.execute(
            text(
                "insert into app.check_passes (problem, rule, reason, passed_by, passed_name)"
                " values (:p, :r, :why, :by, :name) on conflict (problem) do update set"
                " reason = excluded.reason, passed_by = excluded.passed_by,"
                " passed_name = excluded.passed_name, passed_at = now()"
            ),
            rows,
        )


# --- API: /owner/clients/{client_id}/checks ------------------------------------------------------


class PassedOut(BaseModel):
    summary: str
    reason: str
    by_name: str
    at: datetime


class CheckOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    rule: str
    title: str
    phase: int
    phase_name: str
    stops: bool
    """It stops this step until it is fixed or passed."""
    passable: bool
    """The owner may pass it here with a reason."""
    problems: list[str]
    """What isn't passed, in words."""
    seen: str
    """Names exactly these problems: what a pass is for."""
    passed: list[PassedOut]
    """What was let through, shown until it is fixed."""


class SettingOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    rule: str
    title: str
    phase: int
    phase_name: str
    mode: Mode
    default: Mode
    reason: str | None = None
    """Why it only warns although it stops by default, and who said so."""


class ChecksOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    checks: list[CheckOut]
    """Each check that found something, those stopping this step first."""
    settings: list[SettingOut]
    """Every check that can be set, in the build phases' order."""
    notes: list[str] = []
    """What an owner set here that no longer holds, e.g. a check that always stops now."""


def _seen(checks: Sequence[Check]) -> str:
    return hashlib.sha256("".join(sorted(c.gap.id for c in checks)).encode()).hexdigest()


def _out(rule: str, found: Sequence[Check], step: Step) -> CheckOut:
    left = [c for c in found if not c.passed]
    by: dict[Pass, list[Check]] = {}
    for c in found:
        if c.passed:
            by.setdefault(c.passed, []).append(c)
    stops = any(c.stop(step) for c in left)
    phase = RULES[rule].phase
    return CheckOut(
        rule=rule,
        title=RULES[rule].title,
        phase=phase,
        phase_name=PHASES[phase - 1],
        stops=stops,
        passable=stops and RULES[rule].passable and rule != ENGINE,
        problems=[c.gap.message for c in left],
        seen=_seen(left),
        passed=[
            PassedOut(summary=summary(let), reason=p.reason, by_name=p.by_name, at=p.at)
            for p, let in by.items()
        ],
    )


async def _found(ctx: ClientContext, step: Step) -> list[Check]:
    if step == "publish":
        async with ctx.db.connect() as conn:
            doc, sha = await drafts.read(conn)
        return await of_draft(ctx, doc, sha)
    async with ctx.db.connect() as conn:
        live, gaps, kept = await _of_release(conn, ctx)
    if live and ctx.client.stage == "rehearsal":
        gaps += await ready.nobody(ctx, strict=True)
    return decide(gaps, kept, ctx.client.stage)


async def listed(ctx: ClientContext, step: Step) -> ChecksOut:
    found = [_out(rule, checks, step) for rule, checks in by_rule(await _found(ctx, step)).items()]
    async with ctx.db.connect() as conn:
        kept = await load(conn)
    return ChecksOut(
        checks=sorted(found, key=lambda c: (not c.stops, c.phase)),
        settings=[
            SettingOut(
                rule=key,
                title=rule.title,
                phase=rule.phase,
                phase_name=PHASES[rule.phase - 1],
                mode=mode_of(key, kept),
                default=default_mode(key),
                reason=f"{said.by_name}: {said.reason}"
                if (said := kept.relaxed.get(key))
                else None,
            )
            for key, rule in sorted(RULES.items(), key=lambda x: x[1].phase)
            if rule.passable and not rule.firm
        ],
        notes=[
            f'"{RULES[key].title}" was set to only warn. It stops again: each release\'s own'
            " problems are fixed, or passed with a reason"
            for key, mode in kept.modes.items()
            if mode == "warn" and key in RULES and RULES[key].firm
        ],
    )


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
RuleKey = Annotated[str, Path(max_length=60)]


class PassIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    step: Step = "publish"
    seen: str
    """`CheckOut.seen` as the owner saw it; 409 when the problems have changed since."""
    reason: Reason
    """Why it may go on, kept with each release it lets through."""


class SettingIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    mode: Mode
    reason: Reason | None = None
    """Needed to make a check that stops by default only warn; kept with each release that goes out
    with a problem it would have stopped."""


routes = owner_router()
PATH = "/clients/{client_id}/checks"


@routes.get(PATH)
async def get_checks(
    client_id: UUID, ctx: OwnedClient, step: Annotated[Step, Query()] = "publish"
) -> ChecksOut:
    """What the build phases' checks find, and what stops `step`: `publish` reads the draft,
    `release` (to the client) the published release."""
    return await listed(ctx, step)


async def _owner_name(request: Request, owner: UUID) -> str:
    async with request.app.state.platform.engine().connect() as conn:
        name = await conn.execute(
            text("select name from platform.owners where id = :id"), {"id": owner}
        )
        return name.scalar_one_or_none() or "An owner"


@routes.put(PATH + "/{rule}/pass")
async def pass_check(
    client_id: UUID,
    rule: RuleKey,
    body: PassIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
    request: Request,
) -> ChecksOut:
    """Let the step go on with these problems, for a reason. A new or different one stops it
    again."""
    if rule == ENGINE:
        raise UnprocessableContent("Give the reason with the Publish it is for")
    if rule not in RULES or not RULES[rule].passable:
        raise UnprocessableContent("This can't be passed: it has to be fixed")
    left = [c for c in await _found(ctx, body.step) if c.gap.rule == rule and not c.passed]
    if not any(c.stop(body.step) for c in left):
        raise Conflict("Nothing here stops it now; look at it again")
    if _seen(left) != body.seen:
        raise Conflict("These problems have changed; look at them again")
    by = Pass(
        body.reason, owner.owner_id, await _owner_name(request, owner.owner_id), datetime.now(UTC)
    )
    async with ctx.db.begin() as conn:
        await _keep(conn, [c.gap for c in left], by)
    return await listed(ctx, body.step)


@routes.put(PATH + "/{rule}/setting", status_code=204)
async def set_check(
    client_id: UUID,
    rule: RuleKey,
    body: SettingIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
    request: Request,
) -> None:
    """Whether the check stops this client or only warns; turning one down needs a reason."""
    if rule not in RULES:
        raise NotFound("No such check")
    if not RULES[rule].passable:
        raise UnprocessableContent("This check always stops")
    if RULES[rule].firm and body.mode == "warn":
        raise UnprocessableContent("This can't only warn: pass each release's problems instead")
    down = body.mode == "warn" and default_mode(rule) == "stop"
    if down and body.reason is None:
        raise UnprocessableContent("Say why this check may only warn")
    name = await _owner_name(request, owner.owner_id)
    async with ctx.db.begin() as conn:
        if body.mode == default_mode(rule):  # follow the default, should it change
            await conn.execute(text("delete from app.check_settings where rule = :r"), {"r": rule})
            return
        await conn.execute(
            text(
                "insert into app.check_settings (rule, mode, set_by, set_name, reason)"
                " values (:r, :m, :by, :name, :why) on conflict (rule) do update set"
                " mode = excluded.mode, set_by = excluded.set_by, set_name = excluded.set_name,"
                " reason = excluded.reason, set_at = now()"
            ),
            {
                "r": rule,
                "m": body.mode,
                "by": owner.owner_id,
                "name": name,
                "why": body.reason if down else None,
            },
        )

"""Release changes (issue 434): move the running sites of older releases with one decision.

A **release change** (`app.release_changes`, client migration 0047) records what one click
decided: which sites (`codes`, None: all), and per changed rule (issue 366's rechecks, grouped by
rule) what happens to the sites whose past decisions the new release would make differently:
`leave` them on their release (the default, D10), `keep` what was decided and move, or `reopen`:
move, then redo the stage (#367; the owner's only). An owner may also choose per site (`sites`).
An approval the sites missed (issue 844) has a fourth, its default: `ask`: they move, and that
approval alone is asked for (`missing_approvals`).

The owner (console, Running sites), the client admin (client app, Needs attention) and a publish
with "Move running sites" open one; there is one open at a time, which both see and edit. The
worker carries it out (`carry_out`), pass after pass: it sorts each site (`sort`) from a fresh
`migration.impact` and moves the oldest release's movers in one batch (`migration.start`, still
all or nothing). A site that can't move yet but will by itself (`later`: it is at a step the new
release doesn't have, its other lane runs, ...) is looked at again 10 minutes after a pass that
moved nothing; once none is left the change is `done`. A publish of another release supersedes it.
"""

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, migration, missing_approvals, releases, tasks
from zm_api.context import ClientContext, ClientCtx, OwnerCtx, client_context, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_api.migration import Blocked, MoveOut, Running
from zm_api.people import client_admin
from zm_api.recheck import Recheck
from zm_schema.blocks import tasks_in

Choice = Literal["leave", "ask", "keep", "reopen"]
Outcome = Literal[
    "moves",
    "moves_asking",
    "moves_keeping",
    "moves_reopening",
    "stays",
    "later",
    "fix",
    "finishes",
]
As = Literal["owner", "admin"]
OUTCOMES: tuple[Outcome, ...] = (
    "moves",
    "moves_asking",
    "moves_keeping",
    "moves_reopening",
    "stays",
    "later",
    "fix",
    "finishes",
)
STRICTEST: tuple[Choice, ...] = ("leave", "reopen", "ask", "keep")
"""A site in several rule groups follows the strictest of their choices; one that moves is still
asked only for the approvals whose own group says `ask`."""
BACKOFF = "10 minutes"
"""How long a pass that moved nothing waits before it sorts the `later` sites again."""
ADMIN_ONLY = "Redoing a stage and per-site choices are the Z-Matrix team's"
OPEN = "A release change is open: change it or stop it"
NOTHING = "Nothing on an older release"


def group_key(x: Recheck) -> str:
    """Sites that did the step before they were imported are a question of their own (844)."""
    return f"{x.kind}:{x.stage}:{x.rule}" + (":imported" if x.imported else "")


def default_choice(x: Recheck, can_ask: bool) -> Choice:
    """What happens to a changed rule's sites until someone chooses (issue 844). `can_ask`: the
    target release has the waiting points an asked approval needs."""
    if not x.missing or not can_ask:
        return "leave"
    return "keep" if x.imported else "ask"


# --- sorting a site -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Sorted:
    outcome: Outcome
    reason: str
    """Why, for the person: e.g. "moves once it is past Fire NOC upload"."""
    choice: Choice | None = None
    """For a site with changed decisions: the choice it follows."""
    groups: tuple[str, ...] = ()
    """The rule groups it is in."""
    asks: tuple[str, ...] = ()
    """The approval steps it is asked for once it moved (issue 844)."""


def sort(
    r: Running, version: int, changed: Mapping[str, Choice], sites: Mapping[str, Choice]
) -> Sorted:
    """What a release change does with `r` (running on `version`): its problems first, then its
    changed decisions; the owner's per-site choice beats its groups, and of its groups the
    strictest choice applies (`STRICTEST`; a group with no choice: `default_choice`)."""
    groups = tuple(dict.fromkeys(group_key(x) for x in r.rechecks))
    if (blocked := r.blocked) is not None:
        reasons = [why for kind, why in r.blocks if kind == blocked] or r.problems
        return Sorted(blocked, "; ".join(reasons), None, groups)
    if not r.rechecks:
        return Sorted("moves", "moves as it is", None, groups)

    def of(x: Recheck) -> Choice:
        own = sites.get(r.code) or changed.get(group_key(x))
        if own == "ask" and x.missing and not r.can_ask:
            return "leave"
        # a site told to ask is asked for its approvals, and keeps what else was decided
        return "keep" if own == "ask" and not x.missing else own or default_choice(x, r.can_ask)

    picked = {of(x) for x in r.rechecks}
    choice = next(c for c in STRICTEST if c in picked)
    if choice == "leave":
        why = "; ".join(dict.fromkeys(x.why or "changed rule" for x in r.rechecks))
        return Sorted("stays", f"{why}: left on v{version}", choice, groups)
    if choice == "reopen" and r.keep_only:
        why = r.reopen_why or "its rule now skips it"
        return Sorted("stays", f"its stage can't be redone: {why}", choice, groups)
    if choice == "keep":
        return Sorted("moves_keeping", "moves, keeping what was decided", choice, groups)
    if choice == "ask":
        asks = tuple(x.rule for x in r.rechecks if of(x) == "ask")
        return Sorted(
            "moves_asking", "moves, and what it missed is asked for", choice, groups, asks
        )
    return Sorted("moves_reopening", "moves, then its stage is redone", choice, groups)


# --- the change ---------------------------------------------------------------------------------


Status = Literal["open", "done", "stopped", "superseded"]
_COLUMNS = (
    "id, to_version, codes, changed, sites, started_by, started_as, status, next_check_at,"
    " counts, checked_at, created_at, closed_at"
)


@dataclass
class Change:
    id: UUID
    to_version: int
    codes: list[str] | None
    changed: dict[str, dict[str, Any]]
    """Rule group → {choice, by, as, at}."""
    sites: dict[str, dict[str, Any]]
    """Site code → {choice, by, as, at}: the owner's."""
    started_by: UUID | None
    started_as: As | None
    status: Status
    next_check_at: datetime
    counts: dict[str, int] = field(default_factory=dict)
    checked_at: datetime | None = None
    created_at: datetime | None = None
    closed_at: datetime | None = None

    @property
    def group_choices(self) -> dict[str, Choice]:
        return {g: e["choice"] for g, e in self.changed.items()}

    @property
    def site_choices(self) -> dict[str, Choice]:
        return {c: e["choice"] for c, e in self.sites.items()}

    @property
    def by(self) -> UUID | None:
        """Who the moves are by (`case_migrations.started_by`): the owner who opened it, or the
        owner who chose a redo in it (`finish_reopens` repairs as them); None otherwise."""
        if self.started_as == "owner":
            return self.started_by
        for entry in [*self.changed.values(), *self.sites.values()]:
            if entry.get("choice") == "reopen" and entry.get("as", "owner") == "owner":
                return UUID(str(entry["by"]))
        return None


def _change(row: Mapping[str, Any]) -> Change:
    return Change(**{k: row[k] for k in _COLUMNS.split(", ")})


async def _open(conn: AsyncConnection, lock: bool = False) -> Change | None:
    row = (
        (
            await conn.execute(
                text(
                    f"select {_COLUMNS} from app.release_changes where status = 'open'"
                    + (" for update" if lock else "")
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else _change(row)


async def _latest(conn: AsyncConnection) -> Change | None:
    row = (
        (
            await conn.execute(
                text(
                    f"select {_COLUMNS} from app.release_changes"
                    " order by (status = 'open') desc, created_at desc limit 1"
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else _change(row)


async def _close(ctx: ClientContext, change_id: UUID, status: Status) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.release_changes set status = :s, closed_at = now()"
                " where id = :id and status = 'open'"
            ),
            {"s": status, "id": change_id},
        )


async def open_on_publish(
    conn: AsyncConnection, version: int, changed: Mapping[str, Choice], by: UUID | None
) -> None:
    """Publish with "Move running sites" (issue 333): a change to `version`, in place of an open
    one (in the publish's transaction). `changed`: what the owner answered to the approvals that
    running sites missed (issue 844); every other choice is at its default."""
    await supersede(conn)
    entries = {k: _entry(c, by, "owner") for k, c in changed.items()} if by else {}
    await conn.execute(
        text(
            "insert into app.release_changes (to_version, changed)"
            " values (:v, cast(:changed as jsonb))"
        ),
        {"v": version, "changed": json.dumps(entries)},
    )


async def supersede(conn: AsyncConnection) -> None:
    await conn.execute(
        text(
            "update app.release_changes set status = 'superseded', closed_at = now()"
            " where status = 'open'"
        )
    )


# --- the worker carries it out ------------------------------------------------------------------


async def carry_out(ctx: ClientContext) -> Counter[str]:
    """One pass of the open release change; the worker calls it once `migration.settle` says no
    move is running. One batch a pass at most (`case_migrations_one_running`)."""
    async with ctx.db.connect() as conn:
        change = await _open(conn)
        if change is None:
            return Counter()
        active = (
            await conn.execute(text("select version from app.releases where active"))
        ).scalar_one_or_none()
        due = (
            await conn.execute(
                text("select next_check_at <= now() from app.release_changes where id = :id"),
                {"id": change.id},
            )
        ).scalar_one()
        failed = (
            await conn.execute(
                text(
                    "select 1 from app.case_migrations where change_id = :id"
                    " and status = 'failed' limit 1"
                ),
                {"id": change.id},
            )
        ).first()
    if active != change.to_version:  # nothing moves to a release that isn't live
        await _close(ctx, change.id, "superseded")
        return Counter(release_change_superseded=1)
    if failed:  # Operaton gave up on a batch: it would only fail again; Moves shows it
        await _close(ctx, change.id, "stopped")
        return Counter(release_change_failed=1)
    if not due:
        return Counter()
    found = await migration.impact(ctx, codes=change.codes)
    if found.to_version != change.to_version:  # a publish meanwhile: the next pass supersedes
        return Counter()
    counts: Counter[str] = Counter()
    batch: tuple[int, list[tuple[Running, Sorted]]] | None = None
    held: list[Running] = []
    for group in found.releases:  # oldest first
        here = [
            (r, sort(r, group.version, change.group_choices, change.site_choices))
            for r in group.cases
        ]
        counts.update(s.outcome for _, s in here)
        movers = [(r, s) for r, s in here if s.outcome.startswith("moves")]
        for r, _ in here:
            # only the waiting keeps it, and it is to move: it goes on, and the next pass moves it
            free = replace(r, problems=[], blocks=[])
            goes = sort(free, group.version, change.group_choices, change.site_choices)
            if r.held_at and len(r.blocks) == 1 and goes.outcome.startswith("moves"):
                held.append(r)
        if movers and batch is None:
            batch = (group.version, movers)
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.release_changes set counts = cast(:c as jsonb), checked_at = now()"
                " where id = :id"
            ),
            {"c": json.dumps(dict(counts)), "id": change.id},
        )
    past = {r.code: r.held_at for r in held}
    let_on = await missing_approvals.let_past(ctx, past, change.to_version, change.id)
    if batch is not None:
        version, movers = batch
        choices: dict[str, migration.Choice] = {
            r.code: s.choice for r, s in movers if s.choice in ("ask", "keep", "reopen")
        }  # type: ignore[misc]
        try:
            move = await migration.start(
                ctx,
                version,
                [r.code for r, _ in movers],
                change.by,
                to_version=change.to_version,
                choices=choices,
                asks={r.code: s.asks for r, s in movers if s.asks},
                change_id=change.id,
            )
        except Conflict:  # a site changed, or a move started, in between: the next pass sorts again
            return Counter(release_change_waiting=1)
        return Counter(release_change_moving=move.cases)
    if let_on:  # the next pass moves them
        return Counter(release_change_let_on=let_on)
    if counts["later"]:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "update app.release_changes set next_check_at = now()"
                    f" + interval '{BACKOFF}' where id = :id and status = 'open'"
                ),
                {"id": change.id},
            )
        return Counter(release_change_later=counts["later"])
    await _close(ctx, change.id, "done")
    return Counter(release_change_done=1)


# --- API ----------------------------------------------------------------------------------------


Code = Annotated[str, Field(min_length=1, max_length=100)]
Group = Annotated[str, Field(min_length=1, max_length=300)]


class ChangeIn(BaseModel):
    """What to move: `codes` (null: every site on an older release), per changed rule group
    (`"{kind}:{stage}:{rule}"`, from the preview) a choice, and the owner's per-site choices."""

    model_config = ConfigDict(use_attribute_docstrings=True, extra="forbid")

    codes: list[Code] | None = Field(None, min_length=1, max_length=500)
    changed: dict[Group, Choice] = Field({}, max_length=200)
    """A group not named: `ask` for an approval its sites missed, else `leave`."""
    sites: dict[Code, Choice] = Field({}, max_length=500)
    """Owner only: a site's own choice, beating its groups'."""


class ChangePatch(BaseModel):
    """Changes to the open release change: `codes` when given (null: all sites); each named
    group's choice; each named site's choice (`rule`: follow its groups again)."""

    model_config = ConfigDict(use_attribute_docstrings=True, extra="forbid")

    codes: list[Code] | None = Field(None, min_length=1, max_length=500)
    changed: dict[Group, Choice] = Field({}, max_length=200)
    sites: dict[Code, Choice | Literal["rule"]] = Field({}, max_length=500)


class PairOut(BaseModel):
    was: str
    now: str
    count: int


class GroupOut(BaseModel):
    """One changed rule and the sites whose past decisions it would make differently."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    key: str
    kind: str
    """`decision`, `route`, `skip_if`, `run_if`, `approval` or `rule_table`."""
    rule: str
    rule_name: str
    """The rule's step or stage, by name."""
    stage: str
    stage_name: str
    sites: list[str]
    pairs: list[PairOut]
    """What it decided → what it would decide now, with how many sites."""
    choice: Choice
    set_by: As | None = None
    """Who chose it; null: the default."""
    can_reopen: bool
    """Some site of it can have its stage redone."""
    can_ask: bool = False
    """An approval its sites missed, which can be asked for once they moved (issue 844)."""
    imported: bool = False
    """Its sites did the step before they were imported."""


class SiteOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    version: int
    flow: str
    stages: list[str]
    open_steps: list[str]
    outcome: Outcome
    reason: str
    choice: Choice | None = None
    """The choice it follows, when it has changed decisions."""
    own: Choice | None = None
    """The owner's choice for it alone."""
    groups: list[str] = []
    blocked: Blocked | None = None
    problems: list[str] = []
    notes: list[str] = []
    skipped: list[migration.SkippedStepOut] = []
    keep_only: bool = False


class StepSitesOut(BaseModel):
    task: str
    name: str
    sites: list[str]


class NotRunOut(BaseModel):
    """New steps of a stage that sites moving now pass by; redoing the stage runs them."""

    stage: str
    stage_name: str
    steps: list[StepSitesOut]


class AskedOut(BaseModel):
    """A field asked of the moving sites as missing details once they moved (issue 424)."""

    label: str
    sites: list[str]


class PreviewOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    to_version: int | None
    counts: dict[Outcome, int]
    groups: list[GroupOut]
    sites: list[SiteOut]
    not_run: list[NotRunOut]
    asked: list[AskedOut]


class EntryOut(BaseModel):
    choice: Choice
    by: UUID | None = None
    as_: As | None = Field(None, alias="as", serialization_alias="as")
    at: datetime | None = None

    model_config = ConfigDict(populate_by_name=True)


class ReleaseChangeOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    to_version: int
    codes: list[str] | None
    changed: dict[str, EntryOut]
    sites: dict[str, EntryOut]
    started_by: UUID | None
    started_as: As | None
    """null: opened by a publish with "Move running sites"."""
    status: Status
    next_check_at: datetime
    counts: dict[str, int]
    """What the worker's last pass found, per outcome."""
    checked_at: datetime | None
    created_at: datetime | None
    closed_at: datetime | None
    moved: int
    """Sites its finished moves took to `to_version`."""
    moving: int
    """Sites in its running move."""


class OlderOut(BaseModel):
    version: int
    sites: int


class OverviewOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    to_version: int | None
    """The active release; null before the first publish."""
    older: list[OlderOut]
    """Running sites per older release, oldest first."""
    change: ReleaseChangeOut | None
    """The open release change, else the last one."""
    moves: list[MoveOut]
    """The moves of that change, newest first."""


def _stages(workflow: Mapping[str, Any], flow: str) -> list[dict[str, Any]]:
    """The flow's stages, sub-flows' included (`tasks._flow` flattens them)."""
    found = tasks._flow(workflow, flow) if workflow.get("flows") else None
    return list((found or {}).get("stages", []))


def _rule_name(workflow: Mapping[str, Any], flow: str, x: Recheck) -> str:
    if x.kind == "approval":
        return cases.task_name(workflow, x.rule)
    stages = _stages(workflow, flow)
    for s in stages:
        if x.kind == "run_if" and s["key"] == x.rule:
            return str(s.get("name") or s["key"])
        for t in tasks_in(s.get("tasks")):
            if t.get("id") == x.rule:
                return str(t.get("name") or x.rule)
    decision = (workflow.get("decisions") or {}).get(x.rule) or {}
    return str(decision.get("name") or x.rule)


def _stage_name(workflow: Mapping[str, Any], flow: str, stage: str) -> str:
    stages = _stages(workflow, flow)
    found = next((s for s in stages if s["key"] == stage), None)
    return str((found or {}).get("name") or stage)


async def preview(ctx: ClientContext, body: ChangeIn, change: Change | None = None) -> PreviewOut:
    """The sort, with no side effects: what moving `body.codes` with these choices does now."""
    found = await migration.impact(ctx, codes=body.codes)
    async with ctx.db.connect() as conn:
        new = await releases.active_release(conn)
    workflow = new.workflow if new else {}
    entries = change.changed if change else {}
    counts: Counter[Outcome] = Counter()
    groups: dict[str, GroupOut] = {}
    pairs: dict[str, Counter[tuple[str, str]]] = {}
    sites: list[SiteOut] = []
    not_run: dict[str, dict[str, StepSitesOut]] = {}
    stage_names: dict[str, str] = {}
    asked: dict[str, list[str]] = {}
    for g in found.releases:
        for r in g.cases:
            s = sort(r, g.version, body.changed, body.sites)
            counts[s.outcome] += 1
            sites.append(
                SiteOut(
                    code=r.code,
                    version=g.version,
                    flow=r.flow,
                    stages=r.stages,
                    open_steps=r.open_steps,
                    outcome=s.outcome,
                    reason=s.reason,
                    choice=s.choice,
                    own=body.sites.get(r.code),
                    groups=list(s.groups),
                    blocked=r.blocked,
                    problems=r.problems,
                    notes=r.notes,
                    skipped=migration._skipped_out(r.skipped),
                    keep_only=r.keep_only,
                )
            )
            for x in r.rechecks:
                key = group_key(x)
                if key not in groups:
                    entry = entries.get(key) or {}
                    groups[key] = GroupOut(
                        key=key,
                        kind=x.kind,
                        rule=x.rule,
                        rule_name=_rule_name(workflow, r.flow, x),
                        stage=x.stage,
                        stage_name=_stage_name(workflow, r.flow, x.stage),
                        sites=[],
                        pairs=[],
                        choice=body.changed.get(key) or default_choice(x, r.can_ask),
                        set_by=entry.get("as") if key in body.changed else None,
                        can_reopen=False,
                        can_ask=x.missing and r.can_ask,
                        imported=x.imported,
                    )
                    pairs[key] = Counter()
                if r.code not in groups[key].sites:
                    groups[key].sites.append(r.code)
                pairs[key][(x.was, x.now)] += 1
                groups[key].can_reopen |= not r.keep_only
            if not s.outcome.startswith("moves"):
                continue
            for step in r.skipped:
                if not step.would_run:
                    continue
                stage_names[step.stage] = step.stage_name
                at = not_run.setdefault(step.stage, {})
                at.setdefault(step.task, StepSitesOut(task=step.task, name=step.name, sites=[]))
                at[step.task].sites.append(r.code)
            for label in r.asks:
                asked.setdefault(label, []).append(r.code)
    for key, g in groups.items():
        g.pairs = [PairOut(was=w, now=n, count=c) for (w, n), c in pairs[key].most_common()]
    return PreviewOut(
        to_version=found.to_version,
        counts={o: counts[o] for o in OUTCOMES},
        groups=list(groups.values()),
        sites=sites,
        not_run=[
            NotRunOut(stage=k, stage_name=stage_names[k], steps=list(v.values()))
            for k, v in not_run.items()
        ],
        asked=[AskedOut(label=k, sites=v) for k, v in asked.items()],
    )


def with_owners(body: ChangeIn, change: Change | None) -> ChangeIn:
    """`body` as a client admin sent it, with what only the owner chooses in the open change:
    its redos (which the admin can't change) and its per-site choices."""
    if change is None:
        return body
    redo = {k: e["choice"] for k, e in change.changed.items() if e.get("choice") == "reopen"}
    return body.model_copy(
        update={"changed": {**body.changed, **redo}, "sites": change.site_choices}
    )


def _admin_may(body: ChangeIn | ChangePatch, change: Change | None = None) -> None:
    """A client admin chooses only leave, ask or keep, per rule: 422 otherwise."""
    if body.sites or "reopen" in body.changed.values():
        raise UnprocessableContent(ADMIN_ONLY)
    if change is not None:
        for key in body.changed:
            entry = change.changed.get(key) or {}
            if entry.get("choice") == "reopen":
                raise UnprocessableContent(
                    "The Z-Matrix team redoes this stage after the move: only they change it"
                )


def _entry(choice: str, by: UUID, as_: As) -> dict[str, Any]:
    return {"choice": choice, "by": str(by), "as": as_, "at": datetime.now(UTC).isoformat()}


async def open_change(ctx: ClientContext, body: ChangeIn, by: UUID, as_: As) -> ReleaseChangeOut:
    """Opens the change after sorting once more (what the confirmation showed): 409 when one is
    open, or when nothing runs on an older release."""
    if as_ == "admin":
        _admin_may(body)
    async with ctx.db.connect() as conn:
        if await _open(conn) is not None:
            raise Conflict(OPEN)
    found = await preview(ctx, body)
    if found.to_version is None or not found.sites:
        raise Conflict(NOTHING)
    known = {g.key for g in found.groups}
    if extra := sorted(set(body.changed) - known):
        raise UnprocessableContent(f"No such changed rule: {', '.join(extra)}; look again")
    try:
        async with ctx.db.begin() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "insert into app.release_changes (to_version, codes, changed, sites,"
                            " started_by, started_as) values (:v, :codes, cast(:ch as jsonb),"
                            f" cast(:s as jsonb), :by, :as) returning {_COLUMNS}"
                        ),
                        {
                            "v": found.to_version,
                            "codes": body.codes,
                            "ch": json.dumps(
                                {k: _entry(c, by, as_) for k, c in body.changed.items()}
                            ),
                            "s": json.dumps({k: _entry(c, by, as_) for k, c in body.sites.items()}),
                            "by": by,
                            "as": as_,
                        },
                    )
                )
                .mappings()
                .one()
            )
    except IntegrityError as e:  # opened meanwhile (release_changes_one_open)
        raise Conflict(OPEN) from e
    return _change_out(_change(row), 0, 0)


async def edit_change(ctx: ClientContext, body: ChangePatch, by: UUID, as_: As) -> ReleaseChangeOut:
    """Edits the open change's scope or choices; the worker looks at it on its next pass."""
    async with ctx.db.begin() as conn:
        change = await _open(conn, lock=True)
        if change is None:
            raise NotFound("No release change is open")
        if as_ == "admin":
            _admin_may(body, change)
        changed = {**change.changed}
        for key, choice in body.changed.items():
            changed[key] = _entry(choice, by, as_)
        sites = {**change.sites}
        for code, choice in body.sites.items():
            if choice == "rule":
                sites.pop(code, None)
            else:
                sites[code] = _entry(choice, by, as_)
        codes = body.codes if "codes" in body.model_fields_set else change.codes
        row = (
            (
                await conn.execute(
                    text(
                        "update app.release_changes set codes = :codes, changed = cast(:ch as"
                        " jsonb), sites = cast(:s as jsonb), next_check_at = now()"
                        f" where id = :id returning {_COLUMNS}"
                    ),
                    {
                        "codes": codes,
                        "ch": json.dumps(changed),
                        "s": json.dumps(sites),
                        "id": change.id,
                    },
                )
            )
            .mappings()
            .one()
        )
    return _change_out(_change(row), 0, 0)


async def stop(ctx: ClientContext) -> None:
    """Nothing new starts; a batch already running in Operaton finishes."""
    async with ctx.db.begin() as conn:
        change = await _open(conn, lock=True)
        if change is None:
            raise NotFound("No release change is open")
        await conn.execute(
            text(
                "update app.release_changes set status = 'stopped', closed_at = now()"
                " where id = :id"
            ),
            {"id": change.id},
        )


def _change_out(change: Change, moved: int, moving: int) -> ReleaseChangeOut:
    return ReleaseChangeOut(
        **{
            **change.__dict__,
            "changed": {k: EntryOut.model_validate(v) for k, v in change.changed.items()},
            "sites": {k: EntryOut.model_validate(v) for k, v in change.sites.items()},
        },
        moved=moved,
        moving=moving,
    )


async def _older(conn: AsyncConnection, below: int) -> list[tuple[int, UUID, str]]:
    rows = await conn.execute(
        text(
            "select release_version, id, process_instance_id from app.cases"
            " where release_version < :v and deleting_at is null order by release_version"
        ),
        {"v": below},
    )
    return [(r.release_version, r.id, r.process_instance_id) for r in rows]


async def overview(ctx: ClientContext) -> OverviewOut:
    """Cheap: the vault, and one Operaton call that keeps the sites still running (app.cases
    doesn't know which ended). No migration plans, no sorting."""
    async with ctx.db.connect() as conn:
        active = await releases.active_release(conn)
        if active is None:
            return OverviewOut(to_version=None, older=[], change=None, moves=[])
        older = await _older(conn, active.version)
        change = await _latest(conn)
        rows = (
            (
                await conn.execute(
                    text(
                        f"select {migration._MOVE_COLUMNS} from app.case_migrations"
                        " where change_id = :id order by started_at desc"
                    ),
                    {"id": change.id if change else None},
                )
            )
            .mappings()
            .all()
            if change
            else []
        )
    running = (
        {i["id"] for i in await ctx.operaton.process_instances([p for _, _, p in older])}
        if older
        else set()
    )
    per: Counter[int] = Counter(v for v, _, p in older if p in running)
    moves = [migration._move(r) for r in rows]
    return OverviewOut(
        to_version=active.version,
        older=[OlderOut(version=v, sites=n) for v, n in sorted(per.items())],
        change=(
            _change_out(
                change,
                sum(m.moved or 0 for m in moves if m.status != "running"),
                sum(m.cases for m in moves if m.status == "running"),
            )
            if change
            else None
        ),
        moves=[migration._move_out(m) for m in moves],
    )


owner_routes = owner_router()
OWNER = "/clients/{client_id}/release-change"


@owner_routes.get(OWNER)
async def get_owner_change(client_id: UUID, ctx: OwnedClient) -> OverviewOut:
    """The active release, the running sites per older release, and the release change."""
    return await overview(ctx)


@owner_routes.post(OWNER + "/preview")
async def post_owner_preview(client_id: UUID, body: ChangeIn, ctx: OwnedClient) -> PreviewOut:
    """What a release change with these choices does now; changes nothing."""
    async with ctx.db.connect() as conn:
        change = await _open(conn)
    return await preview(ctx, body, change)


@owner_routes.post(OWNER, status_code=201)
async def post_owner_change(
    client_id: UUID, body: ChangeIn, ctx: OwnedClient, owner: OwnerCtx
) -> ReleaseChangeOut:
    """Open a release change: the worker moves the sites from its next pass."""
    return await open_change(ctx, body, owner.owner_id, "owner")


@owner_routes.patch(OWNER)
async def patch_owner_change(
    client_id: UUID, body: ChangePatch, ctx: OwnedClient, owner: OwnerCtx
) -> ReleaseChangeOut:
    return await edit_change(ctx, body, owner.owner_id, "owner")


@owner_routes.post(OWNER + "/stop", status_code=204)
async def post_owner_stop(client_id: UUID, ctx: OwnedClient) -> None:
    await stop(ctx)


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)
ADMIN = "/release-change"
AdminId = Annotated[UUID, Depends(client_admin)]


@routes.get(ADMIN)
async def get_change(ctx: ClientCtx) -> OverviewOut:
    """Sites on an older release and the release change, for the client admin."""
    return await overview(ctx)


@routes.post(ADMIN + "/preview")
async def post_preview(body: ChangeIn, ctx: ClientCtx) -> PreviewOut:
    """What moving these sites with these choices does now; changes nothing. 422 for a redo or
    a per-site choice. The owner's redos and per-site choices in the open change still apply."""
    _admin_may(body)
    async with ctx.db.connect() as conn:
        change = await _open(conn)
    return await preview(ctx, with_owners(body, change), change)


@routes.post(ADMIN, status_code=201)
async def post_change(body: ChangeIn, ctx: ClientCtx, uid: AdminId) -> ReleaseChangeOut:
    return await open_change(ctx, body, uid, "admin")


@routes.patch(ADMIN)
async def patch_change(body: ChangePatch, ctx: ClientCtx, uid: AdminId) -> ReleaseChangeOut:
    return await edit_change(ctx, body, uid, "admin")


@routes.post(ADMIN + "/stop", status_code=204)
async def post_stop(ctx: ClientCtx) -> None:
    await stop(ctx)

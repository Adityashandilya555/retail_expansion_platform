"""What Release to client asks besides the build checks (issue 542), for `zm_api.checks`.

`gaps` finds, on a client still in rehearsal: nothing published, a draft Publish would make a new
version of, no full case run on the published release, a level or role a step needs that no real
person has, and an event nobody can send. They stop only Release (`Rule.release_only`): a Publish
never waits for them, and a live client has none.

- **Unpublished**: the draft is compiled as Publish would and its digest compared with the live
  release's. A change that alone makes no new version (some settings, issue 573) can't be
  published, so it never stops Release; it is named as advice.
- **A full case**: started by a person on the published release, and `completed` in the engine
  without a repair. Not counted: sample and imported cases (placed part of the way), cases moved
  from an older release, those another case or a schedule opened, and closed or withdrawn ones.
- **Real people**: anyone not marked `rehearsal` and not deactivated; Release removes the rest.
  They are invited only after Release, so who is missing is advice and never stops it.
- **Email**: the worker reports which of its mail settings are missing (issue 472). With them set,
  a rehearsal still sends nothing, so that is said, never that email works.
- **Open steps nobody can act on** (issue 530), as Needs attention lists them. Release removes the
  rehearsal's cases, so they are advice too.

A failed read raises, so Release is refused; only `strict=False` (what an agent or the console's
draft page reads) answers without the engine.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import drafts, hooks, outbox, releases, takeover, tasks, unreachable
from zm_api.context import ClientContext
from zm_api.errors import ApiError
from zm_api.operaton import OperatonError
from zm_schema import Gap, flat_stages, picks
from zm_schema import approvals as policy
from zm_schema.blocks import blocks_in, stage_steps, steps_in, tasks_in
from zm_schema.groups import REGION_SEP

Doc = Mapping[str, Any]
BATCH = 500
"""Cases whose status one engine call reads."""
SHOWN = 3
"""Uses or changes a message spells out before it counts the rest."""


def _gap(rule: str, path: str, message: str, name: str = "", about: str = "") -> Gap:
    return Gap(rule, "warning", path, message, "", name, about)


async def gaps(
    conn: AsyncConnection,
    ctx: ClientContext,
    live: releases.ReleaseRow | None,
    doc: Doc,
    draft: dict[str, Any] | None,
    *,
    strict: bool,
) -> list[Gap]:
    """`doc`: the live release's workflow, as the checks read it."""
    if live is None:
        return [
            _gap("not_published", "", "Nothing is published yet, so the client would have no app")
        ]
    found = _unpublished(ctx.client.slug, live, draft, await releases.published_fields(conn))
    try:
        ran = await full_case(conn, ctx, live.version)
        why = f"No case started on v{live.version} was run to its end"
    except OperatonError:
        if strict:
            raise
        ran, why = False, "The engine didn't answer, so no full case can be seen now"
    if not ran:
        found.append(
            _gap(
                "rehearsal_case",
                "",
                f"{why}. Start one in the app as a test user and finish every step; sample,"
                " imported, repaired, closed and withdrawn cases don't count",
            )
        )
    found += await _nobody(ctx, strict=strict)
    found += needs(doc, await real_people(conn))
    for event in doc.get("events") or []:
        if await hooks._sealed(conn, event["key"]) is None:
            found.append(
                _gap(
                    "event_secret_unset",
                    f"events.{event['key']}",
                    f'The event "{event["label"]}" has no secret, so whatever sends it is refused',
                    event["label"],
                )
            )
    found.append(_email(await outbox.missing_settings(conn)))
    return found


async def _nobody(ctx: ClientContext, *, strict: bool) -> list[Gap]:
    """`step_nobody`: the open steps no active person can act on, by cause (issue 530)."""
    try:
        causes = await unreachable.causes(ctx)
    except OperatonError:
        if strict:
            raise
        said = "The engine didn't answer, so open steps with nobody to act on them can't be seen"
        return [_gap("step_nobody", "", said)]
    out = []
    for c in causes:
        steps = Counter(s.step for s in c.steps)
        shown = ", ".join(f'"{k}" ({n})' for k, n in steps.most_common(SHOWN))
        more = f" and {len(steps) - SHOWN} more" if len(steps) > SHOWN else ""
        out.append(
            _gap(
                "step_nobody",
                "",
                f"{c.label}: nobody can act on {len(c.steps)} open steps of {c.sites} cases,"
                f" {shown}{more}. A client admin can give them"
                " to someone in the app, in Needs attention",
                c.label,
            )
        )
    return out


def _email(missing: list[str] | None) -> Gap:
    """`missing`: what the worker lacks to send mail; None until its first pass (issue 472)."""
    if missing:
        return _gap(
            "email_unset",
            "",
            f"Email isn't set up: the worker lacks {', '.join(missing)}. Invites and notices wait"
            " unsent; each invite's link is shown once, to pass on by hand",
            ", ".join(missing),
        )
    return _gap(
        "email_unchecked",
        "",
        "Whether email works can't be seen from here: a rehearsal sends none. After Release,"
        " check that the first invite arrives; its link is also shown once, to pass on by hand",
    )


# --- the draft ------------------------------------------------------------------------------------


def _unpublished(
    slug: str,
    live: releases.ReleaseRow,
    draft: dict[str, Any] | None,
    published: list[dict[str, Any]],
) -> list[Gap]:
    from zm_api import preview  # it reads publish, which reads the checks

    if draft is None:
        return []
    try:
        _, release = preview._compiled(slug, draft, published)
        if release.digest() == live.sha256:
            return _only_settings(live, draft)
        why, about = "Publish them, or undo them", release.digest()
    except (ApiError, AttributeError, KeyError, TypeError, ValueError):  # a draft in no shape
        why = "They can't be published as they are: fix them, or undo them"
        about = hashlib.sha256(json.dumps(draft, sort_keys=True).encode()).hexdigest()
    message = f"The draft has changes that v{live.version} doesn't. {why}"
    return [_gap("draft_unpublished", "", message, about=about)]


def _only_settings(live: releases.ReleaseRow, draft: dict[str, Any]) -> list[Gap]:
    """The draft makes the same release, but isn't the same document. The brief never is: it is
    not compiled, and the checks read the draft's."""
    same = {**draft, "brief": live.workflow.get("brief") or {}}
    lines = [line for g in drafts.diff(live.workflow, same).groups for line in g.lines]
    if not lines:
        return []
    more = f"; and {len(lines) - SHOWN} more" if len(lines) > SHOWN else ""
    return [
        _gap(
            "draft_settings",
            "",
            "Publish makes no new version for these changes alone, so the client starts without"
            f" them: {'; '.join(lines[:SHOWN])}{more}",
        )
    ]


# --- the rehearsal --------------------------------------------------------------------------------


async def full_case(conn: AsyncConnection, ctx: ClientContext, version: int) -> bool:
    rows = await conn.execute(
        text(
            "select c.process_instance_id from app.cases c"
            " where c.release_version = :v and c.started_version = :v"
            " and c.import_id is null and c.imported_ref is null"
            " and not exists (select 1 from app.case_repairs r where r.case_id = c.id)"
            " and not exists (select 1 from app.case_links l where l.child_case_id = c.id)"
            " and not exists (select 1 from app.users u where u.id = c.created_by and u.is_system)"
            " order by c.created_at"
        ),
        {"v": version},
    )
    ids = [str(i) for i in rows.scalars()]
    for at in range(0, len(ids), BATCH):
        said = await ctx.operaton.history_variables(ids[at : at + BATCH], ["case_status"])
        if any(v.get("value") == "completed" for v in said):
            return True
    return False


# --- real people ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    id: UUID
    levels: Mapping[str, tuple[int, str | None]]
    """Department -> level and region."""
    roles: frozenset[str] = frozenset()
    manager: UUID | None = None


Fits = Callable[[Person], bool]


async def real_people(conn: AsyncConnection) -> list[Person]:
    """Who is still there after Release: someone invited counts, since they hold their level once
    they accept."""
    real = "u.status <> 'deactivated' and not u.rehearsal and not u.is_system"
    levels: dict[UUID, dict[str, tuple[int, str | None]]] = {}
    for row in await conn.execute(
        text(
            "select m.user_id, m.department, m.level, m.region from app.memberships m"
            f" join app.users u on u.id = m.user_id where {real}"
        )
    ):
        levels.setdefault(row.user_id, {})[row.department] = (row.level, row.region)
    roles: dict[UUID, set[str]] = {}
    for row in await conn.execute(
        text(
            "select h.user_id, h.role from app.role_holders h"
            f" join app.users u on u.id = h.user_id where {real}"
        )
    ):
        roles.setdefault(row.user_id, set()).add(row.role)
    people = await conn.execute(text(f"select u.id, u.reports_to from app.users u where {real}"))
    return [
        Person(p.id, levels.get(p.id, {}), frozenset(roles.get(p.id, ())), p.reports_to)
        for p in people
    ]


class Who(NamedTuple):
    key: Hashable
    """Which people: by the keys of their department, role and region. Two may share a name."""
    name: str
    """What a person calls them."""
    fits: Fits


SOMEBODY = Who("", "Somebody", lambda _: True)


@dataclass
class _Need:
    who: Who
    count: int = 1
    uses: list[str] = field(default_factory=list)


class _Needs:
    """Who the workflow's steps go to, by a name people know."""

    def __init__(self, doc: Doc, people: Sequence[Person]) -> None:
        self.doc, self.people = doc, people
        org = doc["org"]
        self.departments = {d["key"]: d for d in org["departments"]}
        self.regions = {r["key"]: r["name"] for r in org.get("regions") or []}
        self.roles = {r["key"]: r["name"] for r in org.get("roles") or []}
        self.by_id = {p.id: p for p in people}
        self.found: dict[Hashable, _Need] = {}

    def want(self, who: Who, use: str, count: int = 1) -> None:
        need = self.found.setdefault(who.key, _Need(who))
        need.count = max(need.count, count)
        if use not in need.uses:
            need.uses.append(use)

    # who

    def level(self, department: str, n: int, above: bool = False, region: str | None = None) -> Who:
        d = self.departments.get(department, {"name": department, "levels": []})
        more = above and any(lv["n"] > n for lv in d["levels"])
        name = f"{d['name']} L{n}" + (" or above" if more else "")
        name += f" in {self.regions.get(region, region)}" if region else ""

        def fits(p: Person) -> bool:
            at, where = p.levels.get(department, (0, None))
            return (at == n or (above and at > n)) and (region is None or where == region)

        return Who((department, n, more, region), name, fits)

    def role(self, key: str) -> Who:
        return Who(("role", key), f'Role "{self.roles.get(key, key)}"', lambda p: key in p.roles)

    def group(self, group: str) -> Who:
        """A rule table's `group` output: a level or a role."""
        if group.startswith("role__"):
            return self.role(group.removeprefix("role__"))
        base, _, region = group.partition(REGION_SEP)
        department, _, n = base.rpartition("__L")
        return self.level(department, int(n), region=region or None)

    def any_of(self, who: Iterable[Who]) -> Who:
        each = {w.key: w for w in who}
        if len(each) == 1:
            return next(iter(each.values()))
        name = " or ".join(w.name for w in each.values())
        key = tuple(sorted(each, key=repr))  # one order: a problem's id is made of it
        return Who(key, name, lambda p: any(w.fits(p) for w in each.values()))

    def managed(self, who: Who, up: int) -> Who:
        boss = "manager" if up == 1 else "manager who has a manager"
        fits = lambda p: who.fits(p) and self.boss(p, up) is not None  # noqa: E731
        return Who(("managed", who.key, up), f"{who.name} with a {boss}", fits)

    def boss(self, p: Person, up: int) -> Person | None:
        at: Person | None = p
        for _ in range(up):
            at = self.by_id.get(at.manager) if at and at.manager else None
        return at

    def managers(self, who: Who, up: int) -> Who:
        """The managers `up` above the people of `who`."""
        ids = {b.id for p in self.people if who.fits(p) and (b := self.boss(p, up))}
        name = who.name + "'s manager" * up
        return Who(("manager", who.key, up), name, lambda p: p.id in ids)

    def entry(self, entry: Doc) -> Who:
        """One entry of who a field may pick. In the case's region: any region will do."""
        if "role" in entry:
            return self.role(entry["role"])
        if "department" not in entry:
            placed = lambda p: any(r for _, r in p.levels.values())  # noqa: E731
            return Who("region", "Somebody in a region", placed)
        key = entry["department"]
        who = self.level(key, entry.get("level", 1), entry.get("or_above", True))
        if not entry.get("region_from"):
            return who
        return Who(
            ("region", who.key),
            f"{who.name} in a region",
            lambda p: who.fits(p) and bool(p.levels[key][1]),
        )

    # what

    def performer(self, p: Doc, use: str) -> None:
        """A step done by the case's starter or by a picked person needs what those need, and
        whoever gets it when nobody was picked (issue 488)."""
        p = p.get("fallback") or p
        if "department" in p:
            self.want(self.level(p["department"], p["level"], p.get("or_above", False)), use)
        elif "role" in p:
            self.want(self.role(p["role"]), use)

    def doers(self, p: Doc, flow: Doc) -> list[Who]:
        """Who may hold a step with this performer, each of them in some case."""
        back = p.get("fallback")  # when its person field is empty (issue 488)
        return [self.doer(p, flow), *([self.doer(back, flow)] if back else [])]

    def doer(self, p: Doc, flow: Doc) -> Who:
        if "department" in p:
            return self.level(p["department"], p["level"], p.get("or_above", False))
        if "role" in p:
            return self.role(p["role"])
        if key := p.get("from_field") or p.get("people_from_field"):
            return self.picked(key, flow)
        return self.any_of(self.starters(flow))

    def deadlines(
        self, sla: Any, at: tuple[str, int] | None, use: str, held: Sequence[Who]
    ) -> None:
        """`at`: the step's own level, for `next_level`. `held`: who may hold it, each of them in
        some case."""
        for late in (sla or {}).get("escalate") or []:
            self.escalation(late["to"], at, f"the deadline of {use}", held=held)

    def escalation(
        self,
        to: Any,
        at: tuple[str, int] | None,
        use: str,
        above: bool = False,
        held: Sequence[Who] = (),
    ) -> None:
        """`above`: by hand, a level's escalation goes to the levels above it too."""
        if to == "next_level":
            levels = self.departments[at[0]]["levels"] if at and at[0] in self.departments else []
            up = min((lv["n"] for lv in levels if at and lv["n"] > at[1]), default=None)
            if at and up is not None:
                self.want(self.level(at[0], up, above), use)
        elif to == "holders_manager":
            for who in held:
                self.want(self.managed(who, 1), use)
        elif isinstance(to, Mapping):
            self.performer({**to, "or_above": above}, use)

    def approver(self, flow: Doc, link: Doc, use: str) -> list[Who]:
        """Who may hold the approval step, each of them in some case."""
        a, count = policy.approver(link), policy.needed(link)
        held: list[Who] = []
        if "region_from" in a:
            held = [self.level(a["department"], a["level"], region=r) for r in self.regions]
        elif "department" in a:
            held = [self.level(a["department"], a["level"])]
        elif "role" in a:  # issue 509
            held = [self.role(a["role"])]
        elif "relative" in a:
            department = policy.start_department(flow)
            if department is not None:
                ups = self.above_starters(flow, department, a["up"])
                held = [self.level(department, n) for n in ups]
        elif "rule" in a:
            rows = self.doc["rules"][a["rule"]]["rows"]
            held = [self.group(str(row["then"][a["output"]])) for row in rows]
        elif "manager_of" in a:
            whose, up = a["manager_of"], a.get("up", 1)
            starts = whose == "initiator"
            who = self.any_of(self.starters(flow)) if starts else self.picked(whose, flow)
            managed = self.managed(who, up)
            back = a.get("fallback")
            if not back:
                self.want(managed, use)
            elif any(who.fits(p) and not managed.fits(p) for p in self.people):
                held = [self.level(back["department"], back["level"])]  # only for those with none
            for w in held:
                self.want(w, use, count)
            return [*held, self.managers(who, up)]
        for w in held:
            self.want(w, use, count)
        return held

    def may_approve(self, flow: Doc, chain: Sequence[Doc], i: int) -> list[Who]:
        """Who may decide step `i` of an approval, each of them in some case, with the levels above
        that may too (issue 502). Not a manager or a picked person: the case names one."""
        a = policy.approver(chain[i])
        if "manager_of" in a:
            return []
        if policy.dept_level(chain[i]) is None:
            return self.approver(flow, chain[i], "")
        ladder = [lv["n"] for lv in self.departments[a["department"]]["levels"]]
        levels = policy.approver_levels(chain, i, ladder)
        return [self.any_of(self.level(a["department"], n) for n in levels)]

    def picked(self, key: str, flow: Doc) -> Who:
        """Who a person field of `flow` may name (`tasks.pickable`): those its `pick_from` lists,
        else the department of the stage it assigns a step of, else anyone."""
        if entries := picks.entries(self.doc["fields"].get(key, {}).get("pick_from")):
            return self.any_of(map(self.entry, entries))
        department = tasks.pickable_department({"stages": flat_stages(self.doc, flow)}, key)
        if department is None:
            return SOMEBODY
        name = self.departments.get(department, {"name": department})["name"]
        return Who((department,), f"Somebody in {name}", lambda p: department in p.levels)

    def picking(self, key: str, flow: Doc) -> None:
        f = self.doc["fields"].get(key) or {}
        if not f.get("hidden"):
            self.want(self.picked(key, flow), f'picking "{f.get("label") or key}"')

    def starters(self, flow: Doc) -> list[Who]:
        return [
            self.level(p["department"], p["level"], p.get("or_above", False))
            if "department" in p
            else self.role(p["role"])
            for p in flow["start"]["performers"]
            if "department" in p or "role" in p
        ]

    def above_starters(self, flow: Doc, department: str, up: int) -> list[int]:
        """The levels `up` above whoever starts the flow: above its real starters, or while it has
        none above the levels it names."""
        levels = {lv["n"] for lv in self.departments[department]["levels"]}
        starts = self.any_of(self.starters(flow)).fits
        mine = {
            p.levels[department][0] for p in self.people if department in p.levels and starts(p)
        } or {p["level"] for p in flow["start"]["performers"] if "department" in p}
        return sorted({n + up for n in mine} & levels)

    def flow(self, flow: Doc) -> None:
        if starters := self.starters(flow):  # any of them will do
            self.want(self.any_of(starters), f"starting {flow['name']}")
        steps = [t for s in flat_stages(self.doc, flow) for t in tasks_in(stage_steps(s))]
        steps += [b["step"] for b in flow.get("broadcasts") or []]
        by_hand = flow.get("escalate_to") or []
        for t in steps:
            use, p = f'step "{t["name"]}"', t["performer"]
            self.performer(p, use)
            if key := p.get("from_field") or p.get("people_from_field"):
                self.picking(key, flow)
            own = (p["department"], p["level"]) if "department" in p else None
            self.deadlines(policy.task_sla(self.doc, t), own, use, self.doers(p, flow))
            ranks = [own]
            approval = t.get("approval") or {}
            for i, link in enumerate(approval.get("chain") or []):
                held = self.approver(flow, link, f"approval of {use}")
                fixed = policy.dept_level(link)
                ranks.append((fixed["department"], fixed["level"]) if fixed else None)
                late = policy.task_sla(self.doc, t, i)
                self.deadlines(late, ranks[-1], f"approval of {use}", held)
            if isinstance(to := approval.get("if_all_barred"), Mapping):  # issue 503
                self.performer(to, f"approval of {use} when nobody else may")
            if "next_level" in by_hand:
                for at in ranks:
                    self.escalation("next_level", at, f"escalating {use}", above=True)
        for s in flat_stages(self.doc, flow):  # issue 498: a case no row matches waits for one
            for i in steps_in(s["tasks"]):
                table = self.doc["rules"][i["rule"]] if "rule" in i else {}
                if ask := table.get("ask"):
                    self.performer(ask, f"answering when no row of {table['name']} matches")
        for who in _askers(flat_stages(self.doc, flow)):  # issue 492
            self.performer(who, f"filling in what a rule of {flow['name']} needs")
        for to in by_hand:
            if to != "next_level":
                self.escalation(to, None, f"escalations in {flow['name']}", above=True)


def _askers(node: Any) -> Iterator[Doc]:
    """Who the rules in `node` ask to fill an empty field (issue 492)."""
    if isinstance(node, Mapping):
        if isinstance(empty := node.get("if_empty"), Mapping):
            yield empty["ask"]
        node = list(node.values())
    for x in node if isinstance(node, list) else ():
        yield from _askers(x)


def alone(doc: Doc, people: Sequence[Person], *, rehearsal: bool) -> list[Gap]:
    """`approver_alone` (issue 503): each approval whose approvers are too few once one of them did
    the work or decided another step of it, which separation of duties then keeps from it. Left
    out: an approval that says who decides then, or lets them approve their own work, and a manager
    or a picked person, who is one person in each case. In a rehearsal a level nobody real has is
    `real_person`'s."""
    # so are steps kept apart from an earlier one (`_too_few_apart`).
    # shortcut: one person is kept from a step at a time; two who did different parts of the same
    # case aren't foreseen, Needs attention lists the step then
    all_ = _Needs(doc, people)
    found: dict[Hashable, tuple[Who, int, int, list[str]]] = {}
    for flow in doc["flows"]:
        for stage in flat_stages(doc, flow):
            for t in tasks_in(stage_steps(stage)):
                approval = t.get("approval") or {}
                if not approval or approval.get("allow_self") or approval.get("if_all_barred"):
                    continue
                chain = approval["chain"]
                held = [all_.may_approve(flow, chain, i) for i in range(len(chain))]
                by = takeover.by_of(flow, stage, t["id"])
                takers = [all_.entry({"or_above": True, **e}) for e in by if isinstance(e, dict)]
                does = [*all_.doers(t["performer"], flow), *takers]
                for i, link in enumerate(chain):
                    others = [w for j, x in enumerate(held) if j != i for w in x]
                    for who in held[i]:
                        able = [p for p in people if who.fits(p)]
                        busy = any(w.fits(p) for p in able for w in [*does, *others])
                        count = policy.needed(link)
                        if len(able) - busy >= count or (rehearsal and len(able) < count):
                            continue
                        uses = found.setdefault(who.key, (who, len(able), count, []))[3]
                        if (use := f'step "{t["name"]}"') not in uses:
                            uses.append(use)
    out = _too_few_apart(all_, doc, people)
    for key, (who, have, count, uses) in found.items():
        n = "nobody" if not have else "1 person" if have == 1 else f"{have} people"
        more = f" and {len(uses) - SHOWN} more" if len(uses) > SHOWN else ""
        why = (
            f"and it needs {count}"
            if have < count
            else "who may also do the work or decide another part of it, and then nobody can"
            " approve it: give someone else this level or role, or set `if_all_barred`"
        )
        message = f"{who.name} has {n} for the approval of {', '.join(uses[:SHOWN])}{more}, {why}"
        about = "\n".join([repr(key), *uses])
        out.append(_gap("approver_alone", "flows", message, who.name, about))
    return out


def _too_few_apart(all_: _Needs, doc: Doc, people: Sequence[Person]) -> list[Gap]:
    """The same of a level or role that does a step kept apart from an earlier one (issue 504)."""
    out = []
    for flow in doc["flows"]:
        steps = [(s, t) for s in flat_stages(doc, flow) for t in tasks_in(stage_steps(s))]
        steps += [(None, b["step"]) for b in flow.get("broadcasts") or []]
        by_id = {t["id"]: (s, t) for s, t in steps}
        loops = [
            {t["id"] for t in tasks_in([b])}
            for s in flat_stages(doc, flow)
            for b in blocks_in(stage_steps(s))
            if "for_each" in b
        ]
        for _, t in steps:
            earlier = [by_id[k] for k in t.get("not_done_by") or [] if k in by_id]
            if not earlier or not {"department", "role"} & t["performer"].keys():
                continue
            does = [w for _, e in earlier for w in all_.doers(e["performer"], flow)]
            for s, e in earlier:
                by = takeover.by_of(flow, s, e["id"]) if s else []
                does += [all_.entry({"or_above": True, **x}) for x in by if isinstance(x, dict)]
            [who] = all_.doers(t["performer"], flow)
            able = [p for p in people if who.fits(p)]
            if not able or not all(any(w.fits(p) for w in does) for p in able):
                continue
            # done for one item, it keeps them from every item
            looped = any(t["id"] in x and any(e["id"] in x for _, e in earlier) for x in loops)
            if len(able) != 1 and not looped:
                continue
            names = ", ".join(f'"{e["name"]}"' for _, e in earlier)
            step = f'step "{t["name"]}"'
            if len(able) == 1:
                message = (
                    f"{who.name} has 1 person for {step}, who may also do {names}, and then"
                    " nobody can do it: give someone else this level or role"
                )
            else:
                message = (
                    f"{who.name} has {len(able)} people for {step}, and all of them may also do"
                    f" {names}. Whoever does that for one item can't do this step for any item, so"
                    " once each has done one, nobody can: give the two steps to different people"
                )
            about = "\n".join([repr(who.key), t["id"]])
            out.append(_gap("approver_alone", "flows", message, who.name, about))
    return out


def needs(doc: Doc, people: Sequence[Person]) -> list[Gap]:
    """`real_person`: each level and role the workflow's steps go to, by performer, approval,
    escalation or a person field's choice, that no real person has. Who only may hold, withdraw,
    repair, reassign or correct is left out: no case waits for them."""
    all_ = _Needs(doc, people)
    for flow in doc["flows"]:
        all_.flow(flow)
    for key, f in (doc.get("fields") or {}).items():
        if f.get("pick_from"):
            all_.picking(key, {"stages": []})
    out = []
    for need in all_.found.values():
        key, name, fits = need.who
        have = sum(fits(p) for p in people)
        if have >= need.count:
            continue
        more = f" and {len(need.uses) - SHOWN} more" if len(need.uses) > SHOWN else ""
        uses = ", ".join(need.uses[:SHOWN]) + more
        lacks = (
            "has no real person"
            if need.count == 1
            else f"needs {need.count} real people and has {have}"
        )
        # `about`: which people, since two teams may share a name, and every use, so one behind
        # the "and 2 more" asks again too
        about = "\n".join([repr(key), *need.uses])
        out.append(_gap("real_person", "people", f"{name} {lacks}: {uses}", name, about))
    return out

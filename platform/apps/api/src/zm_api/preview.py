"""Preview (#42, S2-08) and the preview studio (S3-42): the draft in the client shell, as any
persona, over believable mock data, before anyone publishes it.

`POST /owner/clients/{id}/preview-token` gives an owner a 15-minute read-only token
(`zm_api.context`: kind `preview`). Under it the `/app` reads answer from here instead of the
live release, Operaton and the client's cases:

- `draft_release` compiles the draft exactly as publish would (`publish._compile` and
  `publish.release_values`) into a release row that is never stored, so `GET /app/ui` and the
  forms are what users get after publish. A draft that can't be published can't be previewed (422).
- The token's persona is only the default: the studio's headers (`context.PREVIEW_HEADERS`)
  switch the persona (department levels, each maybe in a region, and roles held, as a person can
  hold several (#528), or "initiator only"), the mock data's seed, and the release (`live`: the
  active one over the same mock data, for before and after), with no new token.
- Cases, tasks, people and their activity come from `preview_mock`: about 40 cases per flow over
  the past year. What the persona sees of them follows the live rules, over the persona's groups
  as `tasks.Person` gives a user's (`_how`): a step is theirs when it is named for them, or when
  nobody holds it yet and one of its candidate groups is theirs; held by someone else it is only
  their team's; their scope (#56) picks the cases; hidden fields stay hidden. A task's id is
  `<step id>~<case code>`.
- KPIs (S3-41) are computed by `kpis.compute`, as live, over the mock cases' stage history.

No Operaton call and no read of a real case happens in preview.
"""

import copy
import hashlib
import json
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from zm_api import (
    auth,
    business_codes,
    case_priority,
    cases,
    holders,
    kpis,
    preview_mock,
    publish,
    reassign,
    releases,
    scope,
    taken,
    takeover,
    tasks,
    team,
)
from zm_api.brand import Brand
from zm_api.context import MAX_SEATS, ClientContext, OwnerCtx, Preview, Seat, owner_router
from zm_api.drafts import NO_DRAFT, OwnedClient
from zm_api.errors import FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.registry import Client
from zm_api.releases import ReleaseRow
from zm_schema import approvals as policy
from zm_schema import picks
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.uniques import code_field

# --- the draft as a release ------------------------------------------------------------------

_COMPILED: OrderedDict[str, tuple[Any, Any]] = OrderedDict()
_COMPILED_MAX = 8  # drafts kept compiled, per API process


def _compiled(slug: str, draft: dict[str, Any], published: list[dict[str, Any]]) -> tuple:
    """`publish._compile`, remembered by the sha256 of its inputs: a preview reads the draft on
    every request, and it rarely changes between them."""
    key = hashlib.sha256(
        json.dumps([slug, draft, published], sort_keys=True, default=str).encode()
    ).hexdigest()
    found = _COMPILED.get(key)
    if found is None:
        found = _COMPILED[key] = publish._compile(slug, draft, published)
        while len(_COMPILED) > _COMPILED_MAX:
            _COMPILED.popitem(last=False)
    _COMPILED.move_to_end(key)
    return found


def build(
    slug: str,
    draft: dict[str, Any],
    published: list[dict[str, Any]] | None = None,
    active: ReleaseRow | None = None,
    version: int = 1,
) -> ReleaseRow:
    """The release publishing `draft` now would record as `version`; `active` itself when the
    draft hasn't changed since it (publish would make no new version), with the draft's brief: it
    is never published alone, and it names people the personas and the rehearsal cast include."""
    wf, compiled = _compiled(slug, draft, published or [])
    if active is not None and active.sha256 == compiled.digest():
        brief = draft.get("brief")
        if brief == active.workflow.get("brief"):
            return active
        return replace(active, workflow={**active.workflow, "brief": brief or {}})
    # a copy: the cached compile's forms and ui must not change with what a reader does to these
    values = copy.deepcopy(publish.release_values(wf, compiled, published or [], version))
    return ReleaseRow(
        version=version,
        deployment_id="preview",
        **values,
        published_by=None,
        published_at=datetime.now(UTC),
        active=False,
        waits=True,  # as `releases.insert_release` records it
    )


async def draft_release(ctx: ClientContext) -> ReleaseRow:
    async with ctx.db.connect() as conn:
        draft = await releases.get_draft(conn)
        if draft is None:
            raise NotFound(NO_DRAFT)
        published = await releases.published_fields(conn)
        active = await releases.active_release(conn)
        version = await releases.next_version(conn)
    return build(ctx.client.slug, draft, published, active, version)


async def live_release(ctx: ClientContext) -> ReleaseRow | None:
    """The active release, for the studio's live side (S3-42)."""
    async with ctx.db.connect() as conn:
        return await releases.active_release(conn)


# --- what a preview shows ----------------------------------------------------------------------


@dataclass(frozen=True)
class View:
    """One preview read: the release shown, the persona and the mock data."""

    slug: str
    release: ReleaseRow
    who: Preview
    data: preview_mock.Dataset

    @property
    def workflow(self) -> Mapping[str, Any]:
        return self.release.workflow

    @property
    def levels(self) -> dict[str, int]:
        return self.who.levels

    @property
    def me(self) -> preview_mock.Person:
        """The mock person the persona is: the first of their first department level; one of
        their own when they hold only roles (#528)."""
        if self.who.seats:
            home = self.who.seats[0]
            return self.data.people[(home.department, home.level)][0]
        name = self.who.label or "Role holder"
        found = uuid5(NAMESPACE_URL, f"zm-preview:{self.slug}:{self.who.seed}:{key(self.who)}")
        return preview_mock.Person(found, name, "", 0)

    @property
    def person(self) -> tasks.Person:
        """The persona as the live rules read a user: their levels, their regions and roles."""
        who = self.who
        regions = {s.department: s.region for s in who.seats if s.region}
        return tasks.Person(self.me.id, self.levels, frozenset(who.roles), regions)


def key(who: Preview) -> str:
    """The persona as `X-Preview-As` names it (`context.parse_persona` reads it back)."""
    if who.initiator:
        return "initiator"
    seats = ",".join(
        f"{s.department}:{s.level}" + (f"@{s.region}" if s.region else "") for s in who.seats
    )
    return seats + "".join(f"+{r}" for r in who.roles)


def _keyed(items: list[dict[str, Any]], wanted: str | None, what: str) -> dict[str, Any] | None:
    """The item of `items` keyed `wanted`; 422 naming `what` when there's none."""
    found = next((x for x in items if x["key"] == wanted), None)
    if found is None and wanted is not None:
        error = FieldError(path=f"/as/{what}", message=f"The release has no such {what}")
        raise UnprocessableContent("The release has no such persona", errors=[error])
    return found


def _role_seats(workflow: Mapping[str, Any], role: Mapping[str, Any]) -> list[Seat]:
    """The membership a role's persona has: the top level of the role's department; none for a
    role outside departments (#528), so its limits show as a role-only person meets them."""
    found = next(
        (d for d in workflow["org"]["departments"] if d["key"] == role.get("department")), None
    )
    if found is None:
        return []
    return [Seat(found["key"], max(lv["n"] for lv in found["levels"]))]


def _regional(workflow: Mapping[str, Any]) -> list[tuple[str, int]]:
    """The department levels a region approver (issue 256) or a person field limited to the case's
    region (issue 508) names: each is a persona per region. An entry for any department in the
    region is met by the first one's first level."""
    first = workflow["org"]["departments"][0]
    picked = {
        (e.get("department", first["key"]), e.get("level", 1))
        for f in workflow.get("fields", {}).values()
        for e in picks.entries(f.get("pick_from"))
        if e.get("region_from")
    }
    return sorted(
        picked
        | {
            (a["department"], a["level"])
            for flow in tasks.flat_flows(workflow)
            for stage in flow["stages"]
            for t in tasks_in(stage_steps(stage))
            for link in (t.get("approval") or {}).get("chain", [])
            for a in [policy.approver(link)]
            if "region_from" in a
        }
    )


def described(workflow: Mapping[str, Any]) -> list[tuple[str, Preview]]:
    """The people the brief says hold several department levels or roles at once (#528): those
    of answered items (or defaults the owner took), with their names, each once."""
    out: dict[Preview, str] = {}
    for item in workflow.get("brief", {}).get("items", []):
        if item.get("state") not in ("answered", "default"):
            continue
        for p in item.get("people", []):
            seats = tuple(
                Seat(m["department"], m["level"], m.get("region")) for m in p.get("memberships", [])
            )
            who = Preview(seats, "", tuple(dict.fromkeys(p.get("roles", []))))
            if who.seats or who.roles:
                out.setdefault(who, p["name"])
    return [(name, who) for who, name in out.items()]


def people_of(workflow: Mapping[str, Any]) -> list[Preview]:
    """Every department level of `workflow`; each level a region approver names, in each region;
    a holder of each role; each person the brief describes as holding several (#528); each
    labelled, no persona twice (the rehearsal cast, #359, is one member per entry)."""
    org = workflow["org"]
    found = [Preview.of(d["key"], lv["n"]) for d in org["departments"] for lv in d["levels"]]
    found += [
        Preview.of(d, n, region=r["key"])
        for d, n in _regional(workflow)
        for r in org.get("regions", [])
    ]
    found += [
        Preview(tuple(_role_seats(workflow, r)), "", (r["key"],)) for r in org.get("roles", [])
    ]
    out: list[Preview] = []
    for p in found + [who for _, who in described(workflow)]:
        try:
            checked = persona(workflow, p)
        except UnprocessableContent:  # a brief person the org no longer fits: validation says so
            continue
        if checked.seats or checked.roles:
            if all((o.seats, o.roles) != (checked.seats, checked.roles) for o in out):
                out.append(checked)
    return out


def personas(workflow: Mapping[str, Any]) -> list[auth.PreviewPersonaOut]:
    """`people_of`, then "Initiator only" (S3-42)."""
    out = [auth.PreviewPersonaOut(key=key(p), label=p.label) for p in people_of(workflow)]
    return [*out, auth.PreviewPersonaOut(key="initiator", label="Initiator only")]


def _unknown(what: str, message: str) -> UnprocessableContent:
    error = FieldError(path=f"/as/{what}", message=message)
    return UnprocessableContent("The release has no such persona", errors=[error])


def role_regions(workflow: Mapping[str, Any], who: Preview) -> dict[str, str]:
    """The region a test person holds each role that sees by region (#510) for: that of a
    department level they hold, else the org's first, so the role shows them some cases. A
    persona has no region of its own per role; a rehearsal member's is changed in People."""
    org = workflow["org"]
    regions = [r["key"] for r in org.get("regions") or []]
    if not regions:
        return {}
    region = next((s.region for s in who.seats if s.region), regions[0])
    return {
        r["key"]: region
        for r in org.get("roles") or []
        if r["key"] in who.roles and "region_from" in (r.get("sees") or {})
    }


def persona(workflow: Mapping[str, Any], who: Preview) -> Preview:
    """`who` checked against the release, named as the banner shows it ("Legal L2 · West",
    "Legal L3 + Design L3", "CFO (Finance L2)", "CFO"; a person the brief describes by their
    name first); "initiator only" takes the first flow's starter group. 422 for a department,
    level, region or role the release doesn't have, or a department listed twice."""
    if who.initiator:
        flows = tasks.flat_flows(workflow)
        if not flows:
            raise UnprocessableContent("The release has no flow to start")
        department, level = preview_mock._starter_groups(workflow, flows[0])[0]
        return replace(who, seats=(Seat(department, level),), roles=(), label="Initiator only")
    org = workflow["org"]
    if not who.seats and not who.roles:
        raise _unknown("department", "The persona holds no department level or role")
    names, seen = [], set()
    for seat in who.seats:
        found = _keyed(org["departments"], seat.department, "department")
        assert found is not None
        if seat.level not in {lv["n"] for lv in found["levels"]}:
            raise _unknown("level", "The department has no such level")
        if seat.department in seen:
            raise _unknown("department", "A department is listed twice")
        seen.add(seat.department)
        name = f"{found['name']} L{seat.level}"
        if region := _keyed(org.get("regions", []), seat.region, "region"):
            name += f" · {region['name']}"
        names.append(name)
    roles = [_keyed(org.get("roles", []), r, "role") for r in dict.fromkeys(who.roles)]
    held = " + ".join(names)
    role_names = " + ".join(r["name"] for r in roles if r)
    label = f"{role_names} ({held})" if role_names and held else role_names or held
    found_who = replace(who, roles=tuple(r["key"] for r in roles if r))
    for name, p in described(workflow):
        if (p.seats, p.roles) == (found_who.seats, found_who.roles):
            label = f"{name} ({label})"
            break
    return replace(found_who, label=label)


def view_of(slug: str, release: ReleaseRow, who: Preview, now: datetime | None = None) -> View:
    """The preview of `release` as `who` (checked, `persona`), over its mock data of the day."""
    day = (now or datetime.now(UTC)).date()
    data = preview_mock.dataset(slug, release.workflow, who.seed, day)
    view = View(slug, release, persona(release.workflow, who), data)
    if who.step and (case := _opened_at(view, who.step)) is not None:
        return replace(view, data=replace(data, cases=[case, *data.cases]))
    return view


TRIES = 12
"""Made-up cases looked at for one whose step is the persona's: a region or the person who started
it may decide whose it is."""


def _opened_at(view: View, step: str) -> preview_mock.MockCase | None:
    """A made-up case with `step` open (issue 740): held by the persona when it can be theirs, else
    one they see as their team's; None when they never see that step."""
    seen = None
    for n in range(TRIES):
        case = preview_mock.with_step(view.slug, view.workflow, view.who.seed, view.data, step, n)
        if case is None:
            return None
        flow = _flows(view)[case.flow]
        task = next(t for t in case.open if t.step["id"] == step)
        does = task.step.get("performer") or task.step["approver"]
        starters = tasks.starter_groups(view.workflow, flow)
        started = does.get("initiator") and starters & view.person.groups
        if started:
            case.initiator = view.me
        # named by a field or by who is whose manager: it can be them
        picked = not task.groups and {"from_field", "people_from_field", "manager_of"} & does.keys()
        if started or (not view.who.initiator and (picked or task.groups & view.person.groups)):
            mine = replace(task, assignee=view.me)
            case.open = [mine if t is task else t for t in case.open]
            return case
        if seen is None and _how(view, flow, case, task) is not None:
            seen = case
    return seen


async def open_view(ctx: ClientContext, who: Preview, now: datetime | None = None) -> View:
    """The view a preview read answers from. The draft is compiled even for the live side, so a
    draft that can't be published refuses every preview read (422), as before the studio."""
    release = await draft_release(ctx)
    if who.live:
        live = await live_release(ctx)
        if live is None:
            raise NotFound("Nothing has been published yet")
        release = live
    return view_of(ctx.client.slug, release, who, now)


def me(client: Client, view: View) -> auth.Me:
    """`GET /app/me` under a preview: the persona's mock person and the studio's state."""
    who, person = view.who, view.me
    ui = view.release.ui or {}
    return auth.Me(
        id=person.id,
        email="",
        name=person.name,
        is_client_admin=False,
        client=auth.ClientInfo(slug=client.slug, name=client.name),
        memberships=[
            auth.Membership(department=s.department, level=s.level, scope="own", region=s.region)
            for s in who.seats
        ],
        preferences=auth.Preferences(),
        preview=True,
        preview_as=auth.PreviewStudioOut(
            persona=key(who),
            role=who.label,
            personas=personas(view.workflow),
            release="live" if who.live else "draft",
            seed=who.seed,
            placeholder_brand=Brand.model_validate(ui.get("brand") or {}).logo is None,
        ),
    )


# --- who sees what (pure) ----------------------------------------------------------------------

How = Literal["mine", "take", "team"]


def _how(
    view: View, flow: Mapping[str, Any], case: preview_mock.MockCase, task: preview_mock.MockTask
) -> How | None:
    """How the persona meets an open step, as live: `mine` when it is named for them, or nobody
    holds it yet and one of its candidate groups is theirs; else as the flow's policy says (issue
    501): `take` when it names them and nobody holds it, `team` when it only shows it to them.
    With no policy, at level 2+, `team` when its group is one of their department's levels or
    someone of their department holds it (#250); else not at all. "Initiator only" has the
    steps that go back to them in the cases they started."""
    me, holder = view.me, task.assignee
    if view.who.initiator:
        theirs = task.step.get("performer", {}).get("initiator") and holder == me
        return "mine" if theirs else None
    person = view.person
    if holder == me or (holder is None and task.groups & person.groups):
        return "mine"
    standing = None
    if flow.get("reassign"):
        standing = reassign.standing(
            view.workflow,
            flow,
            task.step["id"],
            person.levels,
            person.roles,
            None if holder is None else {holder.department: holder.level},
            takeover.Facts(case.values, holdings(view)),
        )
    if standing == "refused":
        return None
    if standing is not None:
        return "take" if standing == "takes" and holder is None else "team"
    if view.who.top < 2:
        return None
    if task.groups & tasks.team_groups(view.workflow, person):
        return "team"
    leads = {s.department for s in view.who.seats if s.level >= 2}
    return "team" if holder is not None and holder.department in leads else None


@dataclass(frozen=True)
class _Seen:
    case: preview_mock.MockCase
    row: cases.CaseRow
    tasks: list[tuple[preview_mock.MockTask, cases.OpenTask]]
    mine: frozenset[str] = frozenset()
    """The ids of those in the persona's own inbox."""


def _flows(view: View) -> dict[str, dict[str, Any]]:
    return {f["key"]: f for f in tasks.flat_flows(view.workflow)}


def _admits(view: View, seen: _Seen) -> bool:
    """The case's in the persona's scope (#56), as live: `own` those they started, submitted in
    or hold a step of, or can act on; `department` adds those that reached their department."""
    case = seen.case
    if view.who.initiator:
        return case.initiator.id == view.me.id
    held = holdings(view)
    sc = scope.scope_of(view.workflow, view.levels, False, held)
    if sc == "all" or view.me.id in case.involved or seen.mine:
        return True
    if scope.role_admits(view.workflow, held, case.values):  # #510
        return True
    wide = {d for d, s in scope.level_scopes(view.workflow, view.levels).items() if s != "own"}
    return sc == "department" and bool(wide & scope.reached(case.stages))


def holdings(view: View) -> scope.Holdings:
    """The persona's roles (#510), a regional one held for its region."""
    regions = role_regions(view.workflow, view.who)
    return scope.holdings_of((r, regions.get(r)) for r in view.who.roles)


def _seen(view: View) -> list[_Seen]:
    """Every mock case the persona's scope admits (newest first), with the open steps they see."""
    flows = _flows(view)
    out = []
    for case in view.data.cases:
        flow = flows.get(case.flow)
        if flow is None:  # a flow the other side (draft or live) has and this one hasn't
            continue
        start = view.release.forms.get(f"start:{case.flow}")
        paged = cases.page_fields(view.release.ui, view.workflow, case.flow)
        searched = cases.unique_fields(view.workflow, case.flow)
        may_see, hidden = cases.row_fields(
            start, view.workflow, view.levels, paged, searched=searched
        )
        unseen = cases.unseen_fields(start, view.workflow, view.levels)
        later = _not_yet(view, flow, case)
        may_see -= later
        rule = case_priority.rating(view.workflow, case.flow)
        shown = {k: v for k, v in case.values.items() if k in may_see}
        open_tasks = []
        mine = set()
        for t in case.open:
            how = _how(view, flow, case, t)
            if how == "mine":
                mine.add(t.id)
            if how is not None:
                holder = None if t.assignee is None else str(t.assignee.id)
                name = t.step.get("name", t.step["id"])
                task = cases.OpenTask(t.id, name, t.stage, holder, how != "team")
                open_tasks.append((t, task))
        given = {x.department: x for x in case.statuses}  # the last of each (issue 465)
        main = given.get(None)
        row = cases.CaseRow(
            code=case.code,
            flow=case.flow,
            title=cases.title(view.workflow, flow, shown) or case.code,
            status=case.status,
            stages=case.stages,
            fields=shown,
            open_tasks=len(case.open),
            my_tasks=len(mine),
            created_at=case.created_at,
            release_version=view.release.version,
            status_key=main and main.key,
            status_label=main and main.label,
            statuses=[
                cases.DepartmentStatus(d["key"], d["name"], own.key, own.label)
                for d in view.workflow["org"]["departments"]
                if (own := given.get(d["key"])) is not None
            ],
            hidden=hidden,
            holders=_holders(view, flow, case, unseen),
            priority=rule and rule.by_rule({k: case.values[k] for k in case.values.keys() - later}),
            business_code=business_codes.shown(view.workflow, case.flow, shown),
        )
        seen = _Seen(case, row, open_tasks, frozenset(mine))
        if _admits(view, seen):
            out.append(seen)
    return out


def _holders(
    view: View, flow: Mapping[str, Any], case: preview_mock.MockCase, unseen: set[str]
) -> list[holders.Holder]:
    """Who holds the mock case's open steps, by the live rule (issue 460)."""
    steps = [_open_step(case, t) for t in case.open]
    return holders.of_case(
        view.workflow, flow, steps, unseen, _names(case), _supervised(view, flow, case)
    )


def _supervised(
    view: View, flow: Mapping[str, Any], case: preview_mock.MockCase
) -> set[holders.OpenStep]:
    """The open steps the persona may reassign, as `holders.supervised` has them (issue 712)."""
    facts, me = takeover.Facts(case.values, holdings(view)), view.person
    return {
        _open_step(case, t)
        for t in case.open
        if reassign.may_reassign(
            view.workflow,
            flow,
            t.step["id"],
            me.levels,
            me.roles,
            None if t.assignee is None else {t.assignee.department: t.assignee.level},
            facts,
        )
    }


def _names(case: preview_mock.MockCase) -> dict[str, str]:
    return {str(t.assignee.id): t.assignee.name for t in case.open if t.assignee is not None}


def _open_step(case: preview_mock.MockCase, t: preview_mock.MockTask) -> holders.OpenStep:
    holder = None if t.assignee is None else str(t.assignee.id)
    return holders.OpenStep(case.code, t.step["id"], holder, tuple(sorted(t.groups)))


def _asked(view: View, flow: Mapping[str, Any], case: preview_mock.MockCase) -> set[str]:
    """The fields of the forms the mock case was filled in on: the flow's start form and the steps
    it submitted. It has a value for every field of the draft, other flows' included."""
    done = {e.task for e in case.events if e.kind == "submitted"}
    keys = [flow["start"]["form"]]
    keys += [f for t in tasks._flow_tasks(flow) for at, f in policy.step_forms(t) if at in done]
    return {f for k in keys for f in cases.form_fields(view.workflow, k)}


def _not_yet(view: View, flow: Mapping[str, Any], case: preview_mock.MockCase) -> set[str]:
    """The fields only steps the mock case hasn't submitted fill, a broadcast's among them: a live
    one has none of these yet (issue 462)."""
    steps = [*tasks._flow_tasks(flow), *(b["step"] for b in flow.get("broadcasts") or [])]
    forms = {k for t in steps for k in policy.forms_of(t)}
    every = {f for k in forms for f in cases.form_fields(view.workflow, k)}
    return every - _asked(view, flow, case)


def list_cases(
    view: View,
    flow: str | None,
    status: str | None,
    status_key: str | None = None,
    status_of: str | None = None,
) -> list[cases.CaseRow]:
    def given(r: cases.CaseRow) -> set[str | None]:
        if status_of is None:
            return {r.status_key}
        return {s.key for s in r.statuses if status_of in ("*", s.department)}

    return [
        s.row
        for s in _seen(view)
        if flow in (None, s.row.flow)
        and status in (None, s.row.status)
        and (status_key is None or status_key in given(s.row))
    ]


def get_case(view: View, code: str) -> cases.CaseDetail:
    seen = _seen(view)
    found = next((s for s in seen if s.row.code == code), None)
    if found is None:  # by its business code, as the live app does (issue 482)
        doc = view.workflow
        named = [
            s
            for s in seen
            if s.row.business_code  # which is None for a field they may not see
            and business_codes.names(
                doc, s.row.flow, s.case.values.get(code_field(doc, s.row.flow) or ""), code
            )
        ]
        found = named[0] if len(named) == 1 else None
    if found is None:
        raise NotFound("No such case")
    start = view.release.forms.get(f"start:{found.row.flow}")
    defs = view.workflow.get("fields", {})
    visible = tasks.visible_form(start, view.levels) if start else None
    flow = _flows(view)[found.row.flow]
    unseen = cases.unseen_fields(start, view.workflow, view.levels)
    asked = _asked(view, flow, found.case) - unseen
    filled = {k: v for k, v in found.case.values.items() if k in asked}
    done = {e.task for e in found.case.events if e.kind == "submitted"}
    steps = cases.step_forms(view.workflow, flow, view.release.forms, view.levels, (), done)
    names = _names(found.case)
    known = _supervised(view, flow, found.case)
    lines = [
        holders.line_of(
            view.workflow, flow, _open_step(found.case, t), _item(found.row, t), unseen, names,
            view.levels, known,
        )
        for t in found.case.open
    ]  # fmt: skip
    held_by = {s.id: s.holder.user_id for s in lines}
    return cases.CaseDetail(
        row=found.row,
        sections=cases.sections(visible, filled, defs, defs, steps=steps) if visible else [],
        open_tasks=[replace(task, assignee=held_by[task.id]) for _, task in found.tasks],
        open_steps=lines,
        events=found.case.events,
    )


def _item(row: cases.CaseRow, mock: preview_mock.MockTask) -> tasks.TaskItem:
    return tasks.TaskItem(
        id=mock.id,
        name=mock.step.get("name", mock.step["id"]),
        flow=row.flow,
        case_code=row.code,
        stage=mock.stage,
        created=mock.created,
        assignee=None if mock.assignee is None else str(mock.assignee.id),
        form_key=f"zm:{mock.step['id']}",
        due=mock.due,
        assignee_name=None if mock.assignee is None else mock.assignee.name,
        priority=case_priority.for_step(row.priority, 50, sets_own=bool(mock.step.get("priority"))),
        business_code=row.business_code,
        decision="__appr_" in mock.step["id"] or len(mock.step.get("outcomes") or []) > 1,
        on_hold=row.on_hold,
    )


def list_tasks(
    view: View, scope: Literal["mine", "team"], flow: str | None, case: str | None
) -> list[tasks.TaskItem]:
    if scope == "team" and not team.leads(view.workflow, view.person):
        raise Forbidden(tasks.NO_TEAM)
    return [
        _item(s.row, mock)
        for s in _seen(view)
        if s.row.status == "open" and flow in (None, s.row.flow) and case in (None, s.row.code)
        for mock, task in s.tasks
        if scope == "team" or task.id in s.mine
    ]


def taken_steps(view: View, case: str | None) -> list[taken.Taken]:
    """As `taken.find` on one made-up case (issue 500): a step of the persona's
    groups that someone else holds. Nothing changed hands on it, so nobody is a previous holder."""
    flows = _flows(view)
    hidden = tasks.hidden_fields(view.workflow, view.levels)
    out = []
    for s in _seen(view):
        flow = flows[s.row.flow]
        if s.row.code != case or "group" not in taken.visible_to(flow):
            continue
        for t in s.case.open:
            if t.assignee is None or t.assignee == view.me or not t.groups & view.person.groups:
                continue
            i = _item(s.row, t)
            secret = _open_step(s.case, t) not in _supervised(
                view, flow, s.case
            ) and holders.is_secret(view.workflow, flow, t.step["id"], hidden)
            who = None if secret else i.assignee_name
            out.append(taken.Taken(i.id, i.name, None, i.case_code, i.flow, i.stage, who))
    return out


def open_task(view: View, task_id: str) -> tuple[tasks.TaskView, dict]:
    """A mock task as `tasks.open_task` gives a real one, and the values it shows (those of its
    own case). Never editable: a preview can't submit. A bare step id opens the newest case's."""
    for s in _seen(view):
        # as live, a step someone holds can still be read by its own group: no list has it
        theirs = [t for t in s.case.open if t.groups & view.person.groups]
        known = [*(m for m, _ in s.tasks), *theirs]
        found = next((m for m in known if task_id in (m.id, m.step["id"])), None)
        if found is None:
            continue
        step = found.step["id"]
        if step not in view.release.forms:
            raise NotFound("This task has no form in its release")
        form = tasks.visible_form(view.release.forms[step], view.levels)
        if asks := form["schema"].get("x-zm-documents-from"):  # issue 557
            form = tasks.with_documents(form, s.case.values.get(asks["field"]))
        case = tasks.Case(
            id=uuid5(NAMESPACE_URL, f"zm-preview:{s.row.code}"),
            code=s.row.code,
            flow=s.row.flow,
            release_version=view.release.version,
            process_instance_id="preview",
            created_at=s.row.created_at,
        )
        me = view.person
        hidden = tasks.hidden_fields(view.workflow, me.levels)
        shown = [f for f in form["schema"].get("x-zm-show", []) if f not in hidden]
        item = _item(s.row, found)
        task_view = tasks.TaskView(item, {}, case, view.release, me, False, step, form)
        return task_view, {f: s.case.values[f] for f in shown if f in s.case.values}
    raise NotFound("No such task")


def kpi_facts(view: View) -> kpis.Facts:
    """The mock cases' stage history (S3-41), which `kpis.compute` reads as it reads a client's."""
    return view.data.facts


def seen_codes(view: View) -> frozenset[str]:
    """The mock cases the persona's scope admits, as its case list shows them."""
    return frozenset(s.row.code for s in _seen(view))


# --- API: POST /owner/clients/{client_id}/preview-token ----------------------------------------


class PreviewMembershipIn(BaseModel):
    department: str
    level: int
    region: str | None = None


class PreviewAs(BaseModel):
    department: str | None = None
    """With `level`: one department level, as before a persona could hold several; else
    `memberships`."""
    level: int | None = None
    memberships: list[PreviewMembershipIn] = Field([], max_length=MAX_SEATS)
    """The department levels the persona holds, one per department."""
    roles: list[str] = Field([], max_length=MAX_SEATS)
    """Keys of the draft's `org.roles` the persona holds."""

    def persona(self) -> Preview:
        seats = [Seat(m.department, m.level, m.region) for m in self.memberships]
        if self.department is not None or self.level is not None:
            seats.insert(0, Seat(self.department or "", self.level or 0))
        return Preview(tuple(seats), "", tuple(self.roles))


class PreviewIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    role: PreviewAs = Field(alias="as")
    """The persona to see the draft as: department levels of the draft and roles it has."""
    renew: bool = False
    """For a preview that is open: a draft that can't be drawn just now gets a token all the same,
    so the last good page stays until the next good edit (issue 740). Every read checks the
    persona against the draft anyway."""


routes = owner_router()


@routes.post("/clients/{client_id}/preview-token")
async def preview_token(
    client_id: UUID, body: PreviewIn, ctx: OwnedClient, owner: OwnerCtx
) -> auth.TokenOut:
    """A 15-minute read-only token for the client app, showing the client's draft as one persona
    (the default: the studio switches it per read), with all its department levels and roles,
    over mock cases; 422 when the draft can't be published yet or has no such persona."""
    asked = body.role.persona()
    try:
        who = persona((await draft_release(ctx)).workflow, asked)
    except UnprocessableContent:
        if not body.renew or not (asked.seats or asked.roles):
            raise
        who = replace(asked, label=key(asked))
    return auth.preview_token(owner.owner_id, ctx.client.slug, who)


@routes.get("/clients/{client_id}/preview/personas")
async def preview_personas(
    client_id: UUID, ctx: OwnedClient, screen: str | None = None
) -> list[auth.PreviewPersonaOut]:
    """Whom the draft can be previewed as, by `X-Preview-As` or the client app's `?as=` (S3-42);
    422 when the draft can't be published yet. With a `screen` (issue 740), the one who sees it
    comes first: a link made while the draft couldn't be drawn names nobody."""
    doc = (await draft_release(ctx)).workflow
    found = personas(doc)
    if screen is None:
        return found
    from zm_api import screens  # it draws previews

    first = screens.persona_for(doc, screens.find(doc, screen))
    return sorted(found, key=lambda p: p.key != first)

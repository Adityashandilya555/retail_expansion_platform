"""Preview (#42, S2-08) and the preview studio (S3-42): the draft in the client shell, as any
persona, over believable mock data, before anyone publishes it.

`POST /owner/clients/{id}/preview-token` gives an owner a 15-minute read-only token
(`zm_api.context`: kind `preview`). Under it the `/app` reads answer from here instead of the
live release, Operaton and the client's cases:

- `draft_release` compiles the draft exactly as publish would (`publish._compile` and
  `publish.release_values`) into a release row that is never stored, so `GET /app/ui` and the
  forms are what users get after publish. A draft that can't be published can't be previewed (422).
- The token's role is only the default persona: the studio's headers (`context.PREVIEW_HEADERS`)
  switch the persona (a department level, in a region and holding a role when the release has
  them, or "initiator only"), the mock data's seed, and the release (`live`: the active one over
  the same mock data, for before and after), with no new token.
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

from zm_api import auth, cases, kpis, preview_mock, publish, releases, scope, tasks
from zm_api.brand import Brand
from zm_api.context import ClientContext, OwnerCtx, Preview, owner_router
from zm_api.drafts import NO_DRAFT, OwnedClient
from zm_api.errors import FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.registry import Client
from zm_api.releases import ReleaseRow
from zm_schema import approvals as policy
from zm_schema import picks
from zm_schema.blocks import stage_steps, tasks_in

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
    draft hasn't changed since it (publish would make no new version)."""
    wf, compiled = _compiled(slug, draft, published or [])
    if active is not None and active.sha256 == compiled.digest():
        return active
    # a copy: the cached compile's forms and ui must not change with what a reader does to these
    values = copy.deepcopy(publish.release_values(wf, compiled, published or [], version))
    return ReleaseRow(
        version=version,
        deployment_id="preview",
        **values,
        published_by=None,
        published_at=datetime.now(UTC),
        active=False,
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
        return {self.who.department: self.who.level}

    @property
    def me(self) -> preview_mock.Person:
        """The mock person the persona is: the first of their department and level."""
        return self.data.people[(self.who.department, self.who.level)][0]

    @property
    def person(self) -> tasks.Person:
        """The persona as the live rules read a user: their level, its region and their role."""
        who = self.who
        roles = frozenset({who.role} if who.role else ())
        regions = {who.department: who.region} if who.region else {}
        return tasks.Person(self.me.id, self.levels, roles, regions)


def key(who: Preview) -> str:
    """The persona as `X-Preview-As` names it."""
    if who.initiator:
        return "initiator"
    region = f"@{who.region}" if who.region else ""
    return f"{who.department}:{who.level}{region}" + (f"+{who.role}" if who.role else "")


def _keyed(items: list[dict[str, Any]], wanted: str | None, what: str) -> dict[str, Any] | None:
    """The item of `items` keyed `wanted`; 422 naming `what` when there's none."""
    found = next((x for x in items if x["key"] == wanted), None)
    if found is None and wanted is not None:
        error = FieldError(path=f"/as/{what}", message=f"The release has no such {what}")
        raise UnprocessableContent("The release has no such persona", errors=[error])
    return found


def _role_home(workflow: Mapping[str, Any], role: Mapping[str, Any]) -> tuple[str, int]:
    """The membership a role's persona has: the role's department, else that of the first stage
    with a step for the role, else the first department, at its top level."""
    home = role.get("department") or next(
        (
            stage["department"]
            for flow in tasks.flat_flows(workflow)
            for stage in flow["stages"]
            for t in tasks_in(stage_steps(stage))
            if t["performer"].get("role") == role["key"]
        ),
        workflow["org"]["departments"][0]["key"],
    )
    found = next(d for d in workflow["org"]["departments"] if d["key"] == home)
    return home, max(lv["n"] for lv in found["levels"])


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


def people_of(workflow: Mapping[str, Any]) -> list[Preview]:
    """Every department level of `workflow`; each level a region approver names, in each region;
    a holder of each role, each labelled (the rehearsal cast, #359, is one member per entry)."""
    org = workflow["org"]
    found = [Preview(d["key"], lv["n"], "") for d in org["departments"] for lv in d["levels"]]
    found += [
        Preview(d, n, "", region=r["key"])
        for d, n in _regional(workflow)
        for r in org.get("regions", [])
    ]
    found += [Preview(*_role_home(workflow, r), "", role=r["key"]) for r in org.get("roles", [])]
    return [persona(workflow, p) for p in found]


def personas(workflow: Mapping[str, Any]) -> list[auth.PreviewPersonaOut]:
    """`people_of`, then "Initiator only" (S3-42)."""
    out = [auth.PreviewPersonaOut(key=key(p), label=p.label) for p in people_of(workflow)]
    return [*out, auth.PreviewPersonaOut(key="initiator", label="Initiator only")]


def persona(workflow: Mapping[str, Any], who: Preview) -> Preview:
    """`who` checked against the release, named as the banner shows it ("Legal L2 · West", "CFO
    (Finance L2)"); "initiator only" takes the first flow's starter group. 422 for a department,
    level, region or role the release doesn't have."""
    if who.initiator:
        flows = tasks.flat_flows(workflow)
        if not flows:
            raise UnprocessableContent("The release has no flow to start")
        department, level = preview_mock._starter_groups(workflow, flows[0])[0]
        return replace(who, department=department, level=level, label="Initiator only")
    org = workflow["org"]
    found = _keyed(org["departments"], who.department, "department")
    assert found is not None
    if who.level not in {lv["n"] for lv in found["levels"]}:
        error = FieldError(path="/as/level", message="The department has no such level")
        raise UnprocessableContent("The release has no such persona", errors=[error])
    label = f"{found['name']} L{who.level}"
    if region := _keyed(org.get("regions", []), who.region, "region"):
        label += f" · {region['name']}"
    if role := _keyed(org.get("roles", []), who.role, "role"):
        label = f"{role['name']} ({label})"
    return replace(who, label=label)


def view_of(slug: str, release: ReleaseRow, who: Preview, now: datetime | None = None) -> View:
    """The preview of `release` as `who` (checked, `persona`), over its mock data of the day."""
    day = (now or datetime.now(UTC)).date()
    data = preview_mock.dataset(slug, release.workflow, who.seed, day)
    return View(slug, release, persona(release.workflow, who), data)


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
            auth.Membership(
                department=who.department, level=who.level, scope="own", region=who.region
            )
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

How = Literal["mine", "team"]


def _how(view: View, task: preview_mock.MockTask) -> How | None:
    """How the persona meets an open step, as live: `mine` when it is named for them, or nobody
    holds it yet and one of its candidate groups is theirs; at level 2+, `team` when its group is
    one of their department's levels or someone of their department holds it (#250); else not
    at all. "Initiator only" has the steps that go back to them in the cases they started."""
    me, holder = view.me, task.assignee
    if view.who.initiator:
        theirs = task.step.get("performer", {}).get("initiator") and holder == me
        return "mine" if theirs else None
    person = view.person
    if holder == me or (holder is None and task.groups & person.groups):
        return "mine"
    if view.who.level < 2:
        return None
    if task.groups & tasks.team_groups(view.workflow, person):
        return "team"
    return "team" if holder is not None and holder.department == view.who.department else None


@dataclass(frozen=True)
class _Seen:
    case: preview_mock.MockCase
    row: cases.CaseRow
    tasks: list[tuple[preview_mock.MockTask, cases.OpenTask]]


def _flows(view: View) -> dict[str, dict[str, Any]]:
    return {f["key"]: f for f in tasks.flat_flows(view.workflow)}


def _admits(view: View, seen: _Seen) -> bool:
    """The case's in the persona's scope (#56), as live: `own` those they started, submitted in
    or hold a step of, or can act on; `department` adds those that reached their department."""
    case = seen.case
    if view.who.initiator:
        return case.initiator.id == view.me.id
    sc = scope.scope_of(view.workflow, view.levels, admin=False)
    if sc == "all" or view.me.id in case.involved or any(t.can_act for _, t in seen.tasks):
        return True
    return sc == "department" and view.who.department in scope.reached(case.stages)


def _seen(view: View) -> list[_Seen]:
    """Every mock case the persona's scope admits (newest first), with the open steps they see."""
    flows = _flows(view)
    out = []
    for case in view.data.cases:
        flow = flows.get(case.flow)
        if flow is None:  # a flow the other side (draft or live) has and this one hasn't
            continue
        start = view.release.forms.get(f"start:{case.flow}")
        shown = cases.masked_start_values(start, case.values, view.levels)
        open_tasks = []
        for t in case.open:
            how = _how(view, t)
            if how is not None:
                holder = None if t.assignee is None else str(t.assignee.id)
                name = t.step.get("name", t.step["id"])
                task = cases.OpenTask(t.id, name, t.stage, holder, how == "mine")
                open_tasks.append((t, task))
        row = cases.CaseRow(
            code=case.code,
            flow=case.flow,
            title=cases.title(view.workflow, flow, shown) or case.code,
            status=case.status,
            stages=case.stages,
            fields=shown,
            open_tasks=len(case.open),
            my_tasks=sum(task.can_act for _, task in open_tasks),
            created_at=case.created_at,
            release_version=view.release.version,
        )
        seen = _Seen(case, row, open_tasks)
        if _admits(view, seen):
            out.append(seen)
    return out


def list_cases(view: View, flow: str | None, status: str | None) -> list[cases.CaseRow]:
    return [
        s.row for s in _seen(view) if flow in (None, s.row.flow) and status in (None, s.row.status)
    ]


def get_case(view: View, code: str) -> cases.CaseDetail:
    found = next((s for s in _seen(view) if s.row.code == code), None)
    if found is None:
        raise NotFound("No such case")
    start = view.release.forms.get(f"start:{found.row.flow}")
    defs = view.workflow.get("fields", {})
    visible = tasks.visible_form(start, view.levels) if start else None
    return cases.CaseDetail(
        row=found.row,
        sections=cases.sections(visible, found.row.fields, defs, defs) if visible else [],
        open_tasks=[task for _, task in found.tasks],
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
    )


def list_tasks(
    view: View, scope: Literal["mine", "team"], flow: str | None, case: str | None
) -> list[tasks.TaskItem]:
    if scope == "team" and view.who.level < 2:
        raise Forbidden("Team tasks are for level 2 and above")
    return [
        _item(s.row, mock)
        for s in _seen(view)
        if s.row.status == "open" and flow in (None, s.row.flow) and case in (None, s.row.code)
        for mock, task in s.tasks
        if scope == "team" or task.can_act
    ]


def open_task(view: View, task_id: str) -> tuple[tasks.TaskView, dict]:
    """A mock task as `tasks.open_task` gives a real one, and the values it shows (those of its
    own case). Never editable: a preview can't submit. A bare step id opens the newest case's."""
    for s in _seen(view):
        found = next((m for m, _ in s.tasks if task_id in (m.id, m.step["id"])), None)
        if found is None:
            continue
        step = found.step["id"]
        if step not in view.release.forms:
            raise NotFound("This task has no form in its release")
        form = tasks.visible_form(view.release.forms[step], view.levels)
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


class PreviewAs(BaseModel):
    department: str
    level: int


class PreviewIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    role: PreviewAs = Field(alias="as")
    """The role to see the draft as: one of the draft's departments and one of its levels."""


routes = owner_router()


@routes.post("/clients/{client_id}/preview-token")
async def preview_token(
    client_id: UUID, body: PreviewIn, ctx: OwnedClient, owner: OwnerCtx
) -> auth.TokenOut:
    """A 15-minute read-only token for the client app, showing the client's draft as one role
    (the default persona: the studio switches it per read) over mock cases; 422 when the draft
    can't be published yet or has no such role."""
    release = await draft_release(ctx)
    departments = {d["key"]: d for d in release.workflow["org"]["departments"]}
    department = departments.get(body.role.department)
    if department is None:
        error = FieldError(path="/as/department", message="The draft has no such department")
        raise UnprocessableContent("The draft has no such role", errors=[error])
    if body.role.level not in {lv["n"] for lv in department["levels"]}:
        error = FieldError(path="/as/level", message="The department has no such level")
        raise UnprocessableContent("The draft has no such role", errors=[error])
    label = f"{department['name']} L{body.role.level}"
    role = Preview(body.role.department, body.role.level, label)
    return auth.preview_token(owner.owner_id, ctx.client.slug, role)


@routes.get("/clients/{client_id}/preview/personas")
async def preview_personas(client_id: UUID, ctx: OwnedClient) -> list[auth.PreviewPersonaOut]:
    """Whom the draft can be previewed as, by `X-Preview-As` or the client app's `?as=` (S3-42);
    422 when the draft can't be published yet."""
    return personas((await draft_release(ctx)).workflow)

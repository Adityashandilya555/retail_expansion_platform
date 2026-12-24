"""`GET /app/ui` (#27): the active release's screens for the signed-in user.

The shell draws whatever this returns, so department filtering happens here, before the browser
sees anything (§16). A nav item is sent when its `visible_to` admits the user
(`zm_schema.audience`, #56): `"*"`, one of their departments, or `"<dept>:<n>"` at level n or
above. A page is sent when a nav item the user can see points at it, or when no nav item points
at it at all (`case` pages, pages only linked to), and, if it has a `visible_to` of its own, that
admits them too; a nav item to a page they can't open isn't sent either.

Each flow carries its start form (#170) when `tasks.start_case` would let the user start it (the
same `tasks.startable_flow` rule), as it validates it; it is read from the release's forms, so a
release published before #170 gets it too.
"""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from zm_api import archives, cases, junk, preview, releases, tasks, uniques
from zm_api.brand import SESSION_TTL, BrandOut, brand_out
from zm_api.context import ClientCtx, Preview, Viewer, client_router
from zm_api.errors import Forbidden, NotFound
from zm_api.releases import ReleaseRow
from zm_api.tasks_routes import FormOut
from zm_schema import WorkflowV1, audience, flat_stage_models, flat_stages, group_id
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.locale import flow_icon, locale_of, plural_label, timezone_of
from zm_schema.models import Apps, NavItem, Page, after_any, after_key, after_keys, after_step
from zm_schema.semantics import stage_tasks
from zm_schema.uniques import rules_for
from zm_schema.versioning import upgrade


class UiClient(BaseModel):
    name: str
    theme: str
    """Theme preset key (D19), e.g. `quartz`."""
    accent: str | None
    """The client's default accent; null = the preset's own. A user's own choice wins."""
    brand: BrandOut | None = None
    """Its logo, mark and images behind links signed for the session (S3-39)."""


class UiRelease(BaseModel):
    version: int


class UiTrigger(BaseModel):
    stages: list[str]
    """The stage; for a sub-flow its last ones, all of them needed."""
    step: str | None = None
    """The one step of the stage that is waited for, by name; null: all of it."""


class UiAnyTrigger(BaseModel):
    """Several stages or steps, of which some are enough (issue 547)."""

    at_least: int
    any: list[UiTrigger]


class UiStage(BaseModel):
    key: str
    name: str
    department: str
    sla_days: int | None = None
    """Days a case may spend in the stage before it shows as overdue (S2-29)."""
    after: list[str] = []
    """Stage keys that must finish first (the flow map's arrows, #53)."""
    milestones: dict[str, str] | None = None
    """#409: of those, the stages it waits on for one step only: stage key -> the step's name;
    null: none."""
    any_of: list[UiAnyTrigger] | None = None
    """Issue 547: those of `after` of which only some are needed; null: it needs them all."""
    via: str | None = None
    """The sub-flow use holding the stage, or None (S3-54)."""
    via_name: str | None = None
    """That sub-flow's name: the group label over its stages."""
    short: str | None = None
    """A short name for tight places (S3-40); null: the name."""
    icon: str | None = None
    """A Lucide icon name (S3-40); null: a generic icon."""


class UiOption(BaseModel):
    id: str
    label: str


class UiField(BaseModel):
    key: str
    label: str
    type: str
    options: list[UiOption] | None = None
    """select, multi_select: the fixed options, so a value reads as its label for anyone, not
    only those who may start the flow (issue 346)."""
    unit: str | None = None
    """number, computed: what the value measures (issue 339)."""


class UiStatus(BaseModel):
    key: str
    label: str


class UiLocale(BaseModel):
    """How the client writes money, numbers and dates (`org.locale`, defaults filled in) and the
    timezone its dates are in (`org.calendar`): the app formats with these, never its own."""

    currency: str
    number_format: str
    country: str
    timezone: str


class UiFlow(BaseModel):
    key: str
    name: str
    case_label: str
    """What one case is called, e.g. "Site"."""
    case_label_plural: str
    """Its plural, e.g. "Sites": the workflow's, else `case_label` + "s"."""
    icon: str
    """A Lucide icon name for its cases, the workflow's, else "folder"."""
    case_code: str
    """The case code pattern, e.g. `MX-{seq:4}`: the shell finds a case's flow from its code."""
    stages: list[UiStage]
    start_fields: list[UiField]
    """The start form's fields in form order, so blocks can label and order case columns."""
    step_fields: list[UiField] = []
    """The other fields the release's lists, cards and case headers name for the flow (issue 462):
    those a later step fills. A viewer who may not see one still gets its label (the column reads
    Hidden); its values are masked per case."""
    unique_fields: list[UiField] = []
    """The fields of the unique rules that bind the flow's cases (issue 481) the user may see. A
    list's search looks in them whether or not the page shows them (issue 462)."""
    start_form: FormOut | None
    """The start form as `POST /app/cases` validates it for this user, without sections hidden
    from their level; null when they may not start the flow."""
    document_fields: list[UiField] = []
    """The flow's document fields the user may see, in flow order (the document checklist, #53):
    those placed on its start form and its steps' forms."""
    statuses: list[UiStatus] = []
    """The flow's business statuses in flow order: the case table's status filter offers each."""


class AppUi(BaseModel):
    client: UiClient
    release: UiRelease
    nav: list[NavItem]
    pages: list[Page]
    flows: list[UiFlow]
    locale: UiLocale
    archive: bool = False
    """Show the Archive page: the user may archive, restore or delete cases of some flow (issue
    555), or its log of deleted cases has a line for them (issue 556)."""


def ui_field(wf: WorkflowV1, key: str) -> UiField:
    f = wf.fields[key]
    return UiField(
        key=key,
        label=f.label,
        type=f.type,
        options=None
        if f.options is None
        else [UiOption(id=o.id, label=o.label) for o in f.options],
        unit=f.unit,
    )


def form_fields(wf: WorkflowV1, form: str) -> list[UiField]:
    """A form's fields in form order."""
    return [
        ui_field(wf, c.field)
        for section in wf.forms[form].sections
        for row in section.rows
        for c in row
    ]


def step_fields(wf: WorkflowV1, release: ReleaseRow, flow: Any) -> list[UiField]:
    """The fields the release's pages name for `flow` that its start form doesn't have."""
    start = {f.key for f in form_fields(wf, flow.start.form)}
    named = cases.page_fields(release.ui, release.workflow, flow.key)
    return [ui_field(wf, k) for k in named if k not in start]


def unique_fields(
    wf: WorkflowV1, release: ReleaseRow, flow: Any, levels: Mapping[str, int]
) -> list[UiField]:
    """The flow's unique fields, without those hidden from the user."""
    start = release.forms.get(f"start:{flow.key}")
    unseen = cases.unseen_fields(start, release.workflow, levels)
    named = cases.unique_fields(release.workflow, flow.key)
    return [ui_field(wf, k) for k in named if k not in unseen]


def document_fields(wf: WorkflowV1, flow: Any, hidden: set[str]) -> list[UiField]:
    """A flow's document fields, start form first then its steps' forms in stage order, each once,
    without those hidden from the user (#53)."""
    forms = [flow.start.form] + [
        t.form for s in flat_stage_models(wf, flow) for t, _, _ in stage_tasks(s, "") if t.form
    ]
    seen: dict[str, UiField] = {}
    for form in forms:
        for field in form_fields(wf, form):
            if field.type == "document" and field.key not in hidden:
                seen.setdefault(field.key, field)
    return list(seen.values())


def start_form(
    release: ReleaseRow,
    flow_key: str,
    levels: Mapping[str, int],
    groups: set[str] | None = None,
) -> FormOut | None:
    """The flow's start form as this user fills it; None when `POST /app/cases` would refuse
    them (`tasks.startable_flow`) or the release has no start form for the flow."""
    try:
        tasks.startable_flow(
            release,
            flow_key,
            {group_id(d, n) for d, n in levels.items()} if groups is None else groups,
        )
    except (NotFound, Forbidden):
        return None
    form = release.forms.get(f"start:{flow_key}")
    if form is None:
        return None
    rules = rules_for(release.workflow, flow_key)
    return FormOut(**uniques.marked(tasks.visible_form(form, levels), rules))


def ui_stages(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> list[UiStage]:
    """A flow's stages with each sub-flow use expanded (S3-54). A use has no node of its own, so
    its arrows move to the stages: what ran `after` the use follows the sub-flow's last stages,
    and the sub-flow's first stages follow what the use followed."""
    flat = flat_stages(workflow, flow)
    uses = {e["key"]: e for e in flow["stages"] if "use" in e}

    def exits(use: str) -> list[str]:
        inner = [s for s in flat if s["via"] == use]
        return [
            s["key"]
            for s in inner
            if not any(s["key"] in after_keys(o.get("after", [])) for o in inner)
        ]

    names = {t["id"]: t["name"] for st in flat for t in tasks_in(stage_steps(st)) if "id" in t}

    out = []
    for s in flat:
        waits: dict[str, list[str]] = {}  # each stage a step of it is waited for: those steps
        entries = s.get("after", [])
        if not entries and s["via"]:
            entries = uses[s["via"]].get("after", [])
        some = [found for a in entries if (found := after_any(a)) is not None]
        for a in (a for a in entries if after_any(a) is None and after_step(a)):
            waits.setdefault(a["stage"], []).append(names.get(a["step"], a["step"]))
        resolved = [k for a in after_keys(entries) for k in (exits(a) if a in uses else [a])]
        out.append(
            UiStage(
                key=s["key"],
                name=s["name"],
                department=s["department"],
                sla_days=s.get("sla_days"),
                after=list(dict.fromkeys(resolved)),
                milestones={k: " and ".join(v) for k, v in waits.items()} or None,
                any_of=[
                    UiAnyTrigger(
                        at_least=n,
                        any=[
                            UiTrigger(
                                stages=(
                                    exits(after_key(x)) if after_key(x) in uses else [after_key(x)]
                                ),
                                step=names.get(x["step"], x["step"]) if after_step(x) else None,
                            )
                            for x in of
                        ],
                    )
                    for of, n in some
                ]
                or None,
                via=s["via"],
                via_name=s["via_name"],
                short=s.get("short"),
                icon=s.get("icon"),
            )
        )
    return out


def visible_ui(
    client_name: str,
    release: ReleaseRow,
    levels: Mapping[str, int],
    groups: set[str] | None = None,
    slug: str | None = None,
    roles: frozenset[str] = frozenset(),
) -> AppUi:
    """`levels`: department → the user's level in it (`tasks.person`); `groups`: all their
    candidate groups, role groups included (default: their levels' groups); `roles`: the role
    keys they hold, for a page or menu item shown to a role (#510)."""
    apps = Apps.model_validate(release.ui)
    wf = WorkflowV1.model_validate(  # a release before schema v2 is stored as v1 (#214)
        upgrade(dict(release.workflow)), context={"structural_only": True}
    )
    opens = {p.key for p in apps.pages if audience.admits(p.visible_to, levels, roles)}
    nav = [n for n in apps.nav if audience.admits(n.visible_to, levels, roles) and n.page in opens]
    hidden = tasks.hidden_fields(release.workflow, levels)
    shown, linked = {n.page for n in nav}, {n.page for n in apps.nav}
    flows_raw = {f["key"]: f for f in release.workflow["flows"]}
    flows = [
        UiFlow(
            key=f.key,
            name=f.name,
            case_label=f.case_label,
            case_label_plural=plural_label(flows_raw[f.key]),
            icon=flow_icon(flows_raw[f.key]),
            case_code=f.case_code.pattern,
            stages=ui_stages(release.workflow, flows_raw[f.key]),
            start_fields=form_fields(wf, f.start.form),
            step_fields=step_fields(wf, release, f),
            unique_fields=unique_fields(wf, release, f, levels),
            start_form=start_form(release, f.key, levels, groups),
            document_fields=document_fields(wf, f, hidden),
            statuses=[UiStatus(key=x.key, label=x.label) for x in f.statuses],
        )
        for f in wf.flows
    ]
    return AppUi(
        client=UiClient(
            name=client_name,
            theme=apps.theme,
            accent=apps.accent,
            brand=None if slug is None else brand_out(slug, release.ui, SESSION_TTL),
        ),
        release=UiRelease(version=release.version),
        nav=nav,
        pages=[p for p in apps.pages if p.key in opens and (p.key in shown or p.key not in linked)],
        flows=flows,
        locale=UiLocale(
            **locale_of(release.workflow).model_dump(), timezone=timezone_of(release.workflow)
        ),
    )


routes = client_router()


@routes.get("/ui")
async def app_ui(ctx: ClientCtx, uid: Viewer) -> AppUi:
    """The active release's nav, pages and flows, filtered to the user's departments, with the
    start forms of the flows they may start. Under a preview token (#42): the draft's, as
    publishing it now would make them, for the role. 401 once the user is deactivated."""
    if isinstance(uid, Preview):
        view = await preview.open_view(ctx, uid)
        groups = view.person.groups
        return visible_ui(
            ctx.client.name,
            view.release,
            view.levels,
            groups,
            slug=ctx.client.slug,
            roles=view.person.roles,
        )
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        who = await archives.actor(conn, uid, me)
        release = await releases.active_release(conn)
        if release is None:
            raise NotFound("Nothing has been published yet")
        rules = await archives.every_rule(conn, release.workflow)
        archive = archives.ever(rules, who) or await junk.logged(conn, who)
    out = visible_ui(
        ctx.client.name, release, me.levels, me.groups, slug=ctx.client.slug, roles=me.roles
    )
    out.archive = archive
    return out

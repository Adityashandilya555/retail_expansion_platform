"""The screens of a draft (issue 740), as a person looks at them in the preview: every page in
someone's menu, and each flow's site page, start form and the form of each step. `preview_link`
opens one of them exactly, as a role that sees it.

A screen is named `<kind>:<key>`: `page:legal`, `case:store_launch`, `start:store_launch`,
`step:title_check`. The client app's `/preview?open=` takes the same name.

**The screen check.** Before a Publish a person looks at each screen and presses Looks right in the
owner console; nothing else passes it, an assistant's tools least of all. A screen that shows
different things to different roles is looked at once for each group that sees the same.
What was looked at is a `digest` of what the screen draws (`_drawn`): its blocks and their settings,
the fields, words and names in them, its menu name. So a changed screen is asked for again and only
that one, a change elsewhere undoes nothing, and an undo brings the look back. A screen the live
release already draws the same isn't asked for: a client published before this isn't asked to look
at its old screens until one changes. What a rehearsal published is another matter: real users see
it for the first time at Release to client, which asks for every screen nobody looked at
(`screens_rehearsed`). The look of the whole app (theme, accent, backdrop) is the home page's. The
looks are `app.draft_checks` rows of kind `look`; what is missing is the build check `screens_seen`
(`zm_api.checks`).
"""

import asyncio
import hashlib
import json
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, drafts, preview, preview_mock, releases, tasks, ui
from zm_api.context import ClientContext, OwnerCtx, Preview, owner_router
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_api.registry import Client
from zm_api.releases import ReleaseRow
from zm_schema import audience, page_names, picks
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.coverage import Gap

if TYPE_CHECKING:
    from zm_api.checks import Subject

Doc = Mapping[str, Any]


def path_of(client_id: Any, screen: str | None, as_: str | None) -> str:
    """The console page of the live preview at a screen, as a role. It holds no token."""
    query = urlencode({k: v for k, v in {"open": screen, "as": as_}.items() if v})
    return f"/clients/{client_id}/preview?{query}"


@dataclass(frozen=True)
class Screen:
    key: str
    """`<kind>:<key>`, as above."""
    name: str
    """In the client's words, e.g. "Legal page" or "Title check form"."""
    department: str | None = None
    """The department it is about, whose people look at it first."""


def _flows(doc: Doc) -> list[Mapping[str, Any]]:
    return tasks.flat_flows(doc)


def _steps(
    doc: Doc, flow: Mapping[str, Any]
) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Each step with something to fill in or to decide on, with its stage: one with a form, or that
    shows values; an approver's (with a form of its own, issue 505, or the answers it approves) and
    a broadcast's too, as `cases.step_forms` has them. One that only has buttons isn't a
    screen. An approver's step names its approver as `performer`, and how the approval decides as
    `decides`."""
    stages = flow.get("stages", [])
    for stage in stages:
        for step in tasks_in(stage_steps(stage)):
            if step.get("form") or step.get("show"):
                yield stage, step
            yield from ((stage, x) for x in _approver_steps(doc, step))
    for b in flow.get("broadcasts") or []:
        if b["step"].get("form") or b["step"].get("show"):
            yield next((s for s in stages if s["key"] == b["stages"][0]), {}), b["step"]


def _approver_steps(doc: Doc, task: Doc) -> Iterator[Mapping[str, Any]]:
    approval = task.get("approval") or {}
    steps = preview_mock.approval_steps(doc, task)
    shown = bool(task.get("form") or task.get("show"))
    for step, link in zip(steps, approval.get("chain") or [], strict=True):
        own = link.get("form")
        if own or shown:
            shown = True  # the approvers after this one see what it asks
            decides = {k: v for k, v in approval.items() if k != "chain"}
            performer = {"level": 1, **step["approver"]}
            yield {**step, "form": own, "performer": performer, "decides": decides}


def screens(doc: Doc) -> list[Screen]:
    """Every screen of `doc`, in the menu's order and then each flow's."""
    apps = doc.get("apps") or {}
    pages = {p["key"]: p for p in apps.get("pages", []) if p.get("layout") != "case"}
    out = [
        Screen(f"page:{n['page']}", f"{n['label']} page", pages[n["page"]].get("department"))
        for n in apps.get("nav", [])
        if n["page"] in pages
    ]
    for flow in _flows(doc):
        noun = flow.get("case_label") or flow["key"]
        out.append(Screen(f"case:{flow['key']}", f"{noun} page"))
        if (flow.get("start") or {}).get("form"):
            out.append(Screen(f"start:{flow['key']}", f"New {noun} form"))
        out += [
            Screen(
                f"step:{t['id']}",
                f"{t.get('name') or t['id']} {'form' if t.get('form') else 'step'}",
                s.get("department"),
            )
            for s, t in _steps(doc, flow)
        ]
    return list({s.key: s for s in out}.values())  # a page two menu items open is one screen


def find(doc: Doc, asked: str) -> Screen:
    """The screen named `asked`; a bare page key is that page. NotFound names what there is."""
    all_ = screens(doc)
    wanted = asked if ":" in asked else f"page:{asked}"
    if found := next((s for s in all_ if s.key == wanted), None):
        return found
    kind = wanted.partition(":")[0]
    known = [s.key for s in all_ if s.key.startswith(f"{kind}:")] or [s.key for s in all_]
    near = get_close_matches(wanted, known, 1)
    hint = f" Did you mean '{near[0]}'?" if near else ""
    shown = ", ".join(known[:40]) + (f" and {len(known) - 40} more" if len(known) > 40 else "")
    raise NotFound(f"The draft has no screen '{asked}'.{hint} It has: {shown}")


def _meets(who: Preview, entry: Mapping[str, Any]) -> bool:
    """Whether the persona is whom a start or a step's performer names."""
    if "department" in entry:
        mine, level = who.levels.get(entry["department"]), entry.get("level", 1)
        if "levels" in entry:  # an approver's, with the levels above it that may do it
            return mine in entry["levels"]
        return mine == level or bool(mine and entry.get("or_above") and mine > level)
    return entry.get("role") in who.roles


def _takers(doc: Doc, flow: Doc, step: Doc) -> list[Mapping[str, Any]]:
    """Whom a step may go to: its performer's level or role; whoever may start its flow, for a
    step of the case's starter; whoever the picker of its field lists, and its fallback."""
    does = _performer(step)
    if does.get("initiator"):
        return list(flow["start"].get("performers") or [])
    field = does.get("from_field") or does.get("people_from_field")
    if field is None:
        return [does]
    listed = picks.entries(doc.get("fields", {}).get(field, {}).get("pick_from"))
    named = [{"level": 1, "or_above": True, **e} for e in listed]
    if not named and (department := tasks.pickable_department(flow, field)):
        named = [{"department": department, "level": 1, "or_above": True}]
    return [*named, *([does["fallback"]] if does.get("fallback") else [])]


def _first(people: Sequence[Preview], named: Sequence[Mapping[str, Any]]) -> Preview | None:
    """The first persona one of `named` names: at its own level before one above it."""
    exact = [{k: v for k, v in e.items() if k not in ("or_above", "levels")} for e in named]
    return next((p for e in [*exact, *named] for p in people if _meets(p, e)), None)


def _sees(doc: Doc, screen: Screen, who: Preview) -> bool:
    apps, key = doc.get("apps") or {}, screen.key.partition(":")[2]
    roles = frozenset(who.roles)
    page = next((p for p in apps.get("pages", []) if p["key"] == key), {})
    return audience.admits(page.get("visible_to"), who.levels, roles) and any(
        n["page"] == key and audience.admits(n.get("visible_to"), who.levels, roles)
        for n in apps.get("nav", [])
    )


def sees(doc: Doc, screen: Screen, role: str) -> bool:
    """Whether the persona named `role` has this page in its menu, or may start the flow. True for
    a case's page and a step: which cases and steps someone has is up to the cases."""
    kind, _, key = screen.key.partition(":")
    who = next((p for p in preview.people_of(doc) if preview.key(p) == role), None)
    if who is None:
        who = preview.persona(doc, Preview((), "", initiator=True))
    if kind == "page":
        return _sees(doc, screen, who)
    if kind == "start":
        flow = next(f for f in _flows(doc) if f["key"] == key)
        named = flow["start"].get("performers") or []
        return any(e.get("initiator") or _meets(who, e) for e in named)
    return True


def _performer(step: Doc) -> Mapping[str, Any]:
    return step.get("performer") or {}


def persona_for(doc: Doc, screen: Screen) -> str:
    """The key of the persona to look at it as: who fills the form in, or the first who sees the
    page, of its own department when there is one. `doc` compiles (`preview.draft_release`)."""
    people = preview.people_of(doc)
    kind, _, key = screen.key.partition(":")
    own = [p for p in people if screen.department in p.levels] if screen.department else []
    if kind == "page":
        found = next((p for p in [*own, *people] if _sees(doc, screen, p)), None)
    elif kind == "case":
        # whoever starts it sees some of its cases, also when each sees only theirs
        flow = next(f for f in _flows(doc) if f["key"] == key)
        named = [
            *flow["start"].get("performers", []),
            *(_performer(t) for _, t in _steps(doc, flow)),
        ]
        found = _first(people, named)
    elif kind == "start":
        named = next(f for f in _flows(doc) if f["key"] == key)["start"].get("performers") or []
        found = _first(people, named)
        if found is None and any(e.get("initiator") for e in named):
            return "initiator"
    else:
        flow, step = next((f, t) for f in _flows(doc) for _, t in _steps(doc, f) if t["id"] == key)
        found = _first(people, _takers(doc, flow, step))
    # a person a field names, or anyone at all: someone of the step's department, else the first
    found = found or next(iter([*own, *people]), None)
    return "initiator" if found is None else preview.key(found)


# --- what a screen draws, and for whom -----------------------------------------------------------


def _person(who: Preview) -> tasks.Person:
    regions = {s.department: s.region for s in who.seats if s.region}
    return tasks.Person(uuid4(), who.levels, frozenset(who.roles), regions)


def _by_key(items: Any) -> dict[str, Any]:
    return {x["key"]: x for x in items or []}


def _field(doc: Doc, key: str, hidden: set[str]) -> Any:
    """A field as a block shows it: its words and type; `hidden` where the role may not see it."""
    f = doc.get("fields", {}).get(key)
    if f is None or key in hidden:
        return None if f is None else "hidden"
    options = [o.get("label") for o in f.get("options") or []]
    return [f.get("label"), f.get("type"), options, f.get("unit")]


def _named(doc: Doc, n: page_names.Named, flow: str | None, who: Preview, hidden: set[str]) -> Any:
    """What a name in a block's settings stands for, in the words the block shows."""
    if n.holds in page_names.FIELDS:
        return _field(doc, n.name, hidden)
    of_flow = _by_key(_flows(doc)).get(flow or "", {})
    if n.holds == "kpi":
        kpi = _by_key(doc.get("kpis")).get(n.name)
        seen = kpi and audience.admits(kpi.get("visible_to"), who.levels, frozenset(who.roles))
        return kpi if seen else None
    if n.holds == "stage":
        stage = _by_key(of_flow.get("stages")).get(n.name, {})
        return [stage.get("name"), stage.get("short"), stage.get("icon")]
    if n.holds == "status":
        return _by_key(of_flow.get("statuses")).get(n.name)
    if n.holds == "flow":
        return _nouns(_by_key(_flows(doc)).get(n.name, {}))
    if n.holds == "department":
        return _by_key(doc["org"]["departments"]).get(n.name, {}).get("name")
    return n.name


def _nouns(flow: Doc) -> list[Any]:
    return [flow.get(k) for k in ("name", "case_label", "case_label_plural", "icon")]


def _stages(flow: Doc) -> list[Any]:
    """The stages and statuses of a flow: chips, columns, trackers and activity name them."""
    named = [[x.get(k) for k in ("key", "name", "short", "icon")] for x in flow.get("stages", [])]
    return [named, flow.get("statuses")]


SHOW_STAGES = frozenset(
    "activity_feed case_activity case_chart case_header case_search case_table case_tasks flow_map"
    " stage_pipeline task_inbox".split()
)
"""The blocks that show a flow's stages or statuses without naming them in their settings."""


STARTS = frozenset("case_search case_table welcome_hero".split())
"""The blocks with a button that starts a case, for whoever may start one."""


CASE_PAGE: dict[str, Any] = {
    "header": [{"block": "case_header"}],
    "overview": [{"block": "case_fields"}],
    "tasks": [{"block": "case_tasks"}],
    "activity": [{"block": "case_activity"}, {"block": "case_comments"}],
}
"""The page the app draws for a flow whose draft places none (`defaultCasePage`)."""


def _sections(
    doc: Doc, release: ReleaseRow, flow: Doc, who: Preview, hidden: set[str], only: Any
) -> list[Any]:
    """What `case_fields` draws: the start form's sections, then each step's, as `cases.sections`
    makes them; `only`: the ones its `sections` keeps."""
    out = []
    if start := release.forms.get(f"start:{flow.get('key')}"):
        form = tasks.visible_form(start, who.levels)
        out = [(s["key"], s["title"], s) for s in form["layout"]]
    for key, name, form in cases.step_forms(doc, flow, release.forms, who.levels, (), ()):
        out += [("_steps", [key, name], s) for s in form["layout"]]
    kept = [
        [title, [_field(doc, c["field"], hidden) for row in s["rows"] for c in row]]
        for key, title, s in out
        if only is None or key in only
    ]
    return [kept, only is not None and "_other" in only]


def _slots(doc: Doc, release: ReleaseRow, flow: Doc, who: Preview, hidden: set[str]) -> list[Any]:
    """The document fields on a flow's forms: `document_checklist` lists them all."""
    forms = [release.forms.get(f"start:{flow.get('key')}")]
    forms += [f for _, _, f in cases.step_forms(doc, flow, release.forms, who.levels, (), ())]
    keys = [c["field"] for f in forms if f for s in f["layout"] for row in s["rows"] for c in row]
    files = [k for k in keys if doc["fields"].get(k, {}).get("type") == "document"]
    return [_field(doc, k, hidden) for k in dict.fromkeys(files)]


def _page(doc: Doc, release: ReleaseRow, page: Doc, who: Preview, hidden: set[str]) -> Any:
    """A page's blocks in their places, each with what the names in its settings stand for and
    what it draws of its flow without naming it."""
    flows = _by_key(_flows(doc))
    first = next(iter(flows), None)
    regions = {}
    for region, refs in (page.get("regions") or {}).items():
        out = []
        for ref in refs or []:
            block, props = ref["block"], ref.get("props") or {}
            about = page_names.flow_of(block, props, page.get("flow"), first)
            flow = flows.get(about or "", {})
            said = [_named(doc, n, about, who, hidden) for n in page_names.names_in(block, props)]
            drawn = [block, props, _nouns(flow), said]
            if block in STARTS:
                levels, groups = who.levels, _person(who).groups
                drawn.append(ui.start_form(release, about or "", levels, groups) is not None)
            if block in SHOW_STAGES or (block == "welcome_hero" and props.get("find")):
                drawn.append(_stages(flow))
            if block in ("task_inbox", "activity_feed") and not props.get("flow"):
                drawn.append([[_nouns(f), _stages(f)] for f in flows.values()])
            if block == "flow_map":
                drawn.append([s.get("after") for s in flow.get("stages", [])])
            if block == "case_fields":
                only = props.get("sections")
                drawn.append(_sections(doc, release, flow, who, hidden, only))
            if block == "document_checklist" and "fields" not in props:
                drawn.append(_slots(doc, release, flow, who, hidden))
            out.append(drawn)
        regions[region] = out
    return [page.get("layout"), regions, page.get("tabs")]


def _drawn(doc: Doc, release: ReleaseRow, screen: Screen, who: Preview) -> Any:
    """All that `screen` draws for the persona, as data; None when it isn't theirs to see. `doc`:
    the release's workflow."""
    kind, _, key = screen.key.partition(":")
    hidden = tasks.hidden_fields(doc, who.levels)
    roles = frozenset(who.roles)
    apps = doc.get("apps") or {}
    if kind == "page":
        if not _sees(doc, screen, who):
            return None
        menu = [
            [n["label"], n.get("icon")]
            for n in apps["nav"]
            if n["page"] == key and audience.admits(n.get("visible_to"), who.levels, roles)
        ]
        drawn = [menu, _page(doc, release, _by_key(apps["pages"])[key], who, hidden)]
        # the first page of a role's menu is its home, which stands for the look of them all
        seen = (
            n["page"]
            for n in apps["nav"]
            if audience.admits(n.get("visible_to"), who.levels, roles)
        )
        look = [apps.get(k) for k in ("theme", "accent", "backdrop")]
        return [*drawn, look] if next(seen) == key else drawn
    if kind == "case":
        flow = _by_key(_flows(doc))[key]
        found = (p for p in apps.get("pages", []) if p.get("layout") == "case")
        page = next((p for p in found if p.get("flow") == key), {"layout": "case", "flow": key})
        if not any((page.get("regions") or {}).values()):
            page = {**page, "regions": CASE_PAGE}
        return [_nouns(flow), _page(doc, release, page, who, hidden)]
    if kind == "start":
        flow = _by_key(_flows(doc))[key]
        form = ui.start_form(release, key, who.levels, _person(who).groups)
        return form and [_nouns(flow), form.model_dump(mode="json")]
    step = next(t for f in _flows(doc) for _, t in _steps(doc, f) if t["id"] == key)
    form = tasks.visible_form(release.forms[key], who.levels)
    shown = [_field(doc, f, hidden) for f in form["schema"].get("x-zm-show", [])]
    outcomes = [[o["id"], o.get("label")] for o in step.get("outcomes") or []]
    decides = [step["decides"]] if "decides" in step else []
    return [step.get("name"), form, shown, outcomes, *decides]


@dataclass(frozen=True)
class Look:
    """One screen as one group of roles sees it: what a person looks at once."""

    screen: Screen
    as_: str
    """The persona it is opened as, `X-Preview-As`: the group's first."""
    members: tuple[str, ...]
    """Everyone in the group, as `as_`."""
    roles: tuple[str, ...]
    """And by name."""
    digest: str

    @property
    def key(self) -> tuple[str, str]:
        return self.screen.key, self.digest


def looks(release: ReleaseRow) -> list[Look]:
    """Every screen of the release, once for each group of roles that sees the same."""
    doc = release.workflow
    people = preview.people_of(doc)
    out = []
    for screen in screens(doc):
        only = persona_for(doc, screen)
        theirs = people
        kind, _, key = screen.key.partition(":")
        if kind == "step":  # each who may get it, by level, by the picker of a field or as starter
            flow, step = next(
                (f, t) for f in _flows(doc) for _, t in _steps(doc, f) if t["id"] == key
            )
            named = _takers(doc, flow, step)
            theirs = [p for p in people if any(_meets(p, e) for e in named)] or [_as(doc, only)]
        elif kind == "start" and only == "initiator":
            theirs = [_as(doc, only)]
        groups: OrderedDict[str, list[Preview]] = OrderedDict()
        for who in theirs:
            if (drawn := _drawn(doc, release, screen, who)) is not None:
                raw = json.dumps(drawn, sort_keys=True, default=str)
                groups.setdefault(hashlib.sha256(raw.encode()).hexdigest(), []).append(who)
        for digest, group in groups.items():
            keys = [preview.key(p) for p in group]
            first = only if only in keys else keys[0]
            labels = tuple(p.label for p in group)
            out.append(Look(screen, first, tuple(keys), labels, digest))
    return out


def _as(doc: Doc, key: str) -> Preview:
    if key == "initiator":
        return preview.persona(doc, Preview((), "", initiator=True))
    return next(p for p in preview.people_of(doc) if preview.key(p) == key)


_LOOKS: OrderedDict[str, list[Look]] = OrderedDict()
_LOOKS_MAX = 16  # releases and drafts kept, per API process: the checks ask on every read


def _looks(release: ReleaseRow) -> list[Look]:
    """`looks`, remembered: by the digest, and by the brief, which names people and isn't in it."""
    brief = json.dumps(release.workflow.get("brief"), sort_keys=True, default=str)
    key = hashlib.sha256(f"{release.sha256}{brief}".encode()).hexdigest()
    if (found := _LOOKS.get(key)) is None:
        found = _LOOKS[key] = looks(release)
        while len(_LOOKS) > _LOOKS_MAX:
            _LOOKS.popitem(last=False)
    _LOOKS.move_to_end(key)
    return found


# --- who looked, and what is left ----------------------------------------------------------------

State = Literal["looked at", "changed since", "not yet", "rehearsed", "as published"]


@dataclass(frozen=True)
class Seen:
    look: Look
    state: State
    draft: str
    """The draft it was drawn from, as the preview names it (`UiRelease.digest`)."""
    by: str | None = None
    at: datetime | None = None

    @property
    def left(self) -> bool:
        """Publish waits for it."""
        return self.state in ("changed since", "not yet")

    @property
    def unseen(self) -> bool:
        """Nobody looked at it: Publish waits for it, or Release to client does."""
        return self.left or self.state == "rehearsed"


async def listed(conn: AsyncConnection, client: Client, doc: dict[str, Any]) -> list[Seen]:
    """Each screen of the draft `doc` and whether a person looked at it as it is now; 422 while
    the draft can't be drawn."""
    slug = client.slug
    as_it_was: State = "rehearsed" if client.stage == "rehearsal" else "as published"
    published = await releases.published_fields(conn)
    live = await releases.active_release(conn)

    def was() -> set[tuple[str, str]]:
        """What the live release draws, compiled as the draft is: a compiler that writes forms in
        a new way changes no screen."""
        if live is None:
            return set()
        try:
            return {x.key for x in _looks(preview.build(slug, dict(live.workflow)))}
        except UnprocessableContent:
            return {x.key for x in _looks(live)}

    # off the event loop: both are compiled, unless they were lately
    release = await asyncio.to_thread(preview.build, slug, doc, published)
    now, draft = await asyncio.to_thread(_looks, release), release.sha256
    before = await asyncio.to_thread(was)
    rows = await conn.execute(
        text(
            "select script->>'screen' as screen, script->>'digest' as digest,"
            " script->>'by_name' as by_name, max(created_at) as at from app.draft_checks"
            " where kind = 'look' group by 1, 2, 3 order by at"
        )
    )
    looked = {(r.screen, r.digest): (r.by_name, r.at) for r in rows}  # the last one wins
    once = {screen for screen, _ in looked}
    out = []
    for x in now:
        if x.key in looked:
            by, at = looked[x.key]
            out.append(Seen(x, "looked at", draft, by, at))
        elif x.key in before:
            out.append(Seen(x, as_it_was, draft))
        else:
            known = once | {screen for screen, _ in before}
            out.append(Seen(x, "changed since" if x.screen.key in known else "not yet", draft))
    return out


async def gaps(conn: AsyncConnection, at: "Subject") -> list[Gap]:
    """`screens_seen`: the screens nobody looked at as they are now; `screens_rehearsed`: those
    only a rehearsal published, which real users see from Release to client on. A draft that
    can't be drawn has errors that stop it anyway."""
    try:
        found = await listed(conn, at.ctx.client, dict(at.doc))
    except UnprocessableContent:
        return []
    said = {
        "changed since": "changed since somebody looked at it",
        "not yet": "not looked at yet",
        "rehearsed": "published in the rehearsal, and not looked at yet",
    }
    return [
        Gap(
            "screens_seen" if x.left else "screens_rehearsed",
            "warning",
            f"screens.{x.look.screen.key}",
            f"{x.look.screen.name}, as {_roles(x.look)}: {said[x.state]}",
            "preview_link",
            name=f"{x.look.screen.key}|{x.look.as_}",
            about=x.look.digest,
        )
        for x in found
        if x.unseen
    ]


def _roles(look: Look) -> str:
    more = len(look.roles) - 2
    return ", ".join(look.roles[:2]) + (f" and {more} more" if more > 0 else "")


def to_ask(
    doc: Doc, seen: Sequence[Seen], client_id: Any, base: str | None
) -> dict[str, Any] | None:
    """For the assistant (`next_steps`): the screens of the first department that has one left, to
    ask for in one message, and how many are left in all; None when none is."""
    names = {d["key"]: d["name"] for d in doc["org"]["departments"]}
    left = [x for x in seen if x.unseen]
    by: dict[str | None, list[Seen]] = {}
    for x in left:
        by.setdefault(x.look.screen.department, []).append(x)
    if not by:  # somebody passed the last one just now
        return None
    department, items = next(iter(by.items()))
    root = (base or "").rstrip("/")
    return {
        "department": names.get(department or "", "Everyone"),
        "ask": [
            {
                "name": x.look.screen.name,
                "as": _roles(x.look),
                "state": x.state,
                "link": root + path_of(client_id, x.look.screen.key, x.look.as_),
            }
            for x in items
        ],
        "left": len(left),
        "of": len(seen),
        "note": "Give these links in one message and ask what to change. Only a person passes a"
        " screen, with Looks right in the preview: a yes in the chat doesn't.",
    }


# --- API: /owner/clients/{client_id}/draft/screens -----------------------------------------------

routes = owner_router()
PATH = "/clients/{client_id}/draft/screens"
AGAIN = "This screen changed while you were looking at it: look at it once more"


class ScreenOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True, populate_by_name=True)

    screen: str
    """Its key, as the preview's `open` takes it."""
    name: str
    department: str | None
    """Its department's name; null for a screen of everyone's."""
    as_: str = Field(serialization_alias="as")
    """The persona to look at it as."""
    members: list[str]
    """Everyone who sees it just so, as `as`."""
    roles: list[str]
    """And by name."""
    state: State
    """`as published`: the live release draws the same, so nobody is asked. `rehearsed`: a release
    of the rehearsal does, so Publish doesn't ask, and Release to client does."""
    digest: str
    """What it draws now: sent back with a look."""
    draft: str
    """The draft that is of, as the preview says which one it has drawn (`release.digest`)."""
    by: str | None
    """Who looked at it as it is now, and when."""
    at: datetime | None


class LookIn(BaseModel):
    screen: str = Field(max_length=200)
    digest: str = Field(max_length=64)


async def _screens(ctx: ClientContext) -> list[ScreenOut]:
    async with ctx.db.connect() as conn:
        doc, _ = await drafts.read(conn)
        found = await listed(conn, ctx.client, doc)
    names = {d["key"]: d["name"] for d in doc["org"]["departments"]}
    return [
        ScreenOut(
            screen=x.look.screen.key,
            name=x.look.screen.name,
            department=names.get(x.look.screen.department or ""),
            as_=x.look.as_,
            members=list(x.look.members),
            roles=list(x.look.roles),
            state=x.state,
            digest=x.look.digest,
            draft=x.draft,
            by=x.by,
            at=x.at,
        )
        for x in found
    ]


@routes.get(PATH)
async def get_screens(client_id: UUID, ctx: drafts.OwnedClient) -> list[ScreenOut]:
    """Every screen of the draft, once for each group of roles that sees the same, with who looked
    at it as it is now; 422 while the draft can't be drawn."""
    return await _screens(ctx)


@routes.post(PATH)
async def look(
    client_id: UUID, body: LookIn, ctx: drafts.OwnedClient, owner: OwnerCtx, request: Request
) -> list[ScreenOut]:
    """Looks right, pressed by the owner on this screen as they saw it (`digest`); 409 when it has
    changed since."""
    from zm_api.checks import owner_name  # it imports this module

    name = await owner_name(request, owner.owner_id)
    async with ctx.db.begin() as conn:
        doc, sha = await drafts.read(conn)
        found = await listed(conn, ctx.client, doc)
        mine = next((x for x in found if x.look.key == (body.screen, body.digest)), None)
        if mine is None:
            raise Conflict(AGAIN)
        if mine.state != "looked at":
            await conn.execute(
                text(
                    "insert into app.draft_checks (draft_sha256, kind, script, ok, created_by)"
                    " values (:sha, 'look', cast(:script as jsonb), true, :by)"
                ),
                {
                    "sha": sha,
                    "script": json.dumps(
                        {
                            "screen": body.screen,
                            "digest": body.digest,
                            "as": mine.look.as_,
                            "by_name": name,
                        }
                    ),
                    "by": owner.owner_id,
                },
            )
    return await _screens(ctx)

"""The screens of a draft (issue 740), as a person looks at them in the preview: every page in
someone's menu, and each flow's site page, start form and the form of each step. `preview_link`
opens one of them exactly, as a role that sees it.

A screen is named `<kind>:<key>`: `page:legal`, `case:store_launch`, `start:store_launch`,
`step:title_check`. The client app's `/preview?open=` takes the same name.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from difflib import get_close_matches
from typing import Any

from zm_api import preview, tasks
from zm_api.context import Preview
from zm_api.errors import NotFound
from zm_schema import audience
from zm_schema.blocks import stage_steps, tasks_in

Doc = Mapping[str, Any]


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


def _steps(flow: Mapping[str, Any]) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Each step someone fills a form in, with its stage."""
    for stage in flow.get("stages", []):
        for step in tasks_in(stage_steps(stage)):
            if step.get("form"):
                yield stage, step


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
            Screen(f"step:{t['id']}", f"{t.get('name') or t['id']} form", s.get("department"))
            for s, t in _steps(flow)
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
        return who.levels.get(entry["department"]) == entry.get("level", 1)
    return entry.get("role") in who.roles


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
    elif (
        kind == "case"
    ):  # whoever starts it sees some of its cases, also when each sees only theirs
        flow = next(f for f in _flows(doc) if f["key"] == key)
        named = [*flow["start"].get("performers", []), *(_performer(t) for _, t in _steps(flow))]
        found = next((p for e in named for p in people if _meets(p, e)), None)
    else:
        flows = _flows(doc)
        step = next((t for f in flows for _, t in _steps(f) if t["id"] == key), {})
        flow = next((f for f in flows if f["key"] == key), {})
        named = [_performer(step)]
        if kind == "start":
            named = flow["start"].get("performers") or []
        if any(e.get("initiator") for e in named):
            return "initiator"
        found = next((p for e in named for p in people if _meets(p, e)), None)
    # a person a field names, or anyone at all: someone of the step's department, else the first
    found = found or next(iter([*own, *people]), None)
    return "initiator" if found is None else preview.key(found)

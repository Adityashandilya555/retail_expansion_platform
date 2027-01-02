"""Which page to build, and of what (issue 731): one of the five of `packages/zm-blocks/pages.json`,
with its blocks filled from the client's own draft, and a reason for each.

Only what the draft has is named: a stage, field or KPI that isn't there leaves its block out, and
`left_out` says so. Nothing is changed: the assistant places the blocks after the owner's yes."""

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

from zm_schema.subflows import flat_stages

Doc = Mapping[str, Any]
PAGES_FILE = Path(__file__).resolve().parents[3] / "zm-blocks" / "pages.json"
HERO_MOST = 4
"""Figures in a hero: with more, none is read."""
FILTERS = 4
FIXED = {"select", "yes_no", "user"}
"""Field types whose values are few enough to filter by."""
LONG = {"textarea", "address", "checklist", "line_items", "document", "info"}
"""Types that don't fit a column."""
WANT = {
    "$home_tiles": "figures to show",
    "$department_tiles": "stages of this department",
    "$stages": "stages of this department",
    "$trend": "stage whose end can be counted each month",
    "$figures": "figures to show",
    "$late_tiles": "deadlines",
    "$late_columns": "deadlines",
}


@cache
def load() -> dict[str, dict[str, Any]]:
    return {p["key"]: p for p in json.loads(PAGES_FILE.read_text())["pages"]}


class CantSuggest(ValueError):
    """What the draft lacks for any page."""


class _Draft:
    """One flow of the draft, and what a page of it can show."""

    def __init__(self, doc: Doc, flow: Mapping[str, Any], department: str | None) -> None:
        self.doc, self.flow, self.department = doc, flow, department
        self.all = [s["key"] for s in flat_stages(doc, flow)]
        self.stages = [
            s["key"] for s in flat_stages(doc, flow) if s.get("department") == department
        ]
        self.fields: Mapping[str, Any] = doc.get("fields") or {}

    def kpis(self) -> list[dict[str, Any]]:
        """The flow's KPIs this page's people may see. One for some levels only is theirs to place:
        for everybody else its tile would be empty."""
        allowed = {"*", self.department}
        first = self.doc["flows"][0]["key"]
        return [
            {"kind": "kpi", "kpi": k["key"]}
            for k in self.doc.get("kpis") or []
            if k.get("flow", first) == self.flow["key"]
            and k.get("type") != "stage_duration"  # a figure for each stage, not one
            and allowed & set(k.get("visible_to") or ["*"])
        ]

    def figures(self, *more: dict[str, Any]) -> list[dict[str, Any]]:
        """Its KPIs, then `more`, without those of `more` that a KPI gives already; four at most."""
        types = {k["key"]: k.get("type") for k in self.doc.get("kpis") or []}
        has = {types[k["kpi"]] for k in self.kpis()}
        same = {"open_cases": "open"}
        rest = [m for m in more if same.get(m["kind"], m["kind"]) not in has]
        return [*self.kpis(), *rest][:HERO_MOST]

    def trend(self) -> dict[str, Any] | None:
        """What is counted month by month: a KPI that counts, else cases through the last stage."""
        counts = {k["key"] for k in self.doc.get("kpis") or [] if k.get("type") == "count"}
        kpi = next((k["kpi"] for k in self.kpis() if k["kpi"] in counts), None)
        if kpi:
            return {"kpi": kpi}
        return {"stage_done": self.all[-1]} if self.all else None

    def timed(self) -> bool:
        """Anything of this flow can be late."""

        def has(node: Any) -> bool:
            if isinstance(node, Mapping):
                return any((k in ("sla", "sla_days") and v) or has(v) for k, v in node.items())
            return isinstance(node, list) and any(has(n) for n in node)

        return has(flat_stages(self.doc, self.flow))

    def details(self) -> list[str]:
        """The fields of its start form, which every case has, in the form's order."""
        form = (self.doc.get("forms") or {}).get(self.flow.get("start", {}).get("form")) or {}
        found = [
            cell["field"]
            for section in form.get("sections") or []
            for row in section.get("rows") or []
            for cell in row
            # a section some people can't see would read Hidden to them
            if "field" in cell
            and not section.get("hidden_below_level")
            and not section.get("visible_to")
        ]
        return [f for f in dict.fromkeys(found) if f in self.fields]

    def named(self) -> list[str]:
        """The columns that say which case it is: every flow has both."""
        return ["code", "title"]

    def fill(self, name: str) -> Any:
        """A `$name`'s value; None when the draft has nothing for it."""
        waiting = {"kind": "awaiting_me"}
        late = [{"kind": "overdue"}] if self.timed() else []
        plain = [
            f for f in self.details()
            if f != "title" and self.fields[f].get("type") not in LONG
        ]  # fmt: skip
        match name:
            case "$flow":
                return self.flow["key"]
            case "$stages":
                return self.stages or None
            case "$home_tiles":
                return [*self.figures({"kind": "open_cases"}, *late)[: HERO_MOST - 1], waiting]
            case "$department_tiles":
                stages = [{"kind": "in_stage", "stage": s} for s in self.stages[: HERO_MOST - 1]]
                return [*stages, waiting] if stages else None
            case "$figures":
                return self.figures({"kind": "open_cases"}, *late, {"kind": "done"})
            case "$late_tiles":
                return [*late, {"kind": "open_cases"}] if late else None
            case "$find_tiles":
                return [{"kind": "open_cases"}, waiting, {"kind": "done"}]
            case "$columns":
                return [*self.named(), "stage", *plain[:2], "holders", "age"]
            case "$late_columns":
                if not late:
                    return None
                return [*self.named(), "stage", "holders", "age"]
            case "$filters":
                return [f for f in plain if self.fields[f].get("type") in FIXED][:FILTERS]
            case "$trend":
                return self.trend()
        raise KeyError(name)


def _fits(page: Mapping[str, Any], draft: _Draft) -> bool:
    if page.get("needs_department"):
        return bool(draft.stages)
    return page["key"] != "late" or draft.timed()


def _built(page: Mapping[str, Any], draft: _Draft, key: str) -> dict[str, Any]:
    regions: dict[str, list[dict[str, Any]]] = {}
    reasons, left_out = [], []
    for slot in page["slots"]:
        props: dict[str, Any] = {}
        missing = None
        for name, value in slot["props"].items():
            if isinstance(value, str) and value.startswith("$"):
                filled = draft.fill(value)
                if filled is None:
                    missing = WANT[value]
                    break
                if filled == []:  # no filters, say: the block does without
                    continue
                value = filled
            props[name] = value
        if missing:
            left_out.append({"block": slot["block"], "because": f"the draft has no {missing}"})
            continue
        placed = regions.setdefault(slot["region"], [])
        placed.append({"block": slot["block"], "props": props})
        reasons.append({"block": slot["block"], "region": slot["region"], "why": slot["why"]})
    built: dict[str, Any] = {"key": key, "layout": "standard", "regions": regions}
    if page.get("needs_department"):
        built["department"] = draft.department
    return {
        "suggestion": page["key"],
        "title": page["title"],
        "for": page["for"],
        "answers": page["question"],
        "page": built,
        "why": reasons,
        "left_out": left_out,
        "scopes": page["scopes"],
    }


def _key(doc: Doc, wanted: str) -> str:
    """A page key nobody has."""
    taken = {p["key"] for p in (doc.get("apps") or {}).get("pages") or []}
    key, n = wanted, 2
    while key in taken:
        key, n = f"{wanted}_{n}", n + 1
    return key


def suggest(
    doc: Doc, page: str | None = None, department: str | None = None, flow: str | None = None
) -> dict[str, Any]:
    """One page for this client and up to two others. `page`: one of the five; without it, a
    department's own for a department, else Home."""
    known = {d["key"] for d in doc["org"]["departments"]}
    if department is not None and department not in known:
        raise CantSuggest(f"No department '{department}': there are {', '.join(sorted(known))}")
    flows = {f["key"]: f for f in doc["flows"]}
    if flow is not None and flow not in flows:
        raise CantSuggest(f"No flow '{flow}': there are {', '.join(flows)}")
    drafts = [_Draft(doc, f, department) for k, f in flows.items() if flow in (None, k)]
    # a department's page is of the first flow it has stages in
    draft = next((d for d in drafts if department and d.stages), drafts[0])
    wanted = page or ("department" if department else "my_day")
    if wanted not in load():
        raise CantSuggest(f"No page '{wanted}': there are {', '.join(load())}")
    fitting = [key for key, p in load().items() if _fits(p, draft)]
    if wanted not in fitting:
        if wanted == "late":
            raise CantSuggest("Nothing in this flow has a deadline, so nothing can be late")
        raise CantSuggest("A department's page needs a department that has a stage")
    order = [wanted, *(k for k in fitting if k != wanted)][:3]
    built = [
        _built(load()[k], draft, _key(doc, f"{department}_{k}" if k == "department" else k))
        for k in order
    ]
    return {**built[0], "others": built[1:]}

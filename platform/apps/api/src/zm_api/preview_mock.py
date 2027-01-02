"""The preview studio's mock dataset (S3-42): believable cases, people and history for a release.

`dataset(slug, workflow, seed, day)` makes, per flow, `PER_FLOW` cases started over the
past year, each advanced along the flow's stage graph (`after`; parallel stages run side by side)
to a point of its own: about a quarter completed, a tenth closed, the rest open in one or more
stages, and of the open ones about `OVERDUE` past their stage's `sla_days`. Every stage that
started has start and end times; values follow each field's type and label (Indian store names,
neighbourhoods, cities and amounts; dates around the case's life; planned dates ahead for an open
case's start dates); mock people per department and level hold the open steps and sign the
activity. Each open step carries the candidate groups the compiler gives it, resolved for its
case as the engine and the API resolve them, and the person it is named for, if any; an approval
chain's steps (#217) follow their task, named as the compiler names them. The mock org has a
reporting line (issue 256): a person's manager is the first person of their department's next
level up.

Nothing here reads a database or Operaton, and nothing is random between calls: each case is
seeded by (client, seed, flow, case number) and each value by its field too, so the same inputs
give the same data, a field added to the draft doesn't reshuffle the others, and the live release
drawn over the same seed (the studio's "live" toggle) gets the same cases for the flows the two
share. `day` anchors "now" at midnight (UTC), so the data holds still through a day of previews.
"""

import hashlib
import json
import random
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from zm_api import approvals, cases, kpis, notifications, tasks, workdays
from zm_compiler.forms import percent_checks
from zm_schema import approvals as policy
from zm_schema import formula, group_id, picks, role_group
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.groups import level_groups, region_group
from zm_schema.models import RuleTable, after_keys
from zm_schema.rules import default_row

PER_FLOW = 40
MAX_PER_FLOW = 500
"""The most cases per flow a dataset makes: the rehearsal's sample sites ask for up to 50, the
preview tests up to 400 (for shares that hold only over many cases)."""
"""Cases per flow."""
OVERDUE = 0.15
"""The share of open cases past their stage's `sla_days`."""
COMPLETED, CLOSED = 0.25, 0.10
"""The shares of completed and closed cases; the rest are open."""
DEFAULT_SLA = 7
"""Days a stage without `sla_days` takes at most, for timing only (it is never overdue)."""
PEOPLE_PER_GROUP = 3

# --- word lists (en-IN) -----------------------------------------------------------------------

CITIES: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("Bengaluru", "Karnataka", "560",
     ("Indiranagar", "Koramangala", "Jayanagar", "HSR Layout", "Whitefield", "Malleshwaram")),
    ("Mumbai", "Maharashtra", "400",
     ("Bandra West", "Andheri East", "Powai", "Lower Parel", "Chembur", "Malad West")),
    ("New Delhi", "Delhi", "110",
     ("Connaught Place", "Lajpat Nagar", "Saket", "Rajouri Garden", "Karol Bagh", "Dwarka")),
    ("Pune", "Maharashtra", "411",
     ("Koregaon Park", "Baner", "Aundh", "Viman Nagar", "Kothrud", "Hinjewadi")),
    ("Hyderabad", "Telangana", "500",
     ("Banjara Hills", "Jubilee Hills", "Gachibowli", "Kondapur", "Madhapur", "Ameerpet")),
    ("Chennai", "Tamil Nadu", "600",
     ("T. Nagar", "Adyar", "Anna Nagar", "Velachery", "Mylapore", "Nungambakkam")),
    ("Kolkata", "West Bengal", "700",
     ("Park Street", "Salt Lake", "Ballygunge", "New Town", "Gariahat", "Behala")),
    ("Ahmedabad", "Gujarat", "380",
     ("Navrangpura", "Satellite", "Bodakdev", "Prahlad Nagar", "Vastrapur", "Maninagar")),
    ("Jaipur", "Rajasthan", "302",
     ("C-Scheme", "Malviya Nagar", "Vaishali Nagar", "Mansarovar", "Raja Park", "Tonk Road")),
    ("Kochi", "Kerala", "682",
     ("Edappally", "Kakkanad", "Panampilly Nagar", "Kadavanthra", "Vyttila", "Fort Kochi")),
)  # fmt: skip
STREETS = (
    "MG Road", "100 Feet Road", "Main Road", "Station Road", "Ring Road", "High Street",
    "Church Street", "College Road", "Link Road", "Temple Road", "Market Road", "Lake Road",
)  # fmt: skip
SITES = ("High Street", "Mall", "Arcade", "Corner", "Junction", "Plaza", "Market", "Square")
FIRST = (
    "Asha", "Rohan", "Priya", "Arjun", "Meera", "Vikram", "Kavya", "Rahul", "Ananya", "Karthik",
    "Neha", "Siddharth", "Divya", "Aditya", "Pooja", "Nikhil", "Sneha", "Varun", "Isha", "Manish",
    "Lakshmi", "Farhan", "Ritu", "Sanjay", "Tanvi", "Imran", "Deepa", "Harish", "Nandini", "Gaurav",
)  # fmt: skip
LAST = (
    "Rao", "Sharma", "Iyer", "Menon", "Patel", "Reddy", "Nair", "Gupta", "Kulkarni", "Das",
    "Singh", "Khan", "Joshi", "Pillai", "Bose", "Mehta", "Verma", "Shetty", "Chatterjee", "Desai",
)  # fmt: skip
NOTES = (
    "Landlord agreed to the revised terms.",
    "Footfall looks strong on weekends.",
    "Awaiting the society NOC.",
    "Parking is shared with the neighbouring unit.",
    "Checked on site; no open issues.",
    "Power backup to be confirmed with the landlord.",
    "Signage approval applied for.",
    "Rent escalation of 5% every year, as discussed.",
)
DOCS = ("pdf", "pdf", "jpg", "xlsx", "docx")
AMOUNTS: tuple[tuple[tuple[str, ...], int, int, int], ...] = (
    # label words, low, high, rounded to
    (("rent",), 60_000, 600_000, 1_000),
    (("area", "sq ft", "sqft"), 450, 3_500, 10),
    (("frontage", "(ft)"), 15, 60, 1),
    (("(m)", "distance", "competitor"), 50, 2_000, 10),
    (("deposit",), 200_000, 2_000_000, 10_000),
    (("inr", "amount", "estimate", "total", "budget", "cost", "fee", "spend", "price"),
     50_000, 2_500_000, 500),
    (("hvac", "furniture", "civil", "kitchen", "branding", "crockery", "utilities", "licenc",
      "misc"), 40_000, 900_000, 500),
    (("count", "staff", "headcount", "seats"), 4, 40, 1),
)  # fmt: skip
TEXT_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    # label words, what the text is; the first match wins
    (("city", "town"), "city"),
    (("state",), "state"),
    (("area", "locality", "neighbourhood"), "area"),
    (("address",), "address"),
    (("site", "store", "outlet", "branch", "location"), "site"),
    (("code", " id", "number", "no."), "code"),
    (("email",), "email"),
    (("phone", "mobile"), "phone"),
    (("name", "owner", "contact"), "person"),
)


def _rng(*parts: object) -> random.Random:
    """A generator of its own for these parts: stable across runs and Python versions."""
    digest = hashlib.sha256("\x1f".join(map(str, parts)).encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))  # noqa: S311  # NOSONAR: mock data


# --- people -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    id: UUID
    name: str
    department: str
    level: int

    @property
    def initials(self) -> str:
        return "".join(p[0] for p in self.name.split()[:2]).upper()


Group = tuple[str, int]


def people(slug: str, workflow: Mapping[str, Any], seed: int) -> dict[Group, list[Person]]:
    """`PEOPLE_PER_GROUP` mock people per department and level, no name twice. The first of a
    group is who a preview as that group is."""
    rng = _rng(slug, seed, "people")
    names = [f"{first} {last}" for first in FIRST for last in LAST]
    rng.shuffle(names)
    out: dict[Group, list[Person]] = {}
    for d in workflow["org"]["departments"]:
        for lv in d["levels"]:
            group = (d["key"], lv["n"])
            out[group] = [
                Person(uuid5(NAMESPACE_URL, f"zm-preview:{slug}:{seed}:{name}"), name, *group)
                for name in (names.pop() for _ in range(PEOPLE_PER_GROUP))
            ]
    return out


# --- values -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    city: str
    state: str
    pin: str
    area: str
    street: str
    number: int


def place(rng: random.Random) -> Place:
    city, state, pin, areas = rng.choice(CITIES)
    return Place(
        city,
        state,
        f"{pin}{rng.randint(1, 99):03d}",
        rng.choice(areas),
        rng.choice(STREETS),
        rng.randint(1, 240),
    )


@dataclass(frozen=True)
class Context:
    """What a case's values are made for."""

    where: Place
    around: datetime
    """Dates fall near this (before it), or after it when `ahead` (a planned date)."""
    ahead: bool = False
    person: str = "Asha Rao"
    n: int = 1


def _has(label: str, *words: str) -> bool:
    return any(w in label for w in words)


def _label(f: Mapping[str, Any]) -> str:
    return str(f.get("label", "")).lower()


def _limits(checks: Mapping[str, Any] | None) -> dict[str, Any]:
    """The limits that are numbers; one another field gives (issue 480) isn't followed here."""
    return {k: v for k, v in (checks or {}).items() if isinstance(v, int | float)}


def _amount(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> int:
    label, checks = _label(f), _limits(f.get("validate"))
    low, high, step = next(
        ((lo, hi, st) for words, lo, hi, st in AMOUNTS if _has(label, *words)), (1, 100, 1)
    )
    low, high = max(low, checks.get("min", low)), min(high, checks.get("max", high))
    if low > high:  # the field's own bounds are outside the label's range: keep to them
        low = high = checks.get("min", checks.get("max", low))
    return min(high, max(low, round(rng.randint(low, high) / step) * step))


def _text(label: str, ctx: Context, rng: random.Random) -> str:
    w = ctx.where
    kind = next((k for words, k in TEXT_RULES if _has(label, *words)), "note")
    made: dict[str, Callable[[], str]] = {
        "city": lambda: w.city,
        "state": lambda: w.state,
        "area": lambda: w.area,
        "address": lambda: f"{w.number}, {w.street}, {w.area}, {w.city} {w.pin}",
        "site": lambda: f"{w.area} {rng.choice(SITES)}",
        "code": lambda: (
            "".join(x[0] for x in label.split()[:2]).upper() + f"-{rng.randint(1000, 9999)}"
        ),
        "email": lambda: f"{ctx.person.split()[0].lower()}@example.in",
        "phone": lambda: f"+91 9{rng.randint(100_000_000, 999_999_999)}",
        "person": lambda: ctx.person,
        "note": lambda: rng.choice(NOTES),
    }
    return made[kind]()


def _textarea(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> str:
    return _text("address", ctx, rng) if _has(_label(f), "address") else rng.choice(NOTES)


def _date(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> Any:
    shift = timedelta(days=rng.randint(7, 90) if ctx.ahead else -rng.randint(0, 30))
    day = (ctx.around + shift).date()
    if f["type"] == "date":
        return day.isoformat()
    end = day.replace(year=day.year + 3, day=min(day.day, 28)) - timedelta(days=1)
    return {"from": day.isoformat(), "to": end.isoformat()}


def _percent(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> int:
    """Within its bounds: its validate's, else 0-100 (S3-55)."""
    b = percent_checks(_limits(f.get("validate")))
    low = int(b.get("min", b.get("max", 0)))
    high = int(b.get("max", b.get("min", 100)))
    return rng.randint(low, high) if low <= high else low


def _address(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> dict[str, str]:
    w = ctx.where
    line1 = f"{w.number}, {w.street}, {w.area}"
    text = f"{line1}, {w.city}, {w.state} {w.pin}"
    return {"text": text, "line1": line1, "city": w.city, "state": w.state, "pin": w.pin}


def _document(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> Any:
    """A fake file: a name only, which opens nothing."""
    stem = str(f.get("label") or "Document")

    def doc(i: int) -> dict[str, str]:
        suffix = f" ({i})" if i else ""
        return {
            "key": f"preview/{ctx.n}/{stem}{suffix}",
            "sha256": hashlib.sha256(f"{stem}{ctx.n}{i}".encode()).hexdigest(),
            "name": f"{stem} - {ctx.where.area}{suffix}.{rng.choice(DOCS)}",
        }

    rule = f.get("document") or {}  # `forms.many_files`, on the draft's dict
    if (
        rule
        and (rule.get("min_files") or rule.get("max_files")) is not None
        and rule.get("max_files") != 1
    ):
        return [doc(i) for i in range(1, rng.randint(2, 3))]
    return doc(0)


def _choice(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> Any:
    kind = f["type"]
    if f.get("options_from"):  # a list row's text
        text = _text(_label(f), ctx, rng)
        return text if kind == "select" else [text]
    options = f.get("options") or []
    if not options:
        return None
    if kind == "select":
        return rng.choice(options)["id"]
    return [o["id"] for o in rng.sample(options, rng.randint(1, min(2, len(options))))]


def _lookup(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> dict[str, str]:
    """A made-up pick (S3-56): its label only, no source record."""
    return {"id": f"MOCK-{ctx.n}", "label": _text(_label(f), ctx, rng)}


Maker = Callable[[Mapping[str, Any], Context, random.Random], Any]
MAKERS: dict[str, Maker] = {
    "text": lambda f, ctx, rng: _text(_label(f), ctx, rng),
    "textarea": _textarea,
    "number": _amount,
    "currency": _amount,
    "percent": _percent,
    "rating": lambda f, ctx, rng: rng.choice((3, 4, 4, 4, 5, 5)),
    "date": _date,
    "date_range": _date,
    "address": _address,
    "yes_no": lambda f, ctx, rng: rng.random() < 0.8,
    "lookup": _lookup,
    "document": _document,
    "select": _choice,
    "multi_select": _choice,
}


def value(f: Mapping[str, Any], ctx: Context, rng: random.Random) -> Any:
    """A believable value of field `f` for a case; None for the types that need real records (a
    person, a table), which then show as empty."""
    make = MAKERS.get(f["type"])
    return None if make is None else make(f, ctx, rng)


# --- cases ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MockTask:
    """An open step of a mock case."""

    id: str
    """`<step id>~<case code>`: unique, as a live task id is."""
    step: Mapping[str, Any]
    stage: str
    created: datetime
    due: datetime | None
    assignee: Person | None
    groups: frozenset[str] = frozenset()
    """Its candidate groups, as the engine holds them for its case."""


@dataclass(frozen=True)
class MockStatus:
    """A business status the case was given: a department's, or its main one (None)."""

    at: datetime
    department: str | None
    key: str
    label: str


@dataclass
class MockCase:
    code: str
    flow: str
    n: int
    status: cases.CaseStatus
    created_at: datetime
    stages: list[cases.Stage]
    values: dict[str, Any]
    initiator: Person
    open: list[MockTask] = field(default_factory=list)
    events: list[cases.Event] = field(default_factory=list)
    involved: frozenset[UUID] = frozenset()
    """Who started it, submitted in it or holds a step of it: an `own` scope's cases."""
    statuses: list[MockStatus] = field(default_factory=list)

    @property
    def status_key(self) -> str | None:
        """Its business status (#231), where something in the case set one."""
        return next((s.key for s in reversed(self.statuses) if s.department is None), None)


@dataclass(frozen=True)
class Dataset:
    people: dict[Group, list[Person]]
    cases: list[MockCase]
    facts: kpis.Facts
    now: datetime


def _ancestors(stages: list[Mapping[str, Any]], key: str) -> set[str]:
    after = {s["key"]: after_keys(s.get("after", [])) for s in stages}
    found: set[str] = set()
    todo = list(after.get(key, []))
    while todo:
        k = todo.pop()
        if k not in found:
            found.add(k)
            todo += after.get(k, [])
    return found


def _target(stage: Mapping[str, Any]) -> float | None:
    """The stage's target in calendar days, for timing only: about, for one in working days."""
    days = stage.get("sla_days")
    return days * 1.5 if days and stage.get("sla_count") == "working" else days


def _sla(stage: Mapping[str, Any]) -> float:
    return stage.get("sla_days") or DEFAULT_SLA


def _starter_groups(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> list[Group]:
    """The groups that start `flow` (the first is a preview's "initiator only")."""
    return [
        (p["department"], p["level"]) for p in flow["start"]["performers"] if "department" in p
    ] or [(d["key"], d["levels"][0]["n"]) for d in workflow["org"]["departments"][:1]]


@dataclass
class _Plan:
    """Where a case stands: which stages are done, running or closed, and their days."""

    status: cases.CaseStatus
    done: set[str]
    running: set[str]
    closed: str | None
    start: dict[str, float]
    end: dict[str, float]
    origin: datetime
    """When the case started; `start` and `end` are days after it."""

    def at(self, days: float) -> datetime:
        return self.origin + timedelta(days=days)

    def state(self, key: str) -> str:
        if key in self.done:
            return "done"
        if key == self.closed:
            return "closed"
        return "open" if key in self.running else "queued"


def _schedule(
    stages: list[Mapping[str, Any]], done: set[str], started: set[str], rng: random.Random
) -> tuple[dict[str, float], dict[str, float]]:
    """Start and end (days from the case's start) of each stage run: a stage starts when the last
    stage it waits on ends; a done stage takes 30-95% of its SLA."""
    start: dict[str, float] = {}
    end: dict[str, float] = {}
    for s in stages:  # in flow order: every stage's `after` comes before it
        k = s["key"]
        if k in started:
            waits = max((end.get(a, 0.0) for a in after_keys(s.get("after", []))), default=0.0)
            start[k] = waits + rng.uniform(0, 0.5)
            if k in done:
                end[k] = start[k] + rng.uniform(0.3, 0.95) * _sla(s)
    return start, end


def _plan(
    stages: list[Mapping[str, Any]], now: datetime, rng: random.Random, at: str | None = None
) -> _Plan:
    """`at`: a stage the case is to be open in."""
    keys = [s["key"] for s in stages]
    by_key = {s["key"]: s for s in stages}
    fate = rng.random()
    status: cases.CaseStatus = (
        "completed" if fate < COMPLETED else "closed" if fate < COMPLETED + CLOSED else "open"
    )
    target = rng.choice(keys)
    if at is not None:
        status, target = "open", at
    done = set(keys) if status == "completed" else _ancestors(stages, target)
    running: set[str] = set()
    if status == "open":  # the frontier: every stage whose waits are done runs (parallel too)
        running = {
            k for k in keys if k not in done and set(after_keys(by_key[k].get("after", []))) <= done
        } | ({at} if at is not None else set())
    started = done | running | ({target} if status == "closed" else set())
    start, end = _schedule(stages, done, started, rng)
    if status == "open":
        # the earliest running stage has run `elapsed` days: past its SLA for an overdue case,
        # else within 80% of the tightest SLA, so no other running stage is overdue by accident
        first = min(running, key=lambda k: start[k])
        sla = _target(by_key[first])
        tightest = min(by_key[k].get("sla_days") or DEFAULT_SLA for k in running)
        if sla and rng.random() < OVERDUE:
            elapsed = sla * rng.uniform(1.15, 2.0)
        else:
            elapsed = rng.uniform(0.05, 0.8) * tightest
        origin = now - timedelta(days=start[first] + elapsed)
    else:
        if status == "closed":
            end[target] = start[target] + rng.uniform(0.2, 0.8) * _sla(by_key[target])
        origin = now - timedelta(days=max(end.values()) + rng.uniform(3, 300))
    closed = target if status == "closed" else None
    return _Plan(status, done, running, closed, start, end, origin)


def _manager(group: dict[Group, list[Person]], person: Person, up: int) -> Person | None:
    """`person`'s manager `up` levels up: the first person of their department's level that many
    above theirs, if it has one."""
    levels = sorted(n for d, n in group if d == person.department)
    i = levels.index(person.level) + up
    return group[(person.department, levels[i])][0] if i < len(levels) else None


def _approval_steps(workflow: Mapping[str, Any], task: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The steps of `task`'s approval chain, as the compiler makes them: id, name and approver."""
    chain = (task.get("approval") or {}).get("chain") or []
    levels = _levels(workflow)
    out = []
    for i, (aid, link) in enumerate(zip(policy.step_ids(task["id"], chain), chain, strict=True)):
        a = dict(policy.approver(link))
        if policy.dept_level(link) is not None:  # issue 502: maybe the levels above too
            a["levels"] = policy.approver_levels(chain, i, levels.get(a["department"], []))
        out.append(
            {"id": aid, "name": policy.step_name(workflow, task["name"], link), "approver": a}
        )
    return out


def _levels(workflow: Mapping[str, Any]) -> dict[str, list[int]]:
    return {d["key"]: [lv["n"] for lv in d["levels"]] for d in workflow["org"]["departments"]}


@dataclass(frozen=True)
class _Cast:
    """Who works on a case."""

    workflow: Mapping[str, Any]
    flow: Mapping[str, Any]
    group: dict[Group, list[Person]]
    initiator: Person
    values: Mapping[str, Any]
    rng: random.Random
    picked: dict[str, Person] = field(default_factory=dict)
    empty: dict[str, bool] = field(default_factory=dict)

    def unpicked(self, user_field: str) -> bool:
        """Whether nobody was picked in this case, half the time: asked of a step with a fallback
        (issue 488)."""
        if user_field not in self.empty:
            self.empty[user_field] = self.rng.random() < 0.5
        return self.empty[user_field]

    def chosen(self, user_field: str) -> Person:
        """Whom a `user` field names in this case: someone its picker lists (its `pick_from`'s
        department levels, else `tasks.pickable_department`), half the time the first of its
        first level. Mock people hold no role or region: a limit by those alone takes anyone."""
        if user_field not in self.picked:
            department = tasks.pickable_department(self.flow, user_field)
            rule = self.workflow.get("fields", {}).get(user_field, {}).get("pick_from")
            levels = [
                {k: v for k, v in e.items() if k != "region_from"}
                for e in picks.entries(rule)
                if "department" in e
            ]

            def listed(d: str, n: int) -> bool:
                if rule:
                    at = [[d, str(n)]]
                    return not levels or any(picks.matches(e, at, frozenset(), {}) for e in levels)
                return department in (None, d)

            pool = [p for (d, n), ps in sorted(self.group.items()) if listed(d, n) for p in ps]
            first = self.rng.random() < 0.5
            self.picked[user_field] = pool[0] if first else self.rng.choice(pool)
        return self.picked[user_field]

    def _candidates(self, step: Mapping[str, Any]) -> tuple[frozenset[str], Person | None]:
        """The step's candidate groups and the person it is named for, as the compiler sets them
        and the engine and the API resolve them for this case."""
        found = step.get("performer") or step["approver"]
        if found.get("initiator"):
            return frozenset(), self.initiator
        if "role" in found:
            return frozenset({role_group(found["role"])}), None
        user_field = found.get("from_field") or found.get("people_from_field")
        if user_field:
            if found.get("fallback") and self.unpicked(user_field):
                return self._candidates({"performer": found["fallback"]})
            return frozenset(), self.chosen(user_field)
        if "relative" in found:
            groups = {group_id(self.initiator.department, self.initiator.level)}
            department = next(
                d
                for d in self.workflow["org"]["departments"]
                if d["key"] == self.initiator.department
            )
            try:
                return frozenset(
                    policy.initiator_ups(department, groups, [found["up"]]).values()
                ), None
            except ValueError:  # nobody above: the top level, as `tasks.initiator_up` gives
                return frozenset({policy.top_group(department)}), None
        if "manager_of" in found:
            whose = found["manager_of"]
            person = self.initiator if whose == "initiator" else self.chosen(whose)
            boss = _manager(self.group, person, found.get("up", 1))
            if boss is not None:
                return frozenset(), boss
            back = found.get("fallback")
            return frozenset({group_id(back["department"], back["level"])} if back else ()), None
        if "region_from" in found:
            region = self.values.get(found["region_from"])
            if not isinstance(region, str):
                return frozenset(), None
            return frozenset({region_group(found["department"], found["level"], region)}), None
        if "rule" in found:
            # ponytail: the table isn't evaluated over the mock values; its default row's group
            # stands in. Evaluate it in Python if a preview has to route by rule
            row = default_row(RuleTable.model_validate(self.workflow["rules"][found["rule"]]))
            return frozenset({str(row.then[found["output"]])} if row else ()), None
        if "levels" in found:  # an approval step's (issue 502)
            return frozenset(group_id(found["department"], n) for n in found["levels"]), None
        groups = level_groups(
            _levels(self.workflow),
            found["department"],
            found["level"],
            found.get("or_above", False),
        )
        return frozenset(groups), None

    def holder(self, step: Mapping[str, Any]) -> tuple[frozenset[str], Person | None]:
        """The step's candidate groups and who holds it: the person it is named for; else, for a
        step of a department level, half the time the first of that level (whom a preview as it
        is), a quarter another of it, else nobody yet (the level's unclaimed queue)."""
        groups, named = self._candidates(step)
        if named is not None:
            return groups, named
        found = next(
            (ps for (d, n), ps in sorted(self.group.items()) if group_id(d, n) in groups), None
        )
        roll = self.rng.random()
        if not found or roll >= 0.75:
            return groups, None
        return groups, found[0] if roll < 0.5 else self.rng.choice(found[1:])


def _submitted(cast: _Cast, step: Mapping[str, Any], stage: str, at: datetime) -> cases.Event:
    by = cast.holder(step)[1] or cast.initiator
    return cases.Event(
        "submitted",
        at,
        stage=stage,
        task=step["id"],
        task_name=step.get("name"),
        by=by.id,
        by_name=by.name,
    )


def _activity(
    stages: list[Mapping[str, Any]],
    plan: _Plan,
    cast: _Cast,
    now: datetime,
    at: tuple[str, Mapping[str, Any]] | None = None,
) -> tuple[list[cases.Event], list[MockTask]]:
    """The case's activity (stage starts and ends, each step submitted) and its open steps: one
    per running stage, those before it in the stage submitted. `at`: a stage and the step that is
    to be the open one there."""
    events: list[cases.Event] = []
    open_steps: list[MockTask] = []
    rng = cast.rng
    for s in stages:
        k = s["key"]
        if k not in plan.start:
            continue
        began = plan.at(plan.start[k])
        events.append(cases.Event("stage_started", began, stage=k))
        steps = [
            step
            for t in tasks_in(stage_steps(s))
            for step in (t, *_approval_steps(cast.workflow, t))
        ]
        chosen = at[1]["id"] if at is not None and at[0] == k else None
        if chosen and all(t["id"] != chosen for t in steps):  # a broadcast's: none of the stage's
            steps.append(at[1])  # type: ignore[index]
        if k in plan.end:
            ended = plan.at(plan.end[k])
            span = ended - began
            events += [_submitted(cast, t, k, began + span * rng.uniform(0.3, 1)) for t in steps]
            kind = "stage_closed" if k == plan.closed else "stage_done"
            events.append(cases.Event(kind, ended, stage=k))
        elif steps:
            j = rng.randrange(len(steps))
            if chosen:
                j = next(n for n, t in enumerate(steps) if t["id"] == chosen)
            span = now - began
            events += [
                _submitted(cast, t, k, began + span * rng.uniform(0, 0.9)) for t in steps[:j]
            ]
            due = workdays.stage_due(began, s, _calendar(cast.workflow), (), now)
            step = steps[j]
            groups, holder = cast.holder(step)
            open_steps.append(MockTask(step["id"], step, k, began, due, holder, groups))
    return sorted(events, key=lambda e: e.at), open_steps


def _ending(workflow: Mapping[str, Any], step: Mapping[str, Any]) -> str | None:
    """The outcome of `step` that ends the case, if it has one."""
    if found := approvals.step_of(workflow, step["id"]):
        ends = found.approval.get("on_reject", "reject_case") in ("reject_case", "close_case")
        return "reject" if ends and found.approval.get("allow_reject", True) else None
    ends_at = ("@close", "@reject")
    return next((o["id"] for o in step.get("outcomes") or [] if o.get("to") in ends_at), None)


def _statuses(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    stages: list[Mapping[str, Any]],
    plan: _Plan,
    events: list[cases.Event],
) -> list[MockStatus]:
    """The statuses its stages' starts and ends and its submitted steps set, by the live rule
    (`notifications.effects`, the worker's stage edges, and issue 465 for whose each is).
    shortcut: a mock step has no outcome, so each is taken to have gone on (an approval approved,
    the first button that goes on to a later step); in the stage a case closed in, the last one
    that can end the case did, and those after it never came. Watch and cleanup steps set none."""
    submitted = {e.task: e.at for e in events if e.kind == "submitted"}
    sets: list[tuple[datetime, str | None, str | None]] = []
    for s in stages:
        k = s["key"]
        if k not in plan.start:
            continue
        edges, own = s.get("sets_status") or {}, s.get("department")
        at = plan.at(plan.start[k])
        sets.append((at, own, edges.get("start")))
        steps = [
            step for t in tasks_in(s.get("tasks")) for step in (t, *_approval_steps(workflow, t))
        ]
        ids = [step["id"] for step in steps]
        chosen = [
            next(
                (
                    o["id"]
                    for o in step.get("outcomes") or []
                    if (o.get("to") or "@end") in ("@end", *ids[i + 1 :])
                ),
                "approve",
            )
            for i, step in enumerate(steps)
        ]
        if k == plan.closed:
            able = [(i, end) for i, step in enumerate(steps) if (end := _ending(workflow, step))]
            if able:
                i, end = able[-1]
                chosen = [*chosen[:i], end]
        for step, outcome in zip(steps, chosen, strict=False):
            if step["id"] not in submitted:
                continue
            at = max(at, submitted[step["id"]])  # a stage's steps follow each other
            does = notifications.effects(workflow, flow["key"], step["id"], outcome)
            whose = notifications.department_of(workflow, flow["key"], step["id"])
            sets.append((at, whose, does.status))
        if k in plan.end and k != plan.closed:
            sets.append((plan.at(plan.end[k]), own, edges.get("end")))
    out: list[MockStatus] = []
    main: str | None = None
    for at, whose, key in sorted(sets, key=lambda x: x[0]):
        label = notifications.status_label(workflow, flow["key"], key) if key else None
        if key is None or label is None:
            continue
        if main not in (notifications.outranked_by(workflow, flow["key"], key) or ()):
            main = key
            out.append(MockStatus(at, None, key, label))
        out.append(MockStatus(at, whose, key, label))
    return out


def _case(
    slug: str, seed: int, workflow: Mapping[str, Any], flow: Mapping[str, Any], i: int,
    group: dict[Group, list[Person]], now: datetime,
    at: tuple[str, Mapping[str, Any]] | None = None,
) -> MockCase:  # fmt: skip
    rng = _rng(slug, seed, flow["key"], i)
    stages: list[Mapping[str, Any]] = flow["stages"]
    plan = _plan(stages, now, rng, at and at[0])
    pool = group.get(_starter_groups(workflow, flow)[0]) or next(iter(group.values()))
    initiator = pool[0] if rng.random() < 0.35 else rng.choice(pool)
    where = place(rng)
    starts = set(cases.start_fields(workflow, flow))
    created = plan.origin
    values: dict[str, Any] = {}
    for key, f in workflow.get("fields", {}).items():
        ahead = plan.status == "open" and key in starts and f["type"] in {"date", "date_range"}
        around = now if ahead else created + timedelta(days=rng.uniform(0, 20))
        ctx = Context(where, around, ahead, rng.choice(pool).name, i)
        found = value(f, ctx, _rng(slug, seed, flow["key"], i, key))
        if found is not None:
            values[key] = found
    formulas = {k: f["formula"] for k, f in workflow.get("fields", {}).items() if f.get("formula")}
    for _ in formulas:  # enough passes for one that reads another
        computed = {k: formula.compute(e, values) for k, e in formulas.items()}
        values |= {k: v for k, v in computed.items() if v is not None}
    cast = _Cast(workflow, flow, group, initiator, values, rng)
    events, open_steps = _activity(stages, plan, cast, now, at)
    created_event = cases.Event("created", created, by=initiator.id, by_name=initiator.name)
    involved = (
        {initiator.id}
        | {e.by for e in events if e.by}
        | {t.assignee.id for t in open_steps if t.assignee}
    )
    return MockCase(
        code="",
        flow=flow["key"],
        n=i,
        status=plan.status,
        created_at=created,
        stages=[
            cases.Stage(
                key=s["key"],
                name=s["name"],
                department=s["department"],
                state=plan.state(s["key"]),  # type: ignore[arg-type]
                started_at=plan.at(plan.start[s["key"]]) if s["key"] in plan.start else None,
                ended_at=plan.at(plan.end[s["key"]]) if s["key"] in plan.end else None,
                via=s.get("via"),
                via_name=s.get("via_name"),
                due_at=workdays.stage_due(
                    plan.at(plan.start[s["key"]]), s, _calendar(workflow), (), now
                )
                if s["key"] in plan.running
                else None,
            )
            for s in stages
        ],
        values=values,
        initiator=initiator,
        open=open_steps,
        events=[created_event, *events],
        statuses=_statuses(workflow, flow, stages, plan, events),
        involved=frozenset(involved),
    )


def _calendar(workflow: Mapping[str, Any]) -> workdays.WorkCalendar:
    """The client's working week: a preview knows none of its holidays."""
    return workdays.WorkCalendar.of(workdays.calendar_of(workflow))


def _facts(workflow: Mapping[str, Any], found: list[MockCase]) -> kpis.Facts:
    """The cases' stage history as `kpis.compute` reads a client's (S3-41)."""
    spans: list[kpis.CaseSpan] = []
    runs: list[kpis.Run] = []
    values = {(c.code, f): [(c.created_at, v)] for c in found for f, v in c.values.items()}
    for c in found:
        ends = [s.ended_at for s in c.stages if s.ended_at]
        ended = None if c.status == "open" or not ends else max(ends)
        how = None if c.status == "open" else c.status
        label = c.status_key and notifications.status_label(workflow, c.flow, c.status_key)
        spans.append(
            kpis.CaseSpan(
                c.code,
                c.flow,
                c.created_at,
                ended,
                status=c.status_key,
                status_label=label,
                end_state=how,
                ended_in=next((s.key for s in c.stages if s.state == "closed"), None),
            )
        )
        for s in c.stages:
            if s.started_at is not None:
                end_state = {"done": "completed", "closed": "closed"}.get(s.state)
                runs.append(kpis.Run(c.code, c.flow, s.key, s.started_at, s.ended_at, end_state))
    statuses: dict[tuple[str, str | None], list[tuple[datetime, str]]] = {}
    for c in found:
        for x in c.statuses:
            statuses.setdefault((c.code, x.department), []).append((x.at, x.key))
    return kpis.Facts(spans, runs, values=values, statuses=statuses)


def _make(
    slug: str, workflow: Mapping[str, Any], seed: int, now: datetime, per_flow: int
) -> Dataset:
    group = people(slug, workflow, seed)
    found = [
        _case(slug, seed, workflow, flow, i, group, now)
        for flow in tasks.flat_flows(workflow)
        for i in range(1, per_flow + 1)
    ]
    # numbered as live, in the order they started; flows sharing a code pattern share its numbers
    seqs: Counter[str] = Counter()
    patterns = {f["key"]: f["case_code"]["pattern"] for f in workflow.get("flows", [])}
    for c in sorted(found, key=lambda c: c.created_at):
        key = tasks.counter_key(patterns[c.flow])
        seqs[key] += 1
        c.code = tasks.case_code(patterns[c.flow], seqs[key])
        c.open = [replace(t, id=f"{t.step['id']}~{c.code}") for t in c.open]
    found.sort(key=lambda c: c.created_at, reverse=True)  # newest first, as the case list
    return Dataset(group, found, _facts(workflow, found), now)


def step_at(
    workflow: Mapping[str, Any], step_id: str
) -> tuple[Mapping[str, Any], str, Mapping[str, Any]] | None:
    """The flow, stage and step (a broadcast's and an approver's too) with this id."""
    for flow in tasks.flat_flows(workflow):
        for s in flow["stages"]:
            for t in tasks_in(stage_steps(s)):
                for step in (t, *_approval_steps(workflow, t)):
                    if step["id"] == step_id:
                        return flow, s["key"], step
        for b in flow.get("broadcasts") or []:
            if b["step"]["id"] == step_id:
                return flow, b["stages"][0], b["step"]
    return None


def with_step(
    slug: str, workflow: Mapping[str, Any], seed: int, data: Dataset, step_id: str, n: int
) -> MockCase | None:
    """A case beside `data`'s that has the step open (issue 740): sample cases are at random
    points, so none of them may. The `n`th such case: each has another region, starter and
    answers."""
    found = step_at(workflow, step_id)
    if found is None:
        return None
    flow, stage, step = found
    case = _case(slug, seed, workflow, flow, MAX_PER_FLOW + n, data.people, data.now, (stage, step))
    patterns = {f["key"]: f["case_code"]["pattern"] for f in workflow.get("flows", [])}
    shared = tasks.counter_key(patterns[flow["key"]])
    used = sum(tasks.counter_key(patterns[c.flow]) == shared for c in data.cases)
    case.code = tasks.case_code(patterns[flow["key"]], used + 1)
    case.open = [replace(t, id=f"{t.step['id']}~{case.code}") for t in case.open]
    return case


_MADE: OrderedDict[tuple, Dataset] = OrderedDict()
_MADE_MAX = 8  # datasets kept, per API process


def anchor(day: date) -> datetime:
    """The mock data's "now": midnight (UTC) of `day`."""
    return datetime.combine(day, time(), UTC)


def dataset(
    slug: str, workflow: Mapping[str, Any], seed: int, day: date,
    per_flow: int = PER_FLOW,
) -> Dataset:  # fmt: skip
    """The mock dataset of `workflow`, remembered per API process by its content. `per_flow` is
    held to 1..`MAX_PER_FLOW` here too, whatever the caller checked: it bounds the work."""
    per_flow = max(1, min(per_flow, MAX_PER_FLOW))
    digest = hashlib.sha256(json.dumps(workflow, sort_keys=True, default=str).encode()).digest()
    key = (slug, digest, seed, day, per_flow)
    found = _MADE.get(key)
    if found is None:
        found = _MADE[key] = _make(slug, workflow, seed, anchor(day), per_flow)
        while len(_MADE) > _MADE_MAX:
            _MADE.popitem(last=False)
    _MADE.move_to_end(key)
    return found

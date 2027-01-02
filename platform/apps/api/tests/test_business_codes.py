"""Issue 482: a case by the value of a unique field, and who may know it."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import business_codes, cases, hooks, releases, tasks, uniques
from zm_api.errors import NotFound
from zm_schema.uniques import fingerprint, rules_for

RULE = {"key": "ca", "fields": ["ca"]}


def flow(key: str, field: str | None, *rules: dict[str, Any]) -> dict[str, Any]:
    code = {"pattern": f"{key}-{{seq:3}}", **({"field": field} if field else {})}
    return {"key": key, "case_code": code, "unique": list(rules)}


def case(code: str, of: str) -> tasks.Case:
    return tasks.Case(uuid.uuid4(), code, of, 1, "pi", None)  # type: ignore[arg-type]


class World:
    """Cases with what they hold, by flow; `find` reads the live release's rules."""

    def __init__(self, mp: pytest.MonkeyPatch, *flows: dict[str, Any]) -> None:
        fields = {"ca": {"type": "text"}, "no": {"type": "number"}, "x": {"type": "text"}}
        self.wf = {"schema_version": 9, "flows": list(flows), "fields": fields}
        self.cases: dict[str, tuple[tasks.Case, dict[str, Any]]] = {}

        async def active(_: Any) -> Any:
            return SimpleNamespace(workflow=self.wf, forms={})

        async def by_code(_: Any, codes: Any) -> dict[str, tasks.Case]:
            return {c: self.cases[c][0] for c in codes if c in self.cases}

        async def every_holder(_: Any, rule: Any, wanted: str) -> list[str]:
            return [
                code
                for code, (c, values) in self.cases.items()
                if rule in rules_for(self.wf, c.flow) and fingerprint(rule, values) == wanted
            ]

        mp.setattr(releases, "active_release", active)
        mp.setattr(tasks, "_cases_by_code", by_code)
        mp.setattr(uniques, "every_holder", every_holder)

    def add(self, code: str, of: str, **values: Any) -> None:
        self.cases[code] = (case(code, of), values)

    def find(self, code: str) -> list[str]:
        found = asyncio.run(business_codes.find(None, code))  # type: ignore[arg-type]
        return [c.code for c in found]


def test_a_case_is_found_by_what_its_rule_takes_as_the_same_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE))
    w.add("S-1", "site", ca="CA-101")
    w.add("S-2", "site")  # not filled in yet: only its case code names it
    assert w.find("CA-101") == w.find("ca 101") == ["S-1"]
    assert w.find("CA-102") == w.find("") == w.find("S-2") == []


def test_a_number_and_a_flow_without_a_business_code(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, flow("po", "no", RULE | {"fields": ["no"]}), flow("site", None, RULE))
    w.add("P-1", "po", no=1010)
    w.add("S-1", "site", ca="CA-101")
    assert w.find("1010") == w.find("1010.0") == ["P-1"]
    assert w.find("PO 1010") == []
    assert w.find("CA-101") == []  # unique, but no code
    for odd in ("1e1000000", "1E9999999", "NaN", "Infinity", "1_010", "9" * 31):
        assert w.find(odd) == []


def test_a_code_two_flows_use_finds_a_case_of_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE), flow("vendor", "x", {**RULE, "fields": ["x"]}))
    w.add("S-1", "site", ca="A1")
    w.add("V-1", "vendor", x="A1")
    assert sorted(w.find("A1")) == ["S-1", "V-1"]


def test_a_case_is_found_though_another_flows_rule_covers_it_with_the_same_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on #648: both rules bind both flows, and the case holds one value in both fields."""
    ca = RULE | {"across": ["vendor"]}
    ref = {"key": "ref", "fields": ["x"], "across": ["site"]}
    w = World(monkeypatch, flow("site", "ca", ca), flow("vendor", "x", ref))
    w.add("S-1", "site", ca="A1", x="A1")
    assert w.find("A1") == ["S-1"]


def test_a_rule_over_a_flow_whose_code_is_another_field_doesnt_name_its_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE | {"across": ["old"]}), flow("old", None))
    w.add("O-1", "old", ca="CA-1")
    assert w.find("CA-1") == []


def test_the_inbox_has_the_code_only_for_who_may_see_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE), flow("old", None))
    w.add("S-1", "site", ca="CA-101")
    w.add("O-1", "old")
    unseen: set[str] = set()

    def gives(value: Any) -> Any:
        async def give(*_: Any, **__: Any) -> Any:
            return value

        return give

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(tasks, "_workflows", gives({1: w.wf}))
    monkeypatch.setattr(tasks, "person", gives(SimpleNamespace(levels={})))
    monkeypatch.setattr(tasks, "hidden_fields", lambda *_: set())
    monkeypatch.setattr(cases, "_start_forms", gives({}))
    monkeypatch.setattr(cases, "unseen_fields", lambda *_: unseen)
    monkeypatch.setattr(cases, "_latest_values", gives({w.cases["S-1"][0].id: {"ca": "CA-101"}}))
    items = [
        tasks.TaskItem("t", "Step", of, code, None, None, None, None)  # type: ignore[arg-type]
        for code, of in (("S-1", "site"), ("O-1", "old"))
    ]
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))

    def codes() -> list[str | None]:
        listed = asyncio.run(business_codes.on_tasks(ctx, uuid.uuid4(), items))
        return [t.business_code for t in listed]

    assert codes() == ["CA-101", None]
    unseen.add("ca")
    assert codes() == [None, None]


def test_an_unknown_code_is_a_404(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE), flow("vendor", "x", {**RULE, "fields": ["x"]}))
    w.add("S-1", "site", ca="A1")
    w.add("V-1", "vendor", x="A1")

    async def none(*_: Any, **__: Any) -> Any:
        return []

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(tasks, "list_tasks", none)
    monkeypatch.setattr(tasks, "person", none)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))
    with pytest.raises(NotFound):
        asyncio.run(cases.get_case(ctx, uuid.uuid4(), "nope"))


def test_a_link_opens_the_one_case_with_its_code_the_reader_may_see(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE), flow("vendor", "x", {**RULE, "fields": ["x"]}))
    w.add("S-1", "site", ca="A1")
    w.add("S-2", "site", ca="A1")  # a clash the owner kept
    w.add("V-1", "vendor", x="A1")
    theirs: set[str] = set()
    real = cases.get_case

    async def opened(ctx: Any, who: Any, code: str, named_by: str | None = None) -> Any:
        if named_by is None:
            return await real(ctx, who, code)
        assert named_by == ("x" if code == "V-1" else "ca")
        if code not in theirs:
            raise NotFound("No such case")
        return SimpleNamespace(row=SimpleNamespace(code=code))

    async def none(*_: Any, **__: Any) -> Any:
        return []

    @asynccontextmanager
    async def connect() -> Any:
        yield None

    monkeypatch.setattr(cases, "get_case", opened)
    monkeypatch.setattr(tasks, "list_tasks", none)
    monkeypatch.setattr(tasks, "person", none)
    ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))

    def link() -> Any:
        return asyncio.run(real(ctx, uuid.uuid4(), "A1"))

    for one in ("S-1", "S-2", "V-1"):
        theirs = {one}
        assert link().row.code == one
    theirs = {"S-1", "S-2"}
    with pytest.raises(NotFound) as e:
        link()
    assert e.value.detail == "More than one case has that code: S-1, S-2"


@pytest.mark.parametrize(
    ("ended", "meant"),
    [
        (set(), None),  # a kept clash: an event for either is for someone to settle
        ({"S-1"}, "S-2"),
        ({"S-2"}, "S-1"),
        ({"S-1", "S-2"}, None),
    ],
)
def test_an_event_never_goes_to_the_first_of_two_cases_with_its_code(
    monkeypatch: pytest.MonkeyPatch, ended: set[str], meant: str | None
) -> None:
    w = World(monkeypatch, flow("site", "ca", RULE))
    w.add("S-1", "site", ca="CA-101")
    w.add("S-2", "site", ca="CA-101")
    assert w.find("CA-101") == ["S-1", "S-2"]
    over = {w.cases[c][0].id for c in ended}

    async def ending(_: Any, case_id: uuid.UUID) -> str:
        return "completed" if case_id in over else "open"

    async def workflow(*_: Any) -> dict[str, Any]:
        return w.wf

    monkeypatch.setattr(uniques, "ending", ending)
    monkeypatch.setattr(hooks, "_case_workflow", workflow)
    monkeypatch.setattr(hooks, "wait_departments", lambda *_: ["legal"])
    found, why = asyncio.run(hooks._named(None, "CA-101", "signed"))  # type: ignore[arg-type]
    assert (found and found.code, why) == (meant, "" if meant else hooks.SEVERAL)


def test_a_preview_takes_a_code_as_the_rule_does() -> None:
    """Greptile on #648: an owner may trust a link they tried in preview."""
    fields = {"ca": {"type": "text"}, "no": {"type": "number"}}
    exact = flow("site", "ca", RULE | {"match": "exact"})
    number = flow("po", "no", RULE | {"fields": ["no"]})
    wf = {"flows": [exact, number, flow("vendor", "ca", RULE)], "fields": fields}
    assert business_codes.names(wf, "site", "CA-101", "CA-101")
    assert not business_codes.names(wf, "site", "CA-101", "ca 101")
    assert business_codes.names(wf, "vendor", "CA-101", "ca 101")
    assert business_codes.names(wf, "po", 1010, "1010.0")
    assert not business_codes.names(wf, "po", 1010, "PO 1010")
    assert not business_codes.names(wf, "old", "CA-101", "CA-101")

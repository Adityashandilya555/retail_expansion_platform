"""Issue 539: what the build checks stop, decided in one place."""

import asyncio
import copy
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import checks, connections, drafts, outbound
from zm_api.checks import Kept, Pass, decide
from zm_api.errors import UnprocessableContent
from zm_api.templates import load_templates
from zm_schema import Gap, coverage, migrate
from zm_schema.coverage import RULES

from .test_publish_unit import matrix_retail

pytestmark = pytest.mark.usefixtures("real_checks")

BY = Pass("Agreed with the client", uuid.uuid4(), "Asha", datetime(2026, 12, 22, tzinfo=UTC))


def template(key: str) -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == key))


def gap(rule: str, message: str = "a problem", **more: Any) -> Gap:
    return Gap(rule, "error", "x", message, "", **more)


def test_every_checks_default_per_stage() -> None:
    """What stops Publish, or only Release, is the same for every check of a kind."""
    at = {
        rule: tuple(checks.stops_at(rule, Kept(), s) for s in ("rehearsal", "releasing", "live"))
        for rule in RULES
    }
    kinds = {
        "publish": ("publish", "publish", "publish"),
        "release": ("release", "publish", "publish"),
        "live": (None, "publish", "publish"),
        None: (None, None, None),
    }
    going = {rule for rule, found in RULES.items() if found.release_only}
    assert {r: s for r, s in at.items() if r not in going} == {
        rule: kinds[found.stop] for rule, found in RULES.items() if rule not in going
    }
    # issue 542: what only going live needs never stops a Publish
    assert {at[rule] for rule in going} == {("release",) * 3, (None,) * 3}


def test_a_setting_turns_a_check_up_or_down_but_never_one_that_cant_be_passed() -> None:
    kept = Kept({r: "warn" for r in RULES} | {"home_hero": "stop", "email_unchecked": "stop"})
    assert checks.stops_at("home_hero", kept, "rehearsal") == "publish"
    assert checks.stops_at("email_unchecked", kept, "rehearsal") == "release"
    for rule, found in RULES.items():
        if rule not in ("home_hero", "email_unchecked"):
            want = (
                None
                if found.passable and not found.firm
                else "release"
                if found.release_only
                else "publish"
            )
            assert checks.stops_at(rule, kept, "live") == want, rule


def test_a_check_set_to_warn_leaves_its_reason_on_each_release_it_would_have_stopped() -> None:
    """Review of #580: turned down, published and turned up again, it left no trace."""
    kept = Kept({"role_holder": "warn", "home_hero": "warn"}, relaxed={"role_holder": BY})
    gaps = [gap("role_holder"), gap("home_hero")]
    live = {c.gap.rule: c for c in decide(gaps, kept, "live")}
    assert live["role_holder"].let("publish") == BY and not live["role_holder"].stop("publish")
    assert live["home_hero"].let("publish") is None  # it only warns by default
    [paths, _] = sorted(decide(gaps, kept, "rehearsal"), key=lambda c: c.gap.rule, reverse=True)
    assert paths.let("publish") is None and paths.let("release") == BY


@pytest.mark.parametrize("stage", ["live", "rehearsal"])
def test_untested_paths_cant_be_set_to_only_warn(stage: str) -> None:
    """Issue 697: each release's own need a reason, also where an owner once set it to warn."""
    kept = Kept({"paths_proved": "warn"}, relaxed={"paths_proved": BY})
    [found] = decide([gap("paths_proved")], kept, stage)
    assert found.stop("release") and found.relaxed is None
    assert found.stop("publish") == (stage == "live")
    [passed] = decide([gap("paths_proved")], Kept(passes={found.gap.id: BY}), stage)
    assert not passed.stop("release")  # a reason for these still does


@pytest.mark.parametrize("rule", ["path_broken", "connection_unset"])
def test_a_broken_path_and_a_missing_connection_cant_be_passed(rule: str) -> None:
    one = gap(rule)
    [found] = decide([one], Kept({rule: "warn"}, {one.id: BY}), "live")
    assert found.stop("publish") and found.passed is None
    [trying] = decide([one], Kept(), "rehearsal")
    assert not trying.stop("publish") and trying.stop("release")  # shown while it is tried


def test_what_is_broken_is_cleared_by_the_same_move_and_by_no_other() -> None:
    def fails(mark: str) -> dict[str, str]:
        return {"at": mark, "step": mark, "why": "boom"}

    assert drafts.still_broken([(fails("a"), ["release"]), (fails("b"), ["release"])]) == [
        fails("a"),
        fails("b"),
    ]
    assert drafts.still_broken([(fails("a"), []), (None, ["release", "a"])]) == []
    assert drafts.still_broken([(fails("a"), []), (None, ["another"])]) == [fails("a")]
    assert drafts.still_broken([(None, ["a"]), (fails("a"), [])]) == [fails("a")]  # it broke since


def test_a_broken_path_names_the_step_and_the_engines_reason() -> None:
    doc = matrix_retail()
    runs = [
        {"at": "x", "step": "legal_dd_checklist", "why": "No outgoing sequence flow"},
        {"at": "y", "step": "start:store_launch", "why": "boom"},
        {"at": "release", "step": "", "why": "bad expression"},
    ]
    one, start, refused = checks._broken(doc, runs)
    name = next(
        t["name"] for s in doc["flows"][0]["stages"] for t in s["tasks"]
        if t.get("id") == "legal_dd_checklist"
    )  # fmt: skip
    assert one.message.startswith(f"A case fails after '{name}': No outgoing sequence flow")
    assert "fails as it starts" in start.message and "refuses this draft" in refused.message
    assert len({g.id for g in (one, start, refused)}) == 3


def test_a_pass_covers_exactly_what_was_seen() -> None:
    seen, other = gap("paths_proved", "path a isn't simulated"), gap("paths_proved", "path b")
    kept = Kept(passes={seen.id: BY})
    first, second = decide([seen, other], kept, "live")
    assert first.gap == other and first.stop("publish")
    assert second.passed == BY and not second.stop("publish") and not second.stop("release")
    changed = gap("paths_proved", "path a isn't simulated", about="another process")
    [again] = decide([changed], kept, "live")
    assert again.stop("publish")


def test_what_cant_be_passed_ignores_a_pass() -> None:
    bad = gap("page_name", "unknown field 'nope'")
    [found] = decide([bad], Kept(passes={bad.id: BY}), "rehearsal")
    assert found.passed is None and found.stop("publish")


def test_refuse_groups_each_checks_problems() -> None:
    many = [gap("paths_proved", f"path {i}", name=f"p{i}") for i in range(38)]
    found = decide([*many, gap("brief_empty", "the brief is empty")], Kept(), "rehearsal")
    with pytest.raises(UnprocessableContent) as e:
        checks.refuse(found, "publish")
    assert [x.path for x in e.value.errors or []] == ["checks.brief_empty"]
    with pytest.raises(UnprocessableContent, match="can't be released") as e:
        checks.refuse(found, "release")
    assert e.value.code == checks.STOPPED
    said = {x.path: x.message for x in e.value.errors or []}
    assert said["checks.paths_proved"] == "38 paths not proved: p0, p1, p2, p3, p4 and 33 more"
    assert checks.summary(decide([gap("invalid", f"e{i}") for i in range(5)], Kept(), "live")) == (
        "e0; e1; e2; and 2 more"
    )


@pytest.mark.parametrize("key", ["blank", "qsr", "matrix-retail"])
def test_a_template_publishes_to_a_rehearsal_client_with_nothing_passed(key: str) -> None:
    found = decide(coverage(template(key), ()), Kept(), "rehearsal")
    checks.refuse(found, "publish")
    with pytest.raises(UnprocessableContent):  # its paths, until they are proved or passed
        checks.refuse(found, "release")


class Rows:
    def __init__(self, rows: Sequence[Any]) -> None:
        self.rows = rows

    def scalars(self) -> Sequence[Any]:
        return self.rows

    def first(self) -> Any:
        return self.rows[0] if self.rows else None


class Conn:
    def __init__(self, held: Sequence[str] = (), managers: Sequence[int] = ()) -> None:
        self.held, self.managers = held, managers

    async def execute(self, sql: Any, *_: Any) -> Rows:
        return Rows(self.managers if "reports_to" in str(sql) else self.held)


def subject(doc: dict[str, Any], stage: str = "rehearsal", live: Any = None) -> checks.Subject:
    ctx: Any = SimpleNamespace(client=SimpleNamespace(stage=stage))
    wf = migrate(doc)
    read = wf.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return checks.Subject(ctx, wf, read, live)


def with_role() -> dict[str, Any]:
    doc = template("qsr")
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}, {"key": "coo", "name": "COO"}]
    task = doc["flows"][0]["stages"][0]["tasks"][0]
    task["performer"] = {"role": "cfo"}
    task["sla"] = {"due": "P1D", "escalate": [{"after": "P2D", "to": {"role": "coo"}}]}
    return doc


def test_a_role_nobody_holds_names_where_it_is_used() -> None:
    doc = with_role()
    found = asyncio.run(checks._roles(Conn(["cfo"]), subject(doc)))  # type: ignore[arg-type]
    assert [g.rule for g in found] == ["role_holder"]
    assert 'role "COO" (coo), used by the deadline of task' in found[0].message
    assert len(asyncio.run(checks._roles(Conn(), subject(doc)))) == 2  # type: ignore[arg-type]
    nobody = asyncio.run(checks._roles(Conn(), subject(template("qsr"))))  # type: ignore[arg-type]
    assert nobody == []  # no roles


def test_a_live_clients_new_role_only_warns_since_nobody_can_be_given_it_yet() -> None:
    doc = with_role()
    live = {"org": {"roles": [{"key": "coo"}]}}
    found = asyncio.run(checks._roles(Conn(), subject(doc, "live", live)))  # type: ignore[arg-type]
    assert {g.rule for g in found if "(coo)" in g.message} == {"role_holder"}
    assert {g.rule for g in found if "(cfo)" in g.message} == {"new_role"}


def test_a_deadline_to_the_holders_manager_needs_somebody_with_one() -> None:
    doc = with_role()
    task = doc["flows"][0]["stages"][0]["tasks"][0]
    task["sla"]["escalate"][0]["to"] = "holders_manager"
    [found] = asyncio.run(checks._managers(Conn(), subject(doc)))  # type: ignore[arg-type]
    assert found.rule == "deadline_nobody" and task["id"] in found.message
    assert asyncio.run(checks._managers(Conn(managers=[1]), subject(doc))) == []  # type: ignore[arg-type]


def test_shared_values_wait_for_the_owner_on_a_live_client_only() -> None:
    from zm_api.drafts import Findings
    from zm_schema.errors import Error

    clash = Findings([], [], [Error("unique.site.ca", "CA code: cases already share a value")])
    for stage, stops in (("rehearsal", False), ("live", True)):
        [found] = decide(checks._invalid(clash), Kept(), stage)
        assert found.stop("publish") is stops, stage


def test_a_connection_waits_until_it_is_set_and_tested(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 533: every step that uses it is named, wherever it stands, and nothing is called."""
    doc = template("qsr")
    send = {"connector": "http_post", "connection": "erp", "inputs": {"a": "b"}}
    first, second = ({"id": i, "name": n, "integration": send} for i, n in
                     (("one", "Create vendor"), ("two", "Send invoice")))  # fmt: skip
    doc["flows"][0]["stages"][0]["tasks"].append(first)
    when = {"field": next(iter(doc["fields"])), "op": "is_set"}
    pick = {"key": "pick", "name": "Pick", "mode": "first",
            "branches": [{"label": "Yes", "when": when, "steps": [second]}]}  # fmt: skip
    doc["flows"][0]["stages"][1]["tasks"].append(pick)
    at = subject(doc)
    kept: dict[str, connections.SetUp] = {}

    async def set_up(_conn: Any) -> dict[str, connections.SetUp]:
        return kept

    async def never(*_: Any) -> Any:
        raise AssertionError("a check called out")

    monkeypatch.setattr(connections, "set_up", set_up)
    monkeypatch.setattr(outbound, "send", never)

    def look() -> list[Gap]:
        return asyncio.run(checks._connections(None, at))  # type: ignore[arg-type]

    def test(ok: bool, said: str, day: int = 22) -> None:
        seen = connections.TestOut(at=BY.at, ok=ok, said=said)
        kept["erp"] = connections.SetUp({}, BY.at.replace(day=day), seen)

    [unset] = look()
    assert unset.rule == "connection_unset"
    kept["erp"] = connections.SetUp({}, BY.at, None)
    [untested] = look()
    test(False, "answered 401: check the secret")
    [failed] = look()
    assert (untested.rule, failed.rule) == ("connection_test",) * 2
    assert "hasn't been tested" in untested.message and "answered 401" in failed.message
    for found in (unset, untested, failed):
        assert "'erp'" in found.message and "Create vendor, Send invoice" in found.message
        [rehearsed] = decide([found], Kept(), "rehearsal")
        assert not rehearsed.stop("publish") and rehearsed.stop("release")
        assert decide([found], Kept(), "live")[0].stop("publish")
    # passed once, and set again: asked again
    test(False, "answered 401: check the secret", day=23)
    assert look()[0].message == failed.message and look()[0].id != failed.id
    test(True, "answered 405")
    assert look() == []


@pytest.mark.parametrize(
    ("advice", "stage", "stops"),
    [(False, "rehearsal", "release"), (False, "live", "publish"), (True, "rehearsal", None),
     (True, "live", None)],
)  # fmt: skip
def test_only_a_silent_overwrite_holds_up_going_live(
    advice: bool, stage: str, stops: str | None
) -> None:
    """Issue 644: the check has both, those nobody is asked about and those that only advise."""
    gap = Gap("value_overwrite", "warning", "flows[0]", "m", "add_field", advice=advice)
    [found] = decide([gap], Kept(), stage)
    assert found.stops == stops
    [set_to_stop] = decide([gap], Kept({"value_overwrite": "stop"}), stage)
    assert set_to_stop.stops == stops

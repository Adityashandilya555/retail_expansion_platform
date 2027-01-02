"""Release changes (issue 434) without the stack: sorting a site, the worker's passes
(`release_change.carry_out`) against stand-ins for the vault and the impact, the client admin's
limits, and the preview's groups. `test_release_change_integration.py` runs them on the stack."""

import asyncio
import json
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, missing_approvals, release_change
from zm_api.errors import Conflict, UnprocessableContent
from zm_api.recheck import Recheck
from zm_api.release_change import Change, ChangeIn, ChangePatch, sort

from .test_auto_move_unit import v1

FLOW = "store_launch"
FINANCE = Recheck("approval", "fin_ok", "finance", "Finance L3", "Finance L2")
ROUTE = Recheck("route", "bd_route", "bd_loi", "Shortlist", "Reject")
OWNER, ADMIN = uuid.UUID(int=1), uuid.UUID(int=2)


def site(code: str, *rechecks: Recheck, **kw: Any) -> migration.Running:
    return migration.Running(code, FLOW, rechecks=list(rechecks), **kw)


def outcome(r: migration.Running, changed: Any = None, sites: Any = None) -> tuple[str, str]:
    s = sort(r, 3, changed or {}, sites or {})
    return s.outcome, s.reason


# --- sorting a site -----------------------------------------------------------------------------


def test_a_clean_site_moves_and_a_changed_one_stays_by_default() -> None:
    assert outcome(site("MX-1"))[0] == "moves"
    assert outcome(site("MX-2", FINANCE)) == ("stays", "changed rule: left on v3")


def test_a_site_missing_an_approval_stays_with_the_reason() -> None:
    """Issue 691: ten sites, four of them past the step that got an approval."""
    why = "finished Payment details before the CFO approval was added"
    missing = Recheck("approval", "fin_pay__appr_cfo", "finance", "Not asked", "Asked", why)
    sites = [site(f"MX-{i}", *[missing] * (i > 6)) for i in range(1, 11)]
    assert Counter(outcome(r)[0] for r in sites) == {"moves": 6, "stays": 4}
    assert outcome(sites[-1]) == ("stays", f"{why}: left on v3")
    assert outcome(site("MX-2", missing, FINANCE, ROUTE))[1] == f"{why}; changed rule: left on v3"
    # the choices are the same: its key, or the site's own
    key = release_change.group_key(missing)
    assert outcome(sites[-1], {key: "keep"})[0] == "moves_keeping"
    assert outcome(sites[-1], {}, {"MX-10": "reopen"})[0] == "moves_reopening"


MISSED = Recheck("approval", "fin_pay__appr_cfo", "finance", "Not asked", "Asked", "w")
"""An approval the release added to a step the site had finished."""


def test_a_site_missing_an_approval_moves_and_is_asked_for_it() -> None:
    """Issue 844: the release's processes wait where it is missing, so asking is the default."""
    sites = [site(f"MX-{i}", *[MISSED] * (i > 6), can_ask=True) for i in range(1, 11)]
    assert Counter(outcome(r)[0] for r in sites) == {"moves": 6, "moves_asking": 4}
    r, key = sites[-1], release_change.group_key(MISSED)
    assert sort(r, 3, {}, {}).asks == (MISSED.rule,)
    assert outcome(r, {key: "keep"})[0] == "moves_keeping"
    assert outcome(r, {key: "leave"})[0] == "stays"
    # a rule that isn't an approval keeps its own default, and the strictest holds
    both = site("MX-2", MISSED, ROUTE, can_ask=True)
    route = release_change.group_key(ROUTE)
    assert outcome(both)[0] == "stays"
    assert sort(both, 3, {route: "keep"}, {}).asks == (MISSED.rule,)
    assert outcome(both, {route: "reopen"})[0] == "moves_reopening"
    # an approval its new rule wouldn't have asked isn't missing
    gone = Recheck("approval", "fin_pay__appr_cfo", "finance", "Asked", "Not asked")
    assert outcome(site("MX-2", gone, can_ask=True))[0] == "stays"


def test_each_missed_approval_follows_its_own_choice() -> None:
    other = Recheck("approval", "fin_pay__appr_legal_L2", "finance", "Not asked", "Asked", "w")
    r = site("MX-2", MISSED, other, can_ask=True)
    assert sort(r, 3, {}, {}).asks == (MISSED.rule, other.rule)
    keep = {release_change.group_key(other): "keep"}
    found = sort(r, 3, keep, {})  # type: ignore[arg-type]
    assert (found.outcome, found.asks) == ("moves_asking", (MISSED.rule,))
    # the owner's choice for the site: every approval, and the rest stays as it was decided
    own = sort(site("MX-2", MISSED, other, ROUTE, can_ask=True), 3, keep, {"MX-2": "ask"})  # type: ignore[arg-type]
    assert (own.outcome, own.asks) == ("moves_asking", (MISSED.rule, other.rule))


def test_a_step_done_before_the_import_is_not_asked_unless_someone_says_so() -> None:
    before = Recheck(
        "approval", "fin_pay__appr_cfo", "finance", "Not asked", "Asked", "w", imported=True
    )
    r, key = site("MX-2", before, can_ask=True), release_change.group_key(before)
    assert key != release_change.group_key(MISSED)
    assert outcome(r)[0] == "moves_keeping"
    assert outcome(r, {key: "ask"})[0] == "moves_asking"


def test_a_release_without_waiting_points_cant_ask() -> None:
    r, key = site("MX-2", MISSED), release_change.group_key(MISSED)
    assert outcome(r)[0] == "stays"
    assert outcome(r, {key: "ask"})[0] == "stays"
    assert outcome(r, {}, {"MX-2": "ask"})[0] == "stays"
    assert outcome(r, {key: "keep"})[0] == "moves_keeping"


def test_what_a_move_records_says_which_approvals_it_asks_for() -> None:
    other = Recheck("approval", "fin_pay__appr_legal_L2", "finance", "Not asked", "Asked", "w")
    r = site("MX-2", MISSED, other, can_ask=True)
    found = migration.settled(v1(), [r], {"MX-2": "ask"}, {"MX-2": [other.rule]})["MX-2"]
    assert (found["choice"], found["asks"]) == ("ask", [other.rule])
    every = migration.settled(v1(), [r], {"MX-2": "ask"})["MX-2"]
    assert every["asks"] == [MISSED.rule, other.rule]
    assert "asks" not in migration.settled(v1(), [r], {"MX-2": "keep"})["MX-2"]
    for nothing in (site("MX-2", ROUTE, can_ask=True), site("MX-2", MISSED)):
        with pytest.raises(UnprocessableContent, match="no approval to ask for"):
            migration.settled(v1(), [nothing], {"MX-2": "ask"})


def test_an_approvals_group_is_named_as_its_step() -> None:
    doc = v1()
    [entry] = [
        t
        for f in doc["flows"]
        for s in f["stages"]
        for t in s.get("tasks", [])
        if t.get("id") == "fin_ca_entry"
    ]
    entry["approval"] = {"chain": [{"approver": {"department": "legal", "level": 2}}]}
    x = Recheck("approval", "fin_ca_entry__appr_legal_L2", "finance", "Not asked", "Asked")
    named = release_change._rule_name(doc, FLOW, x)
    assert named == "Enter CA code, KYC and amount: Legal L2 approval"


def test_each_choice_of_its_rule_gives_its_outcome() -> None:
    key = release_change.group_key(FINANCE)
    assert key == "approval:finance:fin_ok"
    r = site("MX-2", FINANCE)
    assert outcome(r, {key: "keep"}) == ("moves_keeping", "moves, keeping what was decided")
    assert outcome(r, {key: "reopen"}) == ("moves_reopening", "moves, then its stage is redone")
    assert outcome(r, {key: "leave"})[0] == "stays"


def test_the_strictest_choice_of_its_rules_applies() -> None:
    r = site("MX-2", FINANCE, ROUTE)
    fin, route = (release_change.group_key(x) for x in (FINANCE, ROUTE))
    assert outcome(r, {fin: "keep", route: "reopen"})[0] == "moves_reopening"
    assert outcome(r, {fin: "keep", route: "leave"})[0] == "stays"
    assert outcome(r, {fin: "reopen"})[0] == "stays"  # route has no choice: leave
    assert outcome(r, {fin: "keep", route: "keep"})[0] == "moves_keeping"


def test_an_owners_choice_for_the_site_beats_its_rules() -> None:
    r = site("MX-2", FINANCE)
    fin = release_change.group_key(FINANCE)
    assert outcome(r, {fin: "leave"}, {"MX-2": "keep"})[0] == "moves_keeping"
    assert outcome(r, {fin: "keep"}, {"MX-2": "leave"})[0] == "stays"
    assert outcome(r, {fin: "keep"}, {"MX-9": "leave"})[0] == "moves_keeping"


def test_a_stage_its_rule_now_skips_cant_be_redone_so_it_stays() -> None:
    r = site("MX-2", FINANCE, keep_only=True, reopen_why="its stage's rule now skips it")
    fin = release_change.group_key(FINANCE)
    assert outcome(r, {fin: "reopen"}) == (
        "stays",
        "its stage can't be redone: its stage's rule now skips it",
    )
    assert outcome(r, {fin: "keep"})[0] == "moves_keeping"


def test_a_problem_comes_before_its_changed_decisions_the_most_severe_first() -> None:
    r = site("MX-3", FINANCE)
    r.block("later", "Fire NOC upload isn't in v4", "moves once it is past Fire NOC upload")
    fin = release_change.group_key(FINANCE)
    assert outcome(r, {fin: "keep"}) == ("later", "moves once it is past Fire NOC upload")
    r.block("fix", "No one in Finance above Ravi")
    assert outcome(r) == ("fix", "No one in Finance above Ravi")
    r.block("finishes", "It is closing", "finishes on v3: it is closing")
    assert outcome(r) == ("finishes", "finishes on v3: it is closing")
    assert r.blocked == "finishes"
    # a problem without a kind (none is added without one) counts as clearing by itself
    bare = site("MX-4", problems=["?"])
    assert (bare.blocked, outcome(bare)) == ("later", ("later", "?"))


def test_the_same_problem_twice_is_listed_once() -> None:
    r = site("MX-3")
    r.block("later", "Stage X isn't in v4", "moves once it is past X")
    r.block("later", "Stage X isn't in v4", "moves once it is past X")
    assert r.problems == ["Stage X isn't in v4"] and len(r.blocks) == 1


# --- the change ---------------------------------------------------------------------------------


def change(**kw: Any) -> Change:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "to_version": 3,
        "codes": None,
        "changed": {},
        "sites": {},
        "started_by": None,
        "started_as": None,
        "status": "open",
        "next_check_at": datetime.now(UTC),
    }
    return Change(**{**base, **kw})


def test_moves_are_by_the_owner_who_opened_it_or_who_chose_a_redo() -> None:
    assert change(started_by=OWNER, started_as="owner").by == OWNER
    assert change(started_by=ADMIN, started_as="admin").by is None  # finish_reopens: owners only
    assert change().by is None  # a publish's
    redo = {"approval:finance:fin_ok": {"choice": "reopen", "by": str(OWNER), "as": "owner"}}
    assert change(started_by=ADMIN, started_as="admin", changed=redo).by == OWNER


def test_a_client_admin_chooses_only_leave_or_keep_per_rule() -> None:
    release_change._admin_may(ChangeIn(changed={"a:b:c": "keep"}))
    with pytest.raises(UnprocessableContent, match="Z-Matrix team's"):
        release_change._admin_may(ChangeIn(changed={"a:b:c": "reopen"}))
    with pytest.raises(UnprocessableContent, match="Z-Matrix team's"):
        release_change._admin_may(ChangeIn(sites={"MX-1": "keep"}))
    owners = change(changed={"a:b:c": {"choice": "reopen", "by": str(OWNER), "as": "owner"}})
    with pytest.raises(UnprocessableContent, match="only they change it"):
        release_change._admin_may(ChangePatch(changed={"a:b:c": "leave"}), owners)
    release_change._admin_may(ChangePatch(changed={"x:y:z": "keep"}), owners)


def test_a_client_admins_preview_keeps_the_owners_redos_and_site_choices() -> None:
    fin = "approval:finance:fin_ok"
    owners = change(
        changed={
            fin: {"choice": "reopen", "by": str(OWNER), "as": "owner"},
            "route:bd_loi:bd_route": {"choice": "keep", "by": str(ADMIN), "as": "admin"},
        },
        sites={"MX-9": {"choice": "leave", "by": str(OWNER), "as": "owner"}},
    )
    body = ChangeIn(changed={fin: "keep", "route:bd_loi:bd_route": "leave"})
    out = release_change.with_owners(body, owners)
    assert out.changed == {fin: "reopen", "route:bd_loi:bd_route": "leave"}
    assert out.sites == {"MX-9": "leave"}
    assert release_change.with_owners(body, None) is body


# --- the worker carries it out ------------------------------------------------------------------


class Rows:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one_or_none(self) -> Any:
        return self.value

    scalar_one = scalar_one_or_none

    def first(self) -> Any:
        return self.value

    def mappings(self) -> "Rows":
        return self

    def one_or_none(self) -> Any:
        return self.value


class Vault:
    """The client database as `carry_out` reads and writes it: the open change, the active
    release, whether the change is due and whether a move of it failed."""

    def __init__(self, open_: Change | None, active: int = 3, due: bool = True) -> None:
        self.change, self.active, self.due = open_, active, due
        self.failed = False
        self.counts: dict[str, int] | None = None
        self.backed_off = False

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Rows:
        sql = str(statement)
        p = params or {}
        if sql.startswith("select id, to_version"):
            open_ = self.change if self.change and self.change.status == "open" else None
            return Rows(None if open_ is None else open_.__dict__)
        if sql == "select version from app.releases where active":
            return Rows(self.active)
        if sql.startswith("select next_check_at <= now()"):
            return Rows(self.due)
        if "from app.case_migrations" in sql:
            return Rows((1,) if self.failed else None)
        if sql.startswith("update app.release_changes set counts"):
            self.counts = json.loads(p["c"])
            return Rows(None)
        if sql.startswith("update app.release_changes set next_check_at"):
            self.backed_off = True
            return Rows(None)
        if sql.startswith("update app.release_changes set status"):
            assert self.change is not None
            self.change.status = p["s"]
            return Rows(None)
        raise AssertionError(sql)

    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield self

    begin = connect


def impacts(
    monkeypatch: pytest.MonkeyPatch,
    by_version: dict[int, list[migration.Running]],
    to: int = 3,
    refuse: bool = False,
) -> list[dict[str, Any]]:
    """`impact` answers `by_version` (all older releases, oldest first); each `start` is
    recorded (or refused), and its sites leave their release."""
    started: list[dict[str, Any]] = []

    async def impact(ctx: Any, *, from_version: Any = None, codes: Any = None) -> Any:
        groups = [
            migration.FromRelease(v, [c for c in cases if codes is None or c.code in codes])
            for v, cases in sorted(by_version.items())
            if cases
        ]
        return migration.Impact(to, groups)

    async def start(ctx: Any, version: int, codes: list[str], by: Any, **kw: Any) -> Any:
        if refuse:
            raise Conflict("These cases can't move: MX-1: changed meanwhile")
        started.append({"version": version, "codes": codes, "by": by, **kw})
        by_version[version] = [c for c in by_version[version] if c.code not in codes]
        return SimpleNamespace(cases=len(codes))

    monkeypatch.setattr(migration, "impact", impact)
    monkeypatch.setattr(migration, "start", start)
    return started


def run(vault: Vault) -> Counter[str]:
    return asyncio.run(release_change.carry_out(SimpleNamespace(db=vault)))  # type: ignore[arg-type]


def later(code: str, step: str = "Review site draft") -> migration.Running:
    r = site(code)
    r.block("later", f"{step} isn't in v3", f"moves once it is past {step}")
    return r


def test_nothing_happens_without_an_open_change(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]})
    assert run(Vault(None)) == Counter() and started == []


def test_the_acceptance_mix_moves_some_leaves_some_and_waits_for_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1-AC3: on v1, 7 clean sites, 2 with a changed Finance approval, 1 at a step v3 lacks;
    the client admin moves all with the defaults: the 7 move, the 2 stay, the 1 waits and the
    change stays open; it moves once past the step, with no click; switching the rule to keep
    moves the 2, keeping their decisions, and nothing is reopened."""
    clean = [site(f"MX-{n}") for n in range(1, 8)]
    changed = [site("MX-8", FINANCE), site("MX-9", FINANCE)]
    sites = {1: [*clean, *changed, later("MX-10")]}
    started = impacts(monkeypatch, sites)
    vault = Vault(change(started_by=ADMIN, started_as="admin"))

    assert run(vault) == Counter(release_change_moving=7)
    assert started[0]["codes"] == [f"MX-{n}" for n in range(1, 8)]
    assert started[0]["by"] is None and started[0]["choices"] == {}
    assert started[0]["to_version"] == 3 and started[0]["change_id"] == vault.change.id  # type: ignore[union-attr]
    assert vault.counts == {"moves": 7, "stays": 2, "later": 1}

    assert run(vault) == Counter(release_change_later=1)  # nothing moved: back off
    assert vault.backed_off and vault.change.status == "open"  # type: ignore[union-attr]

    sites[1][-1] = site("MX-10")  # past Review site draft
    assert run(vault) == Counter(release_change_moving=1)
    assert started[-1]["codes"] == ["MX-10"]

    fin = release_change.group_key(FINANCE)
    vault.change.changed = {fin: {"choice": "keep", "by": str(ADMIN), "as": "admin"}}  # type: ignore[union-attr]
    assert run(vault) == Counter(release_change_moving=2)
    assert started[-1]["choices"] == {"MX-8": "keep", "MX-9": "keep"}
    assert run(vault) == Counter(release_change_done=1)
    assert vault.change.status == "done"  # type: ignore[union-attr]


def test_only_a_site_that_is_to_move_is_let_past_an_approval_the_release_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 844: it waits on v1 for what v3 doesn't ask for; let on, the next pass moves it."""
    let: list[list[str]] = []

    async def let_past(ctx: Any, held: Any, to: int, change_id: Any) -> int:
        assert (to, change_id) == (3, vault.change.id)  # type: ignore[union-attr]
        let.append(sorted(held))
        return len(held)

    def waiting(code: str, *rechecks: Recheck) -> migration.Running:
        r = site(code, *rechecks, held_at=[("p1", "fitout", "d1")])
        r.block("later", "It waits for an approval v3 doesn't ask for there")
        return r

    monkeypatch.setattr(missing_approvals, "let_past", let_past)
    busy = waiting("MX-3")
    busy.block("later", "KYC isn't in v3")
    sites = {1: [waiting("MX-1"), waiting("MX-2", FINANCE), busy, later("MX-4")]}
    impacts(monkeypatch, sites)
    vault = Vault(change())
    assert run(vault) == Counter(release_change_let_on=1)
    assert let == [["MX-1"]] and not vault.backed_off  # MX-2 stays on v1, so it waits there


def test_an_owners_redo_moves_by_the_owner_so_the_stage_is_redone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = impacts(monkeypatch, {1: [site("MX-8", FINANCE)]})
    fin = release_change.group_key(FINANCE)
    redo = {fin: {"choice": "reopen", "by": str(OWNER), "as": "owner"}}
    vault = Vault(change(started_by=OWNER, started_as="owner", changed=redo))
    assert run(vault) == Counter(release_change_moving=1)
    assert started == [
        {
            "version": 1,
            "codes": ["MX-8"],
            "by": OWNER,  # finish_reopens repairs as them
            "to_version": 3,
            "choices": {"MX-8": "reopen"},
            "asks": {},
            "change_id": vault.change.id,  # type: ignore[union-attr]
        }
    ]


def test_the_oldest_release_moves_first_one_batch_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1"), later("MX-2")], 2: [site("MX-3")]})
    vault = Vault(change())
    assert run(vault) == Counter(release_change_moving=1)
    assert vault.counts == {"moves": 2, "later": 1}  # both releases are counted
    assert run(vault) == Counter(release_change_moving=1)
    assert [(s["version"], s["codes"]) for s in started] == [(1, ["MX-1"]), (2, ["MX-3"])]
    assert run(vault) == Counter(release_change_later=1)


def test_a_change_scoped_to_some_sites_moves_only_those(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1"), site("MX-2")]})
    vault = Vault(change(codes=["MX-2"]))
    assert run(vault) == Counter(release_change_moving=1)
    assert started[0]["codes"] == ["MX-2"]
    assert run(vault) == Counter(release_change_done=1)


def test_a_site_that_changed_since_the_sort_waits_for_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    impacts(monkeypatch, {1: [site("MX-1")]}, refuse=True)
    vault = Vault(change())
    assert run(vault) == Counter(release_change_waiting=1)  # no 409 reaches anyone
    assert vault.change.status == "open" and not vault.backed_off  # type: ignore[union-attr]


def test_a_change_not_due_isnt_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]})
    assert run(Vault(change(), due=False)) == Counter()
    assert started == []


def test_a_publish_of_another_release_supersedes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]}, to=4)
    vault = Vault(change(), active=4)
    assert run(vault) == Counter(release_change_superseded=1)
    assert vault.change.status == "superseded" and started == []  # type: ignore[union-attr]


def test_a_publish_between_the_look_and_the_impact_moves_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]}, to=4)
    vault = Vault(change())
    assert run(vault) == Counter() and started == []
    assert vault.change.status == "open"  # type: ignore[union-attr]


def test_a_move_operaton_gave_up_on_stops_the_change(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]})
    vault = Vault(change())
    vault.failed = True
    assert run(vault) == Counter(release_change_failed=1)
    assert vault.change.status == "stopped" and started == []  # type: ignore[union-attr]


def test_a_stopped_change_moves_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    started = impacts(monkeypatch, {1: [site("MX-1")]})
    assert run(Vault(change(status="stopped"))) == Counter()
    assert started == []


# --- the preview --------------------------------------------------------------------------------


class Active:
    async def execute(self, statement: Any, params: Any = None) -> Any:
        raise AssertionError(statement)

    @asynccontextmanager
    async def connect(self):  # noqa: ANN202
        yield self


def test_the_preview_groups_changed_rules_and_lists_what_happens_after_the_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noc = migration.Skipped("legal", "Legal", "legal_fire_noc", "Fire NOC upload")
    keep_only = site("MX-9", FINANCE, keep_only=True)
    sites = {
        1: [
            site("MX-1", skipped=[noc], asks=["Fire NOC number"]),
            site("MX-8", FINANCE),
            keep_only,
            later("MX-10"),
        ]
    }
    impacts(monkeypatch, sites)

    async def active_release(conn: Any) -> Any:
        return SimpleNamespace(workflow=v1())

    monkeypatch.setattr(release_change.releases, "active_release", active_release)
    ctx: Any = SimpleNamespace(db=Active())
    out = asyncio.run(release_change.preview(ctx, ChangeIn()))
    assert out.counts == {
        "moves": 1,
        "moves_asking": 0,
        "moves_keeping": 0,
        "moves_reopening": 0,
        "stays": 2,
        "later": 1,
        "fix": 0,
        "finishes": 0,
    }
    [group] = out.groups
    assert (group.rule_name, group.stage_name) == ("fin_ok", "Finance - CA code")  # no fin_ok
    assert (group.key, group.sites, group.choice, group.can_reopen) == (
        "approval:finance:fin_ok",
        ["MX-8", "MX-9"],
        "leave",
        True,  # MX-8's stage can be redone
    )
    assert [(p.was, p.now, p.count) for p in group.pairs] == [("Finance L3", "Finance L2", 2)]
    assert [(s.code, s.outcome, s.reason) for s in out.sites][-1] == (
        "MX-10",
        "later",
        "moves once it is past Review site draft",
    )
    # only the sites that move: their new steps passed by, and the details they're asked
    [stage] = out.not_run
    assert (stage.stage, [(x.name, x.sites) for x in stage.steps]) == (
        "legal",
        [("Fire NOC upload", ["MX-1"])],
    )
    assert [(a.label, a.sites) for a in out.asked] == [("Fire NOC number", ["MX-1"])]

    keep = asyncio.run(
        release_change.preview(ctx, ChangeIn(changed={"approval:finance:fin_ok": "keep"}))
    )
    assert (keep.counts["moves_keeping"], keep.counts["stays"]) == (2, 0)

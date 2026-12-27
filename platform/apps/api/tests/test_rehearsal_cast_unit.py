"""The rehearsal cast (#359) without a database: one member per persona, managers and the test
client admin; every rehearsal route refused unless the client is in rehearsal; `seed_users` with
the test password."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import auth, drafts, reassign, rehearsal, users
from zm_api.errors import Conflict, UnprocessableContent
from zm_api.registry import Client

from .conftest import bearer, token
from .test_rehearsal_unit import PASSWORD, app_for, rehearsing

TEMPLATE = Path(__file__).resolve().parents[3] / "packages/templates/matrix-retail/workflow.json"


def matrix_retail() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text())


def test_the_cast_is_one_member_per_persona_with_managers_and_one_admin() -> None:
    cast = rehearsal.cast_of("pilot", matrix_retail())
    people = {r["email"]: r for r in cast}
    assert len(people) == len(cast) == 13  # 6 departments × 2 levels + Management L1
    assert rehearsal.cast_of("pilot", matrix_retail()) == cast  # same persona, same email
    l1, l2 = people["legal.l1@pilot.rehearsal.test"], people["legal.l2@pilot.rehearsal.test"]
    assert (l1["name"], l1["memberships"], l1["roles"]) == (
        "Legal L1",
        [{"department": "legal", "level": 1, "region": None}],
        [],
    )
    assert l1["reports_to"] == l2["email"] and l2["reports_to"] is None
    assert [r["email"] for r in cast if r["admin"]] == ["management.l1@pilot.rehearsal.test"]


def test_regions_and_roles_are_members_too() -> None:
    doc = matrix_retail()
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO", "department": "legal"}]
    cast = {r["email"]: r for r in rehearsal.cast_of("pilot", doc)}
    cfo = cast["legal.l2.cfo@pilot.rehearsal.test"]
    assert (cfo["roles"], cfo["memberships"][0]["level"], cfo["admin"]) == (["cfo"], 2, False)


def test_without_an_admin_level_the_first_top_level_is_the_admin() -> None:
    doc = matrix_retail()
    doc["org"]["departments"] = [d for d in doc["org"]["departments"] if d["key"] != "management"]
    admins = [r["email"] for r in rehearsal.cast_of("pilot", doc) if r["admin"]]
    assert admins == ["bd.l2@pilot.rehearsal.test"]


@pytest.mark.parametrize("stage", ["live", "releasing"])
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "cast", None),
        ("get", "members", None),
        ("post", "members", {"name": "Asha", "department": "legal", "level": 1}),
        ("get", "sites", None),
        ("post", "sites", {"flow": "store_launch", "count": 20}),
        ("post", f"sites/{uuid.UUID(int=1)}/undo", None),
    ],
)
def test_every_rehearsal_route_is_a_409_unless_the_client_is_in_rehearsal(
    stage: str,
    method: str,
    path: str,
    body: dict[str, Any] | None,
    rows: dict[str, Client],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pilot = replace(rows["pilot-local"], stage=stage)
    api = app_for({**rows, "pilot-local": pilot}, monkeypatch)

    async def get_client(_conn: Any, by: str, value: Any) -> Client | None:
        return pilot if (by, value) == ("id", pilot.id) else None

    monkeypatch.setattr(drafts, "get_client", get_client)
    url = f"/owner/clients/{pilot.id}/rehearsal/{path}"
    owner = bearer(token("owner", client=None))
    response = api.request(method, url, json=body, headers=owner)
    assert (response.status_code, response.json()["detail"]) == (409, rehearsal.NOT_REHEARSAL)
    as_user = bearer(token("client"))  # and only the owner
    assert api.request(method, url, json=body, headers=as_user).status_code == 403


class _Users:
    """`app.users` for `seed_users`: `existing` emails → (id, rehearsal); an email in `raced` is
    inserted by someone else between this run's select and insert."""

    def __init__(self, existing: dict[str, tuple[uuid.UUID, bool]] | None = None, raced=()):
        self.existing, self.raced = dict(existing or {}), set(raced)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, sql: object, params: dict[str, Any]) -> Any:
        sql = str(sql)
        self.calls.append((sql, params))
        found: Any = None
        if sql.startswith("select id, rehearsal from app.users"):
            found = self.existing.get(params["e"])
        elif sql.startswith("insert into app.users"):
            if params["e"] in self.raced:
                self.existing[params["e"]] = (uuid.uuid4(), True)
            else:
                found = uuid.uuid4()
                self.existing[params["e"]] = (found, params["r"])
        return SimpleNamespace(first=lambda: found, scalar_one_or_none=lambda: found)

    def seed(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], **kw: Any) -> Any:
        @asynccontextmanager
        async def begin() -> Any:
            yield self

        async def sync_user(*_: object) -> None:
            return None

        monkeypatch.setattr(users, "sync_user", sync_user)
        ctx = SimpleNamespace(db=SimpleNamespace(begin=begin), client=SimpleNamespace(slug="pilot"))
        return asyncio.run(users.seed_users(ctx, rows, **kw))  # type: ignore[arg-type]

    def updates(self) -> list[dict[str, Any]]:
        return [p for s, p in self.calls if "reports_to = coalesce" in s]


def test_seeding_with_the_test_password_marks_rehearsal_users_and_links_managers_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _Users()
    rows = [
        {"email": "a@x.test", "name": "A", "department": "legal", "level": 1,
         "reports_to": "b@x.test", "region": "west", "role": "cfo"},
        {"email": "b@x.test", "name": "B", "department": "legal", "level": 2, "admin": True},
    ]  # fmt: skip
    seeded = db.seed(monkeypatch, rows, password="the-pass", rehearsal=True)
    assert [s.password for s in seeded] == ["the-pass", "the-pass"]
    inserts = [p for s, p in db.calls if s.startswith("insert into app.users")]
    assert all(p["r"] is True and auth._verify(p["h"], "the-pass") for p in inserts)
    assert any(
        s.startswith("insert into app.role_holders") and p["r"] == "cfo" for s, p in db.calls
    )
    links = [i for i, (s, _) in enumerate(db.calls) if "reports_to = coalesce" in s]
    assert len(links) == 2 and links[0] > max(  # after both users: B exists when A is linked
        i for i, (s, _) in enumerate(db.calls) if s.startswith("insert into app.users")
    )
    again = db.seed(monkeypatch, rows, password="the-pass", rehearsal=True)  # rerun: same people
    assert [s.id for s in again] == [s.id for s in seeded] and len(db.updates()) == 4


def test_a_rehearsal_run_never_touches_a_real_user(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _Users({"b@x.test": (uuid.uuid4(), False)})
    rows = [{"email": "b@x.test", "name": "B", "department": "legal", "level": 2, "admin": True}]
    with pytest.raises(Conflict, match="b@x.test"):
        db.seed(monkeypatch, rows, password="the-pass", rehearsal=True)
    assert [s for s, _ in db.calls if not s.startswith("select")] == []  # the run changes nothing


def test_the_cast_marks_who_it_makes_and_brings_back_only_who_it_retired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 529: a member added by hand who has a persona's email stays unmarked."""
    by_hand = uuid.uuid4()
    db = _Users({"b@x.test": (by_hand, True)})
    rows = [{"email": f"{x}@x.test", "name": x, "department": "legal", "level": 1} for x in "ab"]
    db.seed(monkeypatch, rows, password="p", rehearsal=True, cast=True)
    [made] = [p for s, p in db.calls if s.startswith("insert into app.users")]
    assert (made["e"], made["c"]) == ("a@x.test", "member")
    [(sql, back)] = [(s, p) for s, p in db.calls if "cast_as = 'member'" in s]
    assert back == {"id": by_hand} and sql.endswith(
        "cast_as = 'retired' and status = 'deactivated'"
    )
    db = _Users()
    db.seed(monkeypatch, rows, password="p", rehearsal=True)  # added by hand
    assert [p["c"] for s, p in db.calls if s.startswith("insert into app.users")] == [None, None]


def _person(email: str, *, made: bool = True, admin: bool = False) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), email=email, made=made, admin=admin)


def test_the_cast_retires_who_it_made_and_the_draft_no_longer_needs() -> None:
    kitchen, legal = _person("kitchen.l1@x.test"), _person("Legal.L1@x.test")
    hand = _person("asha@x.test", made=False, admin=True)
    assert rehearsal.leaving([kitchen, legal, hand], ["legal.l1@x.test"]) == [kitchen.id]
    # the client keeps an active client admin
    boss, new = _person("boss.l1@x.test", admin=True), _person("legal.l2@x.test", admin=True)
    assert rehearsal.leaving([boss, kitchen], ["legal.l2@x.test"]) == [kitchen.id]
    assert rehearsal.leaving([boss, new], ["legal.l2@x.test"]) == [boss.id]


def test_a_retired_members_steps_go_to_their_group_even_after_a_failed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kitchen, earlier, system = _person("kitchen.l1@x.test"), uuid.uuid4(), uuid.uuid4()
    did: list[tuple[str, uuid.UUID]] = []

    class Vault:
        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

        connect = begin

        async def execute(self, sql: object, params: dict[str, Any] | None = None) -> Any:
            if "for update" in str(sql):
                return SimpleNamespace(all=lambda: [kitchen])
            if str(sql).startswith("update"):
                assert params is not None and "cast_as = 'retired'" in str(sql)
                did.append(("retired", params["id"]))
                return None
            gone = [
                SimpleNamespace(id=earlier, unsynced=False),
                SimpleNamespace(id=kitchen.id, unsynced=True),
            ]
            return SimpleNamespace(all=lambda: gone)

    def step(name: str) -> Any:
        async def one(_: Any, who: uuid.UUID, *__: Any) -> None:
            did.append((name, who))

        return one

    async def hand_over(_: Any, who: uuid.UUID, to: Any, by: uuid.UUID) -> int:
        assert (to, by) == (None, system)
        did.append(("steps", who))
        if who == earlier:
            raise reassign.Busy
        return 1

    async def system_user(_: Any) -> uuid.UUID:
        return system

    monkeypatch.setattr(rehearsal.people, "deactivate", step("deactivated"))
    monkeypatch.setattr(rehearsal.junk, "lapse", step("lapsed"))
    monkeypatch.setattr(rehearsal.delegation, "hand_over", hand_over)
    monkeypatch.setattr(rehearsal.hooks, "_system_user", system_user)
    monkeypatch.setattr(rehearsal, "sync_user", step("mirrored"))
    ctx = SimpleNamespace(db=Vault(), client=SimpleNamespace(slug="pilot"))
    with pytest.raises(reassign.Busy):  # said once the others are done: pressed again, it goes on
        asyncio.run(rehearsal.retire(ctx, ["legal.l1@x.test"]))  # type: ignore[arg-type]
    assert did == [
        ("retired", kitchen.id),
        ("deactivated", kitchen.id),
        ("lapsed", kitchen.id),
        ("steps", earlier),
        ("steps", kitchen.id),
        ("mirrored", kitchen.id),
    ]


def test_a_demo_run_links_only_the_users_it_created(monkeypatch: pytest.MonkeyPatch) -> None:
    real = uuid.uuid4()
    db = _Users({"b@x.test": (real, False)})
    rows = [
        {"email": "b@x.test", "name": "B", "department": "legal", "level": 2, "admin": True},
        {"email": "a@x.test", "name": "A", "department": "legal", "level": 1,
         "reports_to": "b@x.test"},
    ]  # fmt: skip
    db.seed(monkeypatch, rows)
    assert [p["id"] for p in db.updates()] != [real] and len(db.updates()) == 1  # only A's link


def test_only_new_refuses_an_email_someone_has_even_one_added_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"email": "a@x.test", "name": "A", "department": "legal", "level": 1}
    for db in (_Users({"a@x.test": (uuid.uuid4(), True)}), _Users(raced={"a@x.test"})):
        with pytest.raises(Conflict, match="a@x.test"):
            db.seed(monkeypatch, [row], password="p", rehearsal=True, only_new=True)
        assert not any(s.startswith("insert into app.memberships") for s, _ in db.calls)


class _Vault:
    """The client vault for the route bodies: `taken` emails exist, `rehearsal` ids are members."""

    def __init__(self, taken: set[str] = frozenset(), members: dict[uuid.UUID, str] | None = None):
        self.taken, self.members = taken, members or {}
        self.locks = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield self

    retired: frozenset[str] = frozenset()
    busy = False
    """Another cast is being made."""
    locks: list[str]

    async def commit(self) -> None:
        pass

    async def execute(self, sql: object, params: dict[str, Any] | None = None) -> Any:
        if "advisory" in str(sql):
            self.locks.append("free" if "unlock" in str(sql) else "take")
            return SimpleNamespace(scalar_one=lambda: not self.busy)
        if "cast_as = 'retired'" in str(sql):
            return SimpleNamespace(first=lambda: params["e"] in self.retired or None)
        assert "where id = :id and rehearsal" in str(sql) and params is not None
        # the manager; seed_users checks the email
        found = self.members.get(params["id"])
        return SimpleNamespace(scalar_one_or_none=lambda: found, first=lambda: found)


def _routes(monkeypatch: pytest.MonkeyPatch, vault: _Vault, rows: dict[str, Client]) -> Any:
    """`rehearsal`'s routes over `vault`, the matrix-retail draft and a recording `seed_users`."""
    seeded: list[tuple[list[dict[str, Any]], dict[str, Any]]] = []

    async def draft_release(_ctx: Any) -> Any:
        return SimpleNamespace(workflow=matrix_retail())

    async def seed_users(_ctx: Any, people: list[dict[str, Any]], **kw: Any) -> list[Any]:
        if kw.get("only_new") and people[0]["email"] in vault.taken:
            raise Conflict(f"{people[0]['email']} is taken")
        seeded.append((people, kw))
        return [users.Seeded(p["email"], uuid.uuid4(), kw["password"]) for p in people]

    async def listed(_conn: Any, where: str, **params: Any) -> list[str]:
        return [where]

    monkeypatch.setattr(rehearsal.preview, "draft_release", draft_release)
    monkeypatch.setattr(rehearsal, "seed_users", seed_users)
    retired: list[list[str]] = []

    async def retire(_ctx: Any, needed: list[str]) -> None:
        assert seeded  # whoever takes over is there first
        retired.append(needed)

    trimmed: list[Any] = []

    async def trim(_ctx: Any, cast: list[dict[str, Any]]) -> None:
        assert not seeded or len(trimmed) == len(seeded)  # before the new positions are added
        trimmed.append(cast)

    monkeypatch.setattr(rehearsal, "retire", retire)
    monkeypatch.setattr(rehearsal, "trim", trim)
    monkeypatch.setattr(rehearsal.people, "_users", listed)
    client = rehearsing(rows["pilot-local"])
    ctx = SimpleNamespace(client=client, db=vault)
    return SimpleNamespace(ctx=ctx, seeded=seeded, retired=retired)


def test_the_cast_route_seeds_every_persona_with_the_test_password(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    r = _routes(monkeypatch, _Vault(), rows)
    out = asyncio.run(rehearsal.create_cast(uuid.uuid4(), r.ctx))
    assert out == [rehearsal.MEMBERS]  # answers every rehearsal member not retired
    [(people, kw)] = r.seeded
    assert len(people) == 13
    assert kw == {"password": PASSWORD, "rehearsal": True, "cast": True}
    assert r.retired == [[p["email"] for p in people]]  # all but these (issue 529)
    assert asyncio.run(rehearsal.list_members(uuid.uuid4(), r.ctx)) == [rehearsal.MEMBERS]
    with pytest.raises(Conflict, match="test password"):
        no_password = SimpleNamespace(client=rehearsing(rows["pilot-local"], password=None))
        asyncio.run(rehearsal.create_cast(uuid.uuid4(), no_password))


def test_one_cast_is_made_at_a_time(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Greptile on #652: an older one would retire whom a newer one has just made."""
    vault = _Vault()
    r = _routes(monkeypatch, vault, rows)
    asyncio.run(rehearsal.create_cast(uuid.uuid4(), r.ctx))
    assert vault.locks == ["take", "free"]
    vault.busy = True
    with pytest.raises(Conflict, match="being made right now"):
        asyncio.run(rehearsal.create_cast(uuid.uuid4(), r.ctx))
    assert len(r.seeded) == 1 and vault.locks == ["take", "free", "take"]

    async def fails(*_: Any) -> None:
        raise Conflict("busy")

    vault.busy = False
    monkeypatch.setattr(rehearsal, "retire", fails)
    with pytest.raises(Conflict, match="busy"):
        asyncio.run(rehearsal.create_cast(uuid.uuid4(), r.ctx))
    assert vault.locks[-2:] == ["take", "free"]


def test_a_member_is_checked_against_the_draft(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = uuid.uuid4()
    slug = rows["pilot-local"].slug
    vault = _Vault(taken={f"ravi@{slug}.rehearsal.test"}, members={manager: "legal.l2@x.test"})
    r = _routes(monkeypatch, vault, rows)

    def add(**body: Any) -> Any:
        return asyncio.run(rehearsal.add_member(uuid.uuid4(), rehearsal.MemberIn(**body), r.ctx))

    assert add(name="Asha Rao", department="legal", level=1, manager=manager) == "u.id = :id"
    assert add(name="Meera", department="management", level=1, admin=True) == "u.id = :id"
    [([row], _), ([admin], _)] = r.seeded
    assert (row["email"], row["reports_to"], row["admin"]) == (
        f"asha.rao@{slug}.rehearsal.test",
        "legal.l2@x.test",
        False,
    )
    assert admin["admin"] is True  # the owner picks another test client admin
    with pytest.raises(UnprocessableContent) as refused:
        add(name="X", department="nope", level=1, role="cfo", region="west", manager=uuid.uuid4())
    assert [e.path for e in refused.value.errors] == ["/department", "/region", "/role", "/manager"]
    with pytest.raises(UnprocessableContent) as refused:
        add(name="X", department="legal", level=9)
    assert [e.path for e in refused.value.errors] == ["/level"]
    with pytest.raises(Conflict, match="Email taken") as taken:
        add(name="Ravi", department="legal", level=1)
    assert [e.path for e in taken.value.errors] == ["/name"]
    assert all(kw["only_new"] for _, kw in r.seeded)  # the insert decides, not a pre-check
    assert not any(kw.get("cast") for _, kw in r.seeded) and r.retired == []  # issue 529


def test_a_name_a_retired_member_has_says_so(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody on the list has that email: the owner couldn't tell whose it is."""
    email = "kitchen.l1@pilot-local.rehearsal.test"
    vault = _Vault(taken={email})
    r = _routes(monkeypatch, vault, rows)
    body = rehearsal.MemberIn(name="Kitchen L1", department="legal", level=1)
    for retired, said in ((frozenset(), "pick another name"), ({email}, "the cast retired")):
        vault.retired = retired  # type: ignore[assignment]
        with pytest.raises(Conflict) as e:
            asyncio.run(rehearsal.add_member(uuid.uuid4(), body, r.ctx))
        assert e.value.errors and said in e.value.errors[0].message


def test_who_the_cast_made_loses_the_positions_the_draft_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The brief's Asha keeps her email, which is her name, whatever she holds."""
    asha, same = uuid.uuid4(), uuid.uuid4()
    seats = [["kitchen", 1, None], ["legal", 1, None]]
    held = [
        SimpleNamespace(
            id=asha, email="asha@x.test", seats=seats, roles=[["cfo", None], ["chef", "west"]]
        ),
        SimpleNamespace(id=same, email="legal.l1@x.test", seats=[["legal", 1, None]], roles=[]),
    ]
    legal = {"memberships": [{"department": "legal", "level": 1, "region": None}]}
    cast = [
        {"email": "Asha@x.test", **legal, "roles": ["cfo"]},
        {"email": "legal.l1@x.test", **legal, "roles": []},
    ]
    did: list[tuple[str, Any]] = []

    class Vault:
        @asynccontextmanager
        async def begin(self) -> Any:
            yield self

        connect = begin

        async def execute(self, sql: object, params: dict[str, Any]) -> Any:
            if str(sql).startswith("select 1 from app.users"):
                assert "for update" in str(sql)
                return None
            if str(sql).startswith("select department"):
                return [] if edited else [("legal", 1, None)]
            if str(sql).startswith("select role"):
                return [("cfo", None)]
            if str(sql).startswith("select"):
                assert "cast_as = 'member'" in str(sql)  # never one added by hand
                assert params == {"e": ["asha@x.test", "legal.l1@x.test"]}
                return SimpleNamespace(all=lambda: held)
            did.append((str(sql).split(" where")[0], params))
            return None

    async def hand_over(_: Any, who: Any, to: Any, _by: Any, only: Any) -> int:
        assert to is None
        did.append(("steps", who))
        if len(did) in busy:
            raise reassign.Busy
        assert only({"kitchen__L1", "kitchen__L2"}) and only({"role__chef"})
        assert not only({"legal__L1"}) and not only({"kitchen__L1", "role__cfo"})
        assert not only(set()) and not only({"finance__L1"})  # not through what she lost
        return 1

    async def system_user(_: Any) -> uuid.UUID:
        return uuid.uuid4()

    monkeypatch.setattr(rehearsal.delegation, "hand_over", hand_over)
    monkeypatch.setattr(rehearsal.hooks, "_system_user", system_user)
    ctx = SimpleNamespace(db=Vault())
    busy: set[int] = set()
    edited = False
    asyncio.run(rehearsal.trim(ctx, cast))  # type: ignore[arg-type]
    taken = [
        ("steps", asha),  # first: a refusal leaves her positions to the next cast
        ("delete from app.memberships", {"id": asha, "d": "kitchen", "n": 1}),
        ("delete from app.role_holders", {"id": asha, "r": ["chef"]}),
        ("update app.users set unsynced_since = now()", {"id": asha}),
        ("steps", asha),  # what she claimed meanwhile; she can claim none now
    ]
    assert did == taken
    # that one refused: she gets all back, so the next cast does it again
    did.clear()
    busy = {5}
    with pytest.raises(reassign.Busy):
        asyncio.run(rehearsal.trim(ctx, cast))  # type: ignore[arg-type]
    assert did[:5] == taken
    back = [p for sql, p in did[5:] if sql.startswith("insert into")]
    assert [(p.get("d"), p.get("k"), p["r"]) for p in back] == [
        ("kitchen", None, None),
        (None, "chef", "west"),
    ]  # what was taken, and nothing else: an admin may have changed the rest
    did.clear()
    edited = True  # on People, meanwhile: that stands
    with pytest.raises(reassign.Busy):
        asyncio.run(rehearsal.trim(ctx, cast))  # type: ignore[arg-type]
    assert did == taken
    did.clear()
    busy = {1}
    with pytest.raises(reassign.Busy):
        asyncio.run(rehearsal.trim(ctx, cast))  # type: ignore[arg-type]
    assert did == [("steps", asha)]

"""Sign-in pieces without a database (#22): the workspace-code rate limit and the Operaton mirror.

The mirror cases follow what Operaton 2.1.5 (our image) answered when probed: a missing profile or
group is 404, creating either twice is 400, and adding a membership twice is a 500 persistence
error, so `mirror` reads before it writes.
"""

import asyncio
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from zm_api.auth import RateLimit
from zm_api.cli import main as cli
from zm_api.operaton import OperatonClient
from zm_api.registry import Client
from zm_api.users import mirror

BASE = "http://operaton.test:8080/engine-rest"
UID = uuid.UUID("0b4c6f2e-1111-4a2b-9c3d-000000000001")
GONE = {"type": "UserNotFoundException", "message": f"User with id {UID} does not exist"}
NO_GROUP = {"type": "InvalidRequestException", "message": "Group with id legal__L1 does not exist"}


def test_users_seed_reads_only_valid_files_under_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    # refused before any database is touched (no PLATFORM_DATABASE_URL is set here)
    assert cli(["users", "seed", "--client", "pilot-local", "/etc/passwd"]) == 2
    assert cli(["users", "seed", "--client", "pilot-local", "../users.json"]) == 2
    assert "not a file inside" in capsys.readouterr().err
    (tmp_path / "bad.json").write_text(json.dumps({"users": [{"email": "x@y.z", "level": 0}]}))
    assert cli(["users", "seed", "--client", "pilot-local", "bad.json"]) == 2
    assert "level" in capsys.readouterr().err


def test_owners_create_reads_the_password_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """#187: scripts create the owner without a terminal."""
    import io

    from zm_api import cli as cli_module

    made: list[tuple[str, str, str]] = []

    async def create_owner(_platform: object, email: str, name: str, password: str) -> str:
        made.append((email, name, password))
        return "owner-id"

    class Registry:
        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(cli_module.users, "create_owner", create_owner)
    monkeypatch.setattr(cli_module, "PlatformRegistry", Registry)
    monkeypatch.setattr(cli_module.getpass, "getpass", lambda *_: pytest.fail("asked a terminal"))
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    assert cli(["owners", "create", "--email", "o@x.test", "--password-stdin"]) == 1
    assert "12 characters" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-local-password\n"))
    assert cli(["owners", "create", "--email", "o@x.test", "--password-stdin"]) == 0
    assert made == [("o@x.test", "Owner", "a-long-local-password")]


def test_rate_limit_allows_ten_a_minute_per_key() -> None:
    now = [0.0]
    limit = RateLimit(10, 60.0, clock=lambda: now[0])
    assert all(limit.allow("1.2.3.4") for _ in range(10))
    assert not limit.allow("1.2.3.4")
    assert limit.allow("5.6.7.8")  # another address has its own budget
    now[0] = 59.9
    assert not limit.allow("1.2.3.4")
    now[0] = 60.1
    assert limit.allow("1.2.3.4")


@pytest.fixture
def op() -> OperatonClient:
    return OperatonClient(BASE, auth=("zm-service", "pw"), client="pilot-local")


def body(route: respx.Route) -> dict:
    return json.loads(route.calls.last.request.content)


@respx.mock
def test_a_new_user_is_created_with_an_unusable_password_and_joins_its_group(
    op: OperatonClient,
) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(404, json=GONE)
    create = respx.post(f"{BASE}/user/create").respond(204)
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=[])
    respx.get(f"{BASE}/group/legal__L1").respond(404, json=NO_GROUP)
    group = respx.post(f"{BASE}/group/create").respond(204)
    add = respx.put(f"{BASE}/group/legal__L1/members/{UID}").respond(204)

    asyncio.run(
        mirror(op, UID, name="Legal Executive", email="l1@pilot.demo", groups={"legal__L1"})
    )

    sent = body(create)
    assert sent["profile"] == {
        "id": str(UID),
        "firstName": "Legal",
        "lastName": "Executive",
        "email": "l1@pilot.demo",
    }
    assert len(sent["credentials"]["password"]) == 32
    assert body(group) == {"id": "legal__L1", "name": "legal L1", "type": "zm"}
    assert add.called


@respx.mock
def test_an_existing_user_gets_only_the_missing_memberships_and_loses_stale_ones(
    op: OperatonClient,
) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(200, json={"id": str(UID)})
    create = respx.post(f"{BASE}/user/create").respond(204)
    # other groups an identity may hold; only the exact `<dept>__L<n>` shape is ours (Codex, #108)
    foreign = [
        "operaton-admin",
        "audit__Legacy",
        "legal__L0",
        "legal__L1x",
        "legal__L",
        "x__L1__extra",
    ]
    current = [{"id": "legal__L1"}, {"id": "bd__L1"}, *({"id": g} for g in foreign)]
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=current)
    respx.get(f"{BASE}/group/legal__L2").respond(200, json={"id": "legal__L2"})
    add_l2 = respx.put(f"{BASE}/group/legal__L2/members/{UID}").respond(204)
    add_l1 = respx.put(f"{BASE}/group/legal__L1/members/{UID}").respond(500)
    drop_bd = respx.delete(f"{BASE}/group/bd__L1/members/{UID}").respond(204)
    drop_foreign = [respx.delete(f"{BASE}/group/{g}/members/{UID}").respond(204) for g in foreign]

    groups = {"legal__L1", "legal__L2"}
    asyncio.run(mirror(op, UID, name="Legal Supervisor", email="l2@pilot.demo", groups=groups))

    assert not create.called
    assert add_l2.called and not add_l1.called  # never re-adds: Operaton answers that with a 500
    assert drop_bd.called
    assert not any(d.called for d in drop_foreign)  # only `<dept>__L<n>` groups are ours


@respx.mock
def test_a_deactivated_user_leaves_every_department_group(op: OperatonClient) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").respond(200, json={"id": str(UID)})
    respx.get(f"{BASE}/group", params={"member": str(UID)}).respond(200, json=[{"id": "legal__L1"}])
    drop = respx.delete(f"{BASE}/group/legal__L1/members/{UID}").respond(204)
    asyncio.run(mirror(op, UID, name="Former", email="x@pilot.demo", groups=set()))
    assert drop.called


@respx.mock
def test_operaton_failures_surface(op: OperatonClient) -> None:
    respx.get(f"{BASE}/user/{UID}/profile").mock(side_effect=httpx.ConnectError("down"))
    from zm_api.operaton import OperatonError

    with pytest.raises(OperatonError):
        asyncio.run(mirror(op, UID, name="X", email="x@pilot.demo", groups=set()))


class _FakeConn:
    def __init__(self, stack: "SignIn") -> None:
        self.stack = stack

    async def execute(self, sql: object, params: dict[str, object] | None = None) -> object:
        self.stack.asked.append(str(sql))
        found = self.stack.user
        if found is not None and "email = :e" in str(sql) and params != {"e": found["email"]}:
            found = None
        return SimpleNamespace(
            mappings=lambda: SimpleNamespace(one_or_none=lambda: found and dict(found)),
            scalar_one_or_none=lambda: found and found["id"],
            rowcount=0,
        )


class SignIn:
    """The app with one person, `a@zm.demo` with the password `pw`, as client user and as owner."""

    def __init__(self, rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch) -> None:
        from contextlib import asynccontextmanager

        from zm_api import auth
        from zm_api.context import Resolver
        from zm_api.main import create_app

        from .test_publish_unit import FakeRegistry

        self.pilot = rows["pilot-local"]
        self.asked: list[str] = []
        self.open = 0  # database connections in use
        self.user: dict[str, object] | None = {
            "id": UID,
            "email": "a@zm.demo",
            "status": "active",
            "rehearsal": False,
            "is_system": False,
            "password_hash": auth._hasher.hash("pw"),
            "made_by": None,  # of their link
        }
        self.now = 0.0
        stack = self

        class Db:
            @asynccontextmanager
            async def begin(self):  # noqa: ANN201
                stack.open += 1
                try:
                    yield _FakeConn(stack)
                finally:
                    stack.open -= 1

            connect = begin

        async def context(self: Resolver, row: Client) -> object:
            return SimpleNamespace(db=Db(), client=row)

        async def find_code(self: Resolver, code: str) -> Client | None:
            stack.asked.append("find_code")
            return stack.pilot if code.lower() == stack.pilot.workspace_code.lower() else None

        async def issue(*_: object) -> str:
            stack.asked.append("issue")
            return "raw"

        monkeypatch.setattr(Resolver, "context", context)
        monkeypatch.setattr(Resolver, "find_code", find_code)
        monkeypatch.setattr(auth, "_issue", issue)
        self.app = create_app(resolver=Resolver(FakeRegistry(rows)))
        self.app.state.platform = SimpleNamespace(engine=Db)
        for name, limits in (
            ("sign_in_address_limit", auth.SIGN_IN_ADDRESS),
            ("sign_in_limit", auth.SIGN_IN_ACCOUNT),
        ):
            setattr(self.app.state, name, RateLimit(*limits, clock=lambda: self.now))

    def send(self, kind: str = "client", cookie: str = "", ip: str = "10.0.0.1", **body: str):  # noqa: ANN201
        """A sign-in from its own browser: no cookie but `cookie`."""
        from fastapi.testclient import TestClient

        path, sent = "/owner/auth/login", {"email": "a@zm.demo", "password": "pw"}
        if kind == "client":
            path, sent = "/auth/login", {"workspace_code": self.pilot.workspace_code, **sent}
        headers = {"cookie": cookie} if cookie else {}
        return TestClient(self.app, client=(ip, 1)).post(path, json=sent | body, headers=headers)


@pytest.fixture
def signs(rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch) -> SignIn:
    return SignIn(rows, monkeypatch)


def device_of(response: httpx.Response) -> str:
    """The cookie that says which account the browser signed in to."""
    (found,) = [c.split(";")[0] for c in response.headers.get_list("set-cookie") if "_device=" in c]
    return found


def said(response: httpx.Response) -> dict:
    return response.json() | {"request_id": 0}


def test_the_system_user_cannot_sign_in(signs: SignIn) -> None:
    # a person with a password signs in; the system user doesn't, even with one set
    assert signs.user is not None
    assert signs.send().status_code == 200
    signs.user["is_system"] = True
    refused, wrong = signs.send(), signs.send(password="other")
    assert refused.status_code == 401
    assert said(refused) == said(wrong)  # the same 401
    signs.user["password_hash"] = None  # as the migration inserts it
    assert signs.send().status_code == 401


@pytest.mark.parametrize("kind", ["client", "owner"])
def test_an_accounts_attempts_are_limited_on_both_sign_ins(signs: SignIn, kind: str) -> None:
    """Issue 673: from any address, right or wrong, before anything is looked up or hashed."""
    tries = [signs.send(kind, ip=f"10.0.1.{n}", password="no").status_code for n in range(10)]
    assert tries == [401] * 10
    signs.asked.clear()
    signs.now = 300.0
    refused = signs.send(kind, ip="10.0.2.1", email=" A@zm.demo")  # the same account
    assert (refused.status_code, refused.headers["retry-after"]) == (429, "600")
    assert signs.asked == []
    # another account, and the same email on the other sign-in, have their own
    assert signs.send(kind, ip="10.0.2.1", email="b@zm.demo").status_code == 401
    assert signs.send("owner" if kind == "client" else "client").status_code == 200
    signs.now = 900.0  # it ends with its window: nobody clears anything
    assert signs.send(kind).status_code == 200


def test_an_addresss_attempts_are_limited_on_sign_in_and_invites(signs: SignIn) -> None:
    from fastapi.testclient import TestClient

    codes = {signs.send(email=f"p{n}@zm.demo", password="no").status_code for n in range(60)}
    assert codes == {401}
    signs.asked.clear()
    here = TestClient(signs.app, client=("10.0.0.1", 1))
    invite = {"token": "pilot-local.x", "password": "a-long-password"}
    for refused in (
        signs.send(),
        signs.send("owner"),
        here.post("/auth/invite/accept", json=invite),
    ):
        assert (refused.status_code, refused.headers["retry-after"]) == (429, "60")
    assert signs.asked == []
    assert signs.send(ip="10.0.0.2").status_code == 200


def test_forgot_password_answers_alike_before_anything_is_looked_up(
    signs: SignIn, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Issue 711: the answer is out before the lookup starts, so nothing in it, its time included,
    tells whether there is an account; and it counts as a sign-in."""
    from zm_api.context import Resolver

    async def broken(self: Resolver, code: str) -> None:
        raise RuntimeError("no such a@zm.demo")

    monkeypatch.setattr(Resolver, "find_code", broken)
    order: list[str] = []

    async def forgot(code: str, email: str) -> list[dict]:
        sent: list[dict] = []
        raw = json.dumps({"client": code, "email": email}).encode()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/auth/password/forgot",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("10.0.3.1", 1),
        }

        async def receive() -> dict:
            return {"type": "http.request", "body": raw}

        async def send(message: dict) -> None:
            order.append(message["type"])
            sent.append(message)

        await signs.app(scope, receive, send)
        return sent

    from zm_api import people

    real = people.forgot_password

    async def later(*args: object) -> None:
        order.append("looked up")
        await real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(people, "forgot_password", later)
    answers = [
        asyncio.run(forgot(code, email))
        for code, email in (
            (signs.pilot.workspace_code, "a@zm.demo"),
            (signs.pilot.workspace_code, "nobody@zm.demo"),
            ("NOPE", "a@zm.demo"),
        )
    ]
    assert [a[0]["status"] for a in answers] == [202] * 3
    assert len({a[1]["body"] for a in answers}) == 1
    first = order.index("looked up")
    assert "http.response.body" in order[:first]
    assert "RuntimeError" in caplog.text and "a@zm.demo" not in caplog.text
    # the first forgotten password took one of the account's ten tries
    tries = [signs.send(ip=f"10.0.4.{n}", password="no").status_code for n in range(10)]
    assert tries[-1] == 429


@pytest.mark.parametrize("kind", ["client", "owner"])
def test_a_known_browser_keeps_its_own_limit(signs: SignIn, kind: str) -> None:
    mine = device_of(signs.send(kind))
    for n in range(10):
        signs.send(kind, ip=f"10.0.1.{n}", password="no")
    assert signs.send(kind).status_code == 429
    again = signs.send(kind, mine)
    assert again.status_code == 200
    # signing in again keeps the browser's id, so it doesn't start a new limit
    codes = [signs.send(kind, device_of(again), password="no").status_code for _ in range(10)]
    assert codes == [401] * 9 + [429]


def test_a_browser_cookie_counts_only_for_its_account(signs: SignIn) -> None:
    mine = device_of(signs.send())
    for _ in range(10):
        signs.send(email="b@zm.demo")
    assert signs.send(cookie=mine, email="b@zm.demo").status_code == 429
    forged = mine[:-3] + ("aaa" if mine[-3:] != "aaa" else "bbb")
    for _ in range(9):
        signs.send(password="no")
    assert signs.send(cookie=forged).status_code == 429


def test_a_browser_is_remembered_for_the_few_accounts_it_switches_between(signs: SignIn) -> None:
    assert signs.user is not None
    cookie, people = "", [f"p{n}@zm.demo" for n in range(6)]
    for email in people:
        signs.user["email"] = email
        cookie = device_of(signs.send(cookie=cookie, email=email))
    known = []
    for n, email in enumerate(people):
        signs.user["email"] = email
        for _ in range(10):
            signs.send(ip=f"10.0.3.{n}", email=email, password="no")
        known.append(signs.send(cookie=cookie, ip="10.0.4.1", email=email).status_code)
    assert known == [429] + [200] * 5  # the oldest is forgotten


def test_a_browser_cookie_is_not_a_session(signs: SignIn) -> None:
    from fastapi.testclient import TestClient

    token = device_of(signs.send()).partition("=")[2]
    for path in ("/app/me", "/owner/me"):
        got = TestClient(signs.app).get(path, headers={"authorization": f"Bearer {token}"})
        assert got.status_code == 401


@pytest.mark.parametrize("cookie", ["", "zm_refresh=nobody.raw"])
def test_refresh_and_sign_out_are_limited_before_the_lookup(
    signs: SignIn, monkeypatch: pytest.MonkeyPatch, cookie: str
) -> None:
    """Issue 677: a browser with no session isn't counted; one past the limit is signed out."""
    from fastapi.testclient import TestClient

    asked: list[str] = []

    async def resolve(slug: str) -> None:
        asked.append(slug)

    monkeypatch.setattr(signs.app.state.resolver, "resolve", resolve)
    signs.app.state.session_limit = RateLimit(2, 60.0, clock=lambda: 0.0)

    def send(path: str) -> httpx.Response:
        return TestClient(signs.app).post(path, headers={"cookie": cookie} if cookie else {})

    codes = [send("/auth/refresh").status_code for _ in range(3)]
    out = send("/auth/logout")
    assert codes == [401, 401, 429 if cookie else 401]
    assert out.status_code == 204 and "zm_refresh=" in out.headers["set-cookie"]
    assert asked == (["nobody"] * 2 if cookie else [])


def test_unknown_and_known_accounts_are_limited_alike(signs: SignIn) -> None:
    known = [signs.send(ip="10.0.1.1", password="no") for _ in range(11)]
    email = [signs.send(ip="10.0.1.2", email="nobody@zm.demo") for _ in range(11)]
    code = [signs.send(ip="10.0.1.3", workspace_code="NOPE") for _ in range(11)]
    assert [said(r) for r in known] == [said(r) for r in email] == [said(r) for r in code]
    assert known[-1].status_code == 429


def test_every_spelling_the_database_takes_for_one_account_shares_its_limit() -> None:
    """`citext` folds each character to one; Python's `lower()` makes two of some, and folds a
    sigma by its place in the word."""
    from zm_api.auth import _account

    for spellings in (["i@x.in", "I@X.IN", "\u0130@x.in", " i@x.in "], ["\u03c3s", "\u03a3S"]):
        assert len({_account("client", "PILOT", s) for s in spellings}) == 1
    assert _account("owner", "ος") == _account("owner", "Ος") != _account("owner", "οσ")
    assert _account("client", "a", "b") != _account("client", "ab", "")


BODY = {"email": "a@zm.demo", "password": "a-long-password"}


@pytest.mark.parametrize(
    ("path", "body", "hashes"),
    [
        ("/owner/auth/login", BODY, "_verify"),
        ("/auth/login", {**BODY, "workspace_code": "PILOT"}, "_verify"),
        ("/auth/invite/accept", {"token": "pilot-local.x", **BODY}, "hash_password"),
    ],
    ids=["owner", "client", "invite"],
)
def test_hashing_leaves_the_loop_and_the_transaction_free(
    signs: SignIn, monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, str], hashes: str
) -> None:
    import threading

    from zm_api import auth, users

    started, go, held = threading.Event(), threading.Event(), []

    def slow(*_: object) -> object:
        held.append(signs.open)
        started.set()
        return go.wait(10) and "hashed"

    async def synced(*_: object) -> None:
        return None

    monkeypatch.setattr(auth, hashes, slow)
    monkeypatch.setattr(users, "sync_user", synced)
    if "workspace_code" in body:
        body = body | {"workspace_code": signs.pilot.workspace_code}

    async def both() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=signs.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            signing = asyncio.create_task(http.post(path, json=body))
            assert await asyncio.to_thread(started.wait, 10)
            other = await http.get("/healthz")  # answered while the password is being hashed
            go.set()
            return other.status_code, (await signing).status_code

    assert asyncio.run(both()) == (200, 200)
    assert held == [0]


def test_two_hash_at_once_forty_wait_and_the_next_is_503() -> None:
    """Whatever ends a job, its place is free again."""
    import threading

    from zm_api import auth
    from zm_api.errors import ServiceUnavailable

    lock, go, running, most = threading.Lock(), threading.Event(), 0, 0
    entered = threading.Semaphore(0)

    def work(fails: bool) -> str:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        entered.release()
        try:
            assert go.wait(10)
            if fails:
                raise ValueError("no")
            return "done"
        finally:
            with lock:
                running -= 1

    async def load() -> list[Any]:
        jobs = [asyncio.create_task(auth._off_loop(work, n % 2 == 0)) for n in range(42)]
        for _ in range(2):  # every one is in, and two are at work
            assert await asyncio.to_thread(entered.acquire, True, 10)
        assert (auth._hashing, running) == (42, 2)
        with pytest.raises(ServiceUnavailable):
            await auth._off_loop(work, False)
        jobs[41].cancel()  # someone who gave up waiting
        go.set()
        ended = await asyncio.gather(*jobs, return_exceptions=True)
        assert auth._hashing == 0 and await auth._off_loop(work, False) == "done"
        return ended

    ended = [type(x) for x in asyncio.run(load())]
    assert (ended.count(ValueError), ended.count(str)) == (21, 20)
    assert ended[41] is asyncio.CancelledError and most == 2


def test_a_full_hashing_queue_is_503(signs: SignIn, monkeypatch: pytest.MonkeyPatch) -> None:
    from zm_api import auth

    monkeypatch.setattr(auth, "_hashing", auth.HASHERS + auth.WAITING)
    full = signs.send()
    assert (full.status_code, full.headers["retry-after"]) == (503, "5")
    monkeypatch.setattr(auth, "_hashing", 0)
    assert signs.send().status_code == 200
    assert signs.send(password="no").status_code == 401
    assert auth._hashing == 0


@pytest.mark.parametrize("kind", ["client", "owner"])
@pytest.mark.parametrize("change", [{"status": "deactivated"}, {"password_hash": "new"}, None])
def test_no_session_when_the_person_changed_meanwhile(
    signs: SignIn, monkeypatch: pytest.MonkeyPatch, kind: str, change: dict | None
) -> None:
    from zm_api import auth

    def verify(*_: object) -> bool:
        signs.user = signs.user | change if signs.user and change else None
        return True

    monkeypatch.setattr(auth, "_verify", verify)
    refused = signs.send(kind)
    assert refused.status_code == 401 and "set-cookie" not in refused.headers
    assert "issue" not in signs.asked


def test_rate_limit_drops_idle_keys_past_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RateLimit, "MAX_KEYS", 3)
    now = [0.0]
    limit = RateLimit(10, 60.0, clock=lambda: now[0])
    for key in "abc":
        limit.allow(key)
    now[0] = 61.0
    assert limit.allow("d") and list(limit._hits) == ["d"]  # a, b and c had no hit in the window


def test_a_full_rate_limit_keeps_every_count_and_new_keys_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many made-up keys neither reset a count, used up or not, nor grow it without end."""
    monkeypatch.setattr(RateLimit, "MAX_KEYS", 3)
    monkeypatch.setattr(RateLimit, "SHARED", 4)
    now = [0.0]
    limit = RateLimit(2, 60.0, clock=lambda: now[0])
    assert limit.allow("used up") and limit.allow("used up") and limit.allow("half")
    assert limit.allow("other")
    let_in = sum(limit.allow(f"new {n}") for n in range(100))
    assert 2 <= let_in <= 8  # two for each shared count
    assert len(limit._hits) == 3 and len(limit._shared) <= 4
    now[0] = 10.0
    assert not limit.allow("used up") and limit.wait("used up") == 50
    assert limit.allow("half") and not limit.allow("half")
    full = next(k for n in range(100) if not limit.allow(k := f"new {n}"))
    assert limit.wait(full) == 50
    now[0] = 60.0
    assert limit.allow("used up") and limit.allow(full)


def test_a_shared_count_goes_on_once_there_is_room(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(RateLimit, "MAX_KEYS", 1)
    now = [0.0]
    limit = RateLimit(2, 60.0, clock=lambda: now[0])
    assert limit.allow("first")
    now[0] = 50.0
    assert limit.allow("late") and limit.allow("late")
    now[0] = 61.0  # the first one's window is over, so there is room
    assert not limit.allow("late") and limit.wait("late") == 49
    now[0] = 110.0
    assert limit.allow("late") and not limit._shared and list(limit._hits) == ["late"]


def test_rate_limit_says_how_long_to_wait() -> None:
    now = [0.0]
    limit = RateLimit(2, 60.0, clock=lambda: now[0])
    for at in (0.0, 30.0):
        now[0] = at
        assert limit.allow("a")
    now[0] = 45.5
    assert not limit.allow("a") and limit.wait("a") == 15
    now[0] = 60.0
    assert limit.wait("a") == 1 and limit.allow("a")


def test_a_revoked_workspace_says_it_is_paused_and_lets_nobody_in(
    rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unpaid bill: the sign-in screen, sign-in itself and every request of an open session
    are refused with the same plain message; nothing reaches the client's vault."""
    import asyncio
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from zm_api.context import PAUSED, Resolver
    from zm_api.errors import Forbidden
    from zm_api.main import create_app

    from .test_publish_unit import FakePlatform, FakeRegistry

    paused = replace(rows["pilot-local"], status="revoked")

    async def find_code(self: Resolver, code: str) -> Client | None:
        return paused

    monkeypatch.setattr(Resolver, "find_code", find_code)
    resolver = Resolver(FakeRegistry({**rows, "pilot-local": paused}))
    app = create_app(resolver=resolver)
    app.state.platform = FakePlatform()
    api = TestClient(app)

    found = api.post("/auth/workspace", json={"workspace_code": paused.workspace_code})
    login = api.post(
        "/auth/login",
        json={"workspace_code": paused.workspace_code, "email": "a@zm.invalid", "password": "pw"},
    )
    assert (found.status_code, found.json()["detail"]) == (403, PAUSED)
    assert (login.status_code, login.json()["detail"]) == (403, PAUSED)
    with pytest.raises(Forbidden, match="paused"):
        asyncio.run(resolver.context(paused))

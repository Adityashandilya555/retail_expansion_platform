"""Our own accounts (issue 727), on a real platform database: `pytest -m integration` after
dev-up.sh. Each test makes owners of its own; the seeded ones stay as they are."""

import argparse
import asyncio
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import auth, owner_team, secrets
from zm_api.auth import RateLimit
from zm_api.context import PlatformRegistry
from zm_api.main import create_app
from zm_api.users import create_owner

from .test_publish import INI, platform_sql
from .test_tasks import env_vars

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_owner_check")]
PASSWORD = "a-long-enough-password"
NEW = "another-long-password"


class Us:
    def __init__(self, api: TestClient) -> None:
        self.api, self.run = api, uuid.uuid4().hex[:8]
        self.ids: dict[str, str] = {}

    def email(self, name: str) -> str:
        return f"{name}+{self.run}@team.test"

    def add(self, name: str) -> None:
        async def go() -> str:
            made = await create_owner(PlatformRegistry(), self.email(name), name.title(), PASSWORD)
            return str(made)

        self.ids[name] = asyncio.run(go())

    def sign_in(self, name: str, password: str = PASSWORD) -> httpx.Response:
        self.api.cookies.clear()
        body = {"email": self.email(name), "password": password}
        return self.api.post("/owner/auth/login", json=body)

    def auth(self, name: str, password: str = PASSWORD) -> dict[str, str]:
        answer = self.sign_in(name, password)
        assert answer.status_code == 200, answer.text
        return {"Authorization": f"Bearer {answer.json()['access_token']}"}

    def me(self, auth: dict[str, str]) -> int:
        return self.api.get("/owner/me", headers=auth).status_code

    def do(self, auth: dict[str, str], name: str, what: str) -> httpx.Response:
        return self.api.post(f"/owner/team/{self.ids[name]}/{what}", headers=auth)

    def mail(self, name: str) -> list[dict[str, Any]]:
        return asyncio.run(
            platform_sql(
                "select kind, detail, sealed from platform.owner_mail where owner_id = :o"
                " order by created_at",
                o=uuid.UUID(self.ids[name]),
            )
        )

    def take(self, url_or_token: str, password: str = NEW) -> httpx.Response:
        self.api.cookies.clear()
        token = url_or_token.partition("#")[2] or url_or_token
        return self.api.post("/owner/auth/link", json={"token": token, "password": password})


@pytest.fixture
def us(monkeypatch: pytest.MonkeyPatch) -> Iterator[Us]:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.test")
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    app = create_app()
    with TestClient(app, base_url="https://testserver") as api:
        found = Us(api)
        for name in ("asha", "ben"):
            found.add(name)
        yield found
    asyncio.run(
        platform_sql(
            "delete from platform.owners where email like :e", e=f"%+{found.run}@team.test"
        )
    )


def test_a_colleague_joins_by_a_link_that_works_once(us: Us) -> None:
    asha = us.auth("asha")
    body = {"email": us.email("cara"), "name": "Cara"}
    made = us.api.post("/owner/team", json=body, headers=asha)
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    url = made.json()["url"]
    assert url.startswith("https://console.test/welcome#")
    team = {o["email"]: o for o in us.api.get("/owner/team", headers=asha).json()}
    cara = team[us.email("cara")]
    assert (cara["status"], cara["sessions"], cara["you"]) == ("invited", 0, False)
    assert team[us.email("asha")]["you"] and team[us.email("asha")]["last_sign_in_at"]
    us.ids["cara"] = cara["id"]
    assert us.sign_in("cara").status_code == 401  # no password yet
    assert us.api.post("/owner/team", json=body, headers=asha).status_code == 409
    assert us.take(url).status_code == 200
    assert us.take(url).status_code == 404
    assert us.me(us.auth("cara", NEW)) == 200


def test_an_account_switched_off_ends_at_once_and_its_assistants_stay_off(us: Us) -> None:
    ben = us.auth("ben")
    token = us.api.post("/owner/tokens", json={"name": "Claude"}, headers=ben)
    assert token.status_code == 201
    cookie = us.api.cookies.get("zm_owner_refresh")
    asha = us.auth("asha")
    assert us.do(asha, "ben", "off").status_code == 204
    assert us.me(ben) == 401  # the page Ben has open
    us.api.cookies.clear()
    again = us.api.post("/owner/auth/refresh", headers={"Cookie": f"zm_owner_refresh={cookie}"})
    assert again.status_code == 401 and us.sign_in("ben").status_code == 401
    assert us.do(asha, "ben", "on").status_code == 204
    assert us.me(ben) == 401  # what he had open stays ended
    back = us.auth("ben")
    assert us.me(back) == 200
    assert us.api.get("/owner/tokens", headers=back).json() == []


def test_the_last_active_account_cant_be_switched_off(us: Us) -> None:
    """The others of this database are put aside for a moment."""
    others = "status = 'active' and email not like :e"
    mine = f"%+{us.run}@team.test"
    aside = asyncio.run(
        platform_sql(f"update platform.owners set status = 'suspended' where {others}"
                     " returning id", e=mine)
    )  # fmt: skip
    try:
        asha, ben = us.auth("asha"), us.auth("ben")
        codes: list[int] = []
        each = [
            threading.Thread(target=lambda a=a, n=n: codes.append(us.do(a, n, "off").status_code))
            for a, n in ((asha, "ben"), (ben, "asha"))
        ]
        for t in each:
            t.start()
        for t in each:
            t.join()
        assert codes.count(204) == 1 and len(codes) == 2  # each the other, at the same moment
        left = "asha" if us.me(asha) == 200 else "ben"
        refused = us.do(us.auth(left), left, "off")
        assert refused.status_code == 409 and "last active" in refused.json()["detail"]
    finally:
        ids = [r["id"] for r in aside]
        asyncio.run(
            platform_sql("update platform.owners set status = 'active' where id = any(:i)", i=ids)
        )


def test_signed_out_everywhere_and_ones_own_new_password(us: Us) -> None:
    here, asha = us.auth("ben"), us.auth("asha")
    assert us.do(asha, "ben", "sign-out").status_code == 204
    assert us.me(here) == 401
    elsewhere, here = us.auth("ben"), us.auth("ben")
    wrong = {"current": "not-this-one", "password": NEW}
    assert us.api.post("/owner/me/password", json=wrong, headers=here).status_code == 422
    done = us.api.post(
        "/owner/me/password", json={"current": PASSWORD, "password": NEW}, headers=here
    )
    assert done.status_code == 200
    assert us.me({"Authorization": f"Bearer {done.json()['access_token']}"}) == 200
    assert us.me(elsewhere) == 401
    assert us.sign_in("ben").status_code == 401 and us.sign_in("ben", NEW).status_code == 200
    [told] = us.mail("ben")
    assert (told["kind"], told["detail"]) == ("password_changed", {"by": None})


def test_switched_off_while_the_new_password_was_worked_out(
    us: Us, monkeypatch: pytest.MonkeyPatch
) -> None:
    asha, ben = us.auth("asha"), us.auth("ben")
    real = auth.hash_password

    def slow(password: str) -> str:
        assert us.do(asha, "ben", "off").status_code == 204
        return real(password)

    monkeypatch.setattr(auth, "hash_password", slow)
    body = {"current": PASSWORD, "password": NEW}
    assert us.api.post("/owner/me/password", json=body, headers=ben).status_code == 401
    assert us.sign_in("ben").status_code == 401 and us.sign_in("ben", NEW).status_code == 401


def test_many_sign_ins_refreshes_and_a_sign_out_at_once_all_end(us: Us) -> None:
    """They lock the account first, all of them: none waits for another that waits for it."""
    asha = us.auth("asha")
    cookies = []
    for _ in range(4):
        us.sign_in("ben")
        cookies.append(us.api.cookies.get("zm_owner_refresh"))
    us.api.cookies.clear()
    codes: list[int] = []

    def refresh(cookie: str) -> None:
        with TestClient(us.api.app, base_url="https://testserver") as own:
            found = own.post(
                "/owner/auth/refresh", headers={"Cookie": f"zm_owner_refresh={cookie}"}
            )
            codes.append(found.status_code)
            if found.status_code == 200:
                made.append({"Authorization": f"Bearer {found.json()['access_token']}"})

    def sign_in() -> None:
        with TestClient(us.api.app, base_url="https://testserver") as own:
            body = {"email": us.email("ben"), "password": PASSWORD}
            codes.append(own.post("/owner/auth/login", json=body).status_code)

    made: list[dict[str, str]] = []
    each = [threading.Thread(target=refresh, args=(c,)) for c in cookies]
    each += [threading.Thread(target=sign_in) for _ in range(3)]
    each.append(
        threading.Thread(target=lambda: codes.append(us.do(asha, "ben", "sign-out").status_code))
    )
    for t in each:
        t.start()
    for t in each:
        t.join()
    assert len(codes) == 8 and set(codes) <= {200, 204, 401} and codes.count(204) == 1


def test_a_forgotten_password_and_who_hears_of_it(us: Us) -> None:
    for email in (us.email("ben"), "nobody@team.test"):  # the same answer
        answer = us.api.post("/owner/auth/forgot", json={"email": email})
        assert (answer.status_code, answer.json()) == (202, None)
    [link] = us.mail("ben")
    assert link["kind"] == "password_link"
    assert us.take(secrets.unseal(link["sealed"])["token"]).status_code == 200
    # a colleague's link says whose it was, and the newest is the only one
    asha = us.auth("asha")
    first, second = (us.do(asha, "ben", "link").json()["url"] for _ in range(2))
    assert us.take(first, PASSWORD).status_code == 404
    assert us.take(second, PASSWORD).status_code == 200
    assert us.mail("ben")[-1]["detail"] == {"by": "Asha"}
    assert us.do(asha, "asha", "link").status_code == 409


def test_an_account_whose_sign_ins_are_used_up_gets_one_mail(us: Us) -> None:
    us.api.app.state.sign_in_limit = RateLimit(2, 900.0)  # type: ignore[attr-defined]
    codes = [us.sign_in("ben", "wrong-one").status_code for _ in range(5)]
    assert codes == [401, 401, 429, 429, 429]
    assert [m["kind"] for m in us.mail("ben")] == ["sign_in_limit"]


def test_only_a_signed_in_owner_reaches_the_team(us: Us) -> None:
    assert us.api.get("/owner/team").status_code == 401
    assert owner_team.LAST.startswith("This is the last")

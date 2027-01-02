"""The second step of an owner's sign-in (issue 727). The codes need no database; the rest is
`pytest -m integration` after dev-up.sh, as in test_owner_team."""

import base64
import threading
import time
import uuid
from collections.abc import Iterator

import httpx
import pytest

from zm_api import auth, second_step, settings

from .test_owner_team import NEW, PASSWORD, Us, us  # noqa: F401 (us: the fixture)

RFC = b"12345678901234567890"


@pytest.mark.parametrize(
    ("at", "code"),
    [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")],
)
def test_the_codes_are_those_of_rfc_6238(at: int, code: str) -> None:
    """Appendix B, SHA-1, the last six digits."""
    assert second_step.code_at(RFC, at // 30) == code
    assert second_step.step_of(RFC, code, at) == at // 30
    assert second_step.step_of(RFC, code, at + 30) == at // 30  # a slow typist
    assert second_step.step_of(RFC, code, at + 90) is None


def test_on_railway_it_cant_be_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OWNER_SECOND_STEP", "off")
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    assert not settings.owner_second_step()
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "prod")
    assert settings.owner_second_step()
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID")
    monkeypatch.delenv("OWNER_SECOND_STEP")
    assert settings.owner_second_step()  # on unless someone says off


def test_every_action_that_cant_be_undone_asks_for_the_code() -> None:
    from zm_api.main import create_app

    asks = {
        (method, path)
        for path, of in create_app().openapi()["paths"].items()
        for method, o in of.items()
        if any(p["name"].lower() == "x-owner-code" for p in o.get("parameters", []))
    }
    client = "/owner/clients/{client_id}"
    assert asks == {
        ("post", f"{client}/delete"),
        ("post", f"{client}/release"),
        ("get", f"{client}/rehearsal/password"),
        ("post", f"{client}/rehearsal/password"),
        ("post", "/owner/team/{owner_id}/second-step/off"),
        # a new account sets up a phone of its own, so whoever makes one could do all of the above
        ("post", "/owner/team"),
        ("post", "/owner/team/{owner_id}/link"),
    }


def test_a_browser_may_send_the_code_from_the_consoles_own_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from zm_api.main import create_app

    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://console.test")
    asked = TestClient(create_app()).options(
        f"/owner/clients/{uuid.uuid4()}/delete",
        headers={
            "Origin": "https://console.test",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type,x-owner-code",
        },
    )
    assert asked.status_code == 200, asked.text
    assert "x-owner-code" in asked.headers["access-control-allow-headers"].lower()


# --- on the platform database ------------------------------------------------------------------

integration = [pytest.mark.integration, pytest.mark.usefixtures("real_owner_check")]


class Phone:
    """An authenticator app: the next code each time, as its owner would wait for it."""

    def __init__(self, secret: str) -> None:
        self.secret, self.last = base64.b32decode(secret), 0

    def code(self) -> str:
        self.last = max(self.last + 1, int(time.time()) // 30 - 1)
        return second_step.code_at(self.secret, self.last)


@pytest.fixture
def on(us: Us, monkeypatch: pytest.MonkeyPatch) -> Iterator[Us]:  # noqa: F811
    monkeypatch.setenv("OWNER_SECOND_STEP", "on")
    # a code of any period still to come counts, so no test waits half a minute for the next
    monkeypatch.setattr(second_step, "LATE", 8)
    us.api.app.state.code_limit = auth.RateLimit(1000, 1.0)  # type: ignore[attr-defined]
    yield us


def give(us: Us, ticket: str, code: str) -> httpx.Response:  # noqa: F811
    return us.api.post("/owner/auth/code", json={"ticket": ticket, "code": code})


def set_up(us: Us, name: str) -> tuple[Phone, dict[str, str], list[str]]:  # noqa: F811
    answer = us.sign_in(name).json()
    assert answer["step"] == "setup" and "access_token" not in answer
    phone = Phone(answer["secret"])
    done = give(us, answer["ticket"], phone.code())
    assert done.status_code == 200, done.text
    body = done.json()
    return phone, {"Authorization": f"Bearer {body['access_token']}"}, body["recovery_codes"]


class TestOnTheDatabase:
    pytestmark = integration

    def test_no_session_without_the_code_and_each_works_once(self, on: Us) -> None:
        assert on.api.cookies.get("zm_owner_refresh") is None
        first = on.sign_in("asha")
        assert first.status_code == 200 and "zm_owner_refresh" not in on.api.cookies
        assert give(on, first.json()["ticket"], "000000").status_code == 403
        phone, asha, recovery = set_up(on, "asha")
        assert on.me(asha) == 200 and len(recovery) == 10
        assert [m["kind"] for m in on.mail("asha")] == ["second_step_set"]
        # a second sign-in asks for the code, and the one just used is no good
        again = on.sign_in("asha").json()
        assert again["step"] == "code" and again["secret"] is None
        used = second_step.code_at(phone.secret, phone.last)
        assert give(on, again["ticket"], used).status_code == 403
        code, codes = phone.code(), []
        at_once = [
            threading.Thread(
                target=lambda: codes.append(give(on, again["ticket"], code).status_code)
            )
            for _ in range(2)
        ]
        for t in at_once:
            t.start()
        for t in at_once:
            t.join()
        assert sorted(codes) == [200, 403]
        # a recovery code, however it is typed, and once
        ticket = on.sign_in("asha").json()["ticket"]
        assert give(on, ticket, recovery[0].upper().replace("-", " ")).status_code == 200
        assert give(on, ticket, recovery[0]).status_code == 403
        left = on.api.get("/owner/me/second-step", headers=asha).json()
        assert left == {"on": True, "recovery_codes": 9}

    def test_a_session_from_before_signs_in_again(
        self, on: Us, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OWNER_SECOND_STEP", "off")
        assert on.sign_in("ben").status_code == 200
        monkeypatch.setenv("OWNER_SECOND_STEP", "on")  # the release
        assert on.api.post("/owner/auth/refresh").status_code == 401
        set_up(on, "ben")  # with the password: nobody is locked out
        assert on.api.post("/owner/auth/refresh").status_code == 200

    def test_a_ticket_is_for_one_password_and_a_link_is_no_second_step(self, on: Us) -> None:
        phone, asha, _ = set_up(on, "asha")
        ben_phone, _, _ = set_up(on, "ben")
        old = on.sign_in("ben").json()["ticket"]
        assert on.do(asha, "ben", "link").status_code == 403
        url = on.do({**asha, "X-Owner-Code": phone.code()}, "ben", "link").json()["url"]
        taken = on.take(url)
        assert taken.json()["step"] == "code" and "zm_owner_refresh" not in on.api.cookies
        assert give(on, old, ben_phone.code()).status_code == 401  # for the password he had
        assert give(on, taken.json()["ticket"], ben_phone.code()).status_code == 200
        assert on.sign_in("ben", PASSWORD).status_code == 401
        assert on.sign_in("ben", NEW).json()["step"] == "code"

    def test_the_code_again_before_a_client_is_deleted(self, on: Us) -> None:
        phone, asha, recovery = set_up(on, "asha")
        url = f"/owner/clients/{uuid.uuid4()}/delete"
        body = {"confirm": "x"}
        asked = on.api.post(url, json=body, headers=asha)
        assert (asked.status_code, asked.json()["code"]) == (403, "code_needed")
        wrong = on.api.post(url, json=body, headers={**asha, "X-Owner-Code": "000000"})
        assert (wrong.status_code, wrong.json()["code"]) == (403, "code_needed")
        for code in (phone.code(), recovery[3]):
            right = on.api.post(url, json=body, headers={**asha, "X-Owner-Code": code})
            assert right.status_code == 404  # no such client: it was let through

    def test_a_new_phones_ticket_is_worthless_once_a_colleague_reset_them(self, on: Us) -> None:
        phone, asha, _ = set_up(on, "asha")
        other, ben, _ = set_up(on, "ben")
        asked = on.api.post("/owner/me/second-step", json={"code": other.code()}, headers=ben)
        new = Phone(asked.json()["secret"])
        off = f"/owner/team/{on.ids['ben']}/second-step/off"
        reset = on.api.post(off, headers={**asha, "X-Owner-Code": phone.code()})
        assert reset.status_code == 204, reset.text
        assert give(on, asked.json()["ticket"], new.code()).status_code == 401

    def test_a_new_phone_and_a_colleague_who_lost_everything(self, on: Us) -> None:
        phone, asha, _ = set_up(on, "asha")
        step = on.api.post("/owner/me/second-step", json={"code": phone.code()}, headers=asha)
        new = Phone(step.json()["secret"])
        assert on.sign_in("asha").json()["step"] == "code"  # nothing changed yet
        done = give(on, step.json()["ticket"], new.code())
        assert done.status_code == 200 and len(done.json()["recovery_codes"]) == 10
        # the ticket is spent: not with the same code, nor with the next
        spent = second_step.code_at(new.secret, new.last)
        for code in (spent, new.code()):
            assert give(on, step.json()["ticket"], code).status_code == 401
        ticket = on.sign_in("asha").json()["ticket"]
        assert give(on, ticket, phone.code()).status_code == 403  # the old phone
        signed = give(on, ticket, new.code()).json()
        asha = {"Authorization": f"Bearer {signed['access_token']}"}
        _, ben, _ = set_up(on, "ben")
        off = f"/owner/team/{on.ids['ben']}/second-step/off"
        assert on.api.post(off, headers=asha).status_code == 403
        cleared = on.api.post(off, headers={**asha, "X-Owner-Code": new.code()})
        assert cleared.status_code == 204, cleared.text
        assert on.me(ben) == 401 and on.sign_in("ben").json()["step"] == "setup"
        assert on.mail("ben")[-1]["detail"] == {"by": "Asha"}

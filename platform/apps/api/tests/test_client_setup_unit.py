"""Setting a client up from `/mcp` (#559), without a database: what the session is told, what it
is never told, and who gets the tools."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import client_mcp, client_setup, mcp_endpoint, secrets
from zm_api.agent import tools
from zm_api.client_setup import NewPeople
from zm_api.clients import STEPS, StepOut

from .conftest import client_row

AT = datetime(2026, 12, 22, tzinfo=UTC)


def steps(**status: tuple[str, int, str | None]) -> list[StepOut]:
    out = []
    for n, step in enumerate(STEPS, 1):
        state, attempts, error = status.get(step, ("done", 1, None))
        out.append(
            StepOut(
                step=step, seq=n, status=state, attempts=attempts, last_error=error, updated_at=AT
            )
        )
    return out


# --- secrets never reach an assistant ------------------------------------------------------------

LEAKS = {
    "a DSN": (
        "cannot connect: postgresql://zm_api:Pa55word@db.x.supabase.co:5432/postgres",
        "Pa55",
    ),
    "a DSN without a login": ("bad dsn postgres://db.x.supabase.co/postgres?password=abc", "abc"),
    "any URL with a login": ("GET https://user:hunter22@example.com/x failed", "hunter22"),
    "key=value": ("FATAL: host=db user=zm password=hunter22 sslmode=require", "hunter22"),
    "a JSON body": (
        '400 from POST /v1: {"db_pass_word":1,"db_password": "correct horse"}',
        "horse",
    ),
    "an env line": ("RAILWAY_API_TOKEN=0c9f7a52-3b1e-4c8d-9f6a is wrong", "0c9f7a52"),
    "a header": ("sent Authorization: Bearer abcdefghijkl", "abcdefghijkl"),
    "a JWT": ("key eyJhbGciOi.eyJpc3MiOiJz.c2lnbmF0dXJl refused", "eyJ"),
    "a Supabase key": ("sbp_0123456789abcdef is not allowed", "sbp_0123"),
    "a generated password alone": ("got Zk3jfP0aQm9xLr2TtB7cVw1nYs8dEh4g back", "Zk3jfP0a"),
    "a sealed box": ("row gAAAAABm0123456789abcdefghijk_-xyz==", "gAAAAA"),
}


@pytest.mark.parametrize("text, secret", LEAKS.values(), ids=LEAKS.keys())
def test_an_error_shown_to_an_assistant_holds_no_secret(text: str, secret: str) -> None:
    assert secret not in secrets.cleaned(text)


def test_the_clients_own_secrets_go_even_when_they_look_like_words() -> None:
    box = {
        "db_password": "just-some-words",
        "zm_api_dsn": "postgresql://zm_api:plain%40words@host/postgres",
        "supabase_ref": "abcdefghijklmnopqrst",
    }
    said = secrets.cleaned("tried just-some-words, then plain@words on abcdefghijklmnopqrst", box)
    assert said == "tried ***, then *** on abcdefghijklmnopqrst"


@pytest.mark.parametrize(
    "text",
    [
        "operaton-burger-king-india-2 already exists in another environment of zm-platform",
        "Dashboard → zm-acme → Integrations → Data API → off",
        "404 from GET /v1/projects/abcdefghijklmnopqrst/health: not found",
        "client 0c9f7a52-3b1e-4c8d-9f6a-2e5b7d1c4a90 has no service",
    ],
)
def test_what_a_person_needs_to_fix_it_stays(text: str) -> None:
    assert secrets.cleaned(text) == text


# --- where the setup stands ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "now, said",
    [
        (("failed", 5, "x"), "Acme: step 6 of 8, starting its workflow engine, failed"),
        (("needs_human", 0, "x"), "starting its workflow engine, needs a person"),
        (("running", 0, None), "starting its workflow engine, running"),
        (("pending", 2, "x"), "went wrong 2 times and is being tried again"),
        (("pending", 0, None), "waiting to start"),
    ],
)
def test_it_says_the_step_it_is_on(now: tuple[str, int, str | None], said: str) -> None:
    later = dict.fromkeys(("operaton_health", "seed_draft"), ("pending", 0, None))
    found = client_setup.provisioning(steps(operaton_service=now, **later), {})
    assert (found["done"], found["of"], found["now"]["step"]) == (5, 8, "operaton_service")
    assert said in client_setup._said("Acme", found)


def test_a_finished_setup_says_so() -> None:
    found = client_setup.provisioning(steps(), {})
    assert found["now"] is None and client_setup._said("Acme", found) == "Acme is set up"


@pytest.mark.parametrize(
    "sent, stuck, works", [(None, 0, None), (AT, 0, True), (None, 2, False), (AT, 1, False)]
)
def test_email_works_when_it_left_and_not_while_it_is_stuck(
    sent: datetime | None, stuck: int, works: bool | None
) -> None:
    assert client_setup.mail_state(sent, stuck)["works"] is works
    assert client_setup.mail_state(sent, stuck, [])["works"] is works
    said = client_setup.mail_state(sent, stuck, ["EMAIL_FROM"])  # issue 472
    assert said["works"] is False and "EMAIL_FROM" in said["why"]


def test_a_part_that_fails_leaves_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def connect() -> Any:
        yield None

    async def fine(_conn: Any, _page: Any) -> list[Any]:
        return []

    async def broken(_conn: Any, _page: Any) -> None:
        raise RuntimeError("password=hunter22")

    async def slow(_conn: Any, _page: Any) -> None:
        await asyncio.sleep(5)

    async def context(_row: Any) -> Any:
        return SimpleNamespace(db=SimpleNamespace(connect=connect), client=row)

    row = client_row("acme", "http://e", "db", "pw")
    monkeypatch.setattr(client_setup, "PARTS", {"a": fine, "b": broken, "c": slow})
    monkeypatch.setattr(client_setup, "READ_TIMEOUT", 0.05)
    state = SimpleNamespace(resolver=SimpleNamespace(context=context))
    request: Any = SimpleNamespace(app=SimpleNamespace(state=state))
    parts, unread = asyncio.run(client_setup._vault(request, row, None))
    assert parts == {"a": []} and set(unread) == {"b", "c"}
    assert "hunter22" not in str(unread)


# --- proposing people ----------------------------------------------------------------------------


def test_people_must_fit_the_draft() -> None:
    org = {
        "departments": [{"key": "bd", "levels": [{"n": 1}, {"n": 2}]}],
        "roles": [{"key": "cfo"}],
    }

    def person(email: str, *levels: dict[str, Any], roles: tuple[str, ...] = ()) -> dict[str, Any]:
        return {"name": "A", "email": email, "levels": list(levels), "roles": list(roles)}

    one = {"department": "bd", "level": 1}
    asked = NewPeople.model_validate(
        {
            "people": [
                person("a@x.test", one, roles=("cfo",)),
                person("A@x.test", one, one),
                person("b@x.test", {"department": "ops", "level": 1}, roles=("ceo",)),
                person("c@x.test", {"department": "bd", "level": 3}),
                person("d@x.test", {**one, "region": "west"}),
            ]
        }
    )
    assert [(e.path, e.message) for e in client_setup._misfits(org, asked.people)] == [
        ("people[1].email", "This email is listed twice"),
        ("people[1].levels[1]", "bd is listed twice: a person holds one level in it"),
        ("people[2].levels[0]", "The draft has no department ops"),
        ("people[2].roles[0]", "The draft has no role ceo"),
        ("people[3].levels[0]", "bd has no level 3 in the draft"),
        ("people[4].levels[0]", "The draft has no region west"),
    ]


# --- who gets the tools --------------------------------------------------------------------------


def test_only_owners_get_them_and_none_takes_a_secret() -> None:
    listed = {t.name: t for t in mcp_endpoint.tool_list()}
    assert set(client_setup.TOOLS) <= set(listed)
    # a client admin's token is for one client: it has no setup tool, so nothing of another's
    assert not set(client_setup.TOOLS) & {t.name for t in client_mcp.tool_list()}
    assert not set(client_setup.TOOLS) & set(tools.TOOLS)
    for name in client_setup.TOOLS:
        schema = str(listed[name].input_schema).lower()
        assert "password" not in schema and "secret" not in schema, name
        assert "may_create" not in schema, name  # the right is the console's to give


def test_an_argument_a_tool_doesnt_have_is_refused() -> None:
    owner: Any = SimpleNamespace(owner_id=uuid.uuid4(), may_create_clients=False)
    asked = {"name": "Acme", "may_create_clients": True}
    said = asyncio.run(client_setup.call(None, owner, "propose_client", asked))  # type: ignore[arg-type]
    assert said["ok"] is False and said["errors"][0]["path"] == "may_create_clients"

"""Issue 707: a worker that stops while it mails loses none of it and repeats none. The statements
themselves, as the worker's own role on the isolation client's vault, with a stand-in for Resend."""

import asyncio
import os
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

import zm_worker
from zm_api import client_setup, outbox, releases
from zm_worker import notify, reminders

from .test_reminders import NOW, Engine, due_in, release_of, task

pytestmark = pytest.mark.integration

WHERE = f"localhost:{os.environ.get('PG_ISO_PORT', 5434)}/postgres"
PASSWORD = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")


class Killed(BaseException):
    """The worker's process ends here: nothing after it runs."""


class Resend:
    """Takes a mail once per idempotency key, as Resend does for 24 hours."""

    def __init__(self) -> None:
        self.posts: list[str] = []  # the key of every request
        self.at: dict[int, Callable[[], Any]] = {}  # what the nth request does

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.posts.append(request.headers["Idempotency-Key"])
        answer = self.at.pop(len(self.posts), lambda: None)()
        return answer or httpx.Response(200, json={"id": "e"})


class World:
    def __init__(self, vault: psycopg.Connection, tag: str) -> None:
        self.vault, self.tag, self.resend = vault, tag, Resend()
        self.to = f"{tag}@x.test"
        [(self.user,)] = self.sql(
            "insert into app.users (email, name, status) values (%s, 'Ana', 'active')"
            " returning id::text",
            self.to,
        )

    def sql(self, statement: str, *params: Any) -> list[tuple]:
        cur = self.vault.execute(statement, params)
        return cur.fetchall() if cur.description else []

    def due(self, n: int) -> list[str]:
        """`n` notification mails are due; their idempotency keys."""
        self.sql(
            "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
            " process_keys, sha256) values (9707, 'x707', '{}', '{}', '{}', '{}', '{}', 'x')"
        )
        [(case,)] = self.sql(
            "insert into app.cases (flow_key, code, release_version, process_instance_id,"
            " created_by) values ('f', %s, 9707, %s, %s) returning id",
            self.tag,
            self.tag,
            self.user,
        )
        rows = self.sql(
            "with e as (insert into app.events (kind, case_id, dedupe, processed_at)"
            " select 'approved', %s, %s || i, now() from generate_series(1, %s) i returning id)"
            " insert into app.notifications (event_id, user_id, channel, case_id, title, link)"
            " select id, %s, 'email', %s, 'Approved', '/app' from e returning id",
            case,
            self.tag,
            n,
            self.user,
            case,
        )
        return [f"zm-notify:{i}" for i in sorted(i for (i,) in rows)]

    def sent(self) -> int:
        [(n,)] = self.sql(
            "select count(*) from app.notifications where user_id = %s and sent_at is not null",
            self.user,
        )
        return n

    def later(self, **by: int) -> None:
        """Time passes for whatever is claimed."""
        for whose, id_ in (
            ("notifications set {} where user_id::text", self.user),
            ("sla_notices set {} where operaton_task_id", self.tag),
        ):
            by_ = "make_interval(hours => %s, mins => %s)"
            past = f"claimed_at = claimed_at - {by_}, first_claimed_at = first_claimed_at - {by_}"
            ago = (by.get("hours", 0), by.get("minutes", 0))
            self.sql(f"update app.{whose.format(past)} = %s", *ago, *ago, id_)

    def run(self, *passes: Callable[[Any, httpx.AsyncClient], Any]) -> list[Any]:
        """Each of `passes` in a worker of its own, all at the same time."""

        async def worker(one: Callable[[Any, httpx.AsyncClient], Any]) -> Any:
            db = create_async_engine(f"postgresql+asyncpg://zm_api:{PASSWORD}@{WHERE}")
            engine = Engine([task(id=self.tag, due=due_in(hours=1), assignee=self.user)])
            client = SimpleNamespace(slug="p", stage="live")
            ctx = SimpleNamespace(db=db, operaton=engine, client=client)
            try:
                async with httpx.AsyncClient(transport=httpx.MockTransport(self.resend)) as mail:
                    return await one(ctx, mail)
            finally:
                await db.dispose()

        async def go() -> list[Any]:
            return await asyncio.gather(*(worker(p) for p in passes))

        return asyncio.run(go())

    def mail(self, workers: int = 1) -> Counter[str]:
        async def one(ctx: Any, mail: httpx.AsyncClient) -> Counter[str]:
            out: Counter[str] = Counter()
            await notify.mail_out(ctx, mail, out)
            return out

        return sum(self.run(*[one] * workers), Counter())

    def remind(self) -> Counter[str]:
        return self.run(lambda ctx, mail: reminders.send(ctx, mail, now=NOW))[0]

    def unsent(self) -> list[tuple[str, str]]:
        """The owner's list of unsent mail (#472): this person's."""

        async def read(ctx: Any, _: httpx.AsyncClient) -> list[tuple[str, str]]:
            async with ctx.db.connect() as conn:
                found = await conn.execute(outbox._UNSENT, {"off": False, "n": 200})
                return [(m.subject, m.send_error) for m in found if m.to == self.to]

        return self.run(read)[0]


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setattr(releases, "release_for_task", release_of({}))
    monkeypatch.setenv("EMAIL_FROM", "Z <noreply@x.test>")
    monkeypatch.setenv("CLIENT_APP_BASE_URL", "https://app.x.test")
    tag = f"t-{uuid.uuid4().hex}"
    with psycopg.connect(f"postgresql://postgres:postgres@{WHERE}", autocommit=True) as vault:
        world = World(vault, tag)
        try:
            yield world
        finally:
            world.sql("delete from app.sla_notices where operaton_task_id = %s", tag)
            world.sql("delete from app.cases where code = %s", tag)
            world.sql("delete from app.releases where version = 9707")
            world.sql("delete from app.users where id = %s", world.user)


def killed() -> None:
    raise Killed


def refused() -> httpx.Response:
    return httpx.Response(403, json={"message": "No such domain"})


def test_a_worker_killed_at_the_4th_of_10_mails_loses_none(w: World) -> None:
    keys = w.due(10)
    w.resend.at[4] = killed  # Resend took it, the worker never heard
    with pytest.raises(Killed):
        w.mail()
    assert w.resend.posts == keys[:4] and w.sent() == 3
    assert w.mail() == {}  # still claimed: perhaps another worker is sending them
    w.later(minutes=11)
    assert w.mail() == {"emailed": 7} and w.sent() == 10
    assert w.resend.posts == keys[:4] + keys[3:]  # the 4th with its key: Resend sends it once
    w.later(minutes=11)
    assert w.mail() == {}


def test_two_workers_never_mail_the_same_one(w: World) -> None:
    keys = w.due(120)  # more than one claim's worth
    assert w.mail(workers=2) == {"emailed": 120}
    assert sorted(w.resend.posts) == sorted(keys)


def test_a_refused_mail_is_tried_again_and_the_others_go(w: World) -> None:
    keys = w.due(60)
    w.resend.at[2] = refused
    assert w.mail() == {"emailed": 59, "email_failed": 1}
    assert w.resend.posts == keys  # the refused one once a pass
    assert w.unsent() == [("Approved", "The mail service answered 403: No such domain")]
    assert w.mail() == {"emailed": 1} and w.resend.posts[60:] == [keys[1]]
    assert w.unsent() == []


def test_a_stop_signal_finishes_the_mail_being_sent_and_gives_the_rest_back(w: World) -> None:
    keys = w.due(60)
    w.resend.at[2] = zm_worker.stopping.set
    assert w.mail() == {"emailed": 2}
    zm_worker.stopping.clear()
    assert w.mail() == {"emailed": 58}  # the next worker's first pass has them
    assert w.resend.posts == keys


def test_a_mail_claimed_23_hours_ago_is_the_owners_to_know(w: World) -> None:
    [key] = w.due(1)
    w.resend.at[1] = killed
    with pytest.raises(Killed):
        w.mail()
    w.sql("update app.notifications set created_at = now() - interval '1 day'")
    w.later(hours=23, minutes=1)
    assert w.mail() == {} and w.resend.posts == [key]
    assert w.unsent() == [("Approved", notify.invites.GIVEN_UP)]

    async def setup(ctx: Any, _: httpx.AsyncClient) -> str:
        async with ctx.db.connect() as conn:
            return (await client_setup._mail(conn, None))["why"]

    [with_it] = w.run(setup)
    w.sql("delete from app.notifications where user_id = %s", w.user)
    assert w.run(setup) == [with_it]  # one lost mail doesn't say that sending fails


def test_a_mail_whose_case_is_archived_as_it_goes_counts_as_sent(w: World) -> None:
    w.due(1)
    archive = (  # as `archives` settles what isn't sent yet
        "update app.notifications set sent_at = now(), suppressed_at = now()"
        " where user_id = %s and sent_at is null"
    )
    w.resend.at[1] = lambda: w.sql(archive, w.user) and None
    assert w.mail() == {"emailed": 1}
    [(sent, held)] = w.sql(
        "select sent_at is not null, suppressed_at from app.notifications where user_id = %s",
        w.user,
    )
    assert (sent, held) == (True, None)


def test_a_reminder_claimed_and_not_sent_goes_out_after_10_minutes(w: World) -> None:
    w.resend.at[1] = killed
    with pytest.raises(Killed):
        w.remind()
    assert w.remind() == {}  # claimed, perhaps by a worker that still sends it
    w.later(minutes=11)
    assert w.remind() == {"reminded": 1}
    assert w.resend.posts == [f"{w.tag}:remind:14400:{w.to}"] * 2  # Resend sends it once
    w.later(minutes=11)
    assert w.remind() == {} and w.unsent() == []


def test_a_stop_signal_gives_a_reminder_back(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def two(*_: Any) -> list[tuple[str, str]]:
        return [(w.user, w.to), (w.user, f"2{w.to}")]

    monkeypatch.setattr(reminders, "people", two)
    w.resend.at[1] = zm_worker.stopping.set
    assert w.remind() == {} and len(w.resend.posts) == 1
    assert w.remind() == {} and len(w.resend.posts) == 1  # stopping: it takes no other
    zm_worker.stopping.clear()
    assert w.remind() == {"reminded": 1}
    assert len(set(w.resend.posts)) == 2


def test_a_reminder_claimed_23_hours_ago_is_the_owners_to_know(w: World) -> None:
    w.resend.at[1] = killed
    with pytest.raises(Killed):
        w.remind()
    w.later(hours=23, minutes=1)
    for _ in range(2):
        assert w.remind() == {} and len(w.resend.posts) == 1
        assert w.unsent() == [("Due soon: Check", notify.invites.GIVEN_UP)]


def unanswered() -> None:
    raise httpx.ReadTimeout("no answer")  # Resend may have taken it


@pytest.fixture(params=["mail", "remind"])
def one(request: pytest.FixtureRequest, w: World) -> Callable[[], Counter[str]]:
    """A pass with one mail due: a notification's, or a reminder's."""
    if request.param == "mail":
        w.due(1)
    return getattr(w, request.param)


def test_the_23_hours_count_from_the_first_try(w: World, one: Callable[[], Counter[str]]) -> None:
    w.resend.at = {1: killed, 2: killed}
    for _ in range(2):  # tried again 22 hours later, by a worker that dies too
        with pytest.raises(Killed):
            one()
        w.later(hours=22)
    for _ in range(2):  # 44 hours after the first try: Resend would send it again
        assert one() == {} and len(w.resend.posts) == 2
        assert [why for _, why in w.unsent()] == [notify.invites.GIVEN_UP]


def test_a_mail_without_an_answer_is_tried_for_23_hours(
    w: World, one: Callable[[], Counter[str]]
) -> None:
    w.resend.at = {1: unanswered, 2: refused}  # a later refusal doesn't undo the first try
    for _ in range(2):
        assert sum(one().values()) == 1
        w.later(hours=12)
    for _ in range(2):
        assert one() == {} and len(w.resend.posts) == 2
        assert [why for _, why in w.unsent()] == [notify.invites.GIVEN_UP]


def test_a_refused_mail_is_tried_for_days(w: World, one: Callable[[], Counter[str]]) -> None:
    w.resend.at = {1: refused, 2: refused}
    for _ in range(2):
        one()
        w.later(hours=25)
    assert sum(one().values()) == 1 and len(w.resend.posts) == 3 and w.unsent() == []


def test_a_mail_given_back_untried_goes_days_later(w: World) -> None:
    w.due(2)
    w.resend.at[1] = zm_worker.stopping.set
    w.mail()
    zm_worker.stopping.clear()
    w.later(hours=25)
    assert w.mail() == {"emailed": 1}


def test_a_reminder_one_person_got_is_not_sent_them_again_a_day_later(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def two(*_: Any) -> list[tuple[str, str]]:
        return [(w.user, w.to), (w.user, f"2{w.to}")]

    monkeypatch.setattr(reminders, "people", two)
    w.resend.at[2] = refused
    assert w.remind() == {"remind_failed": 1}
    w.later(hours=24)
    assert w.remind() == {} and len(w.resend.posts) == 2


@pytest.mark.parametrize("answer", [None, refused, zm_worker.stopping.set])
def test_an_old_reminders_end_leaves_the_moved_dates_claim_alone(
    w: World, monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Any] | None
) -> None:
    async def two(*_: Any) -> list[tuple[str, str]]:
        return [(w.user, w.to), (w.user, f"2{w.to}")]

    monkeypatch.setattr(reminders, "people", two)
    row = "select user_ids, claimed_at from app.sla_notices where operaton_task_id = %s"
    theirs: list[tuple] = []

    def moved() -> httpx.Response | None:
        """Another worker forgets the old date's claim and claims the new date's."""
        w.sql("delete from app.sla_notices where operaton_task_id = %s", w.tag)
        w.sql(
            "insert into app.sla_notices"
            " (operaton_task_id, kind, user_ids, claimed_at, first_claimed_at)"
            " values (%s, 'remind:14400', array[%s::uuid], now(), now())",
            w.tag,
            w.user,
        )
        theirs.extend(w.sql(row, w.tag))
        return answer() if answer else None

    w.resend.at[1] = moved
    w.remind()
    zm_worker.stopping.clear()
    assert w.sql(row, w.tag) == theirs
    w.later(minutes=11)  # that worker died
    assert w.remind() == {"reminded": 1}


def test_a_late_failure_leaves_another_workers_claim_alone(w: World) -> None:
    w.due(1)
    row = "select claimed_at, send_error from app.notifications where user_id = %s"

    def reclaimed() -> httpx.Response:
        w.sql("update app.notifications set claimed_at = now() where user_id = %s", w.user)
        theirs.extend(w.sql(row, w.user))
        return refused()

    theirs: list[tuple] = []
    w.resend.at[1] = reclaimed
    w.mail()
    assert w.sql(row, w.user) == theirs

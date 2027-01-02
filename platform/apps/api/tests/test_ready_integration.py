"""Release to client checks that the client is ready (issue 542), on a real database and engine:
`pytest -m integration` after dev-up.sh. A client in rehearsal runs a two-step flow of its own."""

import asyncio
import copy
import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from zm_api import checks, drafts
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.users import seed_users
from zm_schema.coverage import RULES

from .conftest import bearer, eventually, token
from .test_checks_integration import Site, make  # noqa: F401
from .test_publish import vault_sql
from .test_tasks import Stack
from .test_uniques_integration import workflow

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

DOMAIN = "ready.test"
DEPARTMENT = "readybd"


@pytest.fixture(autouse=True)
def people() -> Any:
    def clear() -> None:
        vault_sql("qsr", "delete from app.event_secrets")
        vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")

    clear()
    yield
    clear()


@pytest.fixture
def site(make: Callable[[str], Site], monkeypatch: pytest.MonkeyPatch) -> Site:  # noqa: F811
    # nobody can set unproved paths aside for good (issue 697), but they aren't tested here
    loose = replace(RULES["paths_proved"], firm=False)
    monkeypatch.setitem(RULES, "paths_proved", loose)
    vault_sql("qsr", "delete from app.mail_state")  # another file's worker pass wrote it
    s = make("rehearsal")
    # a department of its own: another test's people left in this vault hold none of its levels
    doc = json.loads(json.dumps(workflow([])).replace('"bd"', f'"{DEPARTMENT}"'))
    stages = doc["flows"][0]["stages"]
    del stages[1]["tasks"][0]  # its wait for an event; the event stays
    doc["brief"] = copy.deepcopy(s.doc["brief"])
    s.doc = doc
    s.save()
    # the pages and paths are issue 539's to test
    for rule in {c for c in s.stopping()} | {"paths_proved"}:
        said = {"mode": "warn", "reason": "Not tested here"}
        s.call("PUT", f"/checks/{rule}/setting", 204, json=said)
    return s


def seed(s: Site, *people: tuple[str, int], rehearsal: bool = True) -> dict[str, uuid.UUID]:
    rows = [
        {"email": f"{name}@{DOMAIN}", "name": name, "department": DEPARTMENT, "level": n}
        for name, n in people
    ]

    async def go() -> dict[str, uuid.UUID]:
        async with Stack() as stack:
            seeded = await seed_users(await stack.ctx(s.slug), rows, rehearsal=rehearsal)
            return {x.email.split("@")[0]: x.id for x in seeded}

    return asyncio.run(go())


class App:
    """The client app, as the test users."""

    def __init__(self, s: Site) -> None:
        self.s, self.users = s, seed(s, ("exec", 1), ("head", 2))

    def call(self, who: str, method: str, path: str, status: int = 200, **kw: Any) -> Any:
        auth = bearer(token(client=self.s.slug, sub=str(self.users[who])))
        headers = {**auth, "Idempotency-Key": str(uuid.uuid4())}
        answer = self.s.http.request(method, path, headers=headers, **kw)
        assert answer.status_code == status, answer.text
        return answer.json()

    def start(self) -> str:
        body = {"flow": "launch", "values": {"site_name": "Site"}}
        return self.call("exec", "POST", "/app/cases", 201, json=body)["code"]

    def step(self, who: str, code: str, **body: Any) -> None:
        path = f"/app/tasks?scope=mine&case={code}"
        [task, *_] = eventually(lambda: self.call(who, "GET", path))
        self.call(who, "POST", f"/app/tasks/{task['id']}/submit", json={"values": {}, **body})

    def finish(self, code: str) -> None:
        self.step("exec", code)
        self.step("head", code, outcome="approve")
        self.step("exec", code)


def test_release_waits_for_each_check_then_goes_on(site: Site) -> None:
    s = site
    # nothing published: nobody can pass that
    [stopped] = s.stopping("release").values()
    assert (stopped["rule"], stopped["passable"]) == ("not_published", False)
    s.call("POST", "/release", 422)
    s.call("POST", "/publish")
    app = App(s)
    stopping = s.stopping("release")
    assert set(stopping) == {"rehearsal_case", "event_secret_unset"}
    refused = s.call("POST", "/release", 422)
    assert {e["path"] for e in refused["errors"]} == {f"checks.{rule}" for rule in stopping}
    assert s.call("GET", "")["stage"] == "rehearsal"

    secret = {"kind": "bearer", "secret": "x" * 20}
    s.call("PUT", "/events/signed/secret", 204, json=secret)
    assert set(s.stopping("release")) == {"rehearsal_case"}

    # a rejected case, one half done, a repaired and an imported one aren't a full run
    closed, half, done = app.start(), app.start(), app.start()
    app.step("exec", closed)
    app.step("head", closed, outcome="reject", comment="No")
    app.step("exec", half)
    app.step("head", half, outcome="approve")
    assert set(s.stopping("release")) == {"rehearsal_case"}
    app.finish(done)
    eventually(lambda: s.stopping("release") == {})
    vault_sql("qsr", "update app.cases set imported_ref = 'X' where code = %s", done)
    assert set(s.stopping("release")) == {"rehearsal_case"}
    vault_sql("qsr", "update app.cases set imported_ref = null where code = %s", done)

    # a change not published yet, then published: its own version needs its own case
    step = s.doc["flows"][0]["stages"][0]["tasks"][0]
    step["name"] = "Codes and papers"
    s.save()
    assert set(s.stopping("release")) == {"draft_unpublished"}
    s.call("POST", "/publish")
    assert set(s.stopping("release")) == {"rehearsal_case"}
    app.finish(app.start())
    eventually(lambda: s.stopping("release") == {})

    # AC1: a level with no real person is named, though test users hold it; it doesn't stop, since
    # real people are invited only after Release
    seed(s, ("asha", 1), rehearsal=False)
    found = {c["rule"]: c for c in s.call("GET", "/checks?step=release")["checks"]}
    [left] = found["real_person"]["problems"]
    assert not found["real_person"]["stops"] and left.startswith("BD L2 has no real person")
    # AC2: every check passes, so Release goes on; email is never said to work
    mail = found["email_unchecked"]
    assert not mail["stops"] and "can't be seen" in mail["problems"][0]
    vault_sql("qsr", "insert into app.mail_state (missing) values ('{EMAIL_FROM}')")  # issue 472
    unset = [c for c in s.call("GET", "/checks?step=release")["checks"] if "email" in c["rule"]]
    vault_sql("qsr", "delete from app.mail_state")
    assert [(c["rule"], c["stops"]) for c in unset] == [("email_unset", False)]
    assert "EMAIL_FROM" in unset[0]["problems"][0]
    assert s.call("POST", "/release", 202)["stage"] == "releasing"


def test_a_changed_setting_alone_is_published_like_any_change(site: Site) -> None:
    s = site
    s.call("POST", "/publish")
    s.doc["flows"][0]["reassign"] = {"by": "same_or_above"}
    s.save()
    assert "draft_unpublished" in s.stopping("release")
    assert s.call("POST", "/publish")["created"] is True  # issue 573
    assert "draft_unpublished" not in s.stopping("release")


def test_passes_are_kept_by_the_next_publish_and_logged_at_release(site: Site) -> None:
    s = site
    s.call("POST", "/publish")
    s.pass_("event_secret_unset", "Their system sends none yet", "release")
    s.doc["fields"]["site_name"]["label"] = "Name of the site"
    s.save()
    s.call("POST", "/publish")
    assert set(s.stopping("release")) == {"rehearsal_case"}
    s.pass_("rehearsal_case", "Agreed", "release")
    s.call("POST", "/release", 202)
    passed = {(step, rule) for step, rule, why in s.log()[0] if not why.startswith("Set to warn")}
    assert passed == {("release", "rehearsal_case"), ("release", "event_secret_unset")}


def test_an_engine_that_doesnt_answer_refuses_release_and_next_steps_still_reads(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = site
    s.call("POST", "/publish")
    App(s).start()

    async def down(*_: Any, **__: Any) -> Any:
        raise OperatonError("history_variables", None, None)

    monkeypatch.setattr(OperatonClient, "history_variables", down)
    s.call("POST", "/release", 502)
    s.call("GET", "/checks?step=release", 502)
    assert s.call("GET", "")["stage"] == "rehearsal"

    async def read() -> list[checks.Check]:
        async with Stack() as stack:
            ctx = await stack.ctx(s.slug)
            async with ctx.db.connect() as conn:
                doc, sha = await drafts.read(conn)
            return await checks.of_draft(ctx, doc, sha)

    found = {c.gap.rule: c for c in asyncio.run(read())}
    assert "didn't answer" in found["rehearsal_case"].gap.message
    assert found["rehearsal_case"].stops == "release"
    assert found["real_person"].stops is None
    assert {found[r].phase for r in ("rehearsal_case", "real_person")} == {8, 9}

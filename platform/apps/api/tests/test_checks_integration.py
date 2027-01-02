"""The build checks (issue 539) against a real database and engine: `pytest -m integration` after
dev-up.sh. qsr publishes its template, live or in rehearsal, through the owner API."""

import argparse
import asyncio
import copy
import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import drafts, outbound, publish
from zm_api.errors import ServiceUnavailable
from zm_api.main import create_app
from zm_api.releases import cache_clear
from zm_api.templates import load_templates
from zm_schema import process
from zm_schema.paths import paths

from .conftest import bearer, token
from .test_publish import INI, ThenFails, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

TABLES = ("app.cases", "app.draft_checks", "app.check_passes", "app.check_settings",
          "app.releases", "app.drafts", "app.connections")  # fmt: skip
REJECT = "outcome:qsr_site_signoff:reject"


def clear() -> None:
    for table in TABLES:
        vault_sql("qsr", f"delete from {table}")
    cache_clear()


class Site:
    """One client, driven as its owner."""

    def __init__(self, http: TestClient, client_id: uuid.UUID, slug: str, owner: uuid.UUID) -> None:
        self.http, self.id, self.slug = http, client_id, slug
        self.doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "qsr"))
        for item in self.doc["brief"]["items"]:  # else its answers are still the template's
            item["state"] = "answered"
        self.auth = bearer(token("owner", client=None, sub=str(owner)))
        self.save()

    def save(self) -> None:
        vault_sql(
            "qsr",
            "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')"
            " on conflict (id) do update set workflow = excluded.workflow",
            json.dumps(self.doc),
        )

    def call(self, method: str, path: str, status: int = 200, **kw: Any) -> Any:
        headers = kw.pop("headers", self.auth)
        response = self.http.request(
            method, f"/owner/clients/{self.id}{path}", headers=headers, **kw
        )
        assert response.status_code == status, response.text
        return response.json() if response.content else None

    def stopping(self, step: str = "publish") -> dict[str, Any]:
        found = self.call("GET", f"/checks?step={step}")["checks"]
        return {c["rule"]: c for c in found if c["stops"]}

    def pass_(self, rule: str, reason: str, step: str = "publish", status: int = 200) -> None:
        seen = self.stopping(step)[rule]["seen"]
        body = {"step": step, "seen": seen, "reason": reason}
        self.call("PUT", f"/checks/{rule}/pass", status, json=body)

    def log(self) -> list[list[tuple[str, str, str]]]:
        """Each release's passed checks, newest first."""
        return [
            [(p["step"], p["rule"], p["reason"]) for p in r["checks_passed"]]
            for r in self.call("GET", "")["releases"]
        ]

    def prove(self, but: str | None = None) -> None:
        """A run on the draft as it is that took every path (but one)."""
        took = [p.id for p in paths(self.doc) if p.id != but]

        async def go() -> None:
            async with Stack() as stack:
                ctx = await stack.ctx(self.slug)
                async with ctx.db.begin() as conn:
                    draft, sha = await drafts.read(conn)
                    _, release = publish._compile(self.slug, draft, [], {})
                    await drafts.record_check(
                        conn, sha, "simulate", "store_launch", {}, took, True, None,
                        release.digest(), process.digest(draft),
                    )  # fmt: skip

        asyncio.run(go())

    def look(self, but: tuple[str, ...] = ()) -> None:
        """Looks right on every screen of the draft that is left (but some)."""
        for x in self.call("GET", "/draft/screens"):
            if x["state"] in ("not yet", "changed since", "rehearsed") and x["screen"] not in but:
                body = {"screen": x["screen"], "digest": x["digest"]}
                self.call("POST", "/draft/screens", json=body)

    def screens(self) -> dict[str, str]:
        return {x["screen"]: x["state"] for x in self.call("GET", "/draft/screens")}


@pytest.fixture
def make(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], Site]]:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    clear()
    made: list[Site] = []
    [owner] = asyncio.run(
        platform_sql(
            "insert into platform.owners (email, name, password_hash) values"
            " (:e, 'Asha', 'not-a-hash') returning id",
            e=f"owner-{uuid.uuid4().hex[:8]}@example.com",
        )
    )
    with TestClient(create_app()) as http:

        def go(stage: str, looked: bool = True) -> Site:
            """`looked`: a person has looked at every screen, which other tests aren't about."""
            client_id, slug = asyncio.run(register("qsr", "qsr", stage))
            made.append(Site(http, client_id, slug, owner["id"]))
            if looked:
                made[-1].look()
            return made[-1]

        try:
            yield go
        finally:
            clear()
            for s in made:
                asyncio.run(platform_sql("delete from platform.clients where id = :i", i=s.id))
                with engine_client("qsr") as op:
                    for d in op.get("deployment", params={"name": f"{s.slug}-release"}).json():
                        op.delete(f"deployment/{d['id']}", params={"cascade": "true"})
            asyncio.run(platform_sql("delete from platform.owners where id = :i", i=owner["id"]))


def test_one_unproved_reject_path_stops_a_live_client_until_the_owner_says_why(
    make: Callable[[str], Site],
) -> None:
    """AC2."""
    s = make("live")
    s.prove(but=REJECT)
    refused = s.call("POST", "/publish", 422)
    assert refused["code"] == "checks"
    [error] = refused["errors"]
    assert error["path"] == "checks.paths_proved" and REJECT in error["message"]
    assert s.log() == []

    body = {"seen": "something else", "reason": "x"}
    s.call("PUT", "/checks/paths_proved/pass", 409, json=body)
    s.call("PUT", "/checks/paths_proved/pass", 422, json={**body, "reason": "  "})
    s.pass_("paths_proved", "The client rejects on paper")
    done = s.call("POST", "/publish")
    assert any("Passed by Asha" in w and REJECT in w for w in done["warnings"])
    assert s.log() == [[("publish", "paths_proved", "The client rejects on paper")]]
    [shown] = [c for c in s.call("GET", "/checks")["checks"] if c["passed"]]
    assert shown["passed"][0]["by_name"] == "Asha"
    s.call("POST", "/publish")  # nothing changed: the same record, once
    assert len(s.log()[0]) == 1

    # a new name changes nothing about the process: what was proved and passed holds (issue 735)
    task = s.doc["flows"][0]["stages"][0]["tasks"][0]
    task["name"] = "Another step"
    s.doc["kpis"][0]["label"] = "Another figure"
    s.save()
    s.look()  # its form has a new name on it (issue 740)
    s.call("POST", "/publish")
    assert [entry[1] for entry in s.log()[0]] == ["paths_proved"]

    # the process changed: every path is asked about again
    task["delegable"] = False
    s.save()
    [error] = s.call("POST", "/publish", 422)["errors"]
    assert error["path"] == "checks.paths_proved"
    s.prove(but=REJECT)
    s.call("POST", "/publish", 422)
    s.prove()  # and once it is proved, the pass goes
    s.call("POST", "/publish")
    assert s.log()[0] == [] and vault_sql("qsr", "select count(*) from app.check_passes") == [(0,)]


def test_a_rehearsal_publishes_unproved_and_release_stops_until_proved_or_passed(
    make: Callable[[str], Site],
) -> None:
    s = make("rehearsal")
    assert s.stopping() == {}  # the template needs nothing passed
    assert any("paths not proved" in w for w in s.call("POST", "/publish")["warnings"])
    refused = s.call("POST", "/release", 422)
    # the rest is issue 542's (`test_ready_integration`)
    assert "checks.paths_proved" in {e["path"] for e in refused["errors"]}
    assert s.call("GET", "")["stage"] == "rehearsal"
    said = {"mode": "warn", "reason": "Not tested here"}
    s.call("PUT", "/checks/rehearsal_case/setting", 204, json=said)
    # what the draft proves since holds for its release: they compile alike
    s.prove(but=REJECT)
    [problem] = s.stopping("release")["paths_proved"]["problems"]
    assert REJECT in problem
    s.pass_("paths_proved", "Seen in the workshop", "release")
    assert s.call("POST", "/release", 202)["stage"] == "releasing"
    [log] = s.log()
    assert set(log) == {
        ("release", "paths_proved", "Seen in the workshop"),
        ("release", "rehearsal_case", "Set to warn: Not tested here"),
    }


def test_an_empty_brief_stops_a_rehearsal_and_a_setting_makes_it_warn(
    make: Callable[[str], Site],
) -> None:
    """AC1."""
    s = make("rehearsal")
    s.doc["brief"] = {"items": []}
    s.save()
    refused = s.call("POST", "/publish", 422)
    assert [e["path"] for e in refused["errors"]] == ["checks.brief_empty"]
    s.call("PUT", "/checks/page_name/setting", 422, json={"mode": "warn"})
    s.call("PUT", "/checks/nothing/setting", 404, json={"mode": "warn"})
    s.call("PUT", "/checks/brief_empty/setting", 422, json={"mode": "warn"})  # say why
    why = {"mode": "warn", "reason": "Told by phone"}
    s.call("PUT", "/checks/brief_empty/setting", 204, json=why)
    assert s.stopping() == {}
    s.call("POST", "/publish")
    assert [("publish", "brief_empty", "Set to warn: Told by phone")] in s.log()
    s.call("PUT", "/checks/brief_empty/setting", 204, json={"mode": "stop"})
    assert vault_sql("qsr", "select count(*) from app.check_settings") == [(0,)]


def test_a_manager_who_was_deactivated_is_nobody_to_escalate_to(
    make: Callable[[str], Site],
) -> None:
    """The worker passes over them (`reminders`), so the deadline would reach no one."""
    s = make("rehearsal")
    task = s.doc["flows"][0]["stages"][0]["tasks"][0]
    task["sla"] = {"due": "P1D", "escalate": [{"after": "P2D", "to": "holders_manager"}]}
    s.save()

    def told() -> bool:
        found = s.call("GET", "/checks")["checks"]
        return "deadline_nobody" in {c["rule"] for c in found}

    emails = [f"{who}-{uuid.uuid4().hex[:8]}@example.com" for who in ("lead", "exec")]
    try:
        [(lead,)] = vault_sql(
            "qsr",
            "insert into app.users (email, name, status) values (%s, 'Lead', 'active')"
            " returning id",
            emails[0],
        )
        vault_sql(
            "qsr",
            "insert into app.users (email, name, status, reports_to)"
            " values (%s, 'Exec', 'active', %s)",
            emails[1],
            lead,
        )
        assert not told()
        vault_sql("qsr", "update app.users set status = 'deactivated' where id = %s", lead)
        assert told()
    finally:
        for email in reversed(emails):
            vault_sql("qsr", "delete from app.users where email = %s", email)


def test_a_release_keeps_who_let_it_out_without_the_engine_check(
    make: Callable[[str], Site], monkeypatch: pytest.MonkeyPatch
) -> None:
    s = make("live")
    s.prove()
    why = {"mode": "warn", "reason": "The sandbox moves this week"}
    s.call("PUT", "/checks/sandbox_engine/setting", 204, json=why)
    with monkeypatch.context() as down:
        down.delenv("SANDBOX_OPERATON_URL")
        s.call("POST", "/publish")
    s.call("PUT", "/checks/sandbox_engine/setting", 204, json={"mode": "stop"})
    kept = ("publish", "sandbox_engine", "Set to warn: The sandbox moves this week")
    assert s.log() == [[kept]]


def test_a_retried_publish_keeps_its_own_checks(make: Callable[[str], Site]) -> None:
    """The first attempt's log is written, then its release isn't."""
    s = make("live")
    s.prove(but=REJECT)
    s.pass_("paths_proved", "The client rejects on paper")

    async def fails() -> None:
        async with Stack() as stack:
            platform: Any = ThenFails(stack.registry.engine())
            with pytest.raises(ServiceUnavailable, match="publish again"):
                await publish.publish(await stack.ctx(s.slug), platform, None)

    asyncio.run(fails())
    assert [len(x) for x in s.log()] == [1]
    s.prove()  # what was passed is proved before the retry
    s.call("POST", "/publish")
    assert s.log() == [[]]


def test_only_a_person_in_the_console_passes_a_check(make: Callable[[str], Site]) -> None:
    s = make("live")
    seen = s.stopping()["paths_proved"]["seen"]
    body = {"seen": seen, "reason": "I say so"}
    client = bearer(token("client", client=s.slug))
    for headers in (client, bearer("zmpat_" + "a" * 40), {}):
        for path, sent in (("pass", body), ("setting", {"mode": "warn"})):
            url = f"/owner/clients/{s.id}/checks/paths_proved/{path}"
            answer = s.http.put(url, headers=headers, json=sent)
            assert answer.status_code in (401, 403), answer.text
    assert s.stopping()["paths_proved"]["seen"] == seen


def test_a_step_waits_for_its_connection_to_be_set_and_tested(
    make: Callable[[str], Site], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 533: a rehearsal publishes with a warning; Release is refused and names the step."""
    status, sent = 401, []

    async def send(method: str, to: Any, body: bytes, _delivery: str) -> tuple[int, bytes]:
        sent.append((method, to["url"], body))
        return status, b"answer-secret"

    monkeypatch.setattr(outbound, "send", send)
    s = make("rehearsal")
    post = {"connector": "http_post", "connection": "erp", "inputs": {"kind": "site"}}
    s.doc["flows"][0]["stages"][0]["tasks"].append(
        {"id": "create_vendor", "name": "Create vendor", "integration": post}
    )
    s.save()
    s.prove()

    def refused(rule: str, says: str) -> None:
        problem = s.call("POST", "/release", 422)
        assert [e["path"] for e in problem["errors"]] == [f"checks.{rule}"]
        said = problem["errors"][0]["message"]
        assert "'erp'" in said and "Create vendor" in said and says in said

    warned = s.call("POST", "/publish")["warnings"]
    assert any("'erp' isn't set up" in w and "Create vendor" in w for w in warned)
    # what Release asks besides (issue 542)
    s.pass_("rehearsal_case", "Not what is tested here", "release")
    refused("connection_unset", "isn't set up")
    s.call("POST", "/connections/erp/test", 404)

    to = {"url": "https://erp.example.com/?key=url-secret", "kind": "bearer", "secret": "s" * 16}
    s.call("PUT", "/connections/erp", 204, json=to)
    refused("connection_test", "hasn't been tested")
    assert s.call("POST", "/connections/erp/test")["ok"] is False
    refused("connection_test", "answered 401")
    s.pass_("connection_test", "Their sandbox is down", "release")
    assert "connection_test" not in s.stopping("release")

    s.call("PUT", "/connections/erp", 204, json=to)  # set again: the pass was for the old one
    refused("connection_test", "hasn't been tested")
    status = 405
    assert s.call("POST", "/connections/erp/test")["ok"] is True
    [shown] = s.call("GET", "/connections")
    assert shown["test"]["said"] == "answered 405" and "secret" not in str(shown["test"])
    for headers in (bearer(token("client", client=s.slug)), bearer("zmpat_" + "a" * 40), {}):
        answer = s.http.post(f"/owner/clients/{s.id}/connections/erp/test", headers=headers)
        assert answer.status_code in (401, 403), answer.text
    assert sent == [("HEAD", to["url"], b"")] * 2  # neither Release nor a refused token sent one
    kept = vault_sql("qsr", "select test_ok, test_said from app.connections")
    assert kept == [(True, "answered 405")]
    assert s.call("POST", "/release", 202)["stage"] == "releasing"


def test_a_live_clients_publish_waits_for_a_tested_connection(
    make: Callable[[str], Site],
) -> None:
    s = make("live")
    post = {"connector": "http_post", "connection": "erp", "inputs": {"kind": "site"}}
    s.doc["flows"][0]["stages"][0]["tasks"].append(
        {"id": "create_vendor", "name": "Create vendor", "integration": post}
    )
    s.save()
    s.prove()
    refused = s.call("POST", "/publish", 422)
    assert [e["path"] for e in refused["errors"]] == ["checks.connection_unset"]
    s.pass_("connection_unset", "Set up next week")
    s.call("POST", "/publish")


# --- issue 740: a person looks at every screen before it is published -----------------------------

FORM = "step:qsr_licences"


def test_publish_waits_for_the_screens_nobody_looked_at_and_names_them(
    make: Callable[..., Site],
) -> None:
    s = make("rehearsal", looked=False)
    s.look(but=("page:legal", FORM))
    refused = s.call("POST", "/publish", 422)
    [error] = refused["errors"]
    assert error["path"] == "checks.screens_seen"
    stopping = s.stopping()["screens_seen"]
    assert len(stopping["problems"]) == 2
    assert any("Legal & Statutory page, as Legal & Statutory L1" in p for p in stopping["problems"])
    s.look()
    assert "screens_seen" not in s.stopping()
    s.call("POST", "/publish")

    # published: only a screen an edit touches is asked for again, and an undo brings the look back
    assert set(s.screens().values()) == {"looked at"}
    before = copy.deepcopy(s.doc)
    s.doc["fields"]["extra"] = {"type": "text", "label": "Extra check"}
    s.doc["forms"]["qsr_licences"]["sections"][0]["rows"].append([{"field": "extra"}])
    s.save()
    left = {k for k, state in s.screens().items() if state != "looked at"}
    theirs = {k for k in s.screens() if k.startswith(f"{FORM}__appr_")}  # they approve its answers
    assert theirs and left == {FORM} | theirs and s.screens()[FORM] == "changed since"
    s.doc = before
    s.save()
    assert s.screens()[FORM] == "looked at"


def test_another_owner_sees_who_passed_a_screen_and_when(make: Callable[..., Site]) -> None:
    s = make("rehearsal", looked=False)
    s.look(but=(FORM,))
    found = {x["screen"]: x for x in s.call("GET", "/draft/screens")}
    assert found["page:legal"]["by"] == "Asha" and found["page:legal"]["at"]
    assert (found[FORM]["by"], found[FORM]["state"]) == (None, "not yet")


def test_a_look_is_of_the_screen_as_it_was_seen(make: Callable[..., Site]) -> None:
    s = make("rehearsal", looked=False)
    seen = next(x for x in s.call("GET", "/draft/screens") if x["screen"] == FORM)
    s.doc["forms"]["qsr_licences"]["sections"][0]["title"] = "Another title"
    s.save()
    body = {"screen": FORM, "digest": seen["digest"]}
    assert (
        "changed while you were looking"
        in s.call("POST", "/draft/screens", 409, json=body)["detail"]
    )
    assert s.screens()[FORM] == "not yet"


def test_a_client_published_before_this_isnt_asked_for_its_old_screens(
    make: Callable[..., Site],
) -> None:
    s = make("live")
    s.prove()
    s.call("POST", "/publish")
    vault_sql("qsr", "delete from app.draft_checks where kind = 'look'")
    assert set(s.screens().values()) == {"as published"} and "screens_seen" not in s.stopping()
    s.doc["apps"]["nav"][1]["label"] = "All sites"
    s.save()
    assert {k for k, state in s.screens().items() if state != "as published"} == {"page:stores"}
    left = s.stopping()["screens_seen"][
        "problems"
    ]  # once for whoever starts a store, once for the rest
    assert len(left) == 2 and all("All sites page" in p for p in left)


def test_a_person_passes_the_screens_with_a_reason_kept_on_the_release(
    make: Callable[..., Site],
) -> None:
    s = make("rehearsal", looked=False)
    s.pass_("screens_seen", "The client saw them in the workshop")
    s.call("POST", "/publish")
    assert ("publish", "screens_seen", "The client saw them in the workshop") in s.log()[0]
    # enough for the rehearsal: Publish doesn't ask again, and Release to client does
    assert set(s.screens().values()) == {"rehearsed"} and "screens_seen" not in s.stopping()
    assert s.stopping("release")["screens_rehearsed"]["problems"]
    s.look()
    assert "screens_rehearsed" not in s.stopping("release")


def test_only_an_owner_in_the_console_passes_a_screen(make: Callable[..., Site]) -> None:
    s = make("rehearsal", looked=False)
    x = s.call("GET", "/draft/screens")[0]
    body = {"screen": x["screen"], "digest": x["digest"]}
    url = f"/owner/clients/{s.id}/draft/screens"
    for headers in (bearer(token("client", client=s.slug)), bearer("zmpat_" + "a" * 40), {}):
        assert s.http.post(url, headers=headers, json=body).status_code in (401, 403)
    assert s.screens()[x["screen"]] == "not yet"


def test_a_silent_overwrite_a_rule_reads_stops_release_until_it_is_passed_or_fixed(
    make: Callable[..., Site],
) -> None:
    """Issue 644: two steps at once fill the area, the last one wins, and a rule goes by it."""
    s = make("rehearsal")
    [stage, *_] = s.doc["flows"][0]["stages"]
    fields = s.doc["fields"]
    fields["area_2"] = {"type": "number", "label": "Area", "on_conflict": "last_wins"}
    fields["area_ok"] = {"type": "text", "label": "Checked"}
    row = [[{"field": "area_2"}]]
    s.doc["forms"]["area"] = {"sections": [{"key": "a", "title": "Area", "rows": row}]}
    who = {"department": stage["department"], "level": 1}
    two = [{"id": k, "name": k.title(), "performer": who, "form": "area"} for k in ("one", "two")]
    last = {"id": "three", "name": "Three", "performer": who,
            "skip_if": {"field": "area_2", "op": "gt", "value": 5}}  # fmt: skip
    stage["tasks"] = [{"key": "both", "lanes": [[t] for t in two]}, *stage["tasks"], last]
    s.save()
    s.look()
    assert "value_overwrite" not in s.stopping()
    s.call("POST", "/publish")  # it may be tried
    [problem] = s.stopping("release")["value_overwrite"]["problems"]
    for words in ("'one' and 'two'", "'area_2'", "the skip rule of 'Three'", "update_field"):
        assert words.lower() in problem.lower()
    s.pass_("value_overwrite", "They fill it together", "release")
    assert "value_overwrite" not in s.stopping("release")
    fields["area_2"]["on_conflict"] = "refuse"
    s.save()
    s.call("POST", "/publish")
    found = s.call("GET", "/checks?step=release")["checks"]
    [now] = [c for c in found if c["rule"] == "value_overwrite"]
    assert not now["stops"]  # asked first: only advice

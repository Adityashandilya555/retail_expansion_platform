"""Connector steps (#245): what is sent, and what each answer does to the case. The real engine's
half (the error boundary, the incident, Retry) is in test_connectors_integration.py."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from zm_api import connections, handovers, hooks, one_value, outbound, reassign
from zm_schema.models import Locale
from zm_worker import connectors, external_tasks, invites

SYSTEM = uuid.uuid4()
ASHA = uuid.uuid4()
FIELDS = {
    "site_name": {"type": "text", "label": "Site name"},
    "rent": {"type": "currency", "label": "Rent"},
    "starts": {"type": "date", "label": "Starts on"},
    "city": {"type": "select", "label": "City", "options": [{"id": "pnq", "label": "Pune"}]},
    "owner": {"type": "user", "label": "Owner"},
    "note": {"type": "text", "label": "Note"},
    "vendor_code": {"type": "text", "label": "Vendor code"},
    "letter": {
        "type": "document",
        "label": "LOI",
        "document": {"accept": ["pdf"], "max_mb": 5},
    },
}
VALUES = {
    "site_name": "Phoenix & Co <Pune>",
    "rent": 1234567.5,
    "starts": "2027-04-01",
    "city": "pnq",
    "owner": str(ASHA),
}
POST = {
    "connector": "http_post",
    "connection": "erp",
    "inputs": {
        "name": {"field": "site_name"},
        "rent": {"field": "rent"},
        "owner": {"field": "owner"},
        "note": {"field": "note"},
        "line": "{{city}} from {{ starts }}",
        "kind": 2,
    },
    "outputs": {"vendor.code": "vendor_code"},
}
SECRET = "a-long-shared-secret"
IP = "93.184.216.34"
TASK = {
    "id": "t1",
    "activityId": "create_vendor",
    "processInstanceId": "pi-2",
    "businessKey": "MX-0007",
    "retries": None,
}


class World:
    """The case and the engine around one step; `saved` is what the step left on the case."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, integration: dict[str, Any], stage: str = "live"
    ) -> None:
        self.saved: list[connections.Run] = []
        self.calls: list[tuple[Any, ...]] = []
        self.files: dict[str, bytes] = {}
        self.rows: list[dict[str, Any]] = []
        self.engine_down = False
        self.busy = False  # someone else is changing the case
        self.connection: dict[str, Any] | None = {
            "url": "https://erp.example.com/vendors?x=1",
            "kind": "hmac",
            "secret": SECRET,
        }
        world = self

        class Engine:
            async def complete_external(self, task: str, worker: str, values: Any) -> None:
                if world.engine_down:
                    raise httpx.ConnectError("down")
                world.calls.append(("complete", values))

            async def external_failure(self, t: str, w: str, why: str, left: int, ms: int) -> None:
                world.calls.append(("failure", why, left, ms))

            async def external_bpmn_error(self, t: str, w: str, code: str, why: str) -> None:
                world.calls.append(("error", code, why))

        class Conn:
            async def execute(self, stmt: Any, params: Any = None) -> Any:
                world.rows.append(params)
                return SimpleNamespace(scalar_one_or_none=lambda: "asha@example.com")

        class Db:
            async def __aenter__(self) -> Conn:
                return Conn()

            async def __aexit__(self, *_: Any) -> None: ...

            def connect(self) -> "Db":
                return self

            begin = connect

        async def put(key: str, data: bytes) -> None:
            self.files[key] = data

        self.ctx: Any = SimpleNamespace(
            operaton=Engine(),
            db=Db(),
            storage=SimpleNamespace(put=put),
            client=SimpleNamespace(slug="acme", stage=stage),
        )
        case: Any = SimpleNamespace(
            id=uuid.uuid4(),
            code="MX-0007",
            flow="f",
            release_version=1,
            process_instance_id="pi-1",
        )
        step = connectors.Step(
            self.ctx,
            case,
            {"fields": FIELDS},
            "create_vendor",
            integration,
            "t1",
            VALUES,
            {str(ASHA): "Asha Rao"},
            SYSTEM,
        )

        async def load(ctx: Any, task: Any) -> Any:
            return step, self.saved[0] if self.saved else None

        async def save_run(
            ctx: Any, c: Any, sid: str, it: Any, task: str, by: Any, run: Any
        ) -> Any:
            assert (sid, task, by) == ("create_vendor", "t1", SYSTEM)
            if not self.saved:
                self.saved.append(run)
            return {"vendor_code": run.values["vendor_code"]} if "vendor_code" in run.values else {}

        async def found(conn: Any, key: str) -> Any:
            assert key == "erp"
            return self.connection

        async def address_of(host: str, port: int) -> str:
            assert (host, port) == ("erp.example.com", 443)
            return IP

        @asynccontextmanager
        async def moving(ctx: Any, case_id: Any) -> Any:
            assert case_id == case.id
            if self.busy:
                raise reassign.Busy
            yield None

        monkeypatch.setattr(reassign, "moving", moving)
        monkeypatch.setattr(connectors, "load", load)

        async def current(ctx: Any, case_id: Any, version: int, names: Any) -> Any:
            return names  # nothing newer was saved

        monkeypatch.setattr(one_value, "current", current)

        async def shared_of(ctx: Any, version: int, values: Any) -> tuple[dict[str, Any], bool]:
            return {}, False  # test_one_value.py has the fields two steps fill

        monkeypatch.setattr(one_value, "shared_of", shared_of)
        monkeypatch.setattr(connections, "save_run", save_run)
        monkeypatch.setattr(connections, "load", found)
        monkeypatch.setattr(outbound, "address_of", address_of)

    def run(self, **task: Any) -> str:
        return asyncio.run(external_tasks.handle_connector(self.ctx, {**TASK, **task}))


def erp(status: int = 200, **answer: Any) -> respx.Route:
    return respx.post(f"https://{IP}/vendors?x=1").respond(status, **answer)


@respx.mock
def test_the_erp_gets_the_mapped_fields_signed_and_its_code_is_saved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, POST)
    route = erp(json={"vendor": {"code": 90210}})
    assert world.run() == "ran"
    request = route.calls.last.request
    assert json.loads(request.content) == {
        "case_code": "MX-0007",
        "step": "create_vendor",
        "data": {
            "name": "Phoenix & Co <Pune>",
            "rent": 1234567.5,
            "owner": "Asha Rao",
            "note": None,
            "line": "Pune from 1 Apr 2027",
            "kind": 2,
        },
    }
    assert request.headers["host"] == "erp.example.com"
    assert request.extensions["sni_hostname"] == "erp.example.com"  # the certificate's name
    assert request.headers["x-zm-delivery"] == "t1"  # the same on every try
    # the same signature our own webhooks check
    assert hooks.authentic({"kind": "hmac", "secret": SECRET}, request.content, request.headers)
    assert world.saved == [connections.Run({"vendor_code": "90210"}, "done", None)]
    assert world.calls == [("complete", {"vendor_code": "90210"})]


@respx.mock
def test_a_run_saved_before_a_crash_is_completed_not_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, POST)
    route = erp(json={"vendor": {"code": "V1"}})
    world.engine_down = True
    assert world.run() == "retry"
    world.engine_down = False
    assert world.run() == "resumed"
    assert route.call_count == 1
    assert world.calls[-1] == ("complete", {"vendor_code": "V1"})


@respx.mock
@pytest.mark.parametrize(("left", "then", "wait"), [(None, 2, 60_000), (2, 1, 600_000), (1, 0, 0)])
def test_an_outage_is_tried_again_after_1_then_10_minutes_then_an_incident(
    monkeypatch: pytest.MonkeyPatch, left: int | None, then: int, wait: int
) -> None:
    world = World(monkeypatch, POST)
    erp(503, json={"message": "maintenance"})
    assert world.run(retries=left) == "retry"
    said = "erp.example.com answered 503: maintenance"
    assert world.calls == [("failure", said, then, wait)]
    assert world.saved == []


@respx.mock
def test_refused_data_goes_to_on_error_with_the_reason_else_it_is_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World(monkeypatch, {**POST, "on_error": {"to": "fix_it"}})
    erp(422, json={"detail": "GSTIN is not valid"})
    said = "erp.example.com answered 422: GSTIN is not valid"
    assert world.run() == "sent_back"
    assert world.calls == [("error", "ZM_http_post_FAILED", said)]
    assert world.saved == [connections.Run({}, "refused", said)]

    world = World(monkeypatch, POST)
    assert world.run() == "refused"
    assert world.calls == [("failure", said, 0, 0)]
    assert world.saved == []


@respx.mock
@pytest.mark.parametrize(
    ("status", "answer", "says"),
    [
        (200, {"json": {"vendor": {}}}, "answered without 'vendor.code'"),
        (200, {"text": "<html>"}, "answered without 'vendor.code'"),
        (200, {"json": {"vendor": {"code": ["V1"]}}}, "/vendor_code"),
        (200, {"content": b"x" * (outbound.MAX_ANSWER + 1)}, "more than 1 MB"),
        (302, {"headers": {"location": "https://10.0.0.1/"}}, "redirects aren't followed"),
        (401, {}, "check the connection's URL and secret"),
    ],
)
def test_an_answer_we_cant_use_is_an_incident_even_with_on_error(
    monkeypatch: pytest.MonkeyPatch, status: int, answer: dict[str, Any], says: str
) -> None:
    world = World(monkeypatch, {**POST, "on_error": {"to": "fix_it"}})
    route = erp(status, **answer)
    assert world.run() == "refused"
    ((kind, said, left, _),) = world.calls
    assert (kind, left, route.call_count) == ("failure", 0, 1) and says in said
    assert world.saved == []


def test_a_connection_nobody_set_up_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch, POST)
    world.connection = None
    assert world.run() == "refused"
    assert "'erp' isn't set up" in world.calls[0][1]


@respx.mock
@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
def test_a_private_address_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    async def resolve(host: str, port: int, **_: Any) -> Any:  # one public, one not
        return [(0, 0, 0, "", (IP, port)), (0, 0, 0, "", (address, port))]

    async def go() -> None:
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        await connectors.post({"url": "https://erp.example.com/", "kind": "bearer"}, {}, "t1")

    with pytest.raises(connectors.Refused, match="isn't a public address"):
        asyncio.run(go())
    assert respx.calls.call_count == 0


def test_a_slow_name_lookup_is_inside_the_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(host: str, port: int) -> str:
        await asyncio.sleep(60)
        return IP

    monkeypatch.setattr(outbound, "address_of", never)
    monkeypatch.setattr(outbound, "TIMEOUT_S", 0.01)
    with pytest.raises(connectors.Busy, match="didn't answer"):
        asyncio.run(connectors.post({"url": "https://erp.example.com/"}, {}, "t1"))


@pytest.mark.parametrize(
    "url",
    [
        "http://erp.example.com/",
        "https://localhost/",
        "https://me:secret@erp.example.com/",
        "ftp://erp.example.com",
        "https://erp.example.com:bad/",
        "",
    ],
)
def test_a_connection_is_https_to_a_named_host(url: str) -> None:
    assert connections.url_problem(url)
    assert connections.url_problem("https://erp.example.com:8443/api") is None


MAIL = {
    "connector": "email",
    "inputs": {
        "to": {"field": "owner"},
        "subject": "LOI for\n{{site_name}}",
        "body": "Rent {{rent}}",
    },
}


@pytest.fixture
def mail_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for var, value in zip(
        invites.MAIL_ENV, ("re_k", "noreply@example.com", "https://a"), strict=True
    ):
        monkeypatch.setenv(var, value)


@respx.mock
def test_an_email_is_filled_from_the_case_and_sent_once_per_step(
    monkeypatch: pytest.MonkeyPatch, mail_on: None
) -> None:
    world = World(monkeypatch, MAIL)
    route = respx.post(invites.RESEND_URL).respond(200, json={})
    assert world.run() == "ran"
    request = route.calls.last.request
    assert json.loads(request.content) == {
        "from": "noreply@example.com",
        "to": ["asha@example.com"],
        "subject": "LOI for Phoenix & Co <Pune>",
        "text": "Rent ₹12,34,567.5",
    }
    assert request.headers["idempotency-key"] == "zm-step:t1"
    assert world.saved == [connections.Run({}, "done", None)]


@respx.mock
@pytest.mark.parametrize(
    ("to", "says"),
    [
        ("{{note}}", "'Note' has no value yet"),
        ("a@b.com, c@d.com", "isn't an e-mail address"),
        ("{{site_name}}", "isn't an e-mail address"),
    ],
)
def test_an_email_to_nobody_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, mail_on: None, to: str, says: str
) -> None:
    world = World(monkeypatch, {**MAIL, "inputs": {**MAIL["inputs"], "to": to}})  # type: ignore[dict-item]
    assert world.run() == "refused"
    assert says in world.calls[0][1]
    assert respx.calls.call_count == 0


LETTER = {
    "connector": "pdf_letter",
    "inputs": {"title": "LOI {{site_name}}", "body": "Dear {{owner}},\n\nRent: {{rent}}\nYours"},
    "outputs": {"file": "letter"},
}


def test_a_letter_becomes_a_file_of_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch, LETTER)
    assert world.run() == "ran"
    ((key, data),) = world.files.items()
    assert data.startswith(b"%PDF-") and len(data) < 100_000  # only the letters used are embedded
    assert key.startswith("cases/MX-0007/create_vendor/letter/") and key.endswith(".pdf")
    (run,) = world.saved
    assert run.values["letter"]["key"] == key
    assert run.values["letter"]["name"] == "LOI Phoenix & Co <Pune>.pdf"
    row = world.rows[-1]
    assert (row["k"], row["s"], row["u"]) == (key, len(data), SYSTEM)


def test_a_letter_we_cant_print_is_refused() -> None:
    assert connectors.pdf("₹ – “é”", "a <b>&amp; c\n\n" * 200).startswith(b"%PDF-")
    with pytest.raises(connectors.Refused, match="has no 'क'"):
        connectors.pdf("LOI", "क")


@pytest.mark.parametrize(
    ("n", "says"),
    [(0, "0"), (999, "999"), (1000, "1,000"), (-1234567, "-12,34,567"), (100000.25, "1,00,000.25")],
)
def test_numbers_read_as_the_app_shows_them(n: float, says: str) -> None:
    assert connectors.grouped(n) == says


@pytest.mark.parametrize(
    ("type", "value", "says"),
    [
        ("percent", 12.5, "12.5 %"),
        ("rating", 4, "4/5"),
        ("currency", 150000, "₹1,50,000"),
        ("number", 12.5, "12.5"),
        ("lookup", {"id": "r1", "label": "Phoenix Mall"}, "Phoenix Mall"),
        ("address", {"line1": "12 SV Road", "city": "Mumbai", "pin": "400058"}, None),
        ("address", {"text": "12 SV Road, Mumbai", "pin": "400058"}, "12 SV Road, Mumbai 400058"),
    ],
)
def test_a_value_keeps_its_unit_in_a_text(type: str, value: Any, says: str | None) -> None:
    field = {"type": type, "label": "X"}
    assert connectors.shown(field, value, {}) == (says or "12 SV Road, Mumbai, 400058")


# --- a rehearsal (#364) -------------------------------------------------------------------------


def answering(monkeypatch: pytest.MonkeyPatch, answer: str) -> None:
    async def found(conn: Any, flow: str, step: str) -> str:
        assert (flow, step) == ("f", "create_vendor")
        return answer

    monkeypatch.setattr(connections, "rehearsal_answer", found)


@respx.mock(assert_all_mocked=True)  # a request nobody mocked fails the test
def test_a_rehearsal_sends_nothing_and_completes_with_a_sample_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answering(monkeypatch, "done")
    world = World(monkeypatch, POST, stage="rehearsal")
    route = erp(json={"vendor": {"code": "V1"}})
    assert world.run() == "stood_in"
    assert route.call_count == 0 and respx.calls.call_count == 0
    ((values, outcome, comment),) = [(r.values, r.outcome, r.comment) for r in world.saved]
    assert outcome == "done" and isinstance(values["vendor_code"], str)
    assert comment == "Rehearsal: nothing sent to 'erp', sample answer"
    assert world.calls == [("complete", {"vendor_code": values["vendor_code"]})]


def test_a_rehearsal_names_a_rehearsal_member_for_a_person_a_rule_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person output has no sample: a rehearsal member, so a route on it has a value."""
    answering(monkeypatch, "done")
    member = uuid.uuid4()

    async def first(conn: Any) -> uuid.UUID:
        return member

    monkeypatch.setattr(connections, "rehearsal_member", first)
    outputs = {"vendor.code": "vendor_code", "vendor.owner": "owner"}
    world = World(monkeypatch, {**POST, "outputs": outputs}, stage="rehearsal")
    assert world.run() == "stood_in"
    assert world.saved[0].values["owner"] == str(member)


@respx.mock(assert_all_mocked=True)
def test_a_rehearsal_refusal_takes_on_error_else_it_is_an_incident_never_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answering(monkeypatch, "refused")
    said = "Rehearsal: set to be refused by the other system"
    world = World(monkeypatch, {**POST, "on_error": {"to": "fix_it"}}, stage="rehearsal")
    assert world.run() == "sent_back"
    assert world.calls == [("error", "ZM_http_post_FAILED", said)]

    world = World(monkeypatch, POST, stage="rehearsal")
    assert world.run() == "refused"
    assert world.calls == [("failure", said, 0, 0)] and world.saved == []
    assert respx.calls.call_count == 0


@respx.mock(assert_all_mocked=True)
def test_a_rehearsal_stop_is_an_incident_for_do_it_by_hand(monkeypatch: pytest.MonkeyPatch) -> None:
    answering(monkeypatch, "stop")
    world = World(monkeypatch, {**POST, "on_error": {"to": "fix_it"}}, stage="rehearsal")
    assert world.run() == "refused"
    assert world.calls == [("failure", "Rehearsal: set to stop at this step: do it by hand", 0, 0)]
    assert world.saved == [] and respx.calls.call_count == 0


@respx.mock(assert_all_mocked=True)
def test_a_rehearsal_email_sends_nothing_and_records_who_would_get_it(
    monkeypatch: pytest.MonkeyPatch, mail_on: None
) -> None:
    answering(monkeypatch, "done")
    world = World(monkeypatch, MAIL, stage="rehearsal")
    assert world.run() == "stood_in"
    assert respx.calls.call_count == 0
    said = "Rehearsal: would have sent to asha@example.com: LOI for Phoenix & Co <Pune>"
    assert world.saved == [connections.Run({}, "done", said)]


def test_a_rehearsal_letter_is_still_made(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(monkeypatch, LETTER, stage="releasing")
    assert world.run() == "ran"
    assert len(world.files) == 1


def test_a_step_is_read_from_the_release_of_the_tasks_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A case moved from v1 (the step has `on_error`) to v2 (it hasn't) while
    `app.cases.release_version` still says 1: a refusal is an incident, not a `bpmnError` that
    v2 has no boundary for."""
    from zm_api import releases, tasks

    def flow(integration: dict[str, Any]) -> dict[str, Any]:
        step = {"id": "create_vendor", "name": "Vendor", "integration": integration}
        stage = {"key": "s", "tasks": [step]}
        return {"fields": FIELDS, "flows": [{"key": "f", "stages": [stage]}]}

    v1, v2 = flow({**POST, "on_error": {"to": "fix_it"}}), flow(POST)
    case = tasks.Case(uuid.uuid4(), "MX-0007", "f", 1, "pi-1", datetime.now(UTC))
    world = World(monkeypatch, POST, stage="rehearsal")
    monkeypatch.undo()  # the real `load`, around a fake store
    answering(monkeypatch, "refused")
    asked: list[str] = []

    async def release_for_task(ctx: Any, definition: str) -> Any:
        asked.append(definition)
        return SimpleNamespace(version=2, workflow=v2)

    async def by_code(conn: Any, codes: list[str]) -> Any:
        return {"MX-0007": case}

    async def workflows(conn: Any, versions: list[int]) -> Any:
        return {1: v1, 2: v2}

    async def nothing(*_: Any) -> Any:
        return None

    async def none_saved(conn: Any, task: str) -> Any:
        return None

    async def latest(conn: Any, case_id: Any, wanted: list[str]) -> Any:
        return VALUES

    async def names(conn: Any, ids: Any) -> Any:
        return {}

    async def system(conn: Any) -> Any:
        return SYSTEM

    @asynccontextmanager
    async def moving(ctx: Any, case_id: Any, up_to: float) -> Any:
        yield None

    async def none_on_the_way(conn: Any, case_id: Any, fields: Any) -> None:
        assert case_id == case.id and "rent" in fields  # issue 694

    monkeypatch.setattr(reassign, "moving", moving)
    monkeypatch.setattr(handovers, "landed", nothing)
    monkeypatch.setattr(tasks, "refuse_if_on_the_way", none_on_the_way)
    monkeypatch.setattr(releases, "release_for_task", release_for_task)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    monkeypatch.setattr(tasks, "_workflows", workflows)
    monkeypatch.setattr(connections, "run_of", none_saved)
    monkeypatch.setattr(tasks, "latest_values", latest)
    monkeypatch.setattr(tasks, "names_of", names)
    monkeypatch.setattr(hooks, "_system_user", system)
    assert world.run(processDefinitionId="stage_s:2:abc") == "refused"
    assert asked == ["stage_s:2:abc"]
    assert world.calls == [("failure", "Rehearsal: set to be refused by the other system", 0, 0)]


def test_a_task_of_no_known_release_is_an_incident(monkeypatch: pytest.MonkeyPatch) -> None:
    from zm_api import releases
    from zm_api.errors import NotFound

    world = World(monkeypatch, POST)
    monkeypatch.undo()

    async def release_for_task(ctx: Any, definition: str) -> Any:
        raise NotFound("No release for this process")

    monkeypatch.setattr(releases, "release_for_task", release_for_task)
    assert world.run(processDefinitionId="elsewhere:1:x") == "refused"
    assert world.calls == [("failure", "No release for this process", 0, 0)]


# --- gstin_verify, pan_verify, penny_drop ------------------------------------------------------

GSTIN = {
    "connector": "gstin_verify",
    "connection": "erp",
    "inputs": {"gstin": "{{site_name}}"},
    "on_error": {"to": "fix_it"},
}


def verifying(monkeypatch: pytest.MonkeyPatch, integration: dict[str, Any], value: str) -> World:
    monkeypatch.setitem(VALUES, "site_name", value)
    return World(monkeypatch, integration)


@respx.mock
def test_a_valid_gstin_is_checked_with_the_clients_service_and_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = verifying(monkeypatch, GSTIN, " 27aapfu0939f1zv ")
    route = erp(json={"valid": True})
    assert world.run() == "ran"
    request = route.calls.last.request
    assert json.loads(request.content) == {
        "case_code": "MX-0007",
        "step": "create_vendor",
        "check": "gstin",
        "data": {"gstin": "27AAPFU0939F1ZV"},
    }
    assert hooks.authentic({"kind": "hmac", "secret": SECRET}, request.content, request.headers)
    assert world.calls == [("complete", {})]


@respx.mock
def test_an_invalid_gstin_goes_to_on_error_not_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = verifying(monkeypatch, GSTIN, "27AAPFU0939F1ZV")
    erp(json={"valid": False, "reason": "GSTIN is cancelled"})
    assert world.run() == "sent_back"
    said = "erp.example.com says it isn't valid: GSTIN is cancelled"
    assert world.calls == [("error", "ZM_gstin_verify_FAILED", said)]


@respx.mock
@pytest.mark.parametrize("typo", ["27AAPFU0939F1ZX", "27AAPFU0939F1Z", "not a gstin"])
def test_a_malformed_gstin_goes_back_without_a_check(
    monkeypatch: pytest.MonkeyPatch, typo: str
) -> None:
    world = verifying(monkeypatch, GSTIN, typo)
    route = erp(json={"valid": True})
    assert world.run() == "sent_back"
    assert route.call_count == 0
    assert world.calls == [("error", "ZM_gstin_verify_FAILED", f"'{typo}' isn't a valid GSTIN")]


@respx.mock
@pytest.mark.parametrize(
    ("answer", "outcome"),
    [({"json": {"ok": 1}}, "refused"), ({"status_code": 503}, "retry")],
)
def test_a_service_that_cant_say_is_an_incident_or_tried_again(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], outcome: str
) -> None:
    world = verifying(monkeypatch, GSTIN, "27AAPFU0939F1ZV")
    respx.post(f"https://{IP}/vendors?x=1").respond(**answer)
    assert world.run() == outcome
    assert world.calls[0][0] == "failure"


@respx.mock
def test_a_penny_drop_sends_the_account_and_a_pan_its_pan(monkeypatch: pytest.MonkeyPatch) -> None:
    drop = {
        "connector": "penny_drop",
        "connection": "erp",
        "inputs": {"account_number": "0012 3456 7890", "ifsc": "hdfc0001234", "name": "{{city}}"},
    }
    world = World(monkeypatch, drop)
    route = erp(json={"valid": True})
    assert world.run() == "ran"
    assert json.loads(route.calls.last.request.content)["data"] == {
        "account_number": "001234567890",
        "ifsc": "HDFC0001234",
        "name": "Pune",
    }
    world = World(monkeypatch, {**drop, "inputs": {**drop["inputs"], "ifsc": "HDFC1234"}})
    assert world.run() == "refused"  # no on_error: the typo waits under Needs attention
    assert "'HDFC1234' isn't a valid IFSC" in world.calls[0][1]

    pan = {"connector": "pan_verify", "connection": "erp", "inputs": {"pan": "AAPFU0939F"}}
    world = World(monkeypatch, pan)
    assert world.run() == "ran"
    assert json.loads(route.calls.last.request.content)["check"] == "pan"


def test_a_rehearsal_checks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    answering(monkeypatch, "done")
    world = World(monkeypatch, GSTIN, stage="rehearsal")
    assert world.run() == "stood_in"


def test_money_and_numbers_read_in_the_client_s_locale() -> None:
    """India's grouping and rupees are the default only (`org.locale`)."""
    uae = Locale(currency="AED", number_format="en-AE", country="AE")
    assert connectors.grouped(1234567.5, uae) == "1,234,567.5"
    money = {"type": "currency", "label": "Rent"}
    assert connectors.shown(money, 150000, {}, uae) == "AED 150,000"
    assert connectors.shown(money, 150000, {}) == "₹1,50,000"


@respx.mock
def test_an_answer_for_a_case_being_changed_is_another_try_not_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 477: nothing is saved past the change under way. The ERP knows the call by its id."""
    world = World(monkeypatch, POST)
    route = erp(json={"vendor": {"code": 90210}})
    world.busy = True
    assert world.run() == "retry" and world.saved == []
    assert world.calls == [("failure", str(reassign.Busy()), 2, 60_000)]
    world.busy = False
    assert world.run() == "ran" and len(world.saved) == 1
    assert {c.request.headers["x-zm-delivery"] for c in route.calls} == {"t1"}


@respx.mock
def test_an_answer_for_a_case_that_is_away_is_left_for_another_try(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing is reported, so no try is used up: the engine has the task paused, or it is gone."""
    world = World(monkeypatch, {**POST, "on_error": {"to": "fix_it"}})

    async def away(*_: Any) -> Any:
        raise connections.Away("The case moved")

    monkeypatch.setattr(connections, "save_run", away)
    erp(json={"vendor": {"code": 90210}})
    assert world.run() == "away"
    assert world.calls == []


@respx.mock
def test_a_code_another_case_holds_goes_to_on_error_else_it_is_an_incident(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#481: the ERP answered with a vendor code another case has."""
    from zm_api.uniques import UniqueRefused

    said = "Vendor code is already used by MX-0001"

    def world(integration: dict[str, Any]) -> World:
        w = World(monkeypatch, integration)
        save = connections.save_run

        async def refusing(*args: Any) -> Any:
            if args[-1].outcome == connections.DONE:
                raise UniqueRefused(said)
            return await save(*args)

        monkeypatch.setattr(connections, "save_run", refusing)
        return w

    erp(json={"vendor": {"code": 90210}})
    back = world({**POST, "on_error": {"to": "fix_it"}})
    assert back.run() == "sent_back"
    assert back.calls == [("error", "ZM_http_post_FAILED", said)]
    assert [(r.values, r.comment) for r in back.saved] == [({}, said)]
    stuck = world(POST)
    assert stuck.run() == "refused"
    assert stuck.saved == [] and stuck.calls[0][:3] == ("failure", said, 0)

"""Connector steps (#245): what the external tasks on the topics `zm.<connector>` do.

Each reads its inputs from the case and returns the values it fills; `external_tasks` saves them and
moves the case on (`handle_connector`). How it fails decides what happens next:

- `Busy`, or anything unexpected: tried again after 1 and 10 minutes, then an incident (ADR-004);
- `DataRefused` (the other side read the data and said no): the step's `on_error`; without one, an
  incident;
- `Refused` (set up wrong, or an answer that can't be used): an incident at once.

`http_post` sends only to a URL a platform owner set in the console (`app.connections`): that list
is the client's allow-list, since nothing in a workflow or a form can name a host. The name is
resolved here, a private, loopback or link-local address is refused before any request, and the
request goes to the address that was checked (so a second lookup can't answer differently), with
the certificate still checked against the name. No redirect is followed.
"""

import asyncio
import hashlib
import hmac
import io
import ipaddress
import json
import random
import re
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID
from xml.sax.saxutils import escape

import httpx
from sqlalchemy import text

from zm_api import connections, files, hooks, preview_mock, releases, tasks
from zm_api.context import ClientContext
from zm_schema.connectors import PLACEHOLDER, input_fields
from zm_schema.locale import format_money, format_number, locale_of
from zm_schema.models import DEFAULT_LOCALE, Locale
from zm_worker import invites

TIMEOUT_S = 25
"""A whole request, the name's lookup included."""
MAX_ANSWER = 1_000_000
DATA_REFUSED = {400, 409, 422}
"""The answers that say the data is wrong. 401, 403 or 404 say the connection is."""
TRY_AGAIN = {408, 425, 429}


class Refused(Exception):
    """The step can't run as written: an incident with this reason, no retries."""


class Busy(Exception):
    """The other side can't answer now: try again. Its text is shown to client admins."""


class DataRefused(Exception):
    """The other side refused the data: `on_error` takes the case to a person."""


# --- inputs -----------------------------------------------------------------------------------


def grouped(n: int | float, locale: Locale = DEFAULT_LOCALE) -> str:
    """`1234567.5` -> `12,34,567.5` (en-IN) or `1,234,567.5`: two decimals at most, as @zm/forms."""
    return format_number(n, locale)


def day(iso: Any) -> str:
    """`2027-04-01` -> `1 Apr 2027`."""
    try:
        d = date.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    return f"{d.day} {d:%b} {d.year}"


def shown(
    field: Mapping[str, Any],
    value: Any,
    names: Mapping[str, str],
    locale: Locale = DEFAULT_LOCALE,
) -> str:
    """A stored value as a letter or an e-mail says it (@zm/forms `format.ts`), money and
    numbers in the client's locale (`org.locale`)."""
    kind = field.get("type")
    if isinstance(value, list) and kind != "line_items":
        return ", ".join(shown(field, v, names, locale) for v in value)
    if kind == "user":
        return names.get(str(value), str(value))
    if kind in ("select", "multi_select"):
        options = {o["id"]: o["label"] for o in field.get("options") or []}
        return str(options.get(value, value))
    if kind == "date":
        return day(value)
    if kind == "date_range" and isinstance(value, dict):
        return f"{day(value.get('from'))} to {day(value.get('to'))}"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int | float):
        if kind == "currency":
            return format_money(value, locale)
        after = {"percent": " %", "rating": "/5"}.get(str(kind), "")
        return grouped(value, locale) + after
    if isinstance(value, dict) and kind == "lookup" and (value.get("label") or value.get("id")):
        return str(value.get("label") or value["id"])
    if isinstance(value, dict) and kind == "address":
        region = " ".join(str(value[k]) for k in ("state", "pin") if value.get(k))
        parts = [*(value.get(k) for k in ("line1", "line2", "city")), region]
        line = str(value.get("text") or ", ".join(str(p) for p in parts if p))
        pin = str(value.get("pin") or "")
        if line:
            return line if pin in line else f"{line} {pin}"
    if isinstance(value, dict | list):
        raise Refused(f"'{field.get('label')}' can't be written as text")
    return str(value)


@dataclass(frozen=True)
class Step:
    """One run: the case, the step's `integration` and the case's values."""

    ctx: ClientContext
    case: tasks.Case
    workflow: Mapping[str, Any]
    id: str
    integration: Mapping[str, Any]
    task_id: str
    values: Mapping[str, Any]
    names: Mapping[str, str]
    system: UUID

    def text(self, field: str) -> str:
        d = self.workflow.get("fields", {}).get(field, {})
        value = self.values.get(field)
        if value is None or value == "" or value == []:
            raise Refused(f"'{d.get('label', field)}' has no value yet")
        return shown(d, value, self.names, locale_of(self.workflow))

    def written(self, given: Any) -> str:
        """An input as text: a field's value, or a text with its `{{field}}`s filled."""
        if isinstance(given, dict):
            return self.text(given["field"])
        return PLACEHOLDER.sub(lambda m: self.text(m[1]), str(given))

    def sent(self, given: Any) -> Any:
        """An input as JSON: a field's stored value (null when empty; a person by name)."""
        if not isinstance(given, dict):
            return self.written(given) if isinstance(given, str) else given
        field = given["field"]
        if self.workflow.get("fields", {}).get(field, {}).get("type") == "user":
            return self.text(field) if self.values.get(field) else None
        return self.values.get(field)


# --- http_post --------------------------------------------------------------------------------


async def address_of(host: str, port: int) -> str:
    """The public IPv4 address the host's name leads to; `Refused` when any of them isn't public.
    ponytail: IPv4 only, as the worker's own network is; add IPv6 when an endpoint has nothing
    else."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise Busy(f"{host} can't be found") from e
    addresses = [str(info[4][0]) for info in found]
    for a in addresses:
        ip = ipaddress.ip_address(a)
        if not ip.is_global or ip.is_multicast:
            raise Refused(f"{host} isn't a public address: nothing was sent")
    return addresses[0]


def signed(connection: Mapping[str, Any], delivery: str, body: bytes) -> dict[str, str]:
    """The headers that prove it is us, in the form `zm_api.hooks.authentic` checks."""
    secret = str(connection["secret"])
    if connection["kind"] == "bearer":
        return {"authorization": f"Bearer {secret}", hooks.DELIVERY: delivery}
    stamp = str(int(time.time()))
    content = hooks.signed_content(stamp, delivery, body)
    return {
        hooks.TIMESTAMP: stamp,
        hooks.DELIVERY: delivery,
        hooks.SIGNATURE: "sha256=" + hmac.new(secret.encode(), content, hashlib.sha256).hexdigest(),
    }


async def post(connection: Mapping[str, Any], payload: Any, delivery: str) -> tuple[int, bytes]:
    """The status and body of the endpoint's answer, read up to `MAX_ANSWER`."""
    url = httpx.URL(connection["url"])
    if problem := connections.url_problem(str(url)):
        raise Refused(problem)
    body = json.dumps(payload, ensure_ascii=False).encode()
    try:
        async with asyncio.timeout(TIMEOUT_S):
            address = await address_of(url.host, url.port or 443)
            headers = {
                "host": url.netloc.decode(),
                "content-type": "application/json",
                **signed(connection, delivery, body),
            }
            async with (
                httpx.AsyncClient(trust_env=False, timeout=TIMEOUT_S) as http,
                http.stream(
                    "POST",
                    url.copy_with(host=address),
                    content=body,
                    headers=headers,
                    follow_redirects=False,
                    extensions={"sni_hostname": url.host},
                ) as answer,
            ):
                read = bytearray()
                async for chunk in answer.aiter_bytes():
                    read += chunk
                    if len(read) > MAX_ANSWER:
                        raise Refused(f"{url.host} answered with more than 1 MB")
                return answer.status_code, bytes(read)
    except (httpx.HTTPError, TimeoutError) as e:
        raise Busy(f"{url.host} didn't answer ({type(e).__name__})") from e


def why(answer: Any) -> str:
    """The reason in a refusal's JSON, when it says one in words."""
    if isinstance(answer, dict):
        for key in ("message", "detail", "error", "reason"):
            if isinstance(answer.get(key), str):
                return f": {answer[key][:300]}"
    return ""


def judge(host: str, status: int, answer: Any) -> None:
    """Raise unless the answer is a success."""
    if 200 <= status < 300:
        return
    said = f"{host} answered {status}{why(answer)}"
    if status in TRY_AGAIN or status >= 500:
        raise Busy(said)
    if status in DATA_REFUSED:
        raise DataRefused(said)
    if 300 <= status < 400:
        raise Refused(f"{said}: redirects aren't followed, set the final URL")
    raise Refused(f"{said}: check the connection's URL and secret")


async def http_post(step: Step) -> dict[str, Any]:
    key = str(step.integration["connection"])
    async with step.ctx.db.connect() as conn:
        connection = await connections.load(conn, key)
    if connection is None:
        raise Refused(f"The connection '{key}' isn't set up: a platform owner sets it")
    payload = {
        "case_code": step.case.code,
        "step": step.id,
        "data": {k: step.sent(v) for k, v in step.integration["inputs"].items()},
    }
    status, body = await post(connection, payload, step.task_id)
    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    host = httpx.URL(connection["url"]).host
    judge(host, status, answer)
    out = {}
    defs = step.workflow.get("fields", {})
    for path, field in step.integration.get("outputs", {}).items():
        value = hooks.path_value(answer, path)
        if value is hooks._MISSING or value is None:
            raise Refused(f"{host} answered without '{path}'")
        if defs.get(field, {}).get("type") in ("text", "textarea") and type(value) in (int, float):
            value = str(value)  # a code that happens to be a number
        out[field] = value
    return out


# --- gstin_verify, pan_verify, penny_drop -----------------------------------------------------

BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
FORMATS = {
    "gstin": (re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]"), "GSTIN"),
    "pan": (re.compile(r"[A-Z]{5}\d{4}[A-Z]"), "PAN"),
    "ifsc": (re.compile(r"[A-Z]{4}0[A-Z0-9]{6}"), "IFSC"),
    "account_number": (re.compile(r"\d{9,18}"), "account number"),
}
CHECKS = {"gstin_verify": "gstin", "pan_verify": "pan", "penny_drop": "bank_account"}


def gstin_check_digit(gstin: str) -> str:
    """The 15th character of a GSTIN: a base-36 Luhn-style sum of the first 14."""
    total = 0
    for i, c in enumerate(gstin[:14]):
        v = BASE36.index(c) * (2 if i % 2 else 1)
        total += v // 36 + v % 36
    return BASE36[-total % 36]


def well_formed(key: str, value: str) -> str:
    """The value as the provider gets it (upper case, no spaces); `DataRefused` when it can't be
    one, so a typo goes back to a person without a paid check."""
    clean = "".join(value.split()).upper()
    pattern, what = FORMATS[key]
    if not pattern.fullmatch(clean) or (key == "gstin" and clean[14] != gstin_check_digit(clean)):
        raise DataRefused(f"'{value[:40]}' isn't a valid {what}")
    return clean


async def verify(step: Step) -> dict[str, Any]:
    """Every verification behind one interface: the connection gets `{case_code, step, check,
    data}` and answers `{"valid": true}` or `{"valid": false, "reason": ...}`."""
    connector = str(step.integration["connector"])
    data = {
        k: (well_formed(k, step.written(v)) if k in FORMATS else step.written(v).strip())
        for k, v in step.integration["inputs"].items()
    }
    key = str(step.integration["connection"])
    async with step.ctx.db.connect() as conn:
        connection = await connections.load(conn, key)
    if connection is None:
        raise Refused(f"The connection '{key}' isn't set up: a platform owner sets it")
    payload = {"case_code": step.case.code, "step": step.id, "check": CHECKS[connector]}
    status, body = await post(connection, {**payload, "data": data}, step.task_id)
    try:
        answer = json.loads(body)
    except ValueError:
        answer = None
    host = httpx.URL(connection["url"]).host
    judge(host, status, answer)
    valid = answer.get("valid") if isinstance(answer, dict) else None
    if valid is True:
        return {}
    if valid is False:
        raise DataRefused(f"{host} says it isn't valid{why(answer)}")
    raise Refused(f"{host} answered without 'valid': true or false")


# --- email ------------------------------------------------------------------------------------


async def _mail(step: Step) -> tuple[str, str, str]:
    """The e-mail's address, subject and body, filled from the case."""
    given = step.integration["inputs"]
    to = step.written(given["to"]).strip()
    ref = given["to"].get("field") if isinstance(given["to"], dict) else None
    if ref and step.workflow.get("fields", {}).get(ref, {}).get("type") == "user":
        async with step.ctx.db.connect() as conn:
            to = (
                await conn.execute(
                    text("select email from app.users where id = :u"), {"u": step.values[ref]}
                )
            ).scalar_one_or_none() or ""
    subject = " ".join(step.written(given["subject"]).split())
    body = step.written(given["body"])
    name, _, domain = to.partition("@")
    if not name or "." not in domain or any(c in to for c in " ,;<>\r\n"):
        raise DataRefused(f"'{to[:100]}' isn't an e-mail address")
    return to, subject, body


async def email(step: Step) -> dict[str, Any]:
    to, subject, body = await _mail(step)
    mail = invites.client()
    if mail is None:
        raise Refused("E-mail isn't set up on the platform")
    async with mail:
        try:
            await invites.email(mail, to, subject, body, f"zm-step:{step.task_id}")
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status in TRY_AGAIN or status >= 500:
                raise Busy(f"The mail service answered {status}") from e
            if status in DATA_REFUSED:
                raise DataRefused(f"The mail service refused the e-mail to {to}") from e
            raise Refused(f"The mail service answered {status}") from e
        except httpx.HTTPError as e:
            raise Busy(f"The mail service didn't answer ({type(e).__name__})") from e
    return {}


# --- pdf_letter -------------------------------------------------------------------------------

FONT = Path(__file__).parent / "fonts" / "NotoSans-Regular.ttf"


def pdf(title: str, body: str) -> bytes:
    """An A4 letter: the title, then a paragraph for each block of text."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    face = TTFont("NotoSans", str(FONT))
    unknown = sorted({c for c in title + body if c not in "\r\n" and ord(c) not in _glyphs(face)})
    if unknown:  # a letter with blank boxes in it must not go out
        raise Refused("The letter's font has no " + " ".join(f"'{c}'" for c in unknown[:10]))
    pdfmetrics.registerFont(face)
    text_style = ParagraphStyle("body", fontName="NotoSans", fontSize=10.5, leading=16)
    title_style = ParagraphStyle("title", parent=text_style, fontSize=16, leading=22)
    flow: list[Any] = [Paragraph(escape(title), title_style), Spacer(1, 8 * mm)]
    for block in body.replace("\r\n", "\n").split("\n\n"):
        if block.strip():  # escaped: reportlab reads its text as markup
            lines = escape(block.strip("\n")).replace("\n", "<br/>")
            flow += [Paragraph(lines, text_style), Spacer(1, 4 * mm)]
    out = io.BytesIO()
    margin = 25 * mm
    SimpleDocTemplate(
        out,
        pagesize=A4,
        title=title,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
    ).build(flow)
    return out.getvalue()


def _glyphs(face: Any) -> Mapping[int, int]:
    return face.face.charToGlyph


async def pdf_letter(step: Step) -> dict[str, Any]:
    given, field = step.integration["inputs"], step.integration["outputs"]["file"]
    title = " ".join(step.written(given["title"]).split())
    data = await asyncio.to_thread(pdf, title, step.written(given["body"]))
    name = f"{title[:90]}.pdf"
    key = f"cases/{step.case.code}/{step.id}/{field}/{uuid.uuid4()}-{files.safe_name(name)}"
    sha = hashlib.sha256(data).hexdigest()
    await step.ctx.storage.put(key, data)
    async with step.ctx.db.begin() as conn:  # no version yet: the saved run gives it one
        await conn.execute(
            text(
                "insert into app.files (case_id, flow_key, task_def_key, field, key, name,"
                " size_bytes, sha256, content_type, status, confirmed_at, uploaded_by) values"
                " (:c, :f, :t, :field, :k, :n, :s, :sha, 'application/pdf', 'confirmed', now(),"
                " :u)"
            ),
            {
                "c": step.case.id,
                "f": step.case.flow,
                "t": step.id,
                "field": field,
                "k": key,
                "n": name,
                "s": len(data),
                "sha": sha,
                "u": step.system,
            },
        )
    return {field: {"key": key, "sha256": sha, "name": name}}


CONNECTORS: dict[str, Callable[[Step], Awaitable[dict[str, Any]]]] = {
    "http_post": http_post,
    "email": email,
    "pdf_letter": pdf_letter,
    "gstin_verify": verify,
    "pan_verify": verify,
    "penny_drop": verify,
}


# --- a rehearsal (#364) ------------------------------------------------------------------------

STANDS_IN = {"http_post", "email", "gstin_verify", "pan_verify", "penny_drop"}
"""The connectors that reach another system; `pdf_letter` only makes a file, so it runs as usual."""


async def stand_in(step: Step) -> tuple[dict[str, Any], str]:
    """While the client isn't live, answer in the other system's place, as a platform owner set
    for the step (`app.rehearsal_answers`): sample outputs and what would have gone out (`done`),
    a refusal (`refused`: `on_error`, else an incident) or an incident at once (`stop`)."""
    async with step.ctx.db.connect() as conn:
        answer = await connections.rehearsal_answer(conn, step.case.flow, step.id)
        member = await connections.rehearsal_member(conn) or step.system
    said = connections.STAND_IN
    if answer == "stop":
        raise Refused(said + "set to stop at this step: do it by hand")
    if answer == "refused":
        raise DataRefused(said + "set to be refused by the other system")
    if step.integration["connector"] == "email":
        to, subject, _ = await _mail(step)
        said += f"would have sent to {to}: {subject}"
    else:
        said += f"nothing sent to '{step.integration.get('connection')}', sample answer"
    rng = random.Random(step.task_id)  # the same sample on every try
    made = preview_mock.Context(preview_mock.place(rng), datetime.now(UTC))
    defs = step.workflow.get("fields", {})
    out: dict[str, Any] = {}
    for field in step.integration.get("outputs", {}).values():
        f = defs.get(field)
        if f is not None and f["type"] == "user":  # a rule may read it: a rehearsal person
            out[field] = [str(member)] if f.get("multiple") else str(member)
        # shortcut: a table or checklist output stays empty; give it a sample once a rule reads one
        elif f is not None and (value := preview_mock.value(f, made, rng)) is not None:
            out[field] = value
    return out, said


# --- a step -----------------------------------------------------------------------------------


async def load(ctx: ClientContext, task: Mapping[str, Any]) -> tuple[Step, connections.Run | None]:
    """The step the task belongs to, and what an earlier try of it already saved. The step is read
    from the release the task's own process definition belongs to, not the case's
    `release_version`: after a move that column lags the engine, and an `on_error` the running
    definition has no boundary for would end the branch silently (#364). A definition that isn't
    a known release is an incident."""
    code, step_id = str(task.get("businessKey") or ""), str(task["activityId"])
    workflow = (await releases.release_for_task(ctx, str(task["processDefinitionId"]))).workflow
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise Refused("The case this step belongs to was not found")
        it = connections.integration_of(workflow, case.flow, step_id)
        if it is None:
            raise Refused(f"The step '{step_id}' is not in the case's release")
        run = await connections.run_of(conn, task["id"])
        wanted = sorted({f for v in it["inputs"].values() for f in input_fields(v)})
        values = await tasks.latest_values(conn, case.id, wanted)
        defs = workflow.get("fields", {})
        names = await tasks.names_of(conn, tasks.person_ids(defs, values))
        system = await hooks._system_user(conn)
    return Step(ctx, case, workflow, step_id, it, task["id"], values, names, system), run

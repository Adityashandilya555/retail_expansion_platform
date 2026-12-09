"""Events from outside (issue 244): another system tells a client's case that something happened.

`POST /hooks/{client}/{event}` takes a JSON delivery for one of the active release's `events`.
It is authenticated by the event's own secret, which a platform owner sets in the console
(`app.event_secrets`, sealed with `zm_api.secrets`): an HMAC-SHA256 of the raw body in
`X-Zm-Signature` (`sha256=<hex>`), or, for a sender that can't sign, `Authorization: Bearer
<secret>`. No secret, or no such client or event: 404. A bad signature: 401, nothing stored.

A delivery is stored once in `app.events_inbox` by its delivery id (`X-Zm-Delivery`, else the
body's SHA-256): the same one again is ignored (200 `duplicate`). Its values (`sets`) are checked
against their fields' types first (422, nothing stored). Then, for the case its `case_code_from`
names, they are saved as a submission of the client's system user (issue 246) with the source
`event:<key>` and the delivery id, and the message `zm_<key>` is correlated by the case code (the
business key of the case's every instance) to whatever waits for it, with only the routing values
(D5). Nothing waiting (the case is past the wait or not yet at it, on hold, or there is no such
case): the submission goes again, and the delivery is kept as `unmatched` for the console.
Either way the sender gets 202, never an engine error.

"Mark received" (`POST /app/cases/{code}/events/{key}`) is the same by hand: someone of the
department of a stage that waits for the event saves the values they enter as their submission and
correlates the same message; 409 when nothing waits.
"""

import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, JsonValue, StringConstraints
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import releases, secrets, tasks
from zm_api.auth import RateLimit
from zm_api.context import ClientContext, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    ServiceUnavailable,
    TooManyRequests,
    Unauthorized,
    UnprocessableContent,
)
from zm_compiler import event_message
from zm_compiler.forms import field_schema
from zm_schema.blocks import steps_in
from zm_schema.forms import submission_errors
from zm_schema.models import FieldDef

MAX_BYTES = 64 * 1024
SIGNATURE = "x-zm-signature"
DELIVERY = "x-zm-delivery"
RATE = (120, 60.0)
"""Deliveries a client takes a minute from one address, all events together."""
NOTHING_WAITS = "Nothing of the case waits for this event now"

_MISSING = object()


# --- pure ----------------------------------------------------------------------------------------


def path_value(payload: Any, path: str) -> Any:
    """The value at a dot path (`data.signed_on`, a number picks a list item); `_MISSING` if
    there is none."""
    here = payload
    for part in path.split("."):
        if isinstance(here, dict) and part in here:
            here = here[part]
        elif isinstance(here, list) and part.isdigit() and int(part) < len(here):
            here = here[int(part)]
        else:
            return _MISSING
    return here


def event_def(workflow: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    return next((e for e in workflow.get("events", []) if e["key"] == key), None)


def check_values(
    workflow: Mapping[str, Any], event: Mapping[str, Any], values: Mapping[str, Any]
) -> dict[str, Any]:
    """Only the event's fields, each as its field's type allows (422 otherwise)."""
    defs = workflow.get("fields", {})
    keys = [s["field"] for s in event.get("sets", [])]
    extra = sorted(set(values) - set(keys))
    props = {k: field_schema(k, FieldDef.model_validate(defs[k])) for k in keys if k in defs}
    schema = {"type": "object", "properties": {k: v for k, v in props.items() if v is not None}}
    errors = [FieldError(path=f"/{k}", message="Not a field of this event") for k in extra]
    errors += [FieldError(**e) for e in submission_errors(schema, dict(values))]
    if errors:
        raise FormInvalid(sorted(errors, key=lambda e: e.path))
    return {k: values[k] for k in keys if k in values}


def mapped(event: Mapping[str, Any], payload: Any) -> dict[str, Any]:
    """The values the event's `sets` find in the payload; a path that isn't there sets nothing."""
    out: dict[str, Any] = {}
    for s in event.get("sets", []):
        found = path_value(payload, s["from"])
        if found is not _MISSING:
            out[s["field"]] = found
    return out


def authentic(sealed: Mapping[str, Any], body: bytes, headers: Mapping[str, str]) -> bool:
    """The event's secret signed the body (hmac), or is the bearer token (bearer)."""
    secret = str(sealed.get("secret", ""))
    if not secret:
        return False
    if sealed.get("kind") == "bearer":
        scheme, _, token = headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.encode(), secret.encode())
    given = headers.get(SIGNATURE, "").removeprefix("sha256=")
    want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given.encode(), want.encode())


def wait_departments(workflow: Mapping[str, Any], flow_key: str, event_key: str) -> set[str]:
    """The departments of the flow's stages that wait for the event."""
    flow = tasks._flow(workflow, flow_key) or {"stages": []}
    return {
        s["department"]
        for s in flow["stages"]
        if any((i.get("wait") or {}).get("event") == event_key for i in steps_in(s["tasks"]))
    }


# --- the database --------------------------------------------------------------------------------


async def _sealed(conn: AsyncConnection, key: str) -> dict[str, Any] | None:
    box = (
        await conn.execute(
            text("select sealed from app.event_secrets where event_key = :k"), {"k": key}
        )
    ).scalar_one_or_none()
    return None if box is None else secrets.unseal(bytes(box))


async def _system_user(conn: AsyncConnection) -> UUID:
    found = (
        await conn.execute(text("select id from app.users where is_system"))
    ).scalar_one_or_none()
    if found is None:
        raise ServiceUnavailable("This workspace has no system user yet")
    return found


async def _routing(conn: AsyncConnection, case: tasks.Case, values: Mapping[str, Any]) -> dict:
    """The values that are routing variables of the case's release (D5): only those reach it."""
    row = (
        await conn.execute(
            text("select workflow, routing_vars from app.releases where version = :v"),
            {"v": case.release_version},
        )
    ).one()
    names = {n for found in row.routing_vars.values() for n in found}
    return tasks.routing_values(names, values, encode=tasks.encodes_lists(row.workflow))


async def deliver(
    ctx: ClientContext,
    case: tasks.Case,
    event_key: str,
    values: Mapping[str, Any],
    by: UUID,
    source: str,
) -> UUID | None:
    """Save `values` as `by`'s submission for the event, then correlate its message to the case.
    The submission id, or None when nothing waited (the submission is gone again)."""
    submission = uuid4()
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.submissions (id, case_id, task_def_key, operaton_task_id,"
                " form_key, release_version, values, status, submitted_by, idempotency_key)"
                " values (:id, :c, :tdk, :src, :tdk, :rv, :vals, 'committed', :by, :src)"
            ).bindparams(bindparam("vals", type_=JSONB)),
            {
                "id": submission,
                "c": case.id,
                "tdk": f"event:{event_key}",
                "src": source,
                "rv": case.release_version,
                "vals": dict(values),
                "by": by,
            },
        )
        await tasks._insert_values(conn, case.id, values, case.release_version, submission)
        engine = await _routing(conn, case, values)
    try:
        took = await ctx.operaton.correlate_all(event_message(event_key), case.code, engine)
    except ApiError:
        took = 0  # e.g. a held case's suspended instances refuse it
    if took:
        return submission
    async with ctx.db.begin() as conn:  # its values go with it
        await conn.execute(text("delete from app.submissions where id = :s"), {"s": submission})
    return None


# --- the webhook ---------------------------------------------------------------------------------


class HookOut(BaseModel):
    status: Literal["matched", "unmatched", "duplicate"]
    """`unmatched`: kept for review; nothing of the case waited for it (or there is no case)."""


hook_routes = APIRouter(prefix="/hooks", tags=["hooks"])


@hook_routes.post(
    "/{client}/{event}",
    status_code=202,
    responses={200: {"model": HookOut, "description": "The same delivery again: ignored"}},
)
async def receive(client: str, event: str, request: Request, response: Response) -> HookOut:
    """A delivery of an event from another system (issue 244). Authenticated by the event's
    secret: `X-Zm-Signature: sha256=<HMAC-SHA256 of the body, hex>`, or `Authorization: Bearer
    <secret>`. `X-Zm-Delivery` names the delivery (else the body's SHA-256): sent again, it is
    ignored."""
    limit: RateLimit = request.app.state.hook_limit
    if not limit.allow(f"{client} {request.client.host if request.client else '-'}"):
        raise TooManyRequests(retry_after=60)
    length = request.headers.get("content-length", "0")
    if not length.isdigit() or int(length) > MAX_BYTES:
        raise UnprocessableContent("The delivery is too large")
    body = await request.body()
    if len(body) > MAX_BYTES:
        raise UnprocessableContent("The delivery is too large")
    ctx = await request.app.state.resolver.resolve(client)
    if ctx is None:
        raise NotFound("No such event")
    async with ctx.db.connect() as conn:
        sealed = await _sealed(conn, event)
        release = await releases.active_release(conn) if sealed is not None else None
    ev = event_def(release.workflow, event) if release is not None else None
    if sealed is None or ev is None:
        raise NotFound("No such event")
    if not authentic(sealed, body, request.headers):
        raise Unauthorized("The signature doesn't match")
    try:
        payload = json.loads(body)
    except ValueError:
        raise UnprocessableContent("The delivery is not JSON") from None
    values = check_values(release.workflow, ev, mapped(ev, payload))
    code = path_value(payload, ev["case_code_from"])
    code = code if isinstance(code, str) else None
    delivery = (request.headers.get(DELIVERY) or "").strip()[:200]
    delivery = delivery or hashlib.sha256(body).hexdigest()
    async with ctx.db.begin() as conn:
        row = (
            await conn.execute(
                text(
                    "insert into app.events_inbox (event_key, delivery_id, case_code, payload)"
                    " values (:k, :d, :c, :p) on conflict (event_key, delivery_id) do nothing"
                    " returning id"
                ).bindparams(bindparam("p", type_=JSONB)),
                {"k": event, "d": delivery, "c": code, "p": payload},
            )
        ).scalar_one_or_none()
        case = (await tasks._cases_by_code(conn, [code])).get(code) if code else None
        system = await _system_user(conn) if case is not None else None
    if row is None:
        response.status_code = 200
        return HookOut(status="duplicate")
    took = None
    if case is not None and system is not None:
        took = await deliver(ctx, case, event, values, system, f"event:{event}:{delivery}")
    reason = None if took else NOTHING_WAITS if case else "No case has that code"
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.events_inbox set status = :s, reason = :r, case_id = :c,"
                " submission_id = :sub where id = :id"
            ),
            {
                "s": "matched" if took else "unmatched",
                "r": reason,
                "c": case.id if case else None,
                "sub": took,
                "id": row,
            },
        )
    return HookOut(status="matched" if took else "unmatched")


# --- "Mark received" -----------------------------------------------------------------------------


class ReceivedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: dict[str, JsonValue] = {}
    """The event's fields (its `sets`), as their types allow."""


class ReceivedOut(BaseModel):
    code: str
    event: str


async def mark_received(
    ctx: ClientContext, user_id: UUID, code: str, event_key: str, body: ReceivedIn
) -> ReceivedOut:
    """404 outside the user's scope or for an event the case's flow doesn't wait for; 403 unless
    the user is in the department of a stage that waits for it (or a client admin); 409 when
    nothing waits for it now."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
        workflow = (
            await conn.execute(
                text("select workflow from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).scalar_one()
        admin = (
            await conn.execute(
                text("select is_client_admin from app.users where id = :u"), {"u": user_id}
            )
        ).scalar_one_or_none()
    from zm_api import cases  # cases reads `receivable` from here

    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    ev = event_def(workflow, event_key)
    departments = wait_departments(workflow, case.flow, event_key)
    if ev is None or not departments:
        raise NotFound("The case doesn't wait for that event")
    if not admin and not departments & set(me.levels):
        raise Forbidden("You can't mark this event received")
    values = check_values(workflow, ev, body.values)
    if not await deliver(ctx, case, event_key, values, user_id, f"event:{event_key}:{uuid4()}"):
        raise Conflict(NOTHING_WAITS)
    return ReceivedOut(code=code, event=event_key)


def receivable(
    workflow: Mapping[str, Any], flow_key: str, levels: Mapping[str, int], admin: bool
) -> list[dict[str, Any]]:
    """The events the user may mark received on a case of the flow, with their fields."""
    defs = workflow.get("fields", {})
    out = []
    for ev in workflow.get("events", []):
        departments = wait_departments(workflow, flow_key, ev["key"])
        if departments and (admin or departments & set(levels)):
            fields = [
                {
                    "key": s["field"],
                    "label": defs.get(s["field"], {}).get("label", s["field"]),
                    "type": defs.get(s["field"], {}).get("type", "text"),
                    "options": [o["value"] for o in defs.get(s["field"], {}).get("options") or []],
                }
                for s in ev.get("sets", [])
            ]
            out.append({"key": ev["key"], "label": ev["label"], "fields": fields})
    return out


# --- the owner console ---------------------------------------------------------------------------


class WebhookOut(BaseModel):
    key: str
    label: str
    path: str
    """The webhook's path on the API, e.g. `/hooks/acme/vendor_signed`."""
    secret_kind: Literal["hmac", "bearer"] | None
    """How deliveries authenticate; null: no secret yet, so every delivery is refused."""
    secret_set_at: datetime | None


class SecretIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["hmac", "bearer"]
    secret: Annotated[str, StringConstraints(min_length=16, max_length=256)]
    """Never returned: the API keeps it sealed."""


class DeliveryOut(BaseModel):
    id: int
    event: str
    delivery_id: str
    case_code: str | None
    status: Literal["received", "matched", "unmatched"]
    reason: str | None
    received_at: datetime
    payload: JsonValue


owner_routes = owner_router()
EVENTS = "/clients/{client_id}/events"


@owner_routes.get(EVENTS)
async def list_events(client_id: UUID, ctx: OwnedClient) -> list[WebhookOut]:
    """The active release's events, each with its webhook path and whether its secret is set."""
    async with ctx.db.connect() as conn:
        release = await tasks._active(conn)
        rows = await conn.execute(
            text("select event_key, sealed, updated_at from app.event_secrets")
        )
        found = {r.event_key: r for r in rows}
    out = []
    for ev in release.workflow.get("events", []):
        row = found.get(ev["key"])
        out.append(
            WebhookOut(
                key=ev["key"],
                label=ev["label"],
                path=f"/hooks/{ctx.client.slug}/{ev['key']}",
                secret_kind=secrets.unseal(bytes(row.sealed))["kind"] if row else None,
                secret_set_at=row.updated_at if row else None,
            )
        )
    return out


@owner_routes.put(EVENTS + "/{key}/secret", status_code=204)
async def put_secret(client_id: UUID, key: str, body: SecretIn, ctx: OwnedClient) -> None:
    """Set (or replace) the event's secret; the sender must use the new one from now on."""
    async with ctx.db.begin() as conn:
        release = await tasks._active(conn)
        if event_def(release.workflow, key) is None:
            raise NotFound("No such event in the live release")
        await conn.execute(
            text(
                "insert into app.event_secrets (event_key, sealed) values (:k, :s)"
                " on conflict (event_key) do update set sealed = excluded.sealed,"
                " updated_at = now()"
            ),
            {"k": key, "s": secrets.seal({"kind": body.kind, "secret": body.secret})},
        )


@owner_routes.get(EVENTS + "/deliveries")
async def list_deliveries(
    client_id: UUID,
    ctx: OwnedClient,
    status: Literal["unmatched", "all"] = "unmatched",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[DeliveryOut]:
    """The newest deliveries, newest first: unmatched ones (to review), or all of them."""
    where = "" if status == "all" else "where status <> 'matched'"
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select id, event_key as event, delivery_id, case_code, status, reason,"
                f" received_at, payload from app.events_inbox {where}"
                " order by received_at desc, id desc limit :n"
            ),
            {"n": limit},
        )
        return [DeliveryOut(**r) for r in rows.mappings()]

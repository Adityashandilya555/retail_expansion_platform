"""`/app/mcp`: a client admin's own Claude, for asking us for workflow changes.

The same transport as the owner's `/mcp` (`zm_api.mcp_endpoint`) with far fewer tools. The token
(`zm_api.client_tokens`) says which client and which admin, so no tool takes a client: there is no
way to name another one. The assistant reads the live workflow, edits the admin's working copy
(`zm_api.flow_requests.TOOLS`), and sends it as a change request. It can't publish, touch the
owner's draft, or see cases, files, answers, people or anything else of the app.
"""

import logging
from dataclasses import dataclass
from typing import Any

import mcp_types as types
from mcp.server.lowlevel import Server
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import text
from starlette.requests import Request

from zm_api import client_tokens, flow_requests, mcp_prompts, people
from zm_api.agent import tools
from zm_api.change_requests import _COLUMNS, ChangeRequestOut
from zm_api.context import ClientContext
from zm_api.errors import ApiError
from zm_api.flow_requests import FlowCopy, SendIn
from zm_api.mcp_endpoint import Endpoint, _refused, _request, _result
from zm_api.registry import get_client

_ON_PROMPTS = mcp_prompts.handlers(mcp_prompts.CLIENT)
log = logging.getLogger("zm_api.client_mcp")

PATH = "/app/mcp"
REQUESTS = 50  # the newest requests list_requests answers

_NONE: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": {}}
OWN: dict[str, tuple[str, dict[str, Any]]] = {
    "check_changes": (
        "What your copy changes so far, each edit in words, and any problem that stops it from"
        " being sent. The admin sees the same copy drawn on their Workflow page.",
        _NONE,
    ),
    "undo_last_change": ("Take your last edit back.", _NONE),
    "start_over": (
        "Throw every unsent change away and start again from the live workflow. Ask the admin"
        " first.",
        _NONE,
    ),
    "send_request": (
        "Send the changed workflow to the Z-Matrix team as a change request. Only when the admin"
        " has said to send it. Nothing goes live: the team reviews it and publishes it.",
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "note": {
                    "type": "string",
                    "maxLength": 2000,
                    "description": "Why the admin needs it, in their words, for the reviewer.",
                }
            },
            "required": ["note"],
        },
    ),
    "list_requests": (
        "The company's change requests, newest first: what each asks, its status (submitted,"
        " in_review, approved, rejected, shipped) and the reviewer's answer.",
        _NONE,
    ),
}


def instructions() -> str:
    return (
        "Z-Matrix: ask for a change to your company's workflow. `check_changes` says what you have"
        " changed so far, and `send_request` sends it, once the admin says so.\n\n"
        + flow_requests.prompt()
    )


def tool_list() -> list[types.Tool]:
    own = [types.Tool(name=n, description=d, input_schema=schema) for n, (d, schema) in OWN.items()]
    shared = [
        types.Tool(name=d["name"], description=d["description"], input_schema=d["input_schema"])
        for d in tools.definitions()
        if d["name"] in flow_requests.TOOLS
    ]
    return own + shared


@dataclass(frozen=True)
class Admin:
    """Who a request is from; `token_id` is what its rate is counted by."""

    token_id: Any
    ctx: ClientContext
    user: Any


async def sign_in(request: Request, raw: str) -> Admin | None:
    """The live token's admin, while they still are one; None otherwise (401). A client that
    isn't ready raises ServiceUnavailable (503) from the resolver instead."""
    if not raw.startswith(client_tokens.PREFIX):  # never a token: no connection for it
        return None
    async with request.app.state.platform.engine().begin() as conn:
        found = await client_tokens.verify(conn, raw)
        row = await get_client(conn, "id", found.client_id) if found else None
    if found is None or row is None:
        return None
    ctx = await request.app.state.resolver.context(row)
    if not await people.is_client_admin(ctx, found.user_id):
        return None
    return Admin(found.token_id, ctx, found.user_id)


async def _own(request: Request, admin: Admin, name: str, args: dict[str, Any]) -> dict[str, Any]:
    platform = request.app.state.platform.engine()
    mine = FlowCopy(platform, admin.ctx, admin.user)
    if name == "check_changes":
        state = await mine.state()
        problems = [p.model_dump() for p in flow_requests.problems(state)]
        summary = f"{len(state.edits)} changes on version {state.live.version}"
        return {
            "ok": True,
            "summary": summary,
            "data": {"changes": [e["summary"] for e in state.edits], "problems": problems},
        }
    if name == "undo_last_change":
        return {"ok": True, "summary": f"Taken back: {await mine.undo()}"}
    if name == "start_over":
        await mine.discard()
        return {"ok": True, "summary": "Nothing is changed now"}
    if name == "send_request":
        sent = await mine.send(SendIn.model_validate(args).note or None)
        return {
            "ok": True,
            "summary": "Sent for review. The admin can follow it on the Change requests page.",
            "data": {"id": str(sent.id), "status": sent.status},
        }
    async with platform.connect() as conn:
        rows = await conn.execute(
            text(
                f"select {_COLUMNS} from platform.change_requests where client_id = :c"
                " order by created_at desc, id desc limit :n"
            ),
            {"c": admin.ctx.client.id, "n": REQUESTS},
        )
        found = [ChangeRequestOut(**r) for r in rows.mappings()]
    data = TypeAdapter(list[ChangeRequestOut]).dump_python(found, mode="json")
    return {"ok": True, "summary": f"{len(found)} requests", "data": data}


async def call_tool(request: Request, admin: Admin, name: str, args: dict[str, Any]) -> Any:
    if name not in OWN:
        platform = request.app.state.platform.engine()
        return _result(await flow_requests.call(platform, admin.ctx, admin.user, name, args))
    try:
        return _result(await _own(request, admin, name, args))
    except ValidationError:
        return _refused("The arguments don't fit the tool")
    except ApiError as e:
        errors = [x.model_dump() for x in e.errors or []]
        return _result({"ok": False, "summary": e.detail or "Refused", "errors": errors})


async def _on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(tools=tool_list())


async def _on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    request = _request(ctx)
    admin: Admin = request.scope["state"][ClientEndpoint.WHO]
    try:
        return await call_tool(request, admin, params.name, params.arguments or {})
    except Exception:  # the assistant hears that it failed, never the error's text
        log.exception(
            "client mcp tool failed", extra={"client": admin.ctx.client.slug, "op": params.name}
        )
        return _refused(f"{params.name} failed")


class ClientEndpoint(Endpoint):
    """The owner endpoint's rates and transport, for a client admin's token. No OAuth: its 401
    must not send a client's Claude to the owners' sign-in."""

    WHO = "zm_client_admin"
    ASK = "Send your token: Authorization: Bearer zmcat_…"

    def server(self) -> Server:
        return Server(
            "zmatrix-workflow",
            instructions=instructions(),
            on_list_tools=_on_list_tools,
            on_call_tool=_on_call_tool,
            on_list_prompts=_ON_PROMPTS[0],
            on_get_prompt=_ON_PROMPTS[1],
        )

    async def sign_in(self, request: Request, raw: str) -> Admin | None:
        return await sign_in(request, raw)

    def challenge(self, error: str | None) -> str:
        return f'Bearer error="{error}"' if error else "Bearer"

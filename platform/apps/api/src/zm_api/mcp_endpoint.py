"""`/mcp` (S3-05, #179): the agent's draft tools for an outside assistant (Claude, ChatGPT).

MCP Streamable HTTP, stateless, answering JSON. A platform owner signs in with a personal access
token (`zm_api.owner_tokens`) or, from a claude.ai or ChatGPT connector, an OAuth access token
(`zm_api.mcp_oauth`, S3-06); anything else is 401 before any tool runs, and its WWW-Authenticate
names the protected-resource metadata that starts the OAuth sign-in. The tools are
`list_clients`, every tool in `agent.tools` with one more argument, `client_id`, `preview_link`,
and those that see and start a client's setup (`zm_api.client_setup`, issue 559). A call goes
through `agent.tools.call` as the dock's do, with the same validation, change log (its `tool` is
`mcp:<tool>`, its author the owner) and undo. There is no publish tool:
publishing stays a person's click in the console (PRODUCT.md). Resources are the read-only
catalogues the tools pick from: field types, layouts, blocks and the starter templates, and the
guided setup procedure (`zm_api.procedure`), which the first tool results name with its version.
"""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, get_args
from urllib.parse import urlencode
from uuid import UUID

import mcp_types as types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from zm_api import (
    auth,
    client_setup,
    drafts,
    imports,
    mcp_oauth,
    mcp_prompts,
    owner_tokens,
    preview,
    procedure,
    releases,
    screens,
    settings,
    templates,
    visitor,
)
from zm_api.agent import tools
from zm_api.auth import RateLimit
from zm_api.context import PERSONA_FORMAT, ClientContext, parse_persona
from zm_api.errors import (
    ApiError,
    NotFound,
    TooManyRequests,
    Unauthorized,
    UnprocessableContent,
)
from zm_api.owner_tokens import TokenOwner
from zm_api.sources import PlatformSources
from zm_schema import catalogue
from zm_schema.models import FieldType

_ON_PROMPTS = mcp_prompts.handlers(mcp_prompts.OWNER)
log = logging.getLogger("zm_api.mcp")

PATH = "/mcp"
VIA = "mcp"
OWN = {"preview_link", "propose_import_mapping"}
"""Tools this endpoint answers itself (besides list_clients and the setup tools), for a client."""
"""The change log's `tool` of an edit made here is `mcp:<tool>`."""
_OWNER = "zm_owner"  # the signed-in owner, in the ASGI scope's state

_PROMPT = Path(tools.__file__).parents[1] / "prompts" / "configure.md"
_METHOD = "Read before you edit."
"""configure.md from here on is the method and limits; before it, the dock's turn protocol."""


def instructions() -> str:
    """The server's instructions; the whole prompt if its method's first line was reworded, so a
    prompt edit can never stop the API from starting."""
    # the page recipes come with the blocks: once, and whole for a client that cuts this text
    prompt = _PROMPT.read_text().replace(tools.recipes(), "`list_blocks` gives the page recipes.")
    return (
        "Z-Matrix: configure a client's draft workflow.json for a platform owner. Call"
        " list_clients first; a tool about a client takes its `client_id`, and one change"
        " never mixes clients. Nothing you do is live until a person publishes it in the owner"
        " console; preview_link gives the console page where they preview and publish.\n\n"
        + prompt[max(prompt.find(_METHOD), 0) :].strip()
    )


# --- tools ---------------------------------------------------------------------------------------

_CLIENT_ID = {
    "type": "string",
    "format": "uuid",
    "description": "The client's `id`, from list_clients.",
}


class PreviewLink(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    screen: str | None = None
    as_: str | None = Field(None, alias="as")
    open: bool = False
    """Also give the address an assistant opens in its own browser (issue 690)."""


def _with_client(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        **schema,
        "properties": {"client_id": _CLIENT_ID, **schema.get("properties", {})},
        "required": ["client_id", *schema.get("required", [])],
    }


def tool_list() -> list[types.Tool]:
    own = [
        types.Tool(
            name="list_clients",
            description="Every client: its `id` (the other tools' `client_id`), name, slug and"
            " status. Only a `ready` client's draft can be read or changed; get_client_setup says"
            " how far another one is. `proposed`: clients an owner hasn't confirmed yet.",
            input_schema={"type": "object", "additionalProperties": False, "properties": {}},
        ),
        types.Tool(
            name="preview_link",
            description="An owner console page to give a person. Without `screen`: the client's"
            " page, where they preview the draft as a role and publish it. With `screen`: the live"
            " preview opened exactly there, which follows your edits while it stays open; give it"
            " after placing a page or changing a form. A screen is `page:<page key>`,"
            " `case:<flow key>` (a case's page), `start:<flow key>` (the form that starts one) or"
            " `step:<task id>` (a step's form). `as`: the role to look as, e.g. `legal:2` or"
            " `+cfo`; left out, one that sees that screen. It works for a signed-in owner only."
            " `open: true`, when you have a browser of your own: also `preview`, the same screen"
            " without a sign-in, to look at yourself. It is read-only, shows sample cases, and ends"
            " after 15 minutes: ask for a new one for each look, never reload it, and give it to"
            " nobody: `url` is the person's.",
            input_schema=_with_client(tools._schema(PreviewLink, False)),
        ),
        types.Tool(
            name="propose_import_mapping",
            description="S3-59: a mapping of a sites sheet's headers to a flow's fields, from"
            " the client's published release: `columns` (header → field key), `id_column`,"
            " `status_column`, and the flow's `stages` to map each status value to. It never"
            " imports: the client admin checks it in the Import wizard's dry run.",
            input_schema=_with_client(
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "flow": {"type": "string", "description": "The flow's key"},
                        "headers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 200,
                            "description": "The sheet's header row",
                        },
                    },
                    "required": ["flow", "headers"],
                }
            ),
        ),
    ]
    setup = [
        types.Tool(
            name=name,
            description=t.description,
            input_schema=_with_client(schema) if t.for_client else schema,
        )
        for name, t in client_setup.TOOLS.items()
        if (schema := tools._schema(t.args, False))
    ]
    agent = [
        types.Tool(
            name=d["name"],
            description=d["description"],
            input_schema=_with_client(d["input_schema"]),
        )
        for d in tools.definitions()
    ]
    return own + setup + agent


def _result(found: dict[str, Any]) -> types.CallToolResult:
    content = [types.TextContent(text=json.dumps(found, default=str))]
    return types.CallToolResult(content=content, is_error=not found.get("ok", False))


def _refused(summary: str) -> types.CallToolResult:
    return _result({"ok": False, "summary": summary})


async def list_clients(request: Request) -> dict[str, Any]:
    async with request.app.state.platform.engine().connect() as conn:
        rows = await conn.execute(
            text("select id, name, slug, status from platform.clients order by name, slug")
        )
        found = [{**r, "id": str(r["id"]), "status": str(r["status"])} for r in rows.mappings()]
        waiting = await client_setup.proposed_clients(conn)
    said = f"{len(found)} clients"
    if waiting:
        said += f", {len(waiting)} more proposed: they don't exist until an owner confirms them"
    return {"ok": True, "summary": said, "data": found, "proposed": waiting,
            "procedure": procedure.named()}  # fmt: skip


async def client_context(request: Request, client_id: Any) -> ClientContext:
    """The ready client `client_id` names; NotFound or 503 (not ready) as a tool error."""
    row = await client_setup.find_client(request, client_id)
    ctx = await request.app.state.resolver.context(row)
    sources = PlatformSources(request.app.state.resolver, request.app.state.platform)
    # a copy sharing the engines (never closed): an owner may read other clients' releases
    return replace(ctx, sources=sources)


async def call_tool(request: Request, name: str, args: dict[str, Any]) -> types.CallToolResult:
    owner: TokenOwner = request.scope["state"][_OWNER]
    if name == "list_clients":
        return _result(await list_clients(request))
    setup = client_setup.TOOLS.get(name)
    if setup is None and name not in OWN and name not in tools.TOOLS:
        return _refused(f"No tool '{name}'")
    if setup is not None and not setup.for_client:
        return _result(await client_setup.call(request, owner, name, args))
    if "client_id" not in args:
        return _refused("Name the client: `client_id`, from list_clients")
    if setup is not None:  # it reads a client that isn't ready too, so no context first
        return _result(await client_setup.call(request, owner, name, args))
    rest = {k: v for k, v in args.items() if k != "client_id"}
    try:
        ctx = await client_context(request, args["client_id"])
    except ApiError as e:
        return _refused(e.detail or "Refused")
    if name == "preview_link":
        try:
            return _result(
                await preview_link(ctx, PreviewLink.model_validate(rest), owner.owner_id)
            )
        except ValidationError as e:
            said = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
            return _refused(f"preview_link takes `screen`, `as` and `open`: {said}")
        except ApiError as e:
            return _refused(e.detail or "Refused")
    if name == "propose_import_mapping":
        return _result(await propose_import_mapping(ctx, rest))
    return _result(await tools.call(ctx, owner.owner_id, name, rest, via=VIA))


def _own_look(
    ctx: ClientContext, doc: dict[str, Any], screen: screens.Screen | None, role: str, owner: UUID
) -> str:
    """The client app's preview at a screen, with the token the console opens it with (issue 690):
    read-only, over sample cases, for 15 minutes. It comes after a `#`, which no server is sent, and
    our logs mask a token wherever one is (`secrets.scrub`)."""
    base = settings.client_app_base_url()
    if base is None:
        raise UnprocessableContent(
            "The client app's address isn't set (CLIENT_APP_BASE_URL), so you can't look yourself:"
            " leave out `open`, give the person the link and ask what they see"
        )
    people = preview.people_of(doc)
    # "Initiator only" has no seat of its own: its token is the first persona's, and `as` shows it
    who = next((p for p in people if preview.key(p) == role), people[0] if people else None)
    if who is None:
        raise UnprocessableContent("The draft has nobody to preview it as yet")
    token = auth.preview_token(owner, ctx.client.slug, who).access_token
    query = urlencode({k: v for k, v in {"as": role, "open": screen and screen.key}.items() if v})
    return f"{base}/preview?{query}#{token}"


async def preview_link(ctx: ClientContext, a: PreviewLink, owner: UUID) -> dict[str, Any]:
    """The client's console page, or the live preview at one screen (issue 740). No token is in it:
    the console asks for one once an owner is signed in. With `open`, the preview's own address
    besides, for a browser where nobody is (issue 690)."""
    if settings.console_base_url() is None:
        raise UnprocessableContent(
            "The console's address isn't set (CONSOLE_BASE_URL); open it yourself"
        )
    at = f"/clients/{ctx.client.id}"
    if a.as_ and parse_persona(a.as_) is None:
        raise UnprocessableContent(f"`as` is {PERSONA_FORMAT}")
    if a.screen is None and a.as_ is None and not a.open:
        url = client_setup.console_page(at)
        return {"ok": True, "summary": "Open it, pick Preview as, then Preview", "url": url}
    async with ctx.db.connect() as conn:
        doc, _ = await drafts.read(conn)
    screen = None if a.screen is None else screens.find(doc, a.screen)
    role, late = a.as_, ""
    try:
        release = await preview.draft_release(ctx)
        if role is None and screen is not None:
            role = screens.persona_for(release.workflow, screen)
        known = preview.personas(release.workflow)
        if role is None and known:  # `open` alone: the first page, as the first persona
            role = known[0].key
        if role not in {p.key for p in known}:
            shown = ", ".join(f"{p.key} ({p.label})" for p in known)
            raise NotFound(f"The draft has nobody who is '{role}'. It has: {shown}")
        said = next(p.label for p in known if p.key == role)
        if screen is not None and not screens.sees(release.workflow, screen, role):
            other = screens.persona_for(release.workflow, screen)
            raise NotFound(f"{said} doesn't see {screen.name}. '{other}' does")
        own = _own_look(ctx, release.workflow, screen, role or "", owner) if a.open else None
    except UnprocessableContent as e:
        if a.open:  # nothing to look at: the reason, and no address
            raise
        own = None
        # the address is right all the same: the preview says why until the draft can be drawn
        said, late = role or "", f". It can't be drawn yet: {e.detail}"
    what = f"{screen.name if screen else 'The live preview'}{f', as {said}' if said else ''}"
    url = client_setup.console_page(
        screens.path_of(ctx.client.id, screen.key if screen else None, role)
    )
    out = {"ok": True, "summary": f"{what}{late}", "url": url}
    return out if own is None else {**out, "preview": own, "minutes": auth.PREVIEW_TTL // 60}


async def propose_import_mapping(ctx: ClientContext, args: dict[str, Any]) -> dict[str, Any]:
    """S3-59: header similarity against the published release's fields; never imports."""
    headers = [str(h) for h in args.get("headers", [])][:200]
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
    if release is None:
        return {"ok": False, "summary": "Nothing is published for this client yet"}
    try:
        stages = imports.flow_stages(release.workflow, str(args.get("flow", "")))
    except ApiError:
        return {"ok": False, "summary": "No such flow in the published release"}
    mapping = imports.suggest_cases(release.workflow, headers, str(args.get("flow", "")))
    dated = {d.ended for d in mapping.dates.values()}
    left = [
        h
        for h in headers
        if h not in mapping.columns
        and h not in (mapping.id_column, mapping.status_column)
        and h not in dated
    ]
    return {
        "ok": True,
        "summary": f"{len(mapping.columns)} of {len(headers)} columns matched a field",
        "mapping": mapping.model_dump(),
        "unmatched": left,
        "stages": [{"key": s["key"], "name": s["name"]} for s in stages],
    }


# --- resources -----------------------------------------------------------------------------------

_JSON = "application/json"
_MARKDOWN = "text/markdown"


def _resources() -> dict[str, tuple[str, Any]]:
    """uri → (description, contents), from the catalogues the tools read; the procedure is text,
    the others JSON."""
    ui = catalogue.load()
    found: dict[str, tuple[str, Any]] = {
        procedure.URI: (
            f"The guided setup procedure, version {procedure.version()}: read it before setting"
            " a client up. The get_procedure tool answers the same text.",
            procedure.text(),
        ),
        "zm://field-types": (
            "The field types a field can have, each with whether the app can fill it yet.",
            [{"type": t, "v1_renders": t in drafts.FILLABLE} for t in get_args(FieldType)],
        ),
        "zm://layouts": (
            "The page layouts, their regions and the blocks each takes.",
            ui["layouts"],
        ),
        "zm://blocks": ("Every block's manifests, by version.", ui["blocks"]),
    }
    for t in templates.load_templates():
        found[f"zm://templates/{t.key}"] = (f"Starter template: {t.name}", t.workflow)
    return found


def _mime(contents: Any) -> str:
    return _MARKDOWN if isinstance(contents, str) else _JSON


# --- the server ----------------------------------------------------------------------------------


def _request(ctx: Any) -> Request:
    return ctx.request  # the HTTP request this message came in (stateless: one per call)


async def _on_list_tools(ctx: Any, _params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(tools=tool_list())


async def _on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
    args = params.arguments or {}
    try:
        return await call_tool(_request(ctx), params.name, args)
    except Exception:  # as the dock: the assistant hears that it failed, never the error's text
        extra = {"client": str(args.get("client_id")), "op": params.name}
        log.exception("mcp tool failed", extra=extra)
        return _refused(f"{params.name} failed")


async def _on_list_resources(ctx: Any, _params: Any) -> types.ListResourcesResult:
    found = [
        types.Resource(uri=uri, name=uri.removeprefix("zm://"), description=d, mime_type=_mime(c))
        for uri, (d, c) in _resources().items()
    ]
    return types.ListResourcesResult(resources=found)


async def _on_read_resource(
    ctx: Any, params: types.ReadResourceRequestParams
) -> types.ReadResourceResult:
    found = _resources().get(str(params.uri))
    if found is None:
        raise ValueError(f"No resource {params.uri}")
    said = found[1] if isinstance(found[1], str) else json.dumps(found[1])
    body = types.TextResourceContents(uri=params.uri, mime_type=_mime(found[1]), text=said)
    return types.ReadResourceResult(contents=[body])


def server() -> Server:
    return Server(
        "zmatrix",
        instructions=instructions(),
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
        on_list_resources=_on_list_resources,
        on_read_resource=_on_read_resource,
        on_list_prompts=_ON_PROMPTS[0],
        on_get_prompt=_ON_PROMPTS[1],
    )


RATE = (120, 60.0)
"""Requests a token may send per that many seconds; past it a 429, so a looping assistant can't
churn every client's vault pool."""
RATE_IP = (300, 60.0)
"""Requests an address may send per that many seconds, before its token is looked up: junk tokens
can't hold the platform pool the console and sign-in need."""


class Endpoint:
    """The ASGI app at `/mcp`: the address's rate (429), the owner's token (401 without a live
    one), its rate (429), then MCP. `client_mcp.ClientEndpoint` is the same for a client admin."""

    WHO = _OWNER
    ASK = "Sign in, or send an owner token: Authorization: Bearer zmpat_…"

    def __init__(self) -> None:
        self.manager = StreamableHTTPSessionManager(
            app=self.server(), stateless=True, json_response=True
        )
        self.limit = RateLimit(*RATE)
        self.ip_limit = RateLimit(*RATE_IP)

    def server(self) -> Server:
        return server()

    async def sign_in(self, request: Request, raw: str) -> Any:
        """Who a token belongs to, with a `token_id`; None for one that isn't live."""
        return await owner_for_token(request, raw)

    def challenge(self, error: str | None) -> str:
        return mcp_oauth.challenge(error)

    def _unauthorized(self, detail: str, error: str | None = None) -> Unauthorized:
        found = Unauthorized(detail)
        found.headers = {"WWW-Authenticate": self.challenge(error)}
        return found

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        scheme, _, raw = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not raw:
            raise self._unauthorized(self.ASK)
        if not self.ip_limit.allow(visitor.address(request)):
            raise TooManyRequests(retry_after=60)
        who = await self.sign_in(request, raw.strip())
        if who is None:
            raise self._unauthorized("This token isn't valid, or was revoked", "invalid_token")
        if not self.limit.allow(str(who.token_id)):
            raise TooManyRequests(retry_after=60)
        scope.setdefault("state", {})[self.WHO] = who
        await self.manager.handle_request(scope, receive, send)


async def owner_for_token(request: Request, raw: str) -> TokenOwner | None:
    if raw.startswith(mcp_oauth.ACCESS_PREFIX):
        return await mcp_oauth.verify(request, raw)
    if not raw.startswith(owner_tokens.PREFIX):  # never a token: no connection for it
        return None
    async with request.app.state.platform.engine().begin() as conn:
        return await owner_tokens.verify(conn, raw)

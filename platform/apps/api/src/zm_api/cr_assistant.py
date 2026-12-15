"""The client admin's assistant (#63; PRODUCT.md "restricted agent for the client admin"): the admin
describes a change in their own words and Claude drafts it as change requests (S2-24a).

Claude holds one tool, `draft_change_request`, whose input is a `ChangeRequestIn`, and reads the
active release's forms in its system prompt. Each draft is checked as a sent request is (schema,
then `target_error`); one that fails goes back as an `is_error` result to fix, in at most
ROUNDS calls, and is dropped after that. Nothing here sends, stores or edits anything: the admin
checks each draft and sends it with POST /change-requests, and we review it like any other
(S2-24b). When the description is unclear, or asks for what no request kind covers, Claude
answers in words instead (`reply`). Drafting is the client admin's alone and rate-limited per
admin (`app.state.draft_limit`), counted in Claude calls: each fix is one more.
"""

import json
import logging
from collections.abc import Callable
from functools import cache
from typing import Annotated, Any

import anthropic
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from zm_api import settings
from zm_api.agent.loop import BETAS, PROMPTS, anthropic_client
from zm_api.change_requests import ChangeRequestIn, _released, target_error, target_forms
from zm_api.context import ClientCtx, UserId, client_context
from zm_api.errors import Conflict, ServiceUnavailable, TooManyRequests
from zm_api.people import client_admin
from zm_schema import WorkflowV1

log = logging.getLogger("zm_api.cr_assistant")

Doc = dict[str, Any]
TOOL = "draft_change_request"
ROUNDS = 3  # the first call, and two more to fix drafts the release refused
MAX_TOKENS = 16_000  # per call: the reply and its thinking
DRAFTED = "Drafted: the admin checks it and sends it."
NOTHING = "I couldn't draft that. Try saying it another way, or use Request a change."
CANT = "I can't draft that one. Use Request a change to ask for it."
UNAVAILABLE = "The assistant isn't available right now. Use Request a change instead."


class ChangeDescription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    """What the admin needs, in their own words."""


class ChangeDrafts(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    drafts: list[ChangeRequestIn]
    """Each one ready for POST /change-requests, checked against the active release."""
    reply: str | None
    """Claude's words: a question when the description was unclear, or what it couldn't draft."""


@cache
def tool() -> Doc:
    """The one tool, strict: `transform_schema` turns the union into `anyOf` and moves the limits
    strict schemas can't hold into descriptions; `_check` enforces them."""
    return {
        "name": TOOL,
        "description": (
            "Draft one change request for the admin to check and send. Name forms and fields by"
            " the published release's ids and keys."
        ),
        "input_schema": anthropic.transform_schema(ChangeRequestIn),
        "strict": True,
    }


@cache
def _prompt() -> str:
    return (PROMPTS / "request.md").read_text().strip()


def _check(wf: WorkflowV1, args: object) -> tuple[ChangeRequestIn | None, str | None]:
    """The draft, or why a sent request like it would be refused."""
    try:
        found = ChangeRequestIn.model_validate(args)
    except ValidationError as e:
        return None, "; ".join(f"{'/'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
    error = target_error(wf, found.payload)
    return (None, f"{error.path}: {error.message}") if error else (found, None)


async def draft(
    client: anthropic.AsyncAnthropic,
    wf: WorkflowV1,
    text: str,
    allow: Callable[[], bool] = lambda: True,
) -> ChangeDrafts:
    """`allow` charges each fix (a call after the first) to the admin's limit; out of calls, a
    refused draft is dropped as when the rounds run out."""
    forms = json.dumps([f.model_dump() for f in target_forms(wf)])
    system = f"{_prompt()}\n\nThe published release's forms: {forms}"
    messages: list[Doc] = [{"role": "user", "content": text}]
    drafts: list[ChangeRequestIn] = []
    words = ""
    for n in range(ROUNDS):
        if n and not allow():
            break
        reply = await client.beta.messages.create(
            model=settings.agent_model(),
            max_tokens=MAX_TOKENS,
            system=system,
            tools=[tool()],
            tool_choice={"type": "auto"},
            output_config={"effort": "medium"},
            betas=BETAS,
            fallbacks="default",
            messages=messages,
        )
        if reply.stop_reason in ("refusal", "max_tokens"):  # its tool calls may be cut short
            return ChangeDrafts(drafts=drafts, reply=CANT)
        words = " ".join(b.text for b in reply.content if b.type == "text").strip()
        results = []
        for block in reply.content:
            if block.type == "tool_use":
                found, error = _check(wf, block.input)
                drafts += [found] if found else []
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": error or DRAFTED,
                        "is_error": error is not None,
                    }
                )
        if not any(r["is_error"] for r in results):
            break
        # the reply goes back unchanged (thinking and fallback blocks too) with every result
        messages += [
            {"role": "assistant", "content": reply.content},
            {"role": "user", "content": results},
        ]
    return ChangeDrafts(drafts=drafts, reply=words or (None if drafts else NOTHING))


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


@routes.post("/change-requests/draft")
async def draft_change_requests(
    body: ChangeDescription, ctx: ClientCtx, uid: UserId, request: Request
) -> ChangeDrafts:
    """Drafts of what the admin describes, for them to check and send; nothing is stored. 409
    before the first publish (there's nothing to change yet), 503 when Claude can't answer."""
    wf = await _released(ctx)
    if wf is None:
        raise Conflict("Nothing is published yet, so there's nothing to change")
    limit, key = request.app.state.draft_limit, f"{ctx.client.id}/{uid}"
    if not limit.allow(key):  # every Claude call counts, the fixes too (`draft`)
        raise TooManyRequests(retry_after=300)
    try:
        return await draft(anthropic_client(request), wf, body.text, lambda: limit.allow(key))
    except (anthropic.AnthropicError, ServiceUnavailable) as e:  # unreachable, no credit or key
        log.exception("change-request assistant failed", extra={"client": ctx.client.slug})
        raise ServiceUnavailable(UNAVAILABLE) from e

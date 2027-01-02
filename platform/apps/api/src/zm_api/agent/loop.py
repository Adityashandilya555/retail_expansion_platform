"""The agent loop (#38, S2-05; blueprint §10): an owner's conversation with Claude about one
client's draft, streamed to the console as server-sent events.

A turn appends the owner's message and a `{"role": "system"}` message with the draft as it is now
(a short overview, and whether it changed since the model's last read; never its sha, so an edit
can only name the one a read or edit of its own returned), then calls the model until it stops
asking for tools: every `tool_use` of a reply runs through `agent.tools.call`, and all the results
go back in one user message, a failure as `is_error`. Only the CORE tools are sent in full; Claude
finds the others with Anthropic's tool search, which adds them to the history (#689). Between calls
the request only grows: the tools (`cache_control` on the last core one) and the system block
(rules and field types, no ids or times) are cached, and so is the history (top-level
`cache_control`). Thinking stays adaptive,
effort is set per conversation (`high` to configure a client, `medium` for edits), tool choice is
`auto`, and a refused call falls back server-side (`fallbacks: "default"`).

History lives in the client's vault, insert-only (0009): replies go back unchanged, thinking
blocks too, since Opus 5.5 checks that earlier turns weren't edited. A reply is stored with the
messages it answers and, when it called tools, with their results, so the stored history always
replays. A call that stops (refusal, max_tokens, a full context), answers nothing or doesn't
finish (an unreadable reply asked again, an API error, the console going away, mid-reply or
while its tools run) keeps only its usage (with why it stopped, if it did), and the
rest of its turn is dropped. The turn's
message is stored when it starts, so the dock reads it back however the turn ends, but one that
no stored reply answers isn't sent again (a refused request would be refused again). The console
lists an owner's conversations and reads one back as its dock shows it (#41), with whether a
turn is running in it.

A conversation has no limit of its own (#689): once a call's prompt passed HISTORY, the next turn
sends only the latest turns and goes on from the draft (`_history`). What stops is a guard on
cost, AGENT_MAX_TOKENS_PER_CLIENT, over all of a client's conversations: what each call read fresh
or wrote (input, cache writes, output; cache reads, at a twentieth of the price, don't count). A
call that could pass it if its reply ran to MAX_TOKENS isn't made until the owner says go on,
which allows as much again, once. Turns running together share what is left (`_Tab`). A turn
also stops after MAX_CALLS calls and asks.

A conversation is its owner's alone (another owner gets the same 404 as for a missing one).
One turn runs at a time per conversation: the
route claims it (a session advisory lock in the vault) before reading it and lets go when the
stream ends, so a turn sent meanwhile is a 409 that calls nothing.
"""

import hashlib
import json
import logging
import os
from collections import Counter, defaultdict
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from itertools import count
from pathlib import Path
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

import anthropic
import anyio
from fastapi import Depends, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import cr_review, drafts, settings, templates
from zm_api.agent import tools
from zm_api.context import VAULT_POOL, ClientContext, OwnerCtx, PlatformRegistry, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict, NotFound, ServiceUnavailable
from zm_api.sources import PlatformSources
from zm_schema.card import card
from zm_schema.models import FieldType, Unit
from zm_schema.versioning import SchemaVersionError, upgrade

log = logging.getLogger("zm_api.agent")

Doc = dict[str, Any]
Event = tuple[str, Doc]
Mode = Literal["configure", "edit"]
EFFORT: dict[str, str] = {"configure": "high", "edit": "medium"}
BETAS = ["server-side-fallback-2026-07-01"]
MAX_TOKENS = 64_000  # per call: the reply and its thinking
MAX_CALLS = 50  # per turn: a setup part takes a few, so more is likely a model going in circles
JSON_RETRIES = 2
USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
NO_CONVERSATION = "No such conversation"
BUSY = "A turn is already running in this conversation. Send again when it has finished."
CROWDED = (
    f"{VAULT_POOL - 1} agent turns are already running for this client. Send again when one has"
    " finished."
)
OVER_BUDGET = (
    "The assistant has used the tokens set aside for this client. The draft keeps every change;"
    " go on here if you want to allow as many again."
)
MANY_CALLS = (
    f"The assistant has worked through {MAX_CALLS} steps on this message and stopped to check with"
    " you. The draft keeps every change; go on if it should continue."
)
CORE = {"next_steps", "set_brief", "read_back", "apply_batch", "get_overview", "undo_change"}
SEARCH = {"type": "tool_search_tool_regex_20251119", "name": "tool_search_tool_regex"}
FIND_TOOLS = """## Finding tools

Only the tools used most are loaded. Find every other tool named here with tool search before you
first use it, by name and several at once: `add_stage|add_field|arrange_form`. Always pass a
`limit` of 20, as the search also matches tools that only mention a name. A pattern can have at most
200 characters: use several searches for more. Do the same for a tool you put inside `apply_batch`,
so that you know its arguments. Tools you found earlier may no longer be loaded: search for them
again before you use them."""
HISTORY = 150_000
"""Tokens of a prompt past which the next turn leaves the earlier ones out. More than twice the
rules, the CORE tools and KEEP (about 60,000 at CHARS), so what is kept doesn't pass it at once."""
KEEP = 60_000  # characters of the latest turns that stay then; the last answered one does anyway,
READABLE = 1_600_000  # up to this many: 800,000 tokens at CHARS, of the million the model reads
CHARS = 2
"""Characters a token, to size a call before it is made. A low guess, so it stops early: the model's
page gives 2.5 for ordinary text, and JSON may take more tokens."""
LEFT_OUT = (
    "to keep the chat short, earlier turns are no longer shown. What was saved is in the draft:"
    " read next_steps (a setup) or get_overview before you go on. If the owner refers to"
    " something you can't see, say so and ask."
)
CUT_OFF = "The reply was cut off before it finished, so nothing in it was applied. Try again."
FAILED = "Something went wrong, so the turn stopped; the draft keeps the changes made so far."
READ_FIRST = "not read yet: read what you'll edit first"
CHANGED = "changed since your last read: read again what you'll edit"
UNCHANGED = "unchanged since your last read"

PROMPTS = Path(__file__).parent / "prompts"


@cache
def _starters() -> tuple[templates.Template, ...]:
    """The starter templates, read and validated once: they change only with a platform release,
    and `_state` compares the draft with them on every turn."""
    return tuple(templates.load_templates())


@cache
def system() -> list[Doc]:
    """The system block: the prompt (`prompts/configure.md`, #40; one for both modes, which the
    turn's draft state names), how to find a tool, and the field types, units and templates; blocks
    and layouts are read with `list_blocks` when a page is built. It changes only with a platform
    release, so it is cached."""
    reference = {
        "field_types": {t: {"v1_renders": t in drafts.FILLABLE} for t in get_args(FieldType)},
        "units": list(get_args(Unit)),  # a number or computed field's `unit` (issue 339)
        "templates": {t.key: t.name for t in _starters()},
    }
    prompt = (PROMPTS / "configure.md").read_text().strip()
    body = f"{prompt}\n\n{FIND_TOOLS}\n\nReference: {json.dumps(reference, sort_keys=True)}"
    return [{"type": "text", "text": body, "cache_control": {"type": "ephemeral"}}]


@cache
def tool_list() -> list[Doc]:
    """Tool search, the CORE tools (the last one cached), then the others, which stay out of the
    prompt until a search finds them. `tools.definitions()` sorted, each streaming its input as it
    is written (`agent.tools.call` validates every input)."""
    found = [{**d, "eager_input_streaming": True} for d in tools.definitions()]
    found.sort(key=lambda d: d["name"])
    core = [d for d in found if d["name"] in CORE]
    core[-1] = {**core[-1], "cache_control": {"type": "ephemeral"}}
    rest = [{**d, "defer_loading": True} for d in found if d["name"] not in CORE]
    return [SEARCH, *core, *rest]


def _last_read(rows: list[Doc]) -> str | None:
    """The `draft_sha256` of the latest tool result that had one: the draft the model last saw."""
    blocks = [b for r in rows if r["role"] == "user" for b in r["content"]]
    results = [json.loads(b["content"]) for b in blocks if b["type"] == "tool_result"]
    return next((r["draft_sha256"] for r in reversed(results) if "draft_sha256" in r), None)


def _settled(rows: list[Doc]) -> bool:
    """Whether an earlier turn settled the template: one answered without `list_templates`. A
    turn that asks which template to start from calls it, so the owner's reply to that question
    still reads as unsettled and is acted on (#40)."""
    # ponytail: a turn that calls list_templates only to look settles nothing either; at worst the
    # agent asks once more
    kept = [r for r in rows if r["content"] is not None]
    opens = [i for i, r in enumerate(kept) if _opens(r)]
    for i, j in zip(opens, [*opens[1:], len(kept)], strict=False):  # no turns yet: nothing
        said = [b for r in kept[i:j] if r["role"] == "assistant" for b in r["content"]]
        if said and all(b.get("name") != "list_templates" for b in said):
            return True
    return False


def _told(rows: list[Doc]) -> bool:
    """Whether a stored reply answered a turn whose draft state gave the change request in full:
    the history sent from then on holds it. A turn no reply answered isn't sent (`_messages`)."""
    full = False
    for r in rows:
        if r["content"] is None:
            continue
        if _opens(r):
            full = False
        elif r["role"] == "system":
            full = cr_review.IN_FULL in r["content"]
        elif r["role"] == "assistant" and full:
            return True
    return False


CARD = "The setup's card, from the saved draft:\n"
SAME_CARD = "The setup's card is as it was last given above."
NEW_CHAT = (
    'This chat is new, and nothing was read back in it: a "yes" agrees to nothing yet. Say where'
    " the setup is and what was said and isn't agreed, then ask one thing."
)


def _card_given(rows: list[Doc]) -> str | None:
    """The last card the history holds: as `_told`, one given to a turn no reply answered isn't
    sent again, and is no card the model has."""
    given = last = None
    for r in rows:
        if not r["content"]:
            continue
        if _opens(r):
            given = None
        elif r["role"] == "system" and CARD in r["content"]:
            given = r["content"].partition(CARD)[2]
        elif r["role"] == "assistant" and given is not None:
            last = given
    return last


def _state(
    doc: Doc,
    sha: str,
    rows: list[Doc],
    mode: str,
    request: Doc | None = None,
    status: str | None = None,
    since: int = 0,
    cut: int = 0,
    client: str = "",
) -> Doc:
    """The turn's system message: the conversation's mode, the draft as it is now, in brief
    (configuration only), and whether it changed since the model's last read. `template` names
    the starter template while the draft is still exactly that template (`load_template` only
    works then), and `template_settled` whether an earlier turn settled it (`_settled`): a
    configure session settles the template first, then not again (#40). Never the sha: an edit
    with one it didn't get from a read would overwrite a person's edit unseen. A conversation
    applying a change request (#46) gives the request in full until a reply answered that, then
    only its id and summary (its payload can run to hundreds of KB, and every turn's state stays
    in the history); once the owner decided it (`status` no longer open), it says so instead. What
    the model read or was told counts from `since` on, where the history it is sent begins
    (`_history`); when that leaves earlier turns out, each turn says so until a reply is stored.
    The setup's card (issue 689) comes with it, so the model never depends on what it remembers:
    whole when it changed since it was last given, else by name."""
    o = tools.overview(doc)
    seen = rows[since:]
    read = _last_read(seen)
    try:  # a draft saved before a schema bump still matches its (upgraded) template
        current = upgrade(doc)
    except SchemaVersionError:
        current = doc
    untouched = (t.key for t in _starters() if t.workflow == current)
    brief = {
        "mode": mode,
        "template": next(untouched, None),
        "template_settled": _settled(rows),
        "draft": READ_FIRST if read is None else UNCHANGED if read == sha else CHANGED,
        "departments": [d["key"] for d in o["departments"]],
        "stages": {f["key"]: [s["key"] for s in f["stages"]] for f in o["flows"]},
        "fields": len(o["fields"]),
        "forms": len(o["forms"]),
    }
    if since and not any(r["role"] == "assistant" and r["content"] for r in rows[cut:]):
        brief["earlier_turns"] = LEFT_OUT
    said = f"Draft state: {json.dumps(brief)}"
    if request is not None and status not in cr_review.OPEN:
        said += f"\n\n{cr_review.decided(request, status)}"
    elif request is not None:
        told = cr_review.recall(request) if _told(seen) else cr_review.describe(request)
        said += f"\n\n{told}"
    elif mode == "configure" and (now := card(current, client)) is not None:
        said += (
            ""
            if any(r["role"] == "assistant" and r["content"] for r in rows)
            else (f"\n\n{NEW_CHAT}")
        )
        said += f"\n\n{SAME_CARD if _card_given(seen) == now else CARD + now}"
    return {"role": "system", "content": said}


# --- the vault ---------------------------------------------------------------------------------


_CONVERSATION = (
    "id, owner_id, mode, started_at, (change_request ->> 'id')::uuid as change_request_id"
)


async def _create(ctx: ClientContext, owner: UUID, mode: str, request: Doc | None = None) -> Doc:
    async with ctx.db.begin() as conn:
        result = await conn.execute(
            text(
                "insert into app.agent_conversations (owner_id, mode, change_request)"
                f" values (:o, :m, cast(:r as jsonb)) returning {_CONVERSATION}"
            ),
            {"o": owner, "m": mode, "r": _json(request)},
        )
        return dict(result.mappings().one())


async def _request(ctx: ClientContext, conversation_id: UUID) -> Doc | None:
    """The change request a conversation applies (#46), as it kept it; None for most."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text("select change_request from app.agent_conversations where id = :c"),
                {"c": conversation_id},
            )
        ).scalar_one_or_none()


async def _status(platform: PlatformRegistry | None, client_id: UUID, cr: UUID) -> str | None:
    """The change request's status now, from the control plane; None if it is gone (or isn't
    `client_id`'s)."""
    if platform is None:
        raise RuntimeError("A change request conversation needs the control plane")
    async with platform.engine().connect() as conn:
        return (
            await conn.execute(
                text(
                    "select status::text from platform.change_requests"
                    " where id = :id and client_id = :client"
                ),
                {"id": cr, "client": client_id},
            )
        ).scalar_one_or_none()


async def _stored(ctx: ClientContext, conversation_id: UUID, owner: UUID) -> tuple[str, list[Doc]]:
    """The conversation's mode and its rows in order; 404 if `owner` didn't start one."""
    async with ctx.db.connect() as conn:
        mode = (
            await conn.execute(
                text("select mode from app.agent_conversations where id = :c and owner_id = :o"),
                {"c": conversation_id, "o": owner},
            )
        ).scalar_one_or_none()
        if mode is None:
            raise NotFound(NO_CONVERSATION)
        rows = await conn.execute(
            text(
                "select role, content, usage, at from app.agent_messages"
                " where conversation_id = :c order by seq"
            ),
            {"c": conversation_id},
        )
        return mode, [dict(r) for r in rows.mappings()]


async def _spent(ctx: ClientContext) -> tuple[int, int]:
    """What the client's conversations have used so far (as `_fresh` counts it), and how much an
    owner allowed by going on past the limit (0: nobody did)."""
    async with ctx.db.connect() as conn:
        row = await conn.execute(
            text(
                "select coalesce(sum(coalesce((usage ->> 'input_tokens')::bigint, 0)"
                " + coalesce((usage ->> 'cache_creation_input_tokens')::bigint, 0)"
                " + coalesce((usage ->> 'output_tokens')::bigint, 0)), 0)::bigint,"
                " coalesce(max((usage ->> 'allowed')::bigint), 0)"
                " from app.agent_messages where usage is not null"
            )
        )
        used, allowed = row.one()
        return used, allowed


@dataclass
class _Tab:
    """What a client's running turns may use beyond what is stored, by conversation: calls made
    but not stored yet, and the most a call being made can use. The lock keeps a check of the
    limit apart from another turn's store; no call is made under it."""

    # shortcut: per API process, so a call another process has in flight isn't seen until it is
    # stored; hold these in the vault once the API runs in several
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    held: Counter[UUID] = field(default_factory=Counter)


_tabs: defaultdict[UUID, _Tab] = defaultdict(_Tab)  # by client


async def _changes(ctx: ClientContext, conversation_id: UUID) -> list[Doc]:
    """The conversation's edits from the change log, oldest first."""
    async with ctx.db.connect() as conn:
        result = await conn.execute(
            text(
                "select id, summary, at from app.draft_changes"
                " where conversation_id = :c order by id"
            ),
            {"c": conversation_id},
        )
        return [dict(r) for r in result.mappings()]


async def _mine(ctx: ClientContext, owner: UUID) -> list[Doc]:
    """`owner`'s conversations, newest first (the newest 100)."""
    async with ctx.db.connect() as conn:
        result = await conn.execute(
            text(
                f"select {_CONVERSATION} from app.agent_conversations"
                " where owner_id = :o order by started_at desc limit 100"
            ),
            {"o": owner},
        )
        return [dict(r) for r in result.mappings()]


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value)


@asynccontextmanager
async def _claimed(ctx: ClientContext, conversation_id: UUID) -> AsyncIterator[None]:
    """The conversation for one turn, across API processes: a session advisory lock on its id, on
    a connection of its own until the turn ends (the tables are insert-only, so no row can say
    busy); 409 while another turn holds it."""
    k = f"zm_agent:{conversation_id}"
    async with ctx.db.connect() as lock:
        got = (
            await lock.execute(text("select pg_try_advisory_lock(hashtext(:k))"), {"k": k})
        ).scalar_one()
        await lock.commit()
        if not got:
            raise Conflict(BUSY)
        try:
            yield
        finally:  # the lock is per session, and the connection goes back to the pool
            await lock.execute(text("select pg_advisory_unlock(hashtext(:k))"), {"k": k})
            await lock.commit()


async def _busy(ctx: ClientContext, conversation_id: UUID) -> bool:
    """Whether a turn holds the conversation's claim, from `pg_locks`, without taking it: a lock
    on one bigint key shows as its high 32 bits (`classid`) and low 32 bits (`objid`), with
    `objsubid` 1."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text(
                    "select exists (select 1 from pg_locks where locktype = 'advisory'"
                    " and granted and objsubid = 1"
                    " and database = (select oid from pg_database"
                    " where datname = current_database())"
                    " and ((classid::bigint << 32) | objid::bigint) = hashtext(:k)::bigint)"
                ),
                {"k": f"zm_agent:{conversation_id}"},
            )
        ).scalar_one()


_running: Counter[AsyncEngine] = Counter()  # turns running per vault engine, in this process


@asynccontextmanager
async def _room(ctx: ClientContext) -> AsyncIterator[None]:
    """A place for one more turn on the client's vault engine; 409 when there is none. A turn
    holds a connection for its claim and its work needs another, so with VAULT_POOL connections
    at most VAULT_POOL - 1 run at once."""
    # ponytail: per API process, and the turns' work shares the one connection left; raise
    # VAULT_POOL if owners hit CROWDED
    if _running[ctx.db] >= VAULT_POOL - 1:
        raise Conflict(CROWDED)
    _running[ctx.db] += 1
    try:
        yield
    finally:
        _running[ctx.db] -= 1
        if not _running[ctx.db]:
            del _running[ctx.db]


async def _append(ctx: ClientContext, conversation_id: UUID, seq: int, rows: list[Doc]) -> None:
    """Store `rows` after the first `seq`, in one transaction. The claim keeps turns on one
    conversation apart; the primary key is the backstop."""
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.agent_messages (conversation_id, seq, role, content, usage)"
                " values (:c, :s, :role, cast(:content as json), cast(:usage as jsonb))"
            ),
            [
                {
                    "c": conversation_id,
                    "s": seq + i,
                    "role": r["role"],
                    "content": _json(r["content"]),
                    "usage": _json(r.get("usage")),
                }
                for i, r in enumerate(rows)
            ],
        )


# --- the loop ----------------------------------------------------------------------------------


@dataclass
class Conversation:
    id: UUID
    mode: str
    rows: list[Doc]
    """Every stored message `{role, content, usage, at}` (`at` only once read back); the content
    of a call that stopped or didn't finish is None."""
    state: Doc
    """This turn's system message: the draft as it is now."""
    request: Doc | None = None
    """The change request the conversation applies (#46) while it is still open: this turn's
    edits are linked to it. None once the owner decided it."""
    since: int = 0
    """The row the history sent to the model begins at (`_history`)."""
    cut: int = 0
    """Rows before this one are sent without their thinking (`_history`)."""


async def load(
    ctx: ClientContext,
    conversation_id: UUID,
    owner: UUID,
    platform: PlatformRegistry | None = None,
) -> Conversation:
    """`owner`'s conversation and the draft for a new turn; 404 if either is missing. A change
    request it applies is read again in the control plane (`platform`) each turn: once decided,
    the turn neither offers it to the agent nor links edits to it."""
    mode, rows = await _stored(ctx, conversation_id, owner)
    request = await _request(ctx, conversation_id)
    status = await _status(platform, ctx.client.id, UUID(request["id"])) if request else None
    async with ctx.db.connect() as conn:
        doc, sha = await drafts.read(conn)
    since, cut = _history(rows)
    state = _state(doc, sha, rows, mode, request, status, since, cut, ctx.client.name)
    applying = request if status in cr_review.OPEN else None
    return Conversation(conversation_id, mode, rows, state, applying, since, cut)


def _opens(row: Doc) -> bool:
    """Whether `row` is a turn's message (a tool results message has only `tool_result` blocks)."""
    return row["role"] == "user" and any(b["type"] == "text" for b in row["content"])


def _prompt(usage: Doc) -> int:
    """The size of a call's prompt: that of its last round, since a call that searched for tools
    sums its rounds, each of which read the history again."""
    rounds = [
        i for i in usage.get("iterations") or [] if i["type"] in ("message", "fallback_message")
    ]
    last = rounds[-1] if rounds else usage
    return sum(last.get(k) or 0 for k in USAGE if k != "output_tokens")


def _sent() -> str:
    """A digest of the rules and tools a call sends, which the API ties thinking to. It changes
    only with a platform release; whether a changed tool was in use isn't told apart."""
    sent = json.dumps([system(), tool_list()], sort_keys=True)
    return hashlib.sha256(sent.encode()).hexdigest()[:16]


def _round_over(rows: list[Doc]) -> int:
    """Where the turn begins that settled the setup's latest round (issue 689): what was said
    before it is in the draft and on the card. That turn stays, whole: it asks what the owner
    answers now."""
    begins = over = 0
    for i, r in enumerate(rows):
        if r["content"] is None or r["role"] != "user":
            continue
        if _opens(r):
            begins = i
        elif any("round_over" in json.loads(b["content"]) for b in r["content"]):
            over = begins
    return over


def _history(rows: list[Doc]) -> tuple[int, int]:
    """Where a new turn's history begins (`since`) and up to which row its thinking is left out
    (`cut`). Both stay as the last call had them until its prompt passed HISTORY, or what it left is
    too long to read (that call was refused); then only the latest turns stay, whole but for their
    thinking, which the API ties to every message before it and would refuse without them. When a
    round of the setup is settled, the turns before go as well (`_round_over`). When a
    release changed the rules or tools since the last call (`_sent`), that breaks the tie too: every
    turn stays, and only the thinking so far goes."""
    calls = [r["usage"] for r in rows if r["role"] == "assistant" and r.get("usage")]
    if not calls:
        return 0, 0

    def size(start: int) -> int:
        return len(json.dumps([r["content"] for r in rows[start:]]))

    last = calls[-1]
    since = last.get("since", 0)
    if (over := _round_over(rows)) > since:
        return over, len(rows)
    if _prompt(last) <= HISTORY and size(since) <= READABLE:
        return since, last["cut"] if last.get("sent") == _sent() else len(rows)
    opens = [i for i, r in enumerate(rows) if r["content"] is not None and _opens(r)]
    since = len(rows)
    for i, after in reversed(list(zip(opens, [*opens[1:], len(rows)], strict=True))):
        if not any(r["role"] == "assistant" and r["content"] is not None for r in rows[i:after]):
            continue  # never answered, so never sent
        if size(i) > (KEEP if since < len(rows) else READABLE):
            break
        since = i
    return since, len(rows)


def _messages(rows: list[Doc], since: int = 0, cut: int = 0) -> list[Doc]:
    """The stored rows as a call sends them, from `since` on and without the thinking before `cut`
    (`_history`): those with content, less an earlier turn's message and its draft state when no
    stored reply answered it (the turn stopped first). A tool search of an earlier turn that never
    ran, since the turn stopped first, is left out, as the API refuses it, and with it the thinking
    after it in that turn, which is tied to it; later turns never were sent it."""
    now = max((i for i, r in enumerate(rows) if r["content"] is not None and _opens(r)), default=0)
    replies = [b for r in rows if r["role"] == "assistant" for b in r["content"] or []]
    found = {b["tool_use_id"] for b in replies if b["type"] == "tool_search_tool_result"}
    kept = []
    untied = False  # a search was left out of this turn
    for i, r in enumerate(rows[since:], since):
        content = r["content"]
        if r["role"] == "assistant":
            content = []
            for b in r["content"] or []:
                if i < now and b["type"] == "server_tool_use" and b["id"] not in found:
                    untied = True
                elif not (b["type"] in ("thinking", "redacted_thinking") and (i < cut or untied)):
                    content.append(b)
        elif _opens(r):
            untied = False
        if content:
            kept.append({**r, "content": content})
    opens = [i for i, r in enumerate(kept) if _opens(r)]
    unanswered = {
        j
        for i, after in zip(opens, opens[1:], strict=False)
        if not any(r["role"] == "assistant" for r in kept[i:after])
        for j in (i, i + 1)  # its draft state is stored right after it
    }
    return [
        {"role": r["role"], "content": r["content"]}
        for i, r in enumerate(kept)
        if i not in unanswered
    ]


def _fresh(usage: Doc) -> int:
    """What the budget counts of a call."""
    return (
        usage["input_tokens"]
        + (usage.get("cache_creation_input_tokens") or 0)
        + usage["output_tokens"]
    )


def _echo(content: list[Any]) -> list[Doc]:
    """A reply as the next call sends it back: unchanged, except after a fallback mid-reply, where
    the declined model's thinking, our tools' calls and searches without a result before the last
    `fallback` block go, as the API asks. The rest, `fallback` blocks included, stays in place."""
    blocks = [b.to_dict(mode="json") for b in content]
    cut = max((i for i, b in enumerate(blocks) if b["type"] == "fallback"), default=0)
    ran = {b["tool_use_id"] for b in blocks if b["type"] == "tool_search_tool_result"}
    stay = ("text", "fallback", "tool_search_tool_result")
    before = [
        b
        for b in blocks[:cut]
        if b["type"] in stay or (b["type"] == "server_tool_use" and b["id"] in ran)
    ]
    return before + blocks[cut:]


async def _run(
    ctx: ClientContext,
    owner: UUID,
    conversation: "Conversation",
    name: str,
    args: Any,
) -> Doc:
    request = conversation.request
    linked = UUID(request["id"]) if request else None
    try:
        return await tools.call(ctx, owner, name, args, conversation.id, linked)
    except Exception:  # Claude hears of it; an edit's transaction has left the draft as it was
        log.exception("agent tool failed", extra={"client": ctx.client.slug, "op": name})
        return {"ok": False, "summary": f"{name} failed"}


def _size(request: Doc) -> int:
    """About how many tokens a request's prompt is. Counted here: the API's `count_tokens` refuses
    a request with tool search. A tool a search found isn't in it."""
    sent = [t for t in request["tools"] if not t.get("defer_loading")]
    return len(json.dumps([request["system"], sent, request["messages"]])) // CHARS


async def turn(
    client: Any,
    ctx: ClientContext,
    owner: UUID,
    conversation: Conversation,
    said: str,
    go_on: bool = False,
) -> AsyncIterator[Event]:
    """One turn: `said`, then calls and tool runs until the model is done, as events
    `text_delta {text}`, `retry {}` (drop the text this call streamed so far: it is asked again),
    `tool_call {name}`, `change {change_id, summary}`, `refusal {category}`, `error {message}`
    (where the owner may go on, also `go_on`: what the next message's `go_on` must be, true at the
    client's limit, which that passes once, and false after MAX_CALLS calls; and `answered`:
    whether a reply was stored, without which no later call sends `said`), always ending with
    `done {usage, budget}` (the turn's sums, and what the client used of its limit). `client` is
    an `anthropic.AsyncAnthropic`."""
    opening = [{"role": "user", "content": [{"type": "text", "text": said}]}, conversation.state]
    unsaved: list[Doc] = []
    total = dict.fromkeys(USAGE, 0)
    model = settings.agent_model()
    used, cached = 0, 0  # an owner's pause may outlive the cache
    limit, granted = settings.agent_max_tokens_per_client(), None
    begins, tab, me = len(conversation.rows), _tabs[ctx.client.id], conversation.id

    def tally(usage: Doc) -> Doc:
        """Counts a call's usage; stored, it also says what history the call was sent."""
        nonlocal used
        for k in USAGE:
            total[k] += usage.get(k) or 0
        used += _fresh(usage)
        tab.held[me] += _fresh(usage)
        kept = {"since": conversation.since, "cut": conversation.cut, "sent": _sent()}
        return usage | kept | ({"allowed": granted} if granted else {})

    async def save(rows: list[Doc]) -> None:
        async with tab.lock:
            await _append(ctx, me, len(conversation.rows), rows)
            tab.held[me] -= sum(_fresh(r["usage"]) for r in rows if r.get("usage"))
        conversation.rows.extend(rows)

    def stop(message: str, go_on: bool) -> Event:
        """An error the owner may go on from."""
        turn_rows = conversation.rows[begins:]
        answered = any(r["role"] == "assistant" and r["content"] is not None for r in turn_rows)
        return "error", {"message": message, "go_on": go_on, "answered": answered}

    try:
        await save(opening)  # the dock reads it back however the turn ends
        for calls in count():
            if calls == MAX_CALLS:
                yield stop(MANY_CALLS, False)
                break
            request = {
                "model": model,
                "system": system(),
                "tools": tool_list(),
                "messages": _messages(
                    conversation.rows + unsaved, conversation.since, conversation.cut
                ),
            }
            size = _size(request)
            # what the turn's last call sent is cached; this one may write a whole reply
            most = size - cached + MAX_TOKENS
            async with tab.lock:
                stored, allowed = await _spent(ctx)
                used, limit = stored + tab.held[me], max(limit, allowed)
                needs = stored + tab.held.total() + most
                if needs > limit and go_on:
                    limit = granted = needs + settings.agent_max_tokens_per_client()
                    go_on = False  # one yes allows as much again once
                if fits := needs <= limit:
                    tab.held[me] += most
            if not fits:
                yield stop(OVER_BUDGET, True)
                break
            reply = None
            for attempt in range(1 + JSON_RETRIES):
                if attempt:
                    yield "retry", {}
                started = False
                try:
                    async with client.beta.messages.stream(
                        **request,
                        max_tokens=MAX_TOKENS,
                        tool_choice={"type": "auto"},
                        output_config={"effort": EFFORT[conversation.mode]},
                        cache_control={"type": "ephemeral"},
                        betas=BETAS,
                        fallbacks="default",
                    ) as stream:
                        async for event in stream:
                            started = started or event.type == "message_start"
                            if event.type == "text":
                                yield "text_delta", {"text": event.text}
                        reply = await stream.get_final_message()
                    break
                except ValueError:  # a tool input the SDK couldn't parse at all: ask again
                    log.warning("agent reply unparseable", extra={"client": ctx.client.slug})
                finally:
                    # it read and wrote all the same: its usage is stored. A call that never
                    # started (no connection, a 429, a 529) used nothing
                    if reply is None and started:
                        cut = stream.current_message_snapshot.usage.to_dict(mode="json")
                        unsaved.append({"role": "assistant", "content": None, "usage": tally(cut)})
            if reply is None:
                yield "error", {"message": "The model's replies couldn't be read. Try again."}
                break

            usage, cached = tally(reply.usage.to_dict(mode="json")), size
            tab.held[me] -= most  # its usage is held now
            fallback = any(i.type == "fallback_message" for i in reply.usage.iterations or [])
            noted = {k: usage.get(k) for k in USAGE}
            noted |= {"fallback": fallback, "stop_reason": reply.stop_reason}
            log.info("agent call", extra={"client": ctx.client.slug, "usage": noted})

            content = _echo(reply.content)
            # nothing of it is applied; an empty reply can't be sent back either
            cut_short = reply.stop_reason in ("max_tokens", "model_context_window_exceeded")
            empty = all(b["type"] == "fallback" for b in content)
            if reply.stop_reason == "refusal" or cut_short or empty:
                details = reply.stop_details
                category = details.category if details else None
                # why it stopped stays with its usage, so the dock can show a refusal again (#41)
                why = {"stop_reason": reply.stop_reason, "category": category}
                await save([{"role": "assistant", "content": None, "usage": usage | why}])
                if cut_short:
                    yield "error", {"message": CUT_OFF}
                elif reply.stop_reason == "refusal":
                    yield "refusal", {"category": category}
                break
            unsaved.append({"role": "assistant", "content": content, "usage": usage})
            uses = [b for b in content if b["type"] == "tool_use"]
            if reply.stop_reason == "pause_turn":  # tool search paused: sent back, it goes on
                continue
            if not uses:
                await save(unsaved)
                unsaved = []
                break
            results, ours, latest = [], set(), None
            for block in uses:
                yield "tool_call", {"name": block["name"]}
                args = block["input"]
                # a reply's edits all name the sha it read: each runs on the one the edit before
                # it left (a person's edit in between still makes it stale)
                if latest and isinstance(args, dict) and args.get("draft_sha256") in ours:
                    args = {**args, "draft_sha256": latest}
                result = await _run(ctx, owner, conversation, block["name"], args)
                if "change_id" in result:
                    yield "change", {"change_id": result["change_id"], "summary": result["summary"]}
                    latest = result["draft_sha256"]
                    ours |= {args["draft_sha256"], latest}
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block["id"],
                        "content": json.dumps(result),
                        "is_error": not result["ok"],
                    }
                )
            await save([*unsaved, {"role": "user", "content": results}])
            unsaved = []
    except anthropic.APIError as e:  # the SDK has already retried 429s, 5xx and lost connections
        log.exception("agent call failed", extra={"client": ctx.client.slug})
        yield "error", {"message": _api_failure(e)}
    except Exception:  # the vault, say: the stream still ends with an error and done
        log.exception("agent turn failed", extra={"client": ctx.client.slug})
        yield "error", {"message": FAILED}
    finally:
        # each call the turn didn't store keeps its usage alone (a reply can't replay without its
        # tool results), also when the console going away cancels the turn or closes it
        try:
            if left := [{**r, "content": None} for r in unsaved if r.get("usage")]:
                with anyio.CancelScope(shield=True):
                    await save(left)
        except Exception:  # the stream still ends with done
            log.exception("agent usage not stored", extra={"client": ctx.client.slug})
        finally:
            del tab.held[me]
    yield "done", {"usage": total, "budget": {"used": used, "limit": limit}}


def _api_failure(e: anthropic.APIError) -> str:
    """A 4xx but 429 refused the request itself, so sending it again won't help; anything else
    (no connection, 429, 5xx, overloaded, an error event mid-stream) may pass later."""
    status = e.status_code if isinstance(e, anthropic.APIStatusError) else None
    if status is not None and 400 <= status < 500 and status != 429:
        error = e.body.get("error") if isinstance(e.body, dict) else None
        reason = error.get("message") if isinstance(error, dict) else None
        return f"The request was refused: {reason or type(e).__name__}"
    return f"The model is unavailable ({type(e).__name__}). Try again."


# --- API: /owner/clients/{client_id}/agent ----------------------------------------------------


class ConversationIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    mode: Mode
    """`configure` sets a client up (effort high); `edit` changes it later (effort medium)."""
    change_request_id: UUID | None = None
    """Edit with assistant (#46): the client's open change request this conversation applies; it
    goes `in_review`, and the conversation's edits are linked to it."""


class ConversationOut(BaseModel):
    id: UUID
    owner_id: UUID
    mode: Mode
    started_at: datetime
    change_request_id: UUID | None = None


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)]
    go_on: bool = False
    """Go on past the client's token limit, which allows as many tokens again."""


class Said(BaseModel):
    kind: Literal["agent"]
    text: str


class Asked(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    kind: Literal["owner"]
    text: str
    unanswered: bool
    """An owner's message whose turn ended with no reply stored and no refusal (an API error, the
    budget, a reply cut off or dropped): no later call sends it, so the dock offers to send it
    again."""


class Chip(BaseModel):
    kind: Literal["change"]
    change_id: int
    summary: str


class Refused(BaseModel):
    kind: Literal["refusal"]
    category: str | None


class Usage(BaseModel):
    input_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int


class Transcript(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    entries: list[Asked | Said | Chip | Refused]
    """In order: the owner's and the agent's texts, each done edit's change chip, refusals."""
    usage: Usage
    """The conversation's sums, as `done {usage}` gives a turn's."""
    running: bool
    """Whether a turn is running in it: what it stores until it ends isn't here yet."""
    read_back: bool = False
    """The last reply read answers back and waits for a yes to them (issue 689)."""


def transcript(rows: list[Doc], changes: list[Doc], running: bool = False) -> Transcript:
    """A conversation's stored rows and its `changes` (oldest first) as the dock shows them (#41):
    what its turns streamed, less what wasn't kept (the text of a call that didn't finish, and
    errors). A turn the console left stops between
    its tool runs, before the reply and their results are stored, but its edits are done: their
    chips come from the change log, before the first row stored after them. An owner's message
    that nothing answered is flagged `unanswered`, but for a refused one (its refusal says why) and
    the running turn's."""
    blocks = [b for r in rows if r["role"] == "user" for b in r["content"]]
    opens = [i for i, r in enumerate(rows) if r["content"] is not None and _opens(r)]
    unanswered = {
        i
        for i, after in zip(opens, [*opens[1:], len(rows)], strict=False)  # none: nothing said yet
        if not (running and after == len(rows))
        and not any(
            r["role"] == "assistant"
            and (r["content"] is not None or (r.get("usage") or {}).get("stop_reason") == "refusal")
            for r in rows[i:after]
        )
    }
    shown = {
        json.loads(b["content"]).get("change_id") for b in blocks if b["type"] == "tool_result"
    }
    lost = [
        (c["at"], Chip(kind="change", change_id=c["id"], summary=c["summary"]))
        for c in changes
        if c["id"] not in shown
    ]
    entries: list[Asked | Said | Chip | Refused] = []
    total = dict.fromkeys(USAGE, 0)
    for n, r in enumerate(rows):
        while lost and lost[0][0] < r["at"]:
            entries.append(lost.pop(0)[1])
        usage = r.get("usage") or {}
        for k in USAGE:
            total[k] += usage.get(k) or 0
        if r["role"] == "user":
            for block in r["content"]:
                result = json.loads(block["content"]) if block["type"] == "tool_result" else {}
                if block["type"] == "text":
                    entries.append(
                        Asked(kind="owner", text=block["text"], unanswered=n in unanswered)
                    )
                elif "change_id" in result:
                    change = result["change_id"]
                    entries.append(Chip(kind="change", change_id=change, summary=result["summary"]))
        elif r["role"] == "assistant" and r["content"] is not None:
            said = "".join(b["text"] for b in r["content"] if b["type"] == "text")
            if said:
                entries.append(Said(kind="agent", text=said))
        elif usage.get("stop_reason") == "refusal":
            entries.append(Refused(kind="refusal", category=usage["category"]))
    entries += [chip for _, chip in lost]
    last = rows[opens[-1] :] if opens else []
    used = [b["name"] for r in last if r["role"] == "assistant" for b in r["content"] or []
            if b["type"] == "tool_use"]  # fmt: skip
    return Transcript(
        entries=entries,
        usage=Usage(**total),
        running=running,
        read_back=used[-1:] == ["read_back"],
    )


NO_KEY = (
    "The assistant isn't set up: the API has no Anthropic API key (ANTHROPIC_API_KEY). Set it,"
    " or connect your own Claude on AI assistants and work there."
)
OWN_CLAUDE = (
    "The assistant isn't set up here. Connect your own Claude on AI assistants and ask it there."
)


def anthropic_client(request: Request) -> anthropic.AsyncAnthropic:
    """The app's client (ANTHROPIC_API_KEY), made on first use; tests set a fake. 503 while the
    key is unset or not one (a key has no spaces; an `.env` comment read as the value has), since
    every call would then fail as a connection error."""
    if getattr(request.app.state, "anthropic", None) is None:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key or any(c.isspace() for c in key):
            raise ServiceUnavailable(NO_KEY)
        request.app.state.anthropic = anthropic.AsyncAnthropic(api_key=key)
    return request.app.state.anthropic


def admin_client(request: Request) -> anthropic.AsyncAnthropic:
    """`anthropic_client` for a client admin's assistants: without a key, the 503 sends them to
    their own Claude (`/app/mcp`) and doesn't name the server's settings."""
    try:
        return anthropic_client(request)
    except ServiceUnavailable:
        raise ServiceUnavailable(OWN_CLAUDE) from None


def control_plane(request: Request) -> PlatformRegistry:
    """The platform project, where change requests live (its engine made on first use)."""
    found: PlatformRegistry = request.app.state.platform
    return found


async def opened(
    conversation_id: UUID,
    ctx: OwnedClient,
    owner: OwnerCtx,
    platform: Annotated[PlatformRegistry | None, Depends(control_plane)] = None,
) -> AsyncIterator[Conversation]:
    """Given room, claimed, then loaded, before the stream starts, so a missing conversation (or
    another owner's) is a plain 404, and one with a turn running, or a client with too many, a
    plain 409; the room and the claim are held until the stream ends."""
    async with _room(ctx), _claimed(ctx, conversation_id):
        yield await load(ctx, conversation_id, owner.owner_id, platform)


routes = owner_router()
AGENT = "/clients/{client_id}/agent/conversations"


@routes.post(AGENT, status_code=201)
async def start_conversation(
    client_id: UUID, body: ConversationIn, ctx: OwnedClient, owner: OwnerCtx, request: Request
) -> ConversationOut:
    """A new conversation with the client's agent; with `change_request_id`, one applying that
    request (404 for another client's, 409 for one already decided)."""
    if body.change_request_id is None:
        return ConversationOut(**await _create(ctx, owner.owner_id, body.mode))
    # the request goes in_review only if the conversation is stored too
    async with request.app.state.platform.engine().begin() as conn:
        kept = await cr_review.start_review(conn, ctx.client.id, body.change_request_id)
        return ConversationOut(**await _create(ctx, owner.owner_id, body.mode, kept))


@routes.get(AGENT)
async def list_conversations(
    client_id: UUID, ctx: OwnedClient, owner: OwnerCtx
) -> list[ConversationOut]:
    """The calling owner's conversations with the client's agent, newest first (at most 100)."""
    return [ConversationOut(**c) for c in await _mine(ctx, owner.owner_id)]


@routes.get(AGENT + "/{conversation_id}")
async def get_conversation(
    client_id: UUID, conversation_id: UUID, ctx: OwnedClient, owner: OwnerCtx
) -> Transcript:
    """What the dock shows of a conversation, from its stored rows and the change log; 404 for
    another owner's. A stream that dropped can't be resumed (the turn stops, its done edits stay),
    so the dock reads the conversation again here, until `running` is false: a stopping turn
    still stores what it kept, and lets go after."""
    # before the rows: a turn that had let go by then has stored all it keeps
    running = await _busy(ctx, conversation_id)
    _, rows = await _stored(ctx, conversation_id, owner.owner_id)
    return transcript(rows, await _changes(ctx, conversation_id), running)


@routes.post(AGENT + "/{conversation_id}/messages", response_class=EventSourceResponse)
async def send_message(
    client_id: UUID,
    body: MessageIn,
    conversation: Annotated[Conversation, Depends(opened)],
    ctx: OwnedClient,
    owner: OwnerCtx,
    client: Annotated[anthropic.AsyncAnthropic, Depends(anthropic_client)],
    request: Request,
) -> AsyncIterable[ServerSentEvent]:
    """One turn, streamed: `text_delta {text}`, `retry {}` (drop the text this call streamed so
    far), `tool_call {name}`, `change {change_id, summary}`, `refusal {category}` and
    `error {message, go_on?, answered?}` events, then `done {usage, budget}`."""
    # a copy sharing the engines (never closed): the owner's agent may read other clients' releases
    sources = PlatformSources(request.app.state.resolver, request.app.state.platform)
    ctx = replace(ctx, sources=sources)
    async for name, data in turn(client, ctx, owner.owner_id, conversation, body.text, body.go_on):
        yield ServerSentEvent(event=name, data=data)

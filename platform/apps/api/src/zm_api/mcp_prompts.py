"""MCP prompts (#353): the build procedure as a prompt an outside assistant can start from.

`/mcp` (a platform owner) offers `build_client` and `change_flow`; `/app/mcp` (a client admin)
offers `change_flow` without a client. Both ask `next_steps` where the draft is, so what to do is
the tools' answer, the same on every surface, and the same `build_client` starts a setup and resumes
it (issue 689)."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import mcp_types as types
from mcp.shared.exceptions import MCPError

from zm_api import procedure
from zm_schema.session import ROUNDS


@dataclass(frozen=True)
class Prompt:
    description: str
    args: tuple[tuple[str, str, bool], ...]
    """(name, description, required)."""
    text: Callable[[dict[str, str]], str]


_CLIENT = ("client", "The client's name, its slug or its `id`.", True)
_ANY_CLIENT = (
    _CLIENT[0],
    "The client's name, its slug or its `id`; without one you hear which are being set up.",
    False,
)


def _which(asked: str, clients: Sequence[Mapping[str, Any]]) -> str:
    """The client an owner named, in words for the prompt (issue 689): nobody knows an id by heart.
    Two of one name are both offered, and one that isn't there is said."""
    want = asked.strip().casefold()
    hits = [c for c in clients if str(c["id"]).casefold() == want]
    hits = hits or [
        c for c in clients if want in (str(c["slug"]).casefold(), str(c["name"]).strip().casefold())
    ]

    def listed(found: Sequence[Mapping[str, Any]]) -> str:
        return "; ".join(f"{c['name']} (`{c['slug']}`, `{c['id']}`)" for c in found)

    if want and len(hits) == 1:
        return f" for {hits[0]['name']}: pass `{hits[0]['id']}` as `client_id` to every tool"
    if hits:
        return f". More than one client is called '{asked}': {listed(hits)}. Ask which one first"
    setting = [c for c in clients if c.get("stage") != "live"]
    some = f"Those being set up: {listed(setting)}" if setting else "None is being set up now"
    return f". {f"No client is called '{asked}'. " if want else ''}{some}. Ask which one first"


def _for_client(args: dict[str, str]) -> str:
    return args.get("which", "")


def _build_client(args: dict[str, str]) -> str:
    brief = args.get("brief", "").strip()
    rounds = ", ".join(title.lower() for title in ROUNDS.values())
    return (
        f"Set a client up{_for_client(args)}.\n\n"
        "Call `next_steps` and follow its `card`: it says where the setup is, whether it starts now"
        f" or was begun before. The rounds are: {rounds}. What each answer becomes is in the"
        f" procedure (`get_procedure`, version {procedure.version()}).\n"
        "Say first where the setup is and what was said and isn't agreed yet, then ask one thing."
        " Go on until `session.part` is null, then until `phase` is null. Never publish or release:"
        " a person does that in the owner console."
        + (f"\n\nThe owner's brief, to hold against every round:\n{brief}" if brief else "")
    )


def _change_flow(args: dict[str, str]) -> str:
    change = args.get("change", "").strip()
    return (
        f"Make a change to the workflow{_for_client(args)}.\n\n"
        "1. Call `next_steps` first, and ask the owner anything in its `ask`, at most five"
        " questions in a message.\n"
        "2. Make the change asked for and nothing else.\n"
        "3. Call `next_steps` again, and close any error gap your change brought in."
        + (f"\n\nThe change:\n{change}" if change else "")
    )


_BRIEF = ("brief", "The client's process in the owner's words.", False)
_CHANGE = ("change", "What to change, in the owner's words.", True)

OWNER: dict[str, Prompt] = {
    "build_client": Prompt(
        "Set a client up, or go on where its setup was left: round by round, then prove, rehearse"
        " and release it.",
        (_ANY_CLIENT, _BRIEF),
        _build_client,
    ),
    "change_flow": Prompt(
        "Make one change to a client's draft, starting from next_steps.",
        (_CLIENT, _CHANGE),
        _change_flow,
    ),
}
CLIENT: dict[str, Prompt] = {
    "change_flow": Prompt(
        "Make one change to your company's workflow, starting from next_steps.",
        (_CHANGE,),
        _change_flow,
    ),
}


def handlers(
    prompts: dict[str, Prompt],
    clients: Callable[[Any], Awaitable[Sequence[Mapping[str, Any]]]] | None = None,
) -> tuple[
    Callable[[Any, Any], Awaitable[types.ListPromptsResult]],
    Callable[[Any, types.GetPromptRequestParams], Awaitable[types.GetPromptResult]],
]:
    """`on_list_prompts` and `on_get_prompt` for a `Server` offering `prompts`; `clients` reads
    those the caller may name."""

    async def on_list(_ctx: Any, _params: Any) -> types.ListPromptsResult:
        return types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name=name,
                    description=p.description,
                    arguments=[
                        types.PromptArgument(name=n, description=d, required=r)
                        for n, d, r in p.args
                    ],
                )
                for name, p in prompts.items()
            ]
        )

    async def on_get(ctx: Any, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        found = prompts.get(params.name)
        if found is None:
            raise MCPError(types.INVALID_PARAMS, f"No prompt {params.name}")
        args = {k: str(v) for k, v in (params.arguments or {}).items()}
        if old := args.pop("client_id", None):  # its name before a client could be named
            args.setdefault("client", old)
        if missing := [n for n, _, r in found.args if r and not args.get(n)]:
            raise MCPError(types.INVALID_PARAMS, f"{params.name} needs {', '.join(missing)}")
        if clients is not None and any(n == "client" for n, _, _ in found.args):
            args["which"] = _which(args.get("client", ""), await clients(ctx))
        message = types.PromptMessage(
            role="user", content=types.TextContent(type="text", text=found.text(args))
        )
        return types.GetPromptResult(description=found.description, messages=[message])

    return on_list, on_get

"""MCP prompts (#353): the build procedure as a prompt an outside assistant can start from.

`/mcp` (a platform owner) offers `build_client` and `change_flow`; `/app/mcp` (a client admin)
offers `change_flow` without `client_id`. Each starts with `next_steps`, so the procedure is the
tool's answer, the same on every surface, and not prose the model may skip."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import mcp_types as types
from mcp.shared.exceptions import MCPError


@dataclass(frozen=True)
class Prompt:
    description: str
    args: tuple[tuple[str, str, bool], ...]
    """(name, description, required)."""
    text: Callable[[dict[str, str]], str]


_CLIENT = ("client_id", "The client's `id`, from list_clients.", True)


def _for_client(args: dict[str, str]) -> str:
    client = args.get("client_id")
    return f" for client `{client}` (pass it as `client_id` to every tool)" if client else ""


def _build_client(args: dict[str, str]) -> str:
    brief = args.get("brief", "").strip()
    return (
        f"Build this client's draft{_for_client(args)}.\n\n"
        "1. Record the brief: hold the owner's words against each part of the brief (objects,"
        " actors, lifecycle, steps, data, approvals, conditions, repeats, time, automation, exits,"
        " telling, views) and call `set_brief` with one item per part: `answered` with their"
        " words, `not_needed`, or `open` with your question.\n"
        "2. Call `next_steps`. Ask everything in its `ask` in one message, and record each answer"
        " with `set_brief`.\n"
        "3. Work on its `phase`: close that phase's error gaps with the tool each gap names.\n"
        "4. Call `next_steps` again, and repeat until `phase` is null (no coverage error left).\n"
        "5. Prove it: `validate_draft`, `check_publish` and `simulate_case`, since Publish also"
        " checks the draft against earlier releases.\n"
        "6. Hand over with one line per change and anything still open. Never publish: a person"
        " does that in the owner console." + (f"\n\nThe owner's brief:\n{brief}" if brief else "")
    )


def _change_flow(args: dict[str, str]) -> str:
    change = args.get("change", "").strip()
    return (
        f"Make a change to the workflow{_for_client(args)}.\n\n"
        "1. Call `next_steps` first, and ask the owner anything in its `ask` in one message.\n"
        "2. Make the change asked for and nothing else.\n"
        "3. Call `next_steps` again, and close any error gap your change brought in."
        + (f"\n\nThe change:\n{change}" if change else "")
    )


_BRIEF = ("brief", "The client's process in the owner's words.", False)
_CHANGE = ("change", "What to change, in the owner's words.", True)

OWNER: dict[str, Prompt] = {
    "build_client": Prompt(
        "Build a client's draft from its brief: next_steps, ask its open questions in one"
        " message, close each phase's gaps, until nothing stops Publish.",
        (_CLIENT, _BRIEF),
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
) -> tuple[
    Callable[[Any, Any], Awaitable[types.ListPromptsResult]],
    Callable[[Any, types.GetPromptRequestParams], Awaitable[types.GetPromptResult]],
]:
    """`on_list_prompts` and `on_get_prompt` for a `Server` offering `prompts`."""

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

    async def on_get(_ctx: Any, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        found = prompts.get(params.name)
        if found is None:
            raise MCPError(types.INVALID_PARAMS, f"No prompt {params.name}")
        args = {k: str(v) for k, v in (params.arguments or {}).items()}
        if missing := [n for n, _, r in found.args if r and not args.get(n)]:
            raise MCPError(types.INVALID_PARAMS, f"{params.name} needs {', '.join(missing)}")
        message = types.PromptMessage(
            role="user", content=types.TextContent(type="text", text=found.text(args))
        )
        return types.GetPromptResult(description=found.description, messages=[message])

    return on_list, on_get

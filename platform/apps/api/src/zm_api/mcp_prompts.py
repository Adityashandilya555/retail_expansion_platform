"""MCP prompts (#353): the build procedure as a prompt an outside assistant can start from.

`/mcp` (a platform owner) offers `build_client` and `change_flow`; `/app/mcp` (a client admin)
offers `change_flow` without `client_id`. `build_client` starts with the one procedure document
(`zm_api.procedure`), and both ask `next_steps` where the draft is, so what to do is the tools'
answer, the same on every surface."""

from collections.abc import Awaitable, Callable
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


_CLIENT = ("client_id", "The client's `id`, from list_clients.", True)


def _for_client(args: dict[str, str]) -> str:
    client = args.get("client_id")
    return f" for client `{client}` (pass it as `client_id` to every tool)" if client else ""


def _build_client(args: dict[str, str]) -> str:
    brief = args.get("brief", "").strip()
    parts = ", ".join(title.lower() for title in ROUNDS.values())
    return (
        f"Set this client up{_for_client(args)}, from its central object to Release.\n\n"
        "1. Read the procedure with `get_procedure` (version"
        f" {procedure.version()}): it says what to ask and what each answer becomes.\n"
        "2. Call `next_steps`. `session.part` is the round to work on; they go in this order:"
        f" {parts}.\n"
        "3. Hold what the owner has said against the round. Ask what is left of `session.ask` in"
        " one message, each question with its default, and a department's `rows` as a table; read"
        " the answers back in plain words; then save them in one `apply_batch`, with its"
        " `set_brief` items.\n"
        "4. Call `next_steps` again, and repeat until `session.part` is null. After a refresh, go"
        " on from the round it names.\n"
        "5. Close the gaps of its `phase` with the tool each names, until `phase` is null (nothing"
        " stops Publish).\n"
        "   Before the proof, tell the owner one normal case and one with a no, from"
        " `explain_flow`, and save their yes as `told_case`.\n"
        "6. Prove it: `validate_draft`, `check_publish`, and every script `next_steps` gives, with"
        " `simulate_case` or `test_rule_table`.\n"
        "7. Rehearse: ask the owner to publish it in the owner console and try it with test users."
        " Fix what they find and prove it again.\n"
        "8. Release: name what still stops it (`stops: release`) and close what you can. Hand over"
        " with what was built, the defaults taken and what is left for later. Never publish or"
        " release: a person does that in the owner console."
        + (f"\n\nThe owner's brief:\n{brief}" if brief else "")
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
        "Set a client up part by part, from its central object to Release: ask each part's"
        " questions in one message, save it in one batch, then prove, rehearse and release it.",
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

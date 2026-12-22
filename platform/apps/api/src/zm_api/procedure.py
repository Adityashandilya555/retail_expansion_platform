"""The guided setup procedure (issue 229): one document, `agent/prompts/procedure.md`.

Every assistant reads the same text: the `get_procedure` tool (the dock's agent and any MCP client),
and the `zm://procedure` resource for a client that reads resources. The first results of a session
name it with its version, so a session knows which text it follows, and that it changed."""

import hashlib
from functools import cache
from pathlib import Path

PATH = Path(__file__).parent / "agent" / "prompts" / "procedure.md"
URI = "zm://procedure"
TOOL = "get_procedure"


@cache
def text() -> str:
    return PATH.read_text().strip()


@cache
def version() -> str:
    """Of the text itself, so an edit can't forget to change it."""
    return hashlib.sha256(text().encode()).hexdigest()[:8]


def named() -> dict[str, str]:
    """What a tool's result says of it."""
    return {
        "version": version(),
        "tool": TOOL,
        "resource": URI,
        "when": "read it before you set a client up, and again when the version changes",
    }

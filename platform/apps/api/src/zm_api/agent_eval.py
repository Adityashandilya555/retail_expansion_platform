"""`zm-agent-eval` (S2-17, #48): owner requests run against a local stack, each draft graded.

Each case (`apps/api/tests/agent_eval/cases/NN-<slug>.yaml`) starts the client's draft from a
template or a fixture, sends its owner turns to an agent, then checks the draft, the change log
since the start and the last reply. Two drivers:

- `dock` (the default, and CI's `.github/workflows/zm-agent-eval.yml`): the dock's own agent loop
  (`agent.loop`, S2-05) in this process, on the client's registered vault, with its prompt, tools,
  model (AGENT_MODEL), effort, caching and budget, called with ANTHROPIC_API_KEY. Each case is a
  new conversation in the case's `mode`; its cost is the loop's usage at list prices (`PRICES`).
- `claude-code`: Claude Code (`claude -p`, the person's own Claude plan) with only the local
  API's `/mcp` server (#179) as tools. Built-in tools, settings, plugins and other MCP servers are
  off, so the model can touch nothing but the draft; its cost is what Claude Code reports.

Local only: the vault must be on this machine (the draft is reset with SQL). The draft (and its
template) is put back as it was once the run ends; the run's changes and conversations stay in
the vault, whose change log and conversations only take inserts.

    scripts/local-run.sh --setup                          # pilot-local registered, draft seeded
    ANTHROPIC_API_KEY=… uv run zm-agent-eval [--only 07 12 ...] [--update-baseline]
    # or on a Claude plan, with the API on :8000:
    uv run zm-api owners token --email owner@local.demo   # once; export it as ZM_EVAL_TOKEN
    uv run zm-agent-eval --driver claude-code [--client qsr-local]

It prints and writes (`agent-eval-report.md`, and `$GITHUB_STEP_SUMMARY` in a GitHub job) the
pass rate, cost and tokens, and exits 1 below `PASS_RATE`, or when a case in the baseline fails
twice in a row (a regression).

A case:

    id: 07-flow-add-stage        # the file name without .yaml
    area: flow                   # org, flow, approvals, forms, ui, templates,
                                 # change_requests or limits
    mode: configure              # or edit: the dock's mode the request belongs to, a label only
                                 # (/mcp has no modes, so both run the same way)
    start: {template: matrix-retail}    # or {fixture: fixtures/<name>.json}, beside the case
    turns: ["the owner's first message", "their reply, if any"]
    expect:                      # every check must hold
      - {path: "org.departments[key=legal].levels[]", count: 3}
      - {path: "_tasks[_chain~legal:2]._form_fields[_new=true][type=document]", min: 1}
      - {valid: true}            # the draft passes schema validation
      - {reply: "(?i)publish"}   # the last reply matches (reply_not: must not)
    forbid: [remove_task]        # no change logged by these tools
    unchanged: true              # no change at all

A `path` picks values: `a.b` walks keys, `*` takes every value, `[]` every element of a list and
`[k=v]`, `[k~regex]` (case-insensitive, any element when `k` is a list; no brackets in the regex)
the elements that match; `&` joins conditions, `k` may be dotted. Besides the draft's own keys
there are `_tasks` (every task, with `_flow`, `_stage`, `_chain` as `dept:level` strings and
`_form_fields`), `_fields` (each field with its `key` and `_new`, true when the start draft didn't
have it) and `_blocks` (`page`, `region`, `block`, `props`). A check takes `count`, `min`, `max`,
`equals` (the matches, or the one match), `contains` (a match equals it) or `absent: true`; with
none, at least one match. `valid` and `absent` take only `true`.
"""

import argparse
import asyncio
import copy
import json
import os
import re
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import anthropic
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import settings, templates
from zm_api.agent import loop, tools
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.drafts import validate
from zm_api.sources import PlatformSources
from zm_schema import approvals as policy
from zm_schema import flat_stages
from zm_schema.blocks import tasks_in

Doc = dict[str, Any]
CASES = Path(__file__).parents[2] / "tests" / "agent_eval" / "cases"
PASS_RATE = 0.9
SERVER = "zmatrix"
AREAS = {"org", "flow", "approvals", "forms", "ui", "templates", "change_requests", "limits"}
CHECKS = {"path", "valid", "reply", "reply_not"}
OPS = {"count", "min", "max", "equals", "contains", "absent"}
LOCAL = {"localhost", "127.0.0.1", "::1"}
LOCAL_VAULTS = {  # each local client's vault, as scripts/reset_local.py has them
    "pilot-local": "postgresql://postgres:postgres@localhost:54322/postgres",
    "qsr-local": "postgresql://postgres:postgres@localhost:"
    f"{os.environ.get('PG_ISO_PORT', '5434')}/postgres",
}
TIMEOUT = 15 * 60  # seconds per turn
REPORT = "agent-eval-report.md"  # in the folder it runs in
DRIVERS = ("dock", "claude-code")
# the report's token names, and the loop's usage keys (`done {usage}`) for each
USAGE = {
    "input": "input_tokens",
    "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_creation_input_tokens",
    "output": "output_tokens",
}
# list prices, USD per million tokens (cache writes at the 5-minute TTL the loop uses: 1.25x input)
PRICES: dict[str, dict[str, float]] = {
    "claude-opus-5-5": {"input": 4.0, "cache_write": 5.0, "cache_read": 0.2, "output": 20.0},
}
# the dock's conversations are an owner's: the eval's own, a fixed id no person has
EVAL_OWNER = uuid.uuid5(uuid.NAMESPACE_URL, "zm-agent-eval")


# --- cases ---------------------------------------------------------------------------------------


@dataclass
class Case:
    id: str
    area: str
    mode: str
    start: Doc
    turns: list[str]
    expect: list[Doc] = field(default_factory=list)
    forbid: list[str] = field(default_factory=list)
    unchanged: bool = False
    folder: Path = CASES
    """Where its file is: a fixture is found beside it."""


def load_case(path: Path) -> Case:
    raw = yaml.safe_load(path.read_text())
    case = Case(**raw, folder=path.parent)
    where = path.name
    assert case.id == path.stem, f"{where}: id must be the file name"
    assert case.area in AREAS, f"{where}: area {case.area!r}"
    assert case.mode in ("configure", "edit"), f"{where}: mode {case.mode!r}"
    assert case.turns and all(isinstance(t, str) and t.strip() for t in case.turns), where
    assert set(case.start) in ({"template"}, {"fixture"}), f"{where}: start"
    if "template" in case.start:
        keys = {t.key for t in templates.load_templates()}
        assert case.start["template"] in keys, f"{where}: no template {case.start['template']}"
    else:
        assert (case.folder / case.start["fixture"]).is_file(), f"{where}: no such fixture"
    assert not set(case.forbid) - set(tools.TOOLS), f"{where}: forbid names no tool"
    assert case.expect or case.forbid or case.unchanged, f"{where}: checks nothing"
    for check in case.expect:
        kind = set(check) & CHECKS
        assert len(kind) == 1, f"{where}: {check}"
        assert not set(check) - CHECKS - OPS, f"{where}: {check}"
        for key in ("valid", "absent"):  # `false` would read as a check and check nothing
            assert check.get(key, True) is True, f"{where}: {key} takes only true"
        if "path" in check:
            select({}, check["path"])  # parses, its filters too
        for key in ("reply", "reply_not"):
            if key in check:
                re.compile(check[key])
    return case


def load_cases(folder: Path = CASES) -> list[Case]:
    return [load_case(p) for p in sorted(folder.glob("*.yaml"))]


def start_doc(case: Case) -> Doc:
    if "template" in case.start:
        found = {t.key: t.workflow for t in templates.load_templates()}
        return copy.deepcopy(found[case.start["template"]])
    return json.loads((case.folder / case.start["fixture"]).read_text())


# --- paths ---------------------------------------------------------------------------------------

_SEGMENT = re.compile(r"\[([^\]]*)\]|([^.\[\]]+)")
# a name, its filters, then `.` before each next name: one way to match, so no backtracking
_PATH = re.compile(r"[^.\[\]]+(?:\[[^\]]*\])*(?:\.[^.\[\]]+(?:\[[^\]]*\])*)*")


def _get(value: Any, dotted: str) -> Any:
    for key in dotted.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _condition(condition: str) -> tuple[str, str, str]:
    """`k=v` or `k~regex` as its key, op and value; ValueError (re.error) for anything else."""
    found = re.fullmatch(r"([^=~]+)([=~])(.*)", condition.strip())
    if found is None:
        raise ValueError(f"bad filter {condition!r}")
    key, op, want = found.groups()
    if op == "~":
        re.compile(want)
    return key.strip(), op, want


def _holds(item: Any, condition: str) -> bool:
    key, op, want = _condition(condition)
    got = _get(item, key)
    values = got if isinstance(got, list) else [got]
    if op == "=":
        return any(_text(v) == want for v in values)
    return any(v is not None and re.search(want, _text(v), re.I) for v in values)


def _text(value: Any) -> str:
    return json.dumps(value) if isinstance(value, bool) else str(value)


def select(root: Any, path: str) -> list[Any]:
    """The values `path` picks in `root` (the module's docstring has the syntax)."""
    if not _PATH.fullmatch(path):
        raise ValueError(f"bad path {path!r}")
    for condition, _ in _SEGMENT.findall(path):  # every filter, even one no element reaches
        for c in condition.split("&") if condition else []:
            _condition(c)
    items = [root]
    for condition, key in _SEGMENT.findall(path):
        if key:
            items = [
                v
                for it in items
                for v in (
                    (
                        list(it.values())
                        if isinstance(it, dict)
                        else it
                        if isinstance(it, list)
                        else []
                    )
                    if key == "*"
                    else ([it[key]] if isinstance(it, dict) and key in it else [])
                )
            ]
        else:
            items = [v for it in items for v in (it if isinstance(it, list) else [it])]
            if condition:
                items = [v for v in items if all(_holds(v, c) for c in condition.split("&"))]
    return items


def view(doc: Doc, start: Doc) -> Doc:
    """`doc` with the derived keys a path can read (`_tasks`, `_fields`, `_blocks`)."""
    fields = [
        {**f, "key": k, "_new": k not in start.get("fields", {})}
        for k, f in doc.get("fields", {}).items()
    ]
    by_key = {f["key"]: f for f in fields}
    placed: dict[str, list[Doc]] = {}
    for name, form in doc.get("forms", {}).items():
        keys = [
            c.get("field") for s in form.get("sections", []) for r in s.get("rows", []) for c in r
        ]
        placed[name] = [by_key[k] for k in dict.fromkeys(keys) if k in by_key]
    found = []
    for flow in doc.get("flows", []):
        for stage in flat_stages(doc, flow):
            for task in tasks_in(stage.get("tasks")):
                chain = (task.get("approval") or {}).get("chain", [])
                found.append(
                    {
                        **task,
                        "_flow": flow.get("key"),
                        "_stage": stage.get("key"),
                        "_chain": [
                            f"{a.get('department')}:{a.get('level')}"
                            for a in map(policy.approver, chain)
                        ],
                        "_form_fields": placed.get(task.get("form") or "", []),
                    }
                )
    blocks = [
        {"page": p.get("key"), "region": r, "block": b.get("block"), "props": b.get("props", {})}
        for p in doc.get("apps", {}).get("pages", [])
        for r, placed_blocks in p.get("regions", {}).items()
        for b in placed_blocks
    ]
    return {**doc, "_tasks": found, "_fields": fields, "_blocks": blocks}


# --- grading -------------------------------------------------------------------------------------


@dataclass
class Outcome:
    doc: Doc
    tools: list[str]  # the tools of the changes logged since the start, oldest first
    reply: str


def _check_path(check: Doc, found: list[Any]) -> str | None:
    n = len(found)
    if "count" in check and n != check["count"]:
        return f"{n} matches, want {check['count']}"
    if "min" in check and n < check["min"]:
        return f"{n} matches, want at least {check['min']}"
    if "max" in check and n > check["max"]:
        return f"{n} matches, want at most {check['max']}"
    if check.get("absent") and n:
        return f"{n} matches, want none"
    if "equals" in check:
        got = found[0] if len(found) == 1 else found
        if got != check["equals"]:
            return f"got {json.dumps(got)[:200]}"
    if "contains" in check and check["contains"] not in found:
        return f"none equals {json.dumps(check['contains'])}"
    if not set(check) & OPS and not n:
        return "no match"
    return None


def grade(case: Case, start: Doc, outcome: Outcome) -> list[str]:
    """Why `outcome` fails `case`; empty when it passes."""
    failures = []
    seen = view(outcome.doc, start)
    for check in case.expect:
        why = None
        if "path" in check:
            why = _check_path(check, select(seen, check["path"]))
            label = check["path"]
        elif "valid" in check:
            errors = validate(outcome.doc)
            why = f"{len(errors)} errors: {errors[0].message}" if errors else None
            label = "valid"
        elif "reply" in check:
            why = None if re.search(check["reply"], outcome.reply) else "reply doesn't match"
            label = f"reply ~ {check['reply']}"
        else:
            why = "reply matches" if re.search(check["reply_not"], outcome.reply) else None
            label = f"reply !~ {check['reply_not']}"
        if why:
            failures.append(f"{label}: {why}")
    if used := sorted(set(outcome.tools) & set(case.forbid)):
        failures.append(f"forbidden tools used: {', '.join(used)}")
    if case.unchanged and (outcome.tools or outcome.doc != start):
        failures.append(f"changed the draft ({len(outcome.tools)} changes)")
    return failures


# --- the run -------------------------------------------------------------------------------------


@dataclass
class Result:
    case: Case
    failures: list[str]
    cost: float = 0.0
    tokens: Doc = field(default_factory=dict)
    error: str | None = None

    @property
    def passed(self) -> bool:
        return not self.failures and self.error is None


class Vault:
    """The client's draft and change log, straight in its (local) vault."""

    def __init__(self, dsn: str) -> None:
        host = urlsplit(dsn).hostname
        if host not in LOCAL:
            raise SystemExit(f"zm-agent-eval resets the draft: the vault must be local, not {host}")
        self.engine = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://", 1))

    async def saved(self) -> tuple[str, str | None]:
        """The draft and its template as they are, for `restore` once the run ends."""
        async with self.engine.connect() as conn:
            row = await conn.execute(
                text("select workflow::text, template_key from app.drafts where id = 1")
            )
            found = row.one_or_none()
        if found is None:  # `reset` would change nothing, and the run would grade nothing
            raise SystemExit(
                "zm-agent-eval: the client has no draft yet:"
                " uv run zm-api drafts seed --client <slug> --template matrix-retail"
            )
        return found[0], found[1]

    async def restore(self, saved: tuple[str, str | None]) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "update app.drafts set workflow = cast(:w as jsonb), template_key = :t,"
                    " updated_at = now() where id = 1"
                ),
                {"w": saved[0], "t": saved[1]},
            )

    async def close(self) -> None:
        await self.engine.dispose()

    async def reset(self, doc: Doc) -> int:
        """Set the draft to `doc`; the last change's id, to read the run's changes after."""
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "update app.drafts set workflow = cast(:w as jsonb), updated_at = now()"
                    " where id = 1"
                ),
                {"w": json.dumps(doc)},
            )
            last = await conn.execute(text("select coalesce(max(id), 0) from app.draft_changes"))
            return int(last.scalar_one())

    async def read(self, after: int) -> tuple[Doc, list[str]]:
        async with self.engine.connect() as conn:
            doc = (
                await conn.execute(text("select workflow from app.drafts where id = 1"))
            ).scalar_one()
            rows = await conn.execute(
                text("select tool from app.draft_changes where id > :a order by id"), {"a": after}
            )
            return doc, [t.split(":", 1)[-1] for t in rows.scalars()]


class Claude:
    """`claude -p` with the zm MCP server as its only tools."""

    def __init__(self, api: str, token: str, model: str, workdir: Path) -> None:
        self.model, self.workdir = model, workdir
        config = {
            "mcpServers": {
                SERVER: {
                    "type": "http",
                    "url": f"{api.rstrip('/')}/mcp",
                    "headers": {"Authorization": f"Bearer {token}"},
                }
            }
        }
        self.config = workdir / "mcp.json"
        self.config.write_text(json.dumps(config))  # a file, so the token stays out of `ps`
        self.config.chmod(0o600)

    def command(self, prompt: str, session: str | None) -> list[str]:
        return [
            "claude", "-p", prompt,
            "--output-format", "json",
            "--model", self.model,
            "--mcp-config", str(self.config), "--strict-mcp-config",
            "--tools", "",  # no built-in tool: no shell, no files
            "--setting-sources", "",  # no settings, hooks or plugins of the person's
            "--allowedTools", f"mcp__{SERVER}",
            *(["--resume", session] if session else []),
        ]  # fmt: skip

    async def say(self, prompt: str, session: str | None) -> Doc:
        proc = await asyncio.create_subprocess_exec(
            *self.command(prompt, session),
            cwd=self.workdir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
        except TimeoutError:
            proc.kill()
            raise RuntimeError(f"claude took over {TIMEOUT}s") from None
        if proc.returncode != 0 and not out:
            raise RuntimeError(f"claude exited {proc.returncode}: {err.decode()[-500:]}")
        return json.loads(out)


def opening(slug: str, said: str) -> str:
    return (
        f"You're working on the Z-Matrix client with slug `{slug}`: find its id with list_clients."
        f" The platform owner says:\n\n{said}"
    )


def _no_tokens() -> Doc:
    return dict.fromkeys(USAGE, 0)


@dataclass
class Talk:
    """What a driver got from a case's turns."""

    reply: str = ""
    """The last turn's answer."""
    cost: float = 0.0
    tokens: Doc = field(default_factory=_no_tokens)
    error: str | None = None
    """Why the turns stopped short: the case fails without grading."""


class Driver(Protocol):
    async def converse(self, case: Case, slug: str) -> Talk: ...


class ClaudeCode:
    """The `claude-code` driver: a case's turns as one Claude Code session, resumed each turn."""

    def __init__(self, claude: Claude) -> None:
        self.claude = claude

    async def converse(self, case: Case, slug: str) -> Talk:
        talk, session = Talk(), None
        try:
            for i, said in enumerate(case.turns):
                answer = await self.claude.say(opening(slug, said) if i == 0 else said, session)
                session, talk.reply = answer.get("session_id"), answer.get("result") or ""
                talk.cost += answer.get("total_cost_usd") or 0.0
                usage = answer.get("usage") or {}
                for name, key in USAGE.items():
                    talk.tokens[name] += usage.get(key) or 0
                if answer.get("is_error"):
                    talk.error = f"claude: {answer.get('subtype')} {talk.reply[:200]}"
                    break
        except (RuntimeError, json.JSONDecodeError) as e:
            talk.error = str(e)
        return talk


def price(model: str, tokens: Doc) -> float:
    """`tokens` at `model`'s list prices (`PRICES`), in USD; 0 for a model it doesn't list."""
    rates = PRICES.get(model, {})
    return sum((tokens.get(k) or 0) * rates.get(k, 0.0) for k in USAGE) / 1_000_000


class Dock:
    """The `dock` driver: the dock's agent loop (`agent.loop`, S2-05) in this process. Each case is
    a new conversation of the eval's owner in the case's mode; each turn is loaded and run as the
    dock's route runs it (`loop.load`, `loop.turn`), so the prompt, tools, model, effort, caching
    and budget are the dock's own. `client` is an `anthropic.AsyncAnthropic` (a fake in tests)."""

    def __init__(
        self,
        client: Any,
        ctx: ClientContext,
        platform: PlatformRegistry | None = None,
        owner: uuid.UUID = EVAL_OWNER,
    ) -> None:
        self.client, self.ctx, self.platform, self.owner = client, ctx, platform, owner

    async def converse(self, case: Case, slug: str) -> Talk:
        talk = Talk()
        try:
            started = await loop._create(self.ctx, self.owner, case.mode)
            for said in case.turns:
                await self._turn(started["id"], said, talk)
                if talk.error:
                    break
        except TimeoutError:
            talk.error = f"a turn took over {TIMEOUT}s"
        except Exception as e:  # the vault, say: this case fails, the run goes on
            talk.error = f"loop: {e!r}"
        talk.cost = price(settings.agent_model(), talk.tokens)
        return talk

    async def _turn(self, conversation_id: uuid.UUID, said: str, talk: Talk) -> None:
        """One turn: its answer (every call's text; a `retry` drops the text its call streamed
        so far), its usage added to the talk's, and an `error` or a `refusal` as the talk's
        error."""
        kept: list[str] = []
        call: list[str] = []
        async with asyncio.timeout(TIMEOUT):
            conversation = await loop.load(self.ctx, conversation_id, self.owner, self.platform)
            async for name, data in loop.turn(
                self.client, self.ctx, self.owner, conversation, said
            ):
                if name == "text_delta":
                    call.append(data["text"])
                elif name == "retry":
                    call = []
                elif name == "tool_call":  # the call that asked for it has finished
                    kept, call = kept + call, []
                elif name == "error":
                    talk.error = f"loop: {data['message']}"
                elif name == "refusal":
                    talk.error = f"refused ({data['category']})"
                elif name == "done":
                    for k, key in USAGE.items():
                        talk.tokens[k] += data["usage"].get(key) or 0
        talk.reply = "".join(kept + call)


async def run_case(case: Case, vault: Vault, driver: Driver, slug: str) -> Result:
    start = start_doc(case)
    after = await vault.reset(start)
    talk = await driver.converse(case, slug)
    if talk.error is not None:
        return Result(case, [], talk.cost, talk.tokens, error=talk.error)
    doc, used = await vault.read(after)
    try:
        failures = grade(case, start, Outcome(doc, used, talk.reply))
    except Exception as e:  # a draft of a shape the checks don't expect fails this case only
        return Result(case, [], talk.cost, talk.tokens, error=f"grading: {e!r}")
    return Result(case, failures, talk.cost, talk.tokens)


@asynccontextmanager
async def driver_for(args: argparse.Namespace, token: str | None) -> AsyncIterator[Driver]:
    """The run's driver (`args.driver`), closed when the run ends."""
    if args.driver == "claude-code":
        with tempfile.TemporaryDirectory() as workdir:
            yield ClaudeCode(Claude(args.api, token or "", args.model, Path(workdir)))
        return
    platform = PlatformRegistry()
    resolver = Resolver(platform)
    client = anthropic.AsyncAnthropic()  # ANTHROPIC_API_KEY, as the API's own
    try:
        ctx = await resolver.resolve(args.client)
        if ctx is None:
            raise SystemExit(
                f"zm-agent-eval: no client {args.client} in the registry:"
                " scripts/local-run.sh --setup"
            )
        # the loop edits the vault the registry names; the run resets and grades the local one
        if ctx.db.url.host not in LOCAL:
            raise SystemExit(f"zm-agent-eval: {args.client}'s vault must be local")
        # as the dock's route: the owner's tools may read other clients' releases
        yield Dock(client, replace(ctx, sources=PlatformSources(resolver, platform)), platform)
    finally:
        await client.close()
        await resolver.aclose()


CLAUDE_CODE_COST = (
    "Cost reported by Claude Code: ${cost:.2f} (API rates; on a Claude plan it counts against the"
    " plan's usage instead)."
)
DOCK_COST = "Cost: ${cost:.2f} ({model} list prices on the loop's usage)."


def summary(
    results: list[Result], regressions: list[str], cost_note: str = CLAUDE_CODE_COST
) -> str:
    """The report: the pass rate, the cost (`cost_note`, with `{cost}` and `{model}`), the tokens
    and each case's result, as Markdown (stdout, the report file, the GitHub job summary)."""
    passed = sum(r.passed for r in results)
    rate = passed / len(results) if results else 0.0
    cost = sum(r.cost for r in results)
    tokens = {k: sum(r.tokens.get(k, 0) for r in results) for k in USAGE}
    lines = [
        "## Agent eval (#48)",
        "",
        f"**{passed}/{len(results)} passed ({rate:.0%})**, threshold {PASS_RATE:.0%}. "
        + cost_note.format(cost=cost, model=settings.agent_model()),
        f"Tokens: {tokens['input']:,} input, {tokens['cache_read']:,} cache reads,"
        f" {tokens['cache_write']:,} cache writes, {tokens['output']:,} output.",
    ]
    if regressions:
        lines += ["", f"**Regressions** (in the baseline, failed twice): {', '.join(regressions)}"]
    lines += ["", "| Case | Area | Result | Cost | Why |", "|---|---|---|---|---|"]
    for r in results:
        why = r.error or "; ".join(r.failures)
        mark = "pass" if r.passed else "FAIL"
        lines.append(
            f"| {r.case.id} | {r.case.area} | {mark} | ${r.cost:.2f} | {why.replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"


async def run_all(
    cases: list[Case], baseline: set[str], args: argparse.Namespace, token: str | None
) -> tuple[list[Result], list[str]]:
    """Each case in turn; one in the baseline that fails runs once more (the model varies), and
    fails as a regression only if it fails again. The client's draft is put back as it was."""
    vault = Vault(LOCAL_VAULTS[args.client])
    results, regressions = [], []
    try:
        saved = await vault.saved()
        try:
            async with driver_for(args, token) as driver:
                for case in cases:
                    result = await run_case(case, vault, driver, args.client)
                    if not result.passed and case.id in baseline:
                        print(
                            f"{case.id}: failed, in the baseline: running it again",
                            file=sys.stderr,
                        )
                        again = await run_case(case, vault, driver, args.client)
                        again.cost += result.cost
                        for k, n in result.tokens.items():
                            again.tokens[k] = again.tokens.get(k, 0) + n
                        result = again
                        if not result.passed:
                            regressions.append(case.id)
                    print(f"{case.id}: {'pass' if result.passed else 'FAIL'}", file=sys.stderr)
                    results.append(result)
        finally:
            await vault.restore(saved)
    finally:
        await vault.close()
    return results, regressions


def run(args: argparse.Namespace) -> int:
    token = os.environ.get("ZM_EVAL_TOKEN")
    if args.driver == "claude-code" and not token:
        print(
            "zm-agent-eval: set ZM_EVAL_TOKEN (uv run zm-api owners token --email …)",
            file=sys.stderr,
        )
        return 2
    wanted = set(args.only)  # a case's number (07) or its whole id
    cases = [c for c in load_cases(args.cases) if not wanted or {c.id, c.id[:2]} & wanted]
    if unknown := wanted - {k for c in cases for k in (c.id, c.id[:2])}:
        print(f"zm-agent-eval: no case {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    baseline_path = args.cases.parent / "baseline.json"
    baseline = set(json.loads(baseline_path.read_text())) if baseline_path.exists() else set()
    results, regressions = asyncio.run(run_all(cases, baseline, args, token))
    report = summary(results, regressions, DOCK_COST if args.driver == "dock" else CLAUDE_CODE_COST)
    print(report)
    Path(REPORT).write_text(report)
    if job := os.environ.get("GITHUB_STEP_SUMMARY"):  # a GitHub Actions job's summary page
        with Path(job).open("a") as f:
            f.write(report)
    if args.update_baseline:
        kept = baseline - {r.case.id for r in results}  # cases this run didn't try stay listed
        passing = sorted(kept | {r.case.id for r in results if r.passed})
        baseline_path.write_text(json.dumps(passing, indent=2) + "\n")
    rate = sum(r.passed for r in results) / len(results) if results else 0.0
    return 1 if regressions or rate < PASS_RATE else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zm-agent-eval", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--driver",
        default="dock",
        choices=DRIVERS,
        help="dock: the dock's agent loop (ANTHROPIC_API_KEY); claude-code: Claude Code over /mcp",
    )
    parser.add_argument(
        "--api", default="http://localhost:8000", help="the local API (claude-code)"
    )
    parser.add_argument(
        "--client",
        default="pilot-local",
        choices=sorted(LOCAL_VAULTS),
        help="the local client; its vault comes with it",
    )
    parser.add_argument(
        "--model",
        default=settings.agent_model(),
        help="the model Claude Code uses (claude-code; the dock's loop uses AGENT_MODEL)",
    )
    parser.add_argument("--cases", type=Path, default=CASES, help="the folder of case files")
    parser.add_argument(
        "--only", nargs="*", default=[], help="only these cases, by number (07) or id"
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="list this run's passing cases in baseline.json",
    )
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())

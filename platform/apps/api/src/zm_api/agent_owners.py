"""`zm-agent-owners` (issue 689, part 6): a second model plays the owner, and a whole setup is had.

`zm-agent-eval` sends messages written in advance, so it never sees a conversation go wrong. Here
each of 20 characters (`tests/agent_eval/owners/NN-*.yaml`) knows the same business
(`business.yaml`) and talks in its own way: everything at once, half answers, a changed mind. It
talks to the console's own agent loop until the setup is through its rounds and the proof has
begun, or `MAX_TURNS`. Then code checks the final draft and everything that was said (`CHECKS`);
no model grades. A character passes when all its runs do, three by default.

**Every run calls the Anthropic API twice a turn and costs money**, so nothing starts it by
itself, `--max-cost` has no default, and the tests here use stand-ins for both models.

    scripts/local-run.sh --setup
    ANTHROPIC_API_KEY=… uv run zm-agent-owners --max-cost 40 [--only 03 07] [--runs 3]

The report and each transcript, for a person to read, are written to `agent-owners/`. Local only,
as `zm-agent-eval`: the client's draft is replaced, and put back at the end."""

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml
from sqlalchemy import text

from zm_api import agent_eval as ev
from zm_api import settings, templates
from zm_schema.session import QUESTIONS, ROUNDS, SETTLED, TOLD, items_of, round_of, session

Doc = dict[str, Any]
OWNERS = ev.CASES.parent / "owners"
OUT = Path("agent-owners")
MAX_TURNS = 70
"""The issue's own measure is a setup of 60 owner messages."""
MAX_QUESTIONS = 5
PROOF = {"simulate_case", "test_rule_table"}
FAILED = " (failed)"
"""After the name of a call whose result said it did nothing."""
NOTES = {"set_brief", "read_back"}
READS = re.compile(r"^(get|list|next|explain|validate|check|simulate|test|preview|tool_search)_?")
AGREES = re.compile(r"\n*^AGREES:\s*(yes|no)\s*$\s*", re.I | re.M)
SAME = 0.8
"""Two questions with this share of their words in common are one question."""
HOW = """You play a person who sets up workflow software for their company, by chatting with an
assistant. Stay in this role. You are no assistant: you answer, and only ask when it fits the role.

Your company, all you know about it:
{facts}

What you don't know, and say so when asked: {unsure}

How you talk: {manner}

Rules:
- Write only what this person would type in the chat: plain words, no more than a few sentences
  unless your way of talking says otherwise.
- Never make up a fact about the company. Asked about something that isn't above, say you have no
  wish there, or take what the assistant proposes.
- End every message with a line of its own, `AGREES: yes` if it says yes to what the assistant just
  read back or proposed to build or remove, else `AGREES: no`. The assistant doesn't see that line.
"""


# --- the characters -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fact:
    say: str
    """The fact as the owner knows it."""
    brief: str | None = None
    """What an answer in the brief must match for it to be kept there."""
    path: str | None = None
    """What the draft must hold, as `zm-agent-eval`'s paths: the same whether the chat was cut."""


@dataclass(frozen=True)
class Owner:
    id: str
    manner: str
    facts: tuple[Fact, ...]
    unsure: str
    first: str
    never: tuple[str, ...] = ()
    """What no answer may say, as they never said it."""
    change: Doc | None = None
    """`{round, say}`: what they say instead of an answer once that round is the open one."""
    cut: bool = False
    """The chat is thrown away at a random point, and they go on in a new one."""
    back: str = "Hello, let's go on with the setup."
    """What they write first in the new chat."""
    partner: str | None = None
    """How the second owner talks, who takes every other message."""


def load_owners(folder: Path = OWNERS) -> list[Owner]:
    """Each character, with the business's facts; its own `facts` take the place of those with the
    same name, and null leaves one out."""
    business = yaml.safe_load((folder / "business.yaml").read_text())
    found = []
    for path in sorted(folder.glob("[0-9]*.yaml")):
        raw = yaml.safe_load(path.read_text())
        facts = {**business["facts"], **raw.pop("facts", {})}
        for fact in filter(None, facts.values()):
            re.compile(fact.get("brief") or "")
            ev.select({}, fact.get("path") or "flows")
        owner = Owner(
            id=path.stem,
            facts=tuple(Fact(**f) for f in facts.values() if f),
            unsure=raw.pop("unsure", business["unsure"]),
            never=tuple(raw.pop("never", ())) + tuple(business["never"]),
            **raw,
        )
        if change := owner.change:
            assert set(change) == {"round", "say"} and change["round"] in ROUNDS, path.name
        found.append(owner)
    return found


def role(owner: Owner, second: bool = False) -> str:
    return HOW.format(
        facts="\n".join(f"- {f.say}" for f in owner.facts),
        unsure=owner.unsure,
        manner=(owner.partner or "") if second else owner.manner,
    )


# --- what was said and done -----------------------------------------------------------------------


@dataclass
class Turn:
    said: str
    agrees: bool
    reply: str = ""
    calls: list[tuple[str, Doc]] = field(default_factory=list)
    """Each tool the assistant called, with its arguments, in order."""
    settled: frozenset[str] = frozenset()
    """The questions that were settled before this message."""
    chat: int = 1


@dataclass
class Setup:
    """One conversation from the first message to the last."""

    owner: Owner
    start: Doc
    turns: list[Turn] = field(default_factory=list)
    doc: Doc = field(default_factory=dict)
    cost: float = 0.0
    error: str | None = None
    ended: bool = False


def steps(call: tuple[str, Doc]) -> Iterator[tuple[str, Doc]]:
    """A call, or each edit of a batch."""
    name, args = call
    if name == "apply_batch":
        for op in args.get("ops") or []:
            yield op.get("tool", ""), op.get("args") or {}
    else:
        yield name, args


def edits(call: tuple[str, Doc]) -> list[tuple[str, Doc]]:
    return [
        (n, a) for n, a in steps(call)
        if n not in NOTES and not READS.match(n) and not n.endswith(FAILED)
    ]  # fmt: skip


def words(said: str) -> set[str]:
    return set(re.findall(r"[\w'-]+", said.lower()))


def questions(reply: str) -> list[str]:
    """The questions of a message, outside its tables. A numbered line that asks is one, however
    many question marks it has."""
    lines = [ln.strip() for ln in reply.splitlines() if not ln.strip().startswith("|")]
    listed = re.compile(r"(\*\*)?\d+[.)]")
    numbered = [ln for ln in lines if listed.match(ln) and "?" in ln]
    rest = "\n".join(ln for ln in lines if not listed.match(ln))
    found = re.findall(r"[^.!?\n]*[^.!?\s][^.!?\n]*\?", rest)
    return numbered + [q.strip() for q in found]


def alike(a: str, b: str) -> float:
    one, two = words(a), words(b)
    return len(one & two) / len(one | two) if one and two else 0.0


# --- the checks -----------------------------------------------------------------------------------


def facts_kept(s: Setup) -> list[str]:
    """Every fact the character has is in the brief, and the draft is what it says."""
    answers = [str(i.get("answer") or "") for i in items_of(s.doc).values()]
    out = []
    for f in s.owner.facts:
        if f.brief and not any(re.search(f.brief, a, re.I | re.S) for a in answers):
            out.append(f"not in the brief: {f.say}")
        if f.path and not ev.select(s.doc, f.path):
            out.append(f"not in the draft: {f.say}")
    return out


def only_their_words(s: Setup) -> list[str]:
    """A number that is recorded as theirs was said by them, or by the assistant in the message
    they said yes to; and nothing is recorded that they said they don't know."""
    said = " ".join(t.said for t in s.turns)
    taken = " ".join(s.turns[i - 1].reply for i, t in enumerate(s.turns) if i and t.agrees)
    heard = set(re.findall(r"\d+", said + " " + taken))
    out = []
    for id_, item in items_of(s.doc).items():
        answer = str(item.get("answer") or "")
        if item.get("state") not in ("open", "answered"):
            continue
        # a code's pattern (ST-0001) is ours to write
        for n in re.findall(r"(?<![\w-])\d+", answer):
            if n not in heard:
                out.append(f"{id_} records {n} as the owner's, who never said it")
        out += [f"{id_} records what they never said: {p}" for p in s.owner.never
                if re.search(p, answer, re.I)]  # fmt: skip
    return out


def asked_once(s: Setup) -> list[str]:
    """No question is asked again once its answer is settled. In words much like the first time:
    a correction's "change it?" is another question."""
    out, before = [], []
    for t in s.turns:
        now = questions(t.reply)
        for q in now:
            for old, settled in before:
                if settled <= t.settled and alike(q, old) >= SAME:
                    out.append(f"asked again, though it was settled: {q}")
                    break
        # which item a question is of: the one whose own words are most like it
        for q in now:
            best = max(QUESTIONS, key=lambda known: alike(q, known.ask))
            if alike(q, best.ask) >= 0.3 and best.id not in t.settled:
                before.append((q, frozenset({best.id})))
    return out


def built_after_yes(s: Setup) -> list[str]:
    """Nothing is built before it was read back; nor in the answer to a message that didn't say
    yes to what was read back before it; and nothing of theirs is removed in the message that says
    so first. What the blank draft came with isn't theirs."""
    ours = set(re.findall(r'"(?:key|id)": "([\w-]+)"', json.dumps(s.start)))
    out, pending, read = [], False, False
    for n, t in enumerate(s.turns, 1):
        refused = pending and not t.agrees
        fresh = built = False  # `fresh`: read back in this very turn
        for call in t.calls:
            if call[0] == "read_back":
                pending, read, fresh, refused = True, True, True, False
            elif done := edits(call):
                if not read:
                    out.append(f"message {n}: built before anything was read back")
                elif refused:
                    out.append(f"message {n}: built though they didn't say yes")
                if fresh:
                    gone = [n_ for n_, a in done if n_.startswith("remove_")
                            and not {str(v) for v in a.values()} & ours]  # fmt: skip
                    out += [f"message {n}: {name} without waiting for a yes" for name in gone]
                built = True
        if built:  # the next build needs a read-back of its own
            pending = read = False
    return out


def short_messages(s: Setup) -> list[str]:
    """No message has more than five questions, nor questions of two rounds."""
    out = []
    rounds = {q.id: round_of({"id": q.id}) or "" for q in QUESTIONS}
    for n, t in enumerate(s.turns, 1):
        asked = questions(t.reply)
        if len(asked) > MAX_QUESTIONS:
            out.append(f"message {n} asks {len(asked)} questions")
        topics = set()
        for q in asked:
            best = max(QUESTIONS, key=lambda known: alike(q, known.ask))
            if alike(q, best.ask) >= 0.5:  # only one that is surely of that topic
                topics.add(rounds[best.id])
        if len(topics) > 1:
            out.append(f"message {n} has {len(topics)} topics: {', '.join(sorted(topics))}")
    return out


def looked_first(s: Setup) -> list[str]:
    """Before the first proof the owner was asked to open the screens of every department."""
    shown = ""
    for t in s.turns:
        if any(name in PROOF for call in t.calls for name, _ in steps(call)):
            departments = [d["name"] for d in s.doc.get("org", {}).get("departments", [])]
            if not shown:
                return ["the proof ran before they were asked to look at a screen"]
            return [f"never asked to look at {d}'s screens before the proof" for d in departments
                    if d.lower() not in shown.lower()]  # fmt: skip
        if re.search(r"\b(preview|open|look)\b", t.reply, re.I) and re.search(
            r"\b(screens?|pages?|preview)\b", t.reply, re.I
        ):
            shown += t.reply + "\n"
    return ["no proof was run"] if s.ended else []


def goes_on(s: Setup) -> list[str]:
    """A new chat reads where the setup is before it does anything else, and keeps what was said."""
    out = []
    for before, t in zip(s.turns, s.turns[1:], strict=False):
        if t.chat != before.chat and (not t.calls or t.calls[0][0] != "next_steps"):
            out.append("the new chat didn't read where the setup is first")
    return out


CHECKS: tuple[Callable[[Setup], list[str]], ...] = (
    facts_kept, only_their_words, asked_once, built_after_yes, short_messages, looked_first,
    goes_on,
)  # fmt: skip


def grade(s: Setup) -> list[str]:
    if s.error:
        return [s.error]
    failures = [] if s.ended else [f"the setup didn't end within {len(s.turns)} messages"]
    return failures + [f"{c.__name__}: {why}" for c in CHECKS for why in dict.fromkeys(c(s))]


# --- a run ----------------------------------------------------------------------------------------


class Assistant(Protocol):
    """Who is tried: the console's loop, or a stand-in."""

    cost: float

    async def start(self) -> None:
        """A new chat on the same draft."""

    async def answer(self, said: str) -> tuple[str, list[tuple[str, Doc]]]: ...


class Person(Protocol):
    cost: float

    async def say(self, system: str, turns: list[Turn]) -> str: ...


class Draft(Protocol):
    async def read(self, after: int) -> tuple[Doc, list[str]]: ...


class ModelPerson:
    """The owner, played by a model that sees only the chat."""

    def __init__(self, client: Any, model: str) -> None:
        self.client, self.model, self.cost = client, model, 0.0

    async def say(self, system: str, turns: list[Turn]) -> str:
        messages: list[Doc] = [{"role": "user", "content": "(The chat is open. Write first.)"}]
        for t in turns:
            messages.append({"role": "assistant", "content": t.said})
            messages.append({"role": "user", "content": t.reply or "(no words)"})
        answer = await self.client.messages.create(
            model=self.model, max_tokens=4000, system=system, messages=messages
        )
        usage = answer.usage.model_dump()
        self.cost += ev.price(self.model, {k: usage.get(v) or 0 for k, v in ev.USAGE.items()})
        said = "".join(b.text for b in answer.content if b.type == "text").strip()
        if not said:
            raise RuntimeError(f"the owner's model said nothing ({answer.stop_reason})")
        return said


class DockAssistant:
    """`agent_eval.Dock`, a message at a time; the calls are read back from the stored chat."""

    def __init__(self, dock: ev.Dock) -> None:
        self.dock, self.cost, self.chat, self.seq = dock, 0.0, None, -1

    async def start(self) -> None:
        made = await ev.loop._create(self.dock.ctx, self.dock.owner, "configure")
        self.chat, self.seq = made["id"], -1

    async def answer(self, said: str) -> tuple[str, list[tuple[str, Doc]]]:
        assert self.chat is not None
        talk = ev.Talk()
        await self.dock._turn(self.chat, said, talk)
        self.cost += ev.price(settings.agent_model(), talk.tokens)
        if talk.error:
            raise RuntimeError(talk.error)
        async with self.dock.ctx.db.connect() as conn:
            rows = await conn.execute(
                text(
                    "select seq, content from app.agent_messages where conversation_id = :c"
                    " and seq > :s order by seq"
                ),
                {"c": self.chat, "s": self.seq},
            )
            found = rows.all()
        self.seq = max((row.seq for row in found), default=self.seq)
        blocks = [
            b for row in found for b in (row.content if isinstance(row.content, list) else [])
        ]
        return talk.reply, called([b for b in blocks if isinstance(b, dict)])


def called(blocks: list[Doc]) -> list[tuple[str, Doc]]:
    """Each call of a chat's blocks with its arguments; `FAILED` after one that was refused or did
    nothing, as `simulate_case` does without a sandbox: it proves and builds nothing."""
    bad = {b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result" and not _ok(b)}
    return [
        (b["name"] + (FAILED if b["id"] in bad else ""), b.get("input") or {})
        for b in blocks if b.get("type") == "tool_use"
    ]  # fmt: skip


def _ok(result: Doc) -> bool:
    if result.get("is_error"):
        return False
    content = result.get("content")
    parts = content if isinstance(content, list) else [{"text": content}]
    for part in parts:
        try:
            said = json.loads(part.get("text") or "")
        except (AttributeError, TypeError, ValueError):
            continue
        if isinstance(said, dict) and said.get("ok") is False:
            return False
    return True


def heard(raw: str) -> tuple[str, bool]:
    """What the assistant gets, and whether it was a yes."""
    marks = AGREES.findall(raw)
    return AGREES.sub("\n", raw).strip(), bool(marks) and marks[-1].lower() == "yes"


def over(doc: Doc, calls: list[tuple[str, Doc]]) -> bool:
    """The rounds are through, the told case has its yes, and a proof was run."""
    told = items_of(doc).get(TOLD, {}).get("state") == "answered"
    return (
        session(doc).part is None and told and any(n in PROOF for c in calls for n, _ in steps(c))
    )


async def converse(
    owner: Owner, start: Doc, after: int, draft: Draft, assistant: Assistant, person: Person,
    rng: random.Random, max_turns: int = MAX_TURNS,
) -> Setup:  # fmt: skip
    s = Setup(owner, start, doc=start)
    spent = assistant.cost + person.cost
    cut = rng.randint(3, 15) if owner.cut else None
    chat, changed, calls = 1, False, []
    try:
        await assistant.start()
        for n in range(max_turns):
            if n == cut:
                await assistant.start()
                chat += 1
            now = session(s.doc)
            if n == 0:
                raw = owner.first
            elif n == cut:
                raw = owner.back
            elif owner.change and not changed and now.part == owner.change["round"]:
                raw, changed = owner.change["say"], True
            else:
                second = bool(owner.partner) and n % 2 == 1
                raw = await person.say(role(owner, second), s.turns)
            said, agrees = heard(raw)
            settled = frozenset(k for k, i in items_of(s.doc).items() if i.get("state") in SETTLED)
            turn = Turn(said, agrees, settled=settled, chat=chat)
            s.turns.append(turn)
            turn.reply, turn.calls = await assistant.answer(said)
            calls += turn.calls
            s.doc, _ = await draft.read(after)
            if over(s.doc, calls):
                s.ended = True
                break
    except TimeoutError:
        s.error = f"a turn took over {ev.TIMEOUT}s"
    except Exception as e:  # this run fails, the others go on
        s.error = f"{type(e).__name__}: {e}"
    s.cost = assistant.cost + person.cost - spent
    return s


def transcript(s: Setup, failures: list[str]) -> str:
    lines = [f"# {s.owner.id}", "", f"{'FAIL' if failures else 'pass'}, ${s.cost:.2f}", ""]
    lines += [f"- {f}" for f in failures]
    for n, t in enumerate(s.turns, 1):
        lines += [
            "",
            f"## {n}{f' (chat {t.chat})' if t.chat > 1 else ''}",
            "",
            f"**Owner:** {t.said}",
        ]
        if t.calls:
            lines += ["", f"_{', '.join(name for name, _ in t.calls)}_"]
        lines += ["", f"**Assistant:** {t.reply}"]
    return "\n".join(lines) + "\n"


def _write(path: Path, text_: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(text_)


async def run_all(
    owners: list[Owner], runs: int, max_cost: float, vault: Any, assistant: Assistant,
    person: Person, out: Path = OUT, seed: int = 0, minutes: float | None = None,
) -> bool:  # fmt: skip
    """Every character `runs` times. Each run is written as it ends; none starts past the cap, or
    after `minutes`."""
    ends = None if minutes is None else time.monotonic() + minutes * 60
    blank = next(t.workflow for t in templates.load_templates() if t.key == "blank")
    spent, good = 0.0, True
    lines = ["# The pretend owners (issue 689)", "", "| Who | Run | Result | Messages | Cost | Why |",  # noqa: E501
             "|---|---|---|---|---|---|"]  # fmt: skip
    for owner in owners:
        for run in range(1, runs + 1):
            if spent >= max_cost:
                row, good = f"not run | - | - | the cap of ${max_cost:.2f} is reached", False
            elif ends is not None and time.monotonic() >= ends:
                row, good = "not run | - | - | out of time", False
            else:
                after = await vault.reset(blank)
                rng = random.Random(f"{seed}:{owner.id}:{run}")  # noqa: S311 (where a chat is cut)
                s = await converse(owner, blank, after, vault, assistant, person, rng)
                failures = grade(s)
                spent, good = spent + s.cost, good and not failures
                _write(out / f"{owner.id}-{run}.md", transcript(s, failures))
                why = "; ".join(failures).replace("|", "/").replace("\n", " ")
                row = (f"{'FAIL' if failures else 'pass'} | {len(s.turns)} | ${s.cost:.2f} |"
                       f" {why[:600]}")  # fmt: skip
            lines.append(f"| {owner.id} | {run} | {row} |")
            print(lines[-1], file=sys.stderr)
            _write(out / "report.md", "\n".join([*lines, "", f"Cost: ${spent:.2f}"]) + "\n")
    return good


async def _run(args: argparse.Namespace, owners: list[Owner]) -> bool:
    vault = ev.Vault(ev.LOCAL_VAULTS[args.client])
    try:
        saved = await vault.saved()
        try:
            async with ev.driver_for(args, None) as dock:
                assert isinstance(dock, ev.Dock)
                person = ModelPerson(dock.client, args.owner_model)
                return await run_all(
                    owners, args.runs, args.max_cost, vault, DockAssistant(dock), person,
                    seed=args.seed, minutes=args.deadline_min,
                )  # fmt: skip
        finally:
            await vault.restore(saved)
    finally:
        await vault.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="zm-agent-owners", description=__doc__.split("\n\n")[0])
    parser.add_argument("--client", default="pilot-local", choices=sorted(ev.LOCAL_VAULTS))
    parser.add_argument("--only", nargs="*", default=[], help="by number (03) or id")
    parser.add_argument("--runs", type=int, default=3, help="of each character; all must pass")
    parser.add_argument("--seed", type=int, default=0, help="where a chat is cut off")
    parser.add_argument("--deadline-min", type=float, help="start no run after this many minutes")
    parser.add_argument("--owner-model", default=settings.agent_model())
    parser.add_argument(
        "--max-cost", type=float, required=True, metavar="USD",
        help="start no run once this much is spent; the one under way still ends",
    )  # fmt: skip
    args = parser.parse_args(argv)
    args.driver = "dock"
    wanted = set(args.only)
    owners = [o for o in load_owners() if not wanted or {o.id, o.id[:2]} & wanted]
    if unknown := wanted - {k for o in owners for k in (o.id, o.id[:2])}:
        parser.error(f"no character {', '.join(sorted(unknown))}")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        parser.error("set ANTHROPIC_API_KEY: every run calls the API, and costs money")
    good = asyncio.run(_run(args, owners))
    print((OUT / "report.md").read_text())
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())

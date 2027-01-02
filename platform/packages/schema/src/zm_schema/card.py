"""The card of a guided setup (issue 689): where it stands, from the saved draft alone.

A chat may be forgotten at any moment, so every reply starts from this: the client, the round, what
is agreed, what was said and isn't agreed yet, in the owner's words, what is left for later and what
to ask now. It has a size (`SIZE`), for it is given again and again. What goes first when it grows:
the answers of finished rounds (each round then has one line), what is left for later, the
defaults, the answers of this round, and then the last of the questions, which `session.ask` has
whole. The owner's words that
nobody agreed to yet are never cut: they are in no other place."""

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from zm_schema.session import PARTS, ROUNDS, Question, Session, items_of, part_of, round_of, session

SIZE = 6000
LINE = 160
"""A settled answer's characters in the card; the brief has it whole (`get_brief`)."""
SAID = (
    "Said, not agreed yet (the owner's words: read them back, and build nothing of them before"
    " a yes):"
)
FULLEST = 4
"""How short a card can get (`_lines`)."""
AGREED = {"answered": "", "default": " (the default)", "not_needed": " (doesn't apply)"}


def card(doc: Mapping[str, Any], client: str) -> str | None:
    """The card of `doc`; None when nobody guides its setup and nothing in its brief is open."""
    found = session(doc)
    items = items_of(doc)
    noted = [i for i in items.values() if is_open(i) and _words(i)]
    own = _own(found, items)
    if not found.guided and not noted and not own:
        return None
    asks = [*found.ask, *own]
    for shorter in range(FULLEST + 1):
        text = "\n".join(_lines(client, found, items, noted, asks, shorter))
        if len(text) <= SIZE:
            return text
    return _fitted(client, found, items, noted, asks)


def rounds(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The card for the console (issue 689): each round with what is agreed in it and what was only
    said, whole. None of them for a client nobody guides."""
    found = session(doc)
    if not found.guided:
        return []
    items = items_of(doc)

    def of(key: str, *states: str) -> list[dict[str, Any]]:
        return [
            {"ask": str(i.get("ask") or k), "answer": str(i.get("answer") or "").strip(),
             "state": i.get("state", "open")}
            for k, i in items.items()
            if round_of(i) == key and i.get("state", "open") in states
        ]  # fmt: skip

    return [
        {
            "title": ROUNDS[key],
            "state": "settled" if done else "open" if key == found.part else "waiting",
            "agreed": of(key, *AGREED),
            "said": [i for i in of(key, "open") if i["answer"]],
            "later": of(key, "later"),
        }
        for key, done in found.settled.items()
    ]


def is_open(item: Mapping[str, Any]) -> bool:
    return item.get("state", "open") == "open"


def to_ask(doc: Mapping[str, Any]) -> tuple[Session, list[Question]]:
    """The setup, and all there is to ask in its open part: the assistant's own questions too."""
    found = session(doc)
    return found, [*found.ask, *_own(found, items_of(doc))]


def _own(found: Session, items: Mapping[str, Mapping[str, Any]]) -> list[Question]:
    """The open questions of the assistant's own: those of the open part, or all once none is."""
    asked = {q.id for q in found.ask}
    return [
        Question(k, part_of(i) or "", str(i.get("ask") or k), "", said=_words(i))
        for k, i in items.items()
        if is_open(i) and k not in asked and (found.part is None or round_of(i) == found.part)
    ]


def _words(item: Mapping[str, Any]) -> str:
    return " ".join(str(item.get("answer") or "").split())


def _short(text: str, size: int = LINE) -> str:
    return text if len(text) <= size else f"{text[: size - 1].rstrip()}…"


def _lines(
    client: str,
    found: Session,
    items: Mapping[str, Mapping[str, Any]],
    noted: Sequence[Mapping[str, Any]],
    asks: Sequence[Question],
    shorter: int,
    shown: int | None = None,
) -> Iterator[str]:
    """`shorter`: 1, a finished round in one line; 2, what is for later too; 3, no defaults; 4, this
    round's answers in one line.
    `shown`: so many of the questions, when they don't all fit."""
    done = [p for p, settled in found.settled.items() if settled]
    yield f"Client: {client}"
    if found.part is None:
        yield "Setup: every round is settled. Work on `phase`."
    else:
        at = list(found.settled).index(found.part) + 1
        where = f"round {at} of {len(found.settled)}, {ROUNDS[found.part]}"
        yield f"Setup: {where}. {len(done)} settled."
    agreed = {
        p: [i for i in items.values() if round_of(i) == p and i.get("state") in AGREED]
        for p in ROUNDS
    }
    if any(agreed.values()):
        yield "Agreed (never ask again):"
        for part, mine in agreed.items():
            if mine and shorter and (part in done or shorter == FULLEST):
                yield f"- {ROUNDS[part]}: {len(mine)} answers, in `get_brief`"
            elif mine:
                yield f"- {ROUNDS[part]}:"
                for i in mine:
                    yield f"  - {i['id']}: {_short(_words(i) or 'nothing')}{AGREED[i['state']]}"
    if noted:
        yield SAID
        for i in noted:
            part = PARTS.get(part_of(i) or "", "")
            yield f'- {i["id"]}{f" ({part})" if part else ""}: "{_words(i)}"'
    later = [i for i in items.values() if i.get("state") == "later"]
    if later and shorter > 1:
        yield f"For later: {len(later)} items, in `get_brief`"
    elif later:
        yield "For later:"
        yield from (f"- {i['id']}: {_short(_words(i) or str(i.get('ask') or ''))}" for i in later)
    yield from (f"Missing: {said}." for said in found.figures)
    if asks:
        yield "Ask now:"
        for q in asks[:shown]:
            heard = " (they said something: ask only for what is missing)" if q.said else ""
            default = f" Default: {q.default}" if q.default and shorter < 3 else ""
            table = f" (show its {len(q.rows)} rows, in `session.ask`)" if q.rows else ""
            yield f"- {q.id}: {q.ask}{table}{heard}{default}"
        if shown is not None and shown < len(asks):
            yield f"- and {len(asks) - shown} more, in `session.ask`"


def _fitted(
    client: str,
    found: Session,
    items: Mapping[str, Mapping[str, Any]],
    noted: Sequence[Mapping[str, Any]],
    asks: Sequence[Question],
) -> str:
    """As many questions as fit, one at least: a flow has one for each of its steps."""
    text = ""
    for shown in range(len(asks), 0, -1):
        text = "\n".join(_lines(client, found, items, noted, asks, FULLEST, shown))
        if len(text) <= SIZE:
            break
    return text

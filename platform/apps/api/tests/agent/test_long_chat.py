"""A whole setup in one conversation (#689): the loop's own tools and rules, sized as they are sent,
against a pretend model that reports the usage a request of that size has. test_loop's fake gives
the same small usage for any request, so it can't notice a chat that no longer fits."""

import copy
import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest

from zm_api import settings, uniques
from zm_api.agent import loop
from zm_api.templates import load_templates

from .test_loop import (  # noqa: F401 (chats: the conversation store fixture)
    Fake,
    FakeStream,
    api_error,
    chats,
    check,
    new,
    reply,
    run,
    state,
    text,
    tool_use,
)
from .test_tools import held  # noqa: F401 (the draft in memory: the matrix-retail template)

Doc = dict[str, Any]
CHARS = 2
"""Characters a token. A low guess (the model's page gives 2.5 for ordinary text; JSON may take
more tokens): what fits here should fit in reality."""
FOUND = "get_task"  # a tool the pretend model finds with tool search


def dumped(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def loaded(request: Doc) -> list[Doc]:
    """The tools a request puts before the owner's words: the deferred ones stay out."""
    return [t for t in request["tools"] if not t.get("defer_loading")]


def bound(request: Doc) -> str:
    """What the API would bind this call's thinking to: the rules, the tools and every message,
    without their own thinking. Fails, as the API does, when the request sends back thinking that
    was bound to anything else."""
    so_far = hashlib.sha256(dumped([request["system"], request["tools"]]).encode())
    for i, m in enumerate(request["messages"]):
        blocks = m["content"] if isinstance(m["content"], list) else [text(m["content"])]
        for b in blocks:
            assert b["type"] != "thinking" or b["signature"] == so_far.hexdigest(), i
        kept = [b for b in blocks if b["type"] != "thinking"]
        so_far.update(dumped([m["role"], kept]).encode())
    return so_far.hexdigest()


class Model(Fake):
    """Each owner message is answered in three calls: `next_steps`, an answer saved in the brief,
    then words. The owner takes longer than the cache lives, so each turn's first call writes
    everything again: the dearest a chat can be."""

    def __init__(self) -> None:
        super().__init__()
        self.cached = 0

    def stream(self, **request: Any) -> FakeStream:
        self.requests.append(request)
        check(request)
        messages = request["messages"]
        searched = f'"tool_name": "{FOUND}"' in dumped(messages)
        tools = [t for t in request["tools"] if searched and t["name"] == FOUND]
        size = len(dumped([request["system"], loaded(request), tools, messages])) // CHARS
        last = messages[-1]["content"]
        opening = isinstance(last, str)  # the draft state: the owner has just spoken
        usage = {
            "input_tokens": 0,
            "cache_read_input_tokens": 0 if opening else self.cached,
            "cache_creation_input_tokens": size if opening else size - self.cached,
            "output_tokens": 2_000,
        }
        self.cached = size
        thinking = {"type": "thinking", "thinking": "", "signature": bound(request)}
        if opening:
            search = [
                {"type": "server_tool_use", "id": "srvtoolu_1", "name": "tool_search_tool_regex",
                 "input": {"pattern": FOUND}},
                {"type": "tool_search_tool_result", "tool_use_id": "srvtoolu_1",
                 "content": {"type": "tool_search_tool_search_result", "tool_references": [
                     {"type": "tool_reference", "tool_name": FOUND}]}},
            ]  # fmt: skip
            content = [thinking, *([] if searched else search), tool_use("next_steps", {})]
            return self.answer(content, "tool_use", usage)
        result = json.loads(last[-1]["content"])
        assert result["ok"], result
        if "gaps" not in result:  # the edit's answer
            return self.answer([thinking, text("Saved. Next question?")], "end_turn", usage)
        n = len(self.requests)
        item = {"id": f"q{n}", "part": "tasks", "ask": f"What about step {n}?", "people": None}
        items = [{**item, "state": "answered", "answer": "Legal does it, the CFO approves."}]
        args = {"draft_sha256": result["draft_sha256"], "items": items}
        return self.answer([thinking, tool_use("set_brief", args)], "tool_use", usage)

    def answer(self, content: list[Doc], stop: str, usage: Doc) -> FakeStream:
        self.replies = [reply(*content, stop=stop, usage=usage)]
        self.requests.append({})  # Fake.stream keeps the request; it is kept already
        found = super().stream(messages=[])
        del self.requests[-2:]
        return found


@pytest.fixture
def client(
    held: SimpleNamespace,  # noqa: F811
    chats: dict[uuid.UUID, Doc],  # noqa: F811 (it gives held.ctx its client)
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    async def no_cases(_ctx: Any) -> list[Any]:
        return []

    monkeypatch.setattr(uniques, "listed", no_cases)  # which would read a real vault
    held.ctx.client.stage = "live"
    return held


def test_a_setup_of_60_messages_reaches_the_end_with_the_default_settings(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
) -> None:
    model, cid = Model(), new(chats, "configure")
    for n in range(60):
        events = run(model, client, cid, f"Answer {n}: Legal does it, the CFO approves.")
        assert [d for name, d in events if name == "error"] == [], f"message {n}"
    assert len(model.requests) == 180 and len(client.log) == 60
    # nor does the owner hear of the client's limit: that starts at 80%
    budget = events[-1][1]["budget"]
    assert budget["used"] < 0.8 * budget["limit"] == 0.8 * settings.agent_max_tokens_per_client()
    # earlier turns were left out on the way, and the turn that did it told the model
    notes = [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "system"]
    assert sum("earlier_turns" in n for n in notes) == 1
    assert max(loop._prompt(r["usage"]) for r in chats[cid]["rows"] if r.get("usage")) < 200_000


HALF = "CFO above 10 lakh, for Mumbai not sure"


def guided(client: SimpleNamespace) -> None:
    """A new client's draft, which the guided setup starts from."""
    client.doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "blank"))
    client.ctx.client.name, client.ctx.client.stage = "Example Retail", "rehearsal"


def states(model: Model) -> list[str]:
    """The system message of each of the owner's messages, as the last call sent them."""
    return [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "system"]


def test_each_message_of_a_setup_comes_with_its_card(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
) -> None:
    """Issue 689: from the draft, so it holds what another chat or another owner saved."""
    guided(client)
    model, cid = Model(), new(chats, "configure")
    run(model, client, cid, "Hello")
    assert (
        "Client: Example Retail\nSetup: round 1 of 5, The thing and the people" in states(model)[-1]
    )
    noted = {"id": "approvals_when", "part": "approvals", "ask": "When?", "state": "open"}
    client.doc["brief"]["items"].append({**noted, "answer": HALF})  # said in another chat
    run(model, client, cid, "Go on")
    assert HALF in states(model)[-1]

    other = new(chats, "configure")  # the browser was closed: a new chat has those words too
    fresh = Model()
    run(fresh, client, other, "Hi")
    assert HALF in states(fresh)[0]
    edit = new(chats, "edit")  # a named change is no setup
    run(other_model := Model(), client, edit, "Rename a field")
    assert "card" not in states(other_model)[0]


def test_a_card_that_didnt_change_isnt_sent_again(client: SimpleNamespace) -> None:
    guided(client)

    def said(rows: list[Doc]) -> str:
        return loop._state(client.doc, "s", rows, "configure", client="Example Retail")["content"]

    first = said([])
    assert loop.CARD in first and loop.SAME_CARD not in first
    rows = [{"role": "user", "content": [text("Hi")]}, {"role": "system", "content": first}]
    assert loop.CARD in said(rows)  # no reply answered that turn: it isn't sent again
    rows.append({"role": "assistant", "content": [text("Hello")]})
    assert loop.SAME_CARD in said(rows) and loop.CARD not in said(rows)
    client.doc["brief"]["items"][0].update(state="answered", answer="A store")
    assert loop.CARD in said(rows)
    # the turn that had it was left out of what is sent: it comes whole again
    client.doc["brief"]["items"][0].update(state="example")
    later = loop._state(client.doc, "s", rows, "configure", since=2, client="Example Retail")
    assert loop.CARD in later["content"]


def test_a_new_chat_reads_back_before_a_yes_counts(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
) -> None:
    guided(client)
    model, cid = Model(), new(chats, "configure")
    run(model, client, cid, "yes")
    assert loop.NEW_CHAT in states(model)[0]
    run(model, client, cid, "Go on")
    assert loop.NEW_CHAT not in states(model)[-1]


def test_a_finished_round_leaves_what_is_sent_and_stays_stored() -> None:
    """Issue 689: the turn that settled it stays whole, since it asks what the owner answers."""

    def saved(**more: Any) -> Doc:
        said = json.dumps({"ok": True, **more})
        result = {"type": "tool_result", "tool_use_id": "t", "content": said}
        return {"role": "user", "content": [result]}

    first, second = turns(text("One")), turns(text("Two"))
    rows = [*first, saved(), *second, saved(round_over="The thing and the people"), second[-1]]
    begins = len(first) + 1
    assert loop._history(rows) == (begins, len(rows))
    assert loop._history([*first, saved(), *second])[0] == 0
    sent = said(rows, loop._history(rows))
    assert "Two" in sent and "One" not in sent and "thinking" not in sent
    for r in rows:
        if r.get("usage"):
            r["usage"]["since"] = begins
    assert loop._history(rows)[0] == begins  # once


def test_a_guided_setup_of_60_messages_reaches_the_end_with_its_cards(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
) -> None:
    guided(client)
    model, cid = Model(), new(chats, "configure")
    for n in range(60):
        events = run(model, client, cid, f"Answer {n}: Legal does it, the CFO approves.")
        assert [d for name, d in events if name == "error"] == [], f"message {n}"
    budget = events[-1][1]["budget"]
    assert budget["used"] < 0.8 * budget["limit"]
    assert max(loop._prompt(r["usage"]) for r in chats[cid]["rows"] if r.get("usage")) < 200_000
    assert all(len(x) < 8_000 for x in states(model))


def test_a_call_sends_at_most_40000_tokens_before_the_owners_words() -> None:
    fixed = len(dumped([loop.system(), loaded({"tools": loop.tool_list()})]))
    assert fixed / CHARS <= 40_000


@pytest.mark.parametrize("stored", ["as now", "without the digest", "before #689"])
@pytest.mark.parametrize("changed", ["rules", "tools"])
def test_an_open_chat_goes_on_after_a_release_changes_the_rules_or_tools(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    stored: str,
    changed: str,
) -> None:
    model, cid = Model(), new(chats, "configure")

    def says(n: int) -> None:
        events = run(model, client, cid, f"Message {n}")
        assert [d for name, d in events if name == "error"] == [], f"message {n}"

    def cuts() -> list[int]:
        return [r["usage"]["cut"] for r in chats[cid]["rows"] if r.get("usage")]

    for n in range(2):
        says(n)
    assert set(cuts()) == {0}  # nothing changed: all thinking is sent back
    gone = {"as now": [], "without the digest": ["sent"], "before #689": ["sent", "since", "cut"]}
    for r in chats[cid]["rows"]:
        for key in gone[stored] if r.get("usage") else []:
            del r["usage"][key]

    if changed == "rules":
        [rules] = loop.system()
        new_rules = [{**rules, "text": rules["text"] + "\nOne more rule."}]
        monkeypatch.setattr(loop, "system", lambda: new_rules)
    else:
        *rest, last = loop.tool_list()
        new_tools = [*rest, {**last, "description": last["description"] + " Reworded."}]
        monkeypatch.setattr(loop, "tool_list", lambda: new_tools)
    before = len(chats[cid]["rows"])
    for n in range(2, 5):
        says(n)
    # only the thinking of before the release is gone, once: the words and the later thinking stay
    assert {r["usage"]["cut"] for r in chats[cid]["rows"][before:] if r.get("usage")} == {before}
    sent = model.requests[-1]["messages"]
    assert all(f"Message {n}" in dumped(sent) for n in range(5))
    assert sum(b["type"] == "thinking" for m in sent if m["role"] == "assistant"
               for b in m["content"]) == 3 * 3 - 1  # fmt: skip


def turns(*replies: Doc | None, prompt: int = 1000, **sent: Any) -> list[Doc]:
    """Stored turns of one reply each (None: a turn nothing answered)."""
    usage = {"input_tokens": prompt, "output_tokens": 10, **sent}
    found: list[Doc] = []
    for n, r in enumerate(replies):
        found += [
            {"role": "user", "content": [text(f"Message {n}")]},
            {"role": "system", "content": f"State {n}"},
        ]
        if r is not None:
            content = [{"type": "thinking", "thinking": "", "signature": "x"}, r]
            found.append({"role": "assistant", "content": content, "usage": usage})
    return found


def said(rows: list[Doc], at: tuple[int, int]) -> list[Any]:
    return [
        b.get("text", b["type"])
        for m in loop._messages(rows, *at)
        if isinstance(m["content"], list)
        for b in m["content"]
    ]


def test_a_long_chat_goes_on_with_its_latest_turns_whole_but_for_their_thinking() -> None:
    fits = {"prompt": loop.HISTORY, "since": 0, "cut": 0, "sent": loop._sent()}
    small, big = text("ok"), text("x" * loop.KEEP)
    assert loop._history([]) == (0, 0)
    assert loop._history(turns(small, small, **fits)) == (0, 0)
    over = fits | {"prompt": loop.HISTORY + 1}
    rows = turns(big, small, None, small, **over)
    since, cut = loop._history(rows)
    assert (since, cut) == (3, len(rows))
    assert said(rows, (since, cut)) == ["Message 1", "ok", "Message 3", "ok"]
    # the last answered turn stays however long it is, unless the model couldn't read it
    assert loop._history(turns(small, big, **over)) == (3, 6)
    huge = text("x" * loop.READABLE)
    assert loop._history(turns(small, huge, **over)) == (6, 6)
    # also when the call that would have read it was refused, so no stored prompt is that long
    assert loop._history(turns(small, huge, **fits)) == (6, 6)
    assert loop._history(turns(huge, small, **fits)) == (3, 6)
    # until the next time, every turn sends the same history
    later = [*rows, *turns(small, prompt=5000, since=since, cut=cut, sent=loop._sent())]
    assert loop._history(later) == (since, cut)
    assert said(later, (since, cut))[-3:] == ["Message 0", "thinking", "ok"]
    # a chat from before #689 was sent other tools, which its thinking is tied to
    assert loop._history(turns(small, small)) == (0, 6)


@pytest.mark.parametrize("started", [True, False])
def test_the_agent_hears_of_turns_left_out_though_the_turn_that_left_them_failed(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
    started: bool,
) -> None:
    big = {"input_tokens": loop.HISTORY + 1}
    down = api_error(anthropic.InternalServerError, 529, "overloaded_error", "Overloaded")
    fake = Fake(
        reply(text("x" * loop.KEEP), usage=big),
        reply(text("ok"), usage=big),
        (reply(text("Let")), down) if started else down,
        reply(text("Hi.")),
        reply(text("Yes.")),
    )
    cid = new(chats)
    for n in range(5):
        run(fake, client, cid, f"Message {n}")
    noted = ["earlier_turns" in state(r) for r in fake.requests]
    assert noted == [False, False, True, True, False]  # told until a reply is stored, then once
    assert ["Message 0" in dumped(r["messages"]) for r in fake.requests[2:]] == [False] * 3


def test_a_prompts_size_is_its_last_round_not_the_sum_of_a_tool_searchs_rounds() -> None:
    one = {"type": "message", "input_tokens": 10, "cache_read_input_tokens": 900,
           "cache_creation_input_tokens": 90, "output_tokens": 5}  # fmt: skip
    usage = {**one, "input_tokens": 20, "cache_read_input_tokens": 1890, "iterations": [one, one]}
    assert loop._prompt(usage) == 1000


def test_a_paused_tool_search_goes_on_and_one_that_never_ran_isnt_sent_again(
    client: SimpleNamespace,
    chats: dict[uuid.UUID, Doc],  # noqa: F811
) -> None:
    def search(n: int) -> Doc:
        return {"type": "server_tool_use", "id": f"srvtoolu_{n}", "name": loop.SEARCH["name"],
                "input": {"pattern": "add_stage"}}  # fmt: skip

    def none(n: int) -> Doc:
        nothing = {"type": "tool_search_tool_search_result", "tool_references": []}
        return {"type": "tool_search_tool_result", "tool_use_id": f"srvtoolu_{n}",
                "content": nothing}  # fmt: skip

    fake = Fake(
        reply(search(1), stop="pause_turn"),
        # called beside one of ours, a search runs with the next call, which here never comes
        reply(none(1), search(2), tool_use("get_overview", {}), stop="tool_use"),
        api_error(anthropic.BadRequestError, 400, "invalid_request_error", "down"),
        reply(text("Hello.")),
    )
    cid = new(chats)
    run(fake, client, cid, "Add a stage")
    kinds = [[b["type"] for b in m["content"]] for m in fake.requests[2]["messages"][2:]]
    beside = ["tool_search_tool_result", "server_tool_use", "tool_use"]
    assert kinds == [["server_tool_use"], beside, ["tool_result"]]
    run(fake, client, cid, "Hello?")
    assert "srvtoolu_2" not in dumped(fake.requests[3]["messages"])


def test_thinking_after_a_search_that_is_left_out_goes_with_it() -> None:
    def think(signature: str) -> Doc:
        return {"type": "thinking", "thinking": "", "signature": signature}

    def signed(rows: list[Doc]) -> list[str]:
        sent = [b for m in loop._messages(rows) if isinstance(m["content"], list)
                for b in m["content"]]  # fmt: skip
        assert not any(b["type"] == "server_tool_use" for b in sent)
        return [b["signature"] for b in sent if b["type"] == "thinking"]

    def owner(said: str) -> list[Doc]:
        return [
            {"role": "user", "content": [text(said)]},
            {"role": "system", "content": "State"},
        ]

    search = {"type": "server_tool_use", "id": "srvtoolu_1", "name": loop.SEARCH["name"],
              "input": {"pattern": "add_stage"}}  # fmt: skip
    use = tool_use("get_overview", {})
    result = {"type": "tool_result", "tool_use_id": use["id"], "content": "{}"}
    rows = [
        *owner("Add a stage"),
        # the thinking before the search doesn't depend on it; what follows in the turn does
        {"role": "assistant", "content": [think("before"), search, think("same reply")]},
        {"role": "assistant", "content": [think("next reply"), use]},
        {"role": "user", "content": [result]},
        *owner("Hello?"),
    ]
    assert signed(rows) == ["before"]
    # a later turn was sent the history without the search: its thinking stays
    later = {"role": "assistant", "content": [think("later"), text("Hello.")]}
    assert signed([*rows, later, *owner("Go on")]) == ["before", "later"]

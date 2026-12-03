"""The client admin's assistant (#63): a description in, change-request drafts out, checked like a
sent request. Claude is a fake here; the route's own tests are in test_change_requests."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import anthropic
from anthropic.types.beta import BetaMessage

from zm_api import cr_assistant
from zm_api.change_requests import ChangeRequestIn
from zm_schema import WorkflowV1

from .test_tasks_unit import matrix_retail

Doc = dict[str, Any]
STATE_AND_DISTRICT = {
    "kind": "add_field",
    "form": "start",
    "fields": [{"label": "State", "type": "text"}, {"label": "District", "type": "text"}],
}
CITY_REQUIRED = {"kind": "set_required", "field": "city", "required": True}
TEXT = "We need State and District on the site form, and City must always be filled."


def message(*content: Doc, stop: str = "tool_use") -> BetaMessage:
    return BetaMessage.model_validate(
        {
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": list(content),
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
    )


def use(payload: Doc, note: str | None = None, id: str = "t1") -> Doc:
    args = {"payload": payload, "note": note}
    return {"type": "tool_use", "id": id, "name": cr_assistant.TOOL, "input": args}


def said(text: str) -> Doc:
    return {"type": "text", "text": text}


class Fake:
    """`client.beta.messages.create`, answering each call with the next reply."""

    def __init__(self, *replies: BetaMessage) -> None:
        self.replies = list(replies)
        self.requests: list[Doc] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **request: Any) -> BetaMessage:
        self.requests.append({**request, "messages": list(request["messages"])})
        if not self.replies:  # as when the API can't be reached or has no key
            raise anthropic.AnthropicError("no reply")
        return self.replies.pop(0)


def draft(fake: Fake, text: str = TEXT, allow: Any = lambda: True) -> cr_assistant.ChangeDrafts:
    wf = WorkflowV1.model_validate(matrix_retail())
    return asyncio.run(cr_assistant.draft(fake, wf, text, allow))  # type: ignore[arg-type]


def request(payload: Doc, note: str | None = None) -> ChangeRequestIn:
    return ChangeRequestIn.model_validate({"payload": payload, "note": note})


def test_a_description_comes_back_as_drafts_of_what_the_release_has() -> None:
    fake = Fake(
        message(
            said("Two requests: the new fields, and City made required."),
            use(STATE_AND_DISTRICT, "For the GST registration"),
            use(CITY_REQUIRED, id="t2"),
        )
    )
    out = draft(fake)
    assert out.drafts == [
        request(STATE_AND_DISTRICT, "For the GST registration"),
        request(CITY_REQUIRED),
    ]
    assert out.reply == "Two requests: the new fields, and City made required."

    [sent] = fake.requests
    assert [t["name"] for t in sent["tools"]] == [cr_assistant.TOOL]  # nothing that edits a draft
    assert sent["tool_choice"] == {"type": "auto"}
    assert sent["model"] == "claude-opus-5-5"
    assert sent["messages"] == [{"role": "user", "content": TEXT}]
    # the release's forms with their field keys, so a draft can name them
    assert '"store_model"' in sent["system"] and '"bd_upload_loi"' in sent["system"]


def test_a_draft_naming_what_the_release_lacks_goes_back_to_claude_to_fix() -> None:
    wrong = {**STATE_AND_DISTRICT, "form": "site"}
    first = message(use(wrong), use(CITY_REQUIRED, id="t2"))
    fake = Fake(first, message(said("Fixed the form."), use(STATE_AND_DISTRICT, id="t3")))
    out = draft(fake)
    assert out.drafts == [request(CITY_REQUIRED), request(STATE_AND_DISTRICT)]
    assert out.reply == "Fixed the form."

    retry = fake.requests[1]["messages"]
    assert [m["role"] for m in retry] == ["user", "assistant", "user"]
    assert retry[1]["content"] == first.content  # the reply goes back unchanged
    refused, kept = retry[2]["content"]
    assert refused["tool_use_id"] == "t1" and refused["is_error"] is True
    assert "site isn't a form in the published release" in refused["content"]
    assert kept["tool_use_id"] == "t2" and not kept.get("is_error")


def test_a_draft_still_refused_after_two_fixes_is_dropped() -> None:
    bad = {"kind": "drop_field", "field": "city"}  # no such kind
    fake = Fake(*(message(use(bad, id=f"t{n}")) for n in range(3)))
    out = draft(fake)
    assert len(fake.requests) == cr_assistant.ROUNDS == 3
    assert out.drafts == [] and out.reply == cr_assistant.NOTHING
    errors = fake.requests[1]["messages"][2]["content"]
    assert errors[0]["is_error"] and "payload" in errors[0]["content"]


def test_each_fix_is_one_more_call_against_the_admins_limit() -> None:
    """The route charges the first call; every fix asks `allow` again, so 20 calls an hour stay 20
    Claude calls, not 60. Out of calls, a refused draft is dropped as when the rounds run out."""
    bad = {"kind": "drop_field", "field": "city"}  # no such kind
    asked: list[bool] = []
    fake = Fake(*(message(use(bad, id=f"t{n}")) for n in range(3)))
    out = draft(fake, allow=lambda: asked.append(False) or False)
    assert len(fake.requests) == 1 and asked == [False]
    assert out.drafts == [] and out.reply == cr_assistant.NOTHING
    # with calls to spare, each fix is charged once: two fixes, two more calls
    asked.clear()
    fake = Fake(*(message(use(bad, id=f"t{n}")) for n in range(3)))
    draft(fake, allow=lambda: asked.append(True) or True)
    assert len(fake.requests) == 3 and asked == [True, True]


def test_an_unclear_description_gets_a_question_and_no_drafts() -> None:
    fake = Fake(
        message(said("Which form should Region go on: Site or Upload LOI?"), stop="end_turn")
    )
    out = draft(fake, "Add Region")
    assert out.drafts == []
    assert out.reply == "Which form should Region go on: Site or Upload LOI?"


def test_a_refused_or_cut_off_reply_drafts_nothing() -> None:
    for stop in ("refusal", "max_tokens"):
        out = draft(Fake(message(use(CITY_REQUIRED), stop=stop)))
        assert out.drafts == [] and out.reply == cr_assistant.CANT, stop


def test_the_tool_is_strict_and_its_schema_fits_strict_mode() -> None:
    tool = cr_assistant.tool()
    assert tool["strict"] is True and tool["description"]
    text = json.dumps(tool["input_schema"])
    assert '"oneOf"' not in text and '"discriminator"' not in text
    for keyword in ("minLength", "maxLength", "maxItems", "pattern", "default"):
        assert f'"{keyword}":' not in text, keyword

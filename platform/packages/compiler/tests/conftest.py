import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_compiler.bpmn import ORIGIN_SET
from zm_schema import WorkflowV1, migrate

PLATFORM = Path(__file__).resolve().parents[3]
TEMPLATES = PLATFORM / "packages" / "templates"
GOLDEN = Path(__file__).parent / "golden"

_ORIGIN = f'<operaton:taskListener event="create" expression="{ORIGIN_SET}" />'.encode()


def unmarked(xml: bytes) -> bytes:
    """`xml` without #422's origin listener on each user task: the BPMN drafts compiled to before
    it, byte for byte (a task with no other extension elements had none), so the hashes recorded
    before it still say a feature changed nothing else."""
    empty = b"<bpmn:extensionElements></bpmn:extensionElements>"
    return xml.replace(_ORIGIN, b"").replace(empty, b"")


TWO_STAGE: dict[str, Any] = {
    "schema_version": 1,
    "org": {
        "departments": [
            {
                "key": "bd",
                "name": "BD",
                "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Sup"}],
            },
            {
                "key": "legal",
                "name": "Legal",
                "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Sup"}],
            },
        ]
    },
    "flows": [
        {
            "key": "store_launch",
            "name": "Store launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {
                "performers": [{"department": "bd", "level": 1, "or_above": True}],
                "form": "start",
            },
            "stages": [
                {
                    "key": "bd",
                    "name": "BD",
                    "department": "bd",
                    "tasks": [
                        {"id": "bd_task", "name": "BD task", "performer": {"initiator": True}}
                    ],
                },
                {
                    "key": "legal",
                    "name": "Legal",
                    "department": "legal",
                    "after": ["bd"],
                    "tasks": [
                        {
                            "id": "legal_review",
                            "name": "Legal review",
                            "performer": {"department": "legal", "level": 1, "or_above": True},
                            "outcomes": [
                                {"id": "approve", "label": "Approve"},
                                {
                                    "id": "reject",
                                    "label": "Reject",
                                    "to": "@close",
                                    "comment_required": True,
                                },
                            ],
                        }
                    ],
                },
            ],
        }
    ],
    "fields": {"site_name": {"type": "text", "label": "Site name", "required": True}},
    "forms": {
        "start": {"sections": [{"key": "s", "title": "Site", "rows": [[{"field": "site_name"}]]}]}
    },
}


def doc(data: dict[str, Any]) -> WorkflowV1:
    return migrate(copy.deepcopy(data))


def template(key: str) -> WorkflowV1:
    return migrate(json.loads((TEMPLATES / key / "workflow.json").read_text()))


@pytest.fixture
def two_stage() -> dict[str, Any]:
    return copy.deepcopy(TWO_STAGE)


def scored(route: list[dict[str, Any]], outcomes: Any = None) -> dict[str, Any]:
    """Issue 495: Legal's review fills a score its routes read, then `sign`; `draw` is open beside
    it, and Open follows Legal."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["fields"] = data.get("fields", {}) | {"score": {"type": "number", "label": "Score"}}
    rows = {"key": "score", "title": "Score", "rows": [[{"field": "score"}]]}
    data["forms"] = data.get("forms", {}) | {"score": {"sections": [rows]}}
    bd, legal = data["flows"][0]["stages"]
    review = legal["tasks"][0] | {"form": "score", "route": route}
    review.pop("outcomes")
    if outcomes:
        review["outcomes"] = outcomes
    legal["tasks"] = [review, {"id": "sign", "name": "Sign", "performer": legal1}]

    def stage(key: str, after: str, step: str) -> dict[str, Any]:
        task = {"id": step, "name": step.title(), "performer": legal1}
        more = {"department": "legal", "after": [after], "tasks": [task]}
        return {"key": key, "name": key.title(), **more}

    data["flows"][0]["stages"] = [
        bd,
        legal,
        stage("design", "bd", "draw"),
        stage("open", "legal", "open_store"),
    ]
    return data


def two_tracks(on_reject: Any = "end_stage") -> dict[str, Any]:
    """#216: after BD, a vendor track (KYC with an approval, then Finance setup only if KYC
    completed) and a site track (a survey) at once."""
    legal1 = {"department": "legal", "level": 1}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    bd = data["flows"][0]["stages"][0]

    def stage(key: str, task: dict[str, Any], **more: Any) -> dict[str, Any]:
        name = key.title()
        return (
            {"key": key, "name": name, "department": "legal", "after": ["bd"]}
            | more
            | {"tasks": [{"name": f"{name} task", "performer": legal1} | task]}
        )

    approval = {
        "chain": [{"approver": {"department": "legal", "level": 2}}],
        "allow_self": True,
        "on_reject": on_reject,
    }
    data["flows"][0]["stages"] = [
        bd,
        stage("kyc", {"id": "kyc_check", "approval": approval}),
        stage(
            "finance",
            {"id": "fin_setup"},
            after=[{"stage": "kyc", "needs": "ended"}],
            run_if={"stage": "kyc", "is": "completed"},
        ),
        stage("site", {"id": "site_survey"}),
    ]
    return data


def watched(**watch: Any) -> dict[str, Any]:
    """Issue 249: BD fills the budget, then revises it; a watch on the BD stage opens a CFO
    approval (legal L2 here) when the budget goes above ₹50 L."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["fields"]["bud_total"] = {"type": "currency", "label": "Budget"}
    data["forms"]["budget"] = {
        "sections": [{"key": "b", "title": "Budget", "rows": [[{"field": "bud_total"}]]}]
    }
    bd = data["flows"][0]["stages"][0]
    bd["tasks"] = [
        {"id": "bd_task", "name": "BD task", "performer": {"initiator": True}, "form": "budget"},
        {"id": "bd_revise", "name": "Revise", "performer": {"initiator": True}, "form": "budget"},
    ]
    cfo = {"id": "cfo_ok", "name": "CFO approval", "performer": {"department": "legal", "level": 2}}
    bd["watch"] = [
        {
            "key": "bud_high",
            "when": {"field": "bud_total", "op": "gt", "value": 5000000},
            "then": {"add_step": cfo},
        }
        | watch
    ]
    return data


def cleaned(to: str = "@close") -> dict[str, Any]:
    """Issue 247: BD (cleanup: refund the deposit), Legal (cleanup: cancel the agreement), then
    Design, each of which can close (or reject, `to`) the case; the case can be withdrawn too."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    flow = data["flows"][0]
    flow["controls"] = {"withdraw": {"who": [{"initiator": True}]}}
    bd, legal = flow["stages"]
    legal1 = {"department": "legal", "level": 1}
    reject = {"id": "reject", "label": "Reject", "to": to}
    bd["tasks"][0]["outcomes"] = [{"id": "approve", "label": "Approve"}, reject]
    legal["tasks"][0]["outcomes"][1]["to"] = to
    bd["cleanup"] = [{"id": "refund_deposit", "name": "Refund deposit", "performer": legal1}]
    legal["cleanup"] = [{"id": "cancel_agreement", "name": "Cancel agreement", "performer": legal1}]
    design = {
        "key": "design",
        "name": "Design",
        "department": "legal",
        "after": ["legal"],
        "tasks": [
            {
                "id": "design_review",
                "name": "Design review",
                "performer": legal1,
                "outcomes": [{"id": "approve", "label": "Approve"}, reject],
            }
        ],
    }
    flow["stages"].append(design)
    return data


def milestones(outcome: str | None = None) -> dict[str, Any]:
    """#409: BD, then Legal (Sign LOI, approved by Legal L2 and skipped when `skip_loi`, then
    Register); Design from the start beside them; Fit-out after Design and the LOI's signing, or
    Legal's end without it (`needs: ended`, what a trigger meant before #546)."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["fields"]["skip_loi"] = {"type": "yes_no", "label": "Skip the LOI"}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "skip_loi"}])
    bd = data["flows"][0]["stages"][0]
    sign: dict[str, Any] = {
        "id": "sign_loi",
        "name": "Sign LOI",
        "performer": legal1,
        "skip_if": {"field": "skip_loi", "op": "is_true"},
    }
    if outcome is None:
        sign["approval"] = {
            "chain": [{"approver": {"department": "legal", "level": 2}}],
            "allow_self": True,
            "on_reject": "end_stage",
        }
    else:
        sign["outcomes"] = [{"id": "signed", "label": "Signed"}, {"id": "hold", "label": "Hold"}]
    ref: dict[str, Any] = {"stage": "legal", "step": "sign_loi", "needs": "ended"}
    if outcome is not None:
        ref["outcome"] = outcome
    data["flows"][0]["stages"] = [
        bd,
        {"key": "legal", "name": "Legal", "department": "legal", "after": ["bd"],
         "tasks": [sign, {"id": "register", "name": "Register", "performer": legal1}]},
        {"key": "design", "name": "Design", "department": "bd",
         "tasks": [{"id": "design_task", "name": "Design", "performer": {"initiator": True}}]},
        {"key": "fitout", "name": "Fit-out", "department": "legal",
         "after": [{"stage": "design", "needs": "ended"}, ref],
         "tasks": [{"id": "build", "name": "Build", "performer": legal1}]},
    ]  # fmt: skip
    return data


def triggers(if_not_met: Any = None, *, each: bool = False) -> dict[str, Any]:
    """#546: stage A's four steps at once, A1 (skipped by `skip_a1`) and A2 each approved by Legal
    L2; stage B when A1 and A2 succeed; stage C once B has ended. `each`: A1 runs once per
    market."""
    legal1 = {"department": "legal", "level": 1, "or_above": True}
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["fields"]["skip_a1"] = {"type": "yes_no", "label": "Skip A1"}
    rows = data["forms"]["start"]["sections"][0]["rows"]
    rows.append([{"field": "skip_a1"}])

    def step(key: str, **more: Any) -> dict[str, Any]:
        return {"id": key, "name": key.upper(), "performer": legal1} | more

    approval = {
        "chain": [{"approver": {"department": "legal", "level": 2}}],
        "allow_self": True,
        "on_reject": "reject_case" if each else "end_stage",
    }
    a1 = step("a1", approval=approval, skip_if={"field": "skip_a1", "op": "is_true"})
    if each:
        data["fields"]["markets"] = {
            "type": "multi_select",
            "label": "Markets",
            "options": [{"id": "north", "label": "North"}, {"id": "south", "label": "South"}],
        }
        rows.append([{"field": "markets"}])
        a1 = {"key": "per_market", "for_each": "markets", "steps": [a1]}
    lanes = [[a1], [step("a2", approval=approval)], [step("a3")], [step("a4")]]
    b = {
        "key": "b",
        "name": "B",
        "department": "legal",
        "after": [{"stage": "a", "step": "a1"}, {"stage": "a", "step": "a2"}],
        "tasks": [step("b1")],
    }
    if if_not_met is not None:
        b["if_not_met"] = if_not_met
    data["flows"][0]["stages"] = [
        {
            "key": "a",
            "name": "A",
            "department": "legal",
            "tasks": [{"key": "all_a", "lanes": lanes}],
        },
        b,
        {
            "key": "c",
            "name": "C",
            "department": "legal",
            "after": [{"stage": "b", "needs": "ended"}],
            "tasks": [step("c1")],
        },
    ]
    return data


def some_of(at_least: int, if_not_met: Any = None, *, apart: bool = False) -> dict[str, Any]:
    """Issue 547: `triggers`, but B starts after any `at_least` of A1 to A4. `apart`: each of the
    four is approved by Legal L2, in a stage of its own that a reject ends."""
    data = triggers(if_not_met)
    stages = data["flows"][0]["stages"]
    where = dict.fromkeys(("a1", "a2", "a3", "a4"), "a")
    if apart:
        lanes = stages.pop(0)["tasks"][0]["lanes"]
        for [step] in lanes:
            step["approval"] = lanes[1][0]["approval"]
        stages[:0] = [
            {"key": f"s{i}", "name": f"S{i}", "department": "legal", "tasks": lane}
            for i, lane in enumerate(lanes, 1)
        ]
        where = {k: f"s{k[1]}" for k in where}
    b = next(s for s in stages if s["key"] == "b")
    b["after"] = [{"any": [{"stage": s, "step": k} for k, s in where.items()]}]
    b["after"][0]["at_least"] = at_least
    return data


def step_triggers(**more: dict[str, Any]) -> dict[str, Any]:
    """Issue 548: `triggers`' stage A (A1 to A4 at once), and stage B beside it from the start, its
    five steps at once, each with triggers of its own: B1 after A1 and A2, B2 after A3, B3 after
    B1, B4 after A4 or A3, B5 after the whole of A. `more`: what else a step says, by its id."""
    data = triggers()
    stages = data["flows"][0]["stages"]
    after: dict[str, list[Any]] = {
        "b1": [{"stage": "a", "step": "a1"}, {"stage": "a", "step": "a2"}],
        "b2": [{"stage": "a", "step": "a3"}],
        "b3": [{"stage": "b", "step": "b1"}],
        "b4": [{"any": [{"stage": "a", "step": "a4"}, {"stage": "a", "step": "a3"}]}],
        "b5": ["a"],
    }
    [b1] = stages[1]["tasks"]
    # every one can fail: a reject of A1 or A2 ends A, its other steps too
    steps = [
        {**b1, "id": k, "name": k.upper(), "after": a, "if_not_met": "skip"} | more.get(k, {})
        for k, a in after.items()
    ]
    del stages[1]["after"]
    stages[1]["tasks"] = [{"key": "all_b", "lanes": [[x] for x in steps]}]
    return data


def handed_over(if_not_met: Any = "skip") -> dict[str, Any]:
    """Issue 483: `triggers`, where B waits only for A1, whose form gives a score and an owner.
    B runs above 50, and B1 is the owner's when Legal says yes on A1."""
    data = triggers(if_not_met)
    number = {"type": "number", "label": "Score", "required": True}
    data["fields"] |= {
        "score": number,
        "owner": {"type": "user", "label": "Owner", "required": True},
    }
    rows = [[{"field": "score"}], [{"field": "owner"}]]
    data["forms"]["a1"] = {"sections": [{"key": "s", "title": "A1", "rows": rows}]}
    a, b = data["flows"][0]["stages"][:2]
    yes = [{"id": "yes", "label": "Yes"}, {"id": "maybe", "label": "Maybe"}]
    a["tasks"][0]["lanes"][0][0] |= {"form": "a1", "outcomes": yes}
    b["after"] = b["after"][:1]
    b["run_if"] = {"field": "score", "op": "gt", "value": 50}
    b["tasks"] = [
        {"id": "b1", "name": "B1", "performer": {"from_field": "owner"}, "show": ["score"]},
        {
            "id": "b2",
            "name": "B2",
            "performer": {"department": "legal", "level": 1},
            "skip_if": {"outcome": {"task": "a1", "is": "yes"}},
        },
    ]
    return data


BIG = {"field": "amount", "op": "gt", "value": 1000000}
YES = {"id": "approve", "label": "Approve"}
NO = {"id": "reject", "label": "Reject", "to": "@close", "comment_required": True}


def decided(
    outcomes: list[dict[str, Any]], routes: list[dict[str, Any]], **task: Any
) -> dict[str, Any]:
    """TWO_STAGE with an amount on its start form, its legal review these buttons and routes, and
    two steps after it: `sign`, then `finance_check`."""
    out = copy.deepcopy(TWO_STAGE)
    out["schema_version"] = 7
    out["fields"]["amount"] = {"type": "number", "label": "Amount"}
    out["forms"]["start"]["sections"][0]["rows"].append([{"field": "amount"}])
    steps = out["flows"][0]["stages"][1]["tasks"]
    steps[0] |= {"outcomes": outcomes, "route": routes, **task}
    who = {"department": "legal", "level": 1}
    steps += [
        {"id": "sign", "name": "Sign", "performer": who},
        {"id": "finance_check", "name": "Finance check", "performer": who},
    ]
    return out


def four_teams(how: str = "approval", others: str | None = None) -> dict[str, Any]:
    """Issue 552: after BD, four teams work at once in Check: Legal, whose step ends the stage as
    rejected (`how`: its approval's reject, a button, a route or a missed deadline); Finance, a
    budget with an approval and then a PO; Projects and IT. Handover follows Check however it
    ended. `others`: what a rejection does to the other teams."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    legal1, legal2 = ({"department": "legal", "level": n} for n in (1, 2))
    data["fields"] |= {
        "budget": {"type": "number", "label": "Budget"},
        "score": {"type": "number", "label": "Score"},
    }
    for key in ("budget", "score"):
        row = {"key": key, "title": key.title(), "rows": [[{"field": key}]]}
        data["forms"][key] = {"sections": [row]}
    says = {} if others is None else {"others": others}

    def step(key: str, **more: Any) -> dict[str, Any]:
        name = key.replace("_", " ").capitalize()
        return {"id": key, "name": name, "performer": legal1, **more}

    def approved(**more: Any) -> dict[str, Any]:
        return {"chain": [{"approver": legal2}], "allow_self": True, **more}

    no = {"id": "no", "label": "No", "to": "@reject_stage", **says}
    low = {"when": {"field": "score", "op": "lt", "value": 30}, "to": "@reject_stage"}
    late = {"after": "P1D", "from": "due", "do": "end_stage", **says}
    ways: dict[str, dict[str, Any]] = {
        "approval": {"approval": approved(on_reject="end_stage", **says)},
        "button": {"outcomes": [{"id": "yes", "label": "Yes"}, no]},
        "route": {"form": "score", "route": [{**low, "label": "Score below 30", **says}]},
        "deadline": {"sla": {"due": "P2D", "on_breach": late}},
    }
    bd, legal = data["flows"][0]["stages"]
    lanes = [
        [step("legal_check", **ways[how]), step("legal_sign")],
        [step("fin_budget", form="budget", approval=approved()), step("fin_po")],
        [step("projects")],
        [step("it")],
    ]
    check = {**legal, "key": "check", "name": "Check", "tasks": [{"key": "teams", "lanes": lanes}]}
    after = {**legal, "key": "handover", "name": "Handover", "tasks": [step("hand_over")]}
    after["after"] = [{"stage": "check", "needs": "ended"}]
    data["flows"][0]["stages"] = [bd, check, after]
    return data

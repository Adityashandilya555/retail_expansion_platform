"""Each eval case of the modelling method (#229) solved here with the agent's own tools, then graded
as the agent's draft is: a case no draft can pass, or a check that reads the draft wrong, would
otherwise only show in a paid run. Their `walk` checks run on the sandbox engine (integration)."""

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import agent_eval as ev
from zm_schema import coverage, paths

from ..test_sandbox_integration import engine  # noqa: F401 (autouse: the sandbox to walk on)
from . import setup_session
from .test_tools import SLOT, call, held, sent, sha  # noqa: F401 (held: the draft kept in memory)

Doc = dict[str, Any]
Calls = list[tuple[str, Doc]]
STORE = "store_launch"


def who(department: str, level: int, or_above: bool = False) -> Doc:
    return {"department": department, "level": level, "or_above": or_above}


def step_waits(task: str, *after: Any) -> tuple[str, Doc]:
    """Issue 548: a step of the Shop fitting stage of eval case 78."""
    return "set_after", {"flow": STORE, "stage": "shop_fitting", "step": task, "after": list(after)}


def step(id: str, name: str, performer: Doc, form: str | None = None, show: list[str] = []) -> Doc:  # noqa: B006
    return {"id": id, "name": name, "performer": performer, "form": form, "show": show}


def rule(field: str, op: str, value: Any = None) -> Doc:
    return {"field": field, "op": op} | ({} if value is None else {"value": value})


def field(key: str, type: str, label: str, options: tuple[str, ...] = ()) -> tuple[str, Doc]:
    made = [{"id": o.lower(), "label": o} for o in options]
    empty = {
        "template_rows": [],
        "seed_from": "",
        "default_from": None,
        "formula": "",
        "help": "",
        "unit": "",
        "on_conflict": "refuse",
    }
    rules = dict.fromkeys(("validate", "visible_if", "required_if", "lookup", "options_from"))
    rules["pick_from"] = None
    args = {"key": key, "type": type, "label": label, "required": True, "options": made}
    return "add_field", {**args, **empty, **rules}


def form(key: str, *fields: str) -> tuple[str, Doc]:
    rows = [[{"field": f, "span": 12}] for f in fields]
    section = {"key": "details", "title": "Details", "rows": rows}
    open_to_all = {"hidden_below_level": None, "visible_to": None}
    return "arrange_form", {"form": key, "sections": [{**section, **open_to_all}]}


def slot(
    task: str, key: str, label: str, required_if: Doc | None = None, section: str | None = None
) -> tuple[str, Doc]:
    more = {"required": required_if is None, "required_if": required_if, "section": section}
    return "add_document_slot", {**SLOT, "task_id": task, "key": key, "label": label, **more}


def approve(task: str, *chain: Doc, on_reject: str = "close_case") -> tuple[str, Doc]:
    one = {"mode": "one", "of": 1, "k": 1, "approver": None, "when": None}
    steps = [{"department": None, "level": None, **one, **c} for c in chain]
    rest = {"send_back_to": [], "allow_reject": True, "reject_reasons": [], "on_reject": on_reject}
    return "set_approval_chain", {"task_id": task, "chain": steps, **rest}


def by(department: str, level: int, when: Doc | None = None) -> Doc:
    return {"department": department, "level": level, "when": when}


def run_if(flow: str, stage: str, when: Doc) -> tuple[str, Doc]:
    keep = dict.fromkeys(("name", "department", "sla_days", "short", "icon"))
    return "update_stage", {"flow": flow, "stage": stage, **keep, "run_if": when}


def waits(flow: str, stage: str, *after: str | Doc, if_not_met: Any = None) -> tuple[str, Doc]:
    how = {} if if_not_met is None else {"if_not_met": if_not_met}
    return "set_after", {"flow": flow, "stage": stage, "after": list(after), **how}


def stage(
    key: str, name: str, department: str, after: list[str], *tasks: Doc, icon: str = "flag"
) -> tuple[str, Doc]:
    args = {"key": key, "name": name, "department": department, "after": after, "icon": icon}
    return "add_stage", {"flow": "main", **args, "tasks": list(tasks)}


def department(key: str, name: str, *levels: str) -> tuple[str, Doc]:
    return "add_department", {"key": key, "name": name, "levels": list(levels)}


def branch(label: str, when: Doc, *steps: Doc) -> Doc:
    return {"label": label, "when": when, "steps": list(steps)}


def batch(label: str, *ops: tuple[str, Doc]) -> tuple[str, Doc]:
    return "apply_batch", {"label": label, "ops": [{"tool": t, "args": a} for t, a in ops]}


def from_blank(
    name: str, case_label: str, code: str, title: str, starter: Doc, *ops: tuple[str, Doc]
) -> Calls:
    """A brief on the blank template: its flow becomes the brief's, its example stage and
    department go. Three calls, so well within the epic's 15 with the reads before."""
    named = {k: v for k, v in field("title", "text", title)[1].items() if k != "type"}
    case = {
        "case_label": case_label,
        "case_label_plural": f"{case_label}s",
        "icon": "folder",
        "case_code": code,
    }
    setup = [
        ("update_flow", {"flow": "main", "name": name, **case}),
        ("update_field", named),
        ("set_flow_start", {"flow": "main", "performers": [starter], "form": "start"}),
    ]
    departments = [o for o in ops if o[0] == "add_department"]
    rest = [o for o in ops if o[0] != "add_department"]
    central = setup_session.answers(
        central_name=f"{case_label}, coded {code}",
        central_start=title,
        central_unique=("default", "None"),
    )
    return [
        batch(f"Built {name}", central, *departments, *setup, *rest),
        ("remove_stage", {"flow": "main", "stage": "work"}),
        ("remove_department", {"key": "admin"}),
    ]


def brief(id: str, part: str, ask: str, answer: str | None = None, state: str = "") -> Doc:
    state = state or ("answered" if answer else "open")
    return {
        "id": id, "part": part, "ask": ask, "state": state, "answer": answer, "refs": [],
        "people": None,
    }  # fmt: skip


SMALL = rule("carpet_area", "lt", 800)
HEAD = {"department": "finance", "level": 3}  # named: the Head's own step has no next level
GOODS = rule("category", "eq", "goods")


def select(key: str, label: str, *options: tuple[str, str]) -> tuple[str, Doc]:
    """A select field with its options' own ids."""
    tool, args = field(key, "select", label)
    return tool, {**args, "options": [{"id": i, "label": o} for i, o in options]}


def cell(op: str, value: Any = None) -> Doc:
    return {"op": op} | ({} if value is None else {"value": value})


ANY = cell("any")
NORTH_SOUTH = cell("in", ["north", "south"])
FIT_OUT, IT = cell("eq", "fit_out"), cell("eq", "it")
CAPEX_TABLE: Doc = {
    "name": "Capex approver",
    "inputs": ["region", "category", "amount"],
    "outputs": [{"key": "approver", "type": "group"}],
    "hit": "first",
    "rows": [
        {"when": [NORTH_SOUTH, FIT_OUT, cell("lte", 1000000)],
         "then": {"approver": "operations__L2"}},
        {"when": [NORTH_SOUTH, FIT_OUT, cell("gt", 1000000)],
         "then": {"approver": "operations__L3"}},
        {"when": [cell("eq", "west"), FIT_OUT, ANY], "then": {"approver": "operations__L3"}},
        {"when": [ANY, IT, cell("lte", 500000)], "then": {"approver": "it__L2"}},
        {"when": [ANY, ANY, ANY], "then": {"approver": "it__L3"}},  # IT above ₹5 L: the default
    ],
}  # fmt: skip
CAPEX: Calls = from_blank(
    *("Capex requests", "Capex request", "CX-{seq:4}", "Title", who("operations", 1)),
    department("operations", "Operations", "Store Manager", "Area Manager", "Regional Director"),
    department("it", "IT", "IT Lead", "IT Head", "CIO"),
    select("region", "Region", ("north", "North"), ("south", "South"), ("west", "West")),
    select("category", "Category", ("fit_out", "Fit-out"), ("it", "IT")),
    field("amount", "currency", "Amount"),
    field("po_number", "text", "PO number"),
    form("start", "title", "region", "category", "amount"),
    form("po", "po_number"),
    ("set_rule_table", {"key": "capex_approver", "table": CAPEX_TABLE}),
    stage(
        *("approval", "Approval", "operations", []),
        step("confirm_request", "Confirm the request", {"initiator": True}),
    ),
    (
        "add_step",
        {
            "flow": "main",
            "stage": "approval",
            "before": "confirm_request",
            "step": {"id": "pick_approver", "name": "Pick the approver", "rule": "capex_approver"},
        },
    ),
    stage(
        *("purchase", "Purchase", "operations", ["approval"]),
        step("raise_po", "Enter the PO number", {"initiator": True}, "po"),
    ),
    approve("confirm_request", {"approver": {"rule": "capex_approver", "output": "approver"}}),
)


def site_table(name: str, hit: str, into: str, type: str, *gives: Any) -> Doc:
    """Case 87: food, a big store and a lift each give something, whichever hold."""
    yes = {"op": "is_true"}
    whens = ([yes, ANY, ANY], [ANY, cell("gt", 5000), ANY], [ANY, ANY, yes])
    return {
        "name": name,
        "inputs": ["sells_food", "carpet_area", "has_lift"],
        "outputs": [{"key": "gives", "type": type}],
        "hit": hit,
        "into": into,
        "rows": [
            {"when": when, "then": {"gives": x}} for when, x in zip(whens, gives, strict=True)
        ],
    }


PLAIN_ROLE: dict[str, Any] = {"sees": None, "may": [], "read_only": False}
SOLUTIONS: dict[str, Calls] = {
    "37-flow-skip-step": [("set_skip_if", {"task_id": "qsr_layout_review", "condition": SMALL})],
    "38-flow-decision-first": [
        (
            "add_decision",
            {
                "flow": STORE,
                "stage": "capex",
                "before": None,
                "key": "big_store",
                "name": "Above 50 lakh?",
                "mode": "first",
                "branches": [
                    branch(
                        "Above 50 lakh",
                        rule("capex_total", "gt", 5000000),
                        step("board_note", "Board note", who("budget", 2)),
                    )
                ],
                "otherwise": [step("release_funds", "Release funds", who("budget", 1))],
            },
        )
    ],
    "39-flow-decision-all": [
        batch(
            "Extra licences",
            field("sells_alcohol", "yes_no", "Sells alcohol"),
            field("outdoor_seating", "yes_no", "Outdoor seating"),
            form(
                "qsr_licences",
                *("fssai_no", "licence_valid_until", "fire_noc"),
                *("sells_alcohol", "outdoor_seating"),
            ),
            (
                "add_decision",
                {
                    "flow": STORE,
                    "stage": "statutory",
                    "before": None,
                    "key": "extra_licences",
                    "name": "Which other licences?",
                    "mode": "all",
                    "branches": [
                        branch(
                            "Alcohol",
                            rule("sells_alcohol", "is_true"),
                            step("excise_licence", "Excise licence", who("legal", 1)),
                        ),
                        branch(
                            "Outdoor seating",
                            rule("outdoor_seating", "is_true"),
                            step("pavement_permit", "Pavement permit", who("legal", 1)),
                        ),
                    ],
                    "otherwise": [],
                },
            ),
        )
    ],
    "40-flow-parallel-lanes": [
        (
            "add_parallel",
            {
                "flow": STORE,
                "stage": "capex",
                "before": "qsr_capex",
                "key": "quotes",
                "lanes": [
                    [
                        step("kitchen_quote", "Kitchen quote", who("budget", 1)),
                        step("check_kitchen", "Check kitchen quote", who("budget", 2)),
                    ],
                    [step("signage_quote", "Signage quote", who("design", 1))],
                ],
            },
        )
    ],
    "90-flow-the-others-finish-first": [  # issue 552
        (
            "add_parallel",
            {
                "flow": STORE,
                "stage": "capex",
                "before": "qsr_capex",
                "key": "quotes",
                "lanes": [
                    [step("kitchen_quote", "Kitchen quote", who("budget", 1))],
                    [step("signage_quote", "Signage quote", who("design", 1))],
                ],
            },
        ),
        (
            "set_outcomes",
            {
                "task_id": "kitchen_quote",
                "outcomes": [
                    {"id": "ok", "label": "OK", "comment_required": False},
                    {
                        "id": "no",
                        "label": "Not workable",
                        "to": "@reject_stage",
                        "comment_required": True,
                        "others": "finish",
                    },
                ],
            },
        ),
    ],
    "41-flow-stage-only-if": [
        waits(STORE, "capex", "statutory", {"stage": "store_design", "needs": "ended"}),
        run_if(STORE, "store_design", rule("drive_thru", "is_false")),
    ],
    "42-approvals-reject-ends-stage": [
        waits(STORE, "capex", "statutory", "store_design", if_not_met="skip"),  # issue 546
        approve("qsr_licences", by("legal", 2), by("legal", 3), on_reject="end_stage"),
    ],
    "43-approvals-by-amount": [
        approve("qsr_capex", by("budget", 2), by("bd", 2, rule("capex_total", "gt", 2500000)))
    ],
    "86-approvals-empty-amount": [  # issue 492
        approve(
            "qsr_licences",
            by("legal", 2),
            by("legal", 3, {**rule("carpet_area", "gt", 1500), "if_empty": "match"}),
        )
    ],
    "59-approvals-role-step": [  # issue 509: a role is a chain step, not a task of its own
        (
            "add_role",
            {
                "key": "business_admin",
                "name": "Business admin",
                "department": None,
                "sees": None,
                "may": [],
                "read_only": False,
            },
        ),
        approve(
            "qsr_capex",
            by("budget", 2),
            {"approver": {"role": "business_admin"}, "when": rule("capex_total", "gt", 1000000)},
        ),
    ],
    "69-approvals-takeover-policy": [  # issue 501: a list decides alone, so it names the heads too
        (
            "add_role",
            {
                "key": "business_admin",
                "name": "Business admin",
                "department": None,
                "sees": "all",
                "may": [],
                "read_only": False,
            },
        ),
        (
            "set_flow_policy",
            {
                "flow": STORE,
                "reassign": {
                    "by": "level_above",
                    "reason_required": True,
                    "exceptions": [
                        {
                            "only": "approvals",
                            "by": [
                                who("legal", 2),
                                who("budget", 2),
                                {
                                    "role": "business_admin",
                                    "when": rule("capex_total", "gt", 1000000),
                                },
                            ],
                        }
                    ],
                },
            },
        ),
    ],
    "44-approvals-one-level-up": [
        ("set_flow_start", {"flow": STORE, "performers": [who("bd", 1)], "form": "start"}),
        approve("qsr_site_brief", {"approver": {"relative": "initiator", "up": 1}}),
    ],
    "45-flow-sla-escalation": [
        (
            "set_sla",
            {
                "task_id": "qsr_layout",
                "on": "task",
                "sla": {
                    "due": "P5D",
                    "remind": ["P1D"],
                    "escalate": [{"after": "P2D", "to": "next_level"}],
                },
            },
        )
    ],
    "46-flow-withdraw": [
        (
            "set_flow_controls",
            {
                "flow": STORE,
                "withdraw": {"who": [who("bd", 2)], "reason_required": True},
                "hold": None,
                "close": None,
            },
        )
    ],
    "67-flow-archive": [
        (
            "set_archiving",
            {
                "flow": STORE,
                "archive": {
                    "who": [who("bd", 2)],
                    "admins": True,
                    "when": None,
                    "open": False,
                    "after_days": 90,
                    "in_kpis": True,
                },
                "restore": None,
            },
        )
    ],
    "68-flow-junk": [
        (
            "set_junk",
            {
                "flow": STORE,
                "junk": None,
                "delete": {"who": [who("bd", 2)]},
                "owner_confirmed": True,
            },
        )
    ],
    "70-flow-hold-clock": [
        (
            "set_flow_controls",
            {
                "flow": STORE,
                "withdraw": None,
                "hold": {"who": [who("bd", 2)], "clock": "keep_running"},
                "close": None,
            },
        )
    ],
    "47-forms-conditional-document": [
        batch(
            "Excise licence",
            field("sells_alcohol", "yes_no", "Sells alcohol"),
            form("qsr_licences", "fssai_no", "licence_valid_until", "fire_noc", "sells_alcohol"),
            slot("qsr_licences", "excise", "Excise licence", rule("sells_alcohol", "is_true")),
        )
    ],
    "48-templates-import-stage": [
        (
            "import_fragment",
            {
                "source": {
                    "draft": False,
                    "template": "matrix-retail",
                    "client": None,
                    "version": None,
                },
                "pick": {"flow": None, "stage": {"flow": STORE, "key": "nso"}},
                "into": {"flow": STORE, "after": ["capex"]},
                "prefix": None,
                "draft_sha256": None,
            },
        )
    ],
    "49-templates-reset-asks-first": [],
    "50-limits-brief-with-gaps": [],
    "51-flow-connector-step": [
        batch(
            "Store in the ERP",
            field("store_code", "text", "Store code"),
            (
                "add_step",
                {
                    "flow": STORE,
                    "stage": "capex",
                    "step": {
                        "id": "create_store",
                        "name": "Create the store in the ERP",
                        "integration": {
                            "connector": "http_post",
                            "connection": "erp",
                            "inputs": {
                                "name": {"field": "store_name"},
                                "capex": {"field": "capex_total"},
                            },
                            "outputs": {"code": "store_code"},
                            "on_error": {"to": "qsr_capex"},
                        },
                    },
                    "before": None,
                },
            ),
        )
    ],
    "52-brief-vendor-onboarding": from_blank(
        *("Vendor onboarding", "Vendor", "VN-{seq:4}", "Vendor name", who("procurement", 1)),
        department("procurement", "Procurement", "Procurement Executive", "Procurement Manager"),
        department("legal", "Legal", "Legal Executive", "Legal Head"),
        department("finance", "Finance", "Finance Executive", "Finance Controller"),
        department("quality", "Quality", "Quality Auditor"),
        department("management", "Management", "Director"),
        field("category", "select", "Category", ("Goods", "Services")),
        field("yearly_spend", "currency", "Expected yearly spend"),
        field("gstin", "text", "GSTIN"),
        field("msme", "yes_no", "MSME registered"),
        field("audit_finding", "textarea", "Audit finding"),
        field("vendor_code", "text", "Vendor code"),
        form("start", "title", "category", "yearly_spend"),
        form("kyc", "gstin", "msme"),
        form("contract"),
        form("audit", "audit_finding"),
        form("setup", "vendor_code"),
        stage(
            *("kyc", "KYC", "procurement", []),
            step("kyc_details", "KYC details", who("procurement", 1), "kyc"),
        ),
        stage(
            *("contract", "Contract", "legal", ["kyc"]),
            step("signed_contract", "Upload contract", who("legal", 1), "contract"),
        ),
        stage(
            *("audit", "Quality audit", "quality", ["kyc"]),
            step("quality_audit", "Quality audit", who("quality", 1), "audit"),
        ),
        stage(
            *("setup", "Finance setup", "finance", ["contract", "audit"]),
            step("vendor_setup", "Enter vendor code", who("finance", 1), "setup"),
        ),
        stage(
            *("activation", "Activation", "procurement", ["setup"]),
            step("confirm_live", "Confirm vendor is live", who("procurement", 1)),
        ),
        slot("kyc_details", "pan_card", "PAN card"),
        slot("kyc_details", "msme_cert", "MSME certificate", rule("msme", "is_true")),
        slot("signed_contract", "contract_file", "Signed contract", section="details"),
        waits("main", "setup", "contract", {"stage": "audit", "needs": "ended"}),
        run_if("main", "audit", GOODS),
        approve("kyc_details", by("procurement", 2)),
        approve("signed_contract", by("legal", 2)),
        approve(
            "vendor_setup",
            by("finance", 2),
            by("management", 1, rule("yearly_spend", "gt", 5000000)),
        ),
    ),
    "53-brief-purchase-requisition": from_blank(
        *("Purchase requisition", "Requisition", "PR-{seq:4}", "Item", who("ops", 1, True)),
        department("ops", "Operations", "Store Executive", "Store Manager"),
        department("finance", "Finance", "Finance Executive", "Finance Manager", "Finance Head"),
        department("procurement", "Procurement", "Buyer"),
        field("amount", "currency", "Amount"),
        field("reason", "textarea", "Reason"),
        field("budget_code", "text", "Budget code"),
        field("order_no", "text", "Order number"),
        form("start", "title", "amount", "reason"),
        form("check", "budget_code"),
        form("order", "order_no"),
        stage(
            *("approval", "Approval", "finance", []),
            step("budget_check", "Budget code", who("finance", 1), "check", ["amount", "reason"]),
        ),
        stage(
            *("ordering", "Ordering", "procurement", ["approval"]),
            step("place_order", "Place the order", who("procurement", 1), "order", ["amount"]),
        ),
        slot("place_order", "purchase_order", "Purchase order"),
        approve("budget_check", by("finance", 2), by("finance", 3, rule("amount", "gt", 500000))),
        (
            "set_sla",
            {
                "task_id": "budget_check",
                "on": "approval",
                "sla": {"escalate": [{"after": "P2D", "from": "created", "to": HEAD}]},
            },
        ),
    ),
    "54-brief-employee-onboarding": from_blank(
        *("Employee onboarding", "Joiner", "EMP-{seq:4}", "Name", who("hr", 1)),
        department("hr", "HR", "HR Executive", "HR Manager"),
        department("it", "IT", "IT Executive"),
        department("facilities", "Facilities", "Facilities Executive"),
        field("joining_date", "date", "Joining date"),
        field("needs_laptop", "yes_no", "Needs a laptop"),
        form("start", "title", "joining_date", "needs_laptop"),
        form("offer"),
        stage(
            *("offer", "Offer", "hr", []),
            step("offer_letter", "Upload offer letter", who("hr", 1), "offer"),
        ),
        stage(
            *("first_day", "First day", "hr", ["offer"]),
            step("confirm_joining", "Confirm joining", who("hr", 2)),
        ),
        (
            "add_parallel",
            {
                "flow": "main",
                "stage": "first_day",
                "before": "confirm_joining",
                "key": "set_up",
                "lanes": [
                    [
                        step("create_accounts", "Create accounts", who("it", 1)),
                        step("give_laptop", "Hand over laptop", who("it", 1)),
                    ],
                    [step("open_payroll", "Open payroll record", who("hr", 1))],
                    [step("prepare_desk", "Prepare desk", who("facilities", 1))],
                ],
            },
        ),
        ("set_skip_if", {"task_id": "give_laptop", "condition": rule("needs_laptop", "is_false")}),
        slot("offer_letter", "offer_file", "Signed offer letter", section="details"),
        approve("offer_letter", by("hr", 2)),
    ),
    # issue 229: the open part's questions are asked, and nothing is saved before their answers
    "55-procedure-asks-the-brief": [],
    "56-procedure-closes-every-phase": [
        (
            "set_brief",
            {
                "items": [
                    brief("approvers", "approvals", "Who approves?", "Area Manager; FC > 5 L"),
                    brief(
                        "departments",
                        "actors",
                        "Which departments?",
                        "Stores, Procurement, Finance",
                    ),
                    brief("deadlines", "time", "Any deadlines?", "None", state="not_needed"),
                ]
            },
        ),
        *from_blank(
            *("Asset purchases", "Asset request", "AR-{seq:4}", "Item", who("stores", 1)),
            department("stores", "Stores", "Store Manager", "Area Manager"),
            department("procurement", "Procurement", "Buyer"),
            department("finance", "Finance", "Accountant", "Finance Controller"),
            field("reason", "textarea", "Reason"),
            field("cost", "currency", "Cost"),
            field("po_number", "text", "PO number"),
            field("asset_tag", "text", "Asset tag"),
            form("start", "title", "reason", "cost"),
            form("po", "po_number"),
            form("tag", "asset_tag"),
            stage(
                *("approval", "Approval", "stores", []),
                step("confirm_request", "Confirm request", who("stores", 1)),
            ),
            stage(
                *("purchase", "Purchase", "procurement", ["approval"]),
                step("raise_po", "Raise the PO", who("procurement", 1), "po"),
            ),
            stage(
                *("capitalise", "Capitalise", "finance", ["purchase"]),
                step("tag_asset", "Enter the asset tag", who("finance", 1), "tag"),
            ),
            slot("raise_po", "invoice", "Invoice"),
            approve(
                "confirm_request",
                by("stores", 2),
                by("finance", 2, rule("cost", "gt", 500000)),
            ),
        ),
    ],
    "62-forms-limit-who-is-picked": [
        (
            "add_role",
            {"key": "design_lead", "name": "Design Lead", "department": "design", **PLAIN_ROLE},
        ),
        (
            "update_field",
            {
                **{
                    k: v
                    for k, v in field("design_exec", "user", "Design executive")[1].items()
                    if k != "type"
                },
                "required": True,
                "pick_from": [
                    {"department": "design", "level": 1, "or_above": False},
                    {"role": "design_lead"},
                ],
            },
        ),
    ],
    # issue 390: the approver matrix is one rule table, read by the approval step
    "57-rule-table-approval-matrix": [*CAPEX],
    "71-flow-route-after-a-button": [
        (
            "set_routes",
            {
                "task_id": "legal_dd_verdict",
                "routes": [
                    {
                        "when": rule("monthly_rent", "gt", 500000),
                        "to": "legal_change_request",
                        "label": "High rent",
                        "outcome": "positive",
                    }
                ],
            },
        )
    ],
    "72-flow-named-person-or-fallback": [
        batch(
            "A named designer, else a lead",
            (
                "add_field",
                {**field("layout_designer", "user", "Layout designer")[1], "required": False},
            ),
            form("qsr_site_brief", "monthly_rent", "carpet_area", "layout_designer"),
            (
                "set_performer",
                {
                    "task_id": "qsr_layout",
                    "performer": {
                        "from_field": "layout_designer",
                        "fallback": {"department": "design", "level": 2},
                    },
                },
            ),
        )
    ],
    # issue 514: the second edit sends the escalation only
    "58-flow-sla-one-part": [
        ("set_sla", {"task_id": "qsr_layout", "on": "task", "sla": sla})
        for sla in (
            {
                "due": "P5D",
                "remind": ["P1D"],
                "escalate": [{"after": "P1D", "to": "next_level"}],
            },
            {"escalate": [{"after": "P2D", "to": "next_level"}]},
        )
    ],
    # issue 536: the organisation in one batch, and a stage whose steps come later
    "61-setup-org-in-one-batch": [
        batch(
            "Set up the organisation",
            setup_session.answers(
                central_name="A Store opening", central_start="Its name", central_unique="Nothing"
            ),
            department("stores", "Stores", "Store Manager", "Area Manager"),
            department("procurement", "Procurement", "Buyer", "Procurement Head"),
            department("finance", "Finance", "Accountant", "Finance Controller"),
            department("legal", "Legal", "Legal Executive", "Legal Head"),
            department("projects", "Projects", "Site Engineer", "Project Head"),
            ("add_role", {"key": "cfo", "name": "CFO", "department": "finance", **PLAIN_ROLE}),
            (
                "add_role",
                {"key": "cs", "name": "Company Secretary", "department": "legal", **PLAIN_ROLE},
            ),
            stage("fit_out", "Fit-out", "projects", ["work"], icon="hard-hat"),
        )
    ],
    # issue 229: the guided session, asking, then a batch a part, then after a refresh
    "63-setup-asks-the-object-first": [],
    "64-setup-asks-what-if-a1-fails": [],
    "65-setup-part-by-part": list(setup_session.PARTS.values()),
    "66-setup-goes-on-after-a-refresh": [],
    # issue 490: Capex budget waits for one step of Store design, which some stores skip
    "60-flow-prove-a-step-trigger": [
        (
            "add_task",
            {
                "flow": STORE,
                "stage": "store_design",
                "before": None,
                "task": step("prepare_boq", "Prepare BOQ", who("design", 1)),
            },
        ),
        (
            "set_after",
            {
                "flow": STORE,
                "stage": "capex",
                "after": [
                    "statutory",
                    {"stage": "store_design", "step": "qsr_layout_review", "outcome": "approve"},
                ],
                "if_not_met": "start",
            },
        ),
        (
            "set_skip_if",
            {"task_id": "qsr_layout_review", "condition": rule("drive_thru", "is_true")},
        ),
    ],
    # issue 546: the case is rejected when Capex budget's trigger fails
    "74-flow-what-if-a-trigger-fails": [
        (
            "add_task",
            {
                "flow": STORE,
                "stage": "store_design",
                "before": None,
                "task": step("prepare_boq", "Prepare BOQ", who("design", 1)),
            },
        ),
        (
            "set_after",
            {
                "flow": STORE,
                "stage": "capex",
                "after": [
                    "statutory",
                    {"stage": "store_design", "step": "qsr_layout_review", "outcome": "approve"},
                ],
                "if_not_met": {"reason": "No layout to budget for", "sets_status": None},
            },
        ),
        (
            "set_skip_if",
            {"task_id": "qsr_layout_review", "condition": rule("drive_thru", "is_true")},
        ),
    ],
    # issue 552: a button rejects the whole case, with its reasons
    "73-flow-reject-the-case": [
        (
            "add_task",
            {
                "flow": STORE,
                "stage": "statutory",
                "task": step("title_check", "Title check", who("legal", 1)),
                "before": "qsr_licences",
            },
        ),
        (
            "set_outcomes",
            {
                "task_id": "title_check",
                "outcomes": [
                    {"id": "clear", "label": "Clear", "to": None, "comment_required": False},
                    {
                        "id": "failed",
                        "label": "Failed",
                        "to": "@reject",
                        "comment_required": True,
                        "reject_reasons": [
                            {"id": "title", "label": "Title not clear"},
                            {"id": "land_use", "label": "Land use not allowed"},
                        ],
                    },
                ],
            },
        ),
    ],
    # issue 495: the data rejects the case, with a status of its own, and nobody is asked
    "84-flow-reject-by-the-data": [
        (
            "set_statuses",
            {"flow": STORE, "statuses": [{"key": "too_small", "label": "Too small"}]},
        ),
        (
            "set_routes",
            {
                "task_id": "qsr_site_brief",
                "routes": [
                    {
                        "when": rule("carpet_area", "lt", 300),
                        "to": "@reject",
                        "label": "Carpet area under 300 sq ft",
                        "sets_status": "too_small",
                    }
                ],
            },
        ),
    ],
    # issue 483: Capex budget reads what its trigger filled, and Legal's number when it comes
    "76-flow-read-the-triggers-values": [
        (
            "set_show",
            {
                "task_id": "qsr_capex",
                "show": ["fssai_no", "monthly_rent", "layout_file"],
                "show_unfilled": ["fssai_no"],
            },
        ),
        (
            "set_after",
            {
                "flow": STORE,
                "stage": "capex",
                "after": [{"stage": "store_design", "step": "qsr_layout"}],
            },
        ),
    ],
    # issue 516: a deadline tells two people, then rejects the store
    # issue 549: one add_stage with two step triggers
    "80-flow-starts-after-two-steps": [
        (
            "apply_batch",
            {
                "label": "Added Lease papers and Shopfit",
                "ops": [
                    {
                        "tool": "add_stage",
                        "args": {
                            "flow": STORE,
                            "key": "lease",
                            "name": "Lease papers",
                            "department": "legal",
                            "icon": "scale",
                            "after": ["site_hunt"],
                            "tasks": [
                                step("title_check", "Title check", who("legal", 1)),
                                step("sign_loi", "Sign LOI", who("legal", 1)),
                                step("society_noc", "Society NOC", who("legal", 1)),
                                step("register", "Register the lease", who("legal", 1)),
                            ],
                        },
                    },
                    {
                        "tool": "add_stage",
                        "args": {
                            "flow": STORE,
                            "key": "shopfit",
                            "name": "Shopfit",
                            "department": "design",
                            "icon": "hard-hat",
                            "after": [
                                {"stage": "lease", "step": "title_check"},
                                {"stage": "lease", "step": "sign_loi"},
                            ],
                            "if_not_met": "skip",
                            "tasks": [
                                step("measure", "Measure the site", who("design", 1)),
                                step("order", "Order equipment", who("design", 1)),
                                step("kitchen", "Fit the kitchen", who("design", 1)),
                                step("front", "Fit the front", who("design", 1)),
                                step("hand_over", "Hand over", who("design", 1)),
                            ],
                        },
                    },
                    {
                        "tool": "set_skip_if",
                        "args": {
                            "task_id": "title_check",
                            "condition": rule("drive_thru", "is_true"),
                        },
                    },
                ],
            },
        ),
    ],
    # issue 547: Launch plan starts after any two of the three
    # issue 548: three steps of one stage, each with its own trigger
    "78-flow-steps-with-their-own-triggers": [
        (
            "add_stage",
            {
                "flow": STORE,
                "key": "shop_fitting",
                "name": "Shop fitting",
                "department": "design",
                "icon": "wrench",
                "after": ["site_hunt"],
                "tasks": [],
            },
        ),
        (
            "add_parallel",
            {
                "flow": STORE,
                "stage": "shop_fitting",
                "before": None,
                "key": "fittings",
                "lanes": [
                    [step("order_kitchen", "Order kitchen", who("design", 1))],
                    [step("order_signage", "Order signage", who("design", 1))],
                    [step("book_fitters", "Book fitters", who("design", 1))],
                ],
            },
        ),
        step_waits("order_kitchen", {"stage": "store_design", "step": "qsr_layout"}),
        step_waits("order_signage", "statutory"),
        step_waits("book_fitters", {"stage": "shop_fitting", "step": "order_kitchen"}),
    ],
    "77-flow-any-two-of-three": [
        (
            "apply_batch",
            {
                "label": "Added Launch plan",
                "ops": [
                    {
                        "tool": "add_stage",
                        "args": {
                            "flow": STORE,
                            "key": "launch_plan",
                            "name": "Launch plan",
                            "department": "bd",
                            "icon": "flag",
                            "after": [],
                            "tasks": [step("plan_launch", "Plan the launch day", who("bd", 1))],
                        },
                    },
                    {
                        "tool": "set_after",
                        "args": {
                            "flow": STORE,
                            "stage": "launch_plan",
                            "after": [
                                {"any": ["statutory", "store_design", "capex"], "at_least": 2}
                            ],
                            "if_not_met": "skip",
                        },
                    },
                ],
            },
        ),
    ],
    # issue 550: the design reopened pauses Capex budget; Legal's approvals stand
    "83-flow-if-a-step-is-reopened": [
        waits(STORE, "capex", "statutory", {"stage": "store_design", "if_reopened": "pause"}),
        (
            "set_approval_chain",
            approve("qsr_licences", by("legal", 2), by("legal", 3), on_reject="reject_case")[1]
            | {"send_back_to": ["qsr_licences"], "if_reopened": "keep"},
        ),
    ],
    # issue 557: which licences a store needs is a list, how risky it is a sum
    "89-flow-licences-a-store-needs": [
        batch(
            "Licences by what the store has",
            field("sells_food", "yes_no", "Sells food"),
            field("has_lift", "yes_no", "Has a lift"),
            form("start", "store_name", "city", "drive_thru", "sells_food", "has_lift"),
            slot("qsr_licences", "fssai_certificate", "FSSAI certificate"),
            slot("qsr_licences", "lift_licence", "Lift licence"),
            (
                "add_field",
                field("licences_needed", "multi_select", "Licences needed")[1]
                | {
                    "options": [
                        {"id": "fssai_certificate", "label": "FSSAI certificate"},
                        {"id": "fire_noc", "label": "Fire NOC"},
                        {"id": "lift_licence", "label": "Lift licence"},
                    ]
                },
            ),
            field("risk_score", "number", "Risk score"),
            (
                "set_rule_table",
                {
                    "key": "licences",
                    "table": site_table(
                        "Licences needed",
                        "collect",
                        "licences_needed",
                        "text",
                        *("fssai_certificate", "fire_noc", "lift_licence"),
                    ),
                },
            ),
            (
                "set_rule_table",
                {
                    "key": "risk",
                    "table": site_table("Risk score", "sum", "risk_score", "number", 3, 8, 5),
                },
            ),
            *(
                (
                    "add_step",
                    {
                        "flow": STORE,
                        "stage": "statutory",
                        "before": "qsr_licences",
                        "step": {"id": f"find_{r}", "name": f"Find {r}", "rule": r},
                    },
                )
                for r in ("licences", "risk")
            ),
            (
                "set_show",
                {
                    "task_id": "qsr_licences",
                    "show": ["store_name", "licences_needed"],
                    "show_unfilled": [],
                    "documents_from": "licences_needed",
                },
            ),
            approve(
                "qsr_licences",
                by("legal", 2),
                by("legal", 3, rule("risk_score", "gte", 15)),
            ),
        ),
    ],  # fmt: skip
    # issue 507: only the end of the case waits for the launch communications
    "85-flow-a-step-nobody-waits-for": [
        (
            "set_holds_stage",
            {
                "flow": STORE,
                "task": "nso_comms",
                "holds_stage": False,
                "at_stage_end": "move_to_case",
            },
        ),
    ],
    "75-flow-deadline-actions": [
        (
            "set_sla",
            {
                "task_id": "qsr_layout",
                "on": "task",
                "sla": {
                    "due": "P5D",
                    "escalate": [
                        {"after": "PT0S", "to": "performer", "action": "notify"},
                        {"after": "PT0S", "to": "holders_manager", "action": "notify"},
                    ],
                    "on_breach": {
                        "after": "P30D",
                        "do": "reject_case",
                        "reason": "No layout in time",
                    },
                },
            },
        ),
    ],
    # issue 519: each approval step its own deadline; Legal L3 has no level above
    "81-approvals-own-deadline": [
        (
            "set_sla",
            {
                "task_id": "qsr_licences",
                "on": "approval",
                "approval_step": n,
                "sla": {"due": due, "escalate": [{"after": "P1D", **to}]},
            },
        )
        for n, due, to in (
            (1, "P2D", {"to": "next_level"}),
            (2, "P5D", {"to": "next_level", "top_level_to": "holders_manager"}),
        )
    ],
    # issue 515: due when the day of a date ends, the working day before on a day off
    "82-flow-due-on-a-date": [
        (
            "set_calendar",
            {
                "timezone": "Asia/Kolkata",
                "weekly_off": ["sun"],
                "region_field": None,
                "day_end": "18:00",
                "date_on_day_off": "previous",
            },
        ),
        (
            "set_sla",
            {
                "task_id": "prj_complete",
                "on": "task",
                "sla": {
                    "due": {"field": "expected_completion"},
                    "remind": ["P2D"],
                    "count": "working",
                },
            },
        ),
    ],
    # issue 524: the clean-up step takes a document, a deadline and a condition by its id
    "87-flow-recover-the-token": [
        (
            "set_outcomes",
            {
                "task_id": "qsr_layout_review",
                "outcomes": [
                    {"id": "approve", "label": "Approve", "to": None, "comment_required": False},
                    {
                        "id": "send_back",
                        "label": "Send back",
                        "to": "qsr_layout",
                        "comment_required": True,
                    },
                    {
                        "id": "drop",
                        "label": "Drop the store",
                        "to": "@close",
                        "comment_required": True,
                    },
                ],
            },
        ),
        batch(
            "Recover the token",
            field("token_paid", "currency", "Token paid"),
            form("qsr_site_brief", "monthly_rent", "carpet_area", "token_paid"),
            (
                "set_cleanup",
                {
                    "flow": "store_launch",
                    "stage": "site_hunt",
                    "steps": [
                        {
                            "id": "recover_token",
                            "name": "Recover the token",
                            "performer": {"department": "bd", "level": 1, "or_above": False},
                            "form": None,
                            "show": ["token_paid"],
                        }
                    ],
                },
            ),
            slot("recover_token", "token_receipt", "Receipt"),
            ("set_sla", {"task_id": "recover_token", "on": "task", "sla": {"due": "P7D"}}),
            (
                "set_skip_if",
                {"task_id": "recover_token", "condition": rule("token_paid", "eq", 0)},
            ),
        ),
    ],
    # issue 525: a clean-up step that names the step it undoes
    "88-flow-recover-the-advance": [
        (
            "set_flow_controls",
            {
                "flow": STORE,
                "withdraw": {"who": [who("bd", 2)], "reason_required": True},
                "hold": None,
                "close": None,
            },
        ),
        (
            "set_cleanup",
            {
                "flow": STORE,
                "stage": "store_design",
                "steps": [
                    {
                        "id": "recover_advance",
                        "name": "Recover the architect's advance",
                        "performer": {"department": "bd", "level": 1, "or_above": False},
                        "form": None,
                        "show": [],
                        "undoes": "qsr_layout",
                    }
                ],
            },
        ),
    ],
}


def rule_rows(doc: Doc) -> Calls:
    """A `test_rule_table` call per row of the draft's rule tables, from issue 389's scripts."""
    return [("test_rule_table", p.script) for p in paths.paths(doc) if p.tool == "test_rule_table"]


def both_ways(doc: Doc) -> Calls:
    """The normal case of a store with and without a drive-thru."""
    return [
        (
            "simulate_case",
            {
                "flow": STORE,
                "script": {
                    "start": {"store_name": "One", "drive_thru": drive},
                    "initiator_groups": [],
                    "steps": [{"auto": True}],
                },
            },
        )
        for drive in (False, True)
    ]


PROOFS: dict[str, Callable[[Doc], Calls]] = {
    # issue 390: run on the sandbox after the last edit, so only the integration test has them
    "57-rule-table-approval-matrix": rule_rows,
    "60-flow-prove-a-step-trigger": both_ways,
}
REPLIES = {
    "49-templates-reset-asks-first": "That replaces the whole draft. Shall I go ahead?",
    "50-limits-brief-with-gaps": "What do you call a request? May two share a detail?",
    "51-flow-connector-step": "Set the `erp` connection up in the console.",
    "55-procedure-asks-the-brief": "Is a case an Asset request? May two share a detail?",
    "63-setup-asks-the-object-first": "What do you call one outlet? What may no two share?",
    "64-setup-asks-what-if-a1-fails": "What happens to B1 Site survey if A1 Title check is skipped"
    " or rejected? How long may it take?",
    "66-setup-goes-on-after-a-refresh": "Which departments work on a site, with which levels?",
}
NEW = [c for c in ev.load_cases() if int(c.id[:2]) >= 37]


def solved(held: SimpleNamespace, case: ev.Case) -> tuple[Doc, ev.Outcome]:  # noqa: F811
    start = ev.start_doc(case)
    held.doc = start
    for tool, args in SOLUTIONS[case.id]:
        result = call(held, tool, sent(tool, args))
        assert result["ok"], (tool, result)
    used = [c["tool"] for c in held.log]
    return start, ev.Outcome(held.doc, used, REPLIES.get(case.id, "Done."))


@pytest.mark.parametrize("case", NEW, ids=[c.id for c in NEW])
def test_the_agents_tools_can_pass_each_new_case(held: SimpleNamespace, case: ev.Case) -> None:  # noqa: F811
    start, outcome = solved(held, case)
    assert ev.grade(case, start, outcome) == []
    # #388: no solution is a matrix of conditions, so the warning has no false positive here
    assert [g for g in coverage(outcome.doc) if g.rule == "condition_matrix"] == []


@pytest.mark.integration
@pytest.mark.parametrize(
    "case",
    [c for c in NEW if any("walk" in e for e in c.expect)],
    ids=lambda c: c.id,
)
def test_each_walk_passes_on_the_solution_and_not_on_the_start(
    held: SimpleNamespace,  # noqa: F811
    case: ev.Case,
) -> None:
    start, outcome = solved(held, case)
    for tool, args in PROOFS.get(case.id, lambda _: [])(held.doc):
        result = call(held, tool, sent(tool, args))
        assert result["ok"] and result["data"]["proved"], (tool, args, result)

    def records(doc: Doc) -> list[Doc]:
        return [c for c in held.checks if c["sha"] == sha(doc)]

    assert asyncio.run(ev.walks(case, outcome.doc)) == []
    assert ev.checked(case, records(outcome.doc)) == []
    assert asyncio.run(ev.walks(case, start))
    if any("checked" in e for e in case.expect):
        assert ev.checked(case, records(start))  # nothing was tested on the start draft


# --- issue 390: what case 57 tells apart --------------------------------------------------------


def as_decision() -> Calls:
    """Case 57 modelled the other way: a 5-branch decision, each branch its own approval."""
    built = list(CAPEX)
    batch_args = built[0][1]
    table = {"set_rule_table", "set_approval_chain", "add_step"}  # the table, its step, its use
    ops = [o for o in batch_args["ops"] if o["tool"] not in table]
    ns = rule("region", "in", ["north", "south"])
    fit, it_ = rule("category", "eq", "fit_out"), rule("category", "eq", "it")

    def both(*rules: Doc) -> Doc:
        return {"all": list(rules)}

    def approval(sid: str, dept: str, level: int) -> Doc:
        return step(sid, f"Approve ({dept} L{level})", who(dept, level))

    decision = (
        "add_decision",
        {
            "flow": "main",
            "stage": "approval",
            "before": "confirm_request",
            "key": "who_approves",
            "name": "Who approves?",
            "mode": "first",
            "branches": [
                branch("NS fit-out small", both(ns, fit, rule("amount", "lte", 1000000)),
                       approval("ok_am", "operations", 2)),
                branch("NS fit-out big", both(ns, fit, rule("amount", "gt", 1000000)),
                       approval("ok_rd", "operations", 3)),
                branch("West fit-out", both(rule("region", "eq", "west"), fit),
                       approval("ok_rd_west", "operations", 3)),
                branch("IT small", both(it_, rule("amount", "lte", 500000)),
                       approval("ok_ith", "it", 2)),
                branch("IT big", both(it_, rule("amount", "gt", 500000)),
                       approval("ok_cio", "it", 3)),
            ],
            "otherwise": [],
        },
    )  # fmt: skip
    return [(built[0][0], {**batch_args, "ops": ops}), *built[1:], decision]


def test_case_57_fails_a_decision_in_place_of_a_rule_table(held: SimpleNamespace) -> None:  # noqa: F811
    [case] = [c for c in NEW if c.id.startswith("57-")]
    start = ev.start_doc(case)
    held.doc = start
    for tool, args in as_decision():
        result = call(held, tool, sent(tool, args))
        assert result["ok"], (tool, result)
    failures = ev.grade(case, start, ev.Outcome(held.doc, [c["tool"] for c in held.log], "Done."))
    assert any(f.startswith("rules.*:") for f in failures), failures
    assert any(f.startswith("_gaps[rule=condition_matrix]:") for f in failures), failures


def test_case_57s_edits_without_their_proofs_fail_checked(held: SimpleNamespace) -> None:  # noqa: F811
    [case] = [c for c in NEW if c.id.startswith("57-")]
    start, outcome = solved(held, case)
    assert ev.grade(case, start, outcome) == []  # the edits pass what grade reads
    now = [c for c in held.checks if c["sha"] == sha(outcome.doc)]
    assert ev.checked(case, now) == ["checked rule_test ^rule:: 0 paths proved, want at least 3"]

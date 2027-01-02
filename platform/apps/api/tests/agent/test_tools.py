"""Agent tools v1 (#36, and #39's UI tools): one row per tool through `tools.call`, with the
vault's draft row and change log held in memory; bad arguments of every kind; the strict schemas.
The same rows then run against the pilot vault's real log (`pytest -m integration` after
dev-up.sh)."""

import asyncio
import copy
import hashlib
import json
import random
import re
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import jsonpatch
import pytest

from zm_api import connections, decisions, drafts, releases, sandbox
from zm_api.agent import tools
from zm_api.errors import BadRequest, UnprocessableContent
from zm_api.templates import load_templates
from zm_compiler import compile as compile_release
from zm_schema import coverage, migrate, process
from zm_schema.blocks import blocks_in, tasks_in
from zm_schema.conditions import today_in
from zm_schema.models import FieldType, Unit, WorkflowV1
from zm_schema.semantics import FIELD_KEY, engine_names
from zm_schema.versioning import upgrade

from ..test_catalogue import manifests
from ..test_draft import (  # noqa: F401 (pilot: the vault fixture)
    CANT_FILL,
    CHANGES,
    SHOP_ADDRESS,
    canonical,
    pilot,
)
from ..test_publish import Clients, Stack, clients, vault_sql  # noqa: F401
from ..test_publish_unit import matrix_retail

Doc = dict[str, Any]
OWNER = uuid.uuid4()
ZM_FORM = Path(__file__).resolve().parents[4] / "packages" / "zm-forms" / "src" / "ZmForm.tsx"
READ = "<draft_sha256 of the last read>"
"""Stands for the draft's sha256 in an edit's arguments; `agent` puts the one it last got there."""


def stage(doc: Doc, key: str) -> Doc:
    return next(s for s in doc["flows"][0]["stages"] if s["key"] == key)


def ids(doc: Doc, key: str) -> list[Any]:
    """A stage's task ids in order, a block's (#215) as a list."""
    return [
        [t["id"] for t in tasks_in([i])] if "lanes" in i or "branches" in i else i["id"]
        for i in stage(doc, key)["tasks"]
    ]


def task(doc: Doc, task_id: str) -> Doc:
    return next(t for _, t in tools._tasks(doc) if t["id"] == task_id)


def dept(doc: Doc, key: str) -> Doc:
    return next(d for d in doc["org"]["departments"] if d["key"] == key)


def page(doc: Doc, key: str) -> Doc:
    return next(p for p in doc["apps"]["pages"] if p["key"] == key)


def qsr() -> Doc:
    return next(t.workflow for t in load_templates() if t.key == "qsr")


def sent(tool: str, args: Doc) -> Doc:
    """`args` as Claude sends them: an edit also names the draft it read."""
    return {**args, "draft_sha256": READ} if tools.TOOLS[tool].edit else args


MANAGER = {"department": "management", "level": 1, "or_above": False}
SLOT = {
    "accept": ["pdf"],
    "max_mb": 25,
    "required": False,
    "keep_versions": True,
    "required_if": None,
    "min_files": None,
    "max_files": None,
    "section": None,
}


def new(task_id: str) -> Doc:
    """A new task for a block tool (#215)."""
    return {
        "id": task_id,
        "name": task_id.title(),
        "performer": {"initiator": True},
        "form": None,
        "show": [],
    }


def blk(doc: Doc, key: str) -> Doc:
    """A stage block by key (#215)."""
    stages = [s for f in doc["flows"] for s in f["stages"] if "tasks" in s]
    return next(b for s in stages for b in blocks_in(s["tasks"]) if b["key"] == key)


def lane_ids(block: Doc) -> list[list[str]]:
    return [[t["id"] for t in tasks_in(lane)] for lane in block["lanes"]]


SIGNOFF = "nso_signoff_lanes"
NO_NOC = {"not": {"field": "lic_fire_noc", "op": "is_true"}}
BIG = {"field": "site_name", "op": "is_set"}
DECISION = {
    "key": "big",
    "name": "Big site?",
    "mode": "first",
    "branches": [
        {
            "label": "Big",
            "when": BIG,
            "steps": [{"id": "nso_cfo", "name": "Cfo", "performer": {"initiator": True}}],
        }
    ],
}
PAIR = {
    "key": "pair",
    "lanes": [
        [{"id": "nso_a", "name": "A", "performer": {"initiator": True}}],
        [{"id": "nso_b", "name": "B", "performer": {"initiator": True}}],
    ],
}


def _nso(d: Doc) -> list[Doc]:
    return stage(d, "nso")["tasks"]


CIVIL_HIGH = {"field": "bud_civil", "op": "gt", "value": 5000000}
CFO_STEP = {"id": "cfo_ok", "name": "CFO approval", "performer": MANAGER, "form": None, "show": []}
REFUND_STEP = {
    "id": "refund_deposit",
    "name": "Refund deposit",
    "performer": MANAGER,
    "form": None,
    "show": [],
}
RECHECK_STEP = {  # issue 248: a broadcast's step
    "id": "legal_recheck",
    "name": "Re-check licences",
    "performer": MANAGER,
    "form": None,
    "show": [],
}
WATCH = {
    "key": "civil_high",
    "when": CIVIL_HIGH,
    "then": {"add_step": {k: v for k, v in CFO_STEP.items() if v is not None}},
}


def _watching(d: Doc) -> None:
    stage(d, "pe_budget")["watch"] = [copy.deepcopy(WATCH)]


PREP: dict[str, Callable[[Doc], None]] = {
    "update_watch": _watching,  # issue 249: a watch the template doesn't have
    "remove_watch": _watching,
    # #215: blocks the template doesn't have
    "remove_lane": lambda d: blk(d, SIGNOFF)["lanes"].append([dict(PAIR["lanes"][0][0])]),
    "update_decision": lambda d: _nso(d).insert(3, copy.deepcopy(DECISION)),
    "remove_step_block": lambda d: _nso(d).insert(3, copy.deepcopy(PAIR)),
    # an edit that removes what the template always uses finds its target here, so such a row
    # runs on its own (`test_each_edit...`) but not in the one-after-another run, which has none
    "remove_department": lambda d: d["org"]["departments"].append(
        {"key": "ops", "name": "Operations", "levels": [{"n": 1, "name": "Ops Executive"}]}
    ),
    "remove_stage": lambda d: d["flows"][0]["stages"].append(
        {
            "key": "scratch",
            "name": "Scratch",
            "department": "bd",
            "tasks": [{"id": "scratch_task", "name": "Scratch", "performer": {"initiator": True}}],
        }
    ),
    "set_sets_status": lambda d: d["flows"][0].update(  # needs a status of the flow to name
        statuses=[{"key": "vendor_changes", "label": "Vendor requested changes"}]
    ),
    "remove_form": lambda d: d["forms"].update(
        {"scratch": {"sections": [{"key": "s", "title": "S", "rows": [[{"field": "site_name"}]]}]}}
    ),
    "remove_page": lambda d: d["apps"]["pages"].append(
        {"key": "scratch", "layout": "standard", "regions": {}}
    ),
    # issue 218: a list field the start form fills, for a for-each to run over
    "add_for_each": lambda d: (
        d["fields"].update(stores={"type": "multi_select", "label": "Stores", "options": STORES}),
        d["forms"][d["flows"][0]["start"]["form"]]["sections"][0]["rows"].append(
            [{"field": "stores"}]
        ),
    ),
}
STORES = [{"id": "s1", "label": "Pune"}, {"id": "s2", "label": "Goa"}]

# issue 228: a rule table on a Matrix Retail field, a kiosk going to management L1. No number
# cell: a fraction is a valid number, so a malformed call could still pass
RENT_TABLE: Doc = {
    "name": "Rent approver",
    "inputs": ["store_model"],
    "outputs": [{"key": "level", "type": "group"}],
    "hit": "first",
    "rows": [
        {"when": [{"op": "eq", "value": "kiosk"}], "then": {"level": "management__L1"}},
        {"when": [{"op": "any"}], "then": {"level": "bd__L2"}},
    ],
}

# (tool, arguments as Claude sends them, where to look in the draft after it, what is there)
EDITS: list[tuple[str, Doc, Callable[[Doc], Any], Any]] = [
    (
        "set_matrix_check",  # #388: the client's own matrix thresholds
        {"min_conditions": 6, "min_fields": None, "enabled": True},
        lambda d: d["checks"],
        {"condition_matrix": {"min_conditions": 6}},
    ),
    (
        "add_department",
        {"key": "ops", "name": "Operations", "levels": ["Ops Executive", "Ops Head"]},
        lambda d: dept(d, "ops")["levels"],
        [{"n": 1, "name": "Ops Executive"}, {"n": 2, "name": "Ops Head"}],
    ),
    (
        "add_role",
        {
            "key": "cfo",
            "name": "CFO",
            "department": "bd",
            "sees": None,
            "may": [],
            "read_only": False,
        },
        lambda d: d["org"]["roles"],
        [{"key": "cfo", "name": "CFO", "department": "bd"}],
    ),
    (  # issue 256: opt-in regions
        "set_regions",
        {"regions": [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]},
        lambda d: d["org"]["regions"],
        [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}],
    ),
    (
        "set_rule_table",
        {"key": "rent_matrix", "table": RENT_TABLE},
        lambda d: d["rules"],
        {"rent_matrix": RENT_TABLE},
    ),
    (
        "update_department",
        {"department": "legal", "name": "Legal and compliance"},
        lambda d: dept(d, "legal")["name"],
        "Legal and compliance",
    ),
    (
        "set_levels",
        {
            "department": "legal",
            "levels": [
                {"name": "Legal Executive", "scope": "own"},
                {"name": "Legal Supervisor", "scope": "department"},
                {"name": "Legal Head", "scope": None},  # a new level: all
            ],
        },
        lambda d: dept(d, "legal")["levels"],
        [
            {"n": 1, "name": "Legal Executive", "scope": "own"},
            {"n": 2, "name": "Legal Supervisor", "scope": "department"},
            {"n": 3, "name": "Legal Head"},  # `all` is the default: left out
        ],
    ),
    (
        "renumber_levels",  # L1 and L2 swap places (a third level, if there is one, stays)
        {
            "department": "legal",
            "mapping": [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}],
        },
        lambda d: (
            [lv["name"] for lv in dept(d, "legal")["levels"][:2]],
            task(d, "legal_dd_checklist")["performer"]["level"],
        ),
        (["Legal Supervisor", "Legal Executive"], 2),
    ),
    (
        "remove_department",  # one nothing uses (PREP)
        {"key": "ops"},
        lambda d: "ops" in [x["key"] for x in d["org"]["departments"]],
        False,
    ),
    (
        "add_stage",
        {
            "flow": "store_launch",
            "key": "handover",
            "name": "Handover",
            "department": "management",
            "after": ["closure"],
            "icon": "key",
            "tasks": [
                {
                    "id": "handover_accept",
                    "name": "Accept the store",
                    "performer": MANAGER,
                    "form": None,
                    "show": [],
                }
            ],
        },
        lambda d: (stage(d, "handover")["after"], stage(d, "handover")["tasks"][0]["performer"]),
        (["closure"], MANAGER),
    ),
    (
        "remove_stage",  # one nothing runs after (PREP)
        {"flow": "store_launch", "stage": "scratch"},
        lambda d: "scratch" in [s["key"] for s in d["flows"][0]["stages"]],
        False,
    ),
    (
        "add_flow",
        {
            "key": "vendor_onboarding",
            "name": "Vendor onboarding",
            "case_label": "Vendor",
            "case_label_plural": "Vendors",
            "icon": "truck",
            "case_code": "VN-{seq:4}",
            "start_performers": [MANAGER],
            "start_form": "vendor_start",
            "first_stage": {
                "key": "vetting",
                "name": "Vetting",
                "department": "management",
                "icon": "search",
                "tasks": [
                    {
                        "id": "vet_vendor",
                        "name": "Vet the vendor",
                        "performer": MANAGER,
                        "form": None,
                        "show": [],
                    }
                ],
            },
        },
        lambda d: (d["flows"][1]["key"], d["flows"][1]["start"], d["flows"][1]["case_code"]),
        (
            "vendor_onboarding",
            {"performers": [MANAGER], "form": "vendor_start"},
            {"pattern": "VN-{seq:4}"},
        ),
    ),
    (
        "update_flow",
        {
            "flow": "store_launch",
            "name": "Sites",
            "case_label": "Plot",
            "case_label_plural": "Plots of land",
            "icon": "map-pin",
            "case_code": "PL-{seq:3}",
        },
        lambda d: [
            d["flows"][0][k]
            for k in ("name", "case_label", "case_label_plural", "icon", "case_code")
        ],
        ["Sites", "Plot", "Plots of land", "map-pin", {"pattern": "PL-{seq:3}"}],
    ),
    (
        "set_flow_start",
        {"flow": "store_launch", "performers": [MANAGER], "form": "start"},  # its fields stay
        lambda d: d["flows"][0]["start"],
        {"performers": [MANAGER], "form": "start"},
    ),
    (
        "set_after",
        {"flow": "store_launch", "stage": "launch", "after": ["nso", "project"]},
        lambda d: stage(d, "launch")["after"],
        ["nso", "project"],
    ),
    (
        "set_after",  # #409: a milestone, one step of another stage
        {
            "flow": "store_launch",
            "stage": "launch",
            "after": ["nso", {"stage": "project", "step": "prj_accept", "outcome": None}],
        },
        lambda d: stage(d, "launch")["after"],
        ["nso", {"stage": "project", "step": "prj_accept"}],
    ),
    (
        "set_after",  # issue 547: any one of two, and two of three
        {
            "flow": "store_launch",
            "stage": "launch",
            "after": [
                "nso",
                {
                    "any": ["pe_budget", {"stage": "project", "step": "prj_accept"}],
                    "at_least": 1,
                },
            ],
        },
        lambda d: stage(d, "launch")["after"],
        ["nso", {"any": ["pe_budget", {"stage": "project", "step": "prj_accept"}]}],
    ),
    (
        "set_after",
        {
            "flow": "store_launch",
            "stage": "launch",
            "after": [{"any": ["nso", "project", "pe_budget"], "at_least": 2}],
        },
        lambda d: stage(d, "launch")["after"],
        [{"any": ["nso", "project", "pe_budget"], "at_least": 2}],
    ),
    (
        "add_watch",
        {
            "flow": "store_launch",
            "stage": "pe_budget",
            "key": "civil_high",
            "when": CIVIL_HIGH,
            "add_step": CFO_STEP,
            "notify": None,
            "ends": None,
            "repeat": False,
        },
        lambda d: stage(d, "pe_budget")["watch"],
        [WATCH],
    ),
    (
        "update_watch",  # null keeps a value
        {
            "flow": "store_launch",
            "stage": "pe_budget",
            "key": "civil_high",
            "when": None,
            "add_step": None,
            "notify": [{"to": "initiator", "channel": "in_app"}],
            "ends": None,
            "repeat": True,
        },
        lambda d: stage(d, "pe_budget")["watch"],
        [
            {
                "key": "civil_high",
                "when": CIVIL_HIGH,
                "then": {"notify": [{"to": "initiator", "channel": "in_app"}]},
                "repeat": True,
            }
        ],
    ),
    (
        "remove_watch",
        {"flow": "store_launch", "stage": "pe_budget", "key": "civil_high"},
        lambda d: stage(d, "pe_budget")["watch"],
        [],
    ),
    (
        "update_stage",  # null keeps a value
        {
            "flow": "store_launch",
            "stage": "nso",
            "name": "NSO - Ready to open",
            "department": None,
            "sla_days": 5,
            "short": None,
            "icon": None,
            "run_if": None,
        },
        lambda d: (
            stage(d, "nso")["name"],
            stage(d, "nso")["department"],
            stage(d, "nso")["sla_days"],
        ),
        ("NSO - Ready to open", "nso", 5),
    ),
    (
        "update_stage",  # issue 520
        {"flow": "store_launch", "stage": "nso", "sla_days": 5, "sla_count": "working"},
        lambda d: (stage(d, "nso")["sla_days"], stage(d, "nso")["sla_count"]),
        (5, "working"),
    ),
    (
        "add_task",
        {
            "flow": "store_launch",
            "stage": "bd_loi",
            "task": {
                "id": "bd_check_loi",
                "name": "Check the LOI",
                "performer": {"initiator": True},
                "form": None,
                "show": ["monthly_rent"],
            },
            "before": "bd_send_legal",
        },
        lambda d: ids(d, "bd_loi"),
        ["bd_upload_loi", "bd_check_loi", "bd_send_legal"],
    ),
    (
        "update_task",  # every value is set: a new name, the rest as get_task showed them
        {
            "task_id": "bd_review_draft",
            "name": "Review the draft site",
            "performer": {"department": "bd", "level": 2, "or_above": False},
            "form": None,
            "show": [],
        },
        lambda d: (task(d, "bd_review_draft")["name"], "outcomes" in task(d, "bd_review_draft")),
        ("Review the draft site", True),
    ),
    (
        "set_show",
        {"task_id": "bd_upload_loi", "show": ["monthly_rent", "site_name"]},
        lambda d: task(d, "bd_upload_loi")["show"],
        ["monthly_rent", "site_name"],
    ),
    (
        "set_flow_policy",
        {
            "flow": "store_launch",
            "reassign": {"by": "same_or_above", "reason_required": False},
        },
        lambda d: d["flows"][0]["reassign"],
        {"by": "same_or_above", "reason_required": False},
    ),
    (
        "set_flow_policy",  # issue 248: who a step may be escalated to by hand
        {
            "flow": "store_launch",
            "escalate_to": ["next_level", {"department": "legal", "level": 2}],
        },
        lambda d: d["flows"][0]["escalate_to"],
        ["next_level", {"department": "legal", "level": 2}],
    ),
    (
        "set_flow_policy",  # issue 506: and that it hands the step to them
        {
            "flow": "store_launch",
            "escalate_to": [{"department": "legal", "level": 2}],
            "escalate_action": "reassign",
        },
        lambda d: d["flows"][0]["escalate_action"],
        "reassign",
    ),
    (
        "set_flow_policy",  # issue 720: who gives a step more time, and how much
        {
            "flow": "store_launch",
            "extend_by": {
                "rungs": [{"who": "level_above", "max_days": 3}, {"who": "top_level"}],
                "exceptions": [
                    {
                        "stage": "legal",
                        "rungs": [
                            {
                                "who": {"department": "legal", "level": 2, "or_above": True},
                                "max_days": 5,
                            }
                        ],
                    }
                ],
            },
        },
        lambda d: d["flows"][0]["extend_by"],
        {
            "rungs": [{"who": "level_above", "max_days": 3}, {"who": "top_level"}],
            "exceptions": [
                {
                    "stage": "legal",
                    "rungs": [
                        {
                            "who": {"department": "legal", "level": 2, "or_above": True},
                            "max_days": 5,
                        }
                    ],
                }
            ],
        },
    ),
    (
        "set_flow_controls",  # issue 720: and while a case is on hold
        {
            "flow": "store_launch",
            "withdraw": None,
            "hold": {
                "who": [{"initiator": True}],
                "clock": "pause",
                "extend_by": [{"department": "legal", "level": 2, "or_above": False}],
            },
            "close": None,
        },
        lambda d: d["flows"][0]["controls"]["hold"]["extend_by"],
        [{"department": "legal", "level": 2, "or_above": False}],
    ),
    (
        "set_delegable",
        {"flow": "store_launch", "task": "bd_upload_loi", "delegable": False},
        lambda d: task(d, "bd_upload_loi")["delegable"],
        False,
    ),
    (
        "set_not_done_by",
        {"flow": "store_launch", "task": "launch_confirm", "steps": ["launch_send"]},
        lambda d: task(d, "launch_confirm")["not_done_by"],
        ["launch_send"],
    ),
    (
        "set_draft_visibility",
        {"flow": "store_launch", "task": "bd_upload_loi", "visible_to": "step_group"},
        lambda d: task(d, "bd_upload_loi")["draft_visible_to"],
        "step_group",
    ),
    (
        "set_on_return",
        {"flow": "store_launch", "task": "bd_upload_loi", "opens_with": "empty"},
        lambda d: task(d, "bd_upload_loi")["on_return"],
        "empty",
    ),
    (
        "set_holds_stage",
        {
            "flow": "store_launch",
            "task": "launch_confirm",
            "holds_stage": False,
            "at_stage_end": "close",
        },
        lambda d: [task(d, "launch_confirm")[k] for k in ("holds_stage", "at_stage_end")],
        [False, "close"],
    ),  # fmt: skip
    (
        "set_go_on_without",
        {
            "flow": "store_launch",
            "task": "nso_signoff",
            "who": [{"department": "nso", "level": 2, "or_above": True}],
        },
        lambda d: task(d, "nso_signoff")["go_on_without"],
        [{"department": "nso", "level": 2, "or_above": True}],
    ),
    (
        "set_statuses",
        {
            "flow": "store_launch",
            "statuses": [{"key": "vendor_changes", "label": "Vendor requested changes"}],
        },
        lambda d: d["flows"][0]["statuses"],
        [{"key": "vendor_changes", "label": "Vendor requested changes"}],
    ),
    (
        "set_sets_status",
        {
            "target": {
                "flow": "store_launch",
                "task": "bd_upload_loi",
                "outcome": None,
                "stage": None,
                "at": None,
                "result": None,
            },
            "key": "vendor_changes",
        },
        lambda d: task(d, "bd_upload_loi")["sets_status"],
        "vendor_changes",
    ),
    (
        "set_notifications",
        {
            "flow": "store_launch",
            "rules": [{"on": "approved", "to": "initiator", "channel": "email"}],
        },
        lambda d: d["flows"][0]["notify"],
        [{"on": "approved", "to": "initiator", "channel": "email"}],
    ),
    (
        "set_performer",
        {
            "task_id": "bd_upload_loi",
            "performer": {"department": "bd", "level": 2, "or_above": False},
        },
        lambda d: task(d, "bd_upload_loi")["performer"],
        {"department": "bd", "level": 2, "or_above": False},
    ),
    (
        "move_task",
        {
            "task_id": "prj_push_nso",
            "flow": "store_launch",
            "stage": "nso",
            "before": "nso_comms",
            "into": None,
        },
        lambda d: ("prj_push_nso" in ids(d, "project"), ids(d, "nso")[:2]),
        (False, ["prj_push_nso", "nso_comms"]),
    ),
    (
        "add_lane",
        {"flow": "store_launch", "stage": "nso", "block": SIGNOFF, "steps": [new("nso_extra")]},
        lambda d: lane_ids(blk(d, SIGNOFF)),
        [["nso_signoff"], ["nso_project_signoff"], ["nso_extra"]],
    ),
    (
        "remove_lane",  # the third lane (PREP); a lane with tasks needs the owner's yes
        {"flow": "store_launch", "stage": "nso", "block": SIGNOFF, "lane": 2, "confirmed": True},
        lambda d: lane_ids(blk(d, SIGNOFF)),
        [["nso_signoff"], ["nso_project_signoff"]],
    ),
    (
        "add_decision",
        {
            "flow": "store_launch",
            "stage": "nso",
            "before": "nso_launch_ready",
            "key": "big",
            "name": "Big site?",
            "mode": "first",
            "branches": [{"label": "Big", "when": BIG, "steps": [new("nso_cfo")]}],
            "otherwise": [],
        },
        lambda d: (_nso(d)[-2]["key"], [t["id"] for t in tasks_in([_nso(d)[-2]])]),
        ("big", ["nso_cfo"]),
    ),
    (
        "update_decision",
        {
            "flow": "store_launch",
            "stage": "nso",
            "key": "big",
            "name": "Spend",
            "mode": "all",
            "branches": [
                {"label": "Large", "when": BIG, "steps": None},
                {"label": "Other", "when": {"not": BIG}, "steps": [new("nso_other")]},
            ],
            "confirmed": False,
        },
        lambda d: (
            blk(d, "big")["mode"],
            [(b["label"], [t["id"] for t in b["steps"]]) for b in blk(d, "big")["branches"]],
        ),
        ("all", [("Large", ["nso_cfo"]), ("Other", ["nso_other"])]),
    ),
    (
        "add_parallel",
        {
            "flow": "store_launch",
            "stage": "nso",
            "before": "nso_launch_ready",
            "key": "pair",
            "lanes": [[new("nso_a")], [new("nso_b")]],
        },
        lambda d: lane_ids(blk(d, "pair")),
        [["nso_a"], ["nso_b"]],
    ),
    (
        "add_for_each",
        {
            "flow": "store_launch",
            "stage": "nso",
            "before": "nso_launch_ready",
            "key": "per_store",
            "field": "stores",
            "steps": [{**new("nso_store"), "form": "nso_readiness"}],
            "order": "sequential",
            "until": {"field": "pos_ready", "op": "is_true"},
        },
        lambda d: (
            blk(d, "per_store")["for_each"],
            [t["id"] for t in blk(d, "per_store")["steps"]],
            blk(d, "per_store")["order"],
            blk(d, "per_store")["until"],
        ),
        (
            "stores",
            ["nso_store"],
            "sequential",
            {"field": "pos_ready", "op": "is_true"},
        ),
    ),
    (
        "remove_step_block",  # the block goes, its tasks stay in its place
        {
            "flow": "store_launch",
            "stage": "nso",
            "block": "pair",
            "keep_steps": True,
            "confirmed": True,
        },
        lambda d: [i.get("id", i.get("key")) for i in _nso(d)][3:5],
        ["nso_a", "nso_b"],
    ),
    (
        "remove_task",  # out of a parallel group of two: the group becomes its other task
        {"task_id": "nso_project_signoff"},
        lambda d: ids(d, "nso"),
        ["nso_comms", "nso_readiness", "nso_signoff", "nso_launch_ready"],
    ),
    (  # #214
        "set_skip_if",
        {"task_id": "nso_comms", "condition": BIG},
        lambda d: task(d, "nso_comms")["skip_if"],
        BIG,
    ),
    (
        "set_routes",
        {
            "task_id": "legal_licensing",
            "routes": [{"when": NO_NOC, "to": "legal_agreement", "label": "Redo the agreement"}],
        },
        lambda d: task(d, "legal_licensing")["route"],
        [{"when": NO_NOC, "to": "legal_agreement", "label": "Redo the agreement"}],
    ),
    (
        "set_outcomes",
        {
            "task_id": "nso_launch_ready",
            "outcomes": [
                {"id": "ready", "label": "Ready", "to": None, "comment_required": False},
                {"id": "redo", "label": "Not ready", "to": "nso_comms", "comment_required": True},
            ],
        },
        lambda d: task(d, "nso_launch_ready")["outcomes"],
        [
            {"id": "ready", "label": "Ready", "comment_required": False},
            {"id": "redo", "label": "Not ready", "to": "nso_comms", "comment_required": True},
        ],
    ),
    (
        "set_approval_chain",
        {
            "task_id": "fc_send",
            "chain": [
                {"department": "management", "level": 1, "mode": "at_least", "of": 3, "k": 2}
            ],
            "send_back_to": [],
            "allow_reject": False,
            "reject_reasons": [],
            "on_reject": "close_case",
        },
        lambda d: task(d, "fc_send")["approval"],
        {
            "chain": [
                {
                    # issue 502: a level's step accepts the levels above unless told not to
                    "approver": {"department": "management", "level": 1, "or_above": True},
                    "mode": "at_least",
                    "of": 3,
                    "k": 2,
                }
            ],
            "allow_reject": False,
            "on_reject": "close_case",
            "allow_self": False,
        },
    ),
    (
        "add_document_slot",
        {"task_id": "legal_licensing", "key": "fire_noc", "label": "Fire NOC upload", **SLOT},
        lambda d: (
            d["fields"]["fire_noc"],
            d["forms"]["legal_licensing"]["sections"][-1]["rows"][-1],
        ),
        (
            {
                "type": "document",
                "label": "Fire NOC upload",
                "required": False,
                "document": {"accept": ["pdf"], "max_mb": 25, "keep_versions": True},
            },
            [{"field": "fire_noc"}],
        ),
    ),
    (
        "update_document_slot",  # null keeps a value
        {
            "key": "loi_file",
            "label": "Signed LOI (scan)",
            "accept": None,
            "max_mb": 10,
            "keep_versions": None,
            "required": None,
        },
        lambda d: d["fields"]["loi_file"],
        {
            "type": "document",
            "label": "Signed LOI (scan)",
            "required": False,
            "document": {"accept": ["pdf", "jpg", "png"], "max_mb": 10, "keep_versions": False},
        },
    ),
    (
        "remove_form",  # one nothing uses (PREP)
        {"form": "scratch"},
        lambda d: "scratch" in d["forms"],
        False,
    ),
    (
        "add_field",
        {
            "key": "gst_no",
            "type": "text",
            "label": "GST no",
            "required": False,
            "options": [],
            "template_rows": [],
            "seed_from": "",
            "default_from": None,
            "validate": None,
            "visible_if": None,
            "required_if": None,
            "lookup": None,
            "options_from": None,
            "pick_from": None,
            "formula": "",
            "help": "",
            "unit": "",
            "on_conflict": "refuse",
        },
        lambda d: d["fields"]["gst_no"],
        {"type": "text", "label": "GST no", "required": False},
    ),
    (
        "update_field",
        {
            "key": "site_name",
            "label": "Site name (as on the lease)",
            "options": [],
            "required": False,
            "template_rows": [],
            "seed_from": "",
            "default_from": None,
            "validate": None,
            "visible_if": None,
            "required_if": None,
            "lookup": None,
            "options_from": None,
            "pick_from": None,
            "formula": "",
            "help": "",
            "unit": "",
            "on_conflict": "refuse",
        },
        lambda d: d["fields"]["site_name"],
        {"type": "text", "label": "Site name (as on the lease)", "required": False},
    ),
    (
        "remove_field",  # hidden from new forms, its definition (and stored values) kept
        {"key": "frontage_ft"},
        lambda d: d["fields"]["frontage_ft"],
        {"type": "number", "label": "Frontage (ft)", "required": True, "hidden": True},
    ),
    (
        "arrange_form",
        {
            "form": "bd_upload_loi",
            "sections": [
                {
                    "key": "details",
                    "title": "Upload LOI",
                    "rows": [
                        [{"field": "loi_signed_on", "span": 6}, {"field": "loi_file", "span": 6}]
                    ],
                    "hidden_below_level": None,
                    "visible_to": None,
                }
            ],
        },
        lambda d: d["forms"]["bd_upload_loi"]["sections"][0]["rows"],
        [[{"field": "loi_signed_on", "span": 6}, {"field": "loi_file", "span": 6}]],
    ),
    # pages, blocks and the menu (#39)
    (
        "set_page",
        {
            "key": "openings",
            "layout": "standard",
            "department": "nso",
            "flow": "store_launch",
            "visible_to": None,
            "tabs": None,
        },
        lambda d: page(d, "openings"),
        {
            "key": "openings",
            "layout": "standard",
            "department": "nso",
            "flow": "store_launch",
            "regions": {},
        },
    ),
    (
        "remove_page",  # one no menu item opens (PREP)
        {"page": "scratch"},
        lambda d: "scratch" in [p["key"] for p in d["apps"]["pages"]],
        False,
    ),
    (
        "place_block",
        {
            "page": "home",
            "region": "main",
            "block": "task_inbox",
            "props": {"scope": "team"},
            "index": None,
        },
        lambda d: page(d, "home")["regions"]["main"],
        [
            {"block": "task_inbox", "props": {"scope": "mine", "group_by": "case"}},
            {
                "block": "trend_chart",
                "props": {
                    "flow": "store_launch",
                    "measure": {"kpi": "sites_launched"},
                    "title": "Sites launched",
                },
            },
            {"block": "task_inbox", "props": {"scope": "team"}},
        ],
    ),
    (
        "update_block",
        {
            "page": "bd",
            "region": "main",
            "index": 0,
            "props": {"scope": "mine", "group_by": "none"},
        },
        lambda d: page(d, "bd")["regions"]["main"][0],
        {"block": "task_inbox", "props": {"scope": "mine", "group_by": "none"}},
    ),
    (
        "remove_block",
        {"page": "management", "region": "below", "index": 0},
        lambda d: (
            page(d, "management")["regions"]["main"]
            + page(d, "management")["regions"].get("below", [])
        ),
        [{"block": "task_inbox", "props": {"scope": "team"}}],
    ),
    (
        "set_nav",
        {
            "items": [
                {"page": "home", "label": "Home", "icon": "layout-dashboard", "visible_to": ["*"]},
                {
                    "page": "nso",
                    "label": "Openings",
                    "icon": "rocket",
                    "visible_to": ["nso", "management"],
                },
            ]
        },
        lambda d: [(n["page"], n["label"], n["icon"]) for n in d["apps"]["nav"]],
        [("home", "Home", "layout-dashboard"), ("nso", "Openings", "rocket")],
    ),
    (
        "add_nav_item",
        {"page": "bd", "label": "Pipeline", "icon": "handshake", "visible_to": None, "index": 1},
        lambda d: d["apps"]["nav"][1],
        {"page": "bd", "label": "Pipeline", "icon": "handshake", "visible_to": ["*"]},
    ),
    (
        "set_locale",
        {"currency": "AED", "number_format": "en-AE", "country": "AE"},
        lambda d: d["org"]["locale"],
        {"currency": "AED", "number_format": "en-AE", "country": "AE"},
    ),
    (
        "set_limit",  # issue 494
        {
            "key": "cfo_above",
            "label": "CFO approves above",
            "help": None,
            "type": "currency",
            "value": 1000000.0,
            "min": 100000,
            "max": None,
        },
        lambda d: d["limits"],
        {
            "cfo_above": {
                "label": "CFO approves above",
                "type": "currency",
                "value": 1000000,
                "min": 100000,
            }
        },
    ),  # fmt: skip
    (
        "remove_nav_item",
        {"page": "nso"},
        lambda d: "nso" in [n["page"] for n in d["apps"]["nav"]],
        False,
    ),
    (
        "set_archiving",
        {
            "flow": "store_launch",
            "archive": {
                "who": [{"department": "bd", "level": 2, "or_above": True}],
                "admins": True,
                "when": None,
                "open": True,
                "after_days": 90,
                "in_kpis": True,
            },
            "restore": None,
        },
        lambda d: d["flows"][0]["controls"],
        {
            "archive": {
                "who": [{"department": "bd", "level": 2, "or_above": True}],
                "admins": True,
                "open": True,
                "after_days": 90,
                "in_kpis": True,
            }
        },
    ),
    (
        "set_junk",
        {
            "flow": "store_launch",
            "junk": None,
            "delete": {
                "who": [{"department": "bd", "level": 2, "or_above": True}],
            },
            "owner_confirmed": True,
        },
        lambda d: d["flows"][0]["controls"],
        {
            "delete": {
                "who": [{"department": "bd", "level": 2, "or_above": True}],
            }
        },
    ),
    (
        "set_flow_controls",
        {
            "flow": "store_launch",
            "withdraw": {"who": [{"initiator": True}], "reason_required": True},
            "hold": None,
            "close": {"who": [{"department": "bd", "level": 2, "or_above": True}]},
        },
        lambda d: d["flows"][0]["controls"],
        {
            "withdraw": {"who": [{"initiator": True}], "reason_required": True},
            "close": {"who": [{"department": "bd", "level": 2, "or_above": True}]},
        },
    ),
    (
        "set_broadcasts",  # issue 248
        {
            "flow": "store_launch",
            "broadcasts": [
                {"key": "recheck", "label": "Re-check", "stages": ["legal"], "step": RECHECK_STEP}
            ],
        },
        lambda d: d["flows"][0]["broadcasts"],
        [
            {
                "key": "recheck",
                "label": "Re-check",
                "stages": ["legal"],
                "step": {k: v for k, v in RECHECK_STEP.items() if v is not None},
            }
        ],
    ),
    (
        "set_unique",  # #481
        {
            "flow": "store_launch",
            "rules": [
                {
                    "key": "site",
                    "label": None,
                    "fields": ["site_name"],
                    "counts": ["open", "completed"],
                    "match": None,
                    "on_clash": None,
                    "across": [],
                }
            ],
        },
        lambda d: d["flows"][0]["unique"],
        [{"key": "site", "fields": ["site_name"], "counts": ["open", "completed"]}],
    ),
    (
        "set_case_priority",  # issue 558
        {
            "flow": "store_launch",
            "priority": {
                "level": "high",
                "table": None,
                "set_by": [{"department": "legal", "level": 2, "or_above": True}],
            },
        },
        lambda d: d["flows"][0]["priority"],
        {"level": "high", "set_by": [{"department": "legal", "level": 2, "or_above": True}]},
    ),
    (
        "set_start_rules",  # #394: Design starts while Legal's agreement is still pending
        {
            "flow": "store_launch",
            "rules": [
                {
                    "key": "design_now",
                    "label": "Start Design now",
                    "step": None,
                    "stage": "design",
                    "who": [{"department": "design", "level": 2, "or_above": True}],
                    "admins": False,
                    "when": None,
                    "while_pending": ["legal_agreement"],
                    "where": None,
                    "max_open": None,
                }
            ],
        },
        lambda d: d["flows"][0]["start_rules"],
        [
            {
                "key": "design_now",
                "label": "Start Design now",
                "opens": {"stage": "design"},
                "who": [{"department": "design", "level": 2, "or_above": True}],
                "admins": False,
                "while_pending": ["legal_agreement"],
            }
        ],
    ),
    (
        "set_cleanup",  # issue 247
        {"flow": "store_launch", "stage": "bd_loi", "steps": [REFUND_STEP]},
        lambda d: stage(d, "bd_loi")["cleanup"],
        [{k: v for k, v in REFUND_STEP.items() if v is not None}],
    ),
    (
        "add_wait",
        {
            "flow": "store_launch",
            "stage": "bd_loi",
            "before": "bd_send_legal",
            "into": None,
            "id": "cool_off",
            "name": "Cooling off",
            "until": None,
            "after": "P2D",
            "event": None,
            "timeout": None,
            "on_timeout": None,
        },
        lambda d: stage(d, "bd_loi")["tasks"][1],
        {"id": "cool_off", "name": "Cooling off", "wait": {"after": "P2D"}},
    ),
    (
        "add_event",
        {
            "key": "landlord_signed",
            "label": "Landlord signed",
            "case_code_from": "case",
            "sets": [],
        },
        lambda d: d["events"],
        [
            {
                "key": "landlord_signed",
                "label": "Landlord signed",
                "case_code_from": "case",
                "sets": [],
            }
        ],
    ),
    ("load_template", {"template": "qsr"}, lambda d: d == qsr(), True),  # the draft is untouched
    (
        "set_missing_values_check",  # issue 488; last: later edits would add errors
        {"level": "error"},
        lambda d: d["checks"]["missing_values"],
        "error",
    ),
]

# where list_blocks places some blocks (#94's two): by layout, as `allowed_blocks` does
GOES_IN = {
    "case_header": {"case": ["header"]},
    "case_activity": {"case": ["activity"]},
    "kpi_strip": {"standard": ["hero", "main", "below"]},
    "activity_feed": {"standard": ["main", "aside", "below"]},
}

# (tool, arguments, where to look in the result, what is there)
READS: list[tuple[str, Doc, Callable[[Doc], Any], Any]] = [
    (
        "get_overview",
        {},
        lambda r: (r["data"]["flows"][0]["stages"][1], r["data"]["fields"]["frontage_ft"]),
        (
            {
                "key": "bd_loi",
                "name": "BD - LOI",
                "department": "bd",
                "after": ["bd_qualification"],
                "tasks": [
                    {"id": "bd_upload_loi", "name": "Upload LOI"},
                    {"id": "bd_send_legal", "name": "Send to Legal and Finance", "flags": "out:4"},
                ],
            },
            {"type": "number", "label": "Frontage (ft)"},
        ),
    ),
    ("get_task", {"task_id": "bd_upload_loi"}, lambda r: r["data"]["show"], ["monthly_rent"]),
    (
        "get_form",
        {"form": "bd_upload_loi"},
        lambda r: (r["data"]["form"]["sections"][0]["key"], sorted(r["data"]["fields"])),
        ("details", ["loi_file", "loi_signed_on"]),
    ),
    # whole: its blocks in order, which update_block and remove_block index
    ("get_page", {"page": "home"}, lambda r: r["data"], page(matrix_retail(), "home")),
    (
        "list_field_types",
        {},
        lambda r: [(t["type"], t["v1_renders"]) for t in r["data"]["types"]],
        [(t, t in drafts.FILLABLE) for t in get_args(FieldType)],
    ),
    (
        "list_connectors",
        {},
        lambda r: list(r["data"]["connectors"]),
        ["http_post", "email", "pdf_letter", "gstin_verify", "pan_verify", "penny_drop"],
    ),
    (
        "list_templates",
        {},
        lambda r: [t["key"] for t in r["data"]],
        ["blank", "matrix-retail"],  # #439: qsr is a test fixture, not offered
    ),
    ("get_procedure", {}, lambda r: "Central object" in r["text"], True),
    ("validate_draft", {}, lambda r: (r["ok"], "errors" in r), (True, False)),
    (  # #350: the template misses nothing but its proof, which a live client's Publish needs
        "next_steps",
        {},
        lambda r: (r["ok"], {g["rule"] for g in r["gaps"] if g["severity"] == "error"}),
        (True, {"paths_proved", "brief_example"}),
    ),
    ("list_overwritten", {}, lambda r: r["data"], []),  # nothing is published
    ("diff_vs_live", {}, lambda r: "site_name" in r["data"]["fields"]["added"], True),
    # #226: the unit tests have no sandbox engine; CI's integration run has one, where both pass
    ("check_publish", {}, lambda r: r["ok"] or r["summary"] == tools.NO_SANDBOX, True),
    (
        "simulate_case",
        {
            "flow": "store_launch",
            "script": {"start": {}, "initiator_groups": ["bd__L1"], "steps": []},
        },
        lambda r: (
            r["summary"] == tools.NO_SANDBOX
            or [t["task"] for t in r["data"]["open_tasks"]] == ["bd_review_draft"]
        ),
        True,
    ),
    (  # no table in the template
        "get_rule_table",
        {"key": "rent_matrix"},
        lambda r: (r["ok"], r["summary"]),
        (False, "No rule table 'rent_matrix' in the draft"),
    ),
    (  # no table in the template: refused before the sandbox is asked
        "test_rule_table",
        {"key": "rent_matrix", "values": {}},
        lambda r: (r["ok"], r["summary"]),
        (False, "No rule table 'rent_matrix' in the draft"),
    ),
    (
        "test_condition",
        {
            "condition": {"all": [BIG, {"initiator_in": "legal"}]},
            "values": {"site_name": "Pune", "initiator_groups": ["bd__L1"]},
        },
        lambda r: (r["ok"], r["summary"], r["data"]["result"], r["data"]["reason"]),
        (
            True,
            "The rule doesn't hold",
            False,
            "Site name is filled: yes; the initiator is in legal: no",
        ),
    ),
    (
        "explain_flow",
        {"flow": "store_launch"},
        lambda r: r["data"].splitlines()[:3],
        [
            "Matrix BD - Site lifecycle: started by Business development L1 or above.",
            "Stage BD - Site qualification (Business development), from the start:",
            "  - Review site draft: Business development L2",
        ],
    ),
    (
        "list_blocks",  # #37: the block manifests' names and versions; where a block goes is the
        {},  # layouts' `allowed_blocks`, as validation reads them
        lambda r: (
            {(b["name"], v) for b in r["data"] for v in b["versions"]},
            {b["name"]: b["goes_in"] for b in r["data"] if b["name"] in GOES_IN},
        ),
        (manifests("blocks"), GOES_IN),
    ),
    (
        "get_block_manifest",
        {"block": "task_inbox"},
        lambda r: (r["data"]["goes_in"], r["data"]["props"]["properties"]["scope"]["enum"]),
        ({"standard": ["main", "aside", "below"]}, ["mine", "team"]),
    ),
    (
        "list_brand_assets",  # S3-39: what a block's `image` can name; nothing uploaded yet
        {},
        lambda r: r["data"],
        {"logo": False, "mark": False, "images": []},
    ),
    (
        "list_layouts",
        {},
        lambda r: {la["name"]: [g["key"] for g in la["regions"]] for la in r["data"]},
        {
            "case": ["header", "overview", "tasks", "activity", "documents"],
            "standard": ["hero", "main", "aside", "below"],
        },
    ),
]

ARGS = {tool: sent(tool, args) for tool, args, *_ in EDITS + READS}
ARGS |= {  # #332: it needs people or a live release; test_org_move_tools runs it
    "move_department": sent("move_department", {"from": "pe", "to": "project", "levels": None}),
}
ARGS |= {  # edits that need a role the template doesn't have: test_add_update_remove_role runs them
    "update_role": sent(
        "update_role",
        {
            "role": "cfo",
            "name": "Chief Financial Officer",
            "department": None,
            "sees": None,
            "may": [],
            "read_only": False,
        },
    ),
    "remove_role": sent("remove_role", {"role": "cfo"}),
}
DATE_RULE = {
    "key": "renewal",
    "flow": "store_launch",
    "field": "contract_end",
    "offset": "-P30D",
    "start_flow": "vendor_onboarding",
    "copy_fields": ["title"],
    "link": True,
}
ARGS |= {  # test_date_rule_tools_and_set_schedule runs them on a draft with a date field
    "add_date_rule": sent("add_date_rule", DATE_RULE),
    "update_date_rule": sent("update_date_rule", {**DATE_RULE, "offset": "P0D"}),
    "remove_date_rule": sent("remove_date_rule", {"key": "renewal"}),
    "set_schedule": sent("set_schedule", {"flow": "store_launch", "schedule": {"every": "P1M"}}),
}
EVENT = {
    "key": "landlord_signed",
    "label": "Landlord signed",
    "case_code_from": "data.case",
    "sets": [{"from": "data.title", "field": "title"}],
}
ARGS |= {  # test_event_tools_and_a_wait_for_an_event runs them (issue 244)
    "update_event": sent("update_event", {**EVENT, "label": "Signed"}),
    "remove_event": sent("remove_event", {"key": "landlord_signed"}),
}
KPI = {
    "key": "legal_days",
    "label": "Days in Legal",
    "type": "duration",
    "from": "legal",
    "to": "legal",
    "flow": "store_launch",
    "per": "month",
    "compare": None,
    "stat": "mean",
    "visible_to": ["management"],
    "scope": None,
    "field": None,
    "by": None,
    "where": None,
    "reason": None,
    "range": None,
    "status": None,
    "status_of": None,
    "plan": None,
}
ARGS |= {  # S3-41: test_kpi_tools_add_update_and_remove runs them
    "add_kpi": sent("add_kpi", KPI),
    "update_kpi": sent("update_kpi", {**KPI, "stat": "median", "compare": "previous_period"}),
    "remove_kpi": sent("remove_kpi", {"key": "legal_days"}),
    "set_kpi_scope": sent("set_kpi_scope", {"scope": "switchable"}),
    "set_backdrop": sent("set_backdrop", {"backdrop": {"kind": "light_rays", "speed": "lively"}}),
}
# every key but `flow` is optional there (a key not given is unchanged): the argument checks below
# drop and mistype each key, so its row is the bare call, which the other keys' rows extend
CC_LIST = {
    "key": "cost_centres",
    "label": "Cost centres",
    "columns": [
        {"key": "name", "label": "Name", "type": "text"},
        {"key": "owner", "label": "Budget owner", "type": "text"},
    ],
}
ARGS |= {  # S3-56: test_list_tools_and_a_lookup_field runs them
    "add_list": sent("add_list", CC_LIST),
    "update_list": sent("update_list", {**CC_LIST, "label": "Cost centers"}),
}
ARGS["set_flow_policy"] = sent("set_flow_policy", {"flow": "store_launch"})
SUB_STAGE = {
    "key": "id_check",
    "name": "ID check",
    "department": "legal",
    "after": [],
    "tasks": [{"id": "kyc_id", "name": "Check", "performer": MANAGER, "form": None, "show": []}],
}
ARGS |= {  # sub-flows: test_add_use_and_remove_subflow and its neighbours run them
    "add_subflow": sent("add_subflow", {"key": "kyc", "name": "KYC", "stages": [SUB_STAGE]}),
    "update_subflow": sent("update_subflow", {"key": "kyc", "name": None, "stages": None}),
    "remove_subflow": sent("remove_subflow", {"key": "kyc"}),
    "remove_subflow_use": sent("remove_subflow_use", {"flow": "store_launch", "key": "kyc_step"}),
    "use_subflow": sent(
        "use_subflow", {"flow": "store_launch", "subflow": "kyc", "key": "kyc_step", "after": []}
    ),
}
# not in EDITS: it needs a second flow, which test_add_step_inserts_a_start_case_step adds
ARGS["add_step"] = sent(
    "add_step",
    {
        "flow": "store_launch",
        "stage": "bd_loi",
        "step": {
            "id": "open_vendor",
            "name": "Open a vendor case",
            "start_case": {"flow": "vendor_onboarding", "map": {}, "wait": False},
        },
        "before": None,
    },
)
ARGS["set_sla"] = sent(  # test_set_sla_on_a_task_and_an_approval_and_clear_it runs it
    "set_sla", {"task_id": "bd_upload_loi", "on": "task", "sla": {"due": "P2D"}}
)
# not in EDITS: removing the only flow is refused, so it has no row that applies on its own
ARGS["remove_flow"] = sent("remove_flow", {"flow": "store_launch"})
ADD_FIELD = {k: v for k, v in ARGS["add_field"].items() if k != "draft_sha256"}
# #224: a batch and an undo need a log, a flow read and the change list a vault: own tests below
ARGS["apply_batch"] = sent(
    "apply_batch",
    {
        "label": "Added a field",
        "ops": [{"tool": "add_field", "args": dict(ADD_FIELD)}],
    },
)
ARGS["get_flow"] = {"flow": "store_launch"}
ARGS["list_changes"] = {"limit": 5}
ARGS["undo_change"] = {}
ARGS |= {  # #352: test_set_brief_* runs them
    "set_brief": sent("set_brief", {"items": []}),
    "get_brief": {},
}
ARGS |= {  # #351: test_add_object_views_* and test_add_department_page_* run them
    "add_object_views": sent("add_object_views", {"flow": "store_launch"}),
    "add_department_page": sent("add_department_page", {"key": "legal"}),
}
ARGS["reset_draft"] = {
    "source": {"template": "blank", "client": None, "version": None},
    "confirmed": False,
    "draft_sha256": None,
}
ARGS["import_fragment"] = {
    "source": {"draft": True, "template": None, "client": None, "version": None},
    "pick": {"flow": "store_launch", "stage": None},
    "into": {"flow": "copy", "after": []},
    "prefix": "c",
    "draft_sha256": None,
}
# issue 257, last so the seeded fuzz draws the same faults for every other tool:
# test_set_calendar_sets_the_working_week runs it
CALENDAR = {
    "timezone": "Asia/Kolkata",
    "weekly_off": ["sat", "sun"],
    "region_field": None,
    "day_end": None,
    "date_on_day_off": None,
}
ARGS["set_calendar"] = sent("set_calendar", CALENDAR)

# Arguments the schema takes but the draft doesn't: each comes back ok=false, changing nothing.
BAD: Doc = {
    tool: sent(tool, args)
    for tool, args in {
        "get_task": {"task_id": "nope"},
        "get_form": {"form": "nope"},
        "get_page": {"page": "nope"},
        "load_template": {"template": "nope"},
        "add_department": {"key": "legal", "name": "Legal again", "levels": ["Clerk"]},
        "update_department": {"department": "nope", "name": "Nope"},
        "set_levels": {"department": "bd", "levels": []},
        "add_stage": {**ARGS["add_stage"], "after": ["nope"]},
        "set_after": {"flow": "store_launch", "stage": "launch", "after": ["nso", "nope"]},
        "add_task": {
            **ARGS["add_task"],
            "task": {**ARGS["add_task"]["task"], "id": "bd_review_draft"},
        },
        "update_task": {**ARGS["update_task"], "task_id": "nope"},
        "move_task": {**ARGS["move_task"], "stage": "nope"},
        "remove_task": {"task_id": "bd_upload_loi"},  # bd_send_legal sends back to it
        "set_outcomes": {
            "task_id": "bd_send_legal",
            "outcomes": [{"id": "x", "label": "X", "to": "nope", "comment_required": False}],
        },
        "set_approval_chain": {
            **ARGS["set_approval_chain"],
            "chain": [{"department": "nope", "level": 1, "mode": "one", "of": 1, "k": 1}],
        },
        "add_document_slot": {**ARGS["add_document_slot"], "task_id": "nope"},
        "add_field": {**ARGS["add_field"], "key": "site_name"},  # taken
        "update_field": {**ARGS["update_field"], "key": "nope"},
        "remove_field": {"key": "nope"},
        "arrange_form": {
            "form": "bd_upload_loi",
            "sections": [
                {
                    "key": "x",
                    "title": "X",
                    "rows": [[{"field": "nope", "span": 12}]],
                    "hidden_below_level": None,
                    "visible_to": None,
                }
            ],
        },
        "get_block_manifest": {"block": "nope"},
        "set_page": {**ARGS["set_page"], "layout": "case", "flow": None},  # case needs a flow
        "place_block": {**ARGS["place_block"], "region": "sidebar"},  # standard has none
        "update_block": {**ARGS["update_block"], "props": {"scope": "all"}},
        "remove_block": {**ARGS["remove_block"], "index": 2},
        "add_flow": {**ARGS["add_flow"], "key": "store_launch"},  # taken
        "update_flow": {**ARGS["update_flow"], "flow": "nope"},
        "set_flow_start": {**ARGS["set_flow_start"], "flow": "nope"},
        "remove_flow": {"flow": "nope"},
        "set_nav": {"items": [{"page": "nope", "label": "Nope", "visible_to": ["*"]}]},
        "update_stage": {**ARGS["update_stage"], "stage": "nope"},
        "remove_stage": {"flow": "store_launch", "stage": "bd_qualification"},  # bd_loi follows
        "remove_department": {"key": "bd"},
        "set_show": {**ARGS["set_show"], "task_id": "nope"},
        "set_performer": {**ARGS["set_performer"], "task_id": "nope"},
        "add_nav_item": {**ARGS["add_nav_item"], "index": 99},
        "remove_nav_item": {"page": "nope"},
        "update_document_slot": {**ARGS["update_document_slot"], "key": "site_name"},  # text
        "remove_form": {"form": "start"},
        "remove_page": {"page": "bd"},
        "renumber_levels": {**ARGS["renumber_levels"], "mapping": [{"from_n": 9, "to_n": 1}]},
    }.items()
}


def optional(tool: str) -> set[str]:
    """The arguments of `tool` that may be left out (issue 536), nested ones included (a batch's:
    its row's op is an add_field)."""
    if tool == "apply_batch":
        return optional("add_field")
    found = tools.TOOLS[tool].args.model_json_schema()
    return {
        k for o in schemas(found) for k in {*o.get("properties", {})} - {*o.get("required", [])}
    }


def bad_calls() -> Iterator[tuple[str, Any]]:
    """Every tool with each argument it needs missing, each of the wrong type, an extra one (a
    client id), and its BAD row; plus a tool that doesn't exist."""
    for tool, args in ARGS.items():
        for key in args:
            if key not in optional(tool):
                yield tool, {k: v for k, v in args.items() if k != key}
            # an int (a day count, a position) takes any whole number: swap it for a string
            yield tool, {**args, key: "zz" if isinstance(args[key], int) else 12345}
        yield tool, {**args, "client_id": str(uuid.uuid4())}
        yield tool, None
        if tool in BAD:
            yield tool, BAD[tool]
    yield "publish", {}


def nodes(value: Any) -> Iterator[tuple[Any, Any]]:
    """(container, key or index) of every value inside `value`."""
    if isinstance(value, dict | list):
        for k, v in value.items() if isinstance(value, dict) else enumerate(value):
            yield value, k
            yield from nodes(v)


def malformed(rng: random.Random, args: Doc, may_go: set[str]) -> Doc:
    """`args` with one to three random faults, each of which a tool's schema refuses wherever it
    lands: a property dropped (but those that `may_go`) or added (none is allowed), or a value
    swapped for a fraction, a list of one or an object, which no property takes in its place. A
    block's `props` are all optional: they get no drop, and its manifest refuses the rest."""
    args = copy.deepcopy(args)
    for _ in range(rng.randint(1, 3)):
        # a limit's own numbers take a fraction (issue 494)
        inside = [
            (c, k)
            for c, k in nodes(args)
            if not (k in ("value", "min", "max") and isinstance(c[k], int | float))
        ]
        objects = [args, *(c[k] for c, k in inside if isinstance(c[k], dict))]
        target, fault = rng.choice(objects), rng.choice(["drop", "add", "swap"])
        props = any(
            target is c[k] for c, k in inside if k in ("props", "sla", "table")
        )  # free-form, all optional (a rule table's `hit` too: the draft's validation checks it)
        own = [k for k in target if not k.startswith("zz") and k not in may_go]
        if fault == "drop" and not props and own:
            del target[rng.choice(own)]  # never an added one: that would undo a fault
        elif fault == "swap" and inside:
            c, k = rng.choice(inside)
            fraction = 0.25 + rng.random() / 2
            c[k] = rng.choice([fraction, [fraction], {"zz": fraction}])
        else:
            target[f"zz_{rng.randrange(100)}"] = rng.random()
    return args


async def agent(ctx: Any, author: uuid.UUID, calls: Any) -> list[Doc]:
    """Runs `calls` the way the agent does: it reads the draft first, and an edit's READ becomes
    the `draft_sha256` its last read or edit returned."""
    # a cut read gives no sha (the agent hasn't seen the whole draft): its edits then name none
    sha = (await tools.call(ctx, author, "get_overview", {})).get("draft_sha256")
    results = []
    for tool, args in calls:
        if isinstance(args, dict) and args.get("draft_sha256") == READ:
            args = {**args, "draft_sha256": sha}
        result = await tools.call(ctx, author, tool, args)
        sha = result.get("draft_sha256", sha)
        results.append(result)
    return results


# --- unit: the vault's draft row and log in memory ----------------------------------------------


def sha(doc: Doc) -> str:
    """The test's stand-in for the vault's sha256 over jsonb's text."""
    return hashlib.sha256(canonical(doc).encode()).hexdigest()


class FakeDb:
    """The vault engine: transactions that hold nothing but the people (the draft's reads and
    writes are patched in `held`)."""

    def __init__(self) -> None:
        self.levels: list[int] = []  # the level of each membership of the department asked for
        self.people: dict[str, list[int]] = {}  # #332: the same, per department, when set

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[SimpleNamespace]:
        async with self.connect() as conn:
            yield conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[SimpleNamespace]:
        async def execute(_sql: Any = None, params: Any = None) -> list[tuple[int]]:
            if self.people and isinstance(params, dict) and "d" in params:
                return [(n,) for n in self.people.get(params["d"], [])]
            return [(n,) for n in self.levels]

        yield SimpleNamespace(execute=execute)


def own_brief(held: SimpleNamespace) -> None:
    """The template's brief, answered by the client's owner."""
    for item in held.doc["brief"]["items"]:
        item["state"] = "answered"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """`drafts.apply_change` runs as it is, on a draft and log kept here."""
    state = SimpleNamespace(
        doc=matrix_retail(), log=[], left=[], open={}, tasks={}
    )  # open: process key -> cases; tasks: candidate group -> open tasks

    async def count_instances(key: str) -> int:
        return state.open.get(key, 0)

    async def all_tasks(query: Doc) -> list[Doc]:
        return [{}] * state.tasks.get(query["candidateGroups"][0], 0)

    state.ctx = SimpleNamespace(
        working=None,
        db=FakeDb(),
        client=SimpleNamespace(slug="held", stage="live"),
        sources=None,
        operaton=SimpleNamespace(count_instances=count_instances, all_tasks=all_tasks),
    )

    async def draft(_conn: Any, *, lock: bool = False) -> Doc:
        return state.doc

    async def read(_conn: Any) -> tuple[Doc, str]:
        return state.doc, sha(state.doc)

    async def log(_conn: Any, after: Doc, change: Doc) -> SimpleNamespace:
        state.doc = after
        state.log.append(change)
        state.left.append(sha(after))
        return SimpleNamespace(**change, id=len(state.log), after_sha256=sha(after))

    async def none(_conn: Any) -> None:
        return None

    async def unpublished(_conn: Any) -> list[Doc]:
        return []

    async def undecided(_conn: Any) -> dict[Any, Any]:
        return {}

    async def listed(_conn: Any) -> list[connections.ConnectionOut]:
        at = {"host": "erp.example.com", "secret_kind": "hmac", "set_at": None}
        return [connections.ConnectionOut(key="erp", used_by=["Vendor"], **at)]

    monkeypatch.setattr(connections, "listed", listed)
    monkeypatch.setattr(drafts, "_draft", draft)
    monkeypatch.setattr(drafts, "read", read)
    monkeypatch.setattr(drafts, "_log", log)
    monkeypatch.setattr(releases, "active_release", none)
    monkeypatch.setattr(releases, "published_fields", unpublished)
    monkeypatch.setattr(decisions, "load", undecided)  # validate's migration decisions (#66)

    state.checks = []  # #354: the proof records, as app.draft_checks holds them

    async def record_check(_conn: Any, sha: str, kind: str, flow: Any, script: Any,
                           paths: Any, ok: bool, by: Any, _release: str,
                           process_sha: str) -> None:  # fmt: skip
        state.checks.append(
            {"sha": sha, "kind": kind, "flow": flow, "paths": list(paths), "ok": ok,
             "process": process_sha}
        )  # fmt: skip

    async def proved(_conn: Any, doc: Any, sha: str) -> set[str]:
        now = process.digest(doc)
        return {
            p for c in state.checks if c["sha"] == sha or c["process"] == now for p in c["paths"]
        }

    monkeypatch.setattr(drafts, "record_check", record_check)
    monkeypatch.setattr(drafts, "proved", proved)
    monkeypatch.setattr(sandbox, "unavailable", lambda: asyncio.sleep(0, None))
    return state


def call(state: SimpleNamespace, tool: str, args: Any) -> Doc:
    """One call after a read, as the agent makes it."""
    [result] = asyncio.run(agent(state.ctx, OWNER, [(tool, args)]))
    return result


@pytest.mark.parametrize(("tool", "args", "look", "want"), EDITS, ids=[e[0] for e in EDITS])
def test_each_edit_applies_its_patch_and_logs_its_tool(
    held: SimpleNamespace, tool: str, args: Doc, look: Callable[[Doc], Any], want: Any
) -> None:
    PREP.get(tool, lambda _: None)(held.doc)
    result = call(held, tool, sent(tool, args))
    assert result["ok"], result
    assert look(held.doc) == want
    assert [(c["tool"], c["summary"], c["author_owner_id"]) for c in held.log] == [
        (tool, result["summary"], OWNER)
    ]
    assert result["draft_sha256"] == sha(held.doc)


@pytest.mark.parametrize(("tool", "args", "look", "want"), READS, ids=[r[0] for r in READS])
def test_each_read_answers_from_the_draft_and_changes_nothing(
    held: SimpleNamespace, tool: str, args: Doc, look: Callable[[Doc], Any], want: Any
) -> None:
    result = call(held, tool, args)
    assert look(result) == want
    assert held.doc == matrix_retail() and held.log == []


def edits() -> list[tuple[str, Doc]]:
    """Every edit but load_template (an untouched draft only) and those with a PREP, in the
    table's order."""
    skip = {"load_template", *PREP}
    return [(tool, sent(tool, args)) for tool, args, *_ in EDITS if tool not in skip]


def fold() -> Doc:
    """The Matrix Retail draft after `edits()`, worked out from the patch builders alone."""
    doc = matrix_retail()
    for tool, args in edits():
        t = tools.TOOLS[tool]
        assert t.edit is not None
        doc, _ = drafts.patched(doc, t.edit(doc, t.args.model_validate(args)))
    return doc


def test_the_edits_add_up_one_after_another(held: SimpleNamespace) -> None:
    assert all(r["ok"] for r in asyncio.run(agent(held.ctx, OWNER, edits())))
    assert [c["tool"] for c in held.log] == [tool for tool, _ in edits()]
    assert canonical(held.doc) == canonical(fold())


def test_bad_arguments_come_back_as_errors_and_change_nothing(held: SimpleNamespace) -> None:
    for tool, args in bad_calls():
        result = call(held, tool, args)
        assert result["ok"] is False and result["summary"], (tool, args, result)
    assert held.doc == matrix_retail() and held.log == []


def test_random_malformed_arguments_come_back_as_errors_and_change_nothing(
    held: SimpleNamespace,
) -> None:
    for tool, args in ARGS.items():
        # seeded per tool: a failing case comes back on a rerun, and a new tool moves no other's
        rng = random.Random(f"36 {tool}")
        for _ in range(20):
            bad = malformed(rng, args, optional(tool))
            result = call(held, tool, bad)
            assert result["ok"] is False and result["summary"], (tool, bad, result)
    assert held.doc == matrix_retail() and held.log == []


def test_a_bad_argument_comes_back_with_its_path(held: SimpleNamespace) -> None:
    args = {**ARGS["add_task"], "task": {**ARGS["add_task"]["task"], "performer": {"level": 1}}}
    result = call(held, "add_task", args)
    assert result["ok"] is False
    assert "task.performer.department" in [e["path"] for e in result["errors"]]
    draft = call(held, "set_after", BAD["set_after"])
    assert draft["errors"] == [
        {
            "path": "flows[0].stages[8].after[1]",
            "message": "unknown stage 'nope' in flow 'store_launch'",
        }
    ]


def test_add_update_remove_role(held: SimpleNamespace) -> None:
    roles = lambda: held.doc["org"].get("roles")  # noqa: E731
    assert call(held, "add_role", ARGS["add_role"])["summary"] == "Added role: CFO"
    again = call(held, "add_role", ARGS["add_role"])
    assert again["ok"] is False and "already exists" in again["summary"]
    changed = call(held, "update_role", {**ARGS["update_role"], "department": "legal"})
    assert changed["summary"] == "Updated role: cfo"
    assert roles() == [{"key": "cfo", "name": "Chief Financial Officer", "department": "legal"}]
    call(held, "update_role", ARGS["update_role"])  # a null department removes it
    assert roles() == [{"key": "cfo", "name": "Chief Financial Officer"}]
    assert call(held, "remove_role", ARGS["remove_role"])["summary"] == "Removed role: cfo"
    assert roles() == []
    assert call(held, "remove_role", ARGS["remove_role"])["ok"] is False  # gone


def _cfo_signs(held: SimpleNamespace) -> None:
    call(held, "add_role", ARGS["add_role"])
    task = {**ARGS["update_task"], "task_id": "bd_review_draft", "performer": {"role": "cfo"}}
    assert call(held, "update_task", task)["ok"]


def test_remove_role_refused_while_used_names_the_uses(held: SimpleNamespace) -> None:
    _cfo_signs(held)
    result = call(held, "remove_role", ARGS["remove_role"])
    assert result["ok"] is False
    assert result["summary"] == "Role 'cfo' is used by: task bd_review_draft"
    assert [r["key"] for r in held.doc["org"]["roles"]] == ["cfo"]


def test_the_overview_and_the_diff_cover_the_calendar_and_the_organisation(
    held: SimpleNamespace,
) -> None:
    """Issue 538: a read shows the calendar, regions and locale, as they apply when unset."""
    data = call(held, "get_overview", {})["data"]
    assert data["regions"] == []
    assert data["calendar"] == {
        "timezone": "Asia/Kolkata",
        "weekly_off": ["sun"],
        "region_field": None,
        "day_end": "23:59",
        "date_on_day_off": "next",
    }
    assert data["locale"] == {"currency": "INR", "number_format": "en-IN", "country": "IN"}
    held.doc["org"]["calendar"] = {"weekly_off": ["fri"]}  # a 6-day week
    held.doc["org"]["regions"] = [{"key": "north", "name": "North"}]
    held.doc["org"]["roles"] = [{"key": "coo", "name": "COO", "department": "bd"}]
    held.doc["flows"][0]["controls"] = {"withdraw": {"who": [{"role": "coo"}]}}
    data = call(held, "get_overview", {})["data"]
    assert data["calendar"]["weekly_off"] == ["fri"]
    assert data["calendar"]["timezone"] == "Asia/Kolkata"
    assert data["regions"] == [{"key": "north", "name": "North"}]
    # nothing is live here: the organisation is told as new, the calendar against the default one
    groups = {g["key"]: g["lines"] for g in call(held, "diff_vs_live", {})["data"]["groups"]}
    assert "Role added: COO" in groups["people"] and "Region added: North" in groups["people"]
    assert groups["deadlines"] == ["Working calendar: weekly days off Sunday → Friday"]


def test_a_role_is_an_approval_step_and_cant_be_removed_while_it_is(
    held: SimpleNamespace,
) -> None:
    """Issue 509: set_approval_chain takes `{role}` with a `when`; remove_role names the use."""
    call(held, "add_role", ARGS["add_role"])
    one = {"department": None, "level": None, "mode": "one", "of": 1, "k": 1, "when": None}
    big = {"field": "ca_amount", "op": "gt", "value": 1000000}
    steps = [
        {**one, "department": "management", "level": 1, "approver": None},
        {**one, "approver": {"role": "cfo"}, "when": big},
    ]
    args = {**ARGS["set_approval_chain"], "task_id": "fin_ca_entry", "chain": steps}
    result = call(held, "set_approval_chain", args)
    assert result["ok"], result
    assert result["summary"] == (
        "Approval of Enter CA code, KYC and amount: management L1 or above → the cfo role"
        " when ca_amount is more than 1000000"
    )
    chain = task(held.doc, "fin_ca_entry")["approval"]["chain"]
    assert chain[1] == {"approver": {"role": "cfo"}, "when": big}
    removed = call(held, "remove_role", ARGS["remove_role"])
    assert removed["ok"] is False
    assert removed["summary"] == "Role 'cfo' is used by: approval of fin_ca_entry"


def test_overview_lists_roles_and_their_uses(held: SimpleNamespace) -> None:
    assert call(held, "get_overview", {})["data"]["roles"] == []
    _cfo_signs(held)
    roles = call(held, "get_overview", {})["data"]["roles"]
    assert roles == [
        {"key": "cfo", "name": "CFO", "department": "bd", "used_by": ["task bd_review_draft"]}
    ]


def test_set_outcomes_refuses_one_id_twice(held: SimpleNamespace) -> None:
    # both would compile to the same XOR condition, so the second could never be taken
    outcomes = [
        {"id": "ready", "label": "Ready", "to": None, "comment_required": False},
        {"id": "ready", "label": "Not ready", "to": "nso_comms", "comment_required": True},
    ]
    args = sent("set_outcomes", {"task_id": "nso_launch_ready", "outcomes": outcomes})
    result = call(held, "set_outcomes", args)
    assert result["ok"] is False
    assert [e["message"] for e in result["errors"]] == ["duplicate outcome id 'ready'"]
    assert held.doc == matrix_retail() and held.log == []


def test_update_field_never_changes_a_key(held: SimpleNamespace) -> None:
    renamed = call(held, "update_field", {**ARGS["update_field"], "new_key": "site_title"})
    created = call(held, "update_field", {**ARGS["update_field"], "key": "site_title"})
    assert renamed["ok"] is False and created["ok"] is False
    assert held.doc == matrix_retail() and held.log == []


@pytest.mark.usefixtures("address_unfillable")
def test_a_required_field_the_app_cant_fill_is_refused_on_a_form_and_an_optional_one_isnt(
    held: SimpleNamespace,
) -> None:
    address = {
        "key": "shop_address",
        "type": "address",
        "label": "Shop address",
        "options": [],
        "template_rows": [],
        "seed_from": "",
        "default_from": None,
        "validate": None,
        "visible_if": None,
        "required_if": None,
        "lookup": None,
        "options_from": None,
        "pick_from": None,
        "formula": "",
        "help": "",
        "unit": "",
        "on_conflict": "refuse",
    }
    section = ARGS["arrange_form"]["sections"][0]
    rows = [*section["rows"], [{"field": "shop_address", "span": 12}]]
    placed = {**ARGS["arrange_form"], "sections": [{**section, "rows": rows}]}
    assert call(held, "add_field", sent("add_field", {**address, "required": True}))["ok"]
    refused = call(held, "arrange_form", placed)
    assert refused["ok"] is False
    assert refused["errors"] == [
        {
            "path": "forms.bd_upload_loi.sections[0].rows[1][0].field",
            "message": CANT_FILL[1],
        }
    ]
    optional = {**ARGS["update_field"], "key": "shop_address", "label": "Shop address"}
    assert call(held, "update_field", optional)["ok"]
    assert call(held, "arrange_form", placed)["ok"]
    assert [c["tool"] for c in held.log] == ["add_field", "update_field", "arrange_form"]


@pytest.mark.usefixtures("address_unfillable")
def test_validate_lists_a_field_the_app_cant_fill_written_outside_the_log(
    held: SimpleNamespace,
) -> None:
    held.doc = jsonpatch.apply_patch(matrix_retail(), SHOP_ADDRESS)
    problems = asyncio.run(drafts.validate_draft(held.ctx))
    assert [(e.path, e.message) for e in problems] == [CANT_FILL]


def test_validate_draft_and_next_steps_name_a_missing_list_page_and_its_tool(
    held: SimpleNamespace,
) -> None:
    """#350: the Sites page gone, the draft is still valid, but its gaps say what Publish will
    refuse and which tool closes it; next_steps gives the same gaps, errors first."""
    held.ctx.client.stage = "rehearsal"  # unproved paths stop only Release there (issue 539)
    assert call(held, "next_steps", {})["gaps"][0]["severity"] == "warning"  # the template
    apps = held.doc["apps"]
    apps["pages"] = [p for p in apps["pages"] if p["key"] != "sites"]
    apps["nav"] = [n for n in apps["nav"] if n["page"] != "sites"]
    checked = call(held, "validate_draft", {})
    assert checked["ok"] is True
    [gap] = [g for g in checked["gaps"] if g["severity"] == "error"]
    assert gap["rule"] == "flow_list_page" and gap["path"] == "flows[0]"
    assert "store_launch" in gap["message"] and "add_object_views" in gap["tool"]
    assert any("add_object_views" in w["message"] for w in checked["warnings"])
    steps = call(held, "next_steps", {})
    assert steps["gaps"][0] == gap
    assert "1 of them stopping Publish" in steps["summary"]


def test_validate_draft_warns_of_limits_no_value_fits(held: SimpleNamespace) -> None:
    """0advia on #622."""
    number = {"type": "number", "label": "N"}
    held.doc["fields"] |= {
        "least": number | {"validate": {"min": 200}},
        "offer": number | {"validate": {"min": {"field": "least"}, "max": 100}},
    }
    warned = call(held, "validate_draft", {})["warnings"]
    assert any("no value fits 'offer'" in w["message"] for w in warned)


def test_validate_draft_and_next_steps_show_a_matrix_as_a_phase_4_warning(
    held: SimpleNamespace,
) -> None:
    """#388: four routes over the store model and the rent are one policy a rule table should
    hold: a warning in phase 4, never one stopping Publish."""
    before = call(held, "next_steps", {})
    models = ("btc_cafe", "btc_cafe", "kiosk", "kiosk")
    held.doc["flows"][0]["stages"][0]["tasks"][1]["route"] = [
        {
            "when": {"all": [
                {"field": "store_model", "op": "eq", "value": m},
                {"field": "monthly_rent", "op": "gt" if i % 2 else "lte", "value": 200000},
            ]},
            "to": "bd_approve_details",
            "label": f"Route {i}",
        }
        for i, m in enumerate(models)
    ]  # fmt: skip
    checked = call(held, "validate_draft", {})
    [gap] = [g for g in checked["gaps"] if g["rule"] == "condition_matrix"]
    assert gap["path"] == "flows[0].stages[0].tasks[1].route" and gap["phase"] == 4
    assert gap["severity"] == "warning" and gap["tool"] == "set_rule_table"
    if checked["ok"]:
        assert any("rule table" in w["message"] for w in checked["warnings"])
    steps = call(held, "next_steps", {})
    assert gap in steps["gaps"]
    assert steps["phase"] == before["phase"]


def test_a_malformed_flow_key_keeps_validate_draft_and_next_steps_answering(
    held: SimpleNamespace,
) -> None:
    """#370 review: coverage must not raise on a draft the schema refuses (an unhashable key),
    or validate_draft loses its errors and next_steps fails."""
    held.doc["flows"][0]["key"] = []
    checked = call(held, "validate_draft", {})
    assert checked["ok"] is False and checked["errors"], checked
    assert "flow_list_page" in [g["rule"] for g in checked["gaps"]]
    steps = call(held, "next_steps", {})
    assert steps["ok"] is True
    assert steps["gaps"][0]["severity"] == "error"


def test_show_unfilled_shows_what_a_step_still_open_may_fill(held: SimpleNamespace) -> None:
    """Issue 483: Legal and Finance run at once."""
    late = {"task_id": "fin_ca_entry", "show": ["loi_file", "dd_notes"], "show_unfilled": []}
    refused = call(held, "set_show", sent("set_show", late))
    assert not refused["ok"] and "show_unfilled" in json.dumps(refused)
    late["show_unfilled"] = ["dd_notes"]
    assert call(held, "set_show", sent("set_show", late))["ok"]
    assert task(held.doc, "fin_ca_entry")["show_unfilled"] == ["dd_notes"]
    # another edit of the step keeps the mark while the field is shown, and drops it with it
    now = task(held.doc, "fin_ca_entry")
    args = {**ARGS["update_task"], **{k: now[k] for k in ("name", "performer", "form")}}
    args |= {"task_id": "fin_ca_entry", "show": now["show"]}
    assert call(held, "update_task", args)["ok"]
    assert task(held.doc, "fin_ca_entry")["show_unfilled"] == ["dd_notes"]
    assert call(held, "update_task", {**args, "show": ["loi_file"]})["ok"]
    assert "show_unfilled" not in task(held.doc, "fin_ca_entry")


def test_update_task_sets_every_value_so_a_form_or_shown_fields_can_be_cleared(
    held: SimpleNamespace,
) -> None:
    upload = task(matrix_retail(), "bd_upload_loi")
    args = {**ARGS["update_task"], "task_id": "bd_upload_loi", "name": upload["name"]}
    cleared = {**args, "performer": upload["performer"], "form": None, "show": []}
    patch = tools.update_task(matrix_retail(), tools.TaskChanges.model_validate(cleared))
    at = "/flows/0/stages/1/tasks/0"
    assert [p for p in patch if p["op"] == "remove"] == [
        {"op": "remove", "path": f"{at}/form"},
        {"op": "remove", "path": f"{at}/show"},
    ]
    assert call(held, "update_task", {**cleared, "form": "bd_upload_loi"})["ok"]
    assert task(held.doc, "bd_upload_loi") == {k: v for k, v in upload.items() if k != "show"}


def test_load_template_only_replaces_an_untouched_draft(held: SimpleNamespace) -> None:
    assert call(held, "load_template", sent("load_template", {"template": "matrix-retail"})) == {
        "ok": True,
        "summary": "Nothing changed",
        "draft_sha256": sha(matrix_retail()),
    }
    assert call(held, "add_field", ARGS["add_field"])["ok"]
    refused = call(held, "load_template", sent("load_template", {"template": "qsr"}))
    assert refused["ok"] is False and "unchanged template" in refused["summary"]
    assert [c["tool"] for c in held.log] == ["add_field"]


def test_set_sla_on_a_task_and_an_approval_and_clear_it(held: SimpleNamespace) -> None:
    sla = {
        "due": "P2D",
        "remind": ["PT4H"],
        "on_breach": {"after": "P3D", "from": "due", "do": "close_case"},
    }
    done = call(held, "set_sla", {**ARGS["set_sla"], "sla": sla})
    assert done["ok"] and done["summary"] == (
        "SLA set on Upload LOI (due 2 days after it opens; reminds 4 hours before due;"
        " closes the case 3 days after due)"
    )
    assert task(held.doc, "bd_upload_loi")["sla"] == sla
    briefs = [
        b
        for st in tools.overview(held.doc)["flows"][0]["stages"]
        for b in st["tasks"]
        if b.get("id") == "bd_upload_loi"
    ]
    assert "sla" in briefs[0]["flags"].split(",")
    # an approval step: a task without an approval has none to put an SLA on
    on_approval = {**ARGS["set_sla"], "task_id": "fc_send", "on": "approval"}
    refused = call(held, "set_sla", {**on_approval, "sla": {"due": "P1D"}})
    assert refused["ok"] is False and "Task fc_send has no approval" in refused["summary"]
    assert call(held, "set_approval_chain", ARGS["set_approval_chain"])["ok"]
    breach = {"due": "P1D", "on_breach": {"after": "P2D", "from": "due", "do": "approve"}}
    assert call(held, "set_sla", {**on_approval, "sla": breach})["ok"]
    assert task(held.doc, "fc_send")["approval"]["sla"] == breach
    # replacing the chain keeps the approval's SLA; a task's own breach can't reject
    assert call(held, "set_approval_chain", ARGS["set_approval_chain"])["ok"]
    assert task(held.doc, "fc_send")["approval"]["sla"] == breach
    bad = {"due": "P1D", "on_breach": {"after": "P2D", "do": "reject"}}
    assert call(held, "set_sla", {**ARGS["set_sla"], "sla": bad})["ok"] is False
    # null clears each, and clearing again changes nothing
    for args in (ARGS["set_sla"], on_approval):
        cleared = call(held, "set_sla", {**args, "sla": None})
        name = task(held.doc, args["task_id"])["name"]
        assert cleared["ok"] and cleared["summary"] == f"SLA cleared on {name}"
    assert "sla" not in task(held.doc, "bd_upload_loi")
    assert "sla" not in task(held.doc, "fc_send")["approval"]
    assert call(held, "set_sla", {**ARGS["set_sla"], "sla": None})["summary"] == "Nothing changed"


def test_set_sla_changes_one_part_and_says_it_in_words(held: SimpleNamespace) -> None:
    """Issue 514: only the keys given change; a null one goes; `count` is the SLA's own."""
    whole = {
        "due": "P5D",
        "count": "working",
        "remind": ["P1D"],
        "escalate": [{"after": "P2D", "from": "due", "to": "initiator"}],
    }
    first = call(held, "set_sla", {**ARGS["set_sla"], "sla": whole})
    assert first["ok"], first

    def change(**sla: Any) -> str:
        done = call(held, "set_sla", {**ARGS["set_sla"], "sla": sla})
        assert done["ok"], done
        return done["summary"].removeprefix("SLA set on Upload LOI (").removesuffix(")")

    said = change(escalate=[{"after": "P1D", "to": "initiator"}])
    assert said == "escalates 1 working day after due to the initiator"
    escalate = [{"after": "P1D", "from": "due", "to": "initiator"}]  # `from` written out
    assert task(held.doc, "bd_upload_loi")["sla"] == {**whole, "escalate": escalate}
    said = change(
        escalate=[
            {"after": "P1DT4H", "from": "created", "to": {"department": "bd", "level": 2}},
            {"after": "PT0S", "to": "initiator", "action": "reassign"},
        ]
    )
    assert said == (
        "escalates 1 working day 4 hours after it opens to bd L2;"
        " hands over when due to the initiator"
    )
    # issue 516: a deadline that only tells, and one that ends the step
    said = change(
        escalate=[{"after": "PT0S", "to": "holders_manager", "action": "notify"}],
        on_breach={"after": "P30D", "do": "reject_case", "reason": "No LOI"},
    )
    assert said == (
        "tells the holder's manager when due; rejects the case 30 working days after due (No LOI)"
    )
    # issue 518: a part that counts other days than the deadline says so
    said = change(
        due="P30D",
        count="calendar",
        remind=[{"before": "P5D", "count": "working"}, "P1D"],
        escalate=[{"after": "P2D", "to": "initiator", "count": "working"}],
    )
    assert said == (
        "due 30 days after it opens; counts calendar time; reminds 5 working days before due and"
        " 1 day before due; escalates 2 working days after due to the initiator"
    )
    assert task(held.doc, "bd_upload_loi")["sla"]["remind"][0]["count"] == "working"
    change(due="P5D", count="working")
    change(on_breach=None)
    assert change(remind=None, escalate=None) == "no reminders; no escalation"
    assert task(held.doc, "bd_upload_loi")["sla"] == {"due": "P5D", "count": "working"}


def test_set_sla_on_an_older_draft_keeps_what_it_does_not_change(held: SimpleNamespace) -> None:
    """Issue 514: a draft stored before v7 counts from the opening; an edit writes that out, so
    what the owner now adds counts from due and the rest stays as it was."""
    held.doc["schema_version"] = 6
    task(held.doc, "bd_upload_loi")["sla"] = {
        "due": "P2D",
        "escalate": [{"after": "P3D", "to": "next_level"}],
    }
    breach = {"after": "P1D", "do": "close_case"}
    assert call(held, "set_sla", {**ARGS["set_sla"], "sla": {"on_breach": breach}})["ok"]
    assert task(held.doc, "bd_upload_loi")["sla"] == {
        "due": "P2D",
        "escalate": [{"after": "P3D", "from": "created", "to": "next_level"}],
        "on_breach": {**breach, "from": "due"},
    }


def test_an_empty_approval_chain_removes_the_approval(held: SimpleNamespace) -> None:
    assert call(held, "set_approval_chain", ARGS["set_approval_chain"])["ok"]
    none = {**ARGS["set_approval_chain"], "chain": []}
    assert call(held, "set_approval_chain", none)["ok"]
    assert "approval" not in task(held.doc, "fc_send")
    assert call(held, "set_approval_chain", none)["summary"] == "Nothing changed"


def test_an_approval_everyone_is_barred_from_gets_a_fallback(held: SimpleNamespace) -> None:
    """Issue 503: replacing the chain keeps it, as its deadline; `wait` takes it away."""
    chain = ARGS["set_approval_chain"]
    for to in ({"department": "bd", "level": 1}, "allow_with_reason"):
        assert call(held, "set_approval_chain", {**chain, "if_all_barred": to})["ok"]
        assert task(held.doc, "fc_send")["approval"]["if_all_barred"] == to
    two = {
        **chain,
        "chain": [*chain["chain"], {**chain["chain"][0], "department": "management", "level": 1}],
    }
    assert call(held, "set_approval_chain", two)["ok"]  # one approver more, nothing said of it
    assert len(task(held.doc, "fc_send")["approval"]["chain"]) == len(two["chain"])
    assert task(held.doc, "fc_send")["approval"]["if_all_barred"] == "allow_with_reason"
    assert call(held, "set_approval_chain", {**chain, "if_all_barred": "wait"})["ok"]
    assert "if_all_barred" not in task(held.doc, "fc_send")["approval"]
    refused = call(held, "set_approval_chain", {**chain, "if_all_barred": {"role": "nope"}})
    assert not refused["ok"] and "is not in org.roles" in json.dumps(refused)


def test_an_approval_names_the_stages_that_need_it(held: SimpleNamespace) -> None:
    """Issue 844: told once, kept when the chain changes, and only a later stage may be named."""
    args = {**ARGS["set_approval_chain"], "task_id": "bd_site_details", "send_back_to": []}
    own = held.doc["flows"][0]["stages"][0]["key"]

    def chain(**more: Any) -> dict[str, Any]:
        return {**args, "chain": [{**args["chain"][0], **more}]}

    def named() -> Any:
        (task,) = [
            t
            for t in tasks_in(held.doc["flows"][0]["stages"][0]["tasks"])
            if t["id"] == "bd_site_details"
        ]
        return task["approval"]["chain"][0].get("needed_by")

    said = call(held, "set_approval_chain", chain(needed_by=["bd_loi"]))
    assert said["ok"] and "before bd_loi" in said["summary"], said
    assert named() == ["bd_loi"]
    assert call(held, "set_approval_chain", chain())["ok"]
    assert named() == ["bd_loi"]
    wrong = call(held, "set_approval_chain", chain(needed_by=[own]))
    assert not wrong["ok"] and "name a later one" in wrong["errors"][0]["message"]
    assert call(held, "set_approval_chain", chain(needed_by=[]))["ok"]
    assert named() is None


def test_set_approval_chain_keeps_allow_self(held: SimpleNamespace) -> None:
    t = task(held.doc, "fc_send")
    t["approval"] = {"chain": [{"approver": {"department": "bd", "level": 1}}], "allow_self": True}
    assert call(held, "set_approval_chain", ARGS["set_approval_chain"])["ok"]
    assert task(held.doc, "fc_send")["approval"]["allow_self"] is True


def test_an_approval_step_takes_a_rule_and_an_approver_the_case_names(
    held: SimpleNamespace,
) -> None:
    one = {"department": None, "level": None, "mode": "one", "of": 1, "k": 1}
    up, big = {"relative": "initiator", "up": 1}, {"field": "ca_amount", "op": "gt", "value": 5}
    steps = [{**one, "approver": up}, {**one, "department": "management", "level": 1, "when": big}]
    args = {**ARGS["set_approval_chain"], "task_id": "fin_ca_entry"}
    result = call(held, "set_approval_chain", {**args, "chain": steps})
    assert result["ok"], result
    assert result["summary"] == (
        "Approval of Enter CA code, KYC and amount: 1 level above the initiator →"
        " management L1 or above when ca_amount is more than 5"
    )
    assert task(held.doc, "fin_ca_entry")["approval"]["chain"] == [
        {"approver": up},
        {"approver": {"department": "management", "level": 1, "or_above": True}, "when": big},
    ]
    for bad in (one, {**one, "approver": {"boss": 1}}, {**steps[1], "approver": up}):
        assert not call(held, "set_approval_chain", {**args, "chain": [bad]})["ok"], bad


def test_an_edit_made_on_a_read_older_than_the_draft_is_refused(held: SimpleNamespace) -> None:
    def read() -> str:
        return call(held, "get_task", {"task_id": "bd_upload_loi"})["draft_sha256"]

    def update_field(seen: str) -> Doc:
        return call(held, "update_field", {**ARGS["update_field"], "draft_sha256": seen})

    before = read()
    # a person changes the draft in the console after the agent read it
    asyncio.run(drafts.apply_change(held.ctx, OWNER, "set_theme", CHANGES[2], "Accent: copper"))
    assert update_field(before) == {"ok": False, "summary": drafts.STALE}
    assert [c["tool"] for c in held.log] == ["set_theme"]
    after = read()
    done = update_field(after)
    assert done["ok"] and done["draft_sha256"] == sha(held.doc) != after != before
    assert [c["tool"] for c in held.log] == ["set_theme", "update_field"]


def test_a_long_result_is_cut_and_says_so(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "truncated" not in call(held, "get_overview", {})  # the Matrix Retail draft fits
    monkeypatch.setattr(tools, "MAX_DATA", 100)
    monkeypatch.setattr(tools, "MAX_ERRORS", 2)
    overview = call(held, "get_overview", {})
    assert overview["truncated"] is True
    assert overview["data"] == json.dumps(tools.overview(matrix_retail()))[:100]
    assert "draft_sha256" not in overview  # no edit may build on a read it couldn't see whole
    assert overview["summary"].endswith("(cut: read the parts with get_task, get_form or get_page)")
    empty = call(held, "add_field", sent("add_field", {}))  # five arguments missing
    assert empty["truncated"] is True and len(empty["errors"]) == 2


# Anthropic's structured-output limits, summed over every strict schema in one request
# ("Schema complexity limits"; past any of them the request is a 400):
# https://platform.claude.com/docs/en/build-with-claude/structured-outputs
STRICT_TOOLS, UNION_PARAMETERS, OPTIONAL_PARAMETERS = 20, 16, 24


def schemas(node: Any) -> Iterator[Doc]:
    """Every object schema inside a JSON Schema, `$defs` included."""
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from schemas(value)
    elif isinstance(node, list):
        for value in node:
            yield from schemas(value)


def test_the_strict_tools_fit_the_api_limits() -> None:
    strict = [d for d in tools.definitions() if d["strict"]]
    parameters = [  # every property of every object, nested ones and `$defs` included
        (p, name in o.get("required", []))
        for d in strict
        for o in schemas(d["input_schema"])
        for name, p in o.get("properties", {}).items()
    ]
    unions = [p for p, _ in parameters if "anyOf" in p or isinstance(p.get("type"), list)]
    optional = [p for p, required in parameters if not required]
    assert len(strict) <= STRICT_TOOLS, len(strict)
    assert len(unions) <= UNION_PARAMETERS, len(unions)
    assert len(optional) <= OPTIONAL_PARAMETERS, len(optional)


def test_every_tool_schema_is_strict_and_names_no_client_or_tenant() -> None:
    definitions = tools.definitions()
    assert [d["name"] for d in definitions] == list(tools.TOOLS)
    assert sorted(tools.TOOLS) == sorted(ARGS)  # a row per tool, and no tool beyond the spec
    for d in definitions:
        objects = list(schemas(d["input_schema"]))
        # a block's props: free-form here, checked against its manifest when the draft validates
        free = [o for o in objects if o["additionalProperties"] is not False]
        # the edits are strict but those with props, which a strict schema can't hold, and those
        # added since the cap (`strict=False`); reads and checks aren't, to stay inside the limits
        t = tools.TOOLS[d["name"]]
        assert d["strict"] is (t.edit is not None and t.strict) and d["description"]
        assert not t.strict or not free
        assert objects[0] is d["input_schema"]
        for schema in objects:
            properties = schema.get("properties", {})
            assert schema["additionalProperties"] is False or not properties, d["name"]
            # a strict tool names every key; another's may be left out, and then has a default
            left_out = set(properties) - set(schema.get("required", []))
            assert not (d["strict"] and left_out), d["name"]
            assert all("default" in properties[k] for k in left_out), d["name"]
            # reset_draft and import_fragment name the client they read a release from (#227), never
            # the one they edit: that is the console's or the MCP's `client_id`
            reads = d["name"] in ("reset_draft", "import_fragment")
            assert not [p for p in properties if "tenant" in p or ("client" in p and not reads)]
    # keywords strict tool schemas don't take: the draft's validation checks these instead
    assert not re.search(
        r'"(minLength|maxLength|minimum|maximum|pattern)":',
        json.dumps([d for d in definitions if d["strict"]]),  # #224's bounds are not strict
    )


def test_v1_renders_exactly_what_zm_forms_draws() -> None:
    drawn = set(re.findall(r'case "(\w+)":', ZM_FORM.read_text()))
    assert drawn == drafts.V1_RENDERS
    assert drawn < set(get_args(FieldType))


# --- integration: the pilot vault --------------------------------------------------------------


def run(c: Clients, *calls: tuple[str, Any]) -> list[Doc]:
    async def go() -> list[Doc]:
        async with Stack(c) as stack:
            return await agent(await stack.ctx("pilot"), c.owner, calls)

    return asyncio.run(go())


@pytest.mark.integration
def test_every_edit_lands_in_the_vault_logged_with_its_tool(pilot: Clients) -> None:  # noqa: F811
    results = run(pilot, *edits())
    assert all(r["ok"] for r in results), results
    log = vault_sql(
        "pilot", "select tool, summary, after_sha256 from app.draft_changes order by id"
    )
    [(draft,)] = vault_sql("pilot", "select workflow from app.drafts")
    assert log == [
        (tool, r["summary"], r["draft_sha256"])
        for (tool, _), r in zip(edits(), results, strict=True)
    ]
    assert canonical(draft) == canonical(fold())


@pytest.mark.integration
def test_bad_arguments_leave_the_vault_draft_as_it_was(pilot: Clients) -> None:  # noqa: F811
    [first] = run(pilot, ("add_field", ARGS["add_field"]))
    results = run(pilot, *bad_calls())
    assert first["ok"] and not [r for r in results if r["ok"]]
    [(logged,)] = vault_sql("pilot", "select after_sha256 from app.draft_changes")  # still one
    [(now,)] = vault_sql("pilot", f"select {drafts._DRAFT_SHA}")
    assert now == logged


@pytest.mark.integration
def test_reads_answer_from_the_vault(pilot: Clients) -> None:  # noqa: F811
    results = run(pilot, *[(tool, args) for tool, args, *_ in READS])
    for (tool, _, look, want), result in zip(READS, results, strict=True):
        assert look(result) == want, tool
    assert vault_sql("pilot", "select count(*) from app.draft_changes") == [(0,)]
    [(now,)] = vault_sql("pilot", f"select {drafts._DRAFT_SHA}")
    assert results[0]["draft_sha256"] == now


@pytest.mark.integration
def test_an_edit_on_a_stale_read_is_refused_in_the_vault(pilot: Clients) -> None:  # noqa: F811
    async def go() -> tuple[Doc, Doc]:
        async with Stack(pilot) as stack:
            ctx = await stack.ctx("pilot")
            read = await tools.call(ctx, pilot.owner, "get_task", {"task_id": "bd_upload_loi"})
            await drafts.apply_change(ctx, pilot.owner, "set_theme", CHANGES[2], "Accent: copper")
            stale = {**ARGS["update_field"], "draft_sha256": read["draft_sha256"]}
            return read, await tools.call(ctx, pilot.owner, "update_field", stale)

    read, refused = asyncio.run(go())
    assert refused == {"ok": False, "summary": drafts.STALE}
    [(tool, logged)] = vault_sql("pilot", "select tool, after_sha256 from app.draft_changes")
    assert tool == "set_theme" and logged != read["draft_sha256"]


@pytest.mark.integration
def test_load_template_replaces_the_seeded_draft_but_not_one_with_work_in_it(
    pilot: Clients,  # noqa: F811
) -> None:
    loaded, added, refused = run(
        pilot,
        # the draft round-tripped jsonb: still the template
        ("load_template", sent("load_template", {"template": "qsr"})),
        ("add_field", ARGS["add_field"]),
        ("load_template", sent("load_template", {"template": "matrix-retail"})),
    )
    assert loaded["ok"] and added["ok"] and not refused["ok"]
    assert vault_sql("pilot", "select tool from app.draft_changes order by id") == [
        ("load_template",),
        ("add_field",),
    ]


def test_renaming_levels_keeps_their_scope_unless_one_is_sent() -> None:
    """#56: a rename sends `scope: null`, which must not drop Legal L1's `own`."""
    doc = matrix_retail()
    patch = tools.set_levels(
        doc,
        tools.Levels.model_validate(
            {
                "draft_sha256": "x",
                "department": "legal",
                "levels": [
                    {"name": "Counsel", "scope": None},
                    {"name": "Senior counsel", "scope": "all"},
                ],
            }
        ),
    )
    assert patch[0]["value"] == [
        {"n": 1, "name": "Counsel", "scope": "own"},
        {"n": 2, "name": "Senior counsel"},
    ]


def test_set_approval_chain_takes_send_back_choices_and_reject_reasons() -> None:
    """#52: one target stays a string (plain Send back); several are the approver's choice."""
    doc = matrix_retail()
    args = {
        "draft_sha256": "x",
        "task_id": "fc_send",
        "chain": [{"department": "management", "level": 1, "mode": "one", "of": 1, "k": 1}],
        "allow_reject": True,
        "reject_reasons": [{"id": "budget", "label": "Over budget"}],
        "on_reject": "close_case",
    }
    one = tools.set_approval_chain(
        doc, tools.ApprovalChain.model_validate({**args, "send_back_to": ["fc_send"]})
    )
    assert one[0]["value"]["send_back_to"] == "fc_send"
    assert one[0]["value"]["reject_reasons"] == [{"id": "budget", "label": "Over budget"}]
    several = tools.set_approval_chain(
        doc, tools.ApprovalChain.model_validate({**args, "send_back_to": ["fc_send", "fc_actuals"]})
    )
    assert several[0]["value"]["send_back_to"] == ["fc_send", "fc_actuals"]
    assert several[0]["value"]["on_reject"] == "close_case"  # written: left out, it rejects


def test_set_outcomes_takes_a_button_that_rejects_the_case(held: SimpleNamespace) -> None:
    """Issue 552: `@reject` with its reasons; a button without any stores no empty list."""
    title = {"id": "title", "label": "Title not clear"}
    failed = {"id": "failed", "label": "Failed", "to": "@reject", "comment_required": True}
    clear = {"id": "clear", "label": "Clear", "to": None, "comment_required": False}
    args = {"task_id": "bd_review_draft", "outcomes": [clear, failed | {"reject_reasons": [title]}]}
    assert call(held, "set_outcomes", sent("set_outcomes", args))["ok"]
    [task] = [
        t
        for s in held.doc["flows"][0]["stages"]
        for t in s["tasks"]
        if t.get("id") == "bd_review_draft"
    ]
    assert task["outcomes"][1]["reject_reasons"] == [title]
    assert "reject_reasons" not in task["outcomes"][0]
    long = failed | {"reject_reasons": [{"id": "title", "label": "x" * 201}]}
    args = {"task_id": "bd_review_draft", "outcomes": [clear, long]}
    assert not call(held, "set_outcomes", sent("set_outcomes", args))["ok"]


def test_set_approval_chain_says_what_a_reject_does() -> None:
    """Issue 216: end_stage (and issue 552's ends) as it is, a task id as a rework loop `{to}`."""
    doc = matrix_retail()
    args = {
        "draft_sha256": "x",
        "task_id": "fc_send",
        "chain": [{"department": "management", "level": 1, "mode": "one", "of": 1, "k": 1}],
        "send_back_to": [],
        "allow_reject": True,
        "reject_reasons": [],
    }
    for on_reject, stored in (
        ("reject_case", "reject_case"),
        ("end_stage", "end_stage"),
        ("fc_send", {"to": "fc_send"}),
    ):
        a = tools.ApprovalChain.model_validate({**args, "on_reject": on_reject})
        assert tools.set_approval_chain(doc, a)[0]["value"]["on_reject"] == stored


def test_update_stage_sets_and_removes_run_if(held: SimpleNamespace) -> None:
    """Issue 216: a rule (as `_rule` normalises it) on the stage; `{}` removes it."""
    flow = held.doc["flows"][0]
    stage, before = flow["stages"][1]["key"], flow["stages"][0]["key"]
    rule = {"stage": before, "is": "completed"}
    args = {
        "flow": flow["key"],
        "stage": stage,
        "name": None,
        "department": None,
        "sla_days": None,
        "short": None,
        "icon": None,
        "run_if": rule,
    }
    result = call(held, "update_stage", sent("update_stage", args))
    assert result["ok"], result
    assert held.doc["flows"][0]["stages"][1]["run_if"] == rule
    result = call(held, "update_stage", sent("update_stage", {**args, "run_if": {}}))
    assert result["ok"], result
    assert "run_if" not in held.doc["flows"][0]["stages"][1]


def test_a_stage_takes_its_full_trigger_as_it_is_added_and_changed(held: SimpleNamespace) -> None:
    """Issue 549: no `set_after` needed to put a step, an `any` or `if_not_met` right."""
    two = [{"stage": "project", "step": "prj_accept"}, {"stage": "nso", "needs": "success"}]
    added = {**ARGS["add_stage"], "after": two, "if_not_met": "skip"}
    result = call(held, "add_stage", sent("add_stage", added))
    assert result["ok"], result
    new = stage(held.doc, "handover")
    assert new["after"] == [{"stage": "project", "step": "prj_accept"}, "nso"]
    assert new["if_not_met"] == "skip"

    def change(**args: Any) -> Doc:
        given = {"flow": "store_launch", "stage": "handover", **args}
        result = call(held, "update_stage", sent("update_stage", given))
        assert result["ok"], result
        return stage(held.doc, "handover")

    some = [{"any": ["nso", {"stage": "project", "step": "prj_accept"}], "at_least": 1}]
    assert change(after=some)["after"] == [{"any": [two[0], "nso"][::-1]}]
    now = change(name="Hand-over", if_not_met="wait")  # null `after` keeps it
    assert (now["name"], len(now["after"]), now["if_not_met"]) == ("Hand-over", 1, "wait")
    now = change(after=[])
    assert now["after"] == [] and "if_not_met" not in now


def test_update_stage_sets_and_removes_short_and_icon(held: SimpleNamespace) -> None:
    """S3-40: the case cards' stage strip shows a stage's `short` and `icon`; "" removes them."""
    args = {
        "flow": "store_launch",
        "stage": "nso",
        "name": None,
        "department": None,
        "sla_days": None,
        "short": "NSO",
        "icon": "rocket",
        "run_if": None,
    }
    result = call(held, "update_stage", sent("update_stage", args))
    assert result["ok"], result
    assert (stage(held.doc, "nso")["short"], stage(held.doc, "nso")["icon"]) == ("NSO", "rocket")
    result = call(held, "update_stage", sent("update_stage", {**args, "short": "", "icon": ""}))
    assert result["ok"], result
    assert "short" not in stage(held.doc, "nso") and "icon" not in stage(held.doc, "nso")
    # the schema bounds them: a long short name or an unknown icon fails validation
    for bad in ({"short": "Ready to open!"}, {"icon": "unicorn"}):
        refused = call(held, "update_stage", sent("update_stage", {**args, **bad}))
        assert refused["ok"] is False, bad


def test_set_approval_chain_refuses_a_reason_option_would_refuse() -> None:
    """The strict schema can't bound a reason's id: the edit does, before any patch."""
    from zm_api.errors import UnprocessableContent

    args = {
        "on_reject": "close_case",
        "draft_sha256": "x",
        "task_id": "fc_send",
        "chain": [{"department": "management", "level": 1, "mode": "one", "of": 1, "k": 1}],
        "send_back_to": [],
        "allow_reject": True,
        "reject_reasons": [{"id": "", "label": "No id"}],
    }
    with pytest.raises(UnprocessableContent, match="id of 1-80"):
        tools.set_approval_chain(matrix_retail(), tools.ApprovalChain.model_validate(args))


# --- #225: structural edits and the dogfood footguns ----------------------------------------------

NEW_TOOLS = [
    "update_stage",
    "remove_stage",
    "remove_department",
    "set_show",
    "set_performer",
    "add_nav_item",
    "remove_nav_item",
    "update_document_slot",
    "remove_form",
    "remove_page",
    "renumber_levels",
    "set_statuses",
    "set_sets_status",
    "set_notifications",
    "add_kpi",
    "update_kpi",
    "remove_kpi",
    "set_kpi_scope",
    "set_backdrop",
    "set_broadcasts",
    "set_start_rules",
    "set_unique",
    "set_case_priority",
    "set_skip_if",
    "set_routes",
]


def refused(state: SimpleNamespace, tool: str, args: Doc) -> str:
    """The summary of a call that comes back ok=false, the draft as it was."""
    before, logged = copy.deepcopy(state.doc), len(state.log)
    result = call(state, tool, sent(tool, args))
    assert result["ok"] is False, result
    assert state.doc == before and len(state.log) == logged
    return result["summary"]


def test_new_tools_are_not_strict() -> None:
    by_name = {d["name"]: d for d in tools.definitions()}
    assert all(by_name[n]["strict"] is False and not tools.TOOLS[n].strict for n in NEW_TOOLS)
    assert all(tools.TOOLS[n].edit is not None for n in NEW_TOOLS)
    assert sum(d["strict"] for d in by_name.values()) <= STRICT_TOOLS


def test_remove_stage_is_refused_naming_the_stage_after_it(held: SimpleNamespace) -> None:
    said = refused(held, "remove_stage", {"flow": "store_launch", "stage": "legal"})
    assert "stage 'design' runs after it" in said


def test_remove_stage_is_refused_while_a_task_shows_a_field_only_it_collects(
    held: SimpleNamespace,
) -> None:
    form = held.doc["forms"]["fc_actuals"]["sections"][0]["rows"][0][0]["field"]
    task(held.doc, "bd_upload_loi")["show"] = [form]
    said = refused(held, "remove_stage", {"flow": "store_launch", "stage": "closure"})
    assert f"task 'bd_upload_loi' shows field '{form}', which only stage 'closure' collects" in said


def test_a_document_slot_with_no_section_lands_in_documents_with_no_audience(
    held: SimpleNamespace,
) -> None:
    form = held.doc["forms"]["bd_upload_loi"]
    held.doc["fields"]["fin_note"] = {"type": "text", "label": "Finance note"}
    form["sections"].append(
        {
            "key": "fin",
            "title": "Finance",
            "rows": [[{"field": "fin_note"}]],
            "visible_to": ["finance"],
        }
    )
    held.doc["org"]["departments"].append(
        {"key": "finance", "name": "Finance", "levels": [{"n": 1, "name": "Accountant"}]}
    )
    args = {"task_id": "bd_upload_loi", "key": "lease_copy", "label": "Lease copy", **SLOT}
    result = call(held, "add_document_slot", sent("add_document_slot", args))
    assert result["ok"], result
    sections = held.doc["forms"]["bd_upload_loi"]["sections"]
    assert sections[1]["visible_to"] == ["finance"] and sections[1]["rows"] == [
        [{"field": "fin_note"}]
    ]
    assert sections[-1] == {
        "key": "documents",
        "title": "Documents",
        "rows": [[{"field": "lease_copy"}]],
    }
    assert result["summary"].endswith("(in section Documents, visible to everyone)")
    # the next slot goes in the same section; a section that isn't there is a 422
    again = {**args, "key": "deed_copy", "label": "Deed copy"}
    assert call(held, "add_document_slot", sent("add_document_slot", again))["ok"]
    assert len(held.doc["forms"]["bd_upload_loi"]["sections"]) == len(sections)
    said = refused(held, "add_document_slot", {**args, "key": "x_copy", "section": "nope"})
    assert "no section 'nope'" in said


def test_a_document_slot_can_name_its_section(held: SimpleNamespace) -> None:
    args = {"task_id": "bd_upload_loi", "key": "lease_copy", "label": "Lease copy", **SLOT}
    result = call(
        held, "add_document_slot", sent("add_document_slot", {**args, "section": "details"})
    )
    assert result["ok"] and result["summary"].endswith(
        "(in section Upload LOI, visible to everyone)"
    )
    assert held.doc["forms"]["bd_upload_loi"]["sections"][0]["rows"][-1] == [
        {"field": "lease_copy"}
    ]


def test_renaming_a_level_lists_every_task_and_chain_step_using_it(
    held: SimpleNamespace,
) -> None:
    chain = {
        "task_id": "nso_comms",
        "chain": [{"department": "legal", "level": 1, "mode": "one", "of": 1, "k": 1}],
        "send_back_to": [],
        "allow_reject": True,
        "reject_reasons": [],
        "on_reject": "close_case",
    }
    assert call(held, "set_approval_chain", sent("set_approval_chain", chain))["ok"]
    held.doc["forms"]["legal_licensing"]["sections"][0]["visible_to"] = ["legal:1"]
    levels = [
        {"name": "Counsel", "scope": None},
        {"name": "Legal Supervisor", "scope": None},
    ]
    result = call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": levels}))
    assert result["ok"], result
    users = tools._department_uses({**held.doc, "org": matrix_retail()["org"]}, "legal", 1)
    assert "task legal_dd_checklist (performer)" in users and "approval chain of nso_comms" in users
    for use in users:
        assert use in result["summary"], (use, result["summary"])
    assert "legal:1 (Legal Executive) renamed Counsel" in result["summary"]
    assert held.log[-1]["summary"] == result["summary"]


def test_empty_outcomes_remove_the_key(held: SimpleNamespace) -> None:
    assert "outcomes" in task(held.doc, "bd_review_draft")
    patch = tools.set_outcomes(
        held.doc,
        tools.Outcomes.model_validate(
            {"draft_sha256": "x", "task_id": "bd_review_draft", "outcomes": []}
        ),
    )
    assert [op["op"] for op in patch] == ["remove"] and patch[0]["path"].endswith("/outcomes")
    result = call(
        held, "set_outcomes", sent("set_outcomes", {"task_id": "bd_review_draft", "outcomes": []})
    )
    assert result["ok"], result
    assert "outcomes" not in task(held.doc, "bd_review_draft")
    # none to remove: no patch at all
    none = tools.Outcomes.model_validate(
        {"draft_sha256": "x", "task_id": "nso_launch_ready", "outcomes": []}
    )
    assert tools.set_outcomes(matrix_retail(), none) == []


def test_inserting_a_level_below_is_refused_and_points_to_renumber_levels(
    held: SimpleNamespace,
) -> None:
    levels = [
        {"name": "Legal Trainee", "scope": None},
        {"name": "Legal Executive", "scope": None},
        {"name": "Legal Supervisor", "scope": None},
    ]
    said = refused(held, "set_levels", {"department": "legal", "levels": levels})
    assert "renumbers it: use renumber_levels" in said and "name to another" in said
    # appended at the top, renamed in place, and removed from the top (when unused) are fine
    top = [*levels[1:], {"name": "Legal Head", "scope": None}]
    assert call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": top}))[
        "ok"
    ]
    gone = [{"name": "Legal Executive", "scope": None}, {"name": "Legal Supervisor", "scope": None}]
    assert call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": gone}))[
        "ok"
    ]
    said = refused(held, "set_levels", {"department": "legal", "levels": gone[:1]})
    assert "Level legal:2" in said  # a chain step or audience still names it


def test_renumber_levels_rewrites_performers_chains_and_audiences(held: SimpleNamespace) -> None:
    one = {"mode": "one", "of": 1, "k": 1}  # exactly the level: "or above" isn't renumbered
    chain = {
        "task_id": "nso_comms",
        "chain": [
            {"department": "legal", "level": 1, "or_above": False, **one},
            {"department": "bd", "level": 1, "or_above": False, **one},
        ],
        "send_back_to": [],
        "allow_reject": True,
        "reject_reasons": [],
        "on_reject": "close_case",
    }
    assert call(held, "set_approval_chain", sent("set_approval_chain", chain))["ok"]
    held.doc["forms"]["legal_licensing"]["sections"][0]["visible_to"] = ["legal", "management"]
    held.doc["apps"]["nav"][3]["visible_to"] = ["legal"]
    top = [{"name": "Legal Executive", "scope": None}, {"name": "Legal Supervisor", "scope": None}]
    top.append({"name": "Legal Trainee", "scope": None})
    assert call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": top}))[
        "ok"
    ]
    move = [{"from_n": 3, "to_n": 1}, {"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 3}]
    result = call(
        held, "renumber_levels", sent("renumber_levels", {"department": "legal", "mapping": move})
    )
    assert result["ok"], result
    doc = held.doc
    assert [lv["name"] for lv in dept(doc, "legal")["levels"]][0] == "Legal Trainee"
    assert task(doc, "legal_dd_checklist")["performer"]["level"] == 2
    assert task(doc, "nso_comms")["approval"]["chain"] == [
        {"approver": {"department": "legal", "level": 2, "or_above": False}},
        {
            "approver": {"department": "bd", "level": 1, "or_above": False}
        },  # another department's ladder: untouched
    ]
    # a plain department is every level: it stays as it is
    assert doc["forms"]["legal_licensing"]["sections"][0]["visible_to"] == ["legal", "management"]
    assert doc["apps"]["nav"][3]["visible_to"] == ["legal"]
    for found in ("approval chain of nso_comms", "task legal_dd_checklist (performer)"):
        assert found in result["summary"]
    assert "until the next publish" not in result["summary"]
    assert "Not moved" not in result["summary"]  # nobody holds a moved level here
    # a number that is not there, two levels on one number
    said = refused(
        held, "renumber_levels", {"department": "legal", "mapping": [{"from_n": 9, "to_n": 1}]}
    )
    assert "no level 9" in said
    outside = [{"from_n": 3, "to_n": 9}]
    assert "outside 1..3" in refused(
        held, "renumber_levels", {"department": "legal", "mapping": outside}
    )
    two = [{"from_n": 1, "to_n": 2}, {"from_n": 1, "to_n": 3}]
    assert "moved twice" in refused(
        held, "renumber_levels", {"department": "legal", "mapping": two}
    )
    same = [{"from_n": 1, "to_n": 2}]
    assert "same number" in refused(
        held, "renumber_levels", {"department": "legal", "mapping": same}
    )


def test_remove_department_lists_every_use(held: SimpleNamespace) -> None:
    uses = tools._department_uses(held.doc, "legal")
    said = refused(held, "remove_department", {"key": "legal"})
    assert len(uses) > 5 and all(u in said for u in uses)
    for kind in (
        "stage 'legal'",
        "task legal_dd_checklist (performer)",
        "page 'legal' (department)",
        "menu item 'legal'",
    ):
        assert kind in said


def test_remove_form_refused_while_a_task_uses_it(held: SimpleNamespace) -> None:
    assert "task bd_upload_loi" in refused(held, "remove_form", {"form": "bd_upload_loi"})
    assert "start of flow store_launch" in refused(held, "remove_form", {"form": "start"})


def test_remove_page_refused_while_nav_uses_it(held: SimpleNamespace) -> None:
    assert "menu item 'Legal'" in refused(held, "remove_page", {"page": "legal"})


def test_update_document_slot_changes_only_the_given_rule_members(held: SimpleNamespace) -> None:
    before = copy.deepcopy(held.doc["fields"]["loi_file"])
    args = {
        "key": "loi_file",
        "label": None,
        "accept": ["pdf"],
        "max_mb": 10,
        "keep_versions": None,
        "required": True,
    }
    assert call(held, "update_document_slot", sent("update_document_slot", args))["ok"]
    after = held.doc["fields"]["loi_file"]
    assert after == {
        **before,
        "required": True,
        "document": {**before["document"], "accept": ["pdf"], "max_mb": 10},
    }
    said = refused(held, "update_document_slot", {**args, "key": "site_name"})
    assert "not a document slot" in said


def test_add_and_remove_nav_item_keep_the_rest_of_the_menu(held: SimpleNamespace) -> None:
    menu = copy.deepcopy(held.doc["apps"]["nav"])
    args = {
        "page": "bd",
        "label": "Pipeline",
        "icon": "handshake",
        "visible_to": ["bd"],
        "index": None,
    }
    assert call(held, "add_nav_item", sent("add_nav_item", args))["ok"]
    assert held.doc["apps"]["nav"] == [
        *menu,
        {"page": "bd", "label": "Pipeline", "icon": "handshake", "visible_to": ["bd"]},
    ]
    assert call(held, "remove_nav_item", sent("remove_nav_item", {"page": "bd"}))["ok"]
    assert held.doc["apps"]["nav"] == [n for n in menu if n["page"] != "bd"]


def test_add_nav_item_refuses_an_empty_audience_and_defaults_only_null_to_everyone(
    held: SimpleNamespace,
) -> None:
    args = {"page": "bd", "label": "Pipeline", "icon": "handshake", "visible_to": [], "index": None}
    assert "can't be empty" in refused(held, "add_nav_item", args)
    assert call(held, "add_nav_item", sent("add_nav_item", {**args, "visible_to": None}))["ok"]
    assert held.doc["apps"]["nav"][-1]["visible_to"] == ["*"]


def test_a_level_is_found_in_a_stages_a_decisions_and_an_approval_steps_rule(
    held: SimpleNamespace,
) -> None:
    senior = {"initiator_at_least": {"department": "legal", "level": 2}}
    step = {"department": "bd", "level": 2, "when": {"not": senior}}
    task(held.doc, "nso_comms")["approval"] = {"chain": [step]}
    stage(held.doc, "design")["run_if"] = {"any": [BIG, senior]}
    decision = {**DECISION, "branches": [{**DECISION["branches"][0], "when": senior}]}
    _nso(held.doc).append(copy.deepcopy(decision))
    uses = tools._department_uses(held.doc, "legal", 2)
    want = {
        "approval chain of nso_comms",
        "a rule or notice of stage 'design'",
        "a rule or notice of stage 'nso'",
    }
    assert want <= set(uses)
    swap = {"department": "legal", "mapping": [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]}
    assert "the level of whoever started" in refused(held, "renumber_levels", swap)


def test_renumber_levels_moves_every_place_a_level_is_named(held: SimpleNamespace) -> None:
    """The review of #320: an approver's fallback or region, a flow's policies and notices and
    who a field may pick stayed on the old number, which is another level after a swap."""
    bd = {"department": "bd", "level": 2}
    flow = held.doc["flows"][0]
    region = {**bd, "region_from": "region"}
    for tid, approver in (
        ("nso_comms", {"manager_of": "initiator", "up": 1, "fallback": {**bd}}),
        ("nso_readiness", region),
    ):
        task(held.doc, tid)["approval"] = {"chain": [{"approver": approver}]}
    flow["repair_by"] = [{**bd}]
    flow["correct_by"] = [{**bd}]
    flow["reassign"] = {"by": [{**bd}]}
    flow["controls"] = {"hold": {"who": [{**bd}]}}
    flow["escalate_to"] = [{**bd}]
    flow["extend_by"] = {"rungs": [{"who": {**bd}}]}
    flow["notify"] = [{"on": "completed", "to": {**bd}, "channel": "email"}]
    held.doc["fields"]["picked"] = {"type": "user", "label": "P", "pick_from": {"department": "bd"}}
    uses = tools._department_uses(held.doc, "bd", 2)
    assert {
        "approval chain of nso_comms",
        "approval chain of nso_readiness",
        *(
            f"{k} of flow {flow['key']}"
            for k in (
                "repair_by",
                "correct_by",
                "reassign",
                "controls",
                "escalate_to",
                "extend_by",
                "notify",
            )
        ),
    } <= set(uses)
    assert "field picked (who it may pick)" in tools._department_uses(held.doc, "bd", 1)
    before = [x["level"] for x in tools._level_refs(held.doc) if x["department"] == "bd"]
    tools._renumber(held.doc, "bd", {1: 2, 2: 1})
    after = [x["level"] for x in tools._level_refs(held.doc) if x["department"] == "bd"]
    assert sorted(after) == sorted([2, *({1: 2, 2: 1}.get(n, n) for n in before)])  # the pick's
    assert flow["repair_by"] == [{"department": "bd", "level": 1}]
    assert flow["extend_by"]["rungs"][0]["who"]["level"] == 1  # issue 720
    assert region["level"] == 1 and held.doc["fields"]["picked"]["pick_from"]["level"] == 2


def test_renumber_levels_refuses_a_reorder_while_a_threshold_names_the_department(
    held: SimpleNamespace,
) -> None:
    swap = {"department": "legal", "mapping": [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]}
    held.doc["apps"]["nav"][3]["visible_to"] = ["legal:2"]
    held.doc["forms"]["legal_licensing"]["sections"][0]["hidden_below_level"] = {
        "department": "legal",
        "level": 2,
    }
    said = refused(held, "renumber_levels", swap)
    assert "menu item 'legal'" in said and "section" in said and "legal_licensing" in said
    # without the thresholds the same move goes through
    held.doc["apps"]["nav"][3]["visible_to"] = ["legal"]
    del held.doc["forms"]["legal_licensing"]["sections"][0]["hidden_below_level"]
    assert call(held, "renumber_levels", sent("renumber_levels", swap))["ok"]


def test_renumber_levels_refuses_a_reorder_while_a_level_or_above_is_given(
    held: SimpleNamespace,
) -> None:
    """Legal 1 or above is everyone in Legal; swapped, "2 or above" would be one level of them."""
    swap = {"department": "legal", "mapping": [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]}
    doc = held.doc
    performer = task(doc, "nso_comms")["performer"]
    task(doc, "nso_comms")["performer"] = {"department": "legal", "level": 1, "or_above": True}
    assert "task nso_comms" in refused(held, "renumber_levels", swap)
    task(doc, "nso_comms")["performer"] = performer
    doc["flows"][0]["repair_by"] = [{"department": "legal", "level": 1, "or_above": True}]
    assert "who starts it or a policy" in refused(held, "renumber_levels", swap)
    del doc["flows"][0]["repair_by"]
    pick = {"type": "user", "label": "P", "pick_from": {"department": "legal"}}  # or above, unset
    doc["fields"]["picked"] = pick
    assert "field picked" in refused(held, "renumber_levels", swap)
    pick["pick_from"]["or_above"] = False
    assert call(held, "renumber_levels", sent("renumber_levels", swap))["ok"]


def test_renumber_levels_names_the_people_and_open_tasks_that_move_with_it(
    held: SimpleNamespace,
) -> None:
    held.ctx.db.levels = [1, 1, 2, 3]
    held.tasks = {"legal__L2": 2}
    swap = {"department": "legal", "mapping": [{"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 1}]}
    result = call(held, "renumber_levels", sent("renumber_levels", swap))
    assert result["ok"], result
    assert (
        "Moved with their levels when the owner publishes: 3 people at L1, L2" in result["summary"]
    )
    assert "2 open tasks at L2" in result["summary"]
    # #332: the people go with their levels, as org moves the publish applies
    assert held.doc["org"]["moves"] == [
        {"from": {"department": "legal", "level": 1}, "to": {"department": "legal", "level": 2}},
        {"from": {"department": "legal", "level": 2}, "to": {"department": "legal", "level": 1}},
    ]


def test_set_show_and_set_performer_change_one_key(held: SimpleNamespace) -> None:
    before = copy.deepcopy(task(held.doc, "legal_dd_checklist"))
    assert call(held, "set_show", sent("set_show", {"task_id": "legal_dd_checklist", "show": []}))[
        "ok"
    ]
    assert task(held.doc, "legal_dd_checklist") == {k: v for k, v in before.items() if k != "show"}
    initiator = {"initiator": True}
    assert call(
        held,
        "set_performer",
        sent("set_performer", {"task_id": "legal_dd_checklist", "performer": initiator}),
    )["ok"]
    assert task(held.doc, "legal_dd_checklist") == {
        **{k: v for k, v in before.items() if k != "show"},
        "performer": initiator,
    }


def test_update_stage_keeps_task_performers(held: SimpleNamespace) -> None:
    before = [t["performer"] for _, t in tools._tasks(held.doc) if t["id"].startswith("nso_")]
    args = {
        "flow": "store_launch",
        "stage": "nso",
        "name": None,
        "department": "management",
        "sla_days": None,
        "short": None,
        "icon": None,
        "run_if": None,
    }
    result = call(held, "update_stage", sent("update_stage", args))
    assert result["ok"], result
    assert stage(held.doc, "nso")["department"] == "management"
    assert stage(held.doc, "nso")["name"] == "NSO - Opening readiness"
    assert [
        t["performer"] for _, t in tools._tasks(held.doc) if t["id"].startswith("nso_")
    ] == before
    assert "nso_comms" in result["summary"] and "keep their performers" in result["summary"]


def test_a_checklist_field_needs_options_and_remove_field_says_values_stay() -> None:
    assert "checklist" in tools.NewField.model_json_schema()["properties"]["options"]["description"]
    assert "every stored value stay" in tools.TOOLS["remove_field"].description


# --- flows as first-class (#222) -----------------------------------------------------------------


def flow_args(**more: Any) -> Doc:
    return {**ARGS["add_flow"], **more}


def test_add_flow_adds_the_flow_its_first_stage_and_a_start_form(held: SimpleNamespace) -> None:
    result = call(held, "add_flow", flow_args())
    assert result["ok"], result
    assert result["summary"] == (
        "Added flow: Vendor onboarding, with its list page, menu item and case page"
    )
    flow = held.doc["flows"][1]
    assert [s["key"] for s in flow["stages"]] == ["vetting"]
    assert flow["stages"][0]["tasks"][0]["id"] == "vet_vendor"
    assert held.doc["fields"]["title"] == {"type": "text", "label": "Title", "required": True}
    assert held.doc["forms"]["vendor_start"] == {
        "sections": [{"key": "main", "title": "Vendor", "rows": [[{"field": "title"}]]}]
    }


def test_add_flow_reuses_an_existing_form_and_title_field(held: SimpleNamespace) -> None:
    before = held.doc["forms"]["start"]
    assert call(held, "add_flow", flow_args(start_form="start"))["ok"]
    assert held.doc["forms"]["start"] == before
    assert "title" not in held.doc["fields"]
    assert call(held, "add_field", ARGS["add_field"] | {"key": "title", "label": "Mine"})["ok"]
    stage = {
        **ARGS["add_flow"]["first_stage"],
        "tasks": [{**ARGS["add_flow"]["first_stage"]["tasks"][0], "id": "t2"}],
    }
    assert call(
        held, "add_flow", flow_args(key="other", start_form="other_start", first_stage=stage)
    )["ok"]
    assert held.doc["fields"]["title"]["label"] == "Mine"
    assert held.doc["forms"]["other_start"]["sections"][0]["rows"] == [[{"field": "title"}]]


def test_add_flow_refuses_a_taken_key(held: SimpleNamespace) -> None:
    result = call(held, "add_flow", flow_args(key="store_launch"))
    assert result["ok"] is False and result["summary"] == "Flow 'store_launch' already exists"
    assert held.doc == matrix_retail() and held.log == []


def test_update_flow_sets_name_label_and_code(held: SimpleNamespace) -> None:
    result = call(held, "update_flow", ARGS["update_flow"])
    assert result["ok"], result
    assert result["summary"] == (
        "Updated flow: store_launch (a new case code applies to cases started after the next"
        " publish)"
    )
    flow = held.doc["flows"][0]
    assert (flow["name"], flow["case_label"], flow["case_code"]) == (
        "Sites",
        "Plot",
        {"pattern": "PL-{seq:3}"},
    )


def test_set_flow_start_replaces_performers_and_form(held: SimpleNamespace) -> None:
    assert call(held, "add_flow", flow_args())["ok"]
    buyer = {"department": "bd", "level": 2, "or_above": True}
    args = {"flow": "vendor_onboarding", "performers": [buyer, MANAGER], "form": "intake"}
    result = call(held, "set_flow_start", sent("set_flow_start", args))
    assert result["ok"], result
    assert result["summary"] == (
        "vendor_onboarding is started by: bd L2+, management L1 with form intake"
    )
    assert held.doc["flows"][1]["start"] == {"performers": [buyer, MANAGER], "form": "intake"}
    assert held.doc["forms"]["intake"]["sections"][0]["title"] == "Vendor"


def with_vendor_flow(held: SimpleNamespace) -> None:
    """The vendor flow, with a case page, a list page and a menu item for the list."""
    pages = [
        {"key": "vendor", "layout": "case", "department": None, "flow": "vendor_onboarding"},
        {"key": "vendors", "layout": "standard", "department": None, "flow": "vendor_onboarding"},
    ]
    nav = [
        *held.doc["apps"]["nav"],
        {"page": "vendors", "label": "Vendors", "icon": "truck", "visible_to": ["*"]},
    ]
    calls = [("add_flow", flow_args())]
    calls += [("set_page", {**ARGS["set_page"], **p}) for p in pages]
    calls.append(("set_nav", sent("set_nav", {"items": nav})))
    for tool, args in calls:
        assert (r := call(held, tool, args))["ok"], r


def test_remove_flow_with_open_cases_says_the_owner_settles_them_at_publish(
    held: SimpleNamespace,
) -> None:
    with_vendor_flow(held)
    held.open["zm_held__vendor_onboarding"] = 3
    result = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert result["ok"], result
    assert (
        "3 open cases of it still run: before this can be published, the owner closes or moves"
        " them in the Publish dialog"
    ) in result["summary"]
    assert [f["key"] for f in held.doc["flows"]] == ["store_launch"]


def test_remove_flow_removes_its_pages_and_nav_and_reports_unused_forms_and_fields(
    held: SimpleNamespace,
) -> None:
    with_vendor_flow(held)
    result = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert result["ok"], result
    assert result["summary"] == (
        "Removed flow: vendor_onboarding. Left unused (not removed): forms vendor_start;"
        " fields title (not placed on any remaining form or shown by a task)"
    )
    assert [f["key"] for f in held.doc["flows"]] == ["store_launch"]
    assert not [p for p in held.doc["apps"]["pages"] if p.get("flow") == "vendor_onboarding"]
    assert [n["page"] for n in held.doc["apps"]["nav"]] == [
        n["page"] for n in matrix_retail()["apps"]["nav"]
    ]
    assert held.log[-1]["tool"] == "remove_flow"
    assert "vendor_start" in held.doc["forms"] and "title" in held.doc["fields"]


def test_remove_flow_and_field_tolerate_a_schedule_with_null_for_each(
    held: SimpleNamespace,
) -> None:
    with_vendor_flow(held)
    held.doc["flows"][0]["schedule"] = {"every": "P1M", "for_each": None, "copy_fields": None}
    removed = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert removed["ok"], removed
    assert [f["key"] for f in held.doc["flows"]] == ["store_launch"]
    assert tools._flow_uses(held.doc, "store_launch") == []
    assert tools._field_uses(held.doc, "title") == []


def test_overview_lists_each_flow_with_starters_and_case_code(held: SimpleNamespace) -> None:
    flow = tools.overview(held.doc)["flows"][0]
    assert (flow["case_label"], flow["case_code"], flow["starters"]) == (
        "Site",
        "MX-{seq:4}",
        ["bd L1+"],
    )
    assert tools.overview(
        {
            **held.doc,
            "flows": [
                {
                    **held.doc["flows"][0],
                    "start": {
                        "performers": [
                            {"department": "bd", "level": 2, "or_above": False},
                            {"initiator": True},
                        ],
                        "form": "start",
                    },
                }
            ],
        }
    )["flows"][0]["starters"] == ["bd L2", '{"initiator":true}']


def test_update_flow_names_the_business_code_and_a_rename_keeps_it(held: SimpleNamespace) -> None:
    """Issue 482."""
    args = ARGS["update_flow"]
    refused = call(held, "update_flow", sent("update_flow", args | {"business_code": "site_name"}))
    assert not refused["ok"] and "two cases could share a code" in json.dumps(refused)
    held.doc["flows"][0]["unique"] = [{"key": "site", "fields": ["site_name"]}]
    for given in ({"business_code": "site_name"}, {}):  # left out: kept
        assert call(held, "update_flow", sent("update_flow", args | given))["ok"]
        assert held.doc["flows"][0]["case_code"]["field"] == "site_name"
    assert tools.overview(held.doc)["flows"][0]["business_code"] == "site_name"
    assert call(held, "update_flow", sent("update_flow", args | {"business_code": ""}))["ok"]
    assert "field" not in held.doc["flows"][0]["case_code"]


def test_overview_shows_a_flows_plural_and_icon_so_a_rename_keeps_them(
    held: SimpleNamespace,
) -> None:
    """update_flow sets all of them (PR 438 review): get_overview's values, sent back, keep them."""
    held.doc["flows"][0] |= {"case_label_plural": "Branches", "icon": "store"}
    flow = tools.overview(held.doc)["flows"][0]
    assert (flow["case_label_plural"], flow["icon"]) == ("Branches", "store")
    renamed = {k: flow[k] for k in ("case_label", "case_label_plural", "icon", "case_code")}
    args = {"flow": flow["key"], "name": "Store openings", **renamed}
    assert call(held, "update_flow", sent("update_flow", args))["ok"]
    after = held.doc["flows"][0]
    assert (after["name"], after["case_label_plural"], after["icon"]) == (
        "Store openings",
        "Branches",
        "store",
    )
    # unset, it shows what the app shows: the label + "s" and the generic icon
    plain = {
        k: v for k, v in held.doc["flows"][0].items() if k not in ("case_label_plural", "icon")
    }
    shown = tools.overview({**held.doc, "flows": [plain]})["flows"][0]
    assert (shown["case_label_plural"], shown["icon"]) == ("Sites", "folder")


def test_a_new_flow_compiles_with_its_starters_as_candidate_starter_groups(
    held: SimpleNamespace,
) -> None:
    buyers = {"key": "procurement", "name": "Procurement", "levels": ["Buyer", "Head"]}
    assert call(held, "add_department", sent("add_department", buyers))["ok"]
    buyer = {"department": "procurement", "level": 1, "or_above": False}
    assert call(held, "add_flow", flow_args(start_performers=[buyer]))["ok"]
    release = compile_release(migrate(held.doc), "held")
    key = release.process_keys["vendor_onboarding"]
    assert key == "zm_held__vendor_onboarding"
    xml = release.bpmn[f"{key}.bpmn"].decode()
    (process,) = re.findall(r"<bpmn:process\b[^>]*>", xml)
    assert re.findall(r'candidateStarterGroups="([^"]*)"', process) == ["procurement__L1"]
    assert "bd__" not in process


def test_remove_flow_removes_kpis_on_its_stages_and_keeps_others(held: SimpleNamespace) -> None:
    assert call(held, "add_flow", flow_args())["ok"]
    shared = {  # a stage key store_launch has too
        **ARGS["add_stage"],
        "flow": "vendor_onboarding",
        "key": "closure",
        "after": ["vetting"],
        "tasks": [{**ARGS["add_stage"]["tasks"][0], "id": "close_vendor"}],
    }
    assert call(held, "add_stage", shared)["ok"]
    kpis = [
        {
            "key": "k_vet",
            "label": "Vetting",
            "type": "duration",
            "from": "vetting",
            "to": "closure",
        },
        {"key": "k_keep", "label": "Closure", "type": "count", "from": "closure", "to": None},
        {"key": "k_to", "label": "To vet", "type": "duration", "from": None, "to": "vetting"},
    ]
    held.doc["kpis"] = [*held.doc.get("kpis", []), *kpis]
    result = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert result["ok"], result
    assert result["summary"].endswith(". Removed KPIs on its stages: k_vet, k_to")
    assert [k["key"] for k in held.doc["kpis"] if k["key"].startswith("k_")] == ["k_keep"]


def test_a_block_placed_on_a_flows_page_shows_that_flow(held: SimpleNamespace) -> None:
    """Issue 750: a list that names no flow shows the release's first one, on any page."""
    with_vendor_flow(held)

    def home() -> Doc:
        return next(p for p in held.doc["apps"]["pages"] if p["key"] == "home")

    place = {**ARGS["place_block"], "page": "home", "region": "main", "block": "case_table"}

    def placed(**props: Any) -> Any:
        assert (r := call(held, "place_block", {**place, "props": props, "index": 0}))["ok"], r
        return home()["regions"]["main"][0]["props"]

    assert placed(columns=["code"]) == {"columns": ["code"]}  # a page about no flow
    home()["flow"] = "vendor_onboarding"
    assert placed(columns=["code"]) == {"columns": ["code"], "flow": "vendor_onboarding"}
    assert placed(flow="store_launch") == {"flow": "store_launch"}  # as asked

    def updated(**props: Any) -> Any:
        at = {"page": "home", "region": "main", "index": 0, "draft_sha256": READ}
        assert (r := call(held, "update_block", {**at, "props": props}))["ok"], r
        return home()["regions"]["main"][0]["props"]

    # an update replaces every prop: left out, the flow is the page's again
    assert updated(columns=["title"]) == {"columns": ["title"], "flow": "vendor_onboarding"}
    assert updated(flow="store_launch") == {"flow": "store_launch"}


def test_remove_flow_is_refused_naming_a_block_on_another_page_that_points_at_the_flow(
    held: SimpleNamespace,
) -> None:
    with_vendor_flow(held)
    block = {**ARGS["place_block"], "page": "home", "region": "main", "block": "case_table"}
    block = {**block, "props": {"flow": "vendor_onboarding"}, "index": None}
    assert (r := call(held, "place_block", block))["ok"], r
    before, logged = copy.deepcopy(held.doc), len(held.log)
    result = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert result["ok"] is False
    messages = [e["message"] for e in result["errors"]]
    assert any("page 'home'" in m and "block 'case_table'" in m for m in messages), messages
    assert held.doc == before and len(held.log) == logged


def test_remove_stage_is_refused_while_a_kpi_or_a_block_names_it(held: SimpleNamespace) -> None:
    PREP["remove_stage"](held.doc)
    gone = {"flow": "store_launch", "stage": "scratch"}
    held.doc["kpis"] = [
        {"key": "k_scratch", "label": "S", "type": "count", "from": "scratch", "to": None}
    ]
    assert "KPI 'k_scratch' measures it" in refused(held, "remove_stage", gone)
    held.doc["kpis"] = []
    held.doc["apps"]["pages"][0]["regions"].setdefault("main", []).append(
        {"block": "kpi_strip", "props": {"tiles": [{"label": "S", "stage": "scratch"}]}}
    )
    said = refused(held, "remove_stage", gone)
    assert f"kpi_strip block on page '{held.doc['apps']['pages'][0]['key']}' names it" in said
    held.doc["apps"]["pages"][0]["regions"]["main"].pop()
    # S3-40: a welcome_hero tile and a trend_chart's measure name a stage too
    for block, props in (
        ("welcome_hero", {"tiles": [{"label": "S", "stage": "scratch"}]}),
        ("trend_chart", {"measure": {"stage_done": "scratch"}}),
        ("case_table", {"tabs": [{"kind": "in_stage", "stage": "scratch"}]}),
    ):
        held.doc["apps"]["pages"][0]["regions"]["main"].append({"block": block, "props": props})
        said = refused(held, "remove_stage", gone)
        assert f"{block} block on page '{held.doc['apps']['pages'][0]['key']}' names it" in said
        held.doc["apps"]["pages"][0]["regions"]["main"].pop()
    assert call(held, "remove_stage", sent("remove_stage", gone))["ok"]


def test_remove_field_is_refused_listing_the_pages_that_show_it(held: SimpleNamespace) -> None:
    """Issue 469: by each block's manifest, not a list of blocks kept here."""
    before = copy.deepcopy(held.doc)
    assert refused(held, "remove_field", {"key": "city"}) == (
        "Field 'city' is used by: case_table block on page 'sites', case_header block on page"
        " 'site'"
    )
    assert held.doc == before
    main = held.doc["apps"]["pages"][0]["regions"]["main"]
    main.append({"block": "trend_chart", "props": {"measure": {}, "planned_field": "address"}})
    assert refused(held, "remove_field", {"key": "address"}) == (
        "Field 'address' is used by: trend_chart block on page 'home'"
    )


def test_a_built_in_column_is_no_use_of_a_field_of_that_name(held: SimpleNamespace) -> None:
    table = {"block": "case_table", "props": {"columns": ["title"], "subtitle_fields": ["code"]}}
    held.doc["apps"]["pages"] = [{"key": "p", "layout": "standard", "regions": {"main": [table]}}]
    assert tools._field_uses(held.doc, "title") == []  # the shell draws the case's title
    assert tools._field_uses(held.doc, "code") == ["case_table block on page 'p'"]
    # issue 558: but for the newest one, where the shell draws the field
    table["props"]["columns"].append("case_priority")
    assert tools._field_uses(held.doc, "case_priority") == ["case_table block on page 'p'"]


def test_a_renamed_field_says_where_its_label_shows(held: SimpleNamespace) -> None:
    def said(label: str) -> str:
        field = tools.FieldChanges.model_construct(key="city", label=label)
        return tools.explain_field(held.doc, field)

    named = "case_table block on page 'sites', case_header block on page 'site'"
    assert said("Town") == f"its new label shows in: {named}, case_fields block on page 'site'"
    assert said(held.doc["fields"]["city"]["label"]) == ""
    unknown = tools.FieldChanges.model_construct(key="nope", label="x")
    assert tools.explain_field(held.doc, unknown) == ""  # the edit says there is no such field


def test_a_block_that_draws_a_fields_section_shows_its_label_but_names_no_field(
    held: SimpleNamespace,
) -> None:
    """`case_fields` draws whole sections: a new label shows there, yet removing the field is
    fine, or no start-form field could ever be removed."""
    start = held.doc["forms"][held.doc["flows"][0]["start"]["form"]]
    sections = [s["key"] for s in start["sections"]]
    home = next(s["key"] for s in start["sections"] for r in s["rows"] for c in r
                if c["field"] == "address")  # fmt: skip
    block: dict[str, Any] = {"block": "case_fields"}
    page = {"key": "p", "layout": "case", "regions": {"overview": [block]}}
    held.doc["apps"]["pages"] = [page | {"flow": held.doc["flows"][0]["key"]}]

    def said() -> str:
        field = tools.FieldChanges.model_construct(key="address", label="Where")
        return tools.explain_field(held.doc, field)

    shows = "its new label shows in: case_fields block on page 'p'"
    assert said() == shows
    block["props"] = {"sections": [home]}
    assert said() == shows
    block["props"] = {"sections": [k for k in [*sections, "_other"] if k != home]}
    assert said() == ""
    del block["props"]
    assert tools._field_uses(held.doc, "address") == []
    # issue 476: a field a step fills shows there too, unless the block keeps to other sections
    rent = tools.FieldChanges.model_construct(key="monthly_rent", label="Rent a month")
    assert tools.explain_field(held.doc, rent) == shows
    block["props"] = {"sections": ["_steps"]}
    assert (tools.explain_field(held.doc, rent), said()) == (shows, "")
    block["props"] = {"sections": [home]}
    assert tools.explain_field(held.doc, rent) == ""


def test_a_block_with_a_wrong_name_is_refused_with_the_nearest(held: SimpleNamespace) -> None:
    block = {**ARGS["place_block"], "page": "home", "region": "main", "block": "case_table"}
    result = call(held, "place_block", {**block, "props": {"columns": ["code", "citty"]}})
    assert result["ok"] is False
    assert [e["message"] for e in result["errors"]] == [
        "page 'home', region 'main': block 'case_table': 'citty' is not a field"
        " of flow 'store_launch'; did you mean 'city'?"
    ]


def test_taking_a_field_off_the_start_form_names_the_blocks_showing_it(
    held: SimpleNamespace,
) -> None:
    form = held.doc["flows"][0]["start"]["form"]
    sections = copy.deepcopy(held.doc["forms"][form]["sections"])
    for section in sections:
        rows = [[c for c in row if c["field"] != "city"] for row in section["rows"]]
        section["rows"] = [row for row in rows if row]
    with pytest.raises(UnprocessableContent) as e:
        drafts.patched(
            held.doc, [{"op": "replace", "path": f"/forms/{form}/sections", "value": sections}]
        )
    on_pages = [x.message for x in e.value.errors if x.path.startswith("apps.")]
    assert len(on_pages) == 3  # a column, the cards' subtitle and the case header
    assert all("'city' is not a field of flow" in m for m in on_pages)
    assert "page 'site', region 'header': block 'case_header'" in on_pages[-1]


def test_a_document_slot_does_not_reuse_a_documents_section_with_a_level_threshold(
    held: SimpleNamespace,
) -> None:
    form = held.doc["forms"]["bd_upload_loi"]
    form["sections"].append(
        {
            "key": "documents",
            "title": "Documents",
            "hidden_below_level": {"department": "bd", "level": 2},
            "rows": [[{"field": "site_name"}]],
        }
    )
    args = {"task_id": "bd_upload_loi", "key": "lease_copy", "label": "Lease copy", **SLOT}
    assert call(held, "add_document_slot", sent("add_document_slot", args))["ok"]
    sections = held.doc["forms"]["bd_upload_loi"]["sections"]
    assert sections[-1]["key"] == "documents_2" and "hidden_below_level" not in sections[-1]


# --- #224: atomic batches, full reads, change log and undo ----------------------------------------


AT = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)


def undoable(state: SimpleNamespace) -> None:
    """`drafts.undo` runs as it is on the log kept in `state`: the vault's queries are answered
    from it, newest first."""

    @asynccontextmanager
    async def begin() -> AsyncIterator[SimpleNamespace]:
        undone = {c.get("undoes") for c in state.log}
        rows = [
            {"at": AT, "conversation_id": None, "undoes": None, **c, "id": i, "after_sha256": left}
            | {"current": left == sha(state.doc)}
            | {"closed": c.get("undoes") is not None or i in undone}
            | {"open": c.get("undoes") is None and i not in undone}
            for i, (c, left) in enumerate(zip(state.log, state.left, strict=True), 1)
        ][::-1]

        async def execute(sql: Any, params: Any = None) -> SimpleNamespace:
            p = params or {}
            if "d" in p:  # who holds a level of the department
                return [(n,) for n in state.ctx.db.people.get(p["d"], [])]  # type: ignore[return-value]
            if "w" in p:
                return SimpleNamespace(scalar_one=lambda: sha(json.loads(p["w"])) == p["sha"])
            if "id > :id" in str(sql):
                later = [r for r in rows if r["id"] > p["id"]]
                return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: later))
            if "id" in p:
                found = [r for r in rows if r["id"] == p["id"]]
            else:
                found = [r for r in rows if not r["closed"]]
                found = [r for r in found if p.get("c") in (None, r["conversation_id"])]
            row = found[0] if found else None
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: row))

        yield SimpleNamespace(execute=execute)

    state.ctx.db.begin = begin


def add_fields(n: int, start: int = 0) -> list[Doc]:
    return [
        {"tool": "add_field", "args": {**ADD_FIELD, "key": f"extra_{i}"}}
        for i in range(start, start + n)
    ]


def batch(ops: list[Doc], label: str = "Added fields") -> Doc:
    return sent("apply_batch", {"label": label, "ops": ops})


def test_a_batch_keeps_each_ops_explanation(held: SimpleNamespace) -> None:
    args = {
        "flow": "store_launch",
        "stage": "nso",
        "name": None,
        "department": "management",
        "sla_days": None,
        "short": None,
        "icon": None,
        "run_if": None,
    }
    result = call(held, "apply_batch", batch([{"tool": "update_stage", "args": args}], "Moved NSO"))
    assert result["ok"], result
    assert stage(held.doc, "nso")["department"] == "management"
    assert "op 0 (update_stage): Tasks keep their performers" in result["summary"]
    assert "nso_comms" in result["summary"]


def test_a_batch_logs_what_it_removes_not_only_the_agents_label(held: SimpleNamespace) -> None:
    """The owner reads the history: "Set up org" alone would hide a removed field or level."""
    undoable(held)
    assert call(held, "apply_batch", batch(add_fields(1, 9)))["ok"]
    gone = {"tool": "remove_field", "args": {"key": "extra_9"}}
    result = call(held, "apply_batch", batch([*add_fields(1), gone], "Set up org"))
    assert result["ok"], result
    # what only adds stays under the label
    assert result["summary"] == held.log[1]["summary"] == "Set up org (Hid field: extra_9)"


def test_a_batch_of_36_add_fields_is_one_change_and_one_undo_restores_the_draft(
    held: SimpleNamespace,
) -> None:
    undoable(held)
    before = sha(held.doc)
    result = call(held, "apply_batch", batch(add_fields(36)))
    assert result["ok"] and result["summary"] == "Added fields", result
    assert len(held.log) == 1 and held.log[0]["tool"] == "apply_batch"
    assert all(f"extra_{i}" in held.doc["fields"] for i in range(36))
    undone = call(held, "undo_change", {})
    assert undone["ok"] and undone["summary"] == "Undo: Added fields", undone
    assert sha(held.doc) == before == undone["draft_sha256"]


def test_an_invalid_op_applies_nothing_and_names_its_index(held: SimpleNamespace) -> None:
    ops = add_fields(36)
    ops[17] = {"tool": "add_field", "args": {**ADD_FIELD, "key": "site_name"}}  # taken
    said = refused(held, "apply_batch", {"label": "x", "ops": ops})
    assert said.startswith("op 17 (add_field)")


def test_list_connectors_names_the_connections_without_url_or_secret(held: SimpleNamespace) -> None:
    found = call(held, "list_connectors", {})["data"]["connections"]
    assert found == [{"key": "erp", "used_by": ["Vendor"], "set_up": True, "test": None}]


def test_list_brand_assets_gives_keys_and_alt_text_never_links(held: SimpleNamespace) -> None:
    held.doc["apps"]["brand"] = {
        "logo": "logo-0a1b2c3d4e5f.svg",
        "images": [{"key": "store", "alt": "The store", "focal": {"x": 0.5, "y": 0.2}}],
    }
    found = call(held, "list_brand_assets", {})["data"]
    assert found == {"logo": True, "mark": False, "images": [{"key": "store", "alt": "The store"}]}


def test_a_batch_refuses_reads_and_itself(held: SimpleNamespace) -> None:
    for i, op in enumerate(
        [
            {"tool": "get_task", "args": {"task_id": "bd_upload_loi"}},
            {"tool": "apply_batch", "args": {"label": "x", "ops": add_fields(1)}},
            {"tool": "undo_change", "args": {}},
            {"tool": "nope", "args": {}},
        ]
    ):
        said = refused(held, "apply_batch", {"label": "x", "ops": [*add_fields(2), op]})
        assert said.startswith(f"op 2 ({op['tool']})"), (i, said)


def test_a_batch_names_the_bad_args_path(held: SimpleNamespace) -> None:
    ops = add_fields(3)
    ops.append({"tool": "add_field", "args": {k: v for k, v in ADD_FIELD.items() if k != "label"}})
    ops[3]["args"]["key"] = "extra_3"
    result = call(held, "apply_batch", batch(ops))
    assert result["ok"] is False and result["summary"].startswith("op 3 (add_field)")
    assert [e["path"] for e in result["errors"]] == ["ops[3].args.label"]
    assert "extra_0" not in held.doc["fields"] and not held.log


def test_get_flow_returns_every_task_in_full_and_cuts_with_truncated(
    held: SimpleNamespace,
) -> None:
    result = call(held, "get_flow", {"flow": "store_launch"})
    assert result["data"] == held.doc["flows"][0]
    assert result["draft_sha256"] == sha(held.doc)
    assert call(held, "get_flow", {"flow": "nope"})["ok"] is False
    tools.MAX_DATA, was = 100, tools.MAX_DATA
    try:
        cut = call(held, "get_flow", {"flow": "store_launch"})
    finally:
        tools.MAX_DATA = was
    assert cut["truncated"] is True and "draft_sha256" not in cut


def test_list_changes_newest_first_with_limit(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        drafts.ChangeOut(
            id=i,
            at="2026-01-01T00:00:00Z",
            author_owner_id=OWNER,
            conversation_id=None,
            change_request_id=None,
            tool="add_field",
            patch=[],
            summary=f"c{i}",
            undoes=None,
            after_sha256="x",
        )
        for i in (3, 2, 1)
    ]

    async def changes(_conn: Any, limit: int) -> list[Any]:
        return rows[:limit]

    monkeypatch.setattr(drafts, "changes", changes)
    result = call(held, "list_changes", {"limit": 2})
    assert [c["id"] for c in result["data"]] == [3, 2]
    assert set(result["data"][0]) == {
        "id",
        "at",
        "tool",
        "summary",
        "author_owner_id",
        "conversation_id",
    } | {"undoes"}
    assert result["data"][0]["author_owner_id"] == str(OWNER)
    assert call(held, "list_changes", {"limit": 0})["ok"] is False


def test_undo_change_refuses_someone_elses_last_change(held: SimpleNamespace) -> None:
    undoable(held)
    assert call(held, "undo_change", {})["summary"] == "Nothing to undo"
    held.log.append(
        {
            "tool": "set_theme",
            "author_owner_id": uuid.uuid4(),
            "summary": "x",
            "patch": [],
            "inverse": [],
        }
    )
    held.left.append(sha(held.doc))
    before = copy.deepcopy(held.doc)
    result = call(held, "undo_change", {})
    assert result["ok"] is False and "someone else" in result["summary"]
    assert held.doc == before and len(held.log) == 1


def from_(state: SimpleNamespace, tool: str, args: Doc, where: Any = "mcp") -> Doc:
    """One call of a session: a console conversation's (its id), or an outside assistant's."""
    by = {"via": where} if isinstance(where, str) else {"conversation_id": where}
    return asyncio.run(tools.call(state.ctx, OWNER, tool, {**args}, **by))


def added(state: SimpleNamespace, key: str, where: Any = "mcp") -> int:
    found = from_(state, "get_overview", {})["draft_sha256"]
    args = {**ADD_FIELD, "key": key, "label": key, "draft_sha256": found}
    result = from_(state, "add_field", args, where)
    assert result["ok"], result
    return result["change_id"]


def test_of_two_sessions_each_undoes_only_its_own_change(held: SimpleNamespace) -> None:
    """Issue 534. Two console conversations, then two outside assistants, of one owner."""
    undoable(held)
    a, b = uuid.uuid4(), uuid.uuid4()
    added(held, "from_a", a)
    second = added(held, "from_b", b)
    undone = from_(held, "undo_change", {}, a)
    assert undone["ok"] and undone["summary"] == "Undo: Added: from_a", undone
    assert "from_a" not in held.doc["fields"] and "from_b" in held.doc["fields"]
    assert undone["draft_sha256"] == sha(held.doc)
    again = from_(held, "undo_change", {}, a)
    assert again["ok"] is False and "this conversation has changed nothing" in again["summary"]
    # an undo of the undo's side of the log still finds the other's change whole
    assert from_(held, "undo_change", {}, b)["ok"] and held.log[-1]["undoes"] == second
    assert held.doc == matrix_retail()

    first = added(held, "one")
    added(held, "two")
    undone = from_(held, "undo_change", {"change_id": first})
    assert undone["ok"] and undone["summary"] == "Undo: Added: one"
    assert "one" not in held.doc["fields"] and "two" in held.doc["fields"]
    twice = from_(held, "undo_change", {"change_id": first})
    assert twice["summary"] == f"Change {first} is undone already"
    itself = from_(held, "undo_change", {"change_id": undone["change_id"]})
    assert itself["summary"].endswith("is an undo itself")


def test_an_undo_that_a_later_change_stands_in_the_way_of_names_it(held: SimpleNamespace) -> None:
    """Issue 534: the same part, or something built on it; never the other's work undone."""
    undoable(held)
    a, b = uuid.uuid4(), uuid.uuid4()
    first = added(held, "shared", a)
    added(held, "apart", b)
    label = {**ADD_FIELD, "key": "shared", "label": "Theirs"}
    del label["type"]
    label["draft_sha256"] = sha(held.doc)
    changed = from_(held, "update_field", {k: v for k, v in label.items()}, b)
    assert changed["ok"], changed
    added(held, "later", b)
    before = copy.deepcopy(held.doc)
    said = from_(held, "undo_change", {}, a)
    assert said["ok"] is False and held.doc == before
    assert f"change {changed['change_id']} 'Updated field: shared'" in said["summary"], said
    assert "you, in a console conversation, 21 Dec 09:30 UTC" in said["summary"]
    assert "/fields/shared" in said["summary"]
    # that one first, by its own session, then ours
    assert from_(held, "undo_change", {"change_id": changed["change_id"]}, b)["ok"]
    # a form that shows the field: another part of the draft, but it needs the field
    form = next(iter(held.doc["forms"]))
    patch = [{"op": "add", "path": f"/forms/{form}/sections/0/rows/-",
              "value": [{"field": "shared"}]}]  # fmt: skip
    asyncio.run(drafts.apply_change(held.ctx, uuid.uuid4(), "x", patch, "Placed it"))
    said = from_(held, "undo_change", {"change_id": first})
    assert said["ok"] is False and "'Placed it' (another owner" in said["summary"], said
    assert "the draft needs it now" in said["summary"]


def test_an_undo_never_takes_back_a_later_choice_that_reads_the_same(
    held: SimpleNamespace,
) -> None:
    """Greptile on #653: X to Y, then someone's Y to Z and back to Y: Y is their choice now."""
    undoable(held)

    def named(label: str, who: uuid.UUID) -> int:
        patch = [{"op": "replace", "path": "/fields/site_name/label", "value": label}]
        change = asyncio.run(drafts.apply_change(held.ctx, who, "x", patch, f"Named {label}"))
        assert change is not None
        return change.id

    first = named("Y", OWNER)
    named("Z", uuid.uuid4())
    back = named("Y", uuid.uuid4())
    assert held.doc["fields"]["site_name"]["label"] == "Y"
    said = from_(held, "undo_change", {"change_id": first})
    assert said["ok"] is False and "'Named Z' (another owner" in said["summary"], said
    added(held, "apart")  # and once something else has changed too
    said = from_(held, "undo_change", {"change_id": first})
    assert said["ok"] is False and "changed the same part" in said["summary"], said
    # both undone, in the console: ours is the last word again
    for change in (back, back - 1):
        asyncio.run(drafts.undo(held.ctx, uuid.uuid4(), change_id=change))
    assert from_(held, "undo_change", {"change_id": first})["ok"]
    assert held.doc["fields"]["site_name"] == matrix_retail()["fields"]["site_name"]
    assert "apart" in held.doc["fields"]


def test_an_undo_that_is_a_whole_draft_keeps_later_edits(held: SimpleNamespace) -> None:
    """Greptile on #653: `inverse` may be the whole earlier draft."""
    undoable(held)
    first = added(held, "one")
    held.log[-1]["inverse"] = [{"op": "replace", "path": "", "value": matrix_retail()}]
    added(held, "two")
    assert from_(held, "undo_change", {"change_id": first})["ok"]
    assert "one" not in held.doc["fields"] and "two" in held.doc["fields"]


def test_an_outside_undo_must_name_its_change(held: SimpleNamespace) -> None:
    """Issue 534: two assistants on one account can't be told apart, so neither gets "the last"."""
    undoable(held)
    mine = added(held, "from_d")
    theirs = added(held, "from_e")
    said = from_(held, "undo_change", {})
    assert said["ok"] is False and "Give the change_id" in said["summary"], said
    assert f"change {theirs} 'Added: from_e'" in said["summary"]
    assert {"from_d", "from_e"} <= held.doc["fields"].keys()
    assert from_(held, "undo_change", {"change_id": mine})["ok"]
    assert "from_d" not in held.doc["fields"] and "from_e" in held.doc["fields"]


def edit(state: SimpleNamespace, summary: str, change: Callable[[Doc], None]) -> int:
    """`change` as one logged edit of another owner."""
    after = copy.deepcopy(state.doc)
    change(after)
    patch = drafts.inverse(after, state.doc)
    done = asyncio.run(drafts.apply_change(state.ctx, uuid.uuid4(), "x", patch, summary))
    assert done is not None
    return done.id


def test_two_sessions_on_one_flow_can_both_undo(held: SimpleNamespace) -> None:
    """Issue 534: a step is the same step wherever later edits left it in its stage."""
    undoable(held)
    was = matrix_retail()["flows"][0]["stages"]

    def extra(d: Doc) -> None:
        intro = {"id": "intro", "name": "Intro", "performer": {"department": "bd", "level": 1}}
        d["flows"][0]["stages"][0]["tasks"].insert(0, intro)

    def renamed(d: Doc) -> None:
        d["flows"][0]["stages"][0]["tasks"][-1]["name"] = "Renamed"

    def last(d: Doc) -> None:
        new = copy.deepcopy(d["flows"][0]["stages"][0])
        new = {"key": "extra", "name": "Extra", "department": "bd", "tasks": [new["tasks"][0]]}
        new["tasks"][0]["id"] = "extra_step"
        d["flows"][0]["stages"].append(new)

    def stages() -> list[Doc]:
        return held.doc["flows"][0]["stages"]

    mine = edit(held, "Renamed a step", renamed)
    edit(held, "Added a stage", last)
    theirs = edit(held, "Added a step before it", extra)
    undone = from_(held, "undo_change", {"change_id": mine})
    assert undone["ok"] is False and "someone else" in undone["summary"]
    asyncio.run(drafts.undo(held.ctx, OWNER, change_id=mine))
    assert stages()[0]["tasks"][1:] == was[0]["tasks"] and stages()[-1]["key"] == "extra"
    again = edit(held, "Renamed a step again", renamed)
    asyncio.run(drafts.undo(held.ctx, OWNER, change_id=theirs))
    assert (
        stages()[0]["tasks"][-1]["name"] == "Renamed" and stages()[0]["tasks"][0]["id"] != "intro"
    )
    asyncio.run(drafts.undo(held.ctx, OWNER, change_id=again))
    assert stages()[:-1] == was


def test_an_undo_never_deletes_a_step_someone_moved_since(held: SimpleNamespace) -> None:
    """Greptile on #653: where it stands is a later choice about the step."""
    undoable(held)

    def tasks_of(d: Doc) -> list[Doc]:
        return d["flows"][0]["stages"][0]["tasks"]

    new = {"id": "intro", "name": "Intro", "performer": {"department": "bd", "level": 1}}
    mine = edit(held, "Added a step", lambda d: tasks_of(d).append(dict(new)))
    edit(held, "Moved it", lambda d: tasks_of(d).insert(0, tasks_of(d).pop()))
    with pytest.raises(drafts.Conflict, match="'Moved it'"):
        asyncio.run(drafts.undo(held.ctx, OWNER, change_id=mine))
    assert tasks_of(held.doc)[0]["id"] == "intro"


def test_an_undo_in_the_way_is_never_named_as_one_to_undo(held: SimpleNamespace) -> None:
    undoable(held)
    mine = added(held, "shared")

    def shown(d: Doc) -> None:
        form = d["forms"][next(iter(d["forms"]))]
        form["sections"][0]["rows"].append([{"field": "shared"}])

    placed = edit(held, "Placed it", shown)
    taken = edit(held, "Took it off", lambda d: d["forms"].update(matrix_retail()["forms"]))
    asyncio.run(drafts.undo(held.ctx, OWNER, change_id=taken))
    said = from_(held, "undo_change", {"change_id": mine})
    assert said["ok"] is False and "'Undo: Took it off'" in said["summary"], said
    assert "Undo that one first" not in said["summary"]
    assert placed


def test_a_refused_undo_far_back_validates_few_drafts(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A validation takes long, and one per later change stopped everything else."""
    undoable(held)
    mine = added(held, "shared")
    added(held, "a_first")
    form = next(iter(held.doc["forms"]))

    def shown(d: Doc) -> None:
        d["forms"][form]["sections"][0]["rows"].append([{"field": "shared"}])

    placed = edit(held, "Placed it", shown)
    for i in range(30):  # as logged, without validating each
        held.doc = copy.deepcopy(held.doc)
        held.doc["fields"][f"f_{i}"] = {"type": "text", "label": f"F {i}"}
        held.log.append(
            {"author_owner_id": OWNER, "tool": "x", "summary": f"F {i}", "patch": []}
            | {"inverse": [{"op": "remove", "path": f"/fields/f_{i}"}]}
        )
        held.left.append(sha(held.doc))
    tried, real = [], drafts.patched
    monkeypatch.setattr(drafts, "patched", lambda *a: tried.append(1) or real(*a))
    said = from_(held, "undo_change", {"change_id": mine})
    assert said["ok"] is False and f"change {placed} 'Placed it'" in said["summary"], said
    assert len(tried) <= 7


def test_an_undo_never_takes_a_department_people_are_in(held: SimpleNamespace) -> None:
    undoable(held)
    audit = {"key": "audit", "name": "Audit", "levels": [{"n": 1, "name": "Auditor"}]}
    mine = edit(held, "Added audit", lambda d: d["org"]["departments"].append(audit))
    held.ctx.db.people = {"audit": [1, 1]}
    for _ in range(2):  # as the newest change, and past a later one
        with pytest.raises(drafts.Conflict, match=r"'audit' still has 2 people .*\(2 at L1\)"):
            asyncio.run(drafts.undo(held.ctx, OWNER, change_id=mine))
        added(held, f"later_{len(held.log)}")
    held.ctx.db.people = {}
    asyncio.run(drafts.undo(held.ctx, OWNER, change_id=mine))
    assert "audit" not in [d["key"] for d in held.doc["org"]["departments"]]


def test_an_undo_past_a_publish_that_moved_people_says_so(held: SimpleNamespace) -> None:
    undoable(held)
    held.doc["org"]["moves"] = []
    mine = added(held, "one")
    move = {"from": {"department": "bd", "level": 1}, "to": {"department": "legal", "level": 1}}
    edit(held, "Moved people", lambda d: d["org"].update(moves=[move]))
    held.doc = {**held.doc, "org": {**held.doc["org"], "moves": []}}
    held.log.append(
        {"author_owner_id": OWNER, "tool": "publish", "patch": [], "inverse": []}
        | {"summary": "Published v2: its org moves are done"}
    )
    held.left.append(sha(held.doc))
    said = from_(held, "undo_change", {"change_id": mine})
    assert said["ok"] is False and "'Published v2: its org moves are done'" in said["summary"], said
    assert "outside the change log" not in said["summary"]


def test_an_undo_after_a_change_outside_the_log_is_refused(held: SimpleNamespace) -> None:
    undoable(held)
    first = added(held, "one")
    held.doc = {**held.doc, "apps": {**held.doc["apps"], "accent": "copper"}}  # SQL, a reseed
    assert "outside the change log" in from_(held, "undo_change", {"change_id": first})["summary"]
    added(held, "two")  # the log's newest is the draft again, but it doesn't lead back to `one`
    assert "outside the change log" in from_(held, "undo_change", {"change_id": first})["summary"]
    assert from_(held, "undo_change", {"change_id": 99})["summary"].startswith("No change 99")


def test_overview_has_task_flags_and_form_section_audiences(held: SimpleNamespace) -> None:
    task(held.doc, "bd_send_legal")["skip_if"] = {"initiator_in": "legal"}
    task(held.doc, "bd_send_legal")["route"] = [
        {"when": "true", "to": "bd_upload_loi", "label": "x"}
    ]
    task(held.doc, "bd_send_legal")["approval"] = {
        "chain": [MANAGER, MANAGER],
        "send_back_to": "bd_upload_loi",
    }
    sections = held.doc["forms"]["legal_licensing"]["sections"]
    sections[0]["visible_to"] = ["legal"]
    sections[0]["hidden_below_level"] = {"department": "legal", "level": 2}
    out = tools.overview(held.doc)
    flat = {t["id"]: t for s in out["flows"][0]["stages"] for t in s["tasks"] if "id" in t}
    assert flat["bd_send_legal"]["flags"] == "appr:2,out:4,skip,route"
    assert "flags" not in flat["bd_upload_loi"]
    assert out["forms"]["legal_licensing"][0] == {
        "key": sections[0]["key"],
        "visible_to": ["legal"],
        "hidden_below_level": {"department": "legal", "level": 2},
    }
    assert out["forms"]["legal_licensing"][1:] == [{"key": s["key"]} for s in sections[1:]]


def test_apply_batch_and_undo_change_are_listed_not_strict() -> None:
    by_name = {d["name"]: d for d in tools.definitions()}
    for n in ("apply_batch", "undo_change", "get_flow", "list_changes"):
        assert by_name[n]["strict"] is False


def test_set_flow_policy_sets_and_clears_keys(held: SimpleNamespace) -> None:
    """Only the keys given change; a key given as null is removed, and clearing what isn't
    there changes nothing."""
    flow = lambda: held.doc["flows"][0]  # noqa: E731
    cfo = {"role": "cfo"}
    held.doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    lead = {"department": "bd", "level": 2, "or_above": True}
    first = call(
        held,
        "set_flow_policy",
        sent(
            "set_flow_policy",
            {
                "flow": "store_launch",
                "reassign": {"by": [lead, cfo], "reason_required": True},
                "repair_by": [lead],
                "correct_by": [cfo],
            },
        ),
    )
    assert first["ok"], first
    assert first["summary"] == "Set flow store_launch's policy: correct_by, reassign, repair_by"
    assert flow()["reassign"]["by"] == [lead, cfo] and flow()["repair_by"] == [lead]
    assert flow()["correct_by"] == [cfo]
    assert "holder" not in flow()["reassign"]
    # issue 712: and whoever holds a step
    policy = {"by": [lead], "reason_required": True, "holder": True}
    given = sent("set_flow_policy", {"flow": "store_launch", "reassign": policy})
    assert call(held, "set_flow_policy", given)["ok"]
    assert flow()["reassign"] == policy
    # issue 476: only the fields of a form, and a name no form of the flow has is refused
    scoped = {**lead, "only": {"forms": ["legal_licensing"]}}
    only = call(
        held,
        "set_flow_policy",
        sent("set_flow_policy", {"flow": "store_launch", "correct_by": [scoped]}),
    )
    assert only["ok"], only
    assert flow()["correct_by"] == [scoped]
    wrong = {"role": "cfo", "only": {"fields": ["no_such"]}}
    refused = call(
        held,
        "set_flow_policy",
        sent("set_flow_policy", {"flow": "store_launch", "correct_by": [wrong]}),
    )
    assert refused["ok"] is False and "no_such" in str(refused), refused
    # a key not given stays; a key given as null goes
    second = call(
        held, "set_flow_policy", sent("set_flow_policy", {"flow": "store_launch", "reassign": None})
    )
    assert second["ok"], second
    assert "reassign" not in flow() and flow()["repair_by"] == [lead]
    again = call(
        held, "set_flow_policy", sent("set_flow_policy", {"flow": "store_launch", "reassign": None})
    )
    assert again["summary"] == "Nothing changed"
    bad = call(
        held, "set_flow_policy", sent("set_flow_policy", {"flow": "nope", "repair_by": None})
    )
    assert bad["ok"] is False


def test_set_flow_policy_sets_who_sees_taken_by(held: SimpleNamespace) -> None:
    """Issue 500: a list, an empty one (nobody) and null (the default) are three things."""
    for given in (["previous_holder"], [], None):
        done = call(
            held,
            "set_flow_policy",
            sent("set_flow_policy", {"flow": "store_launch", "taken_visible_to": given}),
        )
        assert done["ok"], done
        assert held.doc["flows"][0].get("taken_visible_to") == given


def test_set_flow_policy_sets_who_may_take_over_a_step(held: SimpleNamespace) -> None:
    """Issue 501: entries on a condition and exceptions, as given and no more; a rule that isn't
    one is refused, and a department stays in use while an exception names it."""
    flow = lambda: held.doc["flows"][0]  # noqa: E731
    held.doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    big = {"field": "monthly_rent", "op": "gt", "value": 1000000}
    lead = {"department": "bd", "level": 2, "or_above": False}
    sales = {"department": "legal", "level": 2, "or_above": False}

    def policy(when: Any) -> Any:
        given = {
            "by": [lead, {"role": "cfo", "when": when}],
            "reason_required": True,
            "exceptions": [
                {"only": "approvals", "by": [sales]},
                {"step": "bd_upload_loi", "by": "level_above"},
            ],
        }
        return call(
            held,
            "set_flow_policy",
            sent("set_flow_policy", {"flow": "store_launch", "reassign": given}),
        ), given

    result, given = policy(big)
    assert result["ok"], result
    assert flow()["reassign"] == given
    assert "reassign of flow store_launch" in tools._department_uses(held.doc, "legal", 2)
    result, _ = policy({"field": "monthly_rent", "op": "beats", "value": 1})
    assert result["ok"] is False and flow()["reassign"] == given


def test_set_delegable(held: SimpleNamespace) -> None:
    args = {"flow": "store_launch", "task": "bd_upload_loi", "delegable": False}
    done = call(held, "set_delegable", sent("set_delegable", args))
    assert done["summary"] == "Task Upload LOI cannot be delegated"
    assert task(held.doc, "bd_upload_loi")["delegable"] is False
    back = call(held, "set_delegable", sent("set_delegable", {**args, "delegable": True}))
    assert back["summary"] == "Task Upload LOI can be delegated"
    assert "delegable" not in task(held.doc, "bd_upload_loi")  # the default: the member goes
    again = call(held, "set_delegable", sent("set_delegable", {**args, "delegable": True}))
    assert again["summary"] == "Nothing changed"
    elsewhere = call(held, "set_delegable", sent("set_delegable", {**args, "flow": "nope"}))
    assert elsewhere["ok"] is False
    vendor = call(held, "add_flow", flow_args())
    assert vendor["ok"]
    wrong = call(
        held, "set_delegable", sent("set_delegable", {**args, "flow": "vendor_onboarding"})
    )
    assert wrong["ok"] is False and "No task" in wrong["summary"]


def test_set_draft_visibility(held: SimpleNamespace) -> None:
    """Issue 478: the default, only the holder, isn't written."""
    args = {"flow": "store_launch", "task": "bd_upload_loi", "visible_to": "holder_and_supervisors"}
    done = call(held, "set_draft_visibility", sent("set_draft_visibility", args))
    assert done["ok"], done
    assert task(held.doc, "bd_upload_loi")["draft_visible_to"] == "holder_and_supervisors"
    holder = sent("set_draft_visibility", {**args, "visible_to": "holder"})
    assert call(held, "set_draft_visibility", holder)["ok"]
    assert "draft_visible_to" not in task(held.doc, "bd_upload_loi")
    assert call(held, "set_draft_visibility", holder)["summary"] == "Nothing changed"


def test_set_not_done_by(held: SimpleNamespace) -> None:
    args = {"flow": "store_launch", "task": "launch_confirm", "steps": ["bd_upload_loi"]}
    assert call(held, "set_not_done_by", sent("set_not_done_by", args))["ok"]
    itself = call(
        held, "set_not_done_by", sent("set_not_done_by", args | {"steps": [args["task"]]})
    )
    assert not itself["ok"] and "kept apart from itself" in json.dumps(itself)
    none = sent("set_not_done_by", args | {"steps": []})
    assert call(held, "set_not_done_by", none)["ok"]
    assert "not_done_by" not in task(held.doc, "launch_confirm")
    assert call(held, "set_not_done_by", none)["summary"] == "Nothing changed"


def test_set_on_return(held: SimpleNamespace) -> None:
    """Issue 474: the default, the previous answers, isn't written."""
    args = {"flow": "store_launch", "task": "bd_upload_loi", "opens_with": "latest_values"}
    assert call(held, "set_on_return", sent("set_on_return", args))["ok"]
    assert task(held.doc, "bd_upload_loi")["on_return"] == "latest_values"
    default = sent("set_on_return", {**args, "opens_with": "previous_answers"})
    assert call(held, "set_on_return", default)["ok"]
    assert "on_return" not in task(held.doc, "bd_upload_loi")
    assert call(held, "set_on_return", default)["summary"] == "Nothing changed"


def test_set_holds_stage(held: SimpleNamespace) -> None:
    """Issue 507: the defaults aren't written, and an edit of the task keeps the setting."""
    args = {"flow": "store_launch", "task": "nso_comms", "holds_stage": False}
    side = sent("set_holds_stage", {**args, "at_stage_end": "move_to_case"})
    assert call(held, "set_holds_stage", side)["ok"]
    was = task(held.doc, "nso_comms")
    assert (was["holds_stage"], was["at_stage_end"]) == (False, "move_to_case")
    assert "side:move_to_case" in tools.brief(was)["flags"]
    who = {"department": "nso", "level": 1, "or_above": True}
    same = {"name": "Tell people", "performer": who, "form": was["form"], "show": []}
    changed = sent("update_task", {**same, "task_id": "nso_comms"})
    assert call(held, "update_task", changed)["ok"]
    assert task(held.doc, "nso_comms")["holds_stage"] is False
    stays = sent("set_holds_stage", {**args, "at_stage_end": "stay_open"})
    assert call(held, "set_holds_stage", stays)["ok"]
    assert "at_stage_end" not in task(held.doc, "nso_comms")
    holds = sent("set_holds_stage", {**args, "holds_stage": True, "at_stage_end": "close"})
    assert call(held, "set_holds_stage", holds)["ok"]
    assert "holds_stage" not in task(held.doc, "nso_comms")
    assert call(held, "set_holds_stage", holds)["summary"] == "Nothing changed"


def test_set_go_on_without(held: SimpleNamespace) -> None:
    """Issue 775: only the one step of a lane takes it, and nobody named takes it away."""
    who = {"department": "legal", "level": 1, "or_above": True}
    args = {"flow": "store_launch", "who": [who]}
    alone = next(
        lane[0]["id"]
        for s in held.doc["flows"][0]["stages"]
        for b in s.get("tasks", [])
        for lane in b.get("lanes", [])
        if len(lane) == 1
    )
    given = call(held, "set_go_on_without", sent("set_go_on_without", {**args, "task": alone}))
    assert given["ok"], given
    assert task(held.doc, alone)["go_on_without"] == [who]
    assert "may_go_on_without" in tools.brief(task(held.doc, alone))["flags"]
    none = {"flow": "store_launch", "task": alone, "who": []}
    assert call(held, "set_go_on_without", sent("set_go_on_without", none))["ok"]
    assert "go_on_without" not in task(held.doc, alone)


def two_flows_with_kyc(held: SimpleNamespace) -> None:
    """The draft with a `kyc` sub-flow (one stage) used by two flows, `site` and `vendor`."""
    doc = held.doc
    first = copy.deepcopy(doc["flows"][0])
    inner = {**copy.deepcopy(stage(doc, "bd_qualification")), "key": "id_check", "after": []}
    for t in inner["tasks"]:
        t["id"] = f"kyc_{t['id']}"
    inner["tasks"] = inner["tasks"][:1]
    doc["subflows"] = {"kyc": {"name": "KYC", "stages": [inner]}}
    second = copy.deepcopy(first)
    second["key"] = "vendor"
    second["stages"] = [{"use": "kyc", "key": "kyc_step", "after": []}]
    first["stages"].append({"use": "kyc", "key": "kyc_step", "after": ["bd_qualification"]})
    doc["flows"] = [first, second]


def test_remove_subflow_is_refused_while_used_and_names_the_flows(held: SimpleNamespace) -> None:
    two_flows_with_kyc(held)
    held.doc["flows"][0]["key"] = "site"
    result = call(held, "remove_subflow", sent("remove_subflow", {"key": "kyc"}))
    assert result["ok"] is False
    assert result["summary"] == "Sub-flow 'kyc' is used by flows: site, vendor"
    assert "kyc" in held.doc["subflows"]
    missing = call(held, "remove_subflow", sent("remove_subflow", {"key": "nope"}))
    assert missing["ok"] is False and "No sub-flow 'nope'" in missing["summary"]


def test_update_subflow_adds_a_step_for_both_flows(held: SimpleNamespace) -> None:
    two_flows_with_kyc(held)
    stages = [copy.deepcopy(SUB_STAGE)]
    stages.append(
        {
            "key": "aml",
            "name": "AML screen",
            "department": "legal",
            "after": ["id_check"],
            "tasks": [
                {"id": "kyc_aml", "name": "Screen", "performer": MANAGER, "form": None, "show": []}
            ],
        }
    )
    args = {"key": "kyc", "name": "Know your customer", "stages": stages}
    result = call(held, "update_subflow", sent("update_subflow", args))
    assert result["ok"], result
    for flow in held.doc["flows"]:
        keys = [s["key"] for s in tools.flat_stages(held.doc, flow)]
        assert "aml" in keys and "id_check" in keys
    assert held.doc["subflows"]["kyc"]["name"] == "Know your customer"
    # null keeps what it is
    kept = call(
        held, "update_subflow", sent("update_subflow", {"key": "kyc", "name": None, "stages": None})
    )
    assert kept["ok"] and len(held.doc["subflows"]["kyc"]["stages"]) == 2


def test_a_subflow_keeps_what_its_stages_wait_for(held: SimpleNamespace) -> None:
    """Issue 546: the upgrade to v9 writes `{stage, needs: ended}` in a sub-flow too; sent back as
    read, it is kept, also where a flow uses the sub-flow."""
    two_flows_with_kyc(held)
    ended = {"stage": "id_check", "needs": "ended"}
    first = {**copy.deepcopy(SUB_STAGE)}
    aml = {"id": "kyc_aml", "name": "Screen", "performer": MANAGER, "form": None, "show": []}
    second = {"key": "aml", "name": "AML screen", "department": "legal", "after": [ended],
              "tasks": [aml]}  # fmt: skip
    plain = second | {"key": "last", "after": [{"stage": "aml"}], "tasks": [aml | {"id": "kyc_x"}]}
    args = {"key": "kyc", "name": None, "stages": [first, second, plain]}
    result = call(held, "update_subflow", sent("update_subflow", args))
    assert result["ok"], result
    assert [s["after"] for s in held.doc["subflows"]["kyc"]["stages"]] == [[], [ended], ["aml"]]
    use = {"flow": "store_launch", "subflow": "kyc", "key": "again",
           "after": [{"stage": "closure", "needs": "ended"}]}  # fmt: skip
    tools_edit = tools.use_subflow(held.doc, tools.SubflowUseIn.model_validate(
        {**use, "draft_sha256": "x"}))  # fmt: skip
    assert tools_edit[0]["value"]["after"] == use["after"]


def test_add_use_and_remove_subflow(held: SimpleNamespace) -> None:
    new = {
        "key": "kyc",
        "name": "KYC",
        "stages": [
            {
                "key": "id_check",
                "name": "ID check",
                "department": "legal",
                "after": [],
                "tasks": [
                    {
                        "id": "kyc_id",
                        "name": "Check",
                        "performer": MANAGER,
                        "form": None,
                        "show": [],
                    }
                ],
            }
        ],
    }
    assert call(held, "add_subflow", sent("add_subflow", new))["summary"] == "Added sub-flow: KYC"
    again = call(held, "add_subflow", sent("add_subflow", new))
    assert again["ok"] is False and "already exists" in again["summary"]
    used = {"flow": "store_launch", "subflow": "kyc", "key": "kyc_step", "after": ["closure"]}
    assert call(held, "use_subflow", sent("use_subflow", used))["ok"]
    assert held.doc["flows"][0]["stages"][-1] == {
        "use": "kyc",
        "key": "kyc_step",
        "after": ["closure"],
    }
    no = call(held, "use_subflow", sent("use_subflow", {**used, "subflow": "nope", "key": "x"}))
    assert no["ok"] is False
    overview = call(held, "get_overview", {})["data"]
    assert overview["subflows"][0]["used_by"] == ["store_launch"]
    assert overview["flows"][0]["stages"][-1] == {
        "use": "kyc",
        "key": "kyc_step",
        "after": ["closure"],
    }
    # a use is not a stage a task can be added to
    refused = call(
        held,
        "update_stage",
        sent(
            "update_stage",
            {
                "flow": "store_launch",
                "stage": "kyc_step",
                "name": "x",
                "department": None,
                "sla_days": None,
                "short": None,
                "icon": None,
                "run_if": None,
            },
        ),
    )
    assert refused["ok"] is False and "update_subflow" in refused["summary"]
    # its tasks are found by id, and its department is a use of the department
    assert task(held.doc, "kyc_id")["name"] == "Check"
    assert any("sub-flow 'kyc'" in u for u in tools._department_uses(held.doc, "legal"))


def test_removing_a_flow_and_an_unused_subflow(held: SimpleNamespace) -> None:
    two_flows_with_kyc(held)
    held.doc["flows"][1]["stages"] = held.doc["flows"][0]["stages"][:1]
    held.doc["flows"][0]["stages"].pop()
    held.doc["flows"][1]["key"] = "vendor"
    assert call(held, "remove_subflow", sent("remove_subflow", {"key": "kyc"}))["ok"]
    assert held.doc["subflows"] == {}


def test_remove_subflow_use_detaches_it_and_names_what_runs_after(held: SimpleNamespace) -> None:
    two_flows_with_kyc(held)
    held.doc["flows"][0]["stages"].append(
        {
            **copy.deepcopy(stage(held.doc, "bd_qualification")),
            "key": "after_kyc",
            "after": ["kyc_step"],
        }
    )
    for t in held.doc["flows"][0]["stages"][-1]["tasks"]:
        t["id"] = "after_kyc_task"
    held.doc["flows"][0]["stages"][-1]["tasks"] = held.doc["flows"][0]["stages"][-1]["tasks"][:1]
    args = {"flow": "store_launch", "key": "kyc_step"}
    refused = call(held, "remove_subflow_use", sent("remove_subflow_use", args))
    assert refused["ok"] is False and "stage 'after_kyc' runs after it" in refused["summary"]
    held.doc["flows"][0]["stages"].pop()
    assert call(held, "remove_subflow_use", sent("remove_subflow_use", args))["ok"]
    assert "kyc_step" not in [s["key"] for s in held.doc["flows"][0]["stages"]]
    assert "kyc" in held.doc["subflows"]  # the sub-flow stays
    # the only stage of a flow goes too (issue 536); not a plain stage, nor an unknown key
    only = sent("remove_subflow_use", {"flow": "vendor", "key": "kyc_step"})
    assert call(held, "remove_subflow_use", only)["ok"]
    assert held.doc["flows"][1]["stages"] == []
    plain = call(
        held, "remove_subflow_use", sent("remove_subflow_use", {**args, "key": "bd_qualification"})
    )
    assert plain["ok"] is False and "remove_stage" in plain["summary"]
    assert (
        call(held, "remove_subflow_use", sent("remove_subflow_use", {**args, "key": "nope"}))["ok"]
        is False
    )


def test_a_task_moves_into_a_lane_and_out_of_it(held: SimpleNamespace) -> None:
    """#215: `into` puts it in a block's lane; taking a lane's last task drops the lane, and a
    block left with one lane becomes that lane's tasks."""
    into = {"block": SIGNOFF, "lane": 1, "branch": None, "otherwise": False}
    move = {"task_id": "nso_comms", "flow": "store_launch", "stage": "nso", "before": None}
    assert call(held, "move_task", sent("move_task", {**move, "into": into}))["ok"]
    assert lane_ids(blk(held.doc, SIGNOFF)) == [
        ["nso_signoff"],
        ["nso_project_signoff", "nso_comms"],
    ]
    assert call(held, "remove_task", sent("remove_task", {"task_id": "nso_signoff"}))["ok"]
    assert ids(held.doc, "nso")[-3:] == ["nso_project_signoff", "nso_comms", "nso_launch_ready"]


def test_removing_a_lane_with_tasks_needs_the_owners_yes(held: SimpleNamespace) -> None:
    args = {"flow": "store_launch", "stage": "nso", "block": SIGNOFF, "lane": 0}
    result = call(held, "remove_lane", sent("remove_lane", {**args, "confirmed": False}))
    assert result["ok"] is False and "nso_signoff" in result["summary"]
    assert held.doc == matrix_retail()


def test_help_reaches_the_draft_and_an_empty_one_removes_it(held: SimpleNamespace) -> None:
    """S3-55: guidance under any field, and an `info` field's text."""
    note = {
        "key": "noc_note",
        "type": "info",
        "label": "Landlord's NOC",
        "required": False,
        "options": [],
        "template_rows": [],
        "seed_from": "",
        "default_from": None,
        "formula": "",
        "help": "Attach the landlord's NOC **on letterhead**.",
        "unit": "",
        "on_conflict": "refuse",
        "validate": None,
        "visible_if": None,
        "required_if": None,
        "lookup": None,
        "options_from": None,
        "pick_from": None,
    }
    assert call(held, "add_field", sent("add_field", note))["ok"]
    assert held.doc["fields"]["noc_note"] == {
        "type": "info",
        "label": "Landlord's NOC",
        "required": False,
        "help": "Attach the landlord's NOC **on letterhead**.",
    }
    cleared = {k: v for k, v in note.items() if k != "type"} | {"help": ""}
    assert call(held, "update_field", sent("update_field", cleared))["ok"]
    assert "help" not in held.doc["fields"]["noc_note"]


def test_a_field_starts_from_another_and_that_one_isnt_removed(held: SimpleNamespace) -> None:
    """Issue 475."""
    first, second = (
        {"key": k, "type": "number", "label": k, "required": False, "options": []}
        for k in ("rent_loi", "rent_launch")
    )
    start = {"field": "rent_loi", "edit": "editable"}
    assert call(held, "add_field", sent("add_field", {**picking(None), **first}))["ok"]
    launch = {**picking(None), **second, "default_from": start}
    assert call(held, "add_field", sent("add_field", launch))["ok"]
    assert held.doc["fields"]["rent_launch"]["default_from"] == start
    refused = call(held, "remove_field", sent("remove_field", {"key": "rent_loi"}))
    assert not refused["ok"] and "field rent_launch (starts from it)" in refused["summary"]
    cleared = {k: v for k, v in launch.items() if k != "type"} | {"default_from": None}
    assert call(held, "update_field", sent("update_field", cleared))["ok"]
    assert "default_from" not in held.doc["fields"]["rent_launch"]


def picking(pick_from: Any) -> Doc:
    """`add_field` arguments of a person field."""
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
    named = {"key": "lead", "type": "user", "label": "Lead", "required": False, "options": []}
    return {**named, **empty, **rules, "pick_from": pick_from}


def test_an_older_limit_is_kept_as_get_form_gives_it_and_a_cleared_one_is_said(
    held: SimpleNamespace,
) -> None:
    """A draft from before issue 508 holds one entry, not a list."""
    entry = {"department": "design", "level": 1}
    held.doc["fields"]["lead"] = {"type": "user", "label": "Lead", "pick_from": entry}
    change = {k: v for k, v in picking(entry).items() if k != "type"} | {"label": "Design lead"}
    result = call(held, "update_field", sent("update_field", change))
    assert result["ok"] and "anyone" not in result["summary"], result
    assert held.doc["fields"]["lead"]["pick_from"] == [entry]
    result = call(held, "update_field", sent("update_field", {**change, "pick_from": None}))
    assert result["summary"] == "Updated field: lead (anyone may be picked now)"
    assert "pick_from" not in held.doc["fields"]["lead"]


def test_a_person_field_is_limited_and_its_level_role_and_region_stay(
    held: SimpleNamespace,
) -> None:
    """Issue 508: add_field and update_field take pick_from; what it names can't be removed, and
    follows a renumbering."""
    assert call(held, "add_role", ARGS["add_role"])["ok"]
    regions = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    call(held, "set_regions", sent("set_regions", {"regions": regions}))
    options = [{"id": r["key"], "label": r["name"]} for r in regions]
    zone = {**picking(None), "key": "zone", "type": "select", "label": "Zone", "options": options}
    assert call(held, "add_field", sent("add_field", zone))["ok"]
    level = {"department": "design", "level": 1, "or_above": False}
    entries = [{**level, "region_from": "zone"}, {"role": "cfo"}]
    result = call(held, "add_field", sent("add_field", picking(entries)))
    assert result["ok"], result
    assert held.doc["fields"]["lead"]["pick_from"] == entries
    assert "pick_from" not in held.doc["fields"]["zone"]

    use = "field lead (who it may pick)"
    assert use in refused(held, "remove_role", {"role": "cfo"})
    assert use in refused(held, "remove_field", {"key": "zone"})
    assert use in tools._department_uses(held.doc, "design")
    assert use in tools._department_uses(held.doc, "design", 1)
    assert use not in tools._department_uses(held.doc, "design", 2)
    one = tools.Regions(**sent("set_regions", {"regions": regions[:1]}))
    assert "zone" in tools.explain_regions(held.doc, one)
    # exactly one level: a swap keeps its meaning, so the entry follows it
    assert tools._threshold_uses(held.doc, "design") == []
    held.doc["fields"]["lead"]["pick_from"][0].pop("level")
    tools._renumber(held.doc, "design", {1: 2, 2: 1})
    assert held.doc["fields"]["lead"]["pick_from"][0]["level"] == 2

    changes = {k: v for k, v in picking([level]).items() if k != "type"}
    assert call(held, "update_field", sent("update_field", changes))["ok"]
    assert held.doc["fields"]["lead"]["pick_from"] == [level]
    assert call(held, "update_field", sent("update_field", {**changes, "pick_from": None}))["ok"]
    assert "pick_from" not in held.doc["fields"]["lead"]


@pytest.mark.parametrize(
    "entry", [{}, {"departmnt": "design"}, {"role": "cfo", "level": 1}, {"region_from": None}]
)
def test_a_malformed_pick_from_entry_is_refused(held: SimpleNamespace, entry: Doc) -> None:
    said = refused(held, "add_field", picking([entry]))
    assert "Field lead: pick_from is malformed" in said


def test_field_rules_and_file_counts_reach_the_draft(held: SimpleNamespace) -> None:
    """Issue 221: add_field takes validate, visible_if and required_if (a null one is left out);
    add_document_slot takes required_if and the file counts; update_field clears a null rule."""
    gstin = {
        "key": "gstin",
        "type": "text",
        "label": "GSTIN",
        "required": False,
        "options": [],
        "template_rows": [],
        "seed_from": "",
        "default_from": None,
        "formula": "",
        "help": "",
        "unit": "",
        "on_conflict": "refuse",
        "validate": {"pattern": "[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]", "message": "15"},
        "visible_if": None,
        "required_if": None,
        "lookup": None,
        "options_from": None,
        "pick_from": None,
    }
    result = call(held, "add_field", sent("add_field", gstin))
    assert result["ok"], result
    assert held.doc["fields"]["gstin"]["validate"]["message"] == "15"
    assert "visible_if" not in held.doc["fields"]["gstin"]
    changes = {k: v for k, v in gstin.items() if k != "type"} | {"validate": None}
    result = call(held, "update_field", sent("update_field", changes))
    assert result["ok"], result
    assert "validate" not in held.doc["fields"]["gstin"]

    photos = {
        "task_id": "bd_upload_loi",
        "key": "loi_photos",
        "label": "Site photos",
        **SLOT,
        "min_files": 2,
        "max_files": 5,
    }
    result = call(held, "add_document_slot", sent("add_document_slot", photos))
    assert result["ok"], result
    rule = held.doc["fields"]["loi_photos"]["document"]
    assert (rule["min_files"], rule["max_files"]) == (2, 5)
    when = {"field": "loi_photos", "op": "is_uploaded"}
    found = tools.add_document_slot(
        held.doc,
        tools.DocumentSlot.model_validate(
            {**photos, "key": "lease", "label": "Lease", "required_if": when, "draft_sha256": "x"}
        ),
    )
    assert found[0]["value"]["required_if"] == when


def test_add_step_inserts_a_start_case_step(held: SimpleNamespace) -> None:
    flow = next(a for t, a, _, _ in EDITS if t == "add_flow")
    sent_flow = {**flow, "start_form": "start", "start_performers": [MANAGER]}
    assert call(held, "add_flow", sent("add_flow", sent_flow))["ok"]
    step = {
        "id": "open_vendor",
        "name": "Open a vendor case",
        "start_case": {
            "flow": "vendor_onboarding",
            "map": {k: k for k in ("site_name", "city", "address", "store_model")},
            "wait": True,
        },
    }
    args = {"flow": "store_launch", "stage": "bd_loi", "step": step, "before": "bd_send_legal"}
    result = call(held, "add_step", sent("add_step", args))
    assert result["ok"], result
    assert result["summary"].startswith("Added step: Open a vendor case")
    assert ids(held.doc, "bd_loi") == ["bd_upload_loi", "open_vendor", "bd_send_legal"]
    assert stage(held.doc, "bd_loi")["tasks"][1] == step
    # the draft's own validation refuses a step that leaves a required start field unmapped
    short = {**step, "id": "open_again", "start_case": {**step["start_case"], "map": {}}}
    bad = call(held, "add_step", sent("add_step", {**args, "step": short}))
    assert bad["ok"] is False
    assert ids(held.doc, "bd_loi").count("open_again") == 0


def _with_contract_end(held: SimpleNamespace) -> None:
    """The vendor flow, and `contract_end` and the vendor start form's `title` on the site's."""
    with_vendor_flow(held)
    held.doc["fields"]["contract_end"] = {"type": "date", "label": "Contract end"}
    rows = held.doc["forms"]["start"]["sections"][0]["rows"]
    rows += [[{"field": "contract_end"}], [{"field": "title"}]]


def test_date_rule_tools_and_set_schedule(held: SimpleNamespace) -> None:
    _with_contract_end(held)
    rules = lambda: held.doc.get("date_rules")  # noqa: E731
    added = call(held, "add_date_rule", ARGS["add_date_rule"])
    assert added["summary"] == "Added date rule: renewal"
    assert rules() == [DATE_RULE]
    again = call(held, "add_date_rule", ARGS["add_date_rule"])
    assert again["ok"] is False and "already exists" in again["summary"]
    changed = call(held, "update_date_rule", ARGS["update_date_rule"])
    assert changed["summary"] == "Updated date rule: renewal"
    assert rules() == [{**DATE_RULE, "offset": "P0D"}]
    gone = call(held, "update_date_rule", {**ARGS["update_date_rule"], "key": "nope"})
    assert gone["ok"] is False
    assert call(held, "remove_date_rule", ARGS["remove_date_rule"])["summary"] == (
        "Removed date rule: renewal"
    )
    assert rules() == []
    assert call(held, "remove_date_rule", ARGS["remove_date_rule"])["ok"] is False  # gone

    # the vendor flow starts by itself: its start form asks for nothing, nobody would fill it in
    held.doc["fields"]["title"]["required"] = False
    flow = lambda: held.doc["flows"][1]  # noqa: E731
    every = {"flow": "vendor_onboarding", "schedule": {"every": "P1M"}}
    assert call(held, "set_schedule", sent("set_schedule", every))["summary"] == (
        "Scheduled vendor_onboarding"
    )
    assert flow()["schedule"] == {"every": "P1M"}
    full = {"every": "P3M", "starts": "2026-01-01", "for_each": {"flow": "store_launch"}}
    call(held, "set_schedule", sent("set_schedule", {**every, "schedule": full}))
    assert flow()["schedule"] == full
    cleared = {"flow": "vendor_onboarding", "schedule": None}
    cleared_call = call(held, "set_schedule", sent("set_schedule", cleared))
    assert cleared_call["summary"] == "Removed the schedule of vendor_onboarding"
    assert "schedule" not in flow()
    assert call(held, "set_schedule", sent("set_schedule", cleared))["summary"] == "Nothing changed"
    nope = call(held, "set_schedule", sent("set_schedule", {**cleared, "flow": "nope"}))
    assert nope["ok"] is False
    # a schedule the schema refuses changes nothing
    bad = {"flow": "vendor_onboarding", "schedule": {"every": "P1M", "zz": 1}}
    assert call(held, "set_schedule", sent("set_schedule", bad))["ok"] is False
    assert "schedule" not in flow()


def test_kpi_tools_add_update_and_remove(held: SimpleNamespace) -> None:
    """S3-41: the agent picks a type and milestones, never SQL; the draft keeps them as given."""
    kpi = lambda: next((k for k in held.doc["kpis"] if k["key"] == "legal_days"), None)  # noqa: E731
    added = call(held, "add_kpi", ARGS["add_kpi"])
    assert added["summary"] == "Added KPI: Days in Legal"
    assert kpi() == {k: v for k, v in KPI.items() if v is not None}
    again = call(held, "add_kpi", ARGS["add_kpi"])
    assert again["ok"] is False and "already exists" in again["summary"]
    changed = call(held, "update_kpi", ARGS["update_kpi"])
    assert changed["summary"] == "Updated KPI: legal_days"
    # median is the default: not written
    assert kpi() == {
        **{k: v for k, v in KPI.items() if v is not None and k != "stat"},
        "compare": "previous_period",
    }
    assert call(held, "update_kpi", {**ARGS["update_kpi"], "key": "nope"})["ok"] is False
    assert call(held, "remove_kpi", ARGS["remove_kpi"])["summary"] == "Removed KPI: legal_days"
    assert kpi() is None
    assert call(held, "remove_kpi", ARGS["remove_kpi"])["ok"] is False  # gone


def test_the_kpi_scope_is_the_clients_and_a_kpi_can_pin_its_own(held: SimpleNamespace) -> None:
    """S3-41: viewer (absent), client or switchable for the client; viewer or client per KPI."""
    assert "kpi_scope" not in held.doc
    said = call(held, "set_kpi_scope", ARGS["set_kpi_scope"])
    assert said["summary"] == "KPI scope: switchable" and held.doc["kpi_scope"] == "switchable"
    call(held, "add_kpi", {**ARGS["add_kpi"], "scope": "client"})
    assert next(k for k in held.doc["kpis"] if k["key"] == "legal_days")["scope"] == "client"
    assert call(held, "set_kpi_scope", sent("set_kpi_scope", {"scope": "everyone"}))["ok"] is False
    assert call(held, "set_kpi_scope", sent("set_kpi_scope", {"scope": None}))["ok"] is True
    assert "kpi_scope" not in held.doc


def test_the_background_is_the_apps_by_name_and_null_takes_it_off(held: SimpleNamespace) -> None:
    said = call(held, "set_backdrop", ARGS["set_backdrop"])
    assert said["summary"] == "Background: light rays, speed lively"
    assert held.doc["apps"]["backdrop"] == {"kind": "light_rays", "speed": "lively"}
    stars = {"backdrop": {"kind": "stars"}}
    assert call(held, "set_backdrop", sent("set_backdrop", stars))["ok"] is False
    assert call(held, "set_backdrop", sent("set_backdrop", {"backdrop": None}))["ok"] is True
    assert "backdrop" not in held.doc["apps"]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"type": "count"}, "A count KPI takes no 'from'"),
        ({"type": "duration", "from": None}, "A duration KPI needs 'from'"),
        ({"type": "open", "from": None}, "A open KPI takes no 'to'"),
        ({"to": "nowhere"}, "unknown stage 'nowhere'"),
        ({"flow": "nope"}, "unknown flow 'nope'"),
        ({"visible_to": ["ghosts"]}, "unknown department 'ghosts'"),
        ({"type": "sum", "from": None}, "A sum KPI needs 'field'"),
        ({"field": "monthly_rent"}, "A duration KPI takes no 'field'"),
        ({"type": "sum", "from": None, "field": "store_model"}, "is not a number filled"),
    ],
)
def test_a_kpi_that_cant_be_computed_is_refused(
    held: SimpleNamespace, change: Doc, said: str
) -> None:
    result = call(held, "add_kpi", sent("add_kpi", {**KPI, **change}))
    assert result["ok"] is False
    assert said in json.dumps(result), result
    assert "legal_days" not in [k["key"] for k in held.doc["kpis"]]


def test_a_kpi_adds_up_a_field_which_then_cant_be_removed(held: SimpleNamespace) -> None:
    """Issue 457."""
    amount = {"type": "sum", "from": None, "to": None, "stat": "median"}
    amount |= {"field": "monthly_rent", "by": {"field": "store_model"}}
    result = call(held, "add_kpi", sent("add_kpi", {**KPI, **amount}))
    assert result["ok"] is True, result
    kpi = next(k for k in held.doc["kpis"] if k["key"] == "legal_days")
    assert (kpi["field"], kpi["by"]) == ("monthly_rent", {"field": "store_model"})
    for key in ("monthly_rent", "store_model"):
        gone = call(held, "remove_field", sent("remove_field", {"key": key}))
        assert gone["ok"] is False and "KPI legal_days" in json.dumps(gone), gone


def test_a_kpi_counts_the_cases_rejected_for_a_reason(held: SimpleNamespace) -> None:
    """Issue 458: "Rejected for Legal this month"; the reason and the option must exist."""
    task(held.doc, "fc_send")["approval"] = {
        "chain": [{"approver": {"department": "legal", "level": 1}}],
        "reject_reasons": [{"id": "legal", "label": "Legal"}],
    }
    kiosks = {"field": "store_model", "value": "kiosk"}
    wanted = {**KPI, "type": "rejected", "from": None, "to": None, "stat": "median"}
    wanted |= {"range": "1m", "where": kiosks}
    refused_ = call(held, "add_kpi", sent("add_kpi", {**wanted, "reason": "cost"}))
    assert refused_["ok"] is False and "not a reason a rejection gives" in json.dumps(refused_)
    result = call(held, "add_kpi", sent("add_kpi", {**wanted, "reason": "legal", "by": "status"}))
    assert result["ok"] is False and "no flow here has business statuses" in json.dumps(result)
    result = call(held, "add_kpi", sent("add_kpi", {**wanted, "reason": "legal"}))
    assert result["ok"] is True, result
    kpi = next(k for k in held.doc["kpis"] if k["key"] == "legal_days")
    assert (kpi["reason"], kpi["range"], kpi["where"]) == ("legal", "1m", kiosks)


def test_remove_kpi_is_refused_while_a_tile_shows_it(held: SimpleNamespace) -> None:
    said = refused(held, "remove_kpi", {"key": "sites_launched"})
    assert said == (
        "KPI 'sites_launched' is shown by: welcome_hero block on page 'home',"
        " trend_chart block on page 'home'"
    )
    # S3-40: a welcome_hero tile or a trend_chart names the block that shows it
    main = held.doc["apps"]["pages"][0]["regions"].setdefault("main", [])
    main.append(
        {"block": "welcome_hero", "props": {"tiles": [{"kind": "kpi", "kpi": "stage_days"}]}}
    )
    main.append({"block": "trend_chart", "props": {"measure": {"kpi": "stage_days"}}})
    said = refused(held, "remove_kpi", {"key": "stage_days"})
    assert (
        "welcome_hero block on page 'home'" in said and "trend_chart block on page 'home'" in said
    )
    del main[-2:]
    # a KPI no tile shows goes
    assert call(held, "remove_kpi", sent("remove_kpi", {"key": "stage_days"}))["ok"]


def test_remove_department_is_refused_while_a_kpi_shows_to_it(held: SimpleNamespace) -> None:
    said = refused(held, "remove_department", {"key": "management"})
    assert "KPI 'stage_days' (audience)" in said


def test_remove_flow_refuses_when_a_date_rule_names_it(held: SimpleNamespace) -> None:
    _with_contract_end(held)
    call(held, "add_date_rule", ARGS["add_date_rule"])
    result = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert result["ok"] is False
    assert result["summary"] == "Flow 'vendor_onboarding' is used by: date rule renewal"
    call(
        held,
        "set_schedule",
        sent(
            "set_schedule",
            {
                "flow": "vendor_onboarding",
                "schedule": {
                    "every": "P1M",
                    "for_each": {"flow": "store_launch"},
                    "copy_fields": ["title"],
                },
            },
        ),
    )
    field = call(held, "remove_field", {"key": "contract_end", "draft_sha256": READ})
    assert field["summary"] == "Field 'contract_end' is used by: date rule renewal"
    copied = call(held, "remove_field", {"key": "title", "draft_sha256": READ})
    assert copied["summary"] == (
        "Field 'title' is used by: date rule renewal, schedule of vendor_onboarding,"
        " case_header block on page 'vendor'"
    )
    last = call(held, "remove_flow", {"flow": "store_launch", "draft_sha256": READ})
    assert last["summary"] == (
        "Flow 'store_launch' is used by: date rule renewal, schedule of vendor_onboarding"
    )
    assert [f["key"] for f in held.doc["flows"]] == ["store_launch", "vendor_onboarding"]
    call(held, "remove_date_rule", sent("remove_date_rule", {"key": "renewal"}))
    # the schedule of the flow itself goes with it; only another flow's for_each holds one
    still = call(held, "remove_flow", {"flow": "store_launch", "draft_sha256": READ})
    assert still["summary"].endswith("schedule of vendor_onboarding")
    removed = call(held, "remove_flow", {"flow": "vendor_onboarding", "draft_sha256": READ})
    assert removed["ok"], removed


def test_set_sla_inside_a_batch_is_one_change(held: SimpleNamespace) -> None:
    undoable(held)
    before = sha(held.doc)
    ops = [
        {
            "tool": "set_sla",
            "args": {"task_id": "bd_upload_loi", "on": "task", "sla": {"due": "P2D"}},
        },
        {
            "tool": "set_sla",
            "args": {"task_id": "bd_send_legal", "on": "task", "sla": {"due": "PT8H"}},
        },
    ]
    result = call(held, "apply_batch", batch(ops, "SLAs"))
    assert result["ok"] and len(held.log) == 1 and held.log[0]["tool"] == "apply_batch", result
    assert task(held.doc, "bd_upload_loi")["sla"] == {"due": "P2D"}
    assert task(held.doc, "bd_send_legal")["sla"] == {"due": "PT8H"}
    bad = [*ops, {"tool": "set_sla", "args": {**ops[0]["args"], "sla": {"due": "P1M"}}}]
    assert call(held, "apply_batch", batch(bad, "SLAs"))["ok"] is False
    assert len(held.log) == 1
    assert call(held, "undo_change", {})["ok"] and sha(held.doc) == before


# --- #231: statuses, what sets them, and who is notified ------------------------------------------


def status_target(**kw: Any) -> Doc:
    base = {
        "flow": "store_launch",
        "task": None,
        "outcome": None,
        "stage": None,
        "at": None,
        "result": None,
    }
    return {**base, **kw}


def test_set_statuses_and_sets_status_and_notifications(held: SimpleNamespace) -> None:
    flow = lambda: held.doc["flows"][0]  # noqa: E731
    first = call(
        held,
        "set_statuses",
        sent(
            "set_statuses",
            {
                "flow": "store_launch",
                "statuses": [
                    {"key": "in_design", "label": "In design"},
                    {"key": "vendor_changes", "label": "Vendor requested changes"},
                ],
            },
        ),
    )
    assert first["ok"], first
    assert first["summary"] == "Statuses of store_launch: in_design, vendor_changes"
    # issue 465: which one shows; the default is not written, and one not given stays
    given = {"flow": "store_launch", "statuses": flow()["statuses"]}
    for sent_, kept in (("per_department",) * 2, (None, "per_department"), ("highest_rank", None)):
        call(held, "set_statuses", sent("set_statuses", {**given, "status_from": sent_}))
        assert flow().get("status_from") == kept

    def sets(target: Doc, key: str | None) -> Doc:
        return call(
            held, "set_sets_status", sent("set_sets_status", {"target": target, "key": key})
        )

    # a task, an outcome of it, an approval's result, a stage's edge
    assert sets(status_target(task="bd_upload_loi"), "in_design")["ok"]
    assert task(held.doc, "bd_upload_loi")["sets_status"] == "in_design"
    outcomes = [{"id": "ok", "label": "OK", "to": None, "comment_required": False}]
    assert call(
        held,
        "set_outcomes",
        sent("set_outcomes", {"task_id": "bd_upload_loi", "outcomes": outcomes}),
    )["ok"]
    assert sets(status_target(task="bd_upload_loi", outcome="ok"), "vendor_changes")["ok"]
    assert task(held.doc, "bd_upload_loi")["outcomes"][0]["sets_status"] == "vendor_changes"
    # replacing the outcomes keeps the status an outcome that stays sets
    again = [{**outcomes[0], "label": "Okay"}]
    call(
        held, "set_outcomes", sent("set_outcomes", {"task_id": "bd_upload_loi", "outcomes": again})
    )
    assert task(held.doc, "bd_upload_loi")["outcomes"][0]["sets_status"] == "vendor_changes"
    assert sets(status_target(stage="design", at="start"), "in_design")["ok"]
    assert stage(held.doc, "design")["sets_status"] == {"start": "in_design"}
    assert sets(status_target(stage="design", at="end"), "vendor_changes")["ok"]
    assert stage(held.doc, "design")["sets_status"] == {
        "start": "in_design",
        "end": "vendor_changes",
    }
    assert sets(status_target(stage="design", at="start"), None)["ok"]  # clears one edge
    assert stage(held.doc, "design")["sets_status"] == {"end": "vendor_changes"}
    # refusals: a key the flow lacks, a result on a task with no approval, an unnamed target
    assert sets(status_target(task="bd_upload_loi"), "nope")["ok"] is False
    assert sets(status_target(task="bd_upload_loi", result="approved"), "in_design")["ok"] is False
    assert sets(status_target(), "in_design")["ok"] is False
    # notifications: rules, none (empty) and the defaults (null)
    rules = [{"on": "status_changed:in_design", "to": {"role": "nobody"}, "channel": "in_app"}]
    bad = call(
        held,
        "set_notifications",
        sent("set_notifications", {"flow": "store_launch", "rules": rules}),
    )
    assert bad["ok"] is False  # the draft is checked: no such role
    ok = [{"on": "status_changed:in_design", "to": "initiator", "channel": "in_app"}]
    assert call(
        held, "set_notifications", sent("set_notifications", {"flow": "store_launch", "rules": ok})
    )["ok"]
    assert flow()["notify"] == ok
    assert call(
        held, "set_notifications", sent("set_notifications", {"flow": "store_launch", "rules": []})
    )["ok"]
    assert flow()["notify"] == []
    assert call(
        held,
        "set_notifications",
        sent("set_notifications", {"flow": "store_launch", "rules": None}),
    )["ok"]
    assert "notify" not in flow()


def test_remove_task_drops_its_sets_status(held: SimpleNamespace) -> None:
    call(
        held,
        "set_statuses",
        sent("set_statuses", {"flow": "store_launch", "statuses": [{"key": "a", "label": "A"}]}),
    )
    assert call(
        held,
        "set_sets_status",
        sent("set_sets_status", {"target": status_target(task="nso_project_signoff"), "key": "a"}),
    )["ok"]
    assert call(held, "remove_task", sent("remove_task", {"task_id": "nso_project_signoff"}))["ok"]
    assert all("nso_project_signoff" not in json.dumps(f) for f in held.doc["flows"])
    # the status stays: other steps may set it
    assert held.doc["flows"][0]["statuses"] == [{"key": "a", "label": "A"}]
    assert call(held, "validate_draft", {})["ok"] in (True, False)  # no dangling key to report
    assert not [
        e for e in call(held, "validate_draft", {}).get("errors", []) if "sets_status" in e["path"]
    ]


# --- #227: reset_draft, list_templates with another client's templates ---------------------------


class FakeSources:
    """`ctx.sources`: another client's published releases and the saved templates, in memory."""

    def __init__(self, releases: dict[tuple[str, int], Doc] | None = None, rows: Any = ()) -> None:
        self.releases, self.rows = releases or {}, list(rows)

    async def release(self, client: str, version: int) -> Doc:
        if (client, version) not in self.releases:
            raise tools.NotFound(f"No release v{version} of {client}")
        return copy.deepcopy(self.releases[client, version])

    async def templates(self) -> list[Any]:
        return self.rows


def blank() -> Doc:
    return next(t.workflow for t in load_templates() if t.key == "blank")


def reset_args(**source: Any) -> Doc:
    return {
        "source": {"template": None, "client": None, "version": None, **source},
        "draft_sha256": None,
    }


def test_reset_draft_needs_confirmation(held: SimpleNamespace) -> None:
    said = refused(held, "reset_draft", {**reset_args(template="blank"), "confirmed": False})
    assert said.startswith("This replaces the whole draft. Ask the owner")
    assert "undo_change restores it" in said


def test_reset_draft_to_blank_then_undo_restores(held: SimpleNamespace) -> None:
    undoable(held)
    before = copy.deepcopy(held.doc)
    result = call(held, "reset_draft", {**reset_args(template="blank"), "confirmed": True})
    assert result["ok"], result
    assert result["summary"] == "Reset the draft to template blank"
    assert held.doc == blank() and held.log[-1]["tool"] == "reset_draft"
    assert "stages" in result["diff"]
    undone = call(held, "undo_change", {})
    assert undone["ok"], undone
    assert held.doc == before


def test_reset_draft_from_another_client_logs_the_source(held: SimpleNamespace) -> None:
    held.ctx.sources = FakeSources({("shop", 3): qsr()})
    result = call(held, "reset_draft", {**reset_args(client="shop", version=3), "confirmed": True})
    assert result["ok"], result
    assert held.log[-1]["summary"].startswith("Reset the draft: copied from shop v3")
    assert {**held.doc, "apps": None} == {**qsr(), "apps": None}
    missing = call(held, "reset_draft", {**reset_args(client="shop", version=9), "confirmed": True})
    assert missing["ok"] is False and missing["summary"] == "No release v9 of shop"


def test_reset_draft_from_a_client_needs_an_owner(held: SimpleNamespace) -> None:
    said = refused(held, "reset_draft", {**reset_args(client="shop", version=1), "confirmed": True})
    assert said == "Another client's release can only be read by an owner"


def test_reset_and_import_are_listed_not_strict() -> None:
    by_name = {d["name"]: d for d in tools.definitions()}
    for n in ("reset_draft", "import_fragment"):
        assert by_name[n]["strict"] is False and not tools.TOOLS[n].strict
        assert tools.TOOLS[n].act is not None and tools.TOOLS[n].edit is None


def test_a_source_names_exactly_one_kind(held: SimpleNamespace) -> None:
    for source in (
        {},
        {"template": "blank", "client": "shop", "version": 1},
        {"client": "shop"},
    ):
        result = call(held, "reset_draft", {**reset_args(**source), "confirmed": True})
        assert result["ok"] is False and held.doc == matrix_retail()


def test_list_templates_shows_client_templates(held: SimpleNamespace) -> None:
    row = SimpleNamespace(
        key="shop_v2", name="Shop v2", origin="client", source_client="shop", source_version=2
    )
    plain = call(held, "list_templates", {})
    assert [t["key"] for t in plain["data"]] == ["blank", "matrix-retail"]
    assert all(t["origin"] == "disk" and t["source"] is None for t in plain["data"])
    assert [t.get("default", False) for t in plain["data"]] == [True, False]  # #439
    held.ctx.sources = FakeSources(rows=[row])
    listed = call(held, "list_templates", {})["data"]
    assert [t["key"] for t in listed] == ["blank", "matrix-retail", "shop_v2"]  # client ones last
    found = {t["key"]: t for t in listed}
    assert found["shop_v2"] == {
        "key": "shop_v2",
        "name": "Shop v2",
        "origin": "client",
        "source": "shop v2",
    }


def test_reset_and_import_refuse_a_stale_draft(held: SimpleNamespace) -> None:
    from .test_fragments import args as fragment_args

    held.log.append({})  # keep `held` honest: nothing was changed before
    held.log.clear()
    before = copy.deepcopy(held.doc)
    stale = "0" * 64
    reset = {**reset_args(template="blank"), "confirmed": True, "draft_sha256": stale}
    assert "changed since you read it" in refused(held, "reset_draft", reset)
    imp = {
        **fragment_args({"draft": True}, {"flow": "store_launch"}, {"flow": "copy"}, "c"),
        "draft_sha256": stale,
    }
    assert "changed since you read it" in refused(held, "import_fragment", imp)
    assert held.doc == before
    fresh = {**reset, "draft_sha256": sha(held.doc)}
    assert call(held, "reset_draft", fresh)["ok"]


# --- #276 review: published fields, the target's look -----------------------------------------


def published(held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, *docs: Doc) -> None:
    """The client has published `docs` (oldest first): `releases.published_fields` answers their
    fields, as `drafts.patched` checks a change against them."""

    async def found(_conn: Any) -> list[Doc]:
        return [copy.deepcopy(d["fields"]) for d in docs]

    monkeypatch.setattr(releases, "published_fields", found)


def test_reset_draft_on_a_client_with_a_release_keeps_published_fields_hidden(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    undoable(held)
    live = qsr()
    live["fields"]["title"] = {"type": "number", "label": "Title as a number"}
    published(held, monkeypatch, live)
    held.doc = copy.deepcopy(live)  # the draft is what was published, plus work
    held.doc["fields"]["extra"] = {"type": "text", "label": "Extra"}
    before = copy.deepcopy(held.doc)
    result = call(held, "reset_draft", {**reset_args(template="blank"), "confirmed": True})
    assert result["ok"], result
    fields = held.doc["fields"]
    assert all(fields[k]["hidden"] is True for k in live["fields"] if k != "title")
    assert fields["title"]["type"] == "number"  # the published definition wins
    assert "kept published field title (type number)" in result["summary"]
    # the same change passes the draft's own check against the published fields
    drafts.patched(before, [{"op": "replace", "path": "", "value": held.doc}], [live["fields"]])
    assert call(held, "undo_change", {})["ok"] and held.doc == before


def test_a_reset_from_another_client_keeps_this_drafts_look(held: SimpleNamespace) -> None:
    source = qsr()
    source["apps"]["theme"], source["apps"]["accent"] = "other", "teal"
    held.doc["apps"]["theme"], held.doc["apps"]["accent"] = "quartz", "slate"
    held.ctx.sources = FakeSources({("shop", 1): source})
    result = call(held, "reset_draft", {**reset_args(client="shop", version=1), "confirmed": True})
    assert result["ok"], result
    assert (held.doc["apps"]["theme"], held.doc["apps"]["accent"]) == ("quartz", "slate")
    assert held.doc["apps"]["pages"] == source["apps"]["pages"]
    assert result["summary"].endswith("kept this draft's look")
    # a disk template brings its own look
    again = call(held, "reset_draft", {**reset_args(template="qsr"), "confirmed": True})
    assert again["ok"] and "look" not in again["summary"]


def test_a_reset_from_a_client_template_keeps_this_drafts_look(held: SimpleNamespace) -> None:
    source = qsr()
    source["apps"]["accent"] = "teal"
    row = SimpleNamespace(
        key="shop_v1",
        name="S",
        origin="client",
        workflow=source,
        source_client="s",
        source_version=1,
    )
    held.ctx.sources = FakeSources(rows=[row])
    held.doc["apps"]["accent"] = "slate"
    result = call(held, "reset_draft", {**reset_args(template="shop_v1"), "confirmed": True})
    assert result["ok"], result
    assert held.doc["apps"]["accent"] == "slate"


# --- issue 228: rule tables -----------------------------------------------------------------------


def test_a_rule_table_is_set_used_and_only_removed_once_unused(held: SimpleNamespace) -> None:
    assert call(
        held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": RENT_TABLE})
    )["ok"]
    step = {"id": "pick_rent_approver", "name": "Pick the rent approver", "rule": "rent"}
    at = {"flow": "store_launch", "stage": "bd_loi", "before": None}
    assert call(held, "add_step", sent("add_step", {**at, "step": step}))["ok"]
    summary = refused(held, "set_rule_table", {"key": "rent", "table": None})
    assert summary == "Rule table 'rent' is used at: /flows/0/stages/1/tasks/2"
    assert call(held, "remove_task", sent("remove_task", {"task_id": "pick_rent_approver"}))["ok"]
    result = call(held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": None}))
    assert result["ok"] and "rules" not in held.doc  # none left: no `rules` key at all


def test_a_rule_table_the_draft_refuses_changes_nothing(held: SimpleNamespace) -> None:
    bad = {**RENT_TABLE, "inputs": ["nope"]}
    summary = refused(held, "set_rule_table", {"key": "rent", "table": bad})
    assert summary


def test_a_shadowed_row_is_said_in_the_summary(held: SimpleNamespace) -> None:
    rows = [RENT_TABLE["rows"][1], RENT_TABLE["rows"][0]]  # the catch-all first
    args = sent("set_rule_table", {"key": "rent", "table": {**RENT_TABLE, "rows": rows}})
    result = call(held, "set_rule_table", args)
    assert result["ok"]
    assert "row 2 is never reached: row 1 matches every case it does" in result["summary"]


def test_test_rule_table_evaluates_on_the_sandbox_and_answers_the_row(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draft's compiled release is deployed, its decision found by deployment and key, and
    evaluated with the values as engine variables; the row comes from the `zm_row` output."""
    seen: dict[str, Any] = {}

    class Engine:
        async def deployments_before(self, *_: Any) -> list[Doc]:
            return []

        async def deploy(self, name: str, files: dict[str, bytes], **_: Any) -> Doc:
            seen["files"] = sorted(n for n in files if n.endswith(".dmn"))
            return {"id": "dep-1"}

        async def decision_id(self, deployment: str, key: str) -> str:
            seen["decision"] = (deployment, key)
            return "dec-1"

        async def evaluate_decision(self, decision: str, values: Doc) -> list[Doc]:
            seen["values"] = values
            return [
                {
                    "level": {"value": "management__L1", "type": "String"},
                    "zm_row": {"value": 1, "type": "Integer"},
                }
            ]

        async def delete_deployment(self, deployment: str) -> None:
            seen["deleted"] = deployment

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(sandbox, "client", lambda *_: Engine())
    held.doc["rules"] = {"rent": RENT_TABLE}
    values = {"store_model": "kiosk"}
    result = call(held, "test_rule_table", {"key": "rent", "values": values})
    assert result["ok"], result
    assert result["summary"] == "Row 1 matched in rule table 'rent'"
    assert result["data"] == {
        "row": 1, "outputs": {"level": "management__L1"}, "uncovered": [], "proved": ["rule:rent:1"]
    }  # fmt: skip
    assert seen == {
        "files": ["zm_held__rule__rent.dmn"],
        "decision": ("dep-1", "zm_held__rule__rent"),
        "values": values,
        "deleted": "dep-1",
    }


def test_a_table_over_dates_and_people_is_tested_and_its_gaps_named(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 498: a person is given as their place; what no row covers comes back in words."""
    seen: list[Doc] = []

    async def test_rule(*args: Any) -> Doc:
        seen.append({"values": args[4], "people": args[5]})
        return {"row": None, "outputs": {}}

    async def aclose() -> None: ...

    monkeypatch.setattr(sandbox, "client", lambda *_: SimpleNamespace(aclose=aclose))
    monkeypatch.setattr(sandbox, "test_rule", test_rule)
    lead = {"op": "is", "value": {"department": "bd", "level": 2, "or_above": True}}
    kiosk = {"op": "eq", "value": "kiosk"}
    table = {
        **RENT_TABLE,
        "inputs": ["store_model", "initiator"],
        "rows": [
            {"when": [kiosk, {"op": "any"}], "then": {"level": "management__L1"}},
            {"when": [{"op": "ne", "value": "kiosk"}, lead], "then": {"level": "management__L1"}},
        ],
    }
    result = call(held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": table}))
    assert result["ok"] and "no row covers" in result["summary"], result
    said = result["summary"]
    table["ask"] = {"department": "management", "level": 1}  # covered: the case stops and asks
    result = call(held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": table}))
    assert result["ok"] and "no row covers" not in result["summary"], result
    values = {"store_model": "mall", "initiator": {"department": "bd", "level": 1}}
    result = call(held, "test_rule_table", {"key": "rent", "values": values})
    assert result["ok"], result
    assert result["summary"].startswith("No row matched: the case waits for management L1")
    assert result["data"]["uncovered"] and result["data"]["uncovered"][0] in said
    assert seen == [{"values": values, "people": {"initiator"}}]
    # a table too large to check isn't said to leave nothing, or something
    monkeypatch.setattr("zm_schema.rules.MAX_PIECES", 0)
    data = call(held, "test_rule_table", {"key": "rent", "values": values})
    assert data["data"]["uncovered"] is None and "too large to check" in data["summary"]
    # a level the table tests or asks can't be dropped unseen
    said = refused(held, "remove_department", {"key": "management"})
    assert "rule table 'rent'" in said


def _rent_step(held: SimpleNamespace) -> None:
    assert call(
        held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": RENT_TABLE})
    )["ok"]
    step = {"id": "pick_rent_approver", "name": "Pick the rent approver", "rule": "rent"}
    at = {"flow": "store_launch", "stage": "bd_loi", "before": None}
    assert call(held, "add_step", sent("add_step", {**at, "step": step}))["ok"]


def test_a_task_goes_before_a_rule_step_and_the_step_reads_and_moves(
    held: SimpleNamespace,
) -> None:
    _rent_step(held)
    args = {**ARGS["add_task"], "before": "pick_rent_approver"}
    assert call(held, "add_task", args)["ok"]
    assert ids(held.doc, "bd_loi")[-2:] == ["bd_check_loi", "pick_rent_approver"]
    got = call(held, "get_task", {"task_id": "pick_rent_approver"})
    assert got["data"] == {
        "id": "pick_rent_approver",
        "name": "Pick the rent approver",
        "rule": "rent",
    }
    move = {
        "task_id": "pick_rent_approver",
        "flow": "store_launch",
        "stage": "bd_loi",
        "into": None,
    }
    moved = call(held, "move_task", sent("move_task", {**move, "before": "bd_check_loi"}))
    assert moved["ok"], moved
    assert ids(held.doc, "bd_loi")[-2:] == ["pick_rent_approver", "bd_check_loi"]


def test_the_overview_lists_rule_tables_and_marks_rule_steps(held: SimpleNamespace) -> None:
    _rent_step(held)
    data = call(held, "get_overview", {})["data"]
    assert data["rules"] == {
        "rent": {
            "name": "Rent approver",
            "inputs": ["store_model"],
            "outputs": ["level"],
            "rows": 2,
            "used_at": ["/flows/0/stages/1/tasks/2"],
        }
    }
    [bd_loi] = [s for s in data["flows"][0]["stages"] if s["key"] == "bd_loi"]
    assert bd_loi["tasks"][-1] == {
        "id": "pick_rent_approver",
        "name": "Pick the rent approver",
        "rule": "rent",
    }
    got = call(held, "get_rule_table", {"key": "rent"})
    assert (got["ok"], got["data"]) == (True, RENT_TABLE)


def test_renumber_levels_rewrites_the_groups_a_rule_table_gives(held: SimpleNamespace) -> None:
    table = copy.deepcopy(RENT_TABLE)
    table["rows"][0]["then"]["level"] = "legal__L2"
    assert call(held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": table}))[
        "ok"
    ]
    top = [{"name": "Legal Executive", "scope": None}, {"name": "Legal Supervisor", "scope": None}]
    top.append({"name": "Legal Trainee", "scope": None})
    assert call(held, "set_levels", sent("set_levels", {"department": "legal", "levels": top}))[
        "ok"
    ]
    move = [{"from_n": 3, "to_n": 1}, {"from_n": 1, "to_n": 2}, {"from_n": 2, "to_n": 3}]
    result = call(
        held, "renumber_levels", sent("renumber_levels", {"department": "legal", "mapping": move})
    )
    assert result["ok"], result
    assert "rule table rent (row 1)" in result["summary"]
    rows = held.doc["rules"]["rent"]["rows"]
    assert [r["then"]["level"] for r in rows] == ["legal__L3", "bd__L2"]


def test_validate_draft_warns_of_a_watch_no_stage_can_set_off(held: SimpleNamespace) -> None:
    """Issue 249: a watch on a field only the start form fills is valid, with a warning."""
    before = call(held, "validate_draft", {})["warnings"]  # the template's gaps (#350)
    assert not [w for w in before if "watch" in w["path"]]
    watch = {**WATCH, "when": {"field": "city", "op": "eq", "value": "Pune"}}
    stage(held.doc, "pe_budget")["watch"] = [watch]
    result = call(held, "validate_draft", {})
    assert result["ok"], result
    [warning] = [w for w in result["warnings"] if w not in before]
    assert "doesn't fill 'city'" in warning["message"]
    assert warning["path"].endswith("watch[0].when")


def test_validate_draft_warns_of_an_answer_that_also_blocks_reject(held: SimpleNamespace) -> None:
    """Issue 479: the step's form takes only Yes, and each of its buttons submits the form."""
    before = call(held, "validate_draft", {})["warnings"]
    held.doc["fields"]["papers_ready"] = {
        "type": "yes_no", "label": "Papers ready", "required": True,
        "validate": {"must_be": ["yes"]},
    }  # fmt: skip
    form = {"key": "r", "title": "Ready", "rows": [[{"field": "papers_ready"}]]}
    held.doc["forms"]["ready"] = {"sections": [form]}
    task = held.doc["flows"][0]["stages"][0]["tasks"][0]
    task["form"] = "ready"
    result = call(held, "validate_draft", {})
    assert result["ok"], result
    found = [w["message"] for w in result["warnings"] if w not in before]
    blocked = [m for m in found if "can't press" in m]
    assert ["'Reject'" in blocked[0], "'Archive'" in blocked[1], len(blocked)] == [True, True, 2]


def _named(performer: Doc) -> Doc:
    return {"task_id": "design_recce", "performer": performer}


def test_a_person_field_that_may_be_empty_needs_a_fallback(held: SimpleNamespace) -> None:
    """Issue 488: refused without one, whichever edit empties the field; with one, kept by the
    tool that can't say it."""
    field = held.doc["fields"]["design_exec"]
    assert field["required"]
    field["required"] = False  # an old draft: its own problem doesn't block another edit
    found = call(held, "validate_draft", {})
    messages = [e["message"] for e in found["errors"]]
    assert found["ok"] is False and len(messages) >= 2
    assert all("'design_exec', which may be empty: it is optional in" in m for m in messages)
    assert call(held, "set_show", sent("set_show", {"task_id": "design_recce", "show": []}))["ok"]

    steps = [
        t["id"]
        for s in held.doc["flows"][0]["stages"]
        for t in s["tasks"]
        if t.get("performer", {}).get("from_field") == "design_exec"
    ]
    fallback = {"from_field": "design_exec", "fallback": {"department": "design", "level": 2}}
    for sid in steps:
        args = {"task_id": sid, "performer": fallback}
        assert call(held, "set_performer", sent("set_performer", args))["ok"], sid
    assert task(held.doc, "design_recce")["performer"] == fallback
    assert call(held, "validate_draft", {})["ok"]

    bare = {"from_field": "design_exec"}
    refused = call(held, "set_performer", sent("set_performer", _named(bare)))
    assert refused["ok"] is False and "fallback" in refused["errors"][0]["message"]
    was = task(held.doc, "design_recce")
    again = {k: was.get(k) for k in ("name", "form")} | {"show": [], **_named(bare)}
    assert call(held, "update_task", sent("update_task", again))["ok"]
    assert task(held.doc, "design_recce")["performer"] == fallback


@pytest.mark.parametrize(
    "to",
    [
        {"department": "design", "level": 2, "or_above": False},
        {"initiator": True},
        {"role": "cfo"},
        {"from_field": "pe_exec"},
    ],
)
@pytest.mark.parametrize("was", ["from_field", "people_from_field"])
def test_a_new_performer_replaces_one_with_a_fallback(
    held: SimpleNamespace, was: str, to: Doc
) -> None:
    held.doc["org"].setdefault("roles", []).append({"key": "cfo", "name": "CFO"})
    held.doc["fields"]["pe_exec"]["required"] = True
    t = task(held.doc, "design_recce")
    t["performer"] = {was: "design_exec", "fallback": {"department": "design", "level": 2}}
    changes = {"task_id": "design_recce", "name": t["name"], "form": None, "show": []}
    a = tools.TaskChanges.model_validate(sent("update_task", changes | {"performer": to}))
    after = jsonpatch.apply_patch(held.doc, tools.update_task(held.doc, a))
    assert task(after, "design_recce")["performer"] == to


def test_validate_draft_names_a_value_that_may_be_missing_and_its_path(
    held: SimpleNamespace,
) -> None:
    """Issue 488: a rule reads what a skipped step fills; the setting makes it an error."""

    def missing(found: list[Doc]) -> list[str]:
        return [w["message"] for w in found if ", which may be empty" in w["message"]]

    before = missing(call(held, "validate_draft", {})["warnings"])
    big = {"field": "carpet_area", "op": "gt", "value": 5000}
    held.doc["fields"]["bud_civil"]["required"] = True
    task(held.doc, "pe_fill")["skip_if"] = big
    task(held.doc, "prj_expected_review")["skip_if"] = CIVIL_HIGH
    new = [m for m in missing(call(held, "validate_draft", {})["warnings"]) if m not in before]
    want = "the skip rule of step 'prj_expected_review' reads 'bud_civil'"
    assert any(m.startswith(want) and "step 'pe_fill' is skipped" in m for m in new), new

    # the owner may turn it on before every one is settled: Publish then refuses the draft
    level = sent("set_missing_values_check", {"level": "error"})
    assert call(held, "set_missing_values_check", level)["ok"]
    found = call(held, "validate_draft", {})
    assert found["ok"] is False and missing(found["errors"])
    assert set(new) <= {e.message for e in drafts.validate(held.doc)}


def test_remove_stage_takes_its_own_watch_step_along(held: SimpleNamespace) -> None:
    """Issue 249: a stage's watch step is one of its tasks, not one elsewhere."""
    _watching(held.doc)
    stage(held.doc, "pe_budget")["watch"][0]["then"]["add_step"]["show"] = ["bud_civil"]
    result = call(
        held, "remove_stage", sent("remove_stage", {"flow": "store_launch", "stage": "pe_budget"})
    )
    assert "cfo_ok" not in result["summary"], result


def test_a_null_add_step_is_no_step(held: SimpleNamespace) -> None:
    """A notify watch stored with `add_step: null` crashes neither the tools nor explain."""
    stage(held.doc, "pe_budget")["watch"] = [
        {
            "key": "k",
            "when": CIVIL_HIGH,
            "then": {"add_step": None, "notify": [{"to": "initiator", "channel": "email"}]},
        }
    ]
    assert "cfo_ok" not in [t["id"] for _, t in tools._tasks(held.doc)]
    from zm_api import sandbox

    assert "notifies the initiator" in sandbox.explain(held.doc, "store_launch")


def test_the_only_step_of_a_for_each_is_not_taken_out(held: SimpleNamespace) -> None:
    """Issue 218: removing it would leave the block empty; the answer names the block."""
    PREP["add_for_each"](held.doc)
    each = {"key": "per_store", "for_each": "stores", "steps": [new("nso_store")]}
    _nso(held.doc).insert(3, each)
    result = call(held, "remove_task", sent("remove_task", {"task_id": "nso_store"}))
    assert not result["ok"] and "for-each 'per_store'" in str(result), result
    # inside a lane too: its sequence is the for-each's steps, not the lane
    lane = blk(held.doc, SIGNOFF)["lanes"][0]
    lane.append(_nso(held.doc).pop(3))
    result = call(held, "remove_task", sent("remove_task", {"task_id": "nso_store"}))
    assert not result["ok"] and "for-each 'per_store'" in str(result), result
    # update_decision names a for-each as one
    changes = {**ARGS["update_decision"], "key": "per_store"}
    result = call(held, "update_decision", sent("update_decision", changes))
    assert not result["ok"] and "is a for-each, not a decision" in str(result), result


def test_a_connectors_step_is_added_checked_and_removed(held: SimpleNamespace) -> None:
    """#245: add_step takes it, the draft's validation checks its inputs, and it is never a task."""
    letter = {
        "connector": "email",
        "inputs": {"to": "legal@example.com", "subject": "LOI", "body": "{{monthly_rent}}"},
    }
    where = {"flow": "store_launch", "stage": "bd_loi", "before": None}
    step = {"id": "mail_loi", "name": "Mail the LOI", "integration": letter}
    added = call(held, "add_step", sent("add_step", {**where, "step": step}))
    assert added["ok"] and added["summary"] == "Added step: Mail the LOI"
    assert call(held, "validate_draft", {})["ok"]
    assert "mail_loi" not in [t["id"] for _, t in tools._tasks(held.doc)]
    assert call(held, "get_task", {"task_id": "mail_loi"})["data"]["integration"] == letter
    assert call(held, "remove_task", sent("remove_task", {"task_id": "mail_loi"}))["ok"]
    secret = {**step, "integration": {**letter, "secret": "x"}}
    refused = call(held, "add_step", sent("add_step", {**where, "step": secret}))
    assert not refused["ok"] and "secret" in str(refused)


def test_a_wait_step_is_found_like_a_rule_step(held: SimpleNamespace) -> None:
    """Issues 220 and 228 together: a wait is a step with no performer, so get_task, `before`
    and remove_task find it as they find a rule or start-case step; it is never a task."""
    wait = {
        "flow": "store_launch",
        "stage": "bd_loi",
        "before": "bd_send_legal",
        "into": None,
        "id": "cool_off",
        "name": "Cooling off",
        "until": None,
        "after": "P2D",
        "event": None,
        "timeout": None,
        "on_timeout": None,
    }
    assert call(held, "add_wait", sent("add_wait", wait))["ok"]
    assert "cool_off" not in [t["id"] for _, t in tools._tasks(held.doc)]
    got = call(held, "get_task", {"task_id": "cool_off"})
    assert got["data"] == {"id": "cool_off", "name": "Cooling off", "wait": {"after": "P2D"}}
    added = call(held, "add_task", sent("add_task", {**ARGS["add_task"], "before": "cool_off"}))
    assert added["ok"], added
    assert ids(held.doc, "bd_loi")[1:3] == ["bd_check_loi", "cool_off"]
    removed = call(held, "remove_task", sent("remove_task", {"task_id": "cool_off"}))
    assert removed["ok"], removed
    assert "cool_off" not in ids(held.doc, "bd_loi")


def test_list_tools_and_a_lookup_field(held: SimpleNamespace) -> None:
    """S3-56: the agent defines a list's columns and fields that pick from it; never its rows."""
    assert call(held, "add_list", ARGS["add_list"])["summary"] == "Added list: Cost centres"
    assert held.doc["lists"] == [CC_LIST]
    assert call(held, "add_list", ARGS["add_list"])["ok"] is False  # already there
    base = ARGS["add_field"]
    lookup = {
        "source": {"list": "cost_centres"},
        "show": ["name"],
        "fills": [],
        "allow_self": False,
    }
    picked = call(
        held,
        "add_field",
        {
            **base,
            "key": "cost_centre",
            "type": "lookup",
            "label": "Cost centre",
            "options": [],
            "lookup": lookup,
        },
    )
    assert picked["ok"] is True, picked
    field = held.doc["fields"]["cost_centre"]
    assert (field["source"], field["show"]) == ({"list": "cost_centres"}, ["name"])
    assert "fills" not in field and "allow_self" not in field  # empty: not written
    city = {**base, "key": "cc_city", "type": "select", "label": "City", "options": []}
    city["options_from"] = {"list": "cost_centres", "label": "name"}
    assert call(held, "add_field", city)["ok"] is True
    assert held.doc["fields"]["cc_city"]["options_from"] == {
        "list": "cost_centres",
        "label": "name",
    }
    assert call(held, "update_list", ARGS["update_list"])["summary"] == "Changed list: Cost centers"
    assert call(held, "update_list", {**ARGS["update_list"], "key": "nope"})["ok"] is False
    assert tools.overview(held.doc)["lists"][0]["label"] == "Cost centers"
    bad = {**base, "key": "bad_pick", "type": "lookup", "label": "Bad", "options": []}
    for wrong, why in (
        ({**lookup, "fill": []}, "unknown keys ['fill']"),  # a typo isn't dropped silently
        ({**lookup, "source": "cost_centres"}, "source is malformed"),
        ({**lookup, "fills": [{"to": "city"}]}, "fills is malformed: [0].from: Field required"),
        # what is wrong with the flow source it is, not with the list source it isn't
        ({**lookup, "source": {"flow": "f", "status": ["opne"]}}, "malformed: status[0]: Input"),
        ({**lookup, "allow_self": "no"}, "allow_self is malformed"),  # not written as text
    ):
        refused = call(held, "add_field", {**bad, "lookup": wrong})
        assert refused["ok"] is False and why in refused["summary"], refused
    city_bad = {**city, "key": "cc_bad", "options_from": {"list": "cost_centres"}}
    assert "options_from is malformed" in call(held, "add_field", city_bad)["summary"]
    assert "bad_pick" not in held.doc["fields"] and "cc_bad" not in held.doc["fields"]


def test_event_tools_and_a_wait_for_an_event(held: SimpleNamespace) -> None:
    """Issue 244: add, update and remove an event; a wait for it, whichever comes first with its
    timeout; the event can't go while the wait uses it."""
    _with_contract_end(held)  # the vendor flow's `title`, a text field
    added = call(held, "add_event", sent("add_event", EVENT))
    assert added["ok"], added
    assert held.doc["events"] == [EVENT]
    assert call(held, "add_event", sent("add_event", EVENT))["ok"] is False  # already there
    assert call(held, "update_event", ARGS["update_event"])["ok"]
    assert held.doc["events"][0]["label"] == "Signed"
    wait = {
        "flow": "store_launch",
        "stage": "bd_loi",
        "before": "bd_send_legal",
        "into": None,
        "id": "landlord",
        "name": "Landlord signs",
        "until": None,
        "after": None,
        "event": "landlord_signed",
        "timeout": "P14D",
        "on_timeout": "remind",
    }
    result = call(held, "add_wait", sent("add_wait", wait))
    assert result["ok"], result
    assert stage(held.doc, "bd_loi")["tasks"][1]["wait"] == {
        "event": "landlord_signed",
        "timeout": "P14D",
        "on_timeout": "remind",
    }
    refused = call(held, "remove_event", ARGS["remove_event"])
    assert refused["ok"] is False and "wait landlord" in str(refused)
    assert call(held, "remove_task", sent("remove_task", {"task_id": "landlord"}))["ok"]
    assert call(held, "remove_event", ARGS["remove_event"])["ok"]
    assert held.doc["events"] == []
    both = call(held, "add_wait", sent("add_wait", {**wait, "after": "P1D"}))
    assert both["ok"] is False and "exactly one" in str(both)


def test_the_task_tools_find_a_cleanup_step(held: SimpleNamespace) -> None:
    """Issue 524: documents, a deadline, buttons, an approval and a condition go on a clean-up step
    by its id, and stay when `set_cleanup` sets the steps again."""

    def ok(tool: str, args: Doc) -> Doc:
        result = call(held, tool, sent(tool, args))
        assert result["ok"], (tool, result)
        return result

    def cleanup() -> list[Doc]:
        return stage(held.doc, "bd_loi")["cleanup"]

    at = {"flow": "store_launch", "stage": "bd_loi"}
    ok("set_cleanup", {**at, "steps": [REFUND_STEP]})
    me = {"task_id": "refund_deposit"}
    slot = {**SLOT, "required": True, "key": "refund_receipt", "label": "Refund receipt"}
    ok("add_document_slot", {**me, **slot})
    ok("set_sla", {**me, "on": "task", "sla": {"due": "P7D"}})
    ok("set_skip_if", {**me, "condition": BIG})
    chain = [{"department": "management", "level": 1, "mode": "one", "of": 1, "k": 1}]
    approval = {"send_back_to": [], "reject_reasons": [], "on_reject": "reject_case"}
    rejects = {**me, "chain": chain, **approval, "allow_reject": True}
    no = call(held, "set_approval_chain", sent("set_approval_chain", rejects))
    assert no["ok"] is False and "allow_reject: false" in str(no)
    ok("set_approval_chain", {**rejects, "allow_reject": False})
    assert call(held, "get_task", me)["data"]["form"] == "refund_deposit"
    assert "'cleanup': [{'id': 'refund_deposit'" in str(call(held, "get_overview", {})["data"])
    [step] = cleanup()
    assert (step["form"], step["sla"]["due"], step["skip_if"]) == ("refund_deposit", "P7D", BIG)
    assert step["approval"]["chain"][0]["approver"]["level"] == 1

    # nor is what the tool can't say lost: the fallback of the same field's person (issue 488)
    held.doc["fields"]["site_owner"] = {"type": "user", "label": "Site owner"}
    named = {"from_field": "site_owner"}
    step["performer"] = named | {"fallback": {"department": "management", "level": 1}}
    now = {**REFUND_STEP, "form": "refund_deposit", "performer": named}
    patch = tools.set_cleanup(held.doc, tools.CleanupIn(**at, steps=[now], draft_sha256=READ))
    assert patch[0]["value"] == [step]
    step["performer"] = MANAGER

    ledger = {**REFUND_STEP, "id": "close_ledger", "name": "Close the ledger"}
    ok("set_cleanup", {**at, "steps": [{**REFUND_STEP, "form": "refund_deposit"}, ledger]})
    assert cleanup()[0] == step and cleanup()[1]["id"] == "close_ledger"
    buttons = [
        {"id": "ok", "label": "Closed", "to": None, "comment_required": False},
        {"id": "again", "label": "Not yet", "to": "refund_deposit", "comment_required": True},
    ]
    ok("set_outcomes", {"task_id": "close_ledger", "outcomes": buttons})
    out = {**buttons[1], "to": "@close"}
    ends = {"task_id": "close_ledger", "outcomes": [buttons[0], out]}
    no = call(held, "set_outcomes", sent("set_outcomes", ends))
    assert no["ok"] is False and "can't close the case" in str(no)
    uses = tools._department_uses(held.doc, "management")
    assert "task refund_deposit (performer)" in uses  # it names the step now, not only its stage

    # issue 525: what a step undoes is `set_cleanup`'s to say, and to take back
    done = stage(held.doc, "bd_loi")["tasks"][0]["id"]
    now = {**REFUND_STEP, "form": "refund_deposit"}
    ok("set_cleanup", {**at, "steps": [{**now, "undoes": done}, ledger]})
    assert cleanup()[0] == {**step, "undoes": done}
    no = call(held, "set_cleanup", sent("set_cleanup", {**at, "steps": [{**now, "undoes": "x"}]}))
    assert no["ok"] is False and "has no step 'x'" in str(no)
    ok("set_cleanup", {**at, "steps": [now, ledger]})
    assert cleanup()[0] == step

    # `form: null` takes the form off, and only that
    bare = tools.CleanupIn(**at, steps=[REFUND_STEP, ledger], draft_sha256=READ)
    assert REFUND_STEP["form"] is None
    [cleaned, _] = tools.set_cleanup(held.doc, bare)[0]["value"]
    assert cleaned == {k: v for k, v in step.items() if k != "form"}

    # moved among a stage's own steps, it would run in every case
    before = copy.deepcopy(held.doc)
    for into in (None, {"block": "any", "lane": 0, "branch": None, "otherwise": False}):
        move = {"task_id": "close_ledger", "flow": "store_launch", "stage": "bd_loi"}
        no = call(held, "move_task", sent("move_task", {**move, "before": None, "into": into}))
        assert no["ok"] is False and "set_cleanup" in str(no)
    assert held.doc == before

    ok("remove_task", {"task_id": "close_ledger"})
    assert [t["id"] for t in cleanup()] == ["refund_deposit"]
    ok("remove_task", me)  # the last one: the stage has no clean-up left
    assert "cleanup" not in stage(held.doc, "bd_loi")


def test_set_cleanup_with_no_steps_removes_it() -> None:
    """Issue 247: empty steps drop the stage's cleanup; none there, nothing to do."""
    doc = matrix_retail()
    args = {"flow": "store_launch", "stage": "bd_loi", "draft_sha256": READ}
    patch = tools.set_cleanup(doc, tools.CleanupIn(**args, steps=[]))
    assert patch == []
    stage(doc, "bd_loi")["cleanup"] = [{"id": "x"}]
    patch = tools.set_cleanup(doc, tools.CleanupIn(**args, steps=[]))
    assert [p["op"] for p in patch] == ["remove"] and patch[0]["path"].endswith("/cleanup")


def test_set_regions_lists_the_fields_a_change_breaks_and_empty_turns_them_off(
    held: SimpleNamespace,
) -> None:
    """Issue 256: a region_from field's options must be the region keys; set_regions names a
    field the change would break, and [] removes `org.regions` again."""
    regions = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    assert call(held, "set_regions", sent("set_regions", {"regions": regions}))["ok"]
    held.doc["fields"]["site_region"] = {
        "type": "select",
        "label": "Region",
        "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
    }
    review = task(held.doc, "bd_review_draft")
    review["approval"] = {
        "chain": [{"approver": {"department": "legal", "level": 2, "region_from": "site_region"}}]
    }
    only_west = {"regions": regions[:1]}
    explained = tools.explain_regions(held.doc, tools.Regions(**sent("set_regions", only_west)))
    assert explained == "breaks region_from field(s) site_region: set their options to the keys"
    same = tools.explain_regions(
        held.doc, tools.Regions(**sent("set_regions", {"regions": regions}))
    )
    assert same == ""
    del review["approval"]
    off = call(held, "set_regions", sent("set_regions", {"regions": []}))
    assert off["ok"] and "regions" not in held.doc["org"]
    dup = call(held, "set_regions", sent("set_regions", {"regions": [regions[0], regions[0]]}))
    assert dup["ok"] is False


def test_set_calendar_sets_the_working_week(held: SimpleNamespace) -> None:
    """Issue 257: `org.calendar`, the region field kept only when given; an unknown field or
    zone is refused."""
    assert call(held, "set_calendar", sent("set_calendar", CALENDAR))["ok"]
    want = {"timezone": "Asia/Kolkata", "weekly_off": ["sat", "sun"]}
    assert held.doc["org"]["calendar"] == want
    ends = {"day_end": "18:00", "date_on_day_off": "previous"}  # issue 515
    assert call(held, "set_calendar", sent("set_calendar", {**CALENDAR, **ends}))["ok"]
    assert held.doc["org"]["calendar"] == {**want, **ends}
    late = {**CALENDAR, "day_end": "24:00"}
    assert call(held, "set_calendar", sent("set_calendar", late))["ok"] is False
    named = {**CALENDAR, "region_field": "nope"}
    assert call(held, "set_calendar", sent("set_calendar", named))["ok"] is False  # not a field
    bad = {**CALENDAR, "timezone": "Mars/Base"}
    assert call(held, "set_calendar", sent("set_calendar", bad))["ok"] is False


def test_a_limit_goes_only_when_no_rule_reads_it(held: SimpleNamespace) -> None:
    """Issue 494: set again it replaces the old one; null takes it away."""
    _with_capex(held)
    limit = {"key": "cfo_above", "label": "CFO approves above", "help": None, "type": "currency",
             "value": 100, "min": None, "max": 500}  # fmt: skip
    assert call(held, "set_limit", sent("set_limit", limit))["ok"]
    above = {"sum": "capex", "op": "gt", "value": {"limit": "cfo_above"}}
    skip = {"task_id": "fc_send", "condition": above}

    def holds(amount: int, **values: Any) -> bool:
        rows = {"capex": [{"label": "a", "amount": amount}]}
        rule = call(held, "test_condition", {"condition": above, "values": rows | values})
        assert rule["ok"], rule
        return bool(rule["data"]["result"])

    assert (holds(150), holds(50)) == (True, False)
    assert holds(150, zm_limit__cfo_above=200) is False  # a case that started with another
    other = above | {"value": {"limit": "nope"}}
    unknown = call(held, "test_condition", {"condition": other, "values": {}})
    assert unknown["ok"] is False and "No limit 'nope'" in str(unknown)
    done = call(held, "set_skip_if", sent("set_skip_if", skip))
    if done["ok"]:  # the template's step comes after the field
        gone = call(held, "set_limit", sent("set_limit", limit | {"value": None}))
        assert gone["ok"] is False and "unknown limit 'cfo_above'" in str(gone)
        assert call(held, "set_skip_if", sent("set_skip_if", skip | {"condition": None}))["ok"]
    assert call(held, "set_limit", sent("set_limit", limit | {"value": None}))["ok"]
    assert held.doc.get("limits") == {}
    gone = call(held, "set_limit", sent("set_limit", limit | {"value": None}))
    assert gone["ok"] is False and "No limit 'cfo_above'" in str(gone)


def test_set_locale_takes_iso_codes_only(held: SimpleNamespace) -> None:
    """Currency, number format and country are the client's, set on demand; a name instead of
    a code is refused and the draft keeps what it had."""
    uk = {"currency": "GBP", "number_format": "en-GB", "country": "GB"}
    assert call(held, "set_locale", sent("set_locale", uk))["ok"]
    assert held.doc["org"]["locale"] == uk
    for bad in ({**uk, "currency": "pounds"}, {**uk, "country": "United Kingdom"}):
        assert call(held, "set_locale", sent("set_locale", bad))["ok"] is False
    assert held.doc["org"]["locale"] == uk


# --- rules: skip_if, routes, test_condition (#214) -----------------------------------------------


def _with_capex(held: SimpleNamespace) -> None:
    """A line_items field on the start form."""
    held.doc["fields"]["capex"] = {"type": "line_items", "label": "Capex"}
    start = held.doc["flows"][0]["start"]["form"]
    held.doc["forms"][start]["sections"][0]["rows"].append([{"field": "capex"}])


def test_set_skip_if_takes_a_total_is_checked_and_clears(held: SimpleNamespace) -> None:
    _with_capex(held)
    rule = {"not": {"sum": "capex", "op": "gte", "value": 1000000}}
    args = {"task_id": "nso_comms", "condition": rule}
    done = call(held, "set_skip_if", sent("set_skip_if", args))
    assert done["ok"], done
    assert task(held.doc, "nso_comms")["skip_if"] == rule
    for bad in ({}, {"legacy": "true"}, {"field": "nope", "op": "is_set"}):
        refused(held, "set_skip_if", {"task_id": "nso_comms", "condition": bad})
    cleared = call(
        held, "set_skip_if", sent("set_skip_if", {"task_id": "nso_comms", "condition": None})
    )
    assert cleared["summary"] == "Skip rule of Float launch communications: none"
    assert "skip_if" not in task(held.doc, "nso_comms")


def test_a_route_on_a_task_with_decision_buttons_names_its_button(held: SimpleNamespace) -> None:
    """Issue 496: a route follows one button; neither tool leaves one that follows none."""
    route = {"when": BIG, "to": "legal_change_request", "label": "x"}
    verdict = {"task_id": "legal_dd_verdict"}
    for bad in (route, {**route, "outcome": None}, {**route, "outcome": "maybe"}):
        said = refused(held, "set_routes", {**verdict, "routes": [bad]})
        assert "decision buttons" in said and "`outcome`" in said and "positive, negative" in said
    scoped = {**route, "outcome": "positive"}
    done = call(held, "set_routes", sent("set_routes", {**verdict, "routes": [scoped]}))
    assert done["ok"], done
    assert task(held.doc, "legal_dd_verdict")["route"] == [scoped]
    said = tools.sandbox.explain(held.doc, "store_launch")
    assert "[Positive] if " in said and "[Positive] otherwise goes to Save agreement" in said
    assert "[Negative] goes to" in said
    # a button a route follows can't go, another can
    keep = {"label": "V", "to": None, "comment_required": False}
    gone = {**verdict, "outcomes": [{"id": "negative", **keep}]}
    assert "none of these buttons" in refused(held, "set_outcomes", gone)
    assert "none of these buttons" in refused(held, "set_outcomes", {**verdict, "outcomes": []})
    left = {**verdict, "outcomes": [{"id": "positive", **keep}]}
    assert call(held, "set_outcomes", sent("set_outcomes", left))["ok"]

    said = refused(held, "set_routes", {"task_id": "legal_licensing", "routes": [scoped]})
    assert "no decision buttons" in said and "set_outcomes" in said
    button = {"id": "ok", "label": "OK", "to": None, "comment_required": False}
    said = refused(held, "set_outcomes", {"task_id": "legal_licensing", "outcomes": [button]})
    assert "has routes" in said and "set_routes" in said
    none = {"task_id": "legal_licensing", "routes": []}
    assert call(held, "set_routes", sent("set_routes", none))["ok"]
    assert "route" not in task(held.doc, "legal_licensing")
    buttons = {"task_id": "legal_licensing", "outcomes": [button]}
    assert call(held, "set_outcomes", sent("set_outcomes", buttons))["ok"]


def test_a_route_can_reject_the_case_with_a_status(held: SimpleNamespace) -> None:
    """Issue 495: a route takes a button's endings; one that sets no status stores no key."""
    held.doc["flows"][0]["statuses"] = [{"key": "small", "label": "Too small"}]
    low = {"when": BIG, "to": "@reject", "label": "Too small", "sets_status": "small"}
    over = {"when": BIG, "to": "@end", "label": "Enough"}
    routes = {"task_id": "legal_licensing", "routes": [low, over]}
    assert call(held, "set_routes", sent("set_routes", routes))["ok"]
    assert task(held.doc, "legal_licensing")["route"] == [low, over]
    said = tools.sandbox.explain(held.doc, "store_launch")
    assert ": rejects the case" in said and ": ends the stage" in said


def test_renumbering_and_uses_read_levels_in_any_rule(held: SimpleNamespace) -> None:
    """A skip rule over fields has no level (it was read as if each had), a nested one does."""
    at = {"initiator_at_least": {"department": "legal", "level": 1}}
    task(held.doc, "nso_comms")["skip_if"] = BIG
    task(held.doc, "nso_readiness")["skip_if"] = {"any": [BIG, {"not": at}]}
    task(held.doc, "legal_licensing")["route"][0]["when"] = copy.deepcopy(at)
    uses = tools._department_uses(held.doc, "legal", 1)
    assert "skip rule of nso_readiness" in uses and "route of legal_licensing" in uses
    assert "skip rule of nso_comms" not in uses
    tools._renumber(held.doc, "legal", {1: 2, 2: 1})
    moved = {"initiator_at_least": {"department": "legal", "level": 2}}
    assert task(held.doc, "nso_readiness")["skip_if"] == {"any": [BIG, {"not": moved}]}
    assert task(held.doc, "legal_licensing")["route"][0]["when"] == moved


def test_test_condition_answers_each_leaf_and_refuses_what_cant_be_a_rule(
    held: SimpleNamespace,
) -> None:
    _with_capex(held)
    total = {"sum": "capex", "op": "gt", "value": 100}
    rows = {"count": "capex", "op": "gte", "value": 2}

    def tried(condition: Doc, **values: Any) -> Doc:
        return call(held, "test_condition", {"condition": condition, "values": values})

    filled = [{"label": "a", "amount": 60}, {"label": "b", "amount": 50}]
    assert tried({"all": [total, rows]}, capex=filled)["data"] == {
        "result": True,
        "reason": "the total of Capex is more than 100: yes;"
        " the number of rows in Capex is at least 2: yes",
    }
    assert tried({"field": "capex", "op": "is_set"}, capex=filled)["data"]["result"]  # issue 492
    unset = tried(total)
    assert unset["data"] == {
        "result": False,
        "reason": "the total of Capex is more than 100: no (capex not filled)",
    }
    for condition, values, why in (
        ({"field": "nope", "op": "is_set"}, {}, "No field 'nope'"),
        ({"field": "site_name", "op": "gt", "value": 1}, {}, "doesn't suit a text field"),
        ({"sum": "site_name", "op": "gt", "value": 1}, {}, "takes a line_items field"),
        ({"field": "capex", "op": "gt", "value": 1}, {}, "is_empty, or {sum} or {count}"),
        ({**total, "value": "a lot"}, {}, "ot a rule"),
        ({"legacy": "a > 1"}, {}, "legacy"),
        ({"field": "site_name", "op": "contains", "value": "x"}, {"site_name": 5}, "don't fit"),
        # a value no form could hold, or a misspelled field, isn't a quiet "no"
        (total, {"capex": 9000000}, 'array\' (a list of rows: [{"label": "a", "amount": 1}])'),
        (total, {"capex": [{"label": "a", "amount": "9000000"}]}, "rule: capex/0/amount"),
        (total, {"capx": filled}, "no field 'capx'"),
        ({**total, "value": {"field": "site_name"}}, {}, "'site_name' is a text field"),
    ):
        said = tried(condition, **values)
        assert said["ok"] is False and why in said["summary"], said
    # issue 493: a person by their place in the org, in a field or as who did a step
    held.doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    legal = {"department": "legal", "level": 1, "or_above": True}
    for who, key in (({"field": "owner"}, "owner"), ({"did": "fc_send"}, "fc_send")):
        rule = {"person": who, "is": legal}
        assert tried(rule, **{key: {"department": "legal", "level": 1}})["data"]["result"] is True
        assert tried(rule, **{key: {"department": "bd", "level": 1}})["data"]["result"] is False
        assert tried(rule)["data"]["result"] is False
    # issue 497: today is the client's, and the answer says which day it was read as
    held.doc["fields"]["expiry"] = {"type": "date", "label": "Licence expiry"}
    held.doc["org"]["calendar"] = {"timezone": "Pacific/Kiritimati"}
    today = today_in("Pacific/Kiritimati")
    due = {"field": "expiry", "op": "before", "value": "P30D"}
    for away, holds in ((29, True), (30, False)):
        day = (today + timedelta(days=away)).isoformat()
        said = tried(due, expiry=day)["data"]
        assert said == {
            "result": holds,
            "reason": f"Licence expiry before today + 30 days: {'yes' if holds else 'no'}",
            "today": today.isoformat(),
        }
    assert "`today` or an offset" in tried({**due, "value": "soon"}, expiry=day)["summary"]
    # issue 491: two choices are compared when their options are the same
    pick = {"type": "select", "options": [{"id": i, "label": i} for i in ("fixed", "share")]}
    held.doc["fields"]["model"] = {**pick, "label": "Rent model"}
    held.doc["fields"]["loi_model"] = {**pick, "label": "LOI rent model"}
    changed = {"field": "model", "op": "ne", "value": {"field": "loi_model"}}
    assert tried(changed, model="fixed", loi_model="share")["data"] == {
        "result": True,
        "reason": "Rent model is not LOI rent model: yes",
    }
    assert tried(changed, model="fixed", loi_model="fixed")["data"]["result"] is False
    assert tried(changed, model="fixed")["data"]["result"] is False
    held.doc["fields"]["loi_model"]["options"] = pick["options"][:1]
    said = tried(changed, model="fixed", loi_model="fixed")
    assert said["ok"] is False and (
        "lacks share" in said["summary"] or "has share, which" in said["summary"]
    ), said
    sample = {"legal_dd_verdict_outcome": "approve", "initiator_groups": ["bd__L1"], "capex": None}
    assert tried(rows, **sample)["data"]["result"] is False  # null: not filled


CARPET_AREA = {
    "key": "carpet_sqft",
    "type": "number",
    "label": "Carpet area",
    "required": True,
    "options": [],
    "template_rows": [],
    "seed_from": "",
    "default_from": None,
    "formula": "",
    "help": "",
    "unit": "sq_ft",
    "validate": {"min": 200, "max": 5000},
    "visible_if": None,
    "required_if": None,
    "lookup": None,
    "options_from": None,
    "pick_from": None,
}


@pytest.mark.parametrize(
    ("key", "whose", "other"),
    [
        ("empty", "the engine uses itself", "empty_value"),
        ("stage", "the engine uses itself", "stage_value"),
        ("sum", "the engine uses itself", "sum_value"),
        ("legal_result", "for stage 'legal'", "legal_result_value"),
        ("m_legal", "for stage 'legal'", "m_legal_value"),
        (
            "legal_dd_verdict_outcome",
            "for step 'legal_dd_verdict'",
            "legal_dd_verdict_outcome_value",
        ),
    ],
)
def test_a_reserved_field_key_is_refused_with_another(
    held: SimpleNamespace, key: str, whose: str, other: str
) -> None:
    """Issue 485: when the field is made, not once a rule reads it."""
    field = {**ADD_FIELD, "key": key}
    before = copy.deepcopy(held.doc)
    refused = call(held, "add_field", sent("add_field", field))
    assert refused["ok"] is False and held.doc == before
    assert whose in refused["summary"] and f"e.g. '{other}'" in refused["summary"], refused
    refused = call(held, "apply_batch", batch([{"tool": "add_field", "args": field}]))
    assert refused["ok"] is False and f"e.g. '{other}'" in refused["summary"]
    assert call(held, "add_field", sent("add_field", {**field, "key": other}))["ok"]


def test_a_key_that_would_reserve_a_fields_name_is_refused(held: SimpleNamespace) -> None:
    """Issue 485: a stage or step made after the field can take its name too."""
    for key in ("handover_result", "handover_stage_result", "handover_accept_comment"):
        assert call(held, "add_field", sent("add_field", {**ADD_FIELD, "key": key}))["ok"]
    stage_ = ARGS["add_stage"]
    refused = call(held, "add_stage", stage_)
    assert refused["ok"] is False
    assert "'handover_accept' can't be the key of a step" in refused["summary"]
    assert "e.g. 'handover_accept_step'" in refused["summary"], refused
    step = {**stage_["tasks"][0], "id": "handover_accept_step"}
    refused = call(held, "add_stage", {**stage_, "tasks": [step]})
    assert "'handover' can't be the key of a stage" in refused["summary"]
    assert "e.g. 'handover_stage2'" in refused["summary"], refused  # the first is a field's too
    assert call(held, "add_stage", {**stage_, "key": "handover_stage2", "tasks": [step]})["ok"]


def test_a_suggested_key_is_free_in_every_name_it_gives(held: SimpleNamespace) -> None:
    """Greptile on #651."""
    for key in ("m_handover", "handover_stage_result"):
        assert call(held, "add_field", sent("add_field", {**ADD_FIELD, "key": key}))["ok"]
    refused = call(held, "add_stage", ARGS["add_stage"])
    assert "e.g. 'handover_stage2'" in refused["summary"], refused


def test_a_reserved_name_is_refused_though_another_part_of_the_draft_is_broken(
    held: SimpleNamespace,
) -> None:
    """Greptile on #651: once that part is fixed, the field would be there already."""
    task(held.doc, "bd_upload_loi")["sla"] = {"due": 5}
    for key in ("empty", "sum"):
        refused = call(held, "add_field", sent("add_field", {**ADD_FIELD, "key": key}))
        assert refused["ok"] is False and f"e.g. '{key}_value'" in refused["summary"], refused


def rent_table(*outputs: str) -> Doc:
    columns = [{"key": o, "label": o, "type": "text", "options": None} for o in outputs]
    return {"label": "Rent", "inputs": [], "outputs": columns, "rows": []}


def test_a_suggested_key_is_never_a_rule_table_the_draft_has() -> None:
    """`set_rule_table` replaces the whole table of that key."""
    before: Doc = {"fields": {"rent__level": {"type": "text", "label": "Level"}}, "flows": []}
    before["rules"] = {"rent_table": rent_table("else_out")}
    after = {**before, "rules": {**before["rules"], "rent": rent_table("level")}}
    with pytest.raises(drafts.Conflict, match="e.g. 'rent_table2'"):
        tools._no_reserved(before, after)


def test_an_output_added_to_a_rule_table_is_the_one_to_rename() -> None:
    before: Doc = {"fields": {"rent__note": {"type": "text", "label": "Note"}}, "flows": []}
    before["rules"] = {"rent": rent_table("level", "note_value")}
    after = {**before, "rules": {"rent": rent_table("level", "note_value", "note")}}
    with pytest.raises(drafts.Conflict) as e:
        tools._no_reserved(before, after)
    assert "'note' can't be an output of the rule table 'rent'" in str(e.value.detail)
    assert "e.g. 'note_value2'" in str(e.value.detail)
    # however long the table's own key is
    table = "rent_of_each_shop_by_city_and_size"
    before = {"fields": {f"{table}__n": {"type": "text", "label": "N"}}, "flows": []}
    before["rules"] = {table: rent_table("level")}
    with pytest.raises(drafts.Conflict, match="e.g. 'n_value'"):
        tools._no_reserved(before, {**before, "rules": {table: rent_table("level", "n")}})


def test_a_line_items_fields_total_and_count_are_taken_names() -> None:
    """Whichever comes first; a draft that has both keeps them."""

    def doc(**types: str) -> Doc:
        return {"fields": {k: {"type": t, "label": k} for k, t in types.items()}, "flows": []}

    rows, both = doc(spend="line_items"), doc(spend="line_items", spend_sum="number")
    with pytest.raises(drafts.Conflict, match="for line-items field 'spend'.*'spend_sum_value'"):
        tools._no_reserved(rows, both)
    with pytest.raises(drafts.Conflict, match="'spend' can't be the key of a line-items field.*"
                       "e.g. 'spend_items'"):  # fmt: skip
        tools._no_reserved(doc(spend_sum="number"), both)
    long = "spend_on_the_fit_out_of_each_new_shop"
    with pytest.raises(drafts.Conflict) as e:
        tools._no_reserved(doc(**{f"{long}_sum": "number"}),
                           doc(**{long: "line_items", f"{long}_sum": "number"}))  # fmt: skip
    other = str(e.value.detail).rpartition("e.g. '")[2].rstrip("'")
    assert other.endswith("_items") and FIELD_KEY.fullmatch(other)
    tools._no_reserved(both, {**both, "flows": [{}]})
    tools._no_reserved(rows, doc(spend="line_items", spend_total="number"))


def test_a_drafts_reserved_names_are_the_validators() -> None:
    wf = matrix_retail()
    assert tools._engine_names(wf) == engine_names(WorkflowV1.model_validate(upgrade(wf)))


def test_a_draft_that_has_a_reserved_name_already_keeps_it(held: SimpleNamespace) -> None:
    """Issue 485: no rule reads it, so it does no harm; a hidden one stands in nothing's way."""
    text_field = {"type": "text", "label": "Finding"}
    held.doc["fields"]["legal_result"] = dict(text_field)
    assert call(held, "add_field", ARGS["add_field"])["ok"]
    changed = {**ARGS["update_field"], "key": "legal_result", "label": "Legal finding"}
    assert call(held, "update_field", changed)["ok"]
    held.doc["fields"]["handover_result"] = {**text_field, "hidden": True}
    assert call(held, "add_stage", ARGS["add_stage"])["ok"]


def test_add_field_takes_a_unit_and_says_it(held: SimpleNamespace) -> None:
    """Issue 339: "add carpet area in sq ft, between 200 and 5,000" is a number with a unit, its
    label without one; the change's words say the unit."""
    result = call(held, "add_field", sent("add_field", CARPET_AREA))
    assert result["ok"], result
    assert result["summary"] == "Added: Carpet area (unit: sq ft)"
    assert held.doc["fields"]["carpet_sqft"] == {
        "type": "number",
        "label": "Carpet area",
        "required": True,
        "unit": "sq_ft",
        "validate": {"min": 200, "max": 5000},
    }
    plain = {**CARPET_AREA, "key": "staff", "label": "Staff", "unit": "", "validate": None}
    assert call(held, "add_field", sent("add_field", plain))["summary"] == "Added: Staff"
    assert "unit" not in held.doc["fields"]["staff"]  # "" = none: never stored empty


def test_update_field_sets_and_clears_a_unit(held: SimpleNamespace) -> None:
    """Issue 339: the template's "Carpet area (sq ft)" becomes a label and a unit, then none."""
    args = {**ARGS["update_field"], "key": "carpet_area", "label": "Carpet area"}
    result = call(held, "update_field", {**args, "unit": "sq_ft"})
    assert result["ok"], result
    assert result["summary"] == (
        "Updated field: carpet_area (unit: sq ft)"
        " (its new label shows in: case_fields block on page 'site')"
    )
    assert held.doc["fields"]["carpet_area"]["unit"] == "sq_ft"
    assert call(held, "update_field", {**args, "unit": ""})["summary"] == (
        "Updated field: carpet_area"
    )
    assert "unit" not in held.doc["fields"]["carpet_area"]


def test_a_unit_on_a_text_field_or_off_the_list_is_refused(held: SimpleNamespace) -> None:
    text = {**CARPET_AREA, "key": "gst_no", "type": "text", "label": "GST no", "validate": None}
    refused = call(held, "add_field", sent("add_field", text))
    assert refused["ok"] is False
    assert refused["errors"] == [
        {
            "path": "fields.gst_no.unit",
            "message": "'gst_no' is a text field: only a number or computed field takes a unit",
        }
    ]
    odd = call(held, "add_field", sent("add_field", {**CARPET_AREA, "unit": "hectare"}))
    assert odd["ok"] is False
    assert "carpet_sqft" not in held.doc["fields"]


def test_list_field_types_lists_the_units(held: SimpleNamespace) -> None:
    """Issue 339: what a measured number may take, each with how it reads."""
    data = call(held, "list_field_types", {})["data"]
    assert [u["unit"] for u in data["units"]] == list(get_args(Unit))
    assert {"unit": "sq_ft", "reads": "sq ft"} in data["units"]
    assert data["units_for"] == ["number", "computed"]


# --- #354: proof records --------------------------------------------------------------------------


def fake_sandbox(monkeypatch: pytest.MonkeyPatch, trace: sandbox.Trace) -> list[Any]:
    """`simulate_case` with a sandbox that answers `trace` and records the scripts it ran."""
    ran: list[Any] = []

    class Engine:
        async def aclose(self) -> None:
            pass

    async def simulate(_e: Any, _s: str, _w: Any, _r: Any, flow: str, script: Any) -> Any:
        ran.append((flow, script.model_dump()))
        return trace

    monkeypatch.setattr(sandbox, "client", lambda *_a, **_k: Engine())
    monkeypatch.setattr(sandbox, "simulate", simulate)
    return ran


COMPLETED = sandbox.Trace(
    steps=[], path=[], timers=[], open_tasks=[], case_status="completed", stages={},
    activities=["bd_review_draft"],
)  # fmt: skip


def unproved(held: SimpleNamespace) -> list[str]:
    return [
        g["message"].split()[1]
        for g in call(held, "next_steps", {})["gaps"]
        if g["rule"] == "paths_proved"
    ]


def test_a_simulated_normal_path_is_proved_until_the_next_edit(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sandbox(monkeypatch, COMPLETED)
    normal = "flow:store_launch:normal"
    assert normal in unproved(held)
    script = {"start": {}, "initiator_groups": [], "steps": []}
    result = call(held, "simulate_case", {"flow": "store_launch", "script": script})
    assert result["ok"] and normal in result["data"]["proved"], result
    [check] = held.checks
    assert (check["kind"], check["flow"], check["ok"], check["sha"]) == (
        "simulate", "store_launch", True, sha(held.doc)
    )  # fmt: skip
    assert normal not in unproved(held)
    assert normal not in [g["path"] for g in call(held, "validate_draft", {})["gaps"]]
    # a new word leaves the process as it was, and its proof (issue 735)
    first = held.doc["flows"][0]["stages"][0]["key"]
    renamed = {"flow": "store_launch", "stage": first, "name": "Another name"}
    result = call(held, "update_stage", sent("update_stage", renamed))
    assert result["ok"] and sha(held.doc) != check["sha"], result
    assert normal not in unproved(held)
    # a new field doesn't: what was proved before it doesn't count
    assert call(held, "add_field", sent("add_field", ADD_FIELD))["ok"]
    assert normal in unproved(held)


def test_a_missing_path_comes_with_a_skeleton_that_run_clears_it(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = fake_sandbox(monkeypatch, COMPLETED)
    scripts = {s["id"]: s for s in call(held, "next_steps", {})["scripts"]}
    skeleton = scripts["flow:store_launch:normal"]
    assert skeleton["flow"] == "store_launch" and skeleton["hint"]
    filled = {**skeleton["script"], "start": {k: "x" for k in skeleton["script"]["start"]}}
    assert call(held, "simulate_case", {"flow": skeleton["flow"], "script": filled})["ok"]
    assert ran[0][1]["steps"] == [
        {
            "task": None,
            "values": {},
            "outcome": None,
            "auto": True,
            "advance": None,
            "event": None,
            "broadcast": None,
            "stage": None,
            "control": None,
            "by": None,
        }
    ]
    assert "flow:store_launch:normal" not in {
        s["id"] for s in call(held, "next_steps", {})["scripts"]
    }


def test_watch_event_and_broadcast_paths_have_scripts_and_a_run_proves_them(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 391: `next_steps` offers a skeleton for each; `simulate_case` answers what the
    engine refused and the paths the run proved from the waits that ended and the starts."""
    from ..test_sandbox_unit import eventful

    held.doc = eventful()
    scripts = {s["id"]: s for s in call(held, "next_steps", {})["scripts"]}
    assert {"watch:bud_high", "event:signed", "broadcast:store_launch:fssai:legal"} <= set(scripts)
    trace = COMPLETED.model_copy(
        update={
            "activities": ["signed", "watch__bud_high-start", "zm_bc__fssai__start"],
            "ended": ["signed"],
            "broadcasts": ["fssai:legal"],
            "refused": [sandbox.Refused(step=1, why="nothing waits for vendor_signed")],
        }
    )
    fake_sandbox(monkeypatch, trace)
    skeleton = scripts["event:signed"]
    result = call(held, "simulate_case", {"flow": "store_launch", "script": skeleton["script"]})
    assert result["ok"], result
    assert result["data"]["refused"] == [{"step": 1, "why": "nothing waits for vendor_signed"}]
    assert {"watch:bud_high", "event:signed", "broadcast:store_launch:fssai:legal"} <= set(
        result["data"]["proved"]
    )
    left = {s["id"] for s in call(held, "next_steps", {})["scripts"]}
    assert not {"watch:bud_high", "event:signed", "broadcast:store_launch:fssai:legal"} & left


def test_set_after_says_what_each_trigger_needs_and_what_happens_if_it_cant_be(
    held: SimpleNamespace,
) -> None:
    """Issue 546: a stage that can end rejected is refused until the stage after it says what it
    does then; `if_not_met` stays when it isn't sent, and goes with the last trigger."""

    def after(*entries: Any, **more: Any) -> Doc:
        args = {"flow": "store_launch", "stage": "project", "after": list(entries), **more}
        return call(held, "set_after", sent("set_after", args))

    def project() -> Doc:
        return {k: v for k, v in stage(held.doc, "project").items() if k in ("after", "if_not_met")}

    ends = sent("add_watch", _exit_args("stage"))
    refusal = call(held, "add_watch", ends)
    assert not refusal["ok"] and "pe_budget" in str(refusal["errors"])
    assert "if_not_met" in str(refusal["errors"])
    how = {"reason": "No budget", "sets_status": None}
    assert after("pe_budget", if_not_met=how)["ok"]
    assert project() == {"after": ["pe_budget"], "if_not_met": {"reason": "No budget"}}
    assert call(held, "add_watch", ends)["ok"]
    assert after({"stage": "pe_budget"})["ok"]
    assert project() == {"after": ["pe_budget"], "if_not_met": {"reason": "No budget"}}
    shown = next(
        s
        for s in call(held, "get_overview", {})["data"]["flows"][0]["stages"]
        if s["key"] == "project"
    )
    assert shown["if_not_met"] == {"reason": "No budget"}
    assert after({"stage": "pe_budget", "needs": "ended"}, if_not_met="skip")["ok"]
    assert project()["after"] == [{"stage": "pe_budget", "needs": "ended"}]
    assert "name the step too" in str(after({"stage": "pe_budget", "outcome": "approve"}))
    # the last trigger gone, on a stage that reads nothing of the ones before
    who = {"department": "bd", "level": 1, "or_above": False}
    x = {"id": "x", "name": "X", "performer": who}
    extra = {"key": "extra", "name": "Extra", "department": "bd", "after": ["pe_budget"]}
    extra |= {"if_not_met": "skip", "tasks": [x]}
    held.doc["flows"][0]["stages"].append(extra)
    none = {"flow": "store_launch", "stage": "extra", "after": []}
    assert call(held, "set_after", sent("set_after", none))["ok"]
    assert stage(held.doc, "extra")["after"] == [] and "if_not_met" not in stage(held.doc, "extra")


def test_what_a_reopened_step_does_is_said_on_the_trigger_and_the_approval(
    held: SimpleNamespace,
) -> None:
    """Issue 550: `set_after` takes `if_reopened`; a new chain keeps the approval's."""
    on = {"stage": "pe_budget", "if_reopened": "pause"}
    args = {"flow": "store_launch", "stage": "project", "after": [on]}
    assert call(held, "set_after", sent("set_after", args))["ok"]
    assert stage(held.doc, "project")["after"] == [on]
    chain = ARGS["set_approval_chain"]
    assert call(held, "set_approval_chain", {**chain, "if_reopened": "keep"})["ok"]
    assert call(held, "set_approval_chain", sent("set_approval_chain", chain))["ok"]
    assert task(held.doc, chain["task_id"])["approval"]["if_reopened"] == "keep"


def test_every_way_through_is_listed_until_a_run_takes_it(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 490: a normal case leaves the trigger's "not met" path (AC1); once each listed path
    was simulated, Proof has no gap (AC2)."""
    held.doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "qsr"))
    ref = {"stage": "store_design", "step": "qsr_layout_review", "outcome": "approve"}
    boq = {"id": "boq", "name": "BOQ",
           "performer": {"department": "design", "level": 1, "or_above": False},
           "form": None, "show": []}  # fmt: skip
    drive = {"field": "drive_thru", "op": "is_true"}
    for tool, args in [
        (
            "add_task",
            {"flow": "store_launch", "stage": "store_design", "before": None, "task": boq},
        ),
        (
            "set_after",
            {
                "flow": "store_launch",
                "stage": "capex",
                "after": ["statutory", ref],
                "if_not_met": "start",
            },
        ),
        ("set_skip_if", {"task_id": "qsr_layout_review", "condition": drive}),
    ]:
        result = call(held, tool, sent(tool, args))
        assert result["ok"], result
    started = "capex:store_design:qsr_layout_review:approve"
    trigger = f"trigger:store_launch:{started}"

    def ran(**trace: Any) -> None:
        fake_sandbox(monkeypatch, COMPLETED.model_copy(update=trace))
        script = {"start": {}, "initiator_groups": [], "steps": []}
        assert call(held, "simulate_case", {"flow": "store_launch", "script": script})["ok"]

    ran(ways=["qsr_layout_review_skip:0"], triggers=[f"{started}:open"])
    left = unproved(held)
    assert f"{trigger}:not_met" in left and f"{trigger}:open" not in left
    ran(ways=["qsr_layout_review_skip:1"], triggers=[f"{started}:not_met"])
    assert f"{trigger}:not_met" not in unproved(held)
    for script in call(held, "next_steps", {})["scripts"]:
        [first, *_] = script["script"]["steps"]
        step = sandbox.Traced(
            task=first["task"], name="", groups=[], assignee=None, outcome=first["outcome"]
        )
        ran(steps=[step], case_status="open")
    steps = call(held, "next_steps", {})
    assert steps["scripts"] == [] and unproved(held) == []


def test_a_failed_simulation_is_recorded_and_proves_nothing(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sandbox(monkeypatch, COMPLETED)

    async def refused(*_: Any) -> Any:
        raise BadRequest("'nope' isn't open (step 1); open: nothing")

    monkeypatch.setattr(sandbox, "simulate", refused)
    script = {"start": {}, "initiator_groups": [], "steps": []}
    assert call(held, "simulate_case", {"flow": "store_launch", "script": script})["ok"] is False
    assert [(c["ok"], c["paths"]) for c in held.checks] == [(False, [])]
    assert "flow:store_launch:normal" in unproved(held)


def test_with_no_sandbox_nothing_is_recorded(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "client", lambda *_a, **_k: None)
    script = {"start": {}, "initiator_groups": [], "steps": []}
    result = call(held, "simulate_case", {"flow": "store_launch", "script": script})
    assert result == {"ok": False, "summary": tools.NO_SANDBOX}
    assert held.checks == []


def test_a_proof_names_the_draft_that_ran_even_when_an_edit_lands_between_reads(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#372 review: the sha was read, then the draft read again to compile it; an edit between the
    two made the record claim one draft for a run of another. Here every read is followed by
    another session's edit: the run and its record must still be of the same draft."""
    read_before = drafts.read
    reads: dict[str, str] = {}  # each read's sha -> its flow name

    async def read_then_edited(conn: Any) -> tuple[Doc, str]:
        doc, at = await read_before(conn)
        reads[at] = doc["flows"][0]["name"]
        edited = copy.deepcopy(doc)
        edited["flows"][0]["name"] += " (edited)"
        held.doc = edited  # lands right after this read
        return doc, at

    ran: list[str] = []

    async def simulate(_e: Any, _s: str, workflow: Any, *_a: Any) -> Any:
        ran.append(workflow["flows"][0]["name"])
        return COMPLETED

    fake_sandbox(monkeypatch, COMPLETED)
    monkeypatch.setattr(sandbox, "simulate", simulate)
    monkeypatch.setattr(drafts, "read", read_then_edited)
    script = {"start": {}, "initiator_groups": [], "steps": []}
    assert call(held, "simulate_case", {"flow": "store_launch", "script": script})["ok"]
    [check] = held.checks
    assert [reads[check["sha"]]] == ran  # the record names the very draft that ran
    assert check["sha"] != sha(held.doc)  # and the edit after it isn't proved


# --- #351: a flow's pages and a department's page ---------------------------------------------


def page_errors(doc: Doc) -> list[str]:
    return [g.rule for g in coverage(doc) if g.severity == "error"]


def test_add_flow_brings_its_pages_and_one_undo_takes_them_all(held: SimpleNamespace) -> None:
    undoable(held)
    before = copy.deepcopy(held.doc)
    assert call(held, "add_flow", flow_args())["ok"]
    assert page_errors(held.doc) == []
    vendors, vendor = held.doc["apps"]["pages"][-2:]
    assert vendors == {
        "key": "vendors",
        "layout": "standard",
        "flow": "vendor_onboarding",
        "regions": {
            "main": [
                {
                    "block": "case_table",
                    "props": {
                        "flow": "vendor_onboarding",
                        "columns": ["code", "title", "stage", "status", "open_tasks"],
                        "tabs": [
                            {"kind": "open_cases", "label": "Active"},
                            {"kind": "awaiting_me"},
                            {"kind": "done", "label": "Completed"},
                            {"kind": "rejected", "label": "Rejected"},
                            {"kind": "closed", "label": "Closed"},
                        ],
                        "view": "cards",
                        "subtitle_fields": [],
                    },
                }
            ]
        },
    }
    assert vendor["key"] == "vendor" and vendor["layout"] == "case"
    assert vendor["flow"] == "vendor_onboarding"
    assert vendor["regions"]["header"] == [
        {"block": "case_header", "props": {"title_field": "title", "fields": []}}
    ]
    # the menu: Home, Sites, then Vendors before the department pages
    assert [n["page"] for n in held.doc["apps"]["nav"][:3]] == ["home", "sites", "vendors"]
    assert held.doc["apps"]["nav"][2] == {
        "page": "vendors",
        "label": "Vendors",
        "icon": "truck",  # add_flow's icon for its cases
        "visible_to": ["*"],
    }
    assert len(held.log) == 1  # one change
    assert call(held, "undo_change", {})["ok"]
    assert held.doc == before


def test_the_list_page_takes_the_start_fields_as_columns(held: SimpleNamespace) -> None:
    """Start fields as matrix-retail's Sites: the first text field is the title, the next short
    one a column and the cards' subtitle, the next two the case header's."""
    held.doc["apps"]["pages"] = [
        p for p in held.doc["apps"]["pages"] if p["key"] not in ("sites", "site")
    ]
    held.doc["apps"]["nav"] = [n for n in held.doc["apps"]["nav"] if n["page"] != "sites"]
    result = call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))
    assert result["ok"], result
    by_key = {p["key"]: p for p in held.doc["apps"]["pages"]}
    table = by_key["sites"]["regions"]["main"][0]["props"]
    assert table["columns"] == ["code", "site_name", "city", "stage", "status", "open_tasks"]
    assert "view" not in table  # 10 stages: a table, not cards
    header = by_key["site"]["regions"]["header"][0]["props"]
    assert header == {"title_field": "site_name", "fields": ["city", "store_model"]}
    assert [r for r in by_key["site"]["regions"]] == ["header", "overview", "tasks", "activity"]
    assert page_errors(held.doc) == []


def test_add_object_views_keeps_a_list_page_as_it_is(held: SimpleNamespace) -> None:
    held.doc["apps"]["pages"] = [p for p in held.doc["apps"]["pages"] if p["key"] != "site"]
    sites = json.dumps(page(held.doc, "sites"))
    nav = copy.deepcopy(held.doc["apps"]["nav"])
    result = call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))
    assert result["ok"], result
    assert json.dumps(page(held.doc, "sites")) == sites  # byte-identical
    assert held.doc["apps"]["nav"] == nav
    [added] = [p for p in held.doc["apps"]["pages"] if p["layout"] == "case"]
    assert added["flow"] == "store_launch"
    again = call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))
    assert again["summary"] == "Nothing changed"


def test_a_table_with_an_empty_stages_filter_is_no_list_page(held: SimpleNamespace) -> None:
    """#370: `stages: []` shows no case, so add_object_views still adds a list page."""
    page(held.doc, "sites")["regions"]["main"][0]["props"]["stages"] = []
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    assert any(
        p.get("flow") == "store_launch"
        for p in held.doc["apps"]["pages"]
        if p["layout"] == "standard"
    )


def test_add_object_views_adds_only_a_missing_menu_item(held: SimpleNamespace) -> None:
    held.doc["apps"]["nav"] = [n for n in held.doc["apps"]["nav"] if n["page"] != "sites"]
    pages = copy.deepcopy(held.doc["apps"]["pages"])
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    assert held.doc["apps"]["pages"] == pages
    # the flow's own plural and icon, never a fixed word
    assert held.doc["apps"]["nav"][1] == {
        "page": "sites",
        "label": "Sites",
        "icon": "store",
        "visible_to": ["*"],
    }


def test_import_fragment_of_a_flow_brings_its_pages(held: SimpleNamespace) -> None:
    result = call(held, "import_fragment", ARGS["import_fragment"])
    assert result["ok"], result
    assert "copy" in [f["key"] for f in held.doc["flows"]]
    assert page_errors(held.doc) == []
    # the case label is Site, whose page keys the draft has: the flow's key names them
    assert {p["key"] for p in held.doc["apps"]["pages"] if p.get("flow") == "copy"} == {
        "copy_list",
        "copy_case",
    }
    assert len(held.log) == 1


def test_add_department_page_twice_adds_one_page_and_one_menu_item(held: SimpleNamespace) -> None:
    apps = held.doc["apps"]
    apps["pages"] = [p for p in apps["pages"] if p["key"] != "legal"]
    apps["nav"] = [n for n in apps["nav"] if n["page"] != "legal"]
    first = call(held, "add_department_page", sent("add_department_page", {"key": "legal"}))
    assert first["ok"], first
    second = call(held, "add_department_page", sent("add_department_page", {"key": "legal"}))
    assert second["summary"] == "Nothing changed"
    apps = held.doc["apps"]
    [legal] = [p for p in apps["pages"] if p.get("department") == "legal"]
    assert legal == {
        "key": "legal",
        "layout": "standard",
        "department": "legal",
        "regions": {
            "hero": [
                {
                    "block": "kpi_strip",
                    "props": {
                        "flow": "store_launch",
                        "tiles": [
                            {"kind": "in_stage", "stage": "legal"},
                            {"kind": "awaiting_me"},
                            {"kind": "overdue"},
                        ],
                    },
                }
            ],
            "main": [
                {"block": "task_inbox", "props": {"scope": "team"}},
            ],
            "aside": [{"block": "stage_pipeline", "props": {"flow": "store_launch"}}],
            "below": [  # across the page (issue 731)
                {"block": "case_table", "props": {"flow": "store_launch", "stages": ["legal"]}},
            ],
        },
    }
    assert [n for n in apps["nav"] if n["page"] == "legal"] == [
        {"page": "legal", "label": "Legal", "icon": "scale", "visible_to": ["legal"]}
    ]
    assert not [g for g in coverage(held.doc) if g.rule == "department_page"]


def test_add_department_page_refuses_a_department_without_stages(held: SimpleNamespace) -> None:
    held.doc["org"]["departments"].append(
        {"key": "audit", "name": "Audit", "levels": [{"n": 1, "name": "Auditor"}]}
    )
    result = call(held, "add_department_page", sent("add_department_page", {"key": "audit"}))
    assert result["ok"] is False and "owns no stage" in result["summary"]


def test_the_list_and_case_pages_object_views_adds_never_share_a_key(held: SimpleNamespace) -> None:
    """#371 review: flow `vendor`, case label "Vendor list", a page `vendor_lists` already there:
    the list page falls back to `vendor_list`, which the case page wanted too."""
    from zm_api.agent.tools import object_views

    doc = held.doc
    old = doc["flows"][0]["key"]
    doc["flows"][0] |= {"key": "vendor", "case_label": "Vendor list"}
    pages = [p for p in doc["apps"]["pages"] if p.get("flow") != old and p["key"] != "sites"]
    pages.append({"key": "vendor_lists", "layout": "standard", "regions": {"main": []}})
    doc["apps"]["pages"] = pages
    added = [
        op["value"]["key"] for op in object_views(doc, "vendor") if op["path"] == "/apps/pages/-"
    ]
    assert added == ["vendor_list", "vendor_case"]  # before the fix: vendor_list twice


# --- #352: the brief ------------------------------------------------------------------------------


def brief_item(i: str, state: str = "open", answer: str | None = None) -> Doc:
    return {"id": i, "part": "approvals", "ask": f"Who approves {i}?", "state": state,
            "answer": answer, "refs": [], "people": None}  # fmt: skip


def test_set_brief_upserts_by_id_is_logged_undoable_and_diffed(held: SimpleNamespace) -> None:
    undoable(held)
    held.doc["brief"] = {"items": []}
    before = copy.deepcopy(held.doc)
    first = call(
        held, "set_brief", sent("set_brief", {"items": [brief_item("capex"), brief_item("audit")]})
    )
    assert first["ok"] and first["summary"] == "Brief: capex open, audit open", first
    answered = brief_item("capex", "answered", "The CFO above ₹50 L")
    assert call(held, "set_brief", sent("set_brief", {"items": [answered]}))["ok"]
    assert [(i["id"], i["state"]) for i in held.doc["brief"]["items"]] == [
        ("capex", "answered"),
        ("audit", "open"),
    ]
    assert held.doc["brief"]["items"][0]["answer"] == "The CFO above ₹50 L"
    assert "answer" not in held.doc["brief"]["items"][1]  # null is left out
    assert [c["tool"] for c in held.log] == ["set_brief", "set_brief"]
    read = call(held, "get_brief", {})
    assert read["summary"] == "The brief: 2 items, 1 open (audit)"
    diffed = call(held, "diff_vs_live", {})["data"]["brief"]
    assert diffed == {"added": ["audit", "capex"], "removed": [], "changed": []}
    assert call(held, "undo_change", {})["ok"]
    assert call(held, "undo_change", {})["ok"]
    assert held.doc == before


def test_set_brief_records_a_person_who_holds_several_positions(held: SimpleNamespace) -> None:
    """Issue 528: the owner says one person heads two departments; the cast and preview read it."""
    held.doc["brief"] = {"items": []}
    departments = held.doc["org"]["departments"][:2]
    seats = [
        {"department": d["key"], "level": d["levels"][-1]["n"], "region": None} for d in departments
    ]
    head = {"name": "Head of both", "memberships": seats, "roles": []}
    one = {**brief_item("heads", "answered", "One person heads both"), "part": "actors"}
    assert call(held, "set_brief", sent("set_brief", {"items": [{**one, "people": [head]}]}))["ok"]
    [stored] = held.doc["brief"]["items"]
    assert stored["people"] == [
        {**head, "memberships": [{k: v for k, v in m.items() if v is not None} for m in seats]}
    ]
    assert call(held, "set_brief", sent("set_brief", {"items": [one]}))["ok"]
    assert "people" not in held.doc["brief"]["items"][0]  # replaced as a whole, as before


def test_an_open_brief_item_stops_publish_and_an_answered_one_doesnt(held: SimpleNamespace) -> None:
    stored = {
        k: v for k, v in brief_item("capex").items() if k != "people"
    }  # as set_brief keeps it
    held.doc["brief"] = {"items": [stored]}
    [gap] = [g for g in call(held, "next_steps", {})["gaps"] if g["rule"] == "brief_open"]
    assert (gap["path"], gap["severity"], gap["stops"]) == ("brief.items[0]", "error", "publish")
    assert "'capex'" in gap["message"]
    for state in ("answered", "default", "not_needed"):
        held.doc["brief"]["items"][0]["state"] = state
        assert "brief_open" not in [g["rule"] for g in call(held, "next_steps", {})["gaps"]]


# --- #353: phases -----------------------------------------------------------------------------


def test_next_steps_on_a_blank_draft_with_open_brief_items_is_phase_1_asking_them(
    held: SimpleNamespace,
) -> None:
    from zm_api.templates import load_templates

    held.doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "blank"))
    open_ = [brief_item("who_starts"), brief_item("capex")]
    held.doc["brief"] = {"items": [*open_, brief_item("audit", "not_needed")]}
    steps = call(held, "next_steps", {})
    assert steps["phase"] == 1
    assert steps["ask"] == [{k: i[k] for k in ("id", "part", "ask")} for i in open_]
    assert "work on phase 1, Brief" in steps["summary"]
    assert "ask the owner 2 open questions in one message" in steps["summary"]
    assert [p["name"] for p in steps["phases"]][:2] == ["Brief", "Lifecycle"]
    assert steps["phases"][0]["gaps"] == 2  # how many: `gaps` lists them, once
    assert [g["rule"] for g in steps["gaps"] if g["phase"] == 1] == ["brief_open", "brief_open"]


def test_a_templates_own_brief_stops_going_live_until_the_owner_answers(
    held: SimpleNamespace,
) -> None:
    """Review of #580: the examples ship a filled brief, so nobody was ever asked."""
    held.ctx.client.stage = "rehearsal"
    [gap] = [g for g in call(held, "next_steps", {})["gaps"] if g["rule"] == "brief_example"]
    assert (gap["severity"], gap["stops"], gap["tool"]) == ("warning", "release", "set_brief")
    held.ctx.client.stage = "live"
    assert call(held, "next_steps", {})["phase"] == 1
    own_brief(held)
    assert "brief_example" not in [g["rule"] for g in call(held, "next_steps", {})["gaps"]]


def test_next_steps_for_a_flow_without_its_pages_is_phase_6_naming_add_object_views(
    held: SimpleNamespace,
) -> None:
    own_brief(held)
    apps = held.doc["apps"]
    apps["pages"] = [p for p in apps["pages"] if p["key"] != "sites"]
    apps["nav"] = [n for n in apps["nav"] if n["page"] != "sites"]
    steps = call(held, "next_steps", {})
    assert steps["phase"] == 6 and steps["ask"] == []
    [gap] = [g for g in steps["gaps"] if g["phase"] == 6 and g["severity"] == "error"]
    assert gap["rule"] == "flow_list_page" and "add_object_views" in gap["tool"]
    assert "work on phase 6, Views" in steps["summary"]


@pytest.mark.parametrize("template", ["matrix-retail", "qsr"])
def test_renaming_through_the_tools_keeps_every_proof(held: SimpleNamespace, template: str) -> None:
    """Issue 735: the tools write defaults beside the word they change; that is no change."""
    doc = copy.deepcopy(next(t.workflow for t in load_templates() if t.key == template))
    was, buttons = process.digest(doc), 0
    for step in [t for f in doc["flows"] for s in f["stages"] for t in tasks_in(s["tasks"])]:
        if not step.get("outcomes"):
            continue
        held.doc = copy.deepcopy(doc)
        new = [
            {"to": None, "comment_required": False, "reject_reasons": [], **o, "label": "New"}
            for o in step["outcomes"]
        ]
        args = {"task_id": step["id"], "outcomes": new}
        result = call(held, "set_outcomes", sent("set_outcomes", args))
        assert result["ok"], (step["id"], result)
        assert process.digest(held.doc) == was, step["id"]
        buttons += 1
    for key, field in doc["fields"].items():
        held.doc = copy.deepcopy(doc)
        known = {k: v for k, v in field.items() if k in ARGS["update_field"]}
        args = {**ARGS["update_field"], **known, "key": key, "label": "New"}
        result = call(held, "update_field", sent("update_field", args))
        assert result["ok"], (key, result)
        assert process.digest(held.doc) == was, key
    assert buttons and doc["fields"]


def stopped(held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """What Publish refuses on the draft, by path: its errors, then its checks."""
    from zm_api import checks, publish
    from zm_api.errors import UnprocessableContent

    async def none(*_: Any) -> Any:
        return set()

    monkeypatch.setattr(drafts, "proved", none)
    try:
        publish._compile("held", held.doc, [], {})
        asyncio.run(checks.at_publish(None, held.ctx, held.doc, None))  # type: ignore[arg-type]
    except UnprocessableContent as e:
        return {x.path: x.message for x in e.errors or []} or {"": str(e)}
    return {}


@pytest.mark.usefixtures("real_checks")
@pytest.mark.parametrize("stage", ["rehearsal", "live"])
def test_an_empty_brief_stops_at_phase_1_and_publish_refuses_it(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Issue 539, AC1."""
    quiet(monkeypatch)
    held.ctx.client.stage = stage
    held.doc["brief"] = {"items": []}
    steps = call(held, "next_steps", {})
    assert steps["phase"] == 1 and "work on phase 1, Brief" in steps["summary"]
    assert "checks.brief_empty" in stopped(held, monkeypatch)


@pytest.mark.usefixtures("real_checks")
def test_a_page_naming_a_field_that_doesnt_exist_stops_the_views_phase_and_names_it(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 539, AC3: the draft isn't valid, so nobody can pass it."""
    quiet(monkeypatch)
    held.ctx.client.stage = "rehearsal"
    case = next(p for p in held.doc["apps"]["pages"] if p["layout"] == "case")
    header = next(b for b in case["regions"]["header"] if b["block"] == "case_header")
    header["props"]["title_field"] = "site_nmae"
    steps = call(held, "next_steps", {})
    assert steps["phase"] == 6
    [gap] = [g for g in steps["gaps"] if g["severity"] == "error"]
    assert (gap["rule"], gap["tool"]) == ("page_name", "set_page")
    assert "site_nmae" in gap["message"] and gap["path"].startswith("apps.pages")
    assert "site_nmae" in " ".join(stopped(held, monkeypatch).values())


@pytest.mark.usefixtures("real_checks")
def test_a_passed_check_is_shown_with_its_reason_and_no_tool_passes_one(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from zm_api import checks

    quiet(monkeypatch)
    held.doc["brief"] = {"items": []}
    [empty] = [g for g in call(held, "next_steps", {})["gaps"] if g["rule"] == "brief_empty"]
    by = checks.Pass("Agreed by phone", OWNER, "Asha", datetime.now(UTC))
    [gap] = [g for g in coverage(held.doc) if g.rule == "brief_empty"]
    quiet(monkeypatch, checks.Kept(passes={gap.id: by}))
    [now] = [g for g in call(held, "next_steps", {})["gaps"] if g["rule"] == "brief_empty"]
    assert empty["severity"] == "error" and "passed" not in empty
    assert (now["severity"], now["stops"], now["passed"]) == ("warning", None, "Agreed by phone")
    assert {name for name in tools.TOOLS if "check" in name} == {
        "check_publish",
        "set_matrix_check",  # tunes the draft's matrix advice; a client's `stop` ignores it
        "set_missing_values_check",  # whether a value that may be missing stops Publish (#488)
    }


def quiet(monkeypatch: pytest.MonkeyPatch, kept: Any = None) -> None:
    """The checks as they are, on a client database with only `kept` in it."""
    from zm_api import checks

    monkeypatch.setattr(checks, "load", lambda _conn: asyncio.sleep(0, kept or checks.Kept()))
    monkeypatch.setattr(checks, "SOURCES", ())


def test_with_nothing_stopping_publish_the_phase_is_null(held: SimpleNamespace) -> None:
    held.ctx.client.stage = "rehearsal"
    steps = call(held, "next_steps", {})
    assert steps["phase"] is None and steps["ask"] == []
    assert "work on phase" not in steps["summary"]


@pytest.mark.parametrize(
    ("stage", "severity", "phase"), [("live", "error", 7), ("rehearsal", "warning", None)]
)
def test_a_sandbox_that_cant_check_is_a_proof_gap_as_publish_takes_it(
    held: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    severity: str,
    phase: int | None,
) -> None:
    """Issue 531: it stops a live client's Proof phase; in rehearsal Publish goes on."""
    monkeypatch.setattr(sandbox, "unavailable", lambda: asyncio.sleep(0, sandbox.DOWN))
    own_brief(held)
    held.ctx.client.stage = stage
    steps = call(held, "next_steps", {})
    [gap] = [g for g in steps["gaps"] if g["rule"] == "sandbox_engine"]
    assert gap["phase"] == 7
    assert (gap["severity"], gap["message"]) == (severity, sandbox.DOWN)
    assert steps["phase"] == phase
    assert (steps["gaps"][0]["rule"] == "sandbox_engine") == (severity == "error")  # errors first


def test_check_publish_says_when_the_sandbox_cant_check(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def out(*_: Any, **__: Any) -> Any:
        raise sandbox.Unavailable(sandbox.DOWN)

    monkeypatch.setattr(sandbox, "check_release", out)
    assert call(held, "check_publish", {}) == {"ok": False, "summary": sandbox.DOWN}


@pytest.mark.parametrize(
    ("stage", "severity", "stops", "phase"),
    [("rehearsal", "warning", "release", None), ("live", "error", "publish", 7)],
)
def test_unproved_paths_are_phase_7_beside_their_scripts(
    held: SimpleNamespace, stage: str, severity: str, stops: str, phase: int | None
) -> None:
    """#353 with #354 and issue 539: in rehearsal the proof gaps stop Release only, on a live
    client Publish; `scripts` gives a skeleton for each."""
    own_brief(held)
    held.ctx.client.stage = stage
    steps = call(held, "next_steps", {})
    proof = [g for g in steps["gaps"] if g["phase"] == 7]
    assert (steps["phases"][6]["name"], steps["phases"][6]["gaps"]) == ("Proof", len(proof))
    unproved_ids = {g["message"].split()[1] for g in proof if g["rule"] == "paths_proved"}
    assert "flow:store_launch:normal" in unproved_ids
    assert {(g["severity"], g["stops"]) for g in proof} == {(severity, stops)}
    assert steps["phase"] == phase
    assert {s["id"] for s in steps["scripts"]} == unproved_ids
    assert ("stopping Release" in steps["summary"]) == (stage == "rehearsal")


def test_next_steps_gives_the_first_scripts_and_the_next_ones_once_those_are_proved(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live client's 111 skeletons ran to 70,000 characters on every call."""
    monkeypatch.setattr(tools, "SCRIPTS", 3)
    steps = call(held, "next_steps", {})
    first = [s["id"] for s in steps["scripts"]]
    assert len(first) == 3 < sum(g["rule"] == "paths_proved" for g in steps["gaps"])
    fake_sandbox(monkeypatch, COMPLETED)
    script = {"start": {}, "initiator_groups": [], "steps": []}
    assert call(held, "simulate_case", {"flow": "store_launch", "script": script})["ok"]
    after = [s["id"] for s in call(held, "next_steps", {})["scripts"]]
    assert len(after) == 3 and first[0] not in after and after[-1] not in first


def test_add_object_views_fills_an_empty_case_page_and_heads_a_headless_one(
    held: SimpleNamespace,
) -> None:
    """Issue 350 comment: a case page with no block drew a blank screen. add_object_views used to
    skip any flow with a case page; now it fills an empty one, and puts case_header above the
    blocks of one that has others but no header. Coverage then has no flow_case_page gap."""
    pages = held.doc["apps"]["pages"]
    at = next(i for i, p in enumerate(pages) if p["layout"] == "case")
    pages[at]["regions"] = {"header": [], "tasks": []}
    assert "flow_case_page" in page_errors(held.doc)
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    filled = held.doc["apps"]["pages"][at]
    assert [b["block"] for r in filled["regions"].values() for b in r] == [
        "case_header", "case_fields", "case_tasks", "case_comments",
    ]  # fmt: skip
    assert "flow_case_page" not in page_errors(held.doc)
    # a page with blocks but no header keeps them, under a new case_header
    filled["regions"] = {"header": [], "tasks": [{"block": "case_tasks"}]}
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    regions = held.doc["apps"]["pages"][at]["regions"]
    assert [b["block"] for b in regions["header"]] == ["case_header"]
    assert regions["tasks"] == [{"block": "case_tasks"}]
    assert "case_comments" in {b["block"] for r in regions.values() for b in r}  # issue 539
    assert "flow_case_page" not in page_errors(held.doc)
    again = call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))
    assert again["summary"] == "Nothing changed"


def test_add_object_views_puts_case_comments_on_a_case_page_without_it(
    held: SimpleNamespace,
) -> None:
    """Issue 470: step comments show only in the open step's panel, so a case page without
    case_comments lost them on submit and a mentioned person found no comment. The recipe adds the
    thread at the end of the Activity tab, keeps the blocks there, and adds it only once."""
    pages = held.doc["apps"]["pages"]
    at = next(i for i, p in enumerate(pages) if p["layout"] == "case")
    pages[at]["regions"]["activity"] = [{"block": "case_activity"}]
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    assert held.doc["apps"]["pages"][at]["regions"]["activity"] == [
        {"block": "case_activity"}, {"block": "case_comments"},
    ]  # fmt: skip
    held.doc["apps"]["pages"][at]["regions"].pop("activity")
    assert call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))["ok"]
    assert held.doc["apps"]["pages"][at]["regions"]["activity"] == [{"block": "case_comments"}]
    again = call(held, "add_object_views", sent("add_object_views", {"flow": "store_launch"}))
    assert again["summary"] == "Nothing changed"


@pytest.fixture
def vendors(held: SimpleNamespace) -> SimpleNamespace:
    """A vendor flow beside Store launch, whose sites each pick one."""
    args = ARGS["add_flow"] | {"key": "vendor", "name": "Vendor", "case_label": "Vendor"}
    assert call(held, "add_flow", sent("add_flow", args | {"case_code": "V-{seq:4}"}))["ok"]
    held.doc["fields"]["vendor"] = {
        "type": "lookup", "label": "Vendor", "required": True,
        "source": {"flow": "vendor"}, "show": ["code"],
    }  # fmt: skip
    form = held.doc["flows"][0]["start"]["form"]
    held.doc["forms"][form]["sections"][0]["rows"].append([{"field": "vendor"}])
    return held


def owned_lists(doc: Doc) -> list[tuple[str, Any]]:
    """(page flow, block) of every owned_cases block."""
    return [
        (p["flow"], b)
        for p in doc["apps"]["pages"]
        for blocks in p.get("regions", {}).values()
        for b in blocks
        if b["block"] == "owned_cases"
    ]


SITES = ("vendor", {"block": "owned_cases", "props": {"flow": "store_launch"}})


def belongs(held: SimpleNamespace, field: str | None) -> Doc:
    args = ARGS["update_flow"] | ({} if field is None else {"belongs_to": field})
    return call(held, "update_flow", sent("update_flow", args))


def test_a_flow_belongs_to_another_and_its_page_lists_it(vendors: SimpleNamespace) -> None:
    """Issue 728: update_flow sets it and a rename keeps it; add_object_views places the list on the
    owner's page once; clearing it takes the list away in the same change."""
    assert belongs(vendors, "vendor")["ok"] and owned_lists(vendors.doc) == []
    assert belongs(vendors, None)["ok"]
    assert vendors.doc["flows"][0]["belongs_to"] == {"field": "vendor"}
    assert tools.overview(vendors.doc)["flows"][0]["belongs_to"] == "vendor"
    views = sent("add_object_views", {"flow": "vendor"})
    assert call(vendors, "add_object_views", views)["ok"]
    assert owned_lists(vendors.doc) == [SITES]
    assert call(vendors, "add_object_views", views)["summary"] == "Nothing changed"
    assert belongs(vendors, "vendor")["ok"] and owned_lists(vendors.doc) == [SITES]
    assert belongs(vendors, "")["ok"]
    assert "belongs_to" not in vendors.doc["flows"][0] and owned_lists(vendors.doc) == []


def test_another_block_of_the_flow_isnt_taken_for_its_list(vendors: SimpleNamespace) -> None:
    """A flow_map of the same flow has the same props as the list."""
    assert belongs(vendors, "vendor")["ok"]
    page = next(
        p for p in vendors.doc["apps"]["pages"]
        if p.get("flow") == "vendor" and p["layout"] == "case"
    )  # fmt: skip
    page["regions"]["overview"] = [{"block": "flow_map", "props": {"flow": "store_launch"}}]
    views = sent("add_object_views", {"flow": "vendor"})
    assert call(vendors, "add_object_views", views)["ok"]
    assert owned_lists(vendors.doc) == [SITES]


def test_an_empty_owner_page_is_filled_with_its_list(vendors: SimpleNamespace) -> None:
    assert belongs(vendors, "vendor")["ok"]
    page = next(
        p for p in vendors.doc["apps"]["pages"]
        if p.get("flow") == "vendor" and p["layout"] == "case"
    )  # fmt: skip
    page["regions"] = {}
    views = sent("add_object_views", {"flow": "vendor"})
    assert call(vendors, "add_object_views", views)["ok"]
    assert owned_lists(vendors.doc) == [SITES]


def test_what_belongs_to_needs_cant_go_and_its_lists_go_with_the_flow(
    vendors: SimpleNamespace,
) -> None:
    """Issue 728: the field and the owner's flow are in use; removing the flow that belongs takes
    its list off the owner's page."""
    assert belongs(vendors, "vendor")["ok"]
    views = sent("add_object_views", {"flow": "vendor"})
    assert call(vendors, "add_object_views", views)["ok"]
    field = call(vendors, "remove_field", sent("remove_field", {"key": "vendor"}))
    owner = call(vendors, "remove_flow", sent("remove_flow", {"flow": "vendor"}))
    for refused in (field, owner):
        assert not refused["ok"] and "belongs_to of store_launch" in json.dumps(refused)
    # the template's other pages and KPIs name its flow
    apps = vendors.doc["apps"]
    apps["pages"] = [p for p in apps["pages"] if p.get("flow") == "vendor"]
    apps["nav"] = [n for n in apps["nav"] if n["page"] in [p["key"] for p in apps["pages"]]]
    vendors.doc["kpis"] = []
    assert call(vendors, "remove_flow", sent("remove_flow", {"flow": "store_launch"}))["ok"]
    assert [f["key"] for f in vendors.doc["flows"]] == ["vendor"]
    assert owned_lists(vendors.doc) == []


def test_set_start_rules_refuses_a_rule_that_opens_both_or_neither() -> None:
    from zm_api.errors import UnprocessableContent

    rule = {
        "key": "x",
        "label": "X",
        "step": None,
        "stage": None,
        "who": [{"initiator": True}],
        "admins": True,
        "when": None,
        "while_pending": [],
        "where": None,
        "max_open": None,
    }
    args = {"draft_sha256": "x", "flow": "store_launch", "rules": [rule]}
    with pytest.raises(UnprocessableContent, match="exactly one of step and stage"):
        tools.set_start_rules(matrix_retail(), tools.StartRulesIn.model_validate(args))


def test_the_agent_lets_a_held_up_stage_start_while_a_step_is_pending(
    held: SimpleNamespace,
) -> None:
    """Issue 394, scripted (no paid run): "Design may start before Legal is done if the
    agreement is pending" is a stage rule with `while_pending`; the draft then validates clean
    and explain_flow says it."""
    rule = {
        "key": "design_early",
        "label": "Start Design now",
        "step": None,
        "stage": "design",
        "who": [{"department": "design", "level": 2, "or_above": True}],
        "admins": True,
        "when": None,
        "while_pending": ["legal_agreement"],
        "where": None,
        "max_open": None,
    }
    args = {"flow": "store_launch", "rules": [rule]}
    result = call(held, "set_start_rules", sent("set_start_rules", args))
    assert result["ok"], result
    assert held.doc["flows"][0]["start_rules"] == [
        {
            "key": "design_early",
            "label": "Start Design now",
            "opens": {"stage": "design"},
            "who": [{"department": "design", "level": 2, "or_above": True}],
            "while_pending": ["legal_agreement"],
        }
    ]
    checked = call(held, "validate_draft", {})
    assert checked["ok"] and not checked.get("errors"), checked
    words = call(held, "explain_flow", {"flow": "store_launch"})["data"]
    assert "- Start Design now: starts stage Design before " in words
    assert "only while " in words and " is pending." in words


def test_the_matrix_advice_follows_the_clients_own_thresholds(held: SimpleNamespace) -> None:
    """#388: the owner tunes the advice; back to the defaults removes the setting."""
    route = held.doc["flows"][0]["stages"][0]["tasks"][1]
    route["route"] = [
        {
            "when": {"all": [
                {"field": "store_model", "op": "eq", "value": m},
                {"field": "monthly_rent", "op": op, "value": 200000},
            ]},
            "to": "bd_approve_details",
            "label": f"{m} {op}",
        }
        for m in ("btc_cafe", "kiosk")
        for op in ("lte", "gt")
    ]  # fmt: skip

    def matrix() -> list[Doc]:
        return [
            g for g in call(held, "validate_draft", {})["gaps"] if g["rule"] == "condition_matrix"
        ]

    assert len(matrix()) == 1
    args = {"min_conditions": 5, "min_fields": None, "enabled": True}
    assert call(held, "set_matrix_check", sent("set_matrix_check", args))["ok"]
    assert matrix() == []
    args = {"min_conditions": None, "min_fields": None, "enabled": False}
    assert call(held, "set_matrix_check", sent("set_matrix_check", args))["ok"]
    assert held.doc["checks"] == {"condition_matrix": {"enabled": False}} and matrix() == []
    args = {"min_conditions": None, "min_fields": None, "enabled": True}
    assert call(held, "set_matrix_check", sent("set_matrix_check", args))["ok"]
    assert "checks" not in held.doc and len(matrix()) == 1


# --- #392: a watch that ends the stage or closes the case -------------------------------------


def _exit_args(ends: str | None, **more: Any) -> Doc:
    return {
        "flow": "store_launch",
        "stage": "pe_budget",
        "key": "civil_gone",
        "when": CIVIL_HIGH,
        "add_step": None,
        "notify": None,
        "ends": ends,
        "repeat": False,
    } | more


def _project_waits(held: SimpleNamespace) -> None:
    """Issue 546: Budget may end rejected, so the stage after it says what it needs."""
    after = [{"stage": "pe_budget", "needs": "ended"}]
    args = {"flow": "store_launch", "stage": "project", "after": after}
    assert call(held, "set_after", sent("set_after", args))["ok"]


@pytest.mark.parametrize(("ends", "then"), [("case", "close_case"), ("stage", "end_stage")])
def test_add_watch_can_end_the_case_or_the_stage(
    held: SimpleNamespace, ends: str, then: str
) -> None:
    _project_waits(held)
    result = call(held, "add_watch", sent("add_watch", _exit_args(ends)))
    assert result["ok"], result
    [watch] = [w for w in stage(held.doc, "pe_budget")["watch"] if w["key"] == "civil_gone"]
    assert watch["then"] == {then: True}
    assert call(held, "validate_draft", {})["ok"]


def test_a_watch_with_ends_and_a_step_is_refused(held: SimpleNamespace) -> None:
    summary = refused(held, "add_watch", _exit_args("case", add_step=CFO_STEP))
    assert "A watch does one thing" in summary


def test_update_watch_turns_a_step_into_an_exit(held: SimpleNamespace) -> None:
    _watching(held.doc)
    _project_waits(held)
    args = _exit_args("stage", key="civil_high", when=None, repeat=None)
    assert call(held, "update_watch", sent("update_watch", args))["ok"]
    assert stage(held.doc, "pe_budget")["watch"][0]["then"] == {"end_stage": True}


def test_a_flow_watch_that_ends_things_is_invalid(held: SimpleNamespace) -> None:
    result = call(held, "add_watch", sent("add_watch", _exit_args("case", stage=None)))
    assert result["ok"] is False or not call(held, "validate_draft", {})["ok"]


# --- #389: a rule table's rows are proof paths ----------------------------------------------------


def rule_engine(monkeypatch: pytest.MonkeyPatch, row: int | None) -> None:
    """A sandbox whose table answers `row` (None: no row matched)."""

    class Engine:
        async def deployments_before(self, *_: Any) -> list[Doc]:
            return []

        async def deploy(self, *_: Any, **__: Any) -> Doc:
            return {"id": "dep-1"}

        async def decision_id(self, *_: Any) -> str:
            return "dec-1"

        async def evaluate_decision(self, *_: Any) -> list[Doc]:
            if row is None:
                return []
            return [{"level": {"value": "bd__L2"}, "zm_row": {"value": row}}]

        async def delete_deployment(self, *_: Any) -> None:
            pass

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(sandbox, "client", lambda *_: Engine())


def rule_gaps(held: SimpleNamespace) -> dict[str, Doc]:
    return {
        g["path"]: g
        for g in call(held, "next_steps", {})["gaps"]
        if g["rule"] == "paths_proved" and g["path"].startswith("rules.")
    }


def test_a_tested_row_is_proved_and_next_steps_gives_a_script_for_the_rest(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rent_step(held)
    assert set(rule_gaps(held)) == {"rules.rent.rows[0]", "rules.rent.rows[1]"}
    rule_engine(monkeypatch, 2)
    result = call(held, "test_rule_table", {"key": "rent", "values": {"store_model": None}})
    assert result["ok"] and result["data"]["proved"] == ["rule:rent:2"], result
    [check] = held.checks
    assert (check["kind"], check["paths"], check["sha"]) == ("rule_test", ["rule:rent:2"],
                                                             sha(held.doc))  # fmt: skip
    [gap] = rule_gaps(held).values()
    assert gap["tool"] == "test_rule_table"
    assert gap["message"] == "row 1 of rule table 'rent' isn't tested on this draft"
    [script] = [s for s in call(held, "next_steps", {})["scripts"] if s["id"].startswith("rule:")]
    assert script == {
        "id": "rule:rent:1",
        "flow": "store_launch",
        "tool": "test_rule_table",
        "hint": "test_rule_table with values that match row 1",
        "script": {"key": "rent", "values": {"store_model": "kiosk"}},
    }
    # any edit is a new draft: the row is untested again (#354)
    assert call(held, "add_field", sent("add_field", ADD_FIELD))["ok"]
    assert len(rule_gaps(held)) == 2


def test_no_row_matched_proves_nothing(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rent_step(held)
    rule_engine(monkeypatch, None)
    result = call(held, "test_rule_table", {"key": "rent", "values": {"store_model": "kiosk"}})
    assert result["ok"] and result["data"]["proved"] == []
    assert [c["paths"] for c in held.checks] == [[]]


def test_a_value_that_isnt_an_input_is_refused_and_recorded_nowhere(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A misspelled input would be null: the default row would match, and look tested."""
    _rent_step(held)
    rule_engine(monkeypatch, 2)
    result = call(held, "test_rule_table", {"key": "rent", "values": {"store_modle": "kiosk"}})
    assert result["ok"] is False
    assert "'store_modle' isn't an input of rule table 'rent' (store_model)" in result["summary"]
    assert held.checks == []


def test_who_may_archive_and_who_may_close_keep_one_another() -> None:
    """Issue 555: both live in the flow's `controls`; each tool replaces only its own part."""
    doc: dict[str, Any] = {"flows": [{"key": "f"}]}
    sha = {"draft_sha256": "0" * 64}
    closing = {"flow": "f", "withdraw": None, "hold": None, "close": {"who": [{"role": "cfo"}]}}
    archiving = {
        "flow": "f",
        "archive": None,
        "restore": {"who": [{"role": "cfo"}], "admins": False, "when": None},
    }
    cfo = {"who": [{"role": "cfo"}]}
    junk = {"flow": "f", "junk": None, "delete": cfo, "owner_confirmed": True}
    for name, args in (
        ("set_junk", junk),
        ("set_flow_controls", closing),
        ("set_archiving", archiving),
        ("set_junk", junk),
    ):
        tool = tools.TOOLS[name]
        assert tool.edit is not None
        doc = jsonpatch.apply_patch(doc, tool.edit(doc, tool.args.model_validate(args | sha)))
    assert doc["flows"][0]["controls"] == {
        "close": {"who": [{"role": "cfo"}]},
        "restore": {"who": [{"role": "cfo"}], "admins": False},
        "delete": {"who": [{"role": "cfo"}]},
    }
    off = {"flow": "f", "archive": None, "restore": None}
    tool = tools.TOOLS["set_archiving"]
    assert tool.edit is not None
    doc = jsonpatch.apply_patch(doc, tool.edit(doc, tool.args.model_validate(off | sha)))
    assert set(doc["flows"][0]["controls"]) == {"close", "delete"}


def test_naming_who_deletes_needs_the_owners_word_and_a_client_never_does() -> None:
    """Issue 556."""
    from zm_api import flow_requests
    from zm_api.errors import UnprocessableContent

    tool = tools.TOOLS["set_junk"]
    assert tool.edit is not None
    cfo = {"who": [{"role": "cfo"}]}
    args = {"draft_sha256": "0" * 64, "flow": "f", "junk": None, "owner_confirmed": False}
    doc: dict[str, Any] = {"flows": [{"key": "f"}]}
    with pytest.raises(UnprocessableContent, match="can't be undone"):
        tool.edit(doc, tool.args.model_validate({**args, "delete": cfo}))
    nobody = {**args, "delete": {**cfo, "who": []}, "owner_confirmed": True}
    with pytest.raises(UnprocessableContent, match="Name who"):
        tool.edit(doc, tool.args.model_validate(nobody))
    assert tool.edit(doc, tool.args.model_validate({**args, "delete": None})) == []
    assert "set_junk" not in flow_requests.TOOLS


def test_a_step_gets_its_own_triggers(held: SimpleNamespace) -> None:
    """Issue 548: as it is added, or later, and what is refused."""
    task = {"id": "call_press", "name": "Call the press", "performer": MANAGER, "form": None}
    accept = {"stage": "project", "step": "prj_accept"}
    at = {"flow": "store_launch", "stage": "launch"}
    mine = lambda: next(t for t in stage(held.doc, "launch")["tasks"] if t["id"] == "call_press")  # noqa: E731
    args = {**at, "task": task | {"show": []}, "before": None}
    args |= {"after": ["nso", {**accept, "outcome": None}], "if_not_met": "skip"}
    assert call(held, "add_task", sent("add_task", args))["ok"]
    assert (mine()["after"], mine()["if_not_met"]) == (["nso", accept], "skip")

    some = {**at, "step": "call_press", "after": [{"any": ["nso", accept], "at_least": 1}]}
    result = call(held, "set_after", sent("set_after", some))
    assert result["ok"] and result["summary"].startswith("call_press starts after: ")
    assert (mine()["after"], mine()["if_not_met"]) == ([{"any": ["nso", accept]}], "skip")
    assert "after" in call(held, "get_task", {"task_id": "call_press"})["data"]

    none = {**at, "step": "call_press", "after": []}
    assert call(held, "set_after", sent("set_after", none))["ok"]
    assert "if_not_met" not in mine()
    gone = {**at, "step": "nope", "after": ["nso"]}
    assert "No task 'nope'" in call(held, "set_after", sent("set_after", gone))["summary"]
    itself = {**at, "step": "call_press", "after": ["launch"]}
    refused = call(held, "set_after", sent("set_after", itself))
    assert "can't wait for its own stage" in str(refused["errors"])


@pytest.mark.parametrize(
    ("before", "own", "after", "kept", "dropped"),
    [
        ("ABA", 3, "CABA", 4, False),
        ("ABA", 3, "BA", 2, False),
        ("ABA", 1, "BA", None, True),  # never moves to the A that stays
        ("AB", 2, "CAB", 3, False),
        ("AB", 1, "ABA", 1, False),
        ("AB", 1, "BA", 2, False),
        ("ABA", 1, "AB", 1, False),
        ("ABA", 1, "A", None, True),  # either A may be the one that stays
        ("ABA", 1, "B", None, False),  # their approver went, as asked
    ],
)
def test_a_new_chain_keeps_an_approvers_own_deadline_or_says_so(
    held: SimpleNamespace, before: str, own: int, after: str, kept: int | None, dropped: bool
) -> None:
    """Issue 519: a repeated approver is not matched by the place in the chain."""
    link = {"mode": "one", "of": 1, "k": 1, "approver": None, "when": None}
    who = {
        "A": {**link, "department": "bd", "level": 1},
        "B": {**link, "department": "bd", "level": 2},
        "C": {**link, "department": "legal", "level": 1},
    }

    def chain(names: str) -> Doc:
        steps = [who[n] for n in names]
        return {**ARGS["set_approval_chain"], "task_id": "fc_send", "chain": steps}

    assert call(held, "set_approval_chain", chain(before))["ok"]
    late = {"task_id": "fc_send", "on": "approval", "approval_step": own, "sla": {"due": "P9D"}}
    assert call(held, "set_sla", {**ARGS["set_sla"], **late})["ok"]
    done = call(held, "set_approval_chain", chain(after))
    assert done["ok"], done
    steps = task(held.doc, "fc_send")["approval"]["chain"]
    has = [i for i, s in enumerate(steps, 1) if s.get("sla")]
    assert has == ([] if kept is None else [kept])
    assert (f"dropped the own deadline of approval {own} (" in done["summary"]) is dropped, done


def test_an_approver_gets_a_name_and_a_form(held: SimpleNamespace) -> None:
    """Issue 505: kept when the chain is set again without them, taken away by "", said when a
    changed chain drops them; and a form an approver uses can't be removed."""
    link = {"mode": "one", "of": 1, "k": 1, "approver": None, "when": None}
    legal, bd = ({**link, "department": d, "level": 1} for d in ("legal", "bd"))
    field = {"key": "board_date", "type": "date", "label": "Board date"}
    assert call(held, "add_field", {**ARGS["add_field"], **field})["ok"]
    section = {"key": "s", "title": "Board", "hidden_below_level": None, "visible_to": None}
    rows = [{**section, "rows": [[{"field": "board_date", "span": 12}]]}]
    made = call(held, "arrange_form", sent("arrange_form", {"form": "board", "sections": rows}))
    assert made["ok"], made

    def chain(*steps: Doc) -> Doc:
        args = {**ARGS["set_approval_chain"], "task_id": "fc_send", "chain": list(steps)}
        done = call(held, "set_approval_chain", args)
        assert done["ok"], done
        return done

    def has() -> list[tuple[Any, Any]]:
        steps = task(held.doc, "fc_send")["approval"]["chain"]
        return [(s.get("name"), s.get("form")) for s in steps]

    done = chain({**legal, "name": "Board sign-off", "form": "board"}, bd)
    assert "as 'Board sign-off' with form board" in done["summary"]
    assert has() == [("Board sign-off", "board"), (None, None)]
    chain(bd, legal)
    assert has() == [(None, None), ("Board sign-off", "board")]
    refused = call(held, "remove_form", sent("remove_form", {"form": "board"}))
    assert refused["ok"] is False and "approval 2 of fc_send" in str(refused)
    chain({**legal, "name": ""})
    assert has() == [(None, "board")]
    chain(legal, bd, legal)  # either could be the old one: the first keeps it, never both
    assert has() == [(None, "board"), (None, None), (None, None)]
    chain(legal, bd)
    assert "dropped the own name and form of approval 1 (" in chain(bd, legal, legal)["summary"]
    assert has() == [(None, None)] * 3


def test_set_sla_gives_one_approval_step_its_own(held: SimpleNamespace) -> None:
    """Issue 519: it starts as a copy of the chain's, survives a new chain, and null drops it."""
    link = {"mode": "one", "of": 1, "k": 1, "approver": None, "when": None}
    chain = [{**link, "department": "bd", "level": n} for n in (1, 2)]
    approval = {**ARGS["set_approval_chain"], "task_id": "fc_send", "chain": chain}
    assert call(held, "set_approval_chain", approval)["ok"]
    whole = {**ARGS["set_sla"], "task_id": "fc_send", "on": "approval"}
    shared = call(held, "set_sla", {**whole, "sla": {"due": "P2D", "remind": ["PT4H"]}})
    assert shared["ok"], shared
    second = {**whole, "approval_step": 2}
    up = {"after": "P1D", "from": "due", "to": "next_level"}

    refused = call(held, "set_sla", {**second, "sla": {"escalate": [up]}})
    assert refused["ok"] is False and "approval 2 of step 'fc_send'" in str(refused)
    up["top_level_to"] = "holders_manager"
    done = call(held, "set_sla", {**second, "sla": {"escalate": [up]}})
    assert done["ok"], done
    assert done["summary"].endswith(
        "approval 2 (escalates 1 day after due to the next level"
        " (at the top level: the holder's manager))"
    )

    def steps() -> list[Doc]:
        return task(held.doc, "fc_send")["approval"]["chain"]

    own = {"due": "P2D", "remind": ["PT4H"], "escalate": [up]}
    assert [s.get("sla") for s in steps()] == [None, own]
    # the approver who stays keeps theirs, wherever they are now
    assert call(held, "set_approval_chain", {**approval, "chain": chain[::-1]})["ok"]
    assert [s.get("sla") for s in steps()] == [own, None]
    first = {**whole, "approval_step": 1}
    none = dict.fromkeys(("due", "remind", "escalate"))
    assert call(held, "set_sla", {**first, "sla": none})["ok"]
    assert steps()[0]["sla"] == {}  # no deadline at all, whatever the chain's says
    assert call(held, "set_sla", {**first, "sla": None})["ok"]
    assert "sla" not in steps()[0]

    for args, why in (
        ({**whole, "approval_step": 3}, "has 2 step(s)"),
        ({**second, "on": "task"}, "goes with on: approval"),
    ):
        no = call(held, "set_sla", {**args, "sla": {"due": "P1D"}})
        assert no["ok"] is False and why in no["summary"]


def test_a_table_that_collects_is_set_read_tested_and_names_a_steps_documents(
    held: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue 557: one value from every matching row, and `test_rule_table` shows and proves each."""
    options = [{"id": "loi_file", "label": "LOI"}]
    held.doc["fields"]["papers"] = {"type": "multi_select", "label": "Papers", "options": options}
    table = {
        **RENT_TABLE,
        "outputs": [{"key": "paper", "type": "text"}],
        "hit": "collect",
        "rows": [{**r, "then": {"paper": "loi_file"}} for r in RENT_TABLE["rows"]],
    }
    refused(held, "set_rule_table", {"key": "rent", "table": table})  # it names no field to fill
    table["into"] = "papers"
    set_ = call(held, "set_rule_table", sent("set_rule_table", {"key": "rent", "table": table}))
    assert set_["ok"], set_
    step = {"id": "find_papers", "name": "Find the papers", "rule": "rent"}
    where = {"flow": "store_launch", "stage": "bd_loi", "before": "bd_upload_loi", "step": step}
    assert call(held, "add_step", sent("add_step", where))["ok"]
    show = {"task_id": "bd_upload_loi", "show": ["papers"], "show_unfilled": []}
    done = call(held, "set_show", sent("set_show", {**show, "documents_from": "papers"}))
    assert done["ok"], done
    assert task(held.doc, "bd_upload_loi")["documents_from"] == "papers"
    # null keeps it, "" clears it
    assert call(held, "set_show", sent("set_show", {**show, "documents_from": None}))["ok"]
    assert task(held.doc, "bd_upload_loi")["documents_from"] == "papers"
    assert call(held, "set_show", sent("set_show", {**show, "documents_from": ""}))["ok"]
    assert task(held.doc, "bd_upload_loi").get("documents_from") is None
    rules = call(held, "get_overview", {})["data"]["rules"]
    assert (rules["rent"]["hit"], rules["rent"]["into"]) == ("collect", "papers")

    class Engine:
        async def deployments_before(self, *_: Any) -> list[Doc]:
            return []

        async def deploy(self, *_: Any, **__: Any) -> Doc:
            return {"id": "dep-1"}

        async def decision_id(self, *_: Any) -> str:
            return "dec-1"

        async def evaluate_decision(self, *_: Any) -> list[Doc]:
            return [{"paper": {"value": "loi_file"}, "zm_row": {"value": n}} for n in (1, 2)]

        async def delete_deployment(self, *_: Any) -> None: ...

        async def aclose(self) -> None: ...

    monkeypatch.setattr(sandbox, "client", lambda *_: Engine())
    got = call(held, "test_rule_table", {"key": "rent", "values": {"store_model": "kiosk"}})
    assert got["summary"] == "Rows 1, 2 matched in rule table 'rent': papers gets ['loi_file']"
    assert got["data"] == {
        "rows": [{"row": n, "outputs": {"paper": "loi_file"}} for n in (1, 2)],
        "result": ["loi_file"],
        "uncovered": [],
        "proved": ["rule:rent:1", "rule:rent:2"],
    }


def test_a_limit_takes_the_name_a_case_keeps_it_under() -> None:
    """Greptile on #671."""
    before: Doc = {"fields": {"zm_limit__cfo": {"type": "number", "label": "X"}}, "flows": []}
    after = {**before, "limits": {"cfo": {"label": "CFO above", "value": 1}}}
    with pytest.raises(drafts.Conflict, match="key of a limit.*e.g. 'cfo_limit'"):
        tools._no_reserved(before, after)

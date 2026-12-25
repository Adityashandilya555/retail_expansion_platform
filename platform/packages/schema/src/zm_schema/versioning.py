"""Versioning hook (D14): upgrade older `workflow.json` documents to the current schema.

A breaking schema change bumps `CURRENT_VERSION` and registers a step `MIGRATIONS[n]` that turns
a version-n document into version n+1; clients are migrated one at a time. A step never changes
what a published release does: releases are immutable, and `upgrade` runs on read.
"""

import copy
from collections.abc import Callable
from typing import Any

from zm_schema.blocks import tasks_in
from zm_schema.conditions import from_v1
from zm_schema.models import WorkflowV1


def _v1_to_v2(doc: dict[str, Any]) -> dict[str, Any]:
    """#214: text rules (`skip_if`, `route[].when`) become typed conditions, or `{legacy}`."""
    doc = copy.deepcopy(doc)  # callers pass a shallow copy of a stored draft or release
    fields = doc.get("fields")
    fields = fields if isinstance(fields, dict) else {}
    types = {k: f for k, f in fields.items() if isinstance(f, dict)}
    subflows = doc.get("subflows")
    units = [*(doc.get("flows") or [])]
    units += list(subflows.values()) if isinstance(subflows, dict) else []  # #252
    for flow in units:
        for stage in (flow.get("stages") or []) if isinstance(flow, dict) else []:
            for task in tasks_in(stage.get("tasks") if isinstance(stage, dict) else None):
                if not isinstance(task, dict):
                    continue
                if isinstance(task.get("skip_if"), str):
                    task["skip_if"] = from_v1(task["skip_if"], types)
                for route in task.get("route") or []:
                    if isinstance(route, dict) and isinstance(route.get("when"), str):
                        route["when"] = from_v1(route["when"], types)
    return doc


def _tasks(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Every task dict of the document's flows and sub-flows, parallel ones included."""
    subflows = doc.get("subflows")
    units = [*(doc.get("flows") or [])]
    units += list(subflows.values()) if isinstance(subflows, dict) else []
    out: list[dict[str, Any]] = []
    for unit in units:
        for stage in (unit.get("stages") or []) if isinstance(unit, dict) else []:
            out += tasks_in(stage.get("tasks") if isinstance(stage, dict) else None)
    return out


def _v2_to_v3(doc: dict[str, Any]) -> dict[str, Any]:
    """#217: a chain link becomes a step `{approver, when: null}`, and an approval that already
    existed keeps letting its submitter approve (`allow_self: true`) until the owner turns the
    check on."""
    doc = copy.deepcopy(doc)
    for task in _tasks(doc):
        approval = task.get("approval")
        if not isinstance(approval, dict):
            continue
        chain = approval.get("chain")
        if isinstance(chain, list):
            approval["chain"] = [
                {"approver": link, "when": None}
                if isinstance(link, dict) and "approver" not in link
                else link
                for link in chain
            ]
        approval.setdefault("allow_self", True)
    return doc


def _v3_to_v4(doc: dict[str, Any]) -> dict[str, Any]:
    """#215: a parallel group `{parallel: [task…]}` becomes a `Parallel` with one task per lane,
    keyed by its first task."""
    doc = copy.deepcopy(doc)

    def items(seq: Any) -> None:
        for i, item in enumerate(seq if isinstance(seq, list) else []):
            if isinstance(item, dict) and isinstance(item.get("parallel"), list):
                group = item["parallel"]
                first = group[0].get("id") if group and isinstance(group[0], dict) else None
                key = f"{first if isinstance(first, str) else 'group'}"[:58] + "_lanes"
                seq[i] = {"key": key, "lanes": [[t] for t in group]}

    subflows = doc.get("subflows")
    units = [*(doc.get("flows") or [])]
    units += list(subflows.values()) if isinstance(subflows, dict) else []
    for unit in units:
        for stage in (unit.get("stages") or []) if isinstance(unit, dict) else []:
            if isinstance(stage, dict):
                items(stage.get("tasks"))
    return doc


def _v4_to_v5(doc: dict[str, Any]) -> dict[str, Any]:
    """#332: org moves. An older document moves nobody: `org.moves` is `[]`."""
    doc = copy.deepcopy(doc)
    org = doc.get("org")
    if isinstance(org, dict):
        org.setdefault("moves", [])
    return doc


def _v5_to_v6(doc: dict[str, Any]) -> dict[str, Any]:
    """#352: the brief. An older document has asked nothing: `brief.items` is `[]`."""
    doc = copy.deepcopy(doc)
    doc.setdefault("brief", {"items": []})
    return doc


def dated_slas(doc: dict[str, Any]) -> dict[str, Any]:
    """Issue 514: `doc` with the `from` of every escalation and breach written out, as its own
    version reads one left out: `due` since v7, the step's opening (`created`) before."""
    doc = copy.deepcopy(doc)
    start = "due" if check_version(doc) >= 7 else "created"

    def walk(node: Any) -> None:
        for v in node.values() if isinstance(node, dict) else node:
            if isinstance(v, dict | list):
                walk(v)
        sla = node.get("sla") if isinstance(node, dict) else None
        if isinstance(sla, dict):
            escalate = sla.get("escalate")
            for x in [*(escalate if isinstance(escalate, list) else []), sla.get("on_breach")]:
                if isinstance(x, dict):
                    x.setdefault("from", start)

    walk([doc.get("flows") or [], doc.get("subflows") or {}])
    return doc


def _v7_to_v8(doc: dict[str, Any]) -> dict[str, Any]:
    """Issue 552: an approval's reject left out rejects the case; it closed it before, and an
    older document's still does. A unique rule that counts closed cases counts the rejected ones,
    which were closed before."""
    doc = copy.deepcopy(doc)

    def walk(node: Any) -> None:
        for v in node.values() if isinstance(node, dict) else node:
            if isinstance(v, dict | list):
                walk(v)
        approval = node.get("approval") if isinstance(node, dict) else None
        if isinstance(approval, dict) and approval.get("allow_reject", True):
            approval.setdefault("on_reject", "close_case")
        for rule in (node.get("unique") if isinstance(node, dict) else None) or []:
            counts = rule.get("counts") if isinstance(rule, dict) else None
            if isinstance(counts, list) and "closed" in counts and "rejected" not in counts:
                counts.insert(counts.index("closed"), "rejected")

    walk([doc.get("flows") or [], doc.get("subflows") or {}])
    return doc


def _v8_to_v9(doc: dict[str, Any]) -> dict[str, Any]:
    """Issue 546: a trigger needs success. An older one was met by its stage's end too, and still
    is: written out on a step, and on a whole stage that can be skipped or rejected (any other
    only ever ends by completing)."""
    doc = copy.deepcopy(doc)

    def ends_early(node: Any) -> bool:
        if isinstance(node, dict):
            return (
                node.get("on_reject") == "end_stage"
                or node.get("do") == "end_stage"  # a deadline's (issue 516)
                or bool(node.get("end_stage"))
                or any(map(ends_early, node.values()))
            )
        return isinstance(node, list) and any(map(ends_early, node))

    subflows = doc.get("subflows")
    units = [*(doc.get("flows") or [])]
    units += list(subflows.values()) if isinstance(subflows, dict) else []
    for unit in units:
        entries = (unit.get("stages") or []) if isinstance(unit, dict) else []
        entries = [e for e in entries if isinstance(e, dict)]
        fails = [e.get("key") for e in entries if e.get("run_if") is not None or ends_early(e)]
        for e in entries:
            after = e.get("after")
            for i, a in enumerate(after if isinstance(after, list) else []):
                if isinstance(a, dict):
                    a.setdefault("needs", "ended")
                elif a in fails:
                    after[i] = {"stage": a, "needs": "ended"}
    return doc


CURRENT_VERSION = 9
MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: _v1_to_v2,
    2: _v2_to_v3,
    3: _v3_to_v4,
    4: _v4_to_v5,
    5: _v5_to_v6,
    6: dated_slas,
    7: _v7_to_v8,
    8: _v8_to_v9,
}


class SchemaVersionError(ValueError):
    pass


def check_version(doc: dict[str, Any]) -> int:
    if not isinstance(doc, dict):  # a draft is any JSON value: a list or string isn't a workflow
        raise SchemaVersionError(f"a workflow is a JSON object, not {type(doc).__name__}")
    version = doc.get("schema_version")
    if type(version) is not int:
        raise SchemaVersionError(
            f"schema_version is required and must be an integer (supported: 1..{CURRENT_VERSION})"
        )
    if version > CURRENT_VERSION or version < 1:
        raise SchemaVersionError(
            f"unknown schema_version {version} (supported: 1..{CURRENT_VERSION})"
        )
    return version


def upgrade(doc: dict[str, Any]) -> dict[str, Any]:
    """Apply registered steps until the document is at `CURRENT_VERSION` (no validation)."""
    version = check_version(doc)
    while version < CURRENT_VERSION:
        step = MIGRATIONS.get(version)
        if step is None:
            raise SchemaVersionError(f"no migration registered from schema_version {version}")
        doc = step(doc)
        version += 1
        doc["schema_version"] = version
    return doc


def migrate(doc: dict[str, Any], *, rules: bool = True, draft: bool = False) -> WorkflowV1:
    """Upgrade and validate; raises `SchemaVersionError` or pydantic's `ValidationError`.
    `rules=False`, `draft=True`: see `zm_schema.validate`."""
    return WorkflowV1.model_validate(upgrade(doc), context={"rules": rules, "draft": draft})

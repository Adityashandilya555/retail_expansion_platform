"""Imports from a sheet (S3-59): a client's work in progress on day one. The client admin uploads an
`.xlsx` or `.csv` (`zm_api.sheets`) and imports one of:

- **sites** (`cases`): each row a case of a flow, placed at its real stage. Its ID column goes to
  `cases.imported_ref` (unique per flow: the same sheet again imports nothing new), its status
  maps to the stage(s) it is in, or to completed or closed, and stage date columns say when
  earlier stages finished;
- **people**: each row an invite, with its department, level, manager and region;
- **a data list's rows** (S3-56).

The import is a wizard: upload (the parsed rows are kept on `app.imports`), map columns and
statuses, a dry run that writes nothing and says per row what will happen, then the import, run
in batches (`POST .../run` until `done`) so a long sheet never runs in one request. A sites import
can be undone while none of its cases has had a step submitted since; in rehearsal, always.

Placing a case at its stage: the main process starts before each current stage's call activity
(`startInstructions`), with `m_<stage>` = done for every finished stage and one token on each
join downstream per finished predecessor, so a join waits for only the branches still running
(`stage_tokens`). A completed or closed case starts at its end event and ends at once.
"""

import asyncio
import base64
import binascii
import io
import logging
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    endings,
    limits,
    lists,
    lookups,
    people,
    releases,
    sheets,
    step_gates,
    tasks,
    uniques,
)
from zm_api.auth import Membership
from zm_api.context import ClientContext, ClientCtx, UserId, client_context
from zm_api.errors import (
    ApiError,
    Conflict,
    FormInvalid,
    NotFound,
    ServiceUnavailable,
    UnprocessableContent,
)
from zm_api.releases import ReleaseRow
from zm_compiler.compile import (
    GATE_TURN,
    UNDOABLE,
    cleanup_marks,
    milestone_flag,
    pass_var,
    step_ref,
)
from zm_schema import picks
from zm_schema.approvals import points
from zm_schema.conditions import rows_vars
from zm_schema.missing import Placed
from zm_schema.models import WorkflowV1, after_keys, after_step, after_triggers, gated
from zm_schema.uniques import Rule, fingerprint, rules_for
from zm_schema.versioning import upgrade

_log = logging.getLogger(__name__)

BATCH = 20
"""Rows a `run` call imports."""
MAX_ERRORS = 200
"""Failed rows' messages an import keeps."""
FIELD_TYPES = {"text", "textarea", "number", "currency", "percent", "date", "select", "yes_no"}
"""The field types a sheet column can fill; others (documents, lists) are left out."""
PERSON = "user"
"""A sheet column can fill it too, with names or emails (issue 530), but no start form requires it
of a row: only a step still to come that it would leave with nobody does (`refuse_unheld`)."""
PEOPLE_FIELDS = {
    "name": "Name",
    "email": "Email",
    "department": "Department",
    "level": "Level",
    "manager_email": "Manager email",
    "region": "Region",
}

Kind = Literal["cases", "people", "list"]
Outcome = Literal["open", "completed", "closed"]


# --- models --------------------------------------------------------------------------------------


class SheetIn(BaseModel):
    kind: Kind
    target: str | None = None
    """The flow's key (`cases`) or the list's (`list`); none for people."""
    file_name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=(sheets.MAX_BYTES * 4) // 3 + 4)
    """The file, base64."""
    header_row: int | None = Field(None, ge=1)
    """The row with the headers, as the person picked it; none: it is looked for."""
    tab: str | None = Field(None, max_length=200)
    """The workbook's tab to read, as the person picked it; none: the first with rows."""


class ImportField(BaseModel):
    key: str
    label: str
    type: str
    required: bool = False


class ImportStage(BaseModel):
    key: str
    name: str
    parallel: list[str] = []
    """The stages that can run at the same time as this one: neither waits for the other
    (#357's "In several stages")."""


class StatusMap(BaseModel):
    outcome: Outcome = "open"
    stages: list[str] = []
    """`open`: the stage(s) the case is in (several for parallel work); `closed`: the one stage
    it was closed in; `completed`: none."""


class StageDates(BaseModel):
    started: str | None = None
    """The column with the date the stage started, if the sheet has one."""
    ended: str | None = None
    """The column with the date it finished: "LOI date" for BD."""


class ImportMapping(BaseModel):
    columns: dict[str, str] = {}
    """Sheet header → field key (people: name, email, ...; a list: its column keys)."""
    id_column: str | None = None
    """Sites: the column with each row's ID in the sheet."""
    status_column: str | None = None
    statuses: dict[str, StatusMap] = {}
    """Sites: each status value as the sheet writes it → where the case is."""
    dates: dict[str, StageDates] = {}
    """Sites: stage key → its date columns."""
    values: dict[str, dict[str, str | None]] = {}
    """A select field (people: `department`, `level`) → a sheet value as text → the option id it
    stands for, or None to leave the field empty (issue 355). Read before matching."""


class ImportOption(BaseModel):
    id: str
    label: str


class ValueMatch(BaseModel):
    value: str
    """The value as the sheet writes it."""
    rows: int
    suggested: str | None
    """The option it is, or most likely is; None when nothing is alike enough."""
    exact: bool
    """It is an option's id or label already: it imports with no choice."""


class ValueColumn(BaseModel):
    column: str
    field: str
    """The field (people: `department` or `level`) that `ImportMapping.values` keys it by."""
    label: str
    options: list[ImportOption]
    values: list[ValueMatch]
    """Each distinct value, those that aren't an option first, then by rows."""


class ImportOut(BaseModel):
    id: UUID
    kind: Kind
    target: str | None
    file_name: str
    status: str
    total: int
    imported: int
    skipped: int
    failed: int
    headers: list[str]
    sample: list[dict[str, str]]
    """The first rows as text, for the mapping step."""
    values: dict[str, list[str]]
    """Each column's distinct values (up to 50), for mapping statuses."""
    counts: dict[str, dict[str, int]] = {}
    """Each column's rows per distinct value (those in `values`), e.g. a status's (#357)."""
    fields: list[ImportField]
    stages: list[ImportStage]
    mapping: ImportMapping
    """The saved mapping of this kind and target, or one suggested from the headers."""
    created_at: datetime


class SheetLine(BaseModel):
    row: int
    text: str
    """What its first cells say."""


class SheetOut(ImportOut):
    """An uploaded sheet, and what else of the file could be read: send it again with another
    `header_row` or `tab` to read that (issue 744)."""

    header_row: int
    """The row taken as the headers."""
    first_lines: list[SheetLine]
    """The first rows that aren't blank: those that may have the headers."""
    tabs: list[str]
    """The workbook's tabs; none for a .csv."""
    tab: str | None
    """The one read."""
    header_problem: str | None
    """Why the row that looked most like the headers couldn't be them, when `header_row` is
    another one: for the person to pick one, or to correct the sheet."""


class ImportSummary(BaseModel):
    id: UUID
    kind: Kind
    target: str | None
    file_name: str
    status: str
    total: int
    imported: int
    skipped: int
    failed: int
    created_at: datetime


class PastImport(ImportSummary):
    by: str | None = None
    """Who ran it: their name, else their email (issue 346)."""


class RowPlan(BaseModel):
    row: int
    """The row's number in the sheet, as Excel shows it."""
    ref: str | None = None
    """Its ID (sites) or email (people)."""
    action: Literal["import", "skip", "refuse"]
    outcome: Outcome | None = None
    stages: list[str] = []
    errors: list[str] = []


class ImportProblem(BaseModel):
    kind: str
    """e.g. `required_missing`, `not_an_option`, `unreadable`, `status_not_mapped`,
    `unsupported_field`."""
    message: str
    """What is wrong, the same for every row it counts: "No Site name"."""
    count: int
    rows: list[int]
    """The first rows (sheet numbers) it is on, at most 20."""


class DryRunOut(BaseModel):
    rows: list[RowPlan]
    ready: int
    skipped: int
    refused: int
    warnings: list[str]
    problems: list[ImportProblem] = []
    """The refused rows' problems grouped by kind, most rows first (issue 355)."""


class ProgressOut(BaseModel):
    status: str
    total: int
    position: int
    imported: int
    skipped: int
    failed: int
    errors: list[str]
    done: bool


# --- planning (pure) -----------------------------------------------------------------------------


@dataclass
class Planned:
    plan: RowPlan
    values: dict[str, Any] = field(default_factory=dict)
    done: list[str] = field(default_factory=list)
    """Sites: the stages finished before the case came in."""
    before: list[str] = field(default_factory=list)
    """Sites: the activities the instance starts before."""
    dates: dict[str, tuple[date | None, date | None]] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)
    problems: list[tuple[str, str]] = field(default_factory=list)
    """(kind, message) per error, the message the same for every row with it (issue 355)."""

    def refuse(self, kind: str, error: str, message: str | None = None) -> None:
        """Note a problem that refuses the row: `error` as the row shows it, `message` as the
        dry run groups it (default: `error`)."""
        self.plan.errors.append(error)
        self.problems.append((kind, message or error))


def _after(stages: list[Mapping[str, Any]], key: str) -> set[str]:
    found: set[str] = set()
    todo = [key]
    while todo:
        k = todo.pop()
        for s in stages:
            if k in after_keys(s.get("after", [])) and s["key"] not in found:
                found.add(s["key"])
                todo.append(s["key"])
    return found


def _edges(stage: Mapping[str, Any]) -> list[str]:
    """The stages that lead to `stage` in its process: none for one with its own gate (#409)."""
    return [] if gated(stage) or stage.get("early") else after_keys(stage.get("after", []))


def stage_tokens(
    stages: list[Mapping[str, Any]], current: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Where a case in `current` starts: the activities to start before, and the stages done.

    Done = every stage that isn't current and isn't downstream of a current one. Each current
    stage starts before its call activity. A join (`join_<k>`, or `join_end` over several last
    stages) downstream of a current stage waits for a token per incoming flow: it gets one now
    for each done predecessor, so a site in Legal whose Finance is done reaches Design when Legal
    ends (ParallelGatewayActivityBehavior.java:77-85). Shared with S3-49's "move to stage"."""
    now = list(dict.fromkeys(current))
    later: set[str] = set()
    for k in now:
        later |= _after(stages, k)
    done = [s["key"] for s in stages if s["key"] not in now and s["key"] not in later]
    before = [f"call_{k}" for k in now]
    for s in stages:
        preds = after_keys(s.get("after", []))
        if gated(s) or s.get("early"):  # #409, #394: its own gate, state-based
            if s["key"] in later:  # reads the marks of the stages done (set below)
                before.append(f"{'early' if s.get('early') else 'after'}_{s['key']}")
            continue
        if len(preds) > 1 and s["key"] in later:
            before += [f"join_{s['key']}" for p in preds if p in done]
    sinks = [s["key"] for s in stages if not any(s["key"] in _edges(o) for o in stages)]
    if len(sinks) > 1 and any(k in now or k in later for k in sinks):
        before += ["join_end" for k in sinks if k in done]
    # issue 525: registered at the process's start. Last: each ends at once
    before += [f"{UNDOABLE}{s['key']}" for s in stages if cleanup_marks(s)]
    return before, done


def done_marks(workflow: Mapping[str, Any], flow_key: str, done: Collection[str]) -> dict[str, Any]:
    """What a case started past its first stages holds of those `done`: their marks, and those of
    the steps in them that other stages wait for (#409) or a clean-up undoes (issue 525), which
    count as done well."""
    stages = flow_stages(workflow, flow_key)
    out: dict[str, Any] = {f"m_{k}": "done" for k in done}
    out |= dict.fromkeys((m for s in stages if s["key"] in done for m in cleanup_marks(s)), "true")
    waits: list[Any] = [s for s in stages if gated(s)]
    waits += [t for _, ts in step_gates.waiting(workflow, flow_key).values() for t in ts]  # 548
    for e in (e for w in waits for e in after_triggers(w["after"])):
        out[GATE_TURN] = 0  # as the process's start sets it (issue 546)
        if after_step(e) and e["stage"] in done:
            out[milestone_flag(step_ref(e, workflow.get("schema_version")))] = "true"
    return out


def passes(workflow: Mapping[str, Any], flow_key: str, definition_id: str) -> dict[str, str]:
    """A case started past the flow's start event passes its waiting points as one that starts there
    does (issue 844): nothing was asked before it came in that this release doesn't know of."""
    flow = next(f for f in workflow["flows"] if f["key"] == flow_key)
    return {pass_var(p): definition_id for p in points(workflow, flow)}


def case_fields(workflow: Mapping[str, Any], required: Iterable[str] = ()) -> list[ImportField]:
    """The fields a sites sheet can fill. `required`: those the flow's start form requires
    (`start_required`), which a row can't come in without, as a case can't start without them."""
    must = set(required)
    return [
        ImportField(key=k, label=f.get("label", k), type=f["type"], required=k in must)
        for k, f in workflow.get("fields", {}).items()
        if f.get("type") in FIELD_TYPES | {PERSON}
    ]


def start_required(release: ReleaseRow, flow_key: str) -> list[str]:
    """The fields the flow's start form requires that a sheet can fill (issue 355): a required
    lookup or document can't come from a sheet, so it never refuses a row, and nor does one shown
    only when a rule holds (`visible_if`, its own or its section's), which the form doesn't
    require while it's hidden."""
    schema = (release.forms.get(f"start:{flow_key}") or {}).get("schema", {})
    props = schema.get("properties", {})
    fields = release.workflow.get("fields", {})
    in_ruled_sections = {
        c["field"]
        for s in schema.get("x-zm-layout", [])
        if "visible_if" in s
        for row in s["rows"]
        for c in row
    }
    return [
        k
        for k in schema.get("required", [])
        if fields.get(k, {}).get("type") in FIELD_TYPES
        and "x-zm-visible-if" not in props.get(k, {})
        and k not in in_ruled_sections
    ]


def flow_stages(workflow: Mapping[str, Any], flow_key: str) -> list[dict[str, Any]]:
    """The flow's own stages (a sub-flow use as one stage), as its main process runs them."""
    flow = next((f for f in workflow.get("flows", []) if f["key"] == flow_key), None)
    if flow is None:
        raise NotFound("No such flow")
    early = {(r.get("opens") or {}).get("stage") for r in flow.get("start_rules") or []}
    return [
        {
            "key": s["key"],
            "name": s.get("name", s["key"]),
            "after": s.get("after", []),
            "if_not_met": s.get("if_not_met"),
            "early": s["key"] in early,
            "cleanup": s.get("cleanup"),
        }
        for s in flow["stages"]
    ]


def _guess(headers: list[str], names: Iterable[str]) -> str | None:
    best = max(
        ((max(sheets.similarity(h, n, n) for n in names), h) for h in headers),
        default=(0.0, None),
        key=lambda p: p[0],
    )
    return best[1] if best[0] >= 0.75 else None


STATUS_NAMES = ["status", "stage", "state"]


def _id_names(workflow: Mapping[str, Any], flow_key: str | None) -> list[str]:
    """What a sheet's ID column may be called: "<case> id" too, for the flow's case label ("Site
    ID"), or any flow's when none is named."""
    labels = [
        f["case_label"].lower()
        for f in workflow["flows"]
        if f.get("case_label") and (not flow_key or f["key"] == flow_key)
    ]
    return ["id", "code", "ref", "reference", *(f"{x} id" for x in labels)]


DONE = " done"
"""A template sheet's stage date column: "<stage name> done" (issue 355)."""


def done_headers(stages: list[Mapping[str, Any]]) -> dict[str, str]:
    """Each stage's "<name> done" column; a name two stages share gets the stage's key too."""
    names = Counter(s["name"].lower() for s in stages)
    return {
        s["key"]: f"{s['name']} ({s['key']}){DONE}"
        if names[s["name"].lower()] > 1
        else f"{s['name']}{DONE}"
        for s in stages
    }


def suggest_cases(
    workflow: Mapping[str, Any], headers: list[str], flow_key: str | None = None
) -> ImportMapping:
    """A first mapping of a cases sheet: columns by header similarity, the ID and status
    columns by name, and with `flow_key` a "<stage> done" column as the date that stage ended
    (the template sheet's). Also the agent's `propose_import_mapping`; it never imports."""
    id_column = _guess(headers, _id_names(workflow, flow_key))
    status_column = _guess(headers, STATUS_NAMES)
    by_name = {
        h.lower(): k
        for k, h in done_headers(flow_stages(workflow, flow_key) if flow_key else []).items()
    }
    dates = {by_name[h.lower()]: StageDates(ended=h) for h in headers if h.lower() in by_name}
    taken = {id_column, status_column} | {d.ended for d in dates.values()}
    rest = [h for h in headers if h not in taken]
    fields = {f.key: f.label for f in case_fields(workflow)}
    return ImportMapping(
        columns=sheets.suggest(rest, fields),
        id_column=id_column,
        status_column=status_column,
        dates=dates,
    )


Known = Mapping[str, str]
"""What a sheet may write for each option → its id (`_known`)."""


def _known(options: Iterable[tuple[str, str]]) -> Known:
    """Each option's id and label (`options`), lower-cased, → its id; an id as it is written
    before any other's."""
    pairs = list(options)
    out: dict[str, str] = {}
    for oid, label in pairs:
        out.setdefault(oid.lower(), oid)
        out.setdefault(label.lower(), oid)
    return out | {oid: oid for oid, _ in pairs}


def _option(known: Known, v: str) -> str | None:
    return known.get(v.strip()) or known.get(v.strip().lower())


def _options(f: Mapping[str, Any]) -> list[tuple[str, str]] | None:
    """A select's options as (id, label); None for one with no list of them at all."""
    if (options := f.get("options")) is None:
        return None
    each = (o if isinstance(o, dict) else {"id": str(o)} for o in options)
    return [(o["id"], str(o.get("label", o["id"]))) for o in each]


def _value(
    f: Mapping[str, Any],
    cell: sheets.Cell,
    chosen: Mapping[str, str | None] | None = None,
    known: Known | None = None,
) -> tuple[Any, str | None]:
    """A cell as the field's value, or the problem. `chosen`: the admin's matches of this field's
    sheet values to option ids (`ImportMapping.values`), read before matching. `known`: a select's
    options, unless it has no list of them."""
    if f["type"] == "select" and cell is not None:
        said = sheets.as_text(cell)
        if chosen and said in chosen:
            picked = chosen[said]  # None: "Leave empty"
            if picked is None or known is None or known.get(picked) == picked:
                return picked, None
            return None, f"{picked!r} is no longer an option of {f.get('label')}"
        found = said if known is None else _option(known, said)
        if found is None:
            return None, f"{said!r} isn't an option of {f.get('label')}"
        return found, None
    return sheets.convert(f["type"], cell)


def _people(
    f: Mapping[str, Any], cell: sheets.Cell, listed: Mapping[str, tasks.Candidate]
) -> tuple[Any, str | None]:
    """A cell's email or name (several, split by commas, when the field takes several) as the ids
    of people the field may pick (`listed`), or the problem."""
    said = sheets.as_text(cell)
    ids = []
    for one in re.split(r"[,;\n]", said) if f.get("multiple") else [said]:
        if not (who := one.strip().lower()):
            continue
        found = [c.id for c in listed.values() if who == c.email.lower()]
        found = found or [c.id for c in listed.values() if who == c.name.strip().lower()]
        if len(found) > 1:
            return None, f"{len(found)} people are named {one.strip()!r}: write their email"
        if not found:
            return None, f"{one.strip()!r} isn't someone {f.get('label')} may name"
        ids += found
    if not ids:
        return None, None
    return list(dict.fromkeys(ids)) if f.get("multiple") else ids[0], None


def ref_of(row: Mapping[str, Any], id_column: str | None) -> str | None:
    """The row's ID in the sheet."""
    return sheets.as_text(row.get(id_column or "")) or None


def _mapping_errors(
    mapping: ImportMapping, headers: list[str], flow: list[Mapping[str, Any]], noun: str = "case"
) -> list[str]:
    stages = [s["key"] for s in flow]
    errors = [f"No column {h!r} in the sheet" for h in mapping.columns if h not in headers]
    if mapping.id_column is None:
        errors.append(f"Pick the column with each {noun}'s ID")
    if mapping.status_column is None:
        errors.append(f"Pick the column with each {noun}'s status")
    for col in (mapping.id_column, mapping.status_column):
        if col is not None and col not in headers:
            errors.append(f"No column {col!r} in the sheet")
    for value, m in mapping.statuses.items():
        unknown = [k for k in m.stages if k not in stages]
        if unknown:
            errors.append(f"Status {value!r}: no stage {', '.join(unknown)} in this flow")
        elif m.outcome == "open" and not m.stages:
            errors.append(f"Status {value!r}: pick the stage(s) it is in")
        elif m.outcome == "open" and any(b in _after(flow, a) for a in m.stages for b in m.stages):
            # a case can only be in stages that run at the same time: one after another, the
            # engine would start the later one now and again when the earlier one ends
            errors.append(f"Status {value!r}: {', '.join(m.stages)} don't run at the same time")
        elif m.outcome == "closed" and len(m.stages) != 1:
            errors.append(f"Status {value!r}: pick the one stage it was closed in")
    for k, d in mapping.dates.items():
        if k not in stages:
            errors.append(f"Dates: no stage {k} in this flow")
        for col in (d.started, d.ended):
            if col is not None and col not in headers:
                errors.append(f"No column {col!r} in the sheet")
    return errors


def _closed_done(stages: list[Mapping[str, Any]], closed_in: str) -> list[str]:
    later = _after(stages, closed_in)
    return [s["key"] for s in stages if s["key"] != closed_in and s["key"] not in later]


def plan_cases(
    workflow: Mapping[str, Any],
    flow_key: str,
    mapping: ImportMapping,
    headers: list[str],
    rows: list[Mapping[str, sheets.Cell]],
    existing: set[str],
    required: Iterable[str] = (),
    people: Sequence[tasks.Active] = (),
) -> list[Planned]:
    """What each row becomes; nothing is written. `existing`: the flow's imported refs;
    `required`: the fields a row can't come in without (`start_required`); `people`: whom a
    person column may name, each field by its own limits."""
    stages = flow_stages(workflow, flow_key)
    keys = [s["key"] for s in stages]
    flow = next(f for f in workflow["flows"] if f["key"] == flow_key)
    if errors := _mapping_errors(mapping, headers, stages, flow["case_label"].lower()):
        raise UnprocessableContent(errors[0])
    defs = workflow.get("fields", {})
    whole = tasks.flat_flow(workflow, flow)
    lists: dict[tuple[Any, ...], dict[str, tasks.Candidate]] = {}

    def listed(key: str, values: Mapping[str, Any]) -> dict[str, tasks.Candidate]:
        rule = defs[key].get("pick_from")
        at = (key, *(values.get(r) for r in picks.region_fields(rule)))
        if at not in lists:
            lists[at] = tasks.pickable(whole, [key], people, {key: rule}, values)[key]
        return lists[at]

    known = {
        key: _known(options)
        for key in mapping.columns.values()
        if (options := _options(defs.get(key, {}))) is not None
    }
    # people last: whom a field may name can depend on the row's region
    columns = sorted(
        mapping.columns.items(), key=lambda c: defs.get(c[1], {}).get("type") == PERSON
    )
    seen: dict[str, int] = {}
    out = []
    for i, row in enumerate(rows):
        n = sheets.row_number(row, i)
        ref = ref_of(row, mapping.id_column)
        p = Planned(RowPlan(row=n, ref=ref, action="import"))
        out.append(p)
        if ref is None:
            p.refuse("no_id", "No ID")
        elif ref in seen:
            p.refuse("duplicate_id", f"The ID {ref} is also on row {seen[ref]}", "IDs used twice")
        else:
            seen[ref] = n
        bad = set()
        for header, key in columns:
            if key not in defs:
                p.refuse("unknown_field", f"{header}: no field {key}")
                continue
            if defs[key].get("type") == PERSON:
                value, problem = _people(defs[key], row.get(header), listed(key, p.values))
                if problem:
                    message = f"{header}: people it can't name"
                    p.refuse("not_a_person", f"{header}: {problem}", message)
                elif value is not None:
                    p.values[key] = value
                continue
            if defs[key].get("type") not in FIELD_TYPES:
                p.refuse("unsupported_field", f"{header}: {key} can't be imported from a sheet")
                continue
            cell, chosen = row.get(header), mapping.values.get(key)
            value, problem = _value(defs[key], cell, chosen, known.get(key))
            if problem:
                bad.add(key)
                kind = "not_an_option" if defs[key]["type"] == "select" else "unreadable"
                group = "values that aren't options" if kind == "not_an_option" else "unreadable"
                p.refuse(kind, f"{header}: {problem}", f"{header}: {group}")
            elif value is not None:
                p.values[key] = value
        for key in required:
            if key not in p.values and key not in bad:
                p.refuse("required_missing", f"No {defs.get(key, {}).get('label', key)}")
        status = sheets.as_text(row.get(mapping.status_column or ""))
        where = mapping.statuses.get(status)
        if not status:
            p.refuse("no_status", "No status")
        elif where is None:
            p.refuse("status_not_mapped", f"The status {status!r} isn't mapped to a stage")
        else:
            p.plan.outcome = where.outcome
            if where.outcome == "open":
                p.plan.stages = list(where.stages)
                p.before, p.done = stage_tokens(stages, where.stages)
            elif where.outcome == "closed":
                p.plan.stages = list(where.stages)
                p.done = _closed_done(stages, where.stages[0])
                p.before = [f"closed_{where.stages[0]}_end"]
            else:
                p.done = list(keys)
                p.before = ["completed_end"]
        for k, d in mapping.dates.items():
            got: list[date | None] = []
            for col in (d.started, d.ended):
                cell = row.get(col) if col else None
                found = sheets.as_date(cell)
                if cell is not None and found is None:
                    error = f"{col}: {sheets.as_text(cell)!r} isn't a date"
                    p.refuse("not_a_date", error, f"{col}: values that aren't dates")
                got.append(found)
            if k in p.done and any(got):
                p.dates[k] = (got[0], got[1])
        if p.plan.errors:
            p.plan.action = "refuse"
        elif ref in existing:
            p.plan.action = "skip"
            p.plan.errors.append("Imported before")
    return out


def with_formulas(forms: Mapping[str, Mapping[str, Any]], planned: list[Planned]) -> None:
    """Each row's formula fields computed from its mapped values, as a step submit computes them
    (`tasks.with_computed`), so they are stored and sent to the engine and a rule reading one
    holds (issue 346). A formula is the field's, so every form that has it computes it alike. A
    computed field is never taken from the sheet, as a submit never takes one sent for it."""
    computed = {
        k
        for f in forms.values()
        for k, x in f["schema"].get("properties", {}).items()
        if x.get("x-zm-formula") or x.get("x-zm-type") == "computed"
    }
    # one form of them all: a formula may read another step's field (issue 475)
    whole = tasks.as_one_form(forms.values())
    for p in planned:
        p.values = {k: v for k, v in p.values.items() if k not in computed}
        got = tasks.with_computed(whole, p.values)
        p.values |= {k: v for k, v in got.items() if k not in p.values and v is not None}


def refuse_unfit(
    forms: Mapping[str, Mapping[str, Any]], mapping: ImportMapping, planned: Iterable[Planned]
) -> None:
    """Refuse each row with a value its field's form would refuse, in the form's words (issue
    744): a bound, a length, a pattern, an answer it doesn't take. A bound that another field gives
    holds once that field has a value. Nothing is said of a field left empty, nor of one no form
    would show with the row's values. Each form is asked by itself: its rules read its own fields,
    a section's too."""
    columns = {key: header for header, key in mapping.columns.items()}
    asking = [f for f in forms.values() if columns.keys() & f["schema"].get("properties", {})]
    for p in planned:
        if p.plan.action == "skip":
            continue
        said: dict[str, str] = {}
        for form in asking:
            own = {k: v for k, v in p.values.items() if k in form["schema"]["properties"]}
            try:
                tasks._validate(form, own, only=columns, given=p.values)
            except FormInvalid as e:
                for x in e.errors or []:
                    said.setdefault(tasks._field_of({"path": x.path}), x.message)
        for key, message in sorted(said.items()):
            p.refuse("not_accepted", f"{columns[key]}: {message}")
            p.plan.action = "refuse"


def percent_warnings(
    workflow: Mapping[str, Any], mapping: ImportMapping, rows: Sequence[Mapping[str, sheets.Cell]]
) -> list[str]:
    """Each percent column whose every value is under 1, some written without a percent sign: 0.18
    may be 18 %, which only the person knows (issue 744)."""
    out = []
    for header, key in mapping.columns.items():
        if workflow["fields"].get(key, {}).get("type") != "percent":
            continue
        cells = [c for r in rows if (c := r.get(header)) is not None]
        found = [n for c in cells if (n := sheets.convert("percent", c)[0]) is not None]
        plain = next((n for c in cells if "%" not in str(c) and (n := sheets.number(c))), None)
        if plain is not None and all(abs(n) < 1 for n in found):
            out.append(
                f"{header}: every value is under 1, so {plain} comes in as {plain} %. If it is a"
                f" share of 1, write it as a percent in the sheet: {round(plain * 100, 10):g}%"
            )
    return out


def placed_in(workflow: Mapping[str, Any], flow_key: str) -> Placed:
    """Who would be missing from a case of the flow that starts part of the way (issue 530)."""
    doc = upgrade(dict(workflow))  # a release before the current schema is stored as it was
    return Placed(WorkflowV1.model_validate(doc, context={"structural_only": True}), flow_key)


def refuse_unheld(workflow: Mapping[str, Any], placed: Placed, planned: Iterable[Planned]) -> None:
    """Refuse each open row that is past the step filling a field (#530) which says who does or
    approves a later step, and lacks it: that step would open for nobody."""
    defs = workflow.get("fields", {})
    for p in planned:
        if p.plan.action != "import" or p.plan.outcome != "open":
            continue
        for key, steps in placed.without_holder(p.done, p.values).items():
            label = defs.get(key, {}).get("label", key)
            p.refuse("no_holder", f"No {label}: nobody would have {', '.join(steps)}")
            p.plan.action = "refuse"


def shared_values(
    planned: list[Planned], rules: Sequence[Rule], taken: Mapping[tuple[str, str], str]
) -> list[str]:
    """Rows whose unique value (#481) another row of the sheet has, or a case holds (`taken`:
    (rule, fingerprint) → its code): every one of them refused, since the sheet can't say which is
    right; the warnings instead for a rule that only warns."""
    warnings = []
    for rule in rules:
        rows: dict[str, list[Planned]] = {}
        for p in planned:
            if p.plan.action == "import" and (v := fingerprint(rule, p.values)) is not None:
                rows.setdefault(v, []).append(p)
        for value, same in rows.items():
            holder = taken.get((rule.id, value))
            if holder is None and len(same) == 1:
                continue
            for p in same:
                others = [str(o.plan.row) for o in same if o is not p]
                said = (
                    uniques.message(rule, holder)
                    if holder is not None
                    else f"{rule.label} is also on row {', '.join(others[:SHOWN_REFS])}"
                )
                if rule.on_clash == "warn":
                    warnings.append(f"Row {p.plan.row}: {said}; an approver must accept it")
                    continue
                kind = "value_taken" if holder is not None else "value_twice"
                group = "already used" if holder is not None else "used twice in the sheet"
                p.refuse(kind, said, f"{rule.label}: {group}")
    for p in planned:
        if p.plan.action == "import" and p.plan.errors:
            p.plan.action = "refuse"
    return warnings


async def _taken(
    conn: AsyncConnection, planned: list[Planned], rules: Sequence[Rule]
) -> dict[tuple[str, str], str]:
    """The rows' unique values that a counted case holds."""
    ready = [p.values for p in planned if p.plan.action == "import"]
    out = {}
    for rule in rules:
        wanted = {v for values in ready if (v := fingerprint(rule, values)) is not None}
        for value, code in (await uniques.holders(conn, rule, wanted)).items():
            out[rule.id, value] = code
    return out


SHOWN_REFS = 10
"""Rows a rule warning names before "and N more"."""


def rule_warnings(
    planned: list[Planned], rule_fields: Iterable[str], labels: Mapping[str, str]
) -> list[str]:
    """ "OLD-003, OLD-005 lack Monthly rent, which a rule uses": a rule over a blank value won't
    hold, so the rows are named (up to 10, then "and N more") and the sheet can be fixed."""
    ready = [p for p in planned if p.plan.action == "import"]
    out = []
    for f in sorted(set(rule_fields)):
        lacking = [p.plan.ref or f"row {p.plan.row}" for p in ready if f not in p.values]
        if lacking:
            named = ", ".join(lacking[:SHOWN_REFS])
            if len(lacking) > SHOWN_REFS:
                named += f" and {len(lacking) - SHOWN_REFS} more"
            verb = "lacks" if len(lacking) == 1 else "lack"
            out.append(f"{named} {verb} {labels.get(f, f)}, which a rule uses")
    return out


def _level(dept: Any, cell: sheets.Cell) -> Any:
    n = sheets.number(cell)
    for lv in dept.levels:
        if lv.n == n or sheets.as_text(cell).strip().lower() == lv.name.lower():
            return lv
    return None


def plan_people(
    departments: list[Any],
    regions: list[Any],
    mapping: ImportMapping,
    rows: list[Mapping[str, sheets.Cell]],
    existing: Mapping[str, UUID],
) -> list[Planned]:
    """Each row an invite. `existing`: everyone's id by lower-cased email. A region column is
    read only when the client has regions (issue 256); otherwise it is ignored."""
    col = {v: k for k, v in mapping.columns.items()}
    by_dept = {d.key.lower(): d for d in departments} | {d.name.lower(): d for d in departments}
    by_region = {r.key.lower(): r for r in regions} | {r.name.lower(): r for r in regions}
    emails = {sheets.as_text(r.get(col.get("email", ""))).lower() for r in rows}
    seen: dict[str, int] = {}
    out = []
    for i, row in enumerate(rows):
        n = sheets.row_number(row, i)

        def cell(k: str, row: Mapping[str, sheets.Cell] = row) -> sheets.Cell:
            return row.get(col[k]) if k in col else None

        email = sheets.as_text(cell("email")).strip().lower()
        name = sheets.as_text(cell("name")).strip()
        p = Planned(RowPlan(row=n, ref=email or None, action="import"))
        out.append(p)
        errors = p.plan.errors
        if not email:
            p.refuse("required_missing", "No email")
        elif "@" not in email:
            p.refuse("not_an_email", f"{email!r} isn't an email", "Values that aren't emails")
        elif email in seen:
            p.refuse("duplicate_email", f"{email} is also on row {seen[email]}", "Emails twice")
        else:
            seen[email] = n
        if not name:
            p.refuse("required_missing", "No name")
        dept_cell = cell("department")
        dept_text = sheets.as_text(dept_cell)
        # a value matched to "Leave empty" (None): invited without a department
        dept_text = mapping.values.get("department", {}).get(dept_text, dept_text)
        if dept_cell is not None and dept_text is not None:
            dept = by_dept.get(dept_text.strip().lower())
            level_text = sheets.as_text(cell("level"))
            level_cell = mapping.values.get("level", {}).get(level_text, cell("level"))
            level = _level(dept, level_cell) if dept and level_cell is not None else None
            if dept is None:
                p.refuse(
                    "not_an_option",
                    f"No department {sheets.as_text(dept_cell)!r}",
                    "Departments that aren't the client's",
                )
            elif level_cell is None:  # blank, or matched to "Leave empty": a membership needs one
                p.refuse(
                    "required_missing",
                    f"{dept.name} needs a level: the Level column is empty",
                    "People with a department but no level",
                )
            elif level is None:
                p.refuse(
                    "not_an_option",
                    f"{dept.name} has no level {level_text!r}",
                    "Levels a department doesn't have",
                )
            else:
                region = None
                if regions and (rc := cell("region")) is not None:
                    found = by_region.get(sheets.as_text(rc).strip().lower())
                    if found is None:
                        p.refuse(
                            "not_an_option", f"No region {sheets.as_text(rc)!r}", "Unknown regions"
                        )
                    else:
                        region = found.key
                p.values["membership"] = Membership(
                    department=dept.key, level=level.n, scope=level.scope, region=region
                )
        manager = sheets.as_text(cell("manager_email")).strip().lower()
        if manager:
            if manager == email:
                p.refuse("own_manager", people.NOT_OWN_MANAGER)
            elif manager not in existing and manager not in emails:
                p.refuse("unknown_manager", f"No one with the email {manager}", "Unknown managers")
            else:
                p.values["manager"] = manager
        p.values |= {"email": email, "name": name}
        if errors:
            p.plan.action = "refuse"
        elif email in existing:
            p.plan.action = "skip"
            errors.append("Already here")
    return out


def plan_list(
    columns: list[Mapping[str, Any]],
    mapping: ImportMapping,
    rows: list[Mapping[str, sheets.Cell]],
    existing: set[str],
    people: Sequence[tasks.Active] = (),
) -> list[Planned]:
    """Each row a list row. A row whose values an active row already has is skipped. `people`:
    whom a person column may name, by name or email."""
    by_key = {c["key"]: c for c in columns}
    listed = {str(p.id): tasks.Candidate(str(p.id), p.name, p.email) for p in people}
    seen: dict[str, int] = {}
    out = []
    for i, row in enumerate(rows):
        n = sheets.row_number(row, i)
        p = Planned(RowPlan(row=n, action="import"))
        out.append(p)
        raw: dict[str, Any] = {}
        for header, key in mapping.columns.items():
            c = by_key.get(key)
            if c is None:
                p.refuse("unknown_field", f"{header}: no column {key} in this list")
                continue
            if c.get("type") == PERSON:
                value, problem = _people(c, row.get(header), listed)
                if problem:
                    message = f"{header}: people it can't name"
                    p.refuse("not_a_person", f"{header}: {problem}", message)
                raw[key] = value
                continue
            value, problem = sheets.convert(c.get("type", "text"), row.get(header))
            if problem:
                p.refuse("unreadable", f"{header}: {problem}", f"{header}: unreadable")
            raw[key] = value
        if not p.plan.errors:
            try:
                p.values, label = lists.checked(columns, raw)
            except FormInvalid as e:
                for x in e.errors or []:
                    p.refuse("invalid", x.message)
            else:
                p.plan.ref = label
                if label in seen:
                    p.refuse("duplicate_row", f"The same as row {seen[label]}", "Rows twice")
                seen.setdefault(label, n)
        if p.plan.errors:
            p.plan.action = "refuse"
        elif p.plan.ref in existing:
            p.plan.action = "skip"
            p.plan.errors.append("Already in the list")
    return out


PROBLEM_ROWS = 20
"""Rows a grouped problem names."""


def problems(planned: list[Planned]) -> list[ImportProblem]:
    """The rows' problems grouped by kind and message, most rows first (issue 355)."""
    rows: dict[tuple[str, str], list[int]] = {}
    for p in planned:
        for key in dict.fromkeys(p.problems):  # a row counts once per problem
            rows.setdefault(key, []).append(p.plan.row)
    return [
        ImportProblem(kind=k, message=m, count=len(r), rows=r[:PROBLEM_ROWS])
        for (k, m), r in sorted(rows.items(), key=lambda x: -len(x[1]))
    ]


def summary(planned: list[Planned], warnings: list[str]) -> DryRunOut:
    counts = Counter(p.plan.action for p in planned)
    return DryRunOut(
        rows=[p.plan for p in planned],
        ready=counts["import"],
        skipped=counts["skip"],
        refused=counts["refuse"],
        warnings=warnings,
        problems=problems(planned),
    )


# --- value matching, the template and the problems sheet (issue 355) ----------------------------

LIKELY = 0.6
"""How alike a sheet value and an option must be for one to be suggested: "Bangalore" is
Bengaluru (0.67), "Bombay" isn't Mumbai (0.5)."""


MAX_LIKELY = 100_000
"""Values × options compared to suggest likely ones, about two seconds' work."""


def _matches(
    column: str,
    key: str,
    label: str,
    options: list[ImportOption],
    rows: list[Mapping[str, sheets.Cell]],
) -> ValueColumn:
    counts = Counter(sheets.as_text(r[column]) for r in rows if r.get(column) is not None)
    known = _known((o.id, o.label) for o in options)
    left = MAX_LIKELY
    out = []
    for value, n in counts.most_common():
        exact = _option(known, value)
        best = None
        # shortcut: past MAX_LIKELY the rarest values get no suggestion, only a pick by hand
        if exact is None and (left := left - len(options)) >= 0:
            best = max(options, key=lambda o: sheets.similarity(value, o.id, o.label), default=None)
        likely = best and sheets.similarity(value, best.id, best.label) >= LIKELY
        out.append(
            ValueMatch(
                value=value,
                rows=n,
                suggested=exact or (best.id if best and likely else None),
                exact=exact is not None,
            )
        )
    out.sort(key=lambda m: (m.exact, -m.rows))
    return ValueColumn(column=column, field=key, label=label, options=options, values=out)


def value_columns(
    release: ReleaseRow,
    kind: Kind,
    mapping: ImportMapping,
    rows: list[Mapping[str, sheets.Cell]],
    departments: Sequence[Any] = (),
) -> list[ValueColumn]:
    """For each mapped select column (people: department and level), its distinct values with
    their rows and the option each most likely is (`sheets.similarity`, as headers are matched)."""
    out = []
    defs = release.workflow.get("fields", {})
    for column, key in mapping.columns.items():
        if kind == "cases":
            f = defs.get(key, {})
            if f.get("type") != "select" or (known := _options(f)) is None:
                continue
            options = [ImportOption(id=oid, label=label) for oid, label in known]
            out.append(_matches(column, key, f.get("label", key), options, rows))
        elif kind == "people" and key == "department":
            options = [ImportOption(id=d.key, label=d.name) for d in departments]
            out.append(_matches(column, key, PEOPLE_FIELDS[key], options, rows))
        elif kind == "people" and key == "level":
            levels = sorted({lv.n for d in departments for lv in d.levels})
            options = [ImportOption(id=str(n), label=f"Level {n}") for n in levels]
            out.append(_matches(column, key, PEOPLE_FIELDS[key], options, rows))
    return out


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEMPLATE_ROWS = 5000
"""Rows a template's drop-downs cover: a sheet's most (`sheets.MAX_ROWS`)."""


def _xlsx(book: Workbook) -> bytes:
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def template_sheet(release: ReleaseRow, flow: str | None, list_key: str | None) -> bytes:
    """An empty sheet that maps itself (issue 355). A flow's: ID, its start fields a sheet can
    fill and those that say who does a later step (by label), Status, and "<stage> done" per
    stage; a list's: its columns. A field with options gets a drop-down of their labels, kept on
    a hidden Options sheet (an inline list is limited to 255 characters)."""
    wf = release.workflow
    book = Workbook()
    sheet = book.active
    sheet.title = "Import"
    if flow is not None:
        found = tasks._flow(wf, flow)
        if found is None:
            raise NotFound("No such flow")
        form = wf["forms"][found["start"]["form"]]
        keys = [c["field"] for s in form["sections"] for r in s["rows"] for c in r]
        # and those a row past their step needs, so nobody's step is left without a person (#530)
        keys += sorted(tasks.assignee_fields(found) - set(keys))
        usable = FIELD_TYPES | {PERSON}
        fields = [(k, wf["fields"][k]) for k in keys if wf["fields"][k]["type"] in usable]
        stages = list(done_headers(flow_stages(wf, flow)).values())
        taken = Counter(f.get("label", k).lower() for k, f in fields)
        taken.update(h.lower() for h in ["ID", "Status", *stages])
        labels = [  # a label also used elsewhere in the header gets the field's key
            f"{f.get('label', k)} ({k})"
            if taken[f.get("label", k).lower()] > 1
            else f.get("label", k)
            for k, f in fields
        ]
        headers = ["ID", *labels, "Status", *stages]
        options = {i + 1: f.get("options") or [] for i, (_, f) in enumerate(fields)}
    else:
        found = next((x for x in wf.get("lists", []) if x["key"] == list_key), None)
        if found is None:
            raise NotFound("No such list")
        headers = [c["label"] for c in found["columns"]]
        options = {i: c.get("options") or [] for i, c in enumerate(found["columns"])}
    sheet.append(headers)
    lists = book.create_sheet("Options")
    lists.sheet_state = "hidden"
    for i, opts in options.items():
        if not opts:
            continue
        col = get_column_letter(i + 1)
        for n, o in enumerate(opts, start=1):
            lists[f"{col}{n}"] = o.get("label", o["id"]) if isinstance(o, dict) else str(o)
        rule = DataValidation(type="list", formula1=f"Options!${col}$1:${col}${len(opts)}")
        rule.add(f"{col}2:{col}{TEMPLATE_ROWS + 1}")
        sheet.add_data_validation(rule)
    return _xlsx(book)


def problems_sheet(batch: "Batch", planned: list[Planned]) -> bytes:
    """The uploaded sheet with a Problem column: each refused row's errors (issue 355), on the row
    it had there, which the errors name."""
    book = Workbook()
    sheet = book.active
    at = planned[0].plan.row - 1 if planned else 1  # the headers, right above the first row
    for _ in range(at - 1):
        sheet.append([])
    sheet.append([*batch.headers, "Problem"])
    for row, p in zip(batch.rows, planned, strict=True):
        for _ in range(p.plan.row - at - 1):
            sheet.append([])
        at = p.plan.row
        problem = "; ".join(p.plan.errors) if p.plan.action == "refuse" else None
        sheet.append([*(row.get(h) for h in batch.headers), problem])
    for line in sheet.iter_rows():  # uploaded text starting with "=", headers too, stays text
        for c in line:
            if c.data_type == "f":
                c.data_type = "s"
    return _xlsx(book)


# --- reads ---------------------------------------------------------------------------------------


@dataclass
class Batch:
    id: UUID
    kind: Kind
    target: str | None
    file_name: str
    headers: list[str]
    rows: list[dict[str, Any]]
    mapping: dict[str, Any] | None
    status: str
    total: int
    position: int
    imported: int
    skipped: int
    failed: int
    errors: list[str]
    created_at: datetime


_BATCH_COLUMNS = (
    "id, kind, target, file_name, headers, sheet_rows as rows, mapping, status, total, position,"
    " imported, skipped, failed, errors, created_at"
)


async def _batch(conn: AsyncConnection, import_id: UUID) -> Batch:
    row = (
        (
            await conn.execute(
                text(f"select {_BATCH_COLUMNS} from app.imports where id = :id"), {"id": import_id}
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise NotFound("No such import")
    return Batch(**row)


async def _release(conn: AsyncConnection) -> ReleaseRow:
    release = await releases.active_release(conn)
    if release is None:
        raise Conflict("Nothing has been published for this workspace yet")
    return release


async def _existing(conn: AsyncConnection, kind: Kind, target: str | None) -> Any:
    if kind == "cases":
        found = await conn.execute(
            text("select imported_ref from app.cases where flow_key = :f and imported_ref <> ''"),
            {"f": target},
        )
        return set(found.scalars())
    if kind == "people":
        found = await conn.execute(text("select lower(email), id from app.users"))
        return dict(found.tuples().all())
    found = await conn.execute(
        text("select label from app.list_rows where list_key = :k and active"), {"k": target}
    )
    return set(found.scalars())


def _targets(release: ReleaseRow, kind: Kind, target: str | None) -> list[ImportField]:
    wf = release.workflow
    if kind == "cases":
        if not any(f["key"] == target for f in wf.get("flows", [])):
            raise NotFound("No such flow")
        return case_fields(wf, start_required(release, str(target)))
    if kind == "people":
        return [
            ImportField(key=k, label=v, type="text", required=k in {"name", "email"})
            for k, v in PEOPLE_FIELDS.items()
            if k != "region" or wf["org"].get("regions")
        ]
    found = next((x for x in wf.get("lists", []) if x["key"] == target), None)
    if found is None:
        raise NotFound("No such list")
    return [
        ImportField(key=c["key"], label=c["label"], type=c.get("type", "text"))
        for c in found["columns"]
    ]


async def plan(
    conn: AsyncConnection, batch: Batch, mapping: ImportMapping, rows: slice = slice(None)
) -> tuple[list[Planned], list[str], ReleaseRow]:
    """The batch's rows planned with `mapping`, the dry run's warnings, and the release. `rows`:
    the rows that get their formula fields computed (a run computes only the rows it imports)."""
    release = await _release(conn)
    existing = await _existing(conn, batch.kind, batch.target)
    wf = release.workflow
    warnings: list[str] = []
    if batch.kind == "cases":
        flow = str(batch.target)
        required = start_required(release, flow)
        named = any(wf["fields"].get(k, {}).get("type") == PERSON for k in mapping.columns.values())
        who = await tasks.active_people(conn) if named else []
        offered = await lookups.with_options(conn, wf, mapping.columns.values())
        planned = plan_cases(
            offered, flow, mapping, batch.headers, batch.rows, existing, required, who
        )
        with_formulas(release.forms, planned[rows])
        refuse_unfit(release.forms, mapping, planned[rows])
        refuse_unheld(wf, placed_in(wf, flow), planned[rows])
        rule = {n for names in release.routing_vars.values() for n in names if n in wf["fields"]}
        rule |= {n.rpartition("_")[0] for n in rows_vars(tasks._flow(wf, str(batch.target)))}
        labels = {k: f.get("label", k) for k, f in wf["fields"].items()}
        binding = rules_for(wf, flow)
        clashing = shared_values(planned, binding, await _taken(conn, planned, binding))
        warnings = percent_warnings(wf, mapping, batch.rows)
        warnings += rule_warnings(planned, rule, labels) + clashing
    elif batch.kind == "people":
        planned = plan_people(
            await people.departments(conn),
            await people.regions_of_release(conn),
            mapping,
            batch.rows,
            existing,
        )
    else:
        columns = next(x for x in wf.get("lists", []) if x["key"] == batch.target)["columns"]
        named = any(c.get("type") == PERSON for c in columns)
        who = await tasks.active_people(conn) if named else []
        planned = plan_list(columns, mapping, batch.rows, existing, who)
    return planned, warnings, release


# --- writes --------------------------------------------------------------------------------------


def _at(d: date | None) -> datetime | None:
    return None if d is None else datetime(d.year, d.month, d.day, tzinfo=UTC)


async def start_imported(
    ctx: ClientContext,
    release: ReleaseRow,
    flow_key: str,
    importer: tasks.Person,
    p: Planned,
    import_id: UUID,
) -> str:
    """Start the row's case at its stage, record it; its new code."""
    flow = tasks._flow(release.workflow, flow_key)
    assert flow is not None  # planned against this release
    names = tasks.flow_routing_names(release.routing_vars, flow)
    stage_names = {
        s["key"]: s.get("name", s["key"]) for s in flow_stages(release.workflow, flow_key)
    }
    engine_values: dict[str, Any] = {
        **dict.fromkeys(names),
        **tasks.routing_values(
            names,
            await tasks.groups_too(ctx, release.workflow, p.values),
            encode=tasks.encodes_lists(release.workflow),
            counts=tasks.count_names(release.workflow),
        ),
        **done_marks(release.workflow, flow_key, p.done),
        "initiator": str(importer.id),
        "initiator_groups": tasks.initiator_groups(importer.groups),
        **await limits.at_start(ctx, release.workflow),
    }
    if p.plan.outcome == "open":
        engine_values["case_status"] = "open"
        engine_values["stage"] = ", ".join(stage_names[k] for k in p.plan.stages)
        ahead = [s for s in flow["stages"] if (s.get("via") or s["key"]) not in p.done]
        # issue 256: as the submit of the person's field would set them; 422 with no manager
        engine_values |= await tasks.field_managers(ctx, {**flow, "stages": ahead}, p.values)
    async with uniques.guard(ctx, flow_key, p.values, importer.id):  # #481
        pattern = flow["case_code"]["pattern"]
        code = tasks.case_code(pattern, await tasks._next_seq(ctx, tasks.counter_key(pattern)))
        definition = await ctx.operaton.definition_in(
            release.deployment_id, release.process_keys[flow_key]
        )
        engine_values |= passes(release.workflow, flow_key, definition["id"])
        instance = await ctx.operaton.start(
            definition["id"], business_key=code, values=engine_values, before=p.before
        )
        try:
            async with ctx.db.begin() as conn:
                case_id = (
                    await conn.execute(
                        text(
                            "insert into app.cases (flow_key, code, release_version,"
                            " process_instance_id, created_by, imported_ref, import_id)"
                            " values (:f, :c, :r, :p, :u, :ref, :i) returning id"
                        ),
                        {
                            "f": flow_key,
                            "c": code,
                            "r": release.version,
                            "p": instance["id"],
                            "u": importer.id,
                            "ref": p.plan.ref,
                            "i": import_id,
                        },
                    )
                ).scalar_one()
                if p.values:
                    await conn.execute(
                        text(
                            "insert into app.case_values (case_id, field, value, release_version,"
                            " import_id) values (:c, :f, :v, :r, :i)"
                        ).bindparams(bindparam("v", type_=JSONB)),
                        [
                            {"c": case_id, "f": k, "v": v, "r": release.version, "i": import_id}
                            for k, v in p.values.items()
                        ],
                    )
                await uniques.settle(conn, case_id, locked=True)
                if p.done:
                    await conn.execute(
                        text(
                            "insert into app.case_stage_imports"
                            " (case_id, stage, started_at, ended_at) values (:c, :s, :a, :b)"
                        ),
                        [
                            {
                                "c": case_id,
                                "s": k,
                                "a": _at(p.dates.get(k, (None, None))[0]),
                                "b": _at(p.dates.get(k, (None, None))[1]),
                            }
                            for k in p.done
                        ],
                    )
        except Exception:
            await _remove_instance(ctx, instance["id"], code)
            raise
    return code


async def _remove_instance(ctx: ClientContext, instance_id: str, code: str) -> None:
    """The case's instance gone: running or ended, and its history with its stages' (called
    processes carry the case's code as business key; the main one's history delete keeps them)."""
    try:
        await ctx.operaton.delete_process_instance(instance_id)
    except NotFound:
        pass  # ended already: only its history is left
    for found in await ctx.operaton.history_instances(code):
        if found.get("rootProcessInstanceId") in (instance_id, None):
            try:
                await ctx.operaton.delete_history_instance(found["id"])
            except NotFound:
                pass


async def _invite(ctx: ClientContext, p: Planned, by: UUID) -> UUID:
    m: Membership | None = p.values.get("membership")
    out = await people.invite(
        ctx,
        people.UserIn(email=p.values["email"], name=p.values["name"], memberships=[m] if m else []),
        by=by,
    )
    return out.id


async def _managers(ctx: ClientContext, done: list[Planned]) -> list[str]:
    """Set the managers of the people just invited, once everyone in the batch exists."""
    errors = []
    async with ctx.db.connect() as conn:
        ids = await _existing(conn, "people", None)
    for p in done:
        manager = p.values.get("manager")
        if manager is None:
            continue
        user = ids.get(p.values["email"])
        if user is None:
            continue  # their invite failed: that row's error is reported already
        try:
            async with ctx.db.begin() as conn:
                await people._set_manager(conn, user, ids.get(manager))
        except ApiError as e:
            errors.append(f"Row {p.plan.row}: manager: {e.detail}")
    return errors


async def run_batch(ctx: ClientContext, uid: UUID, batch: Batch) -> ProgressOut:
    """Import the next BATCH rows."""
    if batch.mapping is None:
        raise Conflict("Run a dry run first")
    upto = min(batch.position + BATCH, batch.total)
    async with ctx.db.connect() as conn:
        planned, _, release = await plan(
            conn, batch, ImportMapping(**batch.mapping), slice(batch.position, upto)
        )
        importer = await tasks.person(conn, uid)
    imported = skipped = failed = 0
    errors: list[str] = []
    for n, p in enumerate(planned[batch.position : upto], batch.position):
        if p.plan.action != "import":
            if p.plan.action == "skip":
                skipped += 1
            else:
                failed += 1
                errors.append(f"Row {p.plan.row}: {'; '.join(p.plan.errors)}")
            continue
        try:
            if batch.kind == "cases":
                await start_imported(ctx, release, str(batch.target), importer, p, batch.id)
            elif batch.kind == "people":
                await _invite(ctx, p, uid)
            else:
                async with ctx.db.begin() as conn:
                    await conn.execute(
                        text(
                            'insert into app.list_rows (list_key, "values", label, updated_by,'
                            " import_id) values (:k, :v, :l, :u, :i)"
                        ).bindparams(bindparam("v", type_=JSONB)),
                        {
                            "k": batch.target,
                            "v": p.values,
                            "l": p.plan.ref,
                            "u": uid,
                            "i": batch.id,
                        },
                    )
            imported += 1
        except IntegrityError:  # imported meanwhile (two runs at once)
            skipped += 1
        except ApiError as e:
            failed += 1
            errors.append(f"Row {p.plan.row}: {e.detail}")
        except PoolTimeout:  # #749: what is done counts, and the next batch goes on from this row
            if n == batch.position:
                raise
            upto = n
            break
    if batch.kind == "people" and upto == batch.total:
        # managers once every row is in, so a manager later in the sheet exists
        errors += await _managers(ctx, [p for p in planned if p.plan.action != "refuse"])
    done = upto >= batch.total
    async with ctx.db.begin() as conn:
        row = (
            await conn.execute(
                text(
                    "update app.imports set position = :pos, imported = imported + :i,"
                    " skipped = skipped + :s, failed = failed + :f,"
                    " errors = (errors || cast(:e as jsonb)),"
                    " status = :st, finished_at = case when :d then now() end"
                    " where id = :id returning imported, skipped, failed, errors"
                ).bindparams(bindparam("e", type_=JSONB)),
                {
                    "pos": upto,
                    "i": imported,
                    "s": skipped,
                    "f": failed,
                    "e": errors,
                    "st": "done" if done else "running",
                    "d": done,
                    "id": batch.id,
                },
            )
        ).one()
    return ProgressOut(
        status="done" if done else "running",
        total=batch.total,
        position=upto,
        imported=row.imported,
        skipped=row.skipped,
        failed=row.failed,
        errors=list(row.errors)[-MAX_ERRORS:],
        done=done,
    )


WORK = (
    "submissions",
    "comments",
    "value_corrections",
    "files",
    "task_reassignments",
    "deadline_extensions",
)
"""Tables whose rows on a case mean someone worked on it: undo refuses then (deleting the case
would delete them too)."""


async def undo(ctx: ClientContext, batch: Batch, uid: UUID, *, samples: bool = False) -> int:
    """Remove a sites import's cases, their values and process instances; a list import's rows are
    deactivated (a case may have picked one). 409 once a case has had work: a step done, a comment,
    a correction, a file, a reassignment or a link. `samples`: a rehearsal's sample batch, whose
    cases go all the same (#526); a sheet the client imported keeps what people did since."""
    if batch.kind == "people":
        raise Conflict("People can't be un-invited in a batch: deactivate them on the People page")
    if batch.status == "undone":
        return 0
    if batch.kind == "list":
        async with ctx.db.begin() as conn:
            gone = await conn.execute(
                text(
                    "update app.list_rows set active = false, updated_at = now()"
                    " where import_id = :i and active"
                ),
                {"i": batch.id},
            )
            await _undone(conn, batch.id, uid)
        return gone.rowcount
    async with ctx.db.connect() as conn:
        cases = (
            await conn.execute(
                text("select id, code, process_instance_id from app.cases where import_id = :i"),
                {"i": batch.id},
            )
        ).all()
        worked = (
            await conn.execute(
                text(
                    "select count(distinct case_id) from ("
                    + " union all ".join(f"select case_id from app.{t}" for t in WORK)
                    + " union all select parent_case_id from app.case_links"
                    " union all select child_case_id from app.case_links"
                    ") w(case_id) where case_id = any(:c)"
                ),
                {"c": [c.id for c in cases]},
            )
        ).scalar_one()
        going = await conn.execute(
            text("select 1 from app.cases where import_id = :i and deleting_at is not null"),
            {"i": batch.id},
        )
        if going.first() is not None:  # issue 556: its row is what finds the rest of its data
            raise Conflict("One of its cases is being deleted: try again once it is gone")
    if samples:
        for c in cases:
            try:
                await endings.delete_case(ctx, c.code)
            except NotFound:
                pass  # deleted meanwhile
    elif worked:
        raise Conflict(f"{worked} of its cases have had steps done since: it can't be undone")
    else:
        for c in cases:
            await _remove_instance(ctx, c.process_instance_id, c.code)
    async with ctx.db.begin() as conn:
        await conn.execute(
            text("delete from app.cases where import_id = :i and deleting_at is null"),
            {"i": batch.id},
        )
        await conn.execute(  # a sample batch's list rows (#360); a sheet's sites import has none
            text("update app.list_rows set active = false where import_id = :i and active"),
            {"i": batch.id},
        )
        await _undone(conn, batch.id, uid)
    return len(cases)


async def _undone(conn: AsyncConnection, import_id: UUID, uid: UUID) -> None:
    await conn.execute(
        text(
            "update app.imports set status = 'undone', finished_at = now(), undone_by = :u,"
            " undone_at = now() where id = :i"
        ),
        {"i": import_id, "u": uid},
    )


# --- routes --------------------------------------------------------------------------------------

routes = APIRouter(
    prefix="/app/admin/imports",
    tags=["app"],
    dependencies=[Depends(client_context), Depends(people.client_admin)],
)


def _out(batch: Batch, release: ReleaseRow, mapping: ImportMapping) -> ImportOut:
    flow = flow_stages(release.workflow, str(batch.target)) if batch.kind == "cases" else []
    later = {s["key"]: _after(flow, s["key"]) for s in flow}
    stages = [
        ImportStage(
            key=s["key"],
            name=s["name"],
            parallel=[
                t["key"]
                for t in flow
                if t is not s
                and t["key"] not in later[s["key"]]
                and s["key"] not in later[t["key"]]
            ],
        )
        for s in flow
    ]
    # every status is listed, so each can be mapped; other columns show the first 50
    values = {
        h: sheets.distinct(batch.rows, h, sheets.MAX_ROWS if h == mapping.status_column else 50)
        for h in batch.headers
    }
    return ImportOut(
        **{k: getattr(batch, k) for k in ImportSummary.model_fields},
        headers=batch.headers,
        sample=[{h: sheets.as_text(r.get(h)) for h in batch.headers} for r in batch.rows[:5]],
        values=values,
        counts={h: _counts(batch.rows, h, set(v)) for h, v in values.items()},
        fields=_targets(release, batch.kind, batch.target),
        stages=stages,
        mapping=mapping,
    )


def _counts(rows: list[dict[str, Any]], header: str, shown: set[str]) -> dict[str, int]:
    found = Counter(sheets.as_text(r[header]) for r in rows if r.get(header) is not None)
    return {v: n for v, n in found.items() if v in shown}


def _suggested(
    release: ReleaseRow,
    kind: Kind,
    headers: list[str],
    targets: list[ImportField],
    target: str | None = None,
) -> ImportMapping:
    if kind == "cases":
        return suggest_cases(release.workflow, headers, target)
    return ImportMapping(columns=sheets.suggest(headers, {f.key: f.label for f in targets}))


def _kept(saved: Mapping[str, Any], headers: list[str]) -> ImportMapping:
    """A saved mapping, without the columns this sheet lacks."""
    m = ImportMapping(**saved)
    m.columns = {h: k for h, k in m.columns.items() if h in headers}
    if m.id_column not in headers:
        m.id_column = None
    if m.status_column not in headers:
        m.status_column = None
    return m


@routes.get("")
async def list_imports(ctx: ClientCtx) -> list[PastImport]:
    """The 50 latest imports, with who ran each: the Import page lists them with Undo."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select i.id, i.kind, i.target, i.file_name, i.status, i.total, i.imported,"
                " i.skipped, i.failed, i.created_at, coalesce(nullif(u.name, ''), u.email) as by"
                " from app.imports i left join app.users u on u.id = i.created_by"
                " order by i.created_at desc limit 50"
            )
        )
        return [PastImport(**r) for r in rows.mappings()]


_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zm-sheet")
"""Sheets are read off the event loop, one at a time (issue 675)."""
MAX_READING = 4
"""Uploads read or waiting at once: each holds its whole file."""
_reading = 0


async def _read_next(name: str, content: str, tab: str | None = None) -> sheets.Lines:
    """`_read` in its turn, or 503 at once when enough wait."""
    global _reading
    if _reading >= MAX_READING:
        raise ServiceUnavailable(
            "Other sheets are being read: try again in a minute", headers={"Retry-After": "60"}
        )
    _reading += 1
    try:
        return await asyncio.get_running_loop().run_in_executor(_reader, _read, name, content, tab)
    finally:
        _reading -= 1


NO_ROWS = "The sheet has a header row but no rows"


def _read(name: str, content: str, tab: str | None = None) -> sheets.Lines:
    """The lines of an uploaded sheet; 422 saying why not."""
    try:
        found = sheets.read_apart(name, base64.b64decode(content, validate=True), tab)
    except (binascii.Error, sheets.SheetError) as e:
        message = str(e) if isinstance(e, sheets.SheetError) else "The file didn't arrive whole"
        raise UnprocessableContent(message) from e
    if len(found.lines) < 2:
        raise UnprocessableContent(NO_ROWS if found.lines else "The sheet is empty")
    return found


def _headed(
    lines: list[sheets.Line], names: Iterable[str], row: int | None
) -> tuple[sheets.Sheet, str | None]:
    """`sheets.headed`; 422 saying why not. When the row it finds can't have the headers, the first
    that can, and why not the other: the person picks from there (PR 838 review)."""
    try:
        sheet, problem = sheets.headed(lines, names, row), None
    except sheets.SheetError as e:
        other = sheets.first_headed(lines) if row is None else None
        if other is None:
            raise UnprocessableContent(str(e)) from e
        sheet, problem = other, str(e)
    if not sheet.rows:
        raise UnprocessableContent(NO_ROWS)
    return sheet, problem


def _header_names(
    release: ReleaseRow,
    kind: Kind,
    target: str | None,
    targets: list[ImportField],
    saved: Mapping[str, Any] | None,
) -> list[str]:
    """What the sheet's headers may be called: its fields, what `suggest_cases` looks for, and the
    headers of the last sheet mapped."""
    out = [n for f in targets for n in (f.key, f.label)]
    if kind == "cases":
        stages = flow_stages(release.workflow, str(target))
        out += [*_id_names(release.workflow, target), *STATUS_NAMES, *done_headers(stages).values()]
    if saved:
        m = ImportMapping(**saved)
        out += [h for h in (*m.columns, m.id_column, m.status_column) if h]
    return out


@routes.post("", status_code=201)
async def upload(body: SheetIn, ctx: ClientCtx, uid: UserId) -> SheetOut:
    """Read the sheet and keep its rows for the dry run; nothing is imported yet. The mapping
    is the one saved for this kind and target, or one suggested from the headers."""
    found = await _read_next(body.file_name, body.content, body.tab)
    target = None if body.kind == "people" else body.target
    async with ctx.db.begin() as conn:
        release = await _release(conn)
        targets = _targets(release, body.kind, target)
        saved = (
            await conn.execute(
                text("select mapping from app.import_mappings where kind = :k and target = :t"),
                {"k": body.kind, "t": target or ""},
            )
        ).scalar_one_or_none()
        names = _header_names(release, body.kind, target, targets, saved)
        sheet, problem = await asyncio.to_thread(_headed, found.lines, names, body.header_row)
        headers, rows = sheet.headers, sheet.stored()
        mapping = (
            _kept(saved, headers)
            if saved
            else await asyncio.to_thread(_suggested, release, body.kind, headers, targets, target)
        )
        import_id = (
            await conn.execute(
                text(
                    "insert into app.imports (kind, target, file_name, headers, sheet_rows, total,"
                    " created_by) values (:k, :t, :n, :h, :r, :total, :u) returning id"
                ).bindparams(bindparam("h", type_=JSONB), bindparam("r", type_=JSONB)),
                {
                    "k": body.kind,
                    "t": target,
                    "n": body.file_name,
                    "h": headers,
                    "r": rows,
                    "total": len(rows),
                    "u": uid,
                },
            )
        ).scalar_one()
        batch = await _batch(conn, import_id)
    return SheetOut(
        **dict(_out(batch, release, mapping)),
        header_row=sheet.header_row,
        first_lines=[
            SheetLine(
                row=n, text=" · ".join(sheets.as_text(c) for c in cells if c is not None)[:200]
            )
            for n, cells in found.lines[: sheets.HEADER_LINES]
        ],
        tabs=found.tabs,
        tab=found.tab,
        header_problem=problem,
    )


def _attachment(name: str) -> dict[str, str]:
    """A download named `name`, whatever it holds: an uploaded file's name can have any character,
    and the header is latin-1 (RFC 6266: a plain fallback, the exact name in `filename*`)."""
    plain = re.sub(r'[^\x20-\x7e]|["\\]', "_", name)
    return {
        "Content-Disposition": f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name)}"
    }


@routes.get("/template", response_class=Response)
async def template(
    ctx: ClientCtx, flow: str | None = None, list_key: str | None = Query(None, alias="list")
) -> Response:
    """An empty sheet for a flow's sites (`?flow=`) or a list's rows (`?list=`) that maps itself
    on upload, with a drop-down on each column with options (issue 355)."""
    if (flow is None) == (list_key is None):
        raise UnprocessableContent("Name a flow or a list")
    async with ctx.db.connect() as conn:
        release = await _release(conn)
    name = f"{flow or list_key}-import.xlsx"
    return Response(
        template_sheet(release, flow, list_key),
        media_type=XLSX,
        headers=_attachment(name),
    )


@routes.get("/{import_id}")
async def get_import(import_id: UUID, ctx: ClientCtx) -> ImportOut:
    async with ctx.db.connect() as conn:
        batch = await _batch(conn, import_id)
        release = await _release(conn)
    mapping = (
        ImportMapping(**batch.mapping)
        if batch.mapping
        else await asyncio.to_thread(
            _suggested,
            release,
            batch.kind,
            batch.headers,
            _targets(release, batch.kind, batch.target),
            batch.target,
        )
    )
    return _out(batch, release, mapping)


@routes.post("/{import_id}/dry-run")
async def dry_run(import_id: UUID, body: ImportMapping, ctx: ClientCtx, uid: UserId) -> DryRunOut:
    """What each row will become with this mapping, and its errors and warnings; nothing is
    written but the mapping, kept for the import and for the next sheet like it."""
    async with ctx.db.begin() as conn:
        batch = await _batch(conn, import_id)
        if batch.status not in ("ready", "running"):
            raise Conflict("This import has run")
        planned, warnings, _ = await plan(conn, batch, body)
        m = body.model_dump()
        await conn.execute(
            text("update app.imports set mapping = :m where id = :id").bindparams(
                bindparam("m", type_=JSONB)
            ),
            {"m": m, "id": import_id},
        )
        await conn.execute(
            text(
                "insert into app.import_mappings (kind, target, mapping, updated_by)"
                " values (:k, :t, :m, :u) on conflict (kind, target) do update"
                " set mapping = excluded.mapping, updated_by = :u, updated_at = now()"
            ).bindparams(bindparam("m", type_=JSONB)),
            {"k": batch.kind, "t": batch.target or "", "m": m, "u": uid},
        )
    return summary(planned, warnings)


@routes.post("/{import_id}/values")
async def values(import_id: UUID, body: ImportMapping, ctx: ClientCtx) -> list[ValueColumn]:
    """The mapped select columns' distinct values (people: department and level), each with
    its rows and the option it most likely is, for the admin to confirm (issue 355). A POST
    because it reads the columns as mapped so far; it writes nothing."""
    async with ctx.db.connect() as conn:
        batch = await _batch(conn, import_id)
        release = await _release(conn)
        depts = await people.departments(conn) if batch.kind == "people" else []
        if batch.kind == "cases":
            wf = await lookups.with_options(conn, release.workflow, body.columns.values())
            release = replace(release, workflow=wf)
    return await asyncio.to_thread(value_columns, release, batch.kind, body, batch.rows, depts)


@routes.get("/{import_id}/problems.xlsx", response_class=Response)
async def problems_xlsx(import_id: UUID, ctx: ClientCtx) -> Response:
    """The uploaded sheet with a Problem column, by the last dry run's mapping (issue 355)."""
    async with ctx.db.connect() as conn:
        batch = await _batch(conn, import_id)
        if batch.mapping is None:
            raise Conflict("Run a dry run first")
        planned, _, _ = await plan(conn, batch, ImportMapping(**batch.mapping))
    name = batch.file_name.rsplit(".", 1)[0] + "-problems.xlsx"
    return Response(problems_sheet(batch, planned), media_type=XLSX, headers=_attachment(name))


async def _hold(conn: AsyncConnection, import_id: UUID, busy: str) -> None:
    """The import's lock, held until `conn`'s transaction ends: a batch running and an undo never
    overlap (an undo meanwhile would be overwritten by the batch, and its new rows would stay)."""
    free = (
        await conn.execute(
            text("select pg_try_advisory_xact_lock(hashtext(:k))"),
            {"k": f"zm_import:{import_id}"},
        )
    ).scalar_one()
    if not free:
        raise Conflict(busy)


@routes.post("/{import_id}/run")
async def run(import_id: UUID, ctx: ClientCtx, uid: UserId) -> ProgressOut:
    """Import the next rows (20) with the last dry run's mapping; call again until `done`. A row
    imported before is skipped, a refused one counted as failed with its reason."""
    async with ctx.db.begin() as lock:
        await _hold(lock, import_id, "This import is running in another tab")
        batch = await _batch(lock, import_id)
        if batch.status in ("done", "undone"):
            raise Conflict("This import has run")
        return await run_batch(ctx, uid, batch)


@routes.post("/{import_id}/undo")
async def undo_import(import_id: UUID, ctx: ClientCtx, uid: UserId) -> lists.Count:
    """Remove what the import made, while nothing has been done on it since (in rehearsal, whatever
    was done); who undid it and when are kept on the import. Refused while a batch of it is
    importing; the next batch then finds it undone and stops."""
    async with ctx.db.begin() as lock:
        await _hold(lock, import_id, "This import is importing rows: undo it once they're in")
        batch = await _batch(lock, import_id)
        return lists.Count(count=await undo(ctx, batch, uid))

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Group:
    """An Operaton candidate group derived from a department level, e.g. `legal__L2`."""

    id: str
    name: str


@dataclass(frozen=True)
class FormSpec:
    """A JSON Schema 2020-12 for one form key plus its grid layout (also under `x-zm-layout`)."""

    schema: dict[str, Any]
    layout: list[dict[str, Any]]


@dataclass(frozen=True)
class Release:
    """Everything one publish deploys or stores (#19). Pure data; deterministic for one input."""

    bpmn: dict[str, bytes]
    """Resource name (`<process key>.bpmn`, or `<decision key>.dmn` for a rule table, #228) → XML;
    all flows go into one Operaton deployment."""
    forms: dict[str, FormSpec]
    """Task id (or approval task id, or `start:<flow key>`) → form."""
    ui: dict[str, Any]
    """The document's `apps` section, unchanged; stored in the client's database, never in BPMN."""
    groups: list[Group]
    routing_vars: dict[str, list[str]]
    """Per task (and `start:<flow key>`): the variables its submission passes to Operaton (D5)."""
    process_keys: dict[str, str]
    """Flow key → main process key."""
    subflow_keys: dict[str, str] = field(default_factory=dict)
    """Sub-flow key → process key, for the sub-flows some flow uses (S3-54)."""
    unique: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    """Flow key → its unique rules (#481), for the flows that have any. The engine never sees
    them; they are here so that a change to them alone makes a new release."""
    close: dict[str, Any] = field(default_factory=dict)
    """Flow key → who may close a case (#526), for the flows that say: here as `unique` is."""
    archive: dict[str, Any] = field(default_factory=dict)
    """Flow key → its archive and restore settings (#555), for the flows that have any: the same."""
    junk: dict[str, Any] = field(default_factory=dict)
    """Flow key → who may move a case to Junk and delete it for good (#556): the same."""
    if_all_barred: dict[str, Any] = field(default_factory=dict)
    """Task id → who approves it when everyone who could is barred (issue 503): the same."""
    not_done_by: dict[str, list[str]] = field(default_factory=dict)
    """Task id → the steps whose doers may not do it (issue 504): the same."""
    business_code: dict[str, str] = field(default_factory=dict)
    """Flow key → the field that holds its cases' business code (issue 482): the same."""

    def canonical(self) -> dict[str, Any]:
        return {
            "bpmn": {k: v.decode() for k, v in self.bpmn.items()},
            "forms": {k: {"schema": f.schema, "layout": f.layout} for k, f in self.forms.items()},
            "ui": self.ui,
            "groups": [{"id": g.id, "name": g.name} for g in self.groups],
            "routing_vars": self.routing_vars,
            "process_keys": self.process_keys,
            **({"subflow_keys": self.subflow_keys} if self.subflow_keys else {}),
            **({"unique": self.unique} if self.unique else {}),
            **({"close": self.close} if self.close else {}),
            **({"archive": self.archive} if self.archive else {}),
            **({"junk": self.junk} if self.junk else {}),
            **({"if_all_barred": self.if_all_barred} if self.if_all_barred else {}),
            **({"not_done_by": self.not_done_by} if self.not_done_by else {}),
            **({"business_code": self.business_code} if self.business_code else {}),
        }

    def digest(self) -> str:
        """sha256 over a canonical JSON form of the whole release."""
        blob = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()

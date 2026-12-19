"""Starter templates (#18): `packages/templates/<key>/workflow.json` → `platform.templates`.

A template is only a starting point (D14): provisioning copies it into a new client's draft once,
and later template changes never reach existing clients.
"""

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# Fixed location in the repo; never a user-supplied path.
TEMPLATES_DIR = Path(__file__).resolve().parents[4] / "packages" / "templates"
TEMPLATE_VERSION = 1
TEMPLATE_NAMES = {
    "blank": "Blank: one flow, one stage, one task",
    "matrix-retail": "Retail store launch (example)",
    "qsr": "QSR store launch (local tests only)",
}
DEFAULT_TEMPLATE = "blank"
"""What a new client starts from unless the owner picks another (#439): listed first."""
TEST_ONLY = frozenset({"qsr"})
"""Disk templates kept for the second local client (isolation tests, e2e) and never offered to
an owner or the agent; still usable by key (`POST /owner/clients`, `reset_draft`, the CLI)."""

_UPSERT = text(
    "insert into platform.templates (key, version, name, workflow_json) "
    "values (:key, :version, :name, cast(:workflow_json as jsonb)) "
    "on conflict (key, version) do update "
    "set name = excluded.name, workflow_json = excluded.workflow_json "
    "where platform.templates.origin = 'disk'"
)


_CLIENT_KEYS = text(
    "select key from platform.templates where origin = 'client' and key = any(:keys)"
)


@dataclass(frozen=True)
class Template:
    key: str
    version: int
    name: str
    workflow: dict[str, Any]


@dataclass(frozen=True)
class TemplateRow:
    """A row of `platform.templates` (disk or client origin) as the agent lists and copies it."""

    key: str
    name: str
    origin: str
    workflow: dict[str, Any]
    source_client: str | None = None
    source_version: int | None = None


class TemplateError(ValueError):
    pass


class _Listed(Protocol):
    @property
    def key(self) -> str: ...
    @property
    def origin(self) -> str: ...


def offered[R: _Listed](rows: Iterable[R]) -> list[R]:
    """The templates an owner and the agent are offered (#439): the default first, then the other
    disk templates by key, then those saved from a client's release by key; test-only ones left
    out."""
    shown = [r for r in rows if not (r.origin == "disk" and r.key in TEST_ONLY)]
    return sorted(shown, key=lambda r: (r.key != DEFAULT_TEMPLATE, r.origin != "disk", r.key))


def load_templates() -> list[Template]:
    """Every `<key>/workflow.json` under the templates folder, validated against `WorkflowV1`."""
    from zm_schema import validate

    templates = []
    for path in sorted(TEMPLATES_DIR.glob("*/workflow.json")):
        key = path.parent.name
        doc = json.loads(path.read_text())
        errors = validate(doc)
        if errors:
            raise TemplateError(f"{key}: " + "; ".join(str(e) for e in errors))
        templates.append(Template(key, TEMPLATE_VERSION, TEMPLATE_NAMES.get(key, key), doc))
    return templates


async def sync(conn: AsyncConnection, templates: list[Template]) -> None:
    """Upsert one row per (key, version); running it again changes nothing. A disk key an owner
    saved a client template under already is refused, naming the key: the two would disagree."""
    taken = [r[0] for r in await conn.execute(_CLIENT_KEYS, {"keys": [t.key for t in templates]})]
    if taken:
        raise TemplateError(
            f"template key {', '.join(sorted(taken))} is a client template already: rename the"
            " client template or the folder"
        )
    for t in templates:
        await conn.execute(
            _UPSERT,
            {
                "key": t.key,
                "version": t.version,
                "name": t.name,
                "workflow_json": json.dumps(t.workflow),
            },
        )


def platform_database_url() -> str:
    url = os.environ.get("PLATFORM_DATABASE_URL")
    if not url:
        raise TemplateError("PLATFORM_DATABASE_URL is not set")
    return url

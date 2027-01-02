"""Pause, resume (issue 732) and delete (#335) against a scripted platform database: the routes'
rules without pg-platform. `test_owner_clients.py` runs the same routes on the real schema."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from zm_api import client_deletion, clients
from zm_api.context import Resolver
from zm_api.errors import NotFound
from zm_api.main import create_app
from zm_api.registry import Client

from .conftest import bearer, token
from .test_publish_unit import FakeRegistry

ID = uuid.uuid4()
AT = datetime(2026, 12, 15, tzinfo=UTC)


class Db:
    """One client row and its steps; answers the statements the lifecycle routes send."""

    def __init__(
        self, status: str = "ready", running: bool = False, stage: str = "rehearsal"
    ) -> None:
        self.row: dict[str, Any] | None = {
            "id": ID, "slug": "pilot", "name": "Pilot", "status": status, "stage": stage
        }  # fmt: skip
        self.log: list[tuple[str, str | None]] = []
        self.deletion: dict[str, Any] | None = None
        self.running = running
        self.steps: list[str] = ["seed_draft"]
        self.pauses: list[dict[str, Any]] = []

    def engine(self) -> "Db":
        return self

    @asynccontextmanager
    async def begin(self):  # noqa: ANN201
        yield self

    async def aclose(self) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        sql, p, row = str(statement), params or {}, self.row
        if sql.startswith("insert into platform.client_log"):
            self.log.append((p["what"], p["detail"]))
            return SimpleNamespace()
        if sql.startswith("select name from platform.owners"):
            return SimpleNamespace(scalar_one_or_none=lambda: "Asha")
        if sql.startswith("select 1 from platform.client_pauses"):
            going_on = bool(self.pauses) and self.pauses[-1]["resumed"]
            return SimpleNamespace(first=lambda: (1,) if going_on else None)
        if sql.startswith("insert into platform.client_deletions"):
            self.deletion = {"by_name": "Asha", "due_at": AT, "reason": p["r"]}
            found = self.deletion
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: found))
        if "from platform.client_deletions" in sql:
            return SimpleNamespace(mappings=lambda: iter(()))
        if sql.startswith("select id, slug, name, status, stage"):
            found = dict(row) if row else None
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one_or_none=lambda: found))
        if sql.startswith("with c as (update platform.clients set status = 'revoked'"):
            hit = row is not None and row["status"] == "ready"
            if hit:
                row["status"] = "revoked"
                self.pauses.append({"reason": p["reason"], "resumed": False})
            return SimpleNamespace(first=lambda: (1,) if hit else None)
        if sql.startswith("update platform.clients set status = 'revoked'"):
            row["status"] = "revoked"
            return SimpleNamespace()
        if sql.startswith("insert into platform.client_pauses"):
            hit = bool(self.pauses) and not self.pauses[-1]["resumed"]
            if hit:
                self.pauses[-1]["resumed"] = True
            return SimpleNamespace(first=lambda: (1,) if hit else None)
        if "status = 'running'" in sql:
            return SimpleNamespace(first=lambda: (1,) if self.running else None)
        if sql.startswith("update platform.clients set status = 'deleting'"):
            row["status"] = "deleting"
        elif sql.startswith("delete from platform.provisioning_steps"):
            self.steps = []
        elif sql.startswith("insert into platform.provisioning_steps"):
            self.steps.append(p["step"])
        return SimpleNamespace()


@pytest.fixture
def make(rows: dict[str, Client], monkeypatch: pytest.MonkeyPatch) -> Any:
    async def detail(conn: Db, client_id: uuid.UUID) -> clients.ClientDetail:
        if conn.row is None:
            raise NotFound("No such client")
        steps = [
            clients.StepOut(
                step=s, seq=1, status="pending", attempts=0, last_error=None, updated_at=AT
            )
            for s in conn.steps
        ]
        return clients.ClientDetail(
            id=client_id,
            slug="pilot",
            name="Pilot",
            workspace_code="PILOT-1",
            template_key="qsr",
            status=conn.row["status"],
            stage="live",
            created_at=AT,
            last_release=None,
            steps=steps,
            releases=[],
        )

    monkeypatch.setattr(clients, "_detail", detail)

    def build(db: Db) -> tuple[TestClient, list[str]]:
        resolver = Resolver(FakeRegistry(rows))
        forgotten: list[str] = []
        resolver.forget = forgotten.append  # type: ignore[method-assign]
        app = create_app(resolver=resolver)
        app.state.platform = db
        api = TestClient(app)
        api.headers.update(bearer(token("owner", client=None)))
        return api, forgotten

    return build


def post(api: TestClient, action: str, **body: Any) -> Any:
    return api.post(f"/owner/clients/{ID}/{action}", json=body or None)


def test_a_pause_turns_access_off_at_once_and_a_resume_leaves_that_to_the_worker(make: Any) -> None:
    db = Db()
    api, forgotten = make(db)
    assert post(api, "revoke", reason=" unpaid bill ").status_code == 200
    assert db.row["status"] == "revoked" and forgotten == ["pilot"]
    assert db.pauses == [{"reason": "unpaid bill", "resumed": False}]
    assert post(api, "revoke", reason="again").status_code == 409
    assert post(api, "resume").status_code == 202
    assert db.row["status"] == "revoked"  # its deadlines move first (issue 732)
    again = post(api, "resume")
    assert again.json()["detail"] == "This client isn't paused, or is being resumed already"


def test_a_pause_needs_a_ready_client_and_a_reason(make: Any) -> None:
    api, _ = make(Db(status="provisioning"))
    response = post(api, "revoke", reason="unpaid bill")
    assert (response.status_code, response.json()["detail"]) == (
        409,
        "Only a ready client can be paused",
    )
    assert post(api, "revoke").status_code == 422
    assert post(api, "revoke", reason="  ").status_code == 422


def test_delete_needs_the_slug_and_replaces_the_steps_with_one_delete(make: Any) -> None:
    db = Db()
    api, forgotten = make(db)
    wrong = post(api, "delete", confirm="nope", reason="Closed")
    assert wrong.status_code == 422 and wrong.json()["errors"][0]["path"] == "/confirm"
    assert db.row["status"] == "ready"

    assert post(api, "delete", confirm="pilot", reason="Closed").status_code == 202
    assert (db.row["status"], db.steps) == ("deleting", [client_deletion.STEP])
    assert forgotten == ["pilot"] and db.log == [("delete_asked", "Closed")]
    again = post(api, "delete", confirm="pilot", reason="Closed")
    assert again.json()["detail"] == "This client is already being deleted"


def test_delete_waits_for_a_running_step(make: Any) -> None:
    db = Db(running=True)
    api, _ = make(db)
    refused = post(api, "delete", confirm="pilot", reason="Closed")
    assert (refused.status_code, db.row["status"]) == (409, "ready")


def test_a_live_client_is_kept_a_week_first(make: Any) -> None:
    """Issue 704. `test_client_deletion` has the rest, on the real schema."""
    db = Db(stage="live")
    api, forgotten = make(db)
    assert post(api, "delete", confirm="pilot").status_code == 422  # why?
    assert post(api, "delete", confirm="pilot", reason="Closed").status_code == 202
    assert (db.row["status"], db.steps) == ("revoked", ["seed_draft"])  # access off, all kept
    assert db.deletion and db.deletion["reason"] == "Closed" and forgotten == ["pilot"]
    releasing = Db(stage="releasing")
    api, _ = make(releasing)
    assert post(api, "delete", confirm="pilot", reason="Closed").status_code == 409


@pytest.mark.parametrize("action", ["revoke", "resume", "delete"])
def test_an_unknown_client_is_404(make: Any, action: str) -> None:
    db = Db()
    db.row = None
    api, _ = make(db)
    assert post(api, action, confirm="x", reason="x").status_code == 404

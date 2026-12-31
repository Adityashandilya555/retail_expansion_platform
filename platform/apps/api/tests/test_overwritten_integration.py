"""Issue 644: where one step replaced another's answer, on a real database (`-m integration`)."""

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from .conftest import bearer, token
from .test_checks_integration import Site, make  # noqa: F401
from .test_publish import vault_sql

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

ME = uuid.uuid4()


def case(*written: tuple[str | None, str, Any]) -> uuid.UUID:
    """A case whose values were saved in this order, each by (step, field, value)."""
    [(cid,)] = vault_sql(
        "qsr",
        "insert into app.cases (code, flow_key, process_instance_id, release_version, created_by)"
        " values (%s, 'store_launch', %s, 1, %s) returning id",
        f"T-{uuid.uuid4().hex[:6]}", str(uuid.uuid4()), ME,
    )  # fmt: skip
    for n, (step, field, value) in enumerate(written):
        sub = None
        if step is not None:
            [(sub,)] = vault_sql(
                "qsr",
                "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
                " release_version, values, status, submitted_by, idempotency_key)"
                " values (%s, %s, %s, 'zm:x', 1, '{}', 'committed', %s, %s) returning id",
                cid, step, str(uuid.uuid4()), ME, str(uuid.uuid4()),
            )  # fmt: skip
        vault_sql(
            "qsr",
            "insert into app.case_values (case_id, field, value, release_version, submission_id,"
            " at) values (%s, %s, %s::jsonb, 1, %s, now() + %s * interval '1 second')",
            cid, field, json.dumps(value), sub, n,
        )  # fmt: skip
    return cid


def test_each_replacement_is_counted_and_no_value_is_told(make: Callable[..., Site]) -> None:  # noqa: F811
    s = make("rehearsal")
    assert s.call("GET", "/overwritten") == []  # nothing is published
    s.call("POST", "/publish")
    rent = "monthly_rent"
    case(("start", rent, 71111), ("qsr_site_brief", rent, 72222), ("qsr_capex", rent, 73333))
    case(("start", rent, 71111), ("qsr_site_brief", rent, 72222))
    case(("start", rent, 71111), ("qsr_site_brief", rent, 71111))  # the same answer
    case(("start", rent, None), ("qsr_site_brief", rent, 72222))  # nothing to replace
    case(("qsr_site_brief", rent, 1), ("qsr_site_brief", rent, 2))  # sent back, done again
    case(("start", rent, 1), (None, rent, 2))  # a correction or an import
    found = s.call("GET", "/overwritten")
    assert [(f["first"], f["then"], f["times"], f["cases"]) for f in found] == [
        ("start", "qsr_site_brief", 2, 2),
        ("qsr_site_brief", "qsr_capex", 1, 1),
    ]
    [most, _] = found
    assert (most["field"], most["first_name"], most["then_name"]) == (
        rent, "Start form", "Site brief",
    )  # fmt: skip
    for value in ("71111", "72222", "73333"):
        assert value not in json.dumps(found)
    refused = s.http.get(
        f"/owner/clients/{s.id}/overwritten", headers=bearer(token("client", client=s.slug))
    )
    assert refused.status_code in (401, 403)

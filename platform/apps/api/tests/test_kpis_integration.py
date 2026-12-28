"""`app.wh_v2_stages` (S3-41, vault migration 0028) on the pilot vault (`-m integration`, the local
stack): Operaton history written as the engine would, then one row per stage run. A stage moved
back to once has two runs, parallel stages overlap, a skipped, a rejected and a sub-flow's stage,
and a reopened case's runs across both its main instances."""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import kpis
from zm_api.activity import _NEWEST

from .test_publish import VAULTS, vault_sql

pytestmark = pytest.mark.integration
MAIN = "zm_pilot__site"
SUB = "zm_pilot__sub__kyc"


def utc(minutes_ago: float) -> datetime:
    """Operaton's `timestamp`: UTC without a zone."""
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).replace(tzinfo=None)


def sql(statement: str, *params: Any) -> list[tuple]:
    return vault_sql("pilot", statement, *params)


def activity(
    root: str,
    proc: str,
    key: str,
    act: str,
    start: float,
    end: float | None,
    *,
    kind: str = "callActivity",
    state: int | None = None,
    called: str | None = None,
) -> str:
    id_ = f"{proc}-{act}-{start}"
    sql(
        "insert into operaton.act_hi_actinst (id_, proc_def_key_, proc_def_id_,"
        " root_proc_inst_id_, proc_inst_id_, execution_id_, act_id_, call_proc_inst_id_,"
        " act_type_, start_time_, end_time_, act_inst_state_)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        id_, key, f"{key}:1", root, proc, f"{proc}-x", act, called, kind, utc(start),
        None if end is None else utc(end), state,
    )  # fmt: skip
    return id_


@pytest.fixture(scope="module")
def seeded() -> Iterator[dict[str, uuid.UUID]]:
    run = uuid.uuid4().hex[:8]
    [(release,)] = sql("select coalesce(max(version), 0) + 100 from app.releases")
    sql(
        "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
        " process_keys, sha256) values (%s, %s, '{}', '{}', '{}', '{}', '{}', 'x')",
        release, f"kpi-{run}",
    )  # fmt: skip
    a, b = uuid.uuid4(), uuid.uuid4()
    pa, pb0, pb1 = f"kpi-{run}-a", f"kpi-{run}-b0", f"kpi-{run}-b1"
    for case, pid in ((a, pa), (b, pb1)):
        sql(
            "insert into app.cases (id, flow_key, code, release_version, process_instance_id,"
            " created_by) values (%s, 'site', %s, %s, %s, %s)",
            case, f"KPI-{pid}", release, pid, uuid.uuid4(),
        )  # fmt: skip
    sql("insert into app.case_instances (case_id, instance_id) values (%s, %s)", b, pb0)

    # case a: bd done; legal moved back to once (its first run cancelled by the move), then done;
    # design and pe in parallel; finance skipped (run_if); nso rejected; the kyc sub-flow's use
    # done and its id_check stage still running
    activity(pa, pa, MAIN, "call_bd", 100, 90)
    moved = activity(pa, pa, MAIN, "call_legal", 89, 85, state=2)
    activity(pa, pa, MAIN, "call_legal", 84, 70, called=f"{pa}-legal")
    # a decision block keyed `skip_check` inside Legal's own process: a gateway, not a stage
    activity(pa, f"{pa}-legal", f"{MAIN}__legal", "skip_check", 80, 80, kind="exclusiveGateway")
    activity(pa, pa, MAIN, "call_design", 69, 50)
    activity(pa, pa, MAIN, "call_pe", 69, 60)
    activity(pa, pa, MAIN, "skip_finance", 49, 49, kind="exclusiveGateway")
    activity(pa, pa, MAIN, "call_nso", 48, 40, called=f"{pa}-nso")
    sql(
        "insert into operaton.act_hi_varinst (id_, proc_inst_id_, root_proc_inst_id_, name_,"
        " var_type_, text_) values (%s, %s, %s, 'nso_result', 'string', 'rejected')",
        f"{pa}-nso-r", f"{pa}-nso", pa,
    )  # fmt: skip
    activity(pa, pa, MAIN, "call_kyc_step", 39, 30, called=f"{pa}-kyc")
    activity(pa, f"{pa}-kyc", SUB, "call_id_check", 38, None)
    activity(pa, f"{pa}-kyc", SUB, "skip_aml", 37.5, 37.5, kind="exclusiveGateway")  # run_if
    activity(pa, pa, MAIN, "some_task", 38, 37, kind="userTask")  # not a stage
    sql(
        "insert into app.case_repairs (case_id, action, stage, reason, by_user, by_kind,"
        " cancelled) values (%s, 'move', 'legal', 'redo', %s, 'client', %s)",
        a, uuid.uuid4(), json.dumps([{"activity_instance_id": moved, "stage": "legal"}]),
    )  # fmt: skip
    # case b: closed in bd on its first instance, reopened, bd running again
    activity(pb0, pb0, MAIN, "call_bd", 20, 15, state=2)
    activity(pb1, pb1, MAIN, "call_bd", 10, None)
    yield {"a": a, "b": b}
    roots = [pa, pb0, pb1]
    sql("delete from operaton.act_hi_actinst where root_proc_inst_id_ = any(%s)", roots)
    sql("delete from operaton.act_hi_varinst where root_proc_inst_id_ = any(%s)", roots)
    sql("delete from operaton.act_hi_procinst where root_proc_inst_id_ = any(%s)", roots)
    sql("delete from app.case_values where case_id = any(%s)", [a, b])
    sql("delete from app.cases where id = any(%s)", [a, b])
    sql("delete from app.releases where version = %s", release)


def rows(case: uuid.UUID, since: str = "-infinity") -> list[tuple]:
    return sql(
        "select stage, run, end_state, started_at, ended_at from app.wh_v2_stages(%s::timestamptz)"
        " where case_id = %s order by started_at, stage",
        since, case,
    )  # fmt: skip


def test_one_row_per_stage_run_with_how_it_ended(seeded: dict[str, uuid.UUID]) -> None:
    found = [(s, n, e) for s, n, e, *_ in rows(seeded["a"])]
    assert found == [
        ("bd", 1, "completed"),
        ("legal", 1, "moved"),
        ("legal", 2, "completed"),
        ("design", 1, "completed"),
        ("pe", 1, "completed"),
        ("finance", 1, "skipped"),
        ("nso", 1, "rejected"),
        ("kyc_step", 1, "completed"),
        ("id_check", 1, None),
        ("aml", 1, "skipped"),  # a sub-flow stage's skip; not Legal's block `skip_check`
    ]


def test_parallel_stages_overlap_and_a_skip_takes_no_time(seeded: dict[str, uuid.UUID]) -> None:
    times = {(s, n): (start, end) for s, n, _, start, end in rows(seeded["a"])}
    design, pe = times[("design", 1)], times[("pe", 1)]
    # each stage starts in its own job (async stage starts, S3-57), so parallel stages start
    # milliseconds apart: they overlap, and PE ends first
    assert max(design[0], pe[0]) < min(design[1], pe[1]) and pe[1] < design[1]
    skip = times[("finance", 1)]
    assert skip[0] == skip[1]


def test_a_reopened_cases_runs_span_its_instances(seeded: dict[str, uuid.UUID]) -> None:
    assert [(s, n, e) for s, n, e, *_ in rows(seeded["b"])] == [
        ("bd", 1, "closed"),
        ("bd", 2, None),
    ]


def test_since_returns_only_rows_changed_after_it(seeded: dict[str, uuid.UUID]) -> None:
    since = (datetime.now(UTC) - timedelta(minutes=12)).isoformat()
    assert [(s, n) for s, n, *_ in rows(seeded["b"], since)] == [("bd", 2)]


def test_the_activity_feed_calls_the_same_stages_finished(seeded: dict[str, uuid.UUID]) -> None:
    """S3-40's feed reads the engine's history itself, only as far back as it shows: the runs it
    calls done are the ones this function calls `completed`."""
    engine = create_engine(
        f"postgresql+psycopg://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
    )
    with engine.connect() as conn:  # never committed
        conn.execute(
            text(
                "insert into app.case_stage_imports (case_id, stage, started_at, ended_at)"
                " values (:a, 'survey', null, now() - interval '3 hours'), (:b, 'bd', now(), null)"
            ),
            seeded,
        )
        # the instance a reopened case runs on now, listed as an earlier one too: counted once
        conn.execute(
            text(
                "insert into app.case_instances (case_id, instance_id)"
                " select id, process_instance_id from app.cases where id = :a"
            ),
            seeded,
        )
        feed = conn.execute(
            text(_NEWEST), {"flow": None, "every": True, "codes": [], "n": 100_000}
        ).mappings()
        done = [(e["code"], e["what"], e["at"]) for e in feed if e["kind"] == "stage_done"]
        want = conn.execute(
            text(
                "select c.code, s.stage, s.ended_at from app.wh_v2_stages('-infinity') s"
                " join app.cases c on c.id = s.case_id where s.end_state = 'completed'"
            )
        ).all()
    assert sorted(done) == sorted(tuple(r) for r in want)
    assert {s for code, s, _ in done if code.endswith("-a")} >= {"survey", "legal", "kyc_step"}


def test_a_sum_reads_each_open_cases_latest_amount(seeded: dict[str, uuid.UUID]) -> None:
    """Issue 457, on the real tables: 1 L, and 5 L corrected to 2 L, are 3 L; by business status."""
    [(at,)] = sql("select now()")
    for case, field, value, minutes in (
        (seeded["a"], "token", 100_000, 30),
        (seeded["b"], "token", 500_000, 20),
        (seeded["b"], "token", 200_000, 10),
        (seeded["b"], "secret", 7, 10),
    ):
        sql(
            "insert into app.case_values (case_id, field, value, release_version, at)"
            " select id, %s, %s::jsonb, release_version, %s from app.cases where id = %s",
            field, json.dumps(value), at - timedelta(minutes=minutes), case,
        )  # fmt: skip
    sql(
        "update app.cases set status_key = 'signed', status_label = 'LOI signed' where id = %s",
        seeded["b"],
    )
    for case in seeded.values():  # both run
        sql(
            "insert into operaton.act_hi_procinst (id_, proc_inst_id_, root_proc_inst_id_,"
            " proc_def_key_, proc_def_id_, start_time_, state_) select process_instance_id,"
            " process_instance_id, process_instance_id, %s, %s, %s, 'ACTIVE' from app.cases"
            " where id = %s",
            MAIN, f"{MAIN}:1", utc(120), case,
        )  # fmt: skip
    sql("update app.cases set created_at = now() - interval '2 hours' where id = any(%s)",
        list(seeded.values()))  # fmt: skip

    async def load() -> kpis.Facts:
        engine = create_async_engine(
            f"postgresql+psycopg://postgres:postgres@localhost:{VAULTS['pilot']}/postgres"
        )
        try:
            async with engine.connect() as conn:
                return await kpis.load_facts(conn, ["token"])
        finally:
            await engine.dispose()

    facts = asyncio.run(load())
    assert "secret" not in {field for _, field in facts.values}  # no KPI reads it
    codes = {c for c, _ in facts.values if c.startswith("KPI-")}
    statuses = [{"key": "signed", "label": "Signed"}]
    flow = {"key": "site", "case_label": "Site", "stages": [], "statuses": statuses}
    wf = {"flows": [flow]}
    wf["fields"] = {"token": {"type": "currency", "label": "Token"}}  # type: ignore[assignment]
    kpi = {"key": "t", "label": "T", "type": "sum", "field": "token", "by": "status"}
    now = datetime.now(UTC)
    [out] = kpis.compute(wf, [kpi], facts.only(codes), now)
    assert (out.value, out.unit) == (300_000, "currency")
    assert [(g.label, g.value) for g in out.groups] == [
        ("LOI signed", 200_000),
        ("No status", 100_000),
    ]


def test_only_zm_api_may_call_it() -> None:
    [(api, anon)] = sql(
        "select has_function_privilege('zm_api', 'app.wh_v2_stages(timestamptz)', 'execute'),"
        " has_function_privilege('anon', 'app.wh_v2_stages(timestamptz)', 'execute')"
    )
    assert (api, anon) == (True, False)

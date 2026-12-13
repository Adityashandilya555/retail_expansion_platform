"""The numbers the retention decision needs (S3-60, #259): a summary of `platform.engine_history`,
the daily readings `history_size` records, per client. It reads the platform registry only.

    zm-worker history-report [--days 31] [--json]

Per client: the newest reading, the growth seen between the first and the newest reading in the
window (per 30 days, once the readings span MIN_SPAN) next to the job's own 30-day estimate, the
months until the history's growth takes the project's disk to WARN_AT at that rate, and the share
of `act_hi_detail` (variable updates), which option 3 of the ADR would cut. The decision itself
(an ADR amending D7) stays a person's: this prints evidence, never a verdict.
"""

import argparse
import json
import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

import psycopg

from zm_worker.dsn import libpq

WARN_AT = 0.70
"""The share of the project's disk the owner console warns at (#259)."""
MIN_SPAN = timedelta(days=7)
"""Readings closer together than this give no observed growth: one noisy day isn't a month."""
READY_SPAN = timedelta(days=28)
"""A month of readings: what the ADR asks for before it decides."""
MONTH = timedelta(days=30)
DETAIL = "act_hi_detail"


@dataclass
class Summary:
    client: str
    readings: int
    days: float
    """Between the first and the newest reading in the window."""
    operaton_bytes: int
    history_bytes: int
    estimated_growth_30d: int | None
    """The newest reading's own estimate (rows added in 30 days × bytes per row)."""
    observed_growth_30d: int | None
    """What `history_bytes` actually grew between the readings, per 30 days; None under MIN_SPAN."""
    disk_bytes: int | None
    """The project's disk and its used bytes, from the newest reading that has them."""
    disk_used_bytes: int | None
    months_to_warn: float | None
    """At the larger of the two growths, until the disk's used bytes reach WARN_AT; 0 when they
    already have; None without a disk size or any growth."""
    detail_share: float | None
    """act_hi_detail's share of the history, when it is among the largest tables kept."""
    ready: bool
    """The readings span a month: enough for the ADR."""


def summarize(rows: Iterable[Mapping[str, Any]]) -> list[Summary]:
    """`rows`: engine_history rows with the client's `slug`, in any order."""
    by_client: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_client.setdefault(r["slug"], []).append(r)
    out = []
    for slug, readings in sorted(by_client.items()):
        readings.sort(key=lambda r: r["measured_at"])
        first, last = readings[0], readings[-1]
        span: timedelta = last["measured_at"] - first["measured_at"]
        observed = (
            round((last["history_bytes"] - first["history_bytes"]) * (MONTH / span))
            if span >= MIN_SPAN
            else None
        )
        growth = max(
            (g for g in (observed, last["growth_bytes_30d"]) if g is not None), default=None
        )
        # a day the Management API didn't answer has a reading without the disk: the newest with it
        sized = next((r for r in reversed(readings) if r["disk_bytes"]), last)
        disk, used = sized["disk_bytes"], sized["disk_used_bytes"]
        months = None
        if disk and used is not None:
            room = WARN_AT * disk - used
            if room <= 0:
                months = 0.0
            elif growth and growth > 0:
                months = round(room / growth, 1)
        detail = next((t["bytes"] for t in last["largest"] or [] if t["name"] == DETAIL), None)
        history = last["history_bytes"]
        out.append(
            Summary(
                client=slug,
                readings=len(readings),
                days=round(span / timedelta(days=1), 1),
                operaton_bytes=last["operaton_bytes"],
                history_bytes=history,
                estimated_growth_30d=last["growth_bytes_30d"],
                observed_growth_30d=observed,
                disk_bytes=disk,
                disk_used_bytes=used,
                months_to_warn=months,
                detail_share=round(detail / history, 2) if detail is not None and history else None,
                ready=span >= READY_SPAN,
            )
        )
    return out


def _size(n: int | None) -> str:
    if n is None:
        return "?"
    for unit in ("B", "kB", "MB", "GB"):
        if abs(n) < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000  # type: ignore[assignment]
    return f"{n} GB"  # pragma: no cover


def markdown(found: list[Summary], days: int) -> str:
    """A table to paste into the ADR."""
    head = (
        "| Client | Readings | Days | Operaton | History | +30 d (est.) | +30 d (seen) | Disk used"
        " | Months to 70% | act_hi_detail | Month of data |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|\n"
    )
    lines = [
        f"| {s.client} | {s.readings} | {s.days} | {_size(s.operaton_bytes)}"
        f" | {_size(s.history_bytes)} | {_size(s.estimated_growth_30d)}"
        f" | {_size(s.observed_growth_30d)}"
        f" | {_size(s.disk_used_bytes)} of {_size(s.disk_bytes)}"
        f" | {'?' if s.months_to_warn is None else s.months_to_warn}"
        f" | {'?' if s.detail_share is None else f'{s.detail_share:.0%}'}"
        f" | {'yes' if s.ready else 'not yet'} |"
        for s in found
    ]
    if not lines:
        return f"No engine history readings in the last {days} days.\n"
    return head + "\n".join(lines) + f"\n\nReadings from the last {days} days.\n"


def read(conn: psycopg.Connection, days: int) -> list[Mapping[str, Any]]:
    cur = conn.execute(
        "select c.slug, h.measured_at, h.operaton_bytes, h.history_bytes, h.growth_bytes_30d,"
        " h.disk_bytes, h.disk_used_bytes, h.largest from platform.engine_history h"
        " join platform.clients c on c.id = h.client_id"
        " where h.measured_at > now() - make_interval(days => %(days)s)",
        {"days": days},
    )
    names = [d.name for d in cur.description or []]
    return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="zm-worker history-report")
    parser.add_argument("--days", type=int, default=31, help="the window read (default 31)")
    parser.add_argument("--json", action="store_true", help="JSON instead of a Markdown table")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    if not os.environ.get("PLATFORM_DATABASE_URL"):
        parser.error("set PLATFORM_DATABASE_URL")
    with psycopg.connect(libpq(os.environ["PLATFORM_DATABASE_URL"]), autocommit=True) as conn:
        found = summarize(read(conn, args.days))
    if args.json:
        sys.stdout.write(json.dumps([asdict(s) for s in found], indent=2) + "\n")
    else:
        sys.stdout.write(markdown(found, args.days))

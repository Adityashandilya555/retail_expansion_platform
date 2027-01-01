"""The sheet reader (S3-59): one `.xlsx` or `.csv` file as headers and rows, for every
import (sites, people, data lists). A Google Sheet is File → Download → .xlsx.
`.xlsx` is read with openpyxl in read-only mode (one tab, values not formulas);
`.csv` with the stdlib, UTF-8 (with or without a BOM) or Windows-1252, comma, semicolon
or tab separated.

The file is read as its lines (`lines`), each with its own number in the sheet; `headed` then
finds the headers among the first ones, or takes the line the person picked (issue 744).

Cells stay as the sheet holds them (text, numbers, dates, booleans), but for a number shown as a
percent, which is its text ("18%", not 0.18); the importer converts each to
its field's type with `convert`, which reads Indian number formats ("2,20,000", "₹ 1.5 L") and
day-first dates ("05/03/2025" is 5 March), as the sheets this replaces are written.

What a file may make the reader do is bounded (issue 675): what it unpacks to, the lines and columns
it holds, blank ones too, the text kept and the time taken. An uploaded one is read in a process of
its own (`read_apart`), whose memory is limited and which is stopped when it takes too long: some of
the work is openpyxl's, between two looks at the clock.
"""

import codecs
import contextlib
import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import time as clock
import zipfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher, get_close_matches
from itertools import zip_longest
from typing import Any

MAX_ROWS = 5000
"""Rows a sheet may have (after its header row)."""
MAX_BYTES = 20 * 1024 * 1024
"""A sheet file's size limit."""
MAX_UNPACKED = 50 * 1024 * 1024
"""What an `.xlsx`, which is a zip, may unpack to."""
MAX_LINES = 20_000
"""Rows read, blank ones too: a sheet often has formatted, empty rows below its data."""
MAX_COLUMNS = 300
MAX_TEXT = 20_000_000
"""Characters in all the cells kept: one long text may stand in many cells."""
MAX_LINE = 1_000_000
"""Characters in one line of a `.csv`."""
MAX_SECONDS = 20.0
"""Reading one sheet."""
KILL_AFTER = MAX_SECONDS + 10
"""When the process of `read_apart` is stopped, its start included."""
MAX_MEMORY = 1024 * 1024 * 1024
"""The address space of that process (on Linux)."""
TOO_MANY_ROWS = "The sheet has more than {} rows: split it"
TOO_MUCH = "The sheet takes too much to read: delete what you don't import, or split it"
PIECE = 64 * 1024
HEADER_LINES = 10
"""The first lines that aren't blank, among which the headers are looked for."""
ALIKE = 0.75
"""How alike a header and a field's name must be to be the same (`similarity`)."""
ROW = " row"
"""A stored row's own number in the sheet, under a name no header can have: they are stripped."""
NOT_XLSX = "This isn't an .xlsx file Excel or Google Sheets saved"

Cell = str | int | float | bool | date | datetime | None


class SheetError(ValueError):
    """The file can't be read as a sheet; the message says why, for the person."""


Line = tuple[int, list[Cell]]
"""A line's number in the sheet, as Excel shows it, and its cells up to the last with a value."""


@dataclass(frozen=True)
class Lines:
    """What a file holds, before one of its lines is taken as the headers."""

    lines: list[Line]
    """Those that aren't blank."""
    tabs: list[str]
    """The tabs the workbook shows; none for a `.csv`."""
    tab: str | None
    """The one read."""


@dataclass(frozen=True)
class Sheet:
    headers: list[str]
    rows: list[dict[str, Cell]]
    """Each row by header; a blank cell is None. Rows with every cell blank are left out."""
    numbers: list[int]
    """Each row's own number in the sheet."""
    header_row: int

    def stored(self) -> list[dict[str, Any]]:
        """The rows as the import keeps them, each with its number (`row_number`)."""
        return [{ROW: n} | jsonable(r) for n, r in zip(self.numbers, self.rows, strict=True)]


def row_number(row: Mapping[str, Any], i: int) -> int:
    """The number in the sheet of the stored `row`, the `i`th; by its place for one kept before
    rows had their number (issue 744)."""
    return row.get(ROW, i + 2)


def _headers(raw: list[Cell]) -> list[str]:
    """Blank headers become "Column N"; a repeat gets " (2)", " (3)"."""
    out: list[str] = []
    for i, h in enumerate(raw, start=1):
        name = str(h).strip() if h not in (None, "") else f"Column {i}"
        base, n = name, 2
        while name in out:
            name = f"{base} ({n})"
            n += 1
        out.append(name)
    return out


def _clean(v: Any) -> Cell:
    """A cell as it is kept: only what JSON and the database can hold."""
    if isinstance(v, str):
        # no NUL, and no half of a character pair, which a sheet can spell out (`_xD800_`)
        v = v.replace("\0", "").encode("utf-8", "replace").decode().strip()
        return v or None
    if isinstance(v, float) and not math.isfinite(v):
        raise SheetError("The sheet has a number that is too large to keep: correct it")
    if isinstance(v, timedelta):  # `[h]:mm`, which goes past 24 hours: "30:00"
        minutes, seconds = divmod(round(abs(v).total_seconds()), 60)
        sign, left = "-" if v < timedelta() else "", f":{seconds:02d}" if seconds else ""
        return f"{sign}{minutes // 60}:{minutes % 60:02d}{left}"
    if isinstance(v, time):  # a time-only cell: as text
        return v.isoformat()
    return v


def _table(lines: Iterable[Sequence[Any]], deadline: float) -> list[Line]:
    """The lines that aren't blank, within what a sheet may hold."""
    out: list[Line] = []
    kept = 0
    for n, line in enumerate(lines, start=1):
        if n > MAX_LINES:
            raise SheetError(
                "The sheet has too many rows, blank ones included: delete the empty rows below"
                " your data"
            )
        if len(line) > MAX_COLUMNS:
            raise SheetError(
                f"The sheet has more than {MAX_COLUMNS} columns: delete the ones you don't"
                " import, empty ones too"
            )
        if clock.monotonic() > deadline:
            raise SheetError("The sheet took too long to read: split it")
        # before any is cleaned, which copies it: one long text may stand in every cell
        said = sum(len(v) for v in line if isinstance(v, str))
        if kept + said > MAX_TEXT:
            raise SheetError("The sheet holds too much text: split it")
        cells = [_clean(v) for v in line]
        if all(v is None for v in cells):
            continue
        kept += said
        while cells[-1] is None:
            cells.pop()
        if len(out) == MAX_ROWS + HEADER_LINES:  # `headed` counts those below the headers
            raise SheetError(TOO_MANY_ROWS.format(MAX_ROWS))
        out.append((n, cells))
    return out


def _header_line(lines: list[Line], names: Iterable[str]) -> int:
    """Which of the first lines has the headers: the first of those with the most cells like one
    of `names`. Between equals, one no row below is wider than: a title over the headers is a cell
    or two, and headers named nothing like a field are still found under it."""
    wanted = sorted({n for x in names if (n := _norm(x))})
    widest, below = 0, [0] * len(lines)
    for i in range(len(lines) - 1, -1, -1):
        below[i], widest = widest, max(widest, len(lines[i][1]))

    def fit(i: int) -> tuple[int, bool]:
        cells = lines[i][1]
        said = [_norm(c[:200]) for c in cells if isinstance(c, str)]
        named = sum(1 for c in said if get_close_matches(c, wanted, 1, ALIKE))
        return named, len(cells) >= below[i]

    return max(range(max(1, min(HEADER_LINES, len(lines) - 1))), key=fit)


def headed(lines: list[Line], names: Iterable[str] = (), row: int | None = None) -> Sheet:
    """The lines as headers and the rows below them. The headers are line number `row`, else the
    one found by the `names` a header may have (`_header_line`); what is above them is left out."""
    if not lines:
        raise SheetError("The sheet is empty")
    if row is None:
        at = _header_line(lines, names)
    else:
        found = next((i for i, (n, _) in enumerate(lines) if n == row), None)
        if found is None:
            raise SheetError(f"Row {row} is blank: pick another one for the headers")
        at = found
    header_row, first = lines[at]
    headers, below = _headers(first), lines[at + 1 :]
    if len(below) > MAX_ROWS:
        raise SheetError(TOO_MANY_ROWS.format(MAX_ROWS))
    if wide := next((n for n, cells in below if len(cells) > len(headers)), None):
        raise SheetError(f"Row {wide} has more cells than the header row")
    rows = [dict(zip_longest(headers, cells)) for _, cells in below]
    return Sheet(headers, rows, [n for n, _ in below], header_row)


def first_headed(lines: list[Line]) -> Sheet | None:
    """The lines read by the first of them that can have the headers, with rows below it."""
    for n, _ in lines[: min(HEADER_LINES, len(lines) - 1)]:
        with contextlib.suppress(SheetError):
            return headed(lines, row=n)
    return None


def _text(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Excel's "Unicode text"
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _lines(body: str) -> Iterator[str]:
    for line in io.StringIO(body):
        if len(line) > MAX_LINE:
            raise SheetError("A line of the file is too long: check that it is a .csv")
        yield line


def _csv(data: bytes, deadline: float) -> list[Line]:
    body = _text(data)
    first = body.split("\n", 1)[0]
    delimiter = max((",", ";", "\t"), key=first.count)
    try:
        return _table(csv.reader(_lines(body), delimiter=delimiter), deadline)
    except csv.Error as e:
        raise SheetError(
            "This .csv can't be read: open it in a spreadsheet and save it again"
        ) from e


def _unpacked(data: bytes) -> io.BytesIO:
    """The `.xlsx` with its parts unpacked, or a refusal before openpyxl sees it. The sizes it
    states are looked at first, then what is really unpacked is counted, a piece at a time: a part
    may hold more than it states."""
    too_big = SheetError(
        f"The sheet is over {MAX_UNPACKED // (1024 * 1024)} MB once opened: delete what you"
        " don't import, or split it"
    )
    out, total = io.BytesIO(), 0
    with zipfile.ZipFile(io.BytesIO(data)) as packed, zipfile.ZipFile(out, "w") as plain:
        parts = packed.infolist()
        # the only packings Excel and Google Sheets write
        if any(
            p.flag_bits & 0x1 or p.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            for p in parts
        ):
            raise SheetError(NOT_XLSX)
        if sum(p.file_size for p in parts) > MAX_UNPACKED:
            raise too_big
        for p in parts:
            with packed.open(p) as part, plain.open(p.filename, "w") as to:
                while piece := part.read(PIECE):
                    total += len(piece)
                    if total > MAX_UNPACKED:
                        raise too_big
                    to.write(piece)
    out.seek(0)
    return out


_LITERAL = re.compile(r'"[^"]*"|\\.')
"""Text in a number format, a percent sign too: it is shown, and says nothing of the number."""


def _seen(cell: Any) -> Any:
    """An openpyxl cell's value; a number shown as a percent as that text, which is what the person
    wrote: 0.18 as "18%"."""
    v = cell.value
    if type(v) not in (int, float) or not cell.has_style:
        return v
    try:
        shown = _LITERAL.sub("", cell.number_format or "")
    except IndexError:  # a style the workbook doesn't have
        return v
    if "%" not in shown or not math.isfinite(v):
        return v
    return f"{v * 100:.10f}".rstrip("0").rstrip(".") + "%"


def _xlsx(data: bytes, deadline: float, tab: str | None = None) -> Lines:
    """The tab named `tab`, else the first the workbook shows that has rows under a first line."""
    from openpyxl import load_workbook  # only an import that has an .xlsx loads it

    try:
        book = load_workbook(_unpacked(data), read_only=True, data_only=True)
        try:
            shown = [ws for ws in book.worksheets if ws.sheet_state == "visible"]
            tabs = [ws.title for ws in shown]
            if tab is not None and tab not in tabs:
                raise SheetError(f"The workbook has no tab {tab!r}")
            found: list[Line] = []
            for ws in shown:
                if tab in (None, ws.title):
                    ws.reset_dimensions()  # the size a sheet states may be far from its data
                    found = _table(([_seen(c) for c in row] for row in ws.iter_rows()), deadline)
                    if tab is not None or len(found) > 1:
                        return Lines(found, tabs, ws.title)
            return Lines(found, tabs, tabs[-1] if tabs else None)
        finally:
            book.close()
    except SheetError:
        raise
    except MemoryError as e:
        raise SheetError(TOO_MUCH) from e
    except Exception as e:  # noqa: BLE001 - a broken file fails in openpyxl in any way
        raise SheetError(NOT_XLSX) from e


def _kind(name: str) -> str:
    kind = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if kind not in ("csv", "xlsx"):
        raise SheetError("Upload an .xlsx or .csv file (a Google Sheet: File → Download → .xlsx)")
    return kind


def lines(name: str, data: bytes, tab: str | None = None) -> Lines:
    """A file's lines from its name and bytes, those of the `tab` named; SheetError for anything
    else. For an upload, `read_apart`."""
    deadline = clock.monotonic() + MAX_SECONDS
    if len(data) > MAX_BYTES:
        raise SheetError(f"The file is over {MAX_BYTES // (1024 * 1024)} MB")
    if _kind(name) == "csv":
        return Lines(_csv(data, deadline), [], None)
    return _xlsx(data, deadline, tab)


def read(name: str, data: bytes) -> Sheet:
    """A file's `lines` with its headers found, read in this process."""
    return headed(lines(name, data).lines)


def read_apart(name: str, data: bytes, tab: str | None = None) -> Lines:
    """The `lines` of an uploaded sheet, a date as its ISO text, read by `main` in a process of its
    own, which gets none of this one's secrets. It blocks for up to `KILL_AFTER`: call it from a
    thread."""
    keep = {k: v for k in ("PATH", "PYTHONPATH") if (v := os.environ.get(k))}
    try:
        done = subprocess.run(  # noqa: S603 - this module, by this interpreter
            [sys.executable, "-m", "zm_api.sheets", _kind(name), str(MAX_MEMORY), json.dumps(tab)],
            input=data, capture_output=True, timeout=KILL_AFTER, env=keep, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired as e:
        raise SheetError("The sheet took too long to read: split it") from e
    try:
        found = json.loads(done.stdout)
    except ValueError as e:  # it was stopped, as when its memory ran out
        raise SheetError(TOO_MUCH) from e
    if "error" in found:
        raise SheetError(found["error"])
    return Lines([(n, cells) for n, cells in found["lines"]], found["tabs"], found["tab"])


def main(kind: str, memory: str, tab: str) -> None:
    """The process of `read_apart`: the file on stdin, what it holds or why not on stdout."""
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (int(memory), int(memory)))
    try:
        found = lines(f"sheet.{kind}", sys.stdin.buffer.read(), json.loads(tab))
        # a date as its ISO text, as `jsonable` keeps it
        said = json.dumps(vars(found), allow_nan=False, default=lambda v: v.isoformat())
    except (SheetError, MemoryError) as e:
        said = json.dumps({"error": str(e) if isinstance(e, SheetError) else TOO_MUCH})
    sys.stdout.write(said)


# --- cells to field values -----------------------------------------------------------------------

_SCALE = {"l": 100_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000}
_SCALE |= {"cr": 10_000_000, "crore": 10_000_000, "crores": 10_000_000, "k": 1_000}
_NUMBER = re.compile(r"^(-?\d+(?:\.\d+)?)\s*([a-z]*)$")


def number(v: Cell) -> int | float | None:
    """A number from a cell: 220000, "2,20,000", "₹ 2,20,000", "Rs. 1.5 L", "2 Cr", "(500)"; None
    when it isn't one."""
    if isinstance(v, bool) or v is None or isinstance(v, date):
        return None
    if isinstance(v, int | float):
        return v
    s = v.strip().lower()
    negative = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    for sign in ("₹", "rs.", "rs", "inr"):
        s = s.removeprefix(sign).strip()
    s = s.replace(",", "").replace(" ", "")
    m = _NUMBER.match(s)
    if m is None or (m.group(2) and m.group(2) not in _SCALE):
        return None
    found = float(m.group(1)) * _SCALE.get(m.group(2), 1)
    if not math.isfinite(found):
        return None
    found = -found if negative else found
    return int(found) if found.is_integer() else found


_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}


def _year(y: int) -> int:
    return y + 2000 if y < 100 else y


def as_date(v: Cell) -> date | None:
    """A date from a cell: a date cell, "2025-03-05", day first "05/03/2025", "5-3-25",
    "5 Mar 2025", "05-Mar-2025"; None when it isn't one."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if not isinstance(v, str):
        return None
    s = v.strip()
    try:
        return datetime.fromisoformat(s).date()
    except ValueError:
        pass
    parts = [p for p in re.split(r"[\s/.,-]+", s.lower()) if p]
    if len(parts) != 3:
        return None
    d, m, y = parts
    month = _MONTHS.get(m) if not m.isdigit() else int(m)
    try:
        return date(_year(int(y)), month or 0, int(d))
    except ValueError:
        return None


_YES = {"yes", "y", "true", "1", "done", "✓"}
_NO = {"no", "n", "false", "0", "not done"}


def as_bool(v: Cell) -> bool | None:
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float):
        return bool(v) if v in (0, 1) else None
    s = str(v or "").strip().lower()
    return True if s in _YES else False if s in _NO else None


def as_text(v: Cell) -> str:
    """A cell as the person sees it: a date as YYYY-MM-DD, 220000.0 as 220000."""
    if isinstance(v, datetime) and v.time() == time():
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return "" if v is None else str(v)


def convert(kind: str, v: Cell) -> tuple[Any, str | None]:
    """A cell as a value of a field or column of type `kind`, or the problem with it. A blank cell
    is (None, None): the importer decides whether a blank is allowed."""
    if v is None:
        return None, None
    if kind in {"number", "currency", "integer", "percent"}:
        percent = kind == "percent" and isinstance(v, str)
        found = number(str(v).strip().removesuffix("%") if percent else v)
        if found is None:
            return None, f"{as_text(v)!r} isn't a number"
        if kind == "integer" and not float(found).is_integer():
            return None, f"{as_text(v)!r} isn't a whole number"
        return found, None
    if kind == "date":
        d = as_date(v)
        return (d.isoformat(), None) if d else (None, f"{as_text(v)!r} isn't a date")
    if kind in {"yes_no", "boolean"}:
        b = as_bool(v)
        return (b, None) if b is not None else (None, f"{as_text(v)!r} isn't yes or no")
    return as_text(v), None


def jsonable(row: Mapping[str, Cell]) -> dict[str, Any]:
    """A row as JSON can keep it: a date as its ISO text."""
    return {k: v.isoformat() if isinstance(v, date) else v for k, v in row.items() if v is not None}


# --- headers to fields ---------------------------------------------------------------------------


def _norm(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", s.lower().replace("_", " ")))


def similarity(header: str, key: str, label: str) -> float:
    """How alike a header is to a field (its key or label), 0..1."""
    h = _norm(header[:200])
    if not h:
        return 0.0
    names = {_norm(key), _norm(label)}
    if h in names or h.replace(" ", "") in {n.replace(" ", "") for n in names}:
        return 1.0
    return max(SequenceMatcher(None, h, n).ratio() for n in names)


def suggest(
    headers: Iterable[str], fields: Mapping[str, str], threshold: float = ALIKE
) -> dict[str, str]:
    """header → field key for the headers alike enough to a field (`fields`: key → label), best
    pairs first, each field at most once."""
    pairs = sorted(
        (
            (similarity(h, k, label), i, h, k)
            for i, h in enumerate(headers)
            for k, label in fields.items()
        ),
        key=lambda p: (-p[0], p[1]),
    )
    out: dict[str, str] = {}
    for score, _, h, k in pairs:
        if score < threshold:
            break
        if h not in out and k not in out.values():
            out[h] = k
    return out


def distinct(rows: Iterable[Mapping[str, Cell]], header: str, limit: int = 50) -> list[str]:
    """The column's distinct non-blank values as text, in first-seen order, at most `limit`."""
    seen: dict[str, None] = {}
    for r in rows:
        v = r.get(header)
        if v is not None:
            seen.setdefault(as_text(v), None)
            if len(seen) >= limit:
                break
    return list(seen)


if __name__ == "__main__":
    main(*sys.argv[1:])

"""S3-59: the sheet reader — .xlsx and .csv, cell types, Indian numbers, day-first dates, and
header matching."""

import csv
import io
import json
import re
import struct
import sys
import tracemalloc
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from openpyxl import Workbook

from zm_api import sheets


def xlsx(rows: list[list]) -> bytes:
    book = Workbook()
    ws = book.active
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_xlsx_keeps_types_and_skips_blank_rows() -> None:
    data = xlsx(
        [
            [None],
            ["Site", "Rent", "LOI date", "Open", None],
            ["Indiranagar", 220000, datetime(2025, 3, 5), True],
            [None, None, None, None],
            ["  HSR  ", "2,20,000", "05/03/2025", "no"],
        ]
    )
    sheet = sheets.read("sites.XLSX", data)
    assert sheet.headers == ["Site", "Rent", "LOI date", "Open"]
    assert sheet.rows[0] == {
        "Site": "Indiranagar",
        "Rent": 220000,
        "LOI date": datetime(2025, 3, 5),
        "Open": True,
    }
    assert sheet.rows[1]["Site"] == "HSR"
    assert len(sheet.rows) == 2


def test_csv_with_bom_semicolons_and_repeated_headers() -> None:
    body = "﻿Site;City;City;\nA;Pune;;\n".encode()
    sheet = sheets.read("x.csv", body)
    assert sheet.headers == ["Site", "City", "City (2)"]
    assert sheet.rows == [{"Site": "A", "City": "Pune", "City (2)": None}]


def test_csv_in_windows_1252_and_blank_headers() -> None:
    sheet = sheets.read("x.csv", "Caf\xe9,,Rent\nA,b,1\n".encode("cp1252"))
    assert sheet.headers == ["Café", "Column 2", "Rent"]


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("x.pdf", b"x", "Upload an .xlsx or .csv"),
        ("x", b"x", "Upload an .xlsx or .csv"),
        ("x.xlsx", b"not a zip", "isn't an .xlsx"),
        ("x.csv", b"\n\n", "empty"),
        ("x.csv", b"a,b\n1,2,3\n", "more cells than the header"),
    ],
)
def test_unreadable_files_say_why(name: str, data: bytes, message: str) -> None:
    with pytest.raises(sheets.SheetError, match=message):
        sheets.read(name, data)


def test_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sheets, "MAX_ROWS", 2)
    with pytest.raises(sheets.SheetError, match="more than 2 rows"):
        sheets.read("x.csv", b"a\n1\n2\n3\n")
    monkeypatch.setattr(sheets, "MAX_BYTES", 3)
    with pytest.raises(sheets.SheetError, match="over"):
        sheets.read("x.csv", b"a\n1\n")


SMALL = xlsx([["Site", "Rent"], ["A", 1], [None], [None], ["B", 2]])


def refused(name: str, data: bytes) -> str:
    with pytest.raises(sheets.SheetError) as why:
        sheets.read(name, data)
    return str(why.value)


def rezipped(data: bytes, how: int = zipfile.ZIP_DEFLATED, **parts: bytes) -> bytes:
    """The workbook packed another way, with the parts whose name ends in a key replaced."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as old, zipfile.ZipFile(out, "w", how) as new:
        for name in old.namelist():
            key = name.rsplit("/", 1)[-1].removesuffix(".xml")
            new.writestr(name, parts.get(key, old.read(name)))
    return out.getvalue()


def test_an_unpacked_size_over_the_limit_is_refused_before_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 675."""
    monkeypatch.setattr("openpyxl.load_workbook", lambda *_, **__: pytest.fail("opened it"))
    monkeypatch.setattr(sheets, "MAX_UNPACKED", 1000)
    assert "once opened" in refused("x.xlsx", SMALL)


def understated(data: bytes, part: str, more: bytes) -> bytes:
    """The workbook with `more` after what `part` states it holds, by its size and its checksum."""
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        real = next(i for i in book.infolist() if i.filename.endswith(part))
        body = book.read(real)
    out = bytearray(rezipped(data, **{part.removesuffix(".xml"): body + more}))
    with zipfile.ZipFile(io.BytesIO(out)) as made:
        long = next(i for i in made.infolist() if i.filename.endswith(part))
    was = struct.pack("<LLL", long.CRC, long.compress_size, long.file_size)
    assert out.count(was) == 2  # beside the part, and in the list at the end
    return bytes(out.replace(was, struct.pack("<LLL", real.CRC, long.compress_size, len(body))))


def test_a_part_that_holds_more_than_it_states_unpacks_no_more_than_that() -> None:
    """Issue 675: openpyxl reads some parts whole, and would unpack all of it."""
    data = understated(SMALL, "sheet1.xml", b" " * 60_000_000)
    assert len(data) < 200_000
    tracemalloc.start()
    try:
        assert sheets.read("x.xlsx", data) == sheets.read("x.xlsx", SMALL)
        assert tracemalloc.get_traced_memory()[1] < 20_000_000
    finally:
        tracemalloc.stop()


def test_what_is_really_unpacked_is_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    """One part listed many times states its size each time, but a list may leave that out."""
    monkeypatch.setattr("openpyxl.load_workbook", lambda *_, **__: pytest.fail("opened it"))
    monkeypatch.setattr(sheets, "sum", lambda _: 0, raising=False)  # what it states: nothing
    monkeypatch.setattr(sheets, "MAX_UNPACKED", 1000)
    assert "once opened" in refused("x.xlsx", SMALL)


def test_the_text_is_counted_before_any_of_it_is_copied() -> None:
    long = " " + "x" * 1_000_000 + " "
    tracemalloc.start()
    try:
        with pytest.raises(sheets.SheetError, match="too much text"):
            sheets._table([[long] * 300], deadline=float("inf"))
        assert tracemalloc.get_traced_memory()[1] < 1_000_000
    finally:
        tracemalloc.stop()


def test_what_json_cant_hold_is_text_or_said() -> None:
    """Issue 675: never a 500."""
    long = xlsx([["Site", "Shift", "Late"], ["A", timedelta(hours=30), timedelta(minutes=-90)]])
    assert sheets.read("x.xlsx", long).rows == [{"Site": "A", "Shift": "30:00", "Late": "-1:30"}]
    for codec in ("utf-16", "utf-16-be"):
        body = ("" if codec == "utf-16" else "\ufeff") + "Site\tCity\nCaf\u00e9\tPune\n"
        [row] = sheets.read("x.csv", body.encode(codec)).rows
        assert row == {"Site": "Caf\u00e9", "City": "Pune"}
    [row] = sheets.read("x.csv", b"Site,B\0\nA\0,\0\n").rows
    assert row == {"Site": "A", "B": None}
    with pytest.raises(sheets.SheetError, match="too large"):
        sheets._table([["Rent"], [float("inf")]], deadline=float("inf"))
    assert sheets._clean("a\ud800b") == "a?b"
    assert sheets.number("9" * 400) is None


def test_an_upload_is_read_in_a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 675: what it says is what `read` does; one that takes too long is stopped."""
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "kept from it")
    data = xlsx(
        [["Site", "Opens", "Rent"], ["Caf\u00e9", datetime(2025, 3, 5), 2.5], ["B", None, 1]]
    )
    assert sheets.read_apart("Sites.XLSX", data) == sheets.Lines(
        [
            (1, ["Site", "Opens", "Rent"]),
            (2, ["Caf\u00e9", "2025-03-05T00:00:00", 2.5]),
            (3, ["B", None, 1]),
        ],
        ["Sheet"],
        "Sheet",
    )
    with pytest.raises(sheets.SheetError, match="no tab"):
        sheets.read_apart("x.xlsx", data, "-\0 \u0930")
    for name, bad, said in (
        ("x.csv", b"a\n" + b"," * 400, "more than 300 columns"),
        ("x.xlsx", b"PK", "isn't an .xlsx"),
        ("x.pdf", b"", "Upload an .xlsx"),
    ):
        with pytest.raises(sheets.SheetError, match=said):
            sheets.read_apart(name, bad)
    with monkeypatch.context() as m:
        m.setattr(sheets, "KILL_AFTER", 0.001)
        with pytest.raises(sheets.SheetError, match="too long to read"):
            sheets.read_apart("x.xlsx", data)


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux holds a process to it")
def test_a_reader_out_of_memory_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sheets, "MAX_MEMORY", 60 * 1024 * 1024)
    with pytest.raises(sheets.SheetError, match="takes too much"):
        sheets.read_apart("x.csv", b"a\n" + b"x," * 9_000_000)


def test_a_part_packed_another_way_is_refused() -> None:
    assert len(sheets.read("x.xlsx", rezipped(SMALL)).rows) == 2
    assert refused("x.xlsx", rezipped(SMALL, zipfile.ZIP_BZIP2)) == sheets.NOT_XLSX


@pytest.mark.parametrize(
    ("name", "data"), [("x.xlsx", SMALL), ("x.csv", b"a,b\n1,2\n,\n,\n3,4\n")], ids=["xlsx", "csv"]
)
def test_blank_rows_count_as_rows_read(
    monkeypatch: pytest.MonkeyPatch, name: str, data: bytes
) -> None:
    monkeypatch.setattr(sheets, "MAX_LINES", 5)
    assert len(sheets.read(name, data).rows) == 2
    monkeypatch.setattr(sheets, "MAX_LINES", 4)
    assert "blank ones included" in refused(name, data)


@pytest.mark.parametrize(
    ("name", "data"), [("x.xlsx", SMALL), ("x.csv", b"a,b\n1,2\n")], ids=["xlsx", "csv"]
)
def test_too_many_columns_too_much_text_and_too_long_a_read_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, data: bytes
) -> None:
    for limit, value, said in (
        ("MAX_COLUMNS", 1, "more than 1 columns"),
        ("MAX_TEXT", 1, "too much text"),
        ("MAX_SECONDS", -1.0, "took too long"),
    ):
        with monkeypatch.context() as m:
            m.setattr(sheets, limit, value)
            assert said in refused(name, data)
    assert sheets.read(name, data).rows


def test_a_csv_that_cant_be_read_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    long = b"a\n" + b"x" * (csv.field_size_limit() + 1)
    assert "save it again" in refused("x.csv", long)
    monkeypatch.setattr(sheets, "MAX_LINE", 10)
    assert "line of the file is too long" in refused("x.csv", b"a\n" + b"x" * 11)


@pytest.mark.parametrize("part", ["workbook", "sheet1", "[Content_Types]"])
def test_a_broken_workbook_is_a_sheet_error(part: str) -> None:
    broken = rezipped(SMALL, **{part: b"<worksheet><sheetData><row><c"})
    assert refused("x.xlsx", broken) == sheets.NOT_XLSX


def test_a_wrong_stated_area_still_imports() -> None:
    with zipfile.ZipFile(io.BytesIO(SMALL)) as book:
        found = book.read("xl/worksheets/sheet1.xml")
    wide = re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="A1:XFD1048576"', found)
    assert wide != found
    assert sheets.read("x.xlsx", rezipped(SMALL, sheet1=wide)) == sheets.read("x.xlsx", SMALL)


@pytest.mark.parametrize(
    ("cell", "found"),
    [
        (220000, 220000),
        (12.5, 12.5),
        ("2,20,000", 220000),
        ("₹ 2,20,000", 220000),
        ("Rs. 1.5 L", 150000),
        ("2 Cr", 20000000),
        ("1.5 lakh", 150000),
        ("12k", 12000),
        ("(500)", -500),
        ("-3.25", -3.25),
        ("INR 1,000", 1000),
        ("abc", None),
        ("12 apples", None),
        (True, None),
        (None, None),
        (date(2025, 1, 1), None),
    ],
)
def test_numbers(cell: sheets.Cell, found: float | None) -> None:
    assert sheets.number(cell) == found


AMOUNTS = json.loads(
    (Path(__file__).parents[3] / "packages/schema/tests/fixtures/amount_cases.json").read_text()
)


@pytest.mark.parametrize("case", AMOUNTS["cases"], ids=lambda c: repr(c["text"]))
def test_amounts_read_as_a_currency_field_reads_them(case: dict) -> None:
    """#338: the cases @zm/forms' `amountOf` is held to, so an import and a typed amount agree."""
    assert sheets.number(case["text"]) == case["amount"]


@pytest.mark.parametrize(
    ("cell", "found"),
    [
        (datetime(2025, 3, 5, 10), date(2025, 3, 5)),
        (date(2025, 3, 5), date(2025, 3, 5)),
        ("2025-03-05", date(2025, 3, 5)),
        ("2025-03-05T00:00:00", date(2025, 3, 5)),
        ("05/03/2025", date(2025, 3, 5)),
        ("5-3-25", date(2025, 3, 5)),
        ("5 Mar 2025", date(2025, 3, 5)),
        ("05-Sept-2025", date(2025, 9, 5)),
        ("31/02/2025", None),
        ("March 2025", None),
        ("5 Foo 2025", None),
        (45000, None),
    ],
)
def test_dates_are_day_first(cell: sheets.Cell, found: date | None) -> None:
    assert sheets.as_date(cell) == found


def test_convert_by_type() -> None:
    assert sheets.convert("currency", "2,20,000") == (220000, None)
    assert sheets.convert("number", "x")[1] == "'x' isn't a number"
    assert sheets.convert("integer", "1.5")[1] == "'1.5' isn't a whole number"
    assert sheets.convert("integer", "3") == (3, None)
    assert sheets.convert("date", "05/03/2025") == ("2025-03-05", None)
    assert sheets.convert("date", "soon")[1] == "'soon' isn't a date"
    assert sheets.convert("yes_no", "Y") == (True, None)
    assert sheets.convert("yes_no", 0) == (False, None)
    assert sheets.convert("yes_no", 7)[1] == "'7' isn't yes or no"
    assert sheets.convert("yes_no", "maybe")[1] == "'maybe' isn't yes or no"
    assert sheets.convert("text", 220000.0) == ("220000", None)
    assert sheets.convert("text", None) == (None, None)


def test_as_text_and_jsonable() -> None:
    assert sheets.as_text(datetime(2025, 3, 5)) == "2025-03-05"
    assert sheets.as_text(datetime(2025, 3, 5, 9, 30)) == "2025-03-05T09:30:00"
    assert sheets.as_text(date(2025, 3, 5)) == "2025-03-05"
    assert sheets.as_text(False) == "No"
    assert sheets.as_text(None) == ""
    assert sheets.jsonable({"a": date(2025, 3, 5), "b": None, "c": 1}) == {
        "a": "2025-03-05",
        "c": 1,
    }


def test_headers_are_matched_to_fields_once_each() -> None:
    fields = {"city": "City", "monthly_rent": "Monthly rent", "area_sqft": "Area (sq ft)"}
    found = sheets.suggest(["Site", "CITY", "Monthly Rent", "Area sq ft", "City (2)"], fields)
    assert found == {"CITY": "city", "Monthly Rent": "monthly_rent", "Area sq ft": "area_sqft"}
    assert sheets.similarity("", "a", "b") == 0.0
    assert sheets.similarity("monthly_rent", "monthly_rent", "x") == 1.0


def test_distinct_values() -> None:
    rows = [{"s": "LOI signed"}, {"s": None}, {"s": "Launched"}, {"s": "LOI signed"}]
    assert sheets.distinct(rows, "s") == ["LOI signed", "Launched"]
    assert sheets.distinct(rows, "s", limit=1) == ["LOI signed"]


# --- issue 744: a sheet as the person sees it ----------------------------------------------------


def styled(cells: dict[str, tuple[object, str]], **more: dict[str, object]) -> bytes:
    """A workbook with `cells` (A1 → value, number format), and a tab of plain cells per `more`."""
    book = Workbook()
    for at, (value, fmt) in cells.items():
        book.active[at] = value
        book.active[at].number_format = fmt
    for title, plain in more.items():
        tab = book.create_sheet(title)
        for at, value in plain.items():
            tab[at] = value
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_a_percent_cell_is_read_as_it_is_shown() -> None:
    data = styled(
        {
            "A1": ("Share", "General"),
            "A2": (0.18, "0%"),
            "A3": (0.07, "0.00%"),
            "A4": (0.18, "General"),
            "A5": (18, '0"%"'),  # the sign is only text: the cell holds 18
            "A6": ("18%", "General"),
            "A7": (1, "[Red]0%"),
        }
    )
    found = [r["Share"] for r in sheets.read("x.xlsx", data).rows]
    assert found == ["18%", "7%", 0.18, 18, "18%", "100%"]
    assert [sheets.convert("percent", v) for v in found] == [
        (n, None) for n in (18, 7, 0.18, 18, 18, 100)
    ]
    assert sheets.convert("percent", " 12.5 % ") == (12.5, None)
    assert sheets.convert("percent", "%")[1] == "'%' isn't a number"
    # any other number is refused, as its form refuses it: 18 and 0.18 are both guesses
    assert sheets.convert("number", "18%")[1] == "'18%' isn't a number"


def test_each_row_keeps_its_own_number() -> None:
    data = xlsx([["Site"], [None], [None], ["A"], [None], ["B"]])
    for name, body in (("x.xlsx", data), ("x.csv", b"Site,\n,\n\nA,\n,\nB,\n")):
        sheet = sheets.read(name, body)
        assert sheet.numbers == [4, 6]
        assert [sheets.row_number(r, i) for i, r in enumerate(sheet.stored())] == [4, 6]
    assert sheets.row_number({"Site": "A"}, 0) == 2  # one kept before rows had numbers
    with pytest.raises(sheets.SheetError, match="Row 5 has more cells"):
        sheets.read("x.csv", b"a,b\n\n\n1,2\n1,2,3\n")


NAMES = ["Site name", "City", "Monthly rent"]


def test_the_headers_are_the_line_with_the_most_names() -> None:
    body = b"Site list 2026,,\nBy,Asha,\n\nSite Name,City,Rent monthly\nA,Pune,5\n"
    lines = sheets.lines("x.csv", body).lines
    sheet = sheets.headed(lines, NAMES)
    assert (sheet.header_row, sheet.headers) == (4, ["Site Name", "City", "Rent monthly"])
    assert (sheet.numbers, sheet.rows[0]["City"]) == ([5], "Pune")
    # the first line when no line has a name
    plain = sheets.lines("x.csv", b"a,b\n1,2\n").lines
    assert sheets.headed(plain, NAMES).header_row == 1


def test_a_title_over_headers_nobody_knows_doesnt_stop_the_upload() -> None:
    """Else the person never sees the lines to pick from."""
    lines = sheets.lines("x.csv", b"Our sites,,\nxx,yy,zz\n1,2,3\n4,5,6\n").lines
    assert sheets.headed(lines, NAMES).header_row == 2


def test_a_picked_header_line_is_taken_or_refused() -> None:
    lines = sheets.lines("x.csv", b"City,Site name\nxx,yy\n\nA,Pune\n").lines
    assert sheets.headed(lines, NAMES, 2).headers == ["xx", "yy"]
    with pytest.raises(sheets.SheetError, match="Row 3 is blank"):
        sheets.headed(lines, NAMES, 3)


def test_the_tabs_a_workbook_shows_and_the_one_read() -> None:
    cover = {"A1": ("Our sites", "General")}
    data = styled(cover, Sites={"A1": "Site", "A2": "A"}, Old={"A1": "Site", "A2": "B"})
    found = sheets.lines("x.xlsx", data)  # the cover has no rows
    assert (found.tabs, found.tab) == (["Sheet", "Sites", "Old"], "Sites")
    assert sheets.lines("x.xlsx", data, "Old").lines == [(1, ["Site"]), (2, ["B"])]
    assert sheets.lines("x.csv", b"a\n1\n").tabs == []
    with pytest.raises(sheets.SheetError, match="no tab 'Gone'"):
        sheets.lines("x.xlsx", data, "Gone")

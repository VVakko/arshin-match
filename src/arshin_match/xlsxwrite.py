"""The «Аршин» result sheet (AGENTS.md "Result format").

The matching answer (``arshin_match.match.run_match``) is rendered as a 19-column
sheet appended to a *copy* of the billing workbook; the input file is never
modified and every foreign sheet, table object and style is preserved
byte-for-byte.

Two writers share one row builder (:func:`build_arshin_rows`), so they cannot
drift apart:

* :func:`write_arshin_sheet` — the fast path: the generic :func:`write_sheet`
  doing direct XML surgery inside the xlsx zip (~2 s per 60k rows), also
  reused by :mod:`arshin_match.final` for the «Финал» sheet.  Every archive
  part is copied unchanged; only ``xl/workbook.xml``, its rels,
  ``[Content_Types].xml`` and ``styles.xml`` are patched, the stale
  ``xl/calcChain.xml`` is dropped (Excel rebuilds it), and the new sheet part
  is added.  Date styles (built-in ``numFmtId`` 14 ``mm-dd-yy`` and 22
  ``m/d/yy h:mm``) are looked up in ``styles.xml`` and appended when missing.
* :func:`write_arshin_sheet_openpyxl` — the slow ``openpyxl`` reference used
  for cross-checking (and for reading results).

Column semantics: «Код объекта»/«Тип ПУ из Биллинга»/«Модификация ПУ
из Биллинга» are ``INDEX/MATCH`` formulas into the billing sheet (empty when
the billing export has no such column); «Наименование»/«Производитель» come
from ``arshin.grsi`` (an empty registry leaves them empty — the LEFT JOIN
never drops rows); «Пригоден» is ``valid_date >= today``; control characters
``[\\x00-\\x08\\x0b-\\x0c\\x0e-\\x1f]`` never reach the sheet.
"""

from __future__ import annotations

import datetime as dt
import re
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

import openpyxl
from openpyxl.utils import get_column_letter

SHEET_NAME = "Аршин"

HEADERS = (
    "№ строки",
    "Номер договора",
    "Код объекта",
    "ID",
    "№ реестра",
    "Наименование",
    "Обозначение типа",
    "Тип ПУ из Биллинга",
    "Модификация ПУ из Биллинга",
    "Модификация",
    "Зав. номер",
    "Дата поверки",
    "Действ. до",
    "Пригоден",
    "Поверитель",
    "№ документа",
    "Производитель",
    "Время сохранения",
    "Поисковый запрос",
)

WIDTHS = (11, 17, 19, 12, 12, 80, 26, 22, 40, 46, 16, 12, 12, 10, 40, 30, 16, 17, 16)

DATE_FMT = "mm-dd-yy"  # built-in numFmtId 14
DATETIME_FMT = "m/d/yy h:mm"  # built-in numFmtId 22

# Excel serial epoch (1900 date system with the 29 Feb 1900 bug).
_EPOCH = dt.date(1899, 12, 30)

# Control characters must never reach the sheet (AGENTS.md "Data and Excel").
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")

# Long legal-form names are shortened in «Производитель» (reference behaviour).
_ABBREV = (
    ("Акционерное общество", "АО"),
    ("Общество с ограниченной ответственностью", "ООО"),
    ("Федеральное государственное бюджетное учреждение", "ФГБУ"),
    ("Государственное предприятие", "ГП"),
    ("Унитарное предприятие", "УП"),
)
_MAKER_MAX = 120


class XlsxWriteError(RuntimeError):
    """The result workbook could not be written."""


@dataclass(frozen=True)
class Formula:
    """A formula cell (stored without the leading ``=``)."""

    text: str


@dataclass(frozen=True)
class DateCell:
    """A date cell formatted ``mm-dd-yy``."""

    value: dt.date


@dataclass(frozen=True)
class DateTimeCell:
    """A datetime cell formatted ``m/d/yy h:mm``."""

    value: dt.datetime


@dataclass(frozen=True)
class ArshinLayout:
    """Where the INDEX/MATCH formulas point inside the billing sheet.

    ``key_col`` is the billing column holding the row numbers the formulas
    match on; ``kod_col``/``tip_col``/``model_col`` feed «Код объекта»,
    «Тип ПУ из Биллинга» and «Модификация ПУ из Биллинга» — ``None`` means the
    billing export has no such column and the result cell stays empty.
    """

    billing_sheet: str = "Биллинг"
    key_col: str = "A"
    kod_col: str | None = None
    tip_col: str | None = None
    model_col: str | None = None


def clean_text(value: object) -> str:
    """Cell value -> plain string without control characters."""
    if value is None:
        return ""
    return _CONTROL_RE.sub("", str(value)).strip()


def short_maker(name: object) -> str:
    """Registry maker name with legal-form abbreviations, capped in length."""
    text = clean_text(name)
    for full, short in _ABBREV:
        text = text.replace(full, short)
    return text[:_MAKER_MAX]


def _as_date(value: object) -> dt.date | None:
    """Coerce a match-table date (date/datetime/ISO string/None) to a date."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return dt.date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _records(matches: object) -> list[dict]:
    """Accept a pyarrow table or a sequence of dicts as the row source."""
    if hasattr(matches, "to_pylist"):  # pa.Table
        return matches.to_pylist()
    return [dict(row) for row in matches]


def _index_formula(layout: ArshinLayout, column: str, row: int) -> Formula:
    sheet = _quote_sheet(layout.billing_sheet)
    return Formula(
        f"INDEX({sheet}!${column}:${column},"
        f"MATCH($A{row},{sheet}!${layout.key_col}:${layout.key_col},0))"
    )


def build_arshin_rows(
    matches: object,
    *,
    layout: ArshinLayout = ArshinLayout(),
    dogovor: Mapping[int, str] | None = None,
    now: dt.datetime | None = None,
    today: dt.date | None = None,
) -> list[list[object]]:
    """Render the matching answer into 19 typed cells per record.

    Cell values are ``int`` (number), ``str`` (text, empty means "no cell"),
    :class:`Formula`, :class:`DateCell`, :class:`DateTimeCell` or ``None``.
    ``matches`` is a pyarrow table (``run_match`` output) or a list of dicts
    with the same keys.
    """
    now = (now or dt.datetime.now()).replace(microsecond=0)
    today = today or dt.date.today()
    records = _records(matches)
    rows: list[list[object]] = []
    for i, rec in enumerate(records):
        row = i + 2  # sheet row (row 1 is the header)
        row_no = int(rec.get("row_no") or 0)
        valid = _as_date(rec.get("valid_date"))
        verification = _as_date(rec.get("verification_date"))
        rows.append(
            [
                row_no,
                clean_text((dogovor or {}).get(row_no, "")),
                _index_formula(layout, layout.kod_col, row) if layout.kod_col else "",
                clean_text(rec.get("vri_id")),
                clean_text(rec.get("mit_number")),
                clean_text(rec.get("grsi_title")),
                clean_text(rec.get("mit_notation")),
                _index_formula(layout, layout.tip_col, row) if layout.tip_col else "",
                (
                    _index_formula(layout, layout.model_col, row)
                    if layout.model_col
                    else ""
                ),
                clean_text(rec.get("mi_modification")),
                clean_text(rec.get("mi_number")),
                DateCell(verification) if verification else "",
                DateCell(valid) if valid else "",
                1 if (valid is not None and valid >= today) else 0,
                clean_text(rec.get("org_title")),
                clean_text(rec.get("result_docnum")),
                short_maker(rec.get("maker")),
                DateTimeCell(now),
                clean_text(rec.get("serial")),
            ]
        )
    return rows


# -- fast writer: direct XML surgery inside the zip ---------------------------------


def _quote_sheet(name: str) -> str:
    """Quote a sheet name for use inside a formula."""
    return "'" + name.replace("'", "''") + "'"


_XF_RE = re.compile(r"<xf\b[^>]*/>|<xf\b.*?</xf>", re.S)
_CELL_XFS_RE = re.compile(r'(<cellXfs count=")(\d+)("\s*>)(.*?)</cellXfs>', re.S)


def _ensure_date_styles(styles_xml: str) -> tuple[str, int, int]:
    """Return ``(styles_xml, date_style, datetime_style)`` cellXfs indexes.

    Reuses existing cell styles with the built-in number formats 14/22 and
    appends fresh ones when the workbook has none.
    """
    match = _CELL_XFS_RE.search(styles_xml)
    if not match:
        raise XlsxWriteError("styles.xml has no <cellXfs> block")
    prefix, count, gt, block = match.groups()
    count = int(count)
    xfs = _XF_RE.findall(block)
    indexes: list[int] = []
    additions: list[str] = []
    for num_fmt in ("14", "22"):
        index = next(
            (i for i, xf in enumerate(xfs) if f'numFmtId="{num_fmt}"' in xf), None
        )
        if index is None:
            index = count + len(additions)
            additions.append(
                f'<xf numFmtId="{num_fmt}" fontId="0" fillId="0" borderId="0" '
                f'xfId="0" applyNumberFormat="1"/>'
            )
        indexes.append(index)
    if additions:
        styles_xml = (
            styles_xml[: match.start()]
            + f"{prefix}{count + len(additions)}{gt}"
            + block
            + "".join(additions)
            + "</cellXfs>"
            + styles_xml[match.end() :]
        )
    return styles_xml, indexes[0], indexes[1]


def _remove_named_sheet(
    workbook_xml: str, rels_xml: str, ct_xml: str, sheet_name: str
) -> tuple[str, str, str, str | None]:
    """Drop an existing sheet with this name; return the part it used."""
    removed_part: str | None = None
    for element in re.findall(r"<sheet\b[^>]*/>", workbook_xml):
        if f'name="{escape(sheet_name)}"' not in element:
            continue
        workbook_xml = workbook_xml.replace(element, "")
        rid = re.search(r'r:id="([^"]+)"', element)
        if rid:
            for rel in re.findall(r"<Relationship\b[^>]*/>", rels_xml):
                if f'Id="{rid.group(1)}"' not in rel:
                    continue
                rels_xml = rels_xml.replace(rel, "")
                target = re.search(r'Target="([^"]+)"', rel)
                if target:
                    removed_part = "xl/" + target.group(1).lstrip("/")
                    ct_xml = re.sub(
                        rf'<Override PartName="/{re.escape(removed_part)}"[^>]*/>',
                        "",
                        ct_xml,
                    )
        break
    return workbook_xml, rels_xml, ct_xml, removed_part


def _c_str(ref: str, value: str) -> str:
    if not value:
        return ""
    return (
        f'<c r="{ref}" t="inlineStr"><is>'
        f'<t xml:space="preserve">{escape(value)}</t></is></c>'
    )


def _c_num(ref: str, value: int) -> str:
    return f'<c r="{ref}"><v>{int(value)}</v></c>'


def _c_formula(ref: str, formula: Formula) -> str:
    return f'<c r="{ref}"><f>{escape(formula.text)}</f></c>'


def _excel_serial(value: dt.date | dt.datetime) -> str:
    day = value.date() if isinstance(value, dt.datetime) else value
    days = (day - _EPOCH).days
    if isinstance(value, dt.datetime):
        frac = (value.hour * 3600 + value.minute * 60 + value.second) / 86400
        # repr() round-trips the float exactly, otherwise openpyxl loses seconds
        return repr(days + frac) if frac else str(days)
    return str(days)


def _c_date(ref: str, style: int, value: dt.date | dt.datetime) -> str:
    return f'<c r="{ref}" s="{style}"><v>{_excel_serial(value)}</v></c>'


def _cell_xml(ref: str, value: object, styles: tuple[int, int]) -> str:
    if isinstance(value, Formula):
        return _c_formula(ref, value)
    if isinstance(value, DateTimeCell):
        return _c_date(ref, styles[1], value.value)
    if isinstance(value, DateCell):
        return _c_date(ref, styles[0], value.value)
    if isinstance(value, bool):
        return _c_num(ref, int(value))
    if isinstance(value, int):
        return _c_num(ref, value)
    if isinstance(value, str):
        return _c_str(ref, value)
    return ""


def _sheet_xml(
    records: list[list[object]],
    styles: tuple[int, int],
    headers: Sequence[str] = HEADERS,
    widths: Sequence[int] = WIDTHS,
) -> str:
    columns = [chr(ord("A") + i) for i in range(len(headers))]
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships">',
        f'<dimension ref="A1:{columns[-1]}{len(records) + 1}"/>',
        '<sheetViews><sheetView workbookViewId="0"/></sheetViews>',
        '<sheetFormatPr defaultRowHeight="15"/>',
        "<cols>"
        + "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in enumerate(widths, 1)
        )
        + "</cols>",
        "<sheetData>",
    ]
    parts.append(
        '<row r="1">'
        + "".join(_c_str(f"{c}1", h) for c, h in zip(columns, headers, strict=True))
        + "</row>"
    )
    for i, values in enumerate(records):
        row = i + 2
        cells = "".join(
            _cell_xml(f"{c}{row}", value, styles)
            for c, value in zip(columns, values, strict=True)
        )
        parts.append(f'<row r="{row}">{cells}</row>')
    parts.append("</sheetData></worksheet>")
    return "".join(parts)


@dataclass(frozen=True)
class SheetSpec:
    """One sheet to append: name, typed-cell rows, headers and widths."""

    name: str
    records: list[list[object]]
    headers: Sequence[str] = HEADERS
    widths: Sequence[int] = WIDTHS


def write_sheets(src: Path | str, dst: Path | str, sheets: Sequence[SheetSpec]) -> dict:
    """Append (or replace) several sheets of typed cells in a copy of ``src``.

    The generic fast writer behind the «Аршин» and «Финал» sheets: foreign
    parts are copied byte-for-byte, an existing sheet with the same name is
    replaced.  Returns a small report dict.
    """
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise XlsxWriteError("refusing to write the result over the input file")
    zin = zipfile.ZipFile(src)
    try:
        names = zin.namelist()
        workbook_xml = zin.read("xl/workbook.xml").decode("utf-8")
        rels_xml = zin.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        ct_xml = zin.read("[Content_Types].xml").decode("utf-8")
        styles_xml = zin.read("xl/styles.xml").decode("utf-8")

        styles_xml, date_style, dt_style = _ensure_date_styles(styles_xml)
        skip = {"xl/calcChain.xml"}
        for spec in sheets:
            (
                workbook_xml,
                rels_xml,
                ct_xml,
                removed_part,
            ) = _remove_named_sheet(workbook_xml, rels_xml, ct_xml, spec.name)
            if removed_part:
                skip.add(removed_part)

        sheet_id = max(int(x) for x in re.findall(r'sheetId="(\d+)"', workbook_xml)) + 1
        rid_n = max(int(x) for x in re.findall(r'Id="rId(\d+)"', rels_xml)) + 1
        part_n = 1 + max(
            (
                int(m.group(1))
                for m in re.finditer(r"xl/worksheets/sheet(\d+)\.xml", "\n".join(names))
            ),
            default=0,
        )

        new_parts: dict[str, bytes] = {}
        for i, spec in enumerate(sheets):
            rid = f"rId{rid_n + i}"
            part = f"xl/worksheets/sheet{part_n + i}.xml"
            workbook_xml = workbook_xml.replace(
                "</sheets>",
                f'<sheet name="{escape(spec.name)}" sheetId="{sheet_id + i}" '
                f'r:id="{rid}"/></sheets>',
            )
            rels_xml = rels_xml.replace(
                "</Relationships>",
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/'
                f'officeDocument/2006/relationships/worksheet" '
                f'Target="{part.removeprefix("xl/")}"/></Relationships>',
            )
            ct_xml = ct_xml.replace(
                "</Types>",
                f'<Override PartName="/{part}" ContentType="application/vnd.'
                f'openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
            )
            sheet_xml = _sheet_xml(
                spec.records, (date_style, dt_style), spec.headers, spec.widths
            ).encode("utf-8")
            new_parts[part] = sheet_xml
        # A stale calcChain would not know the new formulas — Excel rebuilds it.
        ct_xml = re.sub(r"<Override PartName=\"/xl/calcChain\.xml\"[^>]*/>", "", ct_xml)

        patched = {
            "xl/workbook.xml": workbook_xml.encode("utf-8"),
            "xl/_rels/workbook.xml.rels": rels_xml.encode("utf-8"),
            "[Content_Types].xml": ct_xml.encode("utf-8"),
            "xl/styles.xml": styles_xml.encode("utf-8"),
        }
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename in skip:
                    continue
                data = patched.get(item.filename) or zin.read(item.filename)
                zout.writestr(item.filename, data)
            for part, sheet_xml in new_parts.items():
                zout.writestr(part, sheet_xml)
    finally:
        zin.close()
    return {
        "sheets": [{"sheet": spec.name, "rows": len(spec.records)} for spec in sheets],
        "out": str(dst),
    }


def write_sheet(
    src: Path | str,
    dst: Path | str,
    records: list[list[object]],
    *,
    sheet_name: str,
    headers: Sequence[str] = HEADERS,
    widths: Sequence[int] = WIDTHS,
) -> dict:
    """Append (or replace) one sheet of typed cells in a copy of ``src``."""
    result = write_sheets(src, dst, [SheetSpec(sheet_name, records, headers, widths)])
    return {"sheet": sheet_name, "rows": len(records), "out": result["out"]}


def write_arshin_sheet(
    src: Path | str,
    dst: Path | str,
    matches: object,
    *,
    layout: ArshinLayout = ArshinLayout(),
    dogovor: Mapping[int, str] | None = None,
    sheet_name: str = SHEET_NAME,
    now: dt.datetime | None = None,
    today: dt.date | None = None,
) -> dict:
    """Append the «Аршин» sheet to a copy of ``src`` -> ``dst`` via zip XML."""
    records = build_arshin_rows(
        matches, layout=layout, dogovor=dogovor, now=now, today=today
    )
    return write_sheet(src, dst, records, sheet_name=sheet_name)


# -- openpyxl reference writer ---------------------------------------------------------


def write_arshin_sheet_openpyxl(
    src: Path | str,
    dst: Path | str,
    matches: object,
    *,
    layout: ArshinLayout = ArshinLayout(),
    dogovor: Mapping[int, str] | None = None,
    sheet_name: str = SHEET_NAME,
    now: dt.datetime | None = None,
    today: dt.date | None = None,
) -> dict:
    """Reference implementation of :func:`write_arshin_sheet` using openpyxl.

    Produces the same «Аршин» sheet (values, formulas, number formats) but
    rewrites the whole workbook — slow, kept for cross-checking and as the
    readable baseline.
    """
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise XlsxWriteError("refusing to write the result over the input file")
    records = build_arshin_rows(
        matches, layout=layout, dogovor=dogovor, now=now, today=today
    )
    workbook = openpyxl.load_workbook(src)
    try:
        if sheet_name in workbook.sheetnames:
            del workbook[sheet_name]
        ws = workbook.create_sheet(sheet_name)
        ws.append(list(HEADERS))
        for i, width in enumerate(WIDTHS, 1):
            ws.column_dimensions[get_column_letter(i)].width = width
        for values in records:
            ws.append([_openpyxl_cell(value) for value in values])
            row = ws.max_row
            if isinstance(values[11], DateCell):
                ws[f"L{row}"].number_format = DATE_FMT
            if isinstance(values[12], DateCell):
                ws[f"M{row}"].number_format = DATE_FMT
            ws[f"R{row}"].number_format = DATETIME_FMT
        workbook.save(dst)
    finally:
        workbook.close()
    return {"sheet": sheet_name, "rows": len(records), "out": str(dst)}


def _openpyxl_cell(value: object) -> object:
    if isinstance(value, Formula):
        return f"={value.text}"
    if isinstance(value, (DateCell, DateTimeCell)):
        return value.value
    if value == "":
        return None
    return value

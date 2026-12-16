"""The «Финал» sheet: exactly one row per billing row (AGENTS.md "Result format").

The matching answer holds several verification records per billing row;
«Финал» compresses them to a single row per billing row by taking the
maximum over the priority tuple:

0. meter-likeness — a «Счетчик»/«Счётчик» title beats АИИС and test
   installations («Установки для поверки счетчиков» and the like);
1. agreement of the designation/modification with the billing
   «Тип ПУ»/«Модель» — a record whose type matches the billing card
   describes the billed meter, a non-matching one is a serial-number
   collision with some other device (short serials collide across
   manufacturers in the 582M-row registry), so it must not outrank the
   billed type on date alone;
2. a currently valid verification beats an expired one;
3. the freshest verification date;
4. determinism: registry number, then modification (ascending in the key).

The «Однозначность» column counts the distinct registry numbers among
all candidate records of the serial: 1 means the serial identifies one
type, > 1 means the join is ambiguous and the chosen row is a guess.
The reason column states the model agreement explicitly
(«модель совпала»/«модель не совпала»).

The meter criterion reads ``mit_title`` — the title the calibrated filter
(AGENTS.md "Matching rules") saw; the «Наименование» column shows
``grsi_title`` exactly as on the «Аршин» sheet (an empty registry leaves it
empty).  Every billing row gets a row: rows without any hit keep the result
columns empty and «нет совпадений» as the reason, so the sheet has exactly
as many rows as the billing list.  The sheet is appended to a *copy* of the
billing workbook through the generic zip-XML writer
:func:`arshin_match.xlsxwrite.write_sheet`; the input file is never touched.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .xlsxwrite import DateCell, _as_date, _records, clean_text, write_sheet

FINAL_SHEET = "Финал"

FINAL_HEADERS = (
    "№ строки",
    "Номер договора",
    "Серийный номер",
    "Тип ПУ из Биллинга",
    "Модель из Биллинга",
    "№ реестра",
    "Наименование",
    "Обозначение типа",
    "Модификация",
    "Дата поверки",
    "Действ. до",
    "Пригоден",
    "Однозначность",
    "Основание выбора",
)

FINAL_WIDTHS = (11, 17, 16, 24, 40, 12, 80, 26, 46, 12, 12, 10, 14, 30)

# Reason for a billing row the matching query returned nothing for.
NO_HIT = "нет совпадений"

# Calibrated «meter-likeness» prefixes (uppercased, whitespace-free).
_METER_PREFIXES = ("СЧЕТЧИК", "СЧЁТЧИК")


def norm_key(value: object) -> str:
    """Whitespace-free uppercase comparison key (the reference ``norm``)."""
    return re.sub(r"\s+", "", str(value or "")).upper()


def is_meter(title: object) -> bool:
    """Whether a verification title names the meter itself.

    True when the normalized title starts with «Счетчик»/«Счётчик»; АИИС,
    test installations and other accessories are False (calibrated rule).
    """
    return norm_key(title).startswith(_METER_PREFIXES)


# Cyrillic letters that collide with Latin ones in real registry strings
# («СЕ 101» vs «CE101», «СМ40x» vs «SM402DS»); folded to Latin for
# comparison so a real agreement is not lost on the alphabet mix-up.
_HOMOGLYPHS = str.maketrans(dict(zip("АВЕКМНОРСТУХ", "ABEKMHOPCTYX", strict=True)))

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9А-Я]")


def cmp_key(value: object) -> str:
    """Aggressive comparison key for model strings.

    :func:`norm_key` plus «Ё»→«Е», Cyrillic/Latin homoglyph folding and
    punctuation removal, so registry dirt (quoted designations like
    ``"МИРТЕК-32-РУ"``, ``CE101`` vs «СЕ 101») stops hiding a real
    agreement between the registry type and the billing card.
    """
    folded = norm_key(value).replace("Ё", "Е").translate(_HOMOGLYPHS)
    return _NON_ALNUM_RE.sub("", folded)


def model_match(
    tip: object, model: object, notation: object, modification: object
) -> bool:
    """Whether the record agrees with the billing «Тип ПУ»/«Модель».

    Designation: at least 4 significant characters and its first 6 start
    «Тип ПУ» or «Модель»; modification: at least 6 characters and its first
    6 start «Модель» (reference ``model_match``).  Both sides go through
    :func:`cmp_key` first (quotes, punctuation, Ё and Latin/Cyrillic
    look-alikes are neutralized).
    """
    nt, md = cmp_key(notation), cmp_key(modification)
    t, m = cmp_key(tip), cmp_key(model)
    if len(nt) >= 4 and (t.startswith(nt[:6]) or m.startswith(nt[:6])):
        return True
    if len(md) >= 6 and m.startswith(md[:6]):
        return True
    return False


def final_key(
    record: Mapping,
    *,
    tip: object = "",
    model: object = "",
    today: dt.date | None = None,
) -> tuple:
    """The calibrated comparison key of one match record (maximum wins)."""
    today = today or dt.date.today()
    verification = _as_date(record.get("verification_date"))
    valid = _as_date(record.get("valid_date"))
    return (
        is_meter(record.get("mit_title")),
        model_match(
            tip, model, record.get("mit_notation"), record.get("mi_modification")
        ),
        bool(valid and valid >= today),
        verification or dt.date.min,
        clean_text(record.get("mit_number")),
        clean_text(record.get("mi_modification")),
    )


def pick_final_record(
    records: Sequence[Mapping],
    *,
    tip: object = "",
    model: object = "",
    today: dt.date | None = None,
) -> Mapping:
    """The single best record among one billing row's matches."""
    records = list(records)
    if not records:
        raise ValueError("no records to pick from")
    return max(records, key=lambda r: final_key(r, tip=tip, model=model, today=today))


def _field(row: object, name: str) -> object:
    """Read a billing field from a ``BillingRow`` or a plain mapping."""
    if isinstance(row, Mapping):
        return row.get(name, "")
    return getattr(row, name, "")


def build_final_rows(
    billing_rows: Sequence[object],
    matches: object,
    *,
    today: dt.date | None = None,
) -> list[list[object]]:
    """Render «Финал»: one row per billing row, in billing order.

    ``billing_rows`` are :class:`~arshin_match.match.BillingRow` objects (or
    mappings with the same keys); ``matches`` is the matching answer
    (pyarrow table or list of dicts).  Cell values follow the
    :mod:`arshin_match.xlsxwrite` conventions (``int``/``str``/
    :class:`~arshin_match.xlsxwrite.DateCell`, empty string means "no cell").
    """
    today = today or dt.date.today()
    by_row: dict[int, list[dict]] = {}
    for record in _records(matches):
        by_row.setdefault(int(record.get("row_no") or 0), []).append(record)
    rows: list[list[object]] = []
    for billing in billing_rows:
        row_no = int(_field(billing, "row_no") or 0)
        tip = clean_text(_field(billing, "tip"))
        model = clean_text(_field(billing, "model"))
        row: list[object] = [
            row_no,
            clean_text(_field(billing, "dogovor")),
            clean_text(_field(billing, "serial")),
            tip,
            model,
        ]
        records = by_row.get(row_no)
        if not records:
            row.extend(["", "", "", "", "", "", "", "", NO_HIT])
            rows.append(row)
            continue
        best = pick_final_record(records, tip=tip, model=model, today=today)
        verification = _as_date(best.get("verification_date"))
        valid = _as_date(best.get("valid_date"))
        is_valid = bool(valid and valid >= today)
        matched = model_match(
            tip, model, best.get("mit_notation"), best.get("mi_modification")
        )
        # distinct registry numbers among all candidates: 1 = the serial
        # identifies one type, > 1 = the join is ambiguous.
        ambiguity = len({clean_text(r.get("mit_number")) for r in records})
        row.extend(
            [
                clean_text(best.get("mit_number")),
                clean_text(best.get("grsi_title")),
                clean_text(best.get("mit_notation")),
                clean_text(best.get("mi_modification")),
                DateCell(verification) if verification else "",
                DateCell(valid) if valid else "",
                1 if is_valid else 0,
                ambiguity,
                ("действующая" if is_valid else "последняя поверка")
                + (", модель совпала" if matched else ", модель не совпала"),
            ]
        )
        rows.append(row)
    return rows


def write_final_sheet(
    src: Path | str,
    dst: Path | str,
    billing_rows: Sequence[object],
    matches: object,
    *,
    sheet_name: str = FINAL_SHEET,
    today: dt.date | None = None,
) -> dict:
    """Append the «Финал» sheet to a copy of ``src`` -> ``dst`` via zip XML."""
    records = build_final_rows(billing_rows, matches, today=today)
    return write_sheet(
        src,
        dst,
        records,
        sheet_name=sheet_name,
        headers=FINAL_HEADERS,
        widths=FINAL_WIDTHS,
    )

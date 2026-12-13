"""Calibrated matching rules (AGENTS.md "Matching rules").

These rules were calibrated against a reference built from the ФГИС API;
changing any of them requires written justification and re-measurement —
never change them silently.  The title keywords are defined once, here, and
feed both the Python predicate and the SQL fragment builders, so the two
implementations cannot drift apart and no call site carries magic strings.
"""

from __future__ import annotations

import re

_WHITESPACE_RE = re.compile(r"\s+")

# Title keywords (upper-case Russian literals — translation is impossible).
# ``upperUTF8``/``str.upper`` do not fold ``Ё`` into ``Е``, so the ``СЧЁТЧИК``
# spelling must stay a separate condition.
KEY_ELECTR = "ЭЛЕКТР"
KEY_ENERG = "ЭНЕРГ"
KEY_COUNTER = "СЧЕТЧИК"
KEY_COUNTER_YO = "СЧЁТЧИК"
KEY_WATT_HOUR = "ВАТТ-ЧАС"
KEY_HEAT = "ТЕПЛ"
KEY_STATIC = "СТАТИЧ"
KEY_PHASE = "ФАЗ"


def normalize_serial(serial: str | None) -> str:
    """Normalize a factory serial number.

    Strip all whitespace, upper-case, drop leading zeros; an empty result
    becomes ``"0"``.  This is the join key on both sides of the match.
    """
    return _WHITESPACE_RE.sub("", serial or "").upper().lstrip("0") or "0"


def serial_norm_sql(column: str) -> str:
    r"""SQL expression mirroring :func:`normalize_serial` in ClickHouse.

    The emitted SQL contains the literal ``'\\s+'``: ClickHouse unescapes
    string literals, so the regex the server evaluates is ``\s+`` (unlike
    DuckDB, where this escaping silently fails — AGENTS.md).
    """
    return f"ltrim(upperUTF8(replaceRegexpAll({column}, '\\\\s+', '')), '0')"


def is_power_meter(title: str | None) -> bool:
    """Python mirror of :func:`electricity_filter_sql`.

    Used by tests and local tooling; the production filter runs in SQL so it
    can be pushed into the ``poverki`` subquery.
    """
    t = (title or "").upper()
    counter = KEY_COUNTER in t or KEY_COUNTER_YO in t
    return (
        (KEY_ELECTR in t and KEY_ENERG in t)
        or (KEY_ENERG in t and (counter or KEY_WATT_HOUR in t) and KEY_HEAT not in t)
        or (counter and KEY_STATIC in t)
        or (counter and KEY_PHASE in t)
    )


def _contains(expr: str, keyword: str) -> str:
    """Substring test as ``positionUTF8``; ``has(String, substring)`` is
    rejected by ClickHouse 26.8 (AGENTS.md)."""
    return f"positionUTF8({expr}, '{keyword}') > 0"


def electricity_filter_sql(column: str = "mit_title") -> str:
    """Four-branch "this is an electricity meter" SQL filter.

    Apply it **inside** the subquery over ``poverki`` — outside, the join
    probes all ~582M rows instead of ~13M.  ``upperUTF8`` (not ``upper``,
    which only uppercases ASCII) is mandatory for Cyrillic titles.

    Branches: ЭЛЕКТР+ЭНЕРГ; ЭНЕРГ+(СЧЕТЧИК|СЧЁТЧИК|ВАТТ-ЧАС) and not ТЕПЛ;
    (СЧЕТЧИК|СЧЁТЧИК)+СТАТИЧ; (СЧЕТЧИК|СЧЁТЧИК)+ФАЗ.
    """
    t = f"upperUTF8({column})"
    counter = f"({_contains(t, KEY_COUNTER)} OR {_contains(t, KEY_COUNTER_YO)})"
    electr = _contains(t, KEY_ELECTR)
    energ = _contains(t, KEY_ENERG)
    branches = [
        f"{electr} AND {energ}",
        f"{energ} AND ({counter} OR {_contains(t, KEY_WATT_HOUR)})"
        f" AND NOT {_contains(t, KEY_HEAT)}",
        f"{counter} AND {_contains(t, KEY_STATIC)}",
        f"{counter} AND {_contains(t, KEY_PHASE)}",
    ]
    return "(" + " OR ".join(f"({branch})" for branch in branches) + ")"

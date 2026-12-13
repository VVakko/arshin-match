"""Case-table tests for the calibrated matching rules."""

import pytest

from arshin_match.rules import (
    KEY_COUNTER,
    KEY_COUNTER_YO,
    KEY_ELECTR,
    KEY_ENERG,
    KEY_HEAT,
    KEY_PHASE,
    KEY_STATIC,
    KEY_WATT_HOUR,
    electricity_filter_sql,
    is_power_meter,
    normalize_serial,
    serial_norm_sql,
)


class TestNormalizeSerial:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("12345", "12345"),
            ("01 052 136", "1052136"),  # spaces + leading zero (the DuckDB bug case)
            ("  0012345  ", "12345"),
            # only *leading* zeros are stripped
            ("tab\tand\nnewline 007", "TABANDNEWLINE007"),
            ("000000", "0"),
            ("", "0"),
            (None, "0"),
            ("abc-def", "ABC-DEF"),  # upper-case, non-digit characters kept
            ("счётчик 01", "СЧЁТЧИК01"),  # Cyrillic upper-case, Ё not folded
            ("00012A00", "12A00"),  # only leading zeros are stripped
        ],
    )
    def test_cases(self, raw, expected):
        assert normalize_serial(raw) == expected


class TestSerialNormSql:
    def test_matches_spec_expression(self):
        # The SQL text must contain the literal '\\s+' (ClickHouse unescapes
        # it into the regex \s+).
        assert serial_norm_sql("mi_number") == (
            r"ltrim(upperUTF8(replaceRegexpAll(mi_number, '\\s+', '')), '0')"
        )

    def test_column_is_substituted(self):
        assert serial_norm_sql("b.serial_norm") == (
            r"ltrim(upperUTF8(replaceRegexpAll(b.serial_norm, '\\s+', '')), '0')"
        )


# Titles that must pass the electricity-meter filter (one per branch, plus
# the spellings a naive prefix test loses, AGENTS.md pitfalls).
ELECTRIC_TITLES = [
    "Счетчики электрической энергии однофазные НЕВОД-101",  # ЭЛЕКТР + ЭНЕРГ
    "Счетчик активной энергии ЦЭ6803В",  # ЭНЕРГ + СЧЕТЧИК
    "Счетчики ватт-часов активной энергии Меркурий-231",  # ЭНЕРГ + ВАТТ-ЧАС
    "Счётчик электроэнергии Меркурий",  # Ё-spelling must match separately
    "Электросчетчики статические СЭТ",  # "starts with Счетчики" loses it
    "счетчик эл.энергии НЕВА",  # lowercase + abbreviation
    "Счетчики однофазные статические МЕРКУРИЙ-201",  # СЧЕТЧИК + СТАТИЧ
    "Счетчики трехфазные И672",  # old type: only the ФАЗ branch
    # Calibrated behaviour: "электроэнергии" contains both ЭЛЕКТР and ЭНЕРГ,
    # so branch 1 matches quality-of-supply meters too; the "not a meter"
    # classification happens later, in the «Финал» tuple.
    "Измерители показателей качества электроэнергии",
]

NOT_ELECTRIC_TITLES = [
    "Счетчики тепловой энергии",  # ЭНЕРГ but ТЕПЛ — second branch must reject
    "Теплосчетчики",
    "Счетчики воды крыльчатые ВКМ",
    "Система АИИС КУЭ",
    "",
    None,
]


class TestIsPowerMeter:
    @pytest.mark.parametrize("title", ELECTRIC_TITLES)
    def test_matches(self, title):
        assert is_power_meter(title)

    @pytest.mark.parametrize("title", NOT_ELECTRIC_TITLES)
    def test_rejects(self, title):
        assert not is_power_meter(title)


class TestElectricityFilterSql:
    def test_uses_upper_utf8_and_position_utf8(self):
        sql = electricity_filter_sql()
        assert "upperUTF8(mit_title)" in sql
        assert "positionUTF8(" in sql
        # has(String, substring) is rejected by ClickHouse 26.8 (AGENTS.md).
        assert "has(" not in sql

    def test_contains_all_keywords(self):
        sql = electricity_filter_sql()
        for keyword in (
            KEY_ELECTR,
            KEY_ENERG,
            KEY_COUNTER,
            KEY_COUNTER_YO,
            KEY_WATT_HOUR,
            KEY_HEAT,
            KEY_STATIC,
            KEY_PHASE,
        ):
            assert f"'{keyword}'" in sql

    def test_heat_exclusion(self):
        sql = electricity_filter_sql()
        assert f"NOT positionUTF8(upperUTF8(mit_title), '{KEY_HEAT}') > 0" in sql

    def test_column_is_substituted(self):
        sql = electricity_filter_sql("p.mit_title")
        assert "upperUTF8(p.mit_title)" in sql
        assert "upperUTF8(mit_title)" not in sql

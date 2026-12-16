#!/usr/bin/env python3
"""Regression tests for the function-translation fixes in pc2sql_cte.

Run from the repository root:
    python DSH/tests/test_expressions.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pc2sql_cte import convert, expressions as ex  # noqa: E402

UNTRANSLATED = "WARNING: untranslated function"


class ExtractTests(unittest.TestCase):
    def test_extract_in_sql_override(self):
        sql = ex.translate_sql(
            "SELECT * FROM T WHERE EXTRACT(YEAR FROM DATA_CONTABILE)>2009"
        )
        self.assertIn("YEAR(DATA_CONTABILE)>2009", sql)
        self.assertNotIn(UNTRANSLATED, sql)

    def test_extract_with_spaces(self):
        self.assertEqual(ex.translate("EXTRACT ( YEAR FROM DATA_ELAB )"), "YEAR(DATA_ELAB)")

    def test_extract_supported_units(self):
        self.assertEqual(ex.translate("EXTRACT(MONTH FROM d)"), "MONTH(d)")
        self.assertEqual(ex.translate("EXTRACT(DAY FROM d)"), "DAY(d)")
        self.assertEqual(ex.translate("EXTRACT(HOUR FROM ts)"), "DATEPART(HOUR, ts)")
        self.assertEqual(ex.translate("EXTRACT(MINUTE FROM ts)"), "DATEPART(MINUTE, ts)")
        self.assertEqual(ex.translate("EXTRACT(SECOND FROM ts)"), "DATEPART(SECOND, ts)")

    def test_extract_inside_expression(self):
        self.assertEqual(
            ex.translate("EXTRACT(MONTH FROM d) + EXTRACT(DAY FROM d)"),
            "MONTH(d) + DAY(d)",
        )

    def test_extract_unsupported_unit_warns(self):
        out = ex.translate("EXTRACT(TIMEZONE_HOUR FROM d)")
        self.assertIn(UNTRANSLATED + ": EXTRACT(...)", out)

    def test_extract_in_string_literal_untouched(self):
        self.assertEqual(ex.translate("'EXTRACT(YEAR FROM d)'"), "'EXTRACT(YEAR FROM d)'")


class ToDecimalTests(unittest.TestCase):
    def test_with_scale(self):
        self.assertEqual(
            ex.translate("TO_DECIMAL(KEY_RAPPORTO,1)"),
            "TRY_CAST(KEY_RAPPORTO AS DECIMAL(38, 1))",
        )

    def test_default_scale(self):
        self.assertEqual(ex.translate("TO_DECIMAL(x)"), "TRY_CAST(x AS DECIMAL(38, 0))")

    def test_nested_argument_is_translated(self):
        out = ex.translate("TO_DECIMAL(TO_CHAR(x), 2)")
        self.assertEqual(out, "TRY_CAST(CAST(x AS VARCHAR(255)) AS DECIMAL(38, 2))")

    def test_out_of_range_scale_warns(self):
        out = ex.translate("TO_DECIMAL(x, 39)")
        self.assertIn(UNTRANSLATED + ": TO_DECIMAL(...)", out)

    def test_non_literal_scale_warns(self):
        out = ex.translate("TO_DECIMAL(x, scale_col)")
        self.assertIn(UNTRANSLATED + ": TO_DECIMAL(...)", out)


class ToCharDatePartTests(unittest.TestCase):
    def test_month(self):
        self.assertEqual(
            ex.translate("TO_CHAR(d, 'MM')"),
            "RIGHT('0' + CAST(MONTH(d) AS VARCHAR(2)), 2)",
        )

    def test_day(self):
        self.assertEqual(
            ex.translate("TO_CHAR(d, 'DD')"),
            "RIGHT('0' + CAST(DAY(d) AS VARCHAR(2)), 2)",
        )

    def test_24_hour(self):
        self.assertEqual(
            ex.translate("TO_CHAR(ts, 'HH24')"),
            "RIGHT('0' + CAST(DATEPART(HOUR, ts) AS VARCHAR(2)), 2)",
        )

    def test_12_hour(self):
        expected = (
            "RIGHT('0' + CAST(((DATEPART(HOUR, ts) + 11) % 12) + 1 AS VARCHAR(2)), 2)"
        )
        self.assertEqual(ex.translate("TO_CHAR(ts, 'HH12')"), expected)
        self.assertEqual(ex.translate("TO_CHAR(ts, 'HH')"), expected)

    def test_minute_and_second(self):
        self.assertEqual(
            ex.translate("TO_CHAR(ts, 'MI')"),
            "RIGHT('0' + CAST(DATEPART(MINUTE, ts) AS VARCHAR(2)), 2)",
        )
        self.assertEqual(
            ex.translate("TO_CHAR(ts, 'SS')"),
            "RIGHT('0' + CAST(DATEPART(SECOND, ts) AS VARCHAR(2)), 2)",
        )

    def test_to_integer_round_trip_is_dropped(self):
        self.assertEqual(ex.translate("TO_INTEGER(TO_CHAR(d, 'MM'))"), "MONTH(d)")
        self.assertEqual(ex.translate("TO_INTEGER(TO_CHAR(d, 'DD'))"), "DAY(d)")
        self.assertEqual(
            ex.translate("TO_INTEGER(TO_CHAR(ts, 'HH24'))"),
            "DATEPART(HOUR, ts)",
        )

    def test_year_and_full_date_formats_unchanged(self):
        self.assertEqual(ex.translate("TO_CHAR(d, 'YYYY')"), "CAST(YEAR(d) AS VARCHAR(4))")
        self.assertEqual(
            ex.translate("TO_CHAR(d, 'DD/MM/YYYY')"), "CONVERT(VARCHAR(10), d, 103)"
        )

    def test_unknown_format_still_falls_back(self):
        self.assertEqual(ex.translate("TO_CHAR(d, 'MONTH')"), "CAST(d AS VARCHAR(255))")


class CommentedOutArgumentTests(unittest.TestCase):
    def test_iif_with_commented_out_argument(self):
        expr = "IIF ( cond, A, -- OLD_VALUE, C + D )"
        self.assertEqual(
            ex.strip_comments(expr),
            "IIF ( cond, A, C + D )",
        )
        self.assertEqual(
            ex.translate(expr),
            "CASE WHEN cond THEN A ELSE C + D END",
        )

    def test_commented_expression_after_iif_is_dropped(self):
        expr = "IIF ( cond, A, B ) -- IIF ( cond, X, Y )"
        self.assertEqual(ex.translate(expr), "CASE WHEN cond THEN A ELSE B END")

    def test_regular_iif_still_translated(self):
        self.assertEqual(
            ex.translate("IIF(x = 1, 'yes', 'no')"),
            "CASE WHEN x = 1 THEN 'yes' ELSE 'no' END",
        )


class SampleRegressionTests(unittest.TestCase):
    def test_no_untranslated_functions_in_samples(self):
        xmls = sorted(p for p in ROOT.glob("*.xml") if p.is_file())
        self.assertTrue(xmls, "nessun XML campione trovato")
        for xml in xmls:
            with self.subTest(xml=xml.name):
                sql = convert(str(xml))
                self.assertNotIn(UNTRANSLATED, sql)

    def test_known_sample_outputs(self):
        sql = convert(str(ROOT / "UPD_FUG_ST_EG_REP_AGG_STIMATO_2017.xml"))
        self.assertIn("YEAR(DATA_ELAB)", sql)
        self.assertIn(
            "CASE WHEN MONTH(DATA_ELAB) = 1 "
            "THEN IMPORTO_DATA_INTESTAZIONE_PREC "
            "ELSE IMP_NETTO_CORR + IMPORTO_DATA_INTESTAZIONE_CORR END",
            sql,
        )
        sql = convert(str(ROOT / "EG_FUG_REP_1016_V2.XML"))
        self.assertIn(
            "TRY_CAST(KEY_RAPPORTO AS DECIMAL(38, 1)) AS [KEY_RAPPORTO_OUT]", sql
        )
        sql = convert(str(ROOT / "CAR_MD_MODELLI.XML"))
        self.assertIn("YEAR(DATA_CONTABILE)", sql)


if __name__ == "__main__":
    unittest.main(verbosity=2)

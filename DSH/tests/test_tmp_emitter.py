#!/usr/bin/env python3
"""Regression tests for the pc2sql_tmp emitter (local temporary tables).

Run from the repository root:
    python DSH/tests/test_tmp_emitter.py
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pc2sql_cte import convert as convert_cte, parse  # noqa: E402
from pc2sql_tmp import convert as convert_tmp  # noqa: E402
from pc2sql_tmp.emitter import _MAX_TEMP_NAME, _Names  # noqa: E402

UNTRANSLATED = "WARNING: untranslated function"
MULTI_TARGET_SAMPLES = (
    "CAR_FUG_ST_EG_REP_STAT_AGGR_2017.xml",
    "CAR_FUG_ST_EG_REP_STAT_ANNO_CORR_2017.XML",
    "EG_FUG_REP_1016_V2.XML",
)


def _root_xmls() -> list[Path]:
    return sorted(
        p for p in ROOT.iterdir()
        if p.is_file() and p.suffix.lower() == ".xml"
    )


class TempNamingTests(unittest.TestCase):
    def test_long_name_is_shortened_and_stable(self):
        names = _Names()
        long_name = "X" * 300
        first = names.node(long_name)
        second = names.node(long_name)
        self.assertEqual(first, second)
        self.assertTrue(first.raw.startswith("#"))
        self.assertLessEqual(len(first.raw), _MAX_TEMP_NAME)
        self.assertFalse(first.raw.startswith("##"))

    def test_case_insensitive_collision_gets_distinct_names(self):
        names = _Names()
        upper = names.node("IDENTIFIER")
        lower = names.node("identifier")
        self.assertNotEqual(upper.raw.casefold(), lower.raw.casefold())

    def test_name_starting_with_hash_stays_local(self):
        names = _Names()
        temp = names.node("#ALREADY_HASHED")
        self.assertFalse(temp.raw.startswith("##"))

    def test_router_group_is_derived_from_both_names(self):
        names = _Names()
        group = names.router_group("ROUTER_X", "GROUP_A")
        self.assertEqual(group.raw, "#ROUTER_X__GROUP_A")
        self.assertEqual(group, names.router_group("ROUTER_X", "GROUP_A"))

    def test_definition_and_reference_are_identical(self):
        names = _Names()
        temp = names.node("A]B")
        self.assertEqual(temp.ref, "[#A]]B]")


class TmpSampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.xmls = _root_xmls()
        cls.sqls = {p.name: convert_tmp(str(p)) for p in cls.xmls}
        cls.mappings = {p.name: parse(str(p)) for p in cls.xmls}

    def _assert_temp_script(self, name: str):
        sql = self.sqls[name]
        mapping = self.mappings[name]
        created = re.findall(r"^SELECT \* INTO \[(#[^\]]+)\]", sql, re.MULTILINE)
        dropped = re.findall(r"DROP TABLE \[(#[^\]]+)\];", sql)
        self.assertEqual(
            set(created), set(dropped),
            f"{name}: cleanup e materializzazioni non coincidono",
        )
        self.assertEqual(len(created), len(dropped))

        references = set(re.findall(r"\[(#[^\]]+)\]", sql))
        self.assertTrue(
            references.issubset(set(created)),
            f"{name}: riferimenti a temp table mai create: {sorted(references - set(created))}",
        )
        self.assertNotRegex(
            sql, r"(?m)^\s*WITH\b",
            f"{name}: pc2sql_tmp non deve generare una clausola WITH",
        )
        self.assertNotIn(UNTRANSLATED, sql)

        writes = len(re.findall(
            r"^(?:INSERT INTO|MERGE INTO|UPDATE|DELETE tgt)\b", sql, re.MULTILINE
        ))
        self.assertGreaterEqual(writes, len(mapping.target_nodes),
                                f"{name}: scritture finali mancanti")

    def test_all_samples_are_valid_temp_scripts(self):
        self.assertTrue(self.xmls)
        for xml in self.xmls:
            with self.subTest(xml=xml.name):
                self._assert_temp_script(xml.name)

    def test_multi_target_samples_share_temp_tables(self):
        self.assertTrue(self.xmls)
        for name in MULTI_TARGET_SAMPLES:
            with self.subTest(name=name):
                mapping = self.mappings[name]
                sql = self.sqls[name]
                self.assertGreater(len(mapping.target_nodes), 1)
                inserted = re.findall(r"^INSERT INTO \[([^\]]+)\]", sql, re.MULTILINE)
                self.assertEqual(
                    sorted(inserted), sorted(t.name for t in mapping.target_nodes)
                )
                self._assert_temp_script(name)
                # pc2sql_cte must stay on CTEs (isolation of the two packages).
                cte_sql = convert_cte(str(ROOT / name))
                self.assertEqual(len(re.findall(r"(?m)^WITH\b", cte_sql)), 1)

    def test_update_strategy_reads_a_temp_table(self):
        name = "UPD_FUG_ST_EG_REP_STAT_AGGR_2017.xml"
        sql = self.sqls[name]
        self.assertRegex(sql, r"(?m)^UPDATE \[[^\]]+\] tgt")
        self.assertRegex(sql, r"(?m)^FROM \[#EXP_SOMMA_NETTO_E_ND\] src$")

    def test_cleanup_precedes_materialisations(self):
        name = "CAR_FUG_ST_FASCIA_2017.xml"
        sql = self.sqls[name]
        first_drop = sql.index("DROP TABLE [#")
        first_create = sql.index("SELECT * INTO [#")
        self.assertLess(first_drop, first_create)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""pc2sql_tmp — PowerCenter XML -> T-SQL using local temporary tables.

This package shares the parser, IR and expression translator with
``pc2sql_cte`` and replaces only the emitter: every intermediate PowerCenter
object becomes a local temp table (``#name``) instead of a CTE.  Temp tables
live for the whole batch, so mappings with several targets can materialise a
shared pipeline once and let every final write read it.
"""

from __future__ import annotations

from pc2sql_cte import expressions, ir, parse

from .emitter import emit

__all__ = ["convert", "emit", "expressions", "ir", "parse"]


def convert(xml_path: str) -> str:
    """Parse a PowerCenter export and return the generated T-SQL script (temp tables)."""
    return emit(parse(xml_path))

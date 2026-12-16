#!/usr/bin/env python3
"""Smoke test per pc2sql_cte / pc2sql_tmp: converte gli XML campione e riassume l'esito.

Non scrive file: chiama direttamente la libreria ``pc2sql_cte`` o ``pc2sql_tmp``.
Uscita 0 se tutte le conversioni riescono, 1 se almeno una fallisce.

Uso (dalla root del repository):
    python DSH/tests/smoke_convert.py
    python DSH/tests/smoke_convert.py --file EG_FUG_REP_1016_V2.xml
    python DSH/tests/smoke_convert.py --include-oldfiles
    python DSH/tests/smoke_convert.py --tmp
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def collect_xml(include_oldfiles: bool) -> list[Path]:
    files = sorted(p for p in ROOT.glob("*.xml") if p.is_file())
    if include_oldfiles:
        old = ROOT / "oldfiles"
        if old.is_dir():
            files.extend(sorted(p for p in old.glob("*.xml") if p.is_file()))
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Smoke test di conversione XML PowerCenter -> T-SQL")
    parser.add_argument("--file", action="append", help="converti solo questo file (ripetibile)")
    parser.add_argument("--include-oldfiles", action="store_true", help="includi oldfiles/*.xml")
    parser.add_argument("--tmp", action="store_true", help="usa pc2sql_tmp (tabelle temporanee)")
    args = parser.parse_args(argv)

    if args.tmp:
        from pc2sql_tmp import convert
        relation_label = "TMP"
        relation_re = re.compile(r"^SELECT \* INTO \[#", re.MULTILINE)
    else:
        from pc2sql_cte import convert
        relation_label = "CTE"
        relation_re = re.compile(r"^\[[^\]]+\] AS \(", re.MULTILINE)

    if args.file:
        files = []
        for name in args.file:
            path = Path(name)
            if not path.is_absolute():
                path = ROOT / path
            files.append(path)
    else:
        files = collect_xml(args.include_oldfiles)

    if not files:
        print("nessun XML trovato", file=sys.stderr)
        return 1

    failures = 0
    total_warnings = 0
    print(f"{'esito':<8} {'righe':>7} {relation_label:>5} {'WARN':>5} {'tempo':>7}  file")
    print("-" * 72)
    for path in files:
        label = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
        started = time.perf_counter()
        try:
            sql = convert(str(path))
        except Exception as exc:  # noqa: BLE001 - il test deve continuare sugli altri file
            failures += 1
            print(f"{'FAIL':<8} {'-':>7} {'-':>5} {'-':>5} {'-':>7}  {label}  ({type(exc).__name__}: {exc})")
            continue
        elapsed = time.perf_counter() - started
        lines = sql.count("\n") + 1
        ctes = len(relation_re.findall(sql))
        warnings = len(re.findall(r"-- WARNING:", sql))
        total_warnings += warnings
        print(f"{'OK':<8} {lines:>7} {ctes:>5} {warnings:>5} {elapsed:>6.2f}s  {label}")

    print("-" * 72)
    print(f"{len(files) - failures}/{len(files)} conversioni riuscite, {total_warnings} warning totali")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

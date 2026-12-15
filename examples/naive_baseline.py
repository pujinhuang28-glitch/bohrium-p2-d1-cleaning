#!/usr/bin/env python3
"""Illustrative naive baseline (NOT part of the Skill runtime).

This small script demonstrates the typical failure modes described in the
challenge: mean-impute missing tokens, remove only byte-identical duplicate
rows, ignore units/dates/dictionary ranges.  It is included only so the local
comparison in examples/selftest_results.md can be reproduced.  It reads the
self-made boundary example shipped next to this file.

    python naive_baseline.py            # print the baseline summary
    python naive_baseline.py --self-test
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

VERSION = "0.1.0"


def run_baseline(csv_path: Path, dict_path: Path | None = None) -> dict:
    text = csv_path.read_text(encoding="utf-8")
    delimiter = ";" if ";" in text.splitlines()[0] else ","
    rows = list(csv.DictReader(text.splitlines(), delimiter=delimiter))
    rows_in = len(rows)
    # 1) drop only byte-identical duplicate rows
    seen = set()
    kept = []
    for row in rows:
        sig = tuple(row.items())
        if sig in seen:
            continue
        seen.add(sig)
        kept.append(dict(row))
    exact_removed = rows_in - len(kept)
    # 2) mean-impute tokens that Python's float() rejects in numeric-looking columns
    missing_tokens = {"", "NA", "N/A", "NaN", "null"}
    filled = 0
    imputed_cols = []
    for col in (kept[0].keys() if kept else []):
        vals = [r[col] for r in kept]
        parseable = []
        for v in vals:
            s = (v or "").strip()
            if s in missing_tokens:
                continue
            try:
                parseable.append(float(s))
            except ValueError:
                pass
        non_empty = [v for v in vals if (v or "").strip() not in missing_tokens]
        if not non_empty or len(parseable) / len(non_empty) < 0.5:
            continue
        imputed_cols.append(col)
        mean = sum(parseable) / len(parseable)
        for r in kept:
            s = (r[col] or "").strip()
            ok = False
            if s not in missing_tokens:
                try:
                    float(s)
                    ok = True
                except ValueError:
                    ok = False
            if not ok:
                r[col] = f"{mean:.6g}"
                filled += 1
    # 3) units/dates/ranges are not handled by the naive path
    units_by_metric = {}
    for r in kept:
        metric = r.get("metric", "")
        unit = r.get("unit", "")
        if metric and unit:
            units_by_metric.setdefault(metric, set()).add(unit)
    # near-duplicate check on the natural key sample_id+metric
    key_groups = {}
    for r in kept:
        key = (r.get("record_id", "").strip().lower(),
               r.get("metric", "").strip().lower())
        key_groups[key] = key_groups.get(key, 0) + 1
    near_dup_groups = sum(1 for v in key_groups.values() if v > 1)
    return {
        "baseline": "naive-mean-impute-exact-dedupe (illustrative only)",
        "rows_in": rows_in,
        "rows_out": len(kept),
        "exact_duplicate_rows_removed": exact_removed,
        "near_duplicate_groups_remaining": near_dup_groups,
        "missing_cells_filled_by_mean": filled,
        "numeric_columns_imputed": imputed_cols,
        "distinct_units_per_metric": {k: sorted(v) for k, v in sorted(units_by_metric.items())},
        "unit_conversion_applied": False,
        "date_normalization_applied": False,
        "dictionary_range_check_applied": False,
    }


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Illustrative naive baseline (mean impute, exact dedupe only).")
    ap.add_argument("--csv", default=str(Path(__file__).resolve().parent / "selftest_boundary" / "data" / "boundary.csv"))
    ap.add_argument("--dictionary", default=None)
    ap.add_argument("--self-test", action="store_true", help="run the default comparison and exit")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return 0
    csv_path = Path(args.csv)
    if not csv_path.is_file():
        print(f"input not found: {csv_path}", file=sys.stderr)
        return 1
    summary = run_baseline(csv_path, Path(args.dictionary) if args.dictionary else None)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.self_test:
        ok = (summary["rows_in"] == 15 and summary["missing_cells_filled_by_mean"] > 0)
        print("self-test:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

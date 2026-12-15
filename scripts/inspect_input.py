#!/usr/bin/env python3
"""inspect_input.py - read-only reconnaissance of a cleaning case.

Shows what the pipeline discovered before any cleaning happens:
files, case_id/output_contract, data tables and inferred column roles,
dictionary/QC-rule records, and the hints parsed from the workorder.

  python inspect_input.py --input-dir /input --out /app/work/inspect.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from cleaning_engine import VERSION, configure_stdio, write_json
from cleaning_rules import build_rules, discover_inputs
from cleaning_pipeline import prepare_table


def inspect_case(input_dir) -> dict:
    discovered = discover_inputs(input_dir)
    rules = build_rules(discovered)
    tables_info = []
    for raw_t in discovered.get("data_tables", []):
        T = prepare_table(raw_t, rules)
        cols = []
        for c in T["columns"]:
            cols.append({
                "name": c["name"],
                "raw_header": c["header"],
                "type": c["type"],
                "role": c["role"],
                "unit_hint": c.get("unit_hint"),
                "rule": (c["rule"]["name"] if c.get("rule") else None),
                "rule_source": c.get("rule_id"),
                "target_unit": c.get("target_unit"),
                "primary_key_hint": bool(
                    c.get("rule") and c["rule"].get("primary_key")),
            })
        # quick missing/missing-like counts per column (raw tokens)
        missing_counts = {}
        for ci, c in enumerate(T["columns"]):
            m = 0
            for row in T["rows"]:
                if ci < len(row):
                    tok = str(row[ci]).strip()
                    if tok == "" or tok.lower() in ("na", "n/a", "nan", "null", "missing", "-",
                                                    "—", "未检测", "未检出", "缺", "-999"):
                        m += 1
            missing_counts[c["name"]] = m
        tables_info.append({
            "id": T["id"],
            "source_file": T["source_file"],
            "rows": T["rows_in"],
            "columns": T["columns_in"],
            "encoding": T["meta"].get("encoding"),
            "delimiter": T["meta"].get("delimiter"),
            "decimal_style": T["decimal_style"],
            "is_long": T["is_long"],
            "metric_col": T["metric_col"],
            "value_cols": T["value_cols"],
            "unit_col": T["unit_col"],
            "timezone_col": T["timezone_col"],
            "column_info": cols,
            "raw_missing_like": missing_counts,
            "parse_notes": T.get("parse_notes", []),
        })
    contract = discovered["case"].get("output_contract") or {}
    from run_cleaning import contract_field_names
    meta = []
    for d in discovered.get("metadata_docs", []):
        meta.append({
            "path": d.get("path"),
            "category": d.get("category"),
            "parser": d.get("parser"),
            "records": [r.get("name") for r in d.get("records", [])][:40],
            "record_count": len(d.get("records", [])),
            "settings": [
                {"key": s.get("key"), "value": s.get("value")}
                for s in d.get("settings", [])
            ],
            "error": d.get("error"),
        })
    hints = rules.get("workorder_hints", {})
    matched_field_names = set()
    for T in tables_info:
        for c in T["column_info"]:
            if c["rule"]:
                matched_field_names.add(c["rule"])
    unmatched_fields = []
    for name, r in rules.get("field_rules", {}).items():
        if r["name"] not in matched_field_names:
            unmatched_fields.append(r["name"])
    result = {
        "engine_version": VERSION,
        "input_dir": str(Path(input_dir).resolve()),
        "case_id": discovered["case"].get("case_id"),
        "case_source": discovered["case"].get("source"),
        "output_contract_fields": contract_field_names(contract),
        "output_contract": contract,
        "files": [
            {"path": f["relpath"], "category": f.get("category"),
             "bytes": f["size"], "sha256": f["sha256"],
             "encoding": f.get("encoding"), "notes": f.get("notes", [])}
            for f in discovered.get("files", [])
        ],
        "data_tables": tables_info,
        "metadata": meta,
        "workorder_docs": [d["path"] for d in discovered.get("workorder_docs", [])],
        "workorder_hints": hints,
        "rules_summary": {
            "field_rules": len(rules.get("field_rules", {})),
            "metric_rules": len(rules.get("metric_rules", {})),
            "primary_key": rules["global"].get("primary_key"),
            "dedupe": rules["global"].get("dedupe"),
            "merge_tables": rules["global"].get("merge_tables"),
            "keep_policy": rules["global"].get("keep_policy"),
            "outlier_policy": rules["global"].get("outlier_policy"),
            "no_imputation": True,
            "unit_preference": rules["global"].get("unit_preference"),
            "timezone": rules["global"].get("timezone"),
            "output_utc": rules["global"].get("output_utc"),
            "unmatched_field_rules": unmatched_fields,
        },
        "warnings": discovered.get("warnings", []),
        "failed_data_files": discovered.get("failed_data_files", []),
        "interface_examples": discovered.get("interface_examples", []),
    }
    return result


def _print_summary(info):
    W = sys.stdout.write
    W(f"case_id: {info['case_id']}  (source: {info['case_source']})\n")
    W(f"output_contract fields: {info['output_contract_fields']}\n")
    W("\nFiles:\n")
    for f in info["files"]:
        W(f"  - {f['path']}  [{f['category']}]  {f['bytes']}B  enc={f['encoding']}"
          + (f"  notes={f['notes']}" if f["notes"] else "") + "\n")
    W("\nData tables:\n")
    if not info["data_tables"]:
        W("  (none detected)\n")
    for t in info["data_tables"]:
        W(f"  - {t['id']}: {t['source_file']}  rows={t['rows']} cols={t['columns']}  "
          f"encoding={t['encoding']} delimiter={t['delimiter']!r} decimal={t['decimal_style']}"
          f"  long={t['is_long']}"
          + (f" metric_col={t['metric_col']}" if t["metric_col"] else "")
          + (f" value_cols={t['value_cols']}" if t["value_cols"] else "")
          + (f" unit_col={t['unit_col']}" if t["unit_col"] else "") + "\n")
        for c in t["column_info"]:
            W(f"      {c['name']:<24} type={c['type']:<8} role={c['role']:<8} "
              f"unit={c['unit_hint'] or '-':<10} rule={c['rule'] or 'inferred'}"
              f" target={c['target_unit'] or '-'} missing_like={t['raw_missing_like'].get(c['name'], 0)}"
              + (" KEY?" if c["primary_key_hint"] else "") + "\n")
        if t.get("parse_notes"):
            W(f"      parse notes: {t['parse_notes']}\n")
    W("\nDictionary / QC rule docs:\n")
    if not info["metadata"]:
        W("  (none found - rules will be inferred from headers and values)\n")
    for m in info["metadata"]:
        W(f"  - {m['path']} [{m['category']}] parser={m['parser']} records={m['record_count']} "
          f"settings={len(m['settings'])}\n")
        if m["records"]:
            W(f"      fields/metrics: {m['records']}\n")
        for s in m["settings"][:10]:
            W(f"      setting: {s['key']} = {s['value']}\n")
        if m.get("error"):
            W(f"      error: {m['error']}\n")
    rs = info["rules_summary"]
    W("\nRules applied:\n")
    W(f"  primary_key={rs['primary_key']}  dedupe={rs['dedupe']}  merge_tables={rs['merge_tables']}  "
      f"keep_policy={rs['keep_policy']}  outlier_policy={rs['outlier_policy']}\n")
    W(f"  unit_preference={rs['unit_preference']}  timezone={rs['timezone']}  output_utc={rs['output_utc']}\n")
    if rs["unmatched_field_rules"]:
        W(f"  unmatched field rules (no column matched): {rs['unmatched_field_rules']}\n")
    hints = info.get("workorder_hints", {})
    if hints:
        W("\nWorkorder hints:\n")
        for k in ("primary_key", "merge_tables", "dedupe", "keep_policy", "outlier_policy",
                  "unit_preference", "default_canonical_unit", "timezone", "output_utc",
                  "no_imputation", "imputation_requested"):
            if hints.get(k) not in (None, [], {}, False):
                W(f"  - {k}: {hints.get(k)}\n")
        for ev in hints.get("evidence", [])[:12]:
            W(f"      [{ev.get('hint')}] {ev.get('path')}:{ev.get('line')} - "
              f"{str(ev.get('snippet', ''))[:160]}\n")
    if info["warnings"]:
        W("\nWarnings:\n")
        for w in info["warnings"]:
            W(f"  - {w}\n")
    W("\nNext step:\n")
    W("  python scripts/run_cleaning.py --input-dir <input> --output-dir <output>\n")


def _self_test():
    from run_cleaning import make_selftest_case
    fails = []

    def chk(name, cond, detail=""):
        if not cond:
            fails.append(f"{name}: {detail}")
        print(("PASS " if cond else "FAIL ") + name + (f" - {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        inp = make_selftest_case(td / "regular", "regular")
        info = inspect_case(inp)
        chk("regular case_id", info["case_id"] == "selftest-regular", info["case_id"])
        chk("regular data table", len(info["data_tables"]) == 1 and
            info["data_tables"][0]["rows"] == 4)
        chk("regular contract", "cleaned_tables" in info["output_contract_fields"])
        chk("regular dictionary", info["rules_summary"]["field_rules"] >= 5,
            info["rules_summary"]["field_rules"])
        chk("regular key hint", info["rules_summary"]["primary_key"] == ["record_id"],
            info["rules_summary"]["primary_key"])
        inp = make_selftest_case(td / "boundary", "boundary")
        info = inspect_case(inp)
        t = info["data_tables"][0]
        chk("boundary long", t["is_long"] and t["metric_col"] == "metric" and
            "value" in t["value_cols"], (t["is_long"], t["metric_col"], t["value_cols"]))
        chk("boundary metric rules", info["rules_summary"]["metric_rules"] == 3,
            info["rules_summary"]["metric_rules"])
        chk("boundary unit hint", info["rules_summary"]["unit_preference"] == {"mg/L": "µg/mL"},
            info["rules_summary"]["unit_preference"])
        chk("boundary timezone", info["rules_summary"]["timezone"] == "Asia/Shanghai",
            info["rules_summary"]["timezone"])
        chk("boundary key", info["rules_summary"]["primary_key"] == ["record_id", "metric"],
            info["rules_summary"]["primary_key"])
    print(f"\nself-test: {len(fails)} failure(s)")
    for f in fails:
        print(" -", f)
    return 1 if fails else 0


def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(
        description="Read-only inspection of a cleaning case (files, tables, rules, workorder hints).")
    ap.add_argument("--input-dir", help="directory containing case.json, task.md and materials")
    ap.add_argument("--out", help="optional path to write the inspection JSON")
    ap.add_argument("--json", action="store_true", help="print the full inspection JSON to stdout")
    ap.add_argument("--self-test", action="store_true", help="run built-in tests and exit")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return 0
    if args.self_test:
        return _self_test()
    if not args.input_dir:
        ap.error("--input-dir is required (or use --self-test)")
    info = inspect_case(args.input_dir)
    if args.out:
        write_json(args.out, info)
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(info)
        if args.out:
            print(f"\nWrote inspection JSON: {Path(args.out).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

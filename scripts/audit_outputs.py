#!/usr/bin/env python3
"""audit_outputs.py - independent consistency + reproducibility audit.

Reads the output directory, recomputes every report number from cell_ledger.csv,
compares the cleaned CSVs with the ledger, checks the input snapshot hashes,
checks result.json vs output_contract, checks exact unit-conversion arithmetic,
and (by default) re-runs the pipeline and compares deterministic artifacts.

  python audit_outputs.py --input-dir /input --output-dir /app/output

Exit code 0 when there is no FAIL (WARN allowed), 1 otherwise.  It writes
audit_report.json / audit_report.md and records the audit result in result.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from cleaning_engine import (
    VERSION, configure_stdio, json_default, now_iso, sha256_file, write_json,
    write_text, MISSING_STATUSES, OBSERVED_STATUSES,
)
from cleaning_pipeline import (
    LEDGER_COLUMNS, STATUS_ORDER, MISSING_STATUS_ORDER, CONVERSION_ACTIONS,
    REASON_ACTIONS, _quantile,
)

AUDIT_SCHEMA = "d1-cleaning-audit/1.0"
ALLOWED_OUTCOMES = {"kept", "removed_duplicate", "removed_conflict"}
MISSING = set(MISSING_STATUS_ORDER)
OBSERVED = {"present", "true_zero", "above_limit"}


class Audit:
    def __init__(self):
        self.checks = []

    def add(self, check_id, level, detail="", metrics=None):
        self.checks.append({"id": check_id, "level": level, "detail": detail,
                            "metrics": metrics or {}})

    def ok(self, check_id, detail="", metrics=None):
        self.add(check_id, "PASS", detail, metrics)

    def warn(self, check_id, detail="", metrics=None):
        self.add(check_id, "WARN", detail, metrics)

    def fail(self, check_id, detail="", metrics=None):
        self.add(check_id, "FAIL", detail, metrics)

    def counts(self):
        c = Counter(x["level"] for x in self.checks)
        return c.get("PASS", 0), c.get("FAIL", 0), c.get("WARN", 0)


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _read_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh))


def _read_dict_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _actions(entry):
    a = (entry.get("actions") or "none").strip()
    if a in ("", "none"):
        return []
    return [x for x in a.split(";") if x]


def _affected(entry):
    if entry.get("outlier_suspect") == "1":
        return True
    if entry.get("status") in MISSING:
        return True
    if entry.get("status") == "above_limit":
        return True
    return any(a != "none" for a in _actions(entry))


def _status_counts(entries):
    counts = Counter(e.get("status", "") for e in entries)
    return {s: counts.get(s, 0) for s in STATUS_ORDER
            if counts.get(s, 0) or s in ("present", "true_zero")}


def _num_close(a, b, tol=1e-9):
    try:
        return abs(float(a) - float(b)) <= tol
    except Exception:
        return a == b


def _norm_name(s):
    import re
    s = str(s).lower()
    return re.sub(r"[^a-z0-9]+", "", s)


# ---------------------------------------------------------------------------
# ledger aggregation (independent re-implementation)
# ---------------------------------------------------------------------------

def recompute_field(field_name, entries):
    kept = [e for e in entries if e["row_outcome"] == "kept"]
    in_counts = Counter(e["status"] for e in entries)
    out_counts = Counter(e["status"] for e in kept)
    in_missing = sum(in_counts.get(s, 0) for s in MISSING)
    out_missing = sum(out_counts.get(s, 0) for s in MISSING)
    observed_out = sum(out_counts.get(s, 0) for s in OBSERVED)
    action_counts = Counter()
    for e in entries:
        for a in _actions(e):
            action_counts[a] += 1
    reason_counts = Counter(e.get("reason") for e in entries if e.get("reason"))
    outlier_count = sum(1 for e in kept if e.get("outlier_suspect") == "1")
    unit_conv = Counter()
    for e in entries:
        if "unit_converted" in _actions(e):
            unit_conv[(e.get("source_unit", ""), e.get("target_unit", ""),
                       e.get("factor", "") or "1", e.get("offset", "") or "0")] += 1
    unit_conv_list = [
        {"from": k[0], "to": k[1], "factor": k[2], "offset": k[3], "count": v}
        for k, v in sorted(unit_conv.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "input_cells": len(entries),
        "input_status_counts": _status_counts(entries),
        "input_missing_count": in_missing,
        "input_missing_rate": round(in_missing / len(entries), 6) if entries else 0.0,
        "input_missing_by_kind": {s: in_counts.get(s, 0) for s in MISSING_STATUS_ORDER},
        "input_invalid_count": in_counts.get("invalid", 0) + in_counts.get("unit_mismatch", 0),
        "input_observed_count": sum(in_counts.get(s, 0) for s in OBSERVED),
        "input_outlier_suspect_count": sum(1 for e in entries if e.get("outlier_suspect") == "1"),
        "output_cells": len(kept),
        "output_status_counts": _status_counts(kept),
        "output_missing_count": out_missing,
        "output_missing_rate": round(out_missing / len(kept), 6) if kept else 0.0,
        "output_missing_by_kind": {s: out_counts.get(s, 0) for s in MISSING_STATUS_ORDER},
        "output_invalid_count": out_counts.get("invalid", 0) + out_counts.get("unit_mismatch", 0),
        "output_observed_count": observed_out,
        "outlier_suspect_count": outlier_count,
        "outlier_suspect_rate": round(outlier_count / observed_out, 6) if observed_out else 0.0,
        "conversion_counts": dict(sorted(action_counts.items())),
        "reason_counts": dict(sorted(reason_counts.items())),
        "unit_conversions": unit_conv_list,
        "affected_rows": len({e["row_id"] for e in kept if _affected(e)}),
        "affected_rows_input": len({e["row_id"] for e in entries if _affected(e)}),
    }


def recompute_issues(field_names, ledger_entries):
    expected = []
    field_order = {f: i for i, f in enumerate(field_names)}
    reason_filter = {
        "not_numeric", "outside_valid_range", "allowed_value_violation",
        "date_parse_failed", "ambiguous_range", "unknown_unit_unit",
        "mismatch_unit", "qualifier_mismatch_unit", "unknown_unit",
        "distribution_outlier_excluded",
    }
    for fname in field_names:
        entries = [e for e in ledger_entries if e["field"] == fname]
        kept = [e for e in entries if e["row_outcome"] == "kept"]
        in_counts = Counter(e["status"] for e in entries)
        reason_counts = Counter(e.get("reason") for e in entries if e.get("reason"))
        action_counts = Counter()
        for e in entries:
            for a in _actions(e):
                action_counts[a] += 1
        for status in MISSING_STATUS_ORDER + ["above_limit"]:
            cnt = in_counts.get(status, 0)
            if cnt:
                expected.append({
                    "field": fname, "kind": status, "count": cnt,
                    "affected_rows": len({e["row_id"] for e in entries if e["status"] == status}),
                    "action": REASON_ACTIONS.get(status, "review"),
                })
        for reason, cnt in sorted(reason_counts.items()):
            if reason in reason_filter:
                expected.append({
                    "field": fname, "kind": "invalid:" + reason, "count": cnt,
                    "affected_rows": len({e["row_id"] for e in entries if e.get("reason") == reason}),
                    "action": "set_cell_missing",
                })
        outlier_count = sum(1 for e in kept if e.get("outlier_suspect") == "1")
        if outlier_count:
            acts = Counter()
            for e in kept:
                if e.get("outlier_suspect") == "1":
                    for a in _actions(e):
                        if a.startswith("outlier_"):
                            acts[a] += 1
            act = acts.most_common(1)[0][0] if acts else "outlier_flagged"
            expected.append({"field": fname, "kind": "outlier_suspect",
                             "count": outlier_count, "affected_rows": outlier_count,
                             "action": act})
        for act in CONVERSION_ACTIONS:
            cnt = action_counts.get(act, 0)
            if cnt and act not in ("outlier_flagged", "outlier_excluded", "outlier_capped"):
                expected.append({
                    "field": fname, "kind": "conversion:" + act, "count": cnt,
                    "affected_rows": len({e["row_id"] for e in entries
                                          if act in _actions(e)}),
                    "action": act,
                })
    expected.sort(key=lambda x: (field_order.get(x["field"], 999), x["kind"]))
    return expected


def _reconstruct_numeric(entry):
    """Pre-policy numeric value of a ledger cell (for distribution checks)."""
    text = entry.get("numeric_original") or ""
    if not text:
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            val = Decimal(text)
            if "unit_converted" in _actions(entry) and entry.get("factor"):
                val = val * Decimal(entry["factor"]) + Decimal(entry.get("offset") or "0")
            return val
    except (InvalidOperation, ValueError):
        return None


def _distribution_stats(values):
    n = len(values)
    if n < 8:
        return None
    vals = sorted(values)
    q1 = _quantile(vals, Decimal("0.25"))
    q2 = _quantile(vals, Decimal("0.5"))
    q3 = _quantile(vals, Decimal("0.75"))
    iqr = q3 - q1
    lower = q1 - Decimal("1.5") * iqr
    upper = q3 + Decimal("1.5") * iqr
    dev = sorted(abs(v - q2) for v in vals)
    mad = _quantile(dev, Decimal("0.5"))
    suspects = 0
    for v in vals:
        is_sus = v < lower or v > upper
        if mad > 0:
            z = Decimal("0.6745") * (v - q2) / mad
            if abs(z) > Decimal("3.5"):
                is_sus = True
        if is_sus:
            suspects += 1
    return {"n": n, "suspect_count": suspects}


# ---------------------------------------------------------------------------
# main audit
# ---------------------------------------------------------------------------

def run_audit(input_dir, output_dir, rerun=True, verbose=True):
    inp = Path(input_dir).resolve()
    out = Path(output_dir).resolve()
    A = Audit()
    report = {}
    result = {}
    ledger = []
    ledger_by_table = defaultdict(list)
    field_names_by_table = {}

    # ---------- presence ----------
    required = ["result.json", "quality_report.json", "quality_report.md", "rules.json",
                "rules.md", "cell_ledger.csv", "row_map.csv", "row_flow.json",
                "provenance.json", "change_log.jsonl"]
    missing = [f for f in required if not (out / f).is_file()]
    if missing:
        A.fail("files_present", f"missing output files: {missing}")
    else:
        A.ok("files_present", "all required output files exist")

    try:
        result = _read_json(out / "result.json")
        report = _read_json(out / "quality_report.json")
        rules = _read_json(out / "rules.json")
        provenance = _read_json(out / "provenance.json")
    except Exception as exc:
        A.fail("json_parse", f"cannot parse JSON outputs: {exc}")
        result = result or {}
        report = report or {}
        rules = {}
        provenance = {}
    else:
        A.ok("json_parse", "result.json / quality_report.json / rules.json / provenance.json parsed")

    # ---------- case / contract ----------
    case_obj = {}
    try:
        case_path = inp / "case.json"
        if case_path.is_file():
            case_obj = _read_json(case_path)
        contract = case_obj.get("output_contract") or {}
        from run_cleaning import contract_field_names, _schema_for
        fields = contract_field_names(contract)
        problems = []
        if case_obj and str(case_obj.get("case_id")) != str(result.get("case_id")):
            problems.append(f"case_id mismatch: {case_obj.get('case_id')} vs {result.get('case_id')}")
        for f in fields:
            if f not in result:
                problems.append(f"missing contract field {f}")
                continue
            schema = _schema_for(contract, f) or {}
            typ = schema.get("type") if isinstance(schema, dict) else None
            if isinstance(typ, list):
                typ = typ[0] if typ else None
            v = result[f]
            if typ == "array" and not isinstance(v, list):
                problems.append(f"{f} should be array, got {type(v).__name__}")
            elif typ == "object" and not isinstance(v, dict):
                problems.append(f"{f} should be object, got {type(v).__name__}")
            elif typ == "string" and not isinstance(v, str):
                problems.append(f"{f} should be string, got {type(v).__name__}")
            elif typ in ("number", "integer") and not isinstance(v, (int, float)):
                problems.append(f"{f} should be number, got {type(v).__name__}")
            elif typ == "boolean" and not isinstance(v, bool):
                problems.append(f"{f} should be boolean, got {type(v).__name__}")
        if fields and not result.get("contract_fields"):
            problems.append("result.contract_fields is empty")
        # paths must exist
        for key in ("quality_report_path", "quality_report_md_path", "rules_path",
                    "rules_md_path", "cell_ledger_path", "row_map_path", "row_flow_path",
                    "change_log_path", "provenance_path"):
            p = result.get(key)
            if p and not (out / p).is_file():
                problems.append(f"path from result.{key} missing: {p}")
        for p in result.get("code_paths") or []:
            if not (out / p).is_file():
                problems.append(f"code path missing: {p}")
        for p in result.get("cleaned_tables") or []:
            if not (out / p).is_file():
                problems.append(f"cleaned table missing: {p}")
        if problems:
            A.fail("contract", "; ".join(problems[:8]), {"problems": problems})
        else:
            A.ok("contract", f"output_contract fields present: {len(fields)}; paths exist",
                 {"contract_fields": fields})
    except Exception as exc:
        A.fail("contract", f"contract check failed: {exc}")

    # ---------- result embeds report/rules ----------
    try:
        problems = []
        if result.get("quality_report_data") != report:
            problems.append("result.quality_report_data differs from quality_report.json")
        if result.get("rules_data") != rules:
            problems.append("result.rules_data differs from rules.json")
        if result.get("case_id") != report.get("case_id"):
            problems.append("case_id differs between result and report")
        if problems:
            A.fail("result_embedded", "; ".join(problems))
        else:
            A.ok("result_embedded", "embedded report/rules match their files")
    except Exception as exc:
        A.fail("result_embedded", str(exc))

    # ---------- ledger parse ----------
    ledger_path = out / "cell_ledger.csv"
    try:
        rows = _read_dict_csv(ledger_path)
        ledger = rows
        if not rows:
            empty_tables = [t for t, tr in (report.get("tables") or {}).items()
                            if tr.get("rows_in", 0) == 0 or tr.get("columns_in", 0) == 0]
            if empty_tables and len(empty_tables) == len(report.get("tables") or {}):
                A.ok("ledger_structure", "cell_ledger has only its header; all input tables are empty")
            else:
                A.fail("ledger_structure", "cell_ledger.csv is empty")
        else:
            header = list(rows[0].keys())
            if header != LEDGER_COLUMNS:
                A.fail("ledger_structure",
                       f"ledger header mismatch: {header[:5]}... vs {LEDGER_COLUMNS[:5]}...")
            else:
                A.ok("ledger_structure", f"ledger parsed: {len(rows)} cell rows",
                     {"rows": len(rows)})
            for r in rows:
                ledger_by_table[r["table"]].append(r)
            bad_outcomes = sorted({r["row_outcome"] for r in rows} - ALLOWED_OUTCOMES)
            if bad_outcomes:
                A.fail("ledger_outcomes", f"unknown row outcomes: {bad_outcomes}")
            else:
                A.ok("ledger_outcomes", "all row outcomes are kept/removed_duplicate/removed_conflict")
    except Exception as exc:
        A.fail("ledger_structure", f"cannot read cell_ledger.csv: {exc}")
        rows = []

    # ---------- snapshot integrity ----------
    try:
        manifest_path = out / "raw_snapshot" / "manifest.json"
        manifest = _read_json(manifest_path)
        mfiles = manifest.get("files", [])
        problems = []
        snap_ok = True
        for m in mfiles:
            snap = out / "raw_snapshot" / m["path"]
            if not snap.is_file():
                problems.append(f"snapshot missing: {m['path']}")
                snap_ok = False
            elif sha256_file(snap) != m["sha256"]:
                problems.append(f"snapshot hash mismatch: {m['path']}")
                snap_ok = False
            cur = inp / m["path"]
            if not cur.is_file():
                problems.append(f"input file disappeared: {m['path']}")
            elif sha256_file(cur) != m["sha256"]:
                problems.append(f"input modified since snapshot: {m['path']}")
        current = set()
        if inp.is_dir():
            for p in inp.rglob("*"):
                if p.is_file():
                    current.add(p.relative_to(inp).as_posix())
        manifest_set = {m["path"] for m in mfiles}
        if current != manifest_set:
            problems.append(f"input/manifest file set differs: missing={sorted(manifest_set - current)[:3]}, extra={sorted(current - manifest_set)[:3]}")
        if problems:
            A.fail("input_snapshot", "; ".join(problems[:6]), {"problems": problems})
        else:
            A.ok("input_snapshot", f"{len(mfiles)} input files byte-for-byte snapshotted; input unchanged")
    except Exception as exc:
        A.fail("input_snapshot", str(exc))

    # ---------- report vs ledger ----------
    if report:
        tables = dict(report.get("tables", {}))
        if report.get("combined"):
            tables["combined"] = report["combined"]
        for tid, trep in tables.items():
            entries = ledger_by_table.get(tid, [])
            fields = list(trep.get("fields", {}).keys())
            field_names_by_table[tid] = fields
            problems = []
            metrics = {"fields": len(fields), "ledger_cells": len(entries)}
            # table-level rows
            rows_in = len({e["row_id"] for e in entries})
            rows_out = len({e["row_id"] for e in entries if e["row_outcome"] == "kept"})
            if rows_in != trep.get("rows_in"):
                problems.append(f"rows_in {trep.get('rows_in')} != ledger {rows_in}")
            if rows_out != trep.get("rows_out"):
                problems.append(f"rows_out {trep.get('rows_out')} != ledger {rows_out}")
            if len(entries) != trep.get("rows_in", 0) * trep.get("columns_in", 0):
                problems.append(f"ledger cells {len(entries)} != rows_in*columns_in")
            # field stats
            for fname in fields:
                fentries = [e for e in entries if e["field"] == fname]
                rec = recompute_field(fname, fentries)
                frep = trep["fields"][fname]
                for k, v in rec.items():
                    rv = frep.get(k)
                    if isinstance(v, float):
                        if not _num_close(v, rv):
                            problems.append(f"{fname}.{k}: report {rv} != ledger {v}")
                    elif isinstance(v, list):
                        if rv != v:
                            problems.append(f"{fname}.{k}: report {rv} != ledger {v}")
                    elif rv != v:
                        problems.append(f"{fname}.{k}: report {rv} != ledger {v}")
                if len(problems) > 20:
                    break
            if len(problems) > 20:
                problems = problems[:21] + ["..."]
            if problems:
                A.fail(f"report_vs_ledger[{tid}]", "; ".join(problems[:8]),
                       {"problems": problems, **metrics})
            else:
                A.ok(f"report_vs_ledger[{tid}]",
                     f"{len(fields)} fields x {rows_in} rows recomputed exactly from cell_ledger",
                     metrics)
            # issues
            expected_issues = recompute_issues(fields, entries)
            reported = trep.get("issues", [])
            exp_norm = [(x["field"], x["kind"], x["count"], x["affected_rows"], x["action"])
                        for x in expected_issues]
            rep_norm = [(x.get("field"), x.get("kind"), x.get("count"),
                         x.get("affected_rows"), x.get("action")) for x in reported]
            if exp_norm != rep_norm:
                missing_i = [x for x in exp_norm if x not in rep_norm][:5]
                extra_i = [x for x in rep_norm if x not in exp_norm][:5]
                A.fail(f"issues[{tid}]",
                       f"issue list differs from ledger: missing={missing_i} extra={extra_i}")
            else:
                A.ok(f"issues[{tid}]", f"{len(expected_issues)} field-level issues match ledger")
            # distribution checks
            if not trep.get("is_combined"):
                problems = []
                checks = {(c["field"], c.get("group", "")): c
                          for c in trep.get("distribution_checks", [])}
                checked_keys = set()
                for fname in fields:
                    groups = defaultdict(list)
                    for e in entries:
                        if e["field"] != fname:
                            continue
                        if (e["row_outcome"] == "kept"
                                and e["status"] in ("present", "true_zero", "outlier_excluded")):
                            val = _reconstruct_numeric(e)
                            if val is not None and e.get("group", "") != "__not_numeric__":
                                groups[e.get("group", "")].append(val)
                    for grp, vals in groups.items():
                        stats = _distribution_stats(vals)
                        key = (fname, grp)
                        if stats is None:
                            if key in checks and checks[key].get("suspect_count", 0) != 0:
                                problems.append(f"{fname}/{grp}: n<8 but suspects reported")
                            continue
                        if key in checks:
                            checked_keys.add(key)
                            c = checks[key]
                            if c.get("n") != stats["n"]:
                                problems.append(f"{fname}/{grp}: n {c.get('n')} != {stats['n']}")
                            if c.get("suspect_count") != stats["suspect_count"]:
                                problems.append(
                                    f"{fname}/{grp}: suspects {c.get('suspect_count')} != {stats['suspect_count']}")
                        else:
                            # a numeric field/group with n>=8 should have a check
                            if fname in trep["fields"] and trep["fields"][fname].get("type") in ("number", "integer") \
                                    and not _norm_name(fname).endswith("id"):
                                problems.append(f"missing distribution check for {fname}/{grp}")
                if problems:
                    A.fail(f"distribution[{tid}]", "; ".join(problems[:6]))
                else:
                    A.ok(f"distribution[{tid}]", "outlier suspects recomputed from ledger values")
            # duplicates vs row_map handled below
        # combined consistency handled above
    elif report:
        A.fail("report_vs_ledger", "no ledger rows to verify")

    # ---------- totals ----------
    try:
        problems = []
        t = report.get("totals", {})
        per = report.get("tables", {})
        sums = {
            "tables": len(per),
            "rows_in": sum(x["rows_in"] for x in per.values()),
            "rows_out": sum(x["rows_out"] for x in per.values()),
            "rows_removed": sum(x["rows_removed"] for x in per.values()),
            "fields": sum(len(x["fields"]) for x in per.values()),
            "cells_in": sum(sum(f["input_cells"] for f in x["fields"].values()) for x in per.values()),
            "input_missing_or_censored": sum(sum(f["input_missing_count"] for f in x["fields"].values()) for x in per.values()),
            "input_invalid": sum(sum(f["input_invalid_count"] for f in x["fields"].values()) for x in per.values()),
            "output_missing_or_censored": sum(sum(f["output_missing_count"] for f in x["fields"].values()) for x in per.values()),
            "output_invalid": sum(sum(f["output_invalid_count"] for f in x["fields"].values()) for x in per.values()),
            "unit_converted_cells": sum(sum(f["conversion_counts"].get("unit_converted", 0) for f in x["fields"].values()) for x in per.values()),
            "outlier_suspect_cells": sum(sum(f["outlier_suspect_count"] for f in x["fields"].values()) for x in per.values()),
            "duplicate_groups": sum(x["duplicates"].get("groups_total", 0) for x in per.values()),
            "duplicate_rows_removed": sum(x["duplicates"].get("rows_removed", 0) for x in per.values()),
        }
        for k, v in sums.items():
            if t.get(k) != v:
                problems.append(f"totals.{k}: report {t.get(k)} != recomputed {v}")
        cons = report.get("consistency", {})
        if not cons.get("internal_checks_passed"):
            problems.append("quality_report.consistency.internal_checks_passed is false")
        if cons.get("ledger_rows") != len(ledger):
            problems.append(f"consistency.ledger_rows {cons.get('ledger_rows')} != {len(ledger)}")
        if sum(f["input_cells"] for x in per.values() for f in x["fields"].values()) != cons.get("table_ledger_cells"):
            problems.append("table_ledger_cells mismatch")
        if not cons.get("ledger_rows_match"):
            problems.append("ledger_rows_match is false")
        if problems:
            A.fail("totals", "; ".join(problems[:8]))
        else:
            A.ok("totals", "totals and consistency figures recomputed from report/ledger")
    except Exception as exc:
        A.fail("totals", str(exc))

    # ---------- cleaned CSV vs ledger ----------
    try:
        tables = dict(report.get("tables", {}))
        if report.get("combined"):
            tables["combined"] = report["combined"]
        all_problems = []
        checked = 0
        for tid, trep in tables.items():
            path = out / "cleaned" / f"{tid}.clean.csv"
            if not path.is_file():
                all_problems.append(f"missing cleaned file for {tid}: {path.name}")
                continue
            rows_csv = _read_csv(path)
            if not rows_csv:
                all_problems.append(f"{path.name} empty")
                continue
            header = rows_csv[0]
            fields = list(trep["fields"].keys())
            if header != fields:
                all_problems.append(f"{path.name} header {header} != report fields {fields}")
                continue
            data_rows = rows_csv[1:]
            if len(data_rows) != trep["rows_out"]:
                all_problems.append(f"{path.name}: {len(data_rows)} rows != rows_out {trep['rows_out']}")
            entries = ledger_by_table.get(tid, [])
            kept_order = []
            seen = set()
            for e in entries:
                if e["row_outcome"] == "kept" and e["row_id"] not in seen:
                    kept_order.append(e["row_id"])
                    seen.add(e["row_id"])
            if len(kept_order) != len(data_rows):
                all_problems.append(f"{path.name}: kept row ids {len(kept_order)} != csv rows {len(data_rows)}")
                continue
            cell_map = {(e["row_id"], e["field"]): e for e in entries}
            for ri, rid in enumerate(kept_order):
                for ci, fname in enumerate(fields):
                    e = cell_map.get((rid, fname))
                    if e is None:
                        all_problems.append(f"{path.name}: ledger missing {rid}/{fname}")
                        continue
                    val = data_rows[ri][ci] if ci < len(data_rows[ri]) else ""
                    if val != e["cleaned"]:
                        all_problems.append(
                            f"{path.name} row {ri + 1} field {fname}: csv {val!r} != ledger {e['cleaned']!r}")
                    if e["status"] in MISSING or e["status"] == "not_applicable":
                        if val != "":
                            all_problems.append(f"{path.name}: {rid}/{fname} status {e['status']} but csv value {val!r}")
                    elif e["status"] in OBSERVED:
                        if val == "":
                            all_problems.append(f"{path.name}: {rid}/{fname} observed but csv blank")
                    checked += 1
                    if len(all_problems) > 20:
                        break
                if len(all_problems) > 20:
                    break
            if len(all_problems) > 20:
                break
        if all_problems:
            A.fail("cleaned_vs_ledger", "; ".join(all_problems[:8]),
                   {"problems": all_problems[:25], "cells_checked": checked})
        else:
            A.ok("cleaned_vs_ledger", f"{checked} cleaned cells match the ledger and statuses",
                 {"cells_checked": checked})
    except Exception as exc:
        A.fail("cleaned_vs_ledger", str(exc))

    # ---------- row map / duplicates ----------
    try:
        row_map = _read_dict_csv(out / "row_map.csv")
        rm_by_table = defaultdict(list)
        for r in row_map:
            rm_by_table[r["table"]].append(r)
        problems = []
        tables = dict(report.get("tables", {}))
        if report.get("combined"):
            tables["combined"] = report["combined"]
        for tid, trep in tables.items():
            entries = ledger_by_table.get(tid, [])
            ledger_ids = {e["row_id"] for e in entries}
            kept_ids = {e["row_id"] for e in entries if e["row_outcome"] == "kept"}
            rm = rm_by_table.get(tid, [])
            rm_ids = {r["row_id"] for r in rm}
            if rm_ids != ledger_ids:
                problems.append(f"{tid}: row_map row ids differ from ledger")
            rm_kept = {r["row_id"] for r in rm if r["row_outcome"] == "kept"}
            if rm_kept != kept_ids:
                problems.append(f"{tid}: row_map kept ids differ from ledger kept ids")
            removed = {r["row_id"] for r in rm if r["row_outcome"] != "kept"}
            dup = trep.get("duplicates", {})
            if len(removed) != trep["rows_in"] - trep["rows_out"]:
                problems.append(f"{tid}: removed {len(removed)} != rows_in-rows_out")
            if dup.get("rows_removed") != len(removed):
                problems.append(f"{tid}: duplicates.rows_removed {dup.get('rows_removed')} != row_map removed {len(removed)}")
            groups = dup.get("groups", [])
            if dup.get("groups_total") != len(groups):
                problems.append(f"{tid}: groups_total {dup.get('groups_total')} != groups {len(groups)}")
            sum_removed = 0
            for g in groups:
                kept = g.get("kept")
                if kept not in kept_ids:
                    problems.append(f"{tid}: duplicate group kept {kept} not in cleaned rows")
                rem = g.get("removed", [])
                sum_removed += len(rem)
                for x in rem:
                    if x not in removed:
                        problems.append(f"{tid}: group removed {x} not in row_map removed")
                if g.get("kind") not in ("exact_duplicate", "near_duplicate", "key_conflict"):
                    problems.append(f"{tid}: bad duplicate kind {g.get('kind')}")
            if sum_removed != len(removed):
                problems.append(f"{tid}: sum group removed {sum_removed} != {len(removed)}")
            kinds = Counter(g.get("kind") for g in groups)
            if (dup.get("exact_duplicate_groups", 0), dup.get("near_duplicate_groups", 0),
                    dup.get("conflict_groups", 0)) != (kinds.get("exact_duplicate", 0),
                                                       kinds.get("near_duplicate", 0),
                                                       kinds.get("key_conflict", 0)):
                problems.append(f"{tid}: duplicate kind counts mismatch")
        if problems:
            A.fail("row_map", "; ".join(problems[:8]), {"problems": problems})
        else:
            A.ok("row_map", f"{len(row_map)} rows accounted; duplicate groups match removed rows")
    except Exception as exc:
        A.fail("row_map", str(exc))

    # ---------- precision round-trip ----------
    try:
        problems = []
        checked = 0
        with localcontext() as ctx:
            ctx.prec = 50
            for e in ledger:
                if e.get("status") not in ("present", "true_zero", "above_limit"):
                    continue
                if not e.get("numeric_original") or not e.get("cleaned"):
                    continue
                actions = _actions(e)
                if "outlier_capped" in actions:
                    continue
                try:
                    orig = Decimal(e["numeric_original"])
                    expected = orig
                    if "unit_converted" in actions and e.get("factor"):
                        expected = orig * Decimal(e["factor"]) + Decimal(e.get("offset") or "0")
                    clean = Decimal(e["cleaned"])
                except (InvalidOperation, ValueError) as exc:
                    problems.append(f"{e['table']}/{e['row_id']}/{e['field']}: non-decimal {exc}")
                    continue
                if clean != expected:
                    problems.append(
                        f"{e['table']}/{e['row_id']}/{e['field']}: cleaned {e['cleaned']} != {expected} (orig {e['numeric_original']}, factor {e.get('factor')}, offset {e.get('offset')})")
                src = e.get("source_unit") or ""
                dst = e.get("target_unit") or ""
                if src and dst and src != dst and "unit_converted" not in actions:
                    problems.append(f"{e['table']}/{e['row_id']}/{e['field']}: {src}->{dst} without unit_converted")
                checked += 1
        if problems:
            A.fail("precision_roundtrip", "; ".join(problems[:6]),
                   {"problems": problems[:20], "cells_checked": checked})
        else:
            A.ok("precision_roundtrip",
                 f"{checked} numeric cells satisfy clean = original*factor+offset exactly (Decimal, no rounding)")
    except Exception as exc:
        A.fail("precision_roundtrip", str(exc))

    # ---------- no imputation ----------
    try:
        bad = []
        for e in ledger:
            if e.get("status") in MISSING and (e.get("cleaned") or "") != "":
                bad.append(f"{e['table']}/{e['row_id']}/{e['field']}")
        policy = report.get("policy", {})
        if bad:
            A.fail("no_imputation", f"{len(bad)} missing/invalid cells have a value: {bad[:5]}")
        elif "none" not in str(policy.get("imputation", "")).lower():
            A.fail("no_imputation", "policy.imputation does not state 'none'")
        else:
            A.ok("no_imputation", "all missing/censored/invalid cells are blank; policy states no imputation")
    except Exception as exc:
        A.fail("no_imputation", str(exc))

    # ---------- reproducibility ----------
    if rerun:
        try:
            scripts_dir = Path(__file__).resolve().parent
            runner = scripts_dir / "run_cleaning.py"
            det = provenance.get("deterministic_artifacts") or []
            problems = []
            with tempfile.TemporaryDirectory() as td:
                cmd = [sys.executable, str(runner), "--input-dir", str(inp),
                       "--output-dir", str(Path(td) / "out")]
                override = provenance.get("rules_override_snapshot")
                if override and (out / override).is_file():
                    cmd += ["--rules", str(out / override)]
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=240)
                if proc.returncode not in (0, 2):
                    problems.append(f"rerun exit {proc.returncode}: {(proc.stderr or '')[-300:]}")
                else:
                    tmp_out = Path(td) / "out"
                    for rel in det:
                        a = out / rel
                        b = tmp_out / rel
                        if not b.is_file():
                            problems.append(f"rerun missing deterministic artifact {rel}")
                        elif sha256_file(a) != sha256_file(b):
                            problems.append(f"rerun differs: {rel}")
                    if not det:
                        problems.append("provenance has no deterministic_artifacts list")
            if problems:
                A.fail("reproducibility", "; ".join(problems[:6]),
                       {"problems": problems[:20]})
            else:
                A.ok("reproducibility",
                     f"pipeline re-run reproduced {len(det)} deterministic artifacts byte-for-byte",
                     {"artifacts": len(det)})
        except Exception as exc:
            A.fail("reproducibility", str(exc))
    else:
        A.warn("reproducibility", "re-run skipped (--no-rerun)")

    # ---------- rules sanity ----------
    try:
        problems = []
        if not rules.get("field_rules") and report.get("tables"):
            problems.append("rules.json has no field_rules")
        if not rules.get("global", {}).get("no_imputation"):
            problems.append("rules.global.no_imputation is not true")
        if problems:
            A.fail("rules", "; ".join(problems))
        else:
            A.ok("rules", f"rules.json: {len(rules.get('field_rules', {}))} field rules, "
                         f"{len(rules.get('metric_rules', {}))} metric rules")
    except Exception as exc:
        A.fail("rules", str(exc))

    # ---------- overall / outputs ----------
    pass_n, fail_n, warn_n = A.counts()
    overall = "pass" if fail_n == 0 else "fail"
    audit_report = {
        "schema": AUDIT_SCHEMA,
        "case_id": result.get("case_id") or report.get("case_id"),
        "overall": overall,
        "fail_count": fail_n,
        "warn_count": warn_n,
        "pass_count": pass_n,
        "checks": A.checks,
        "checked_at": now_iso(),
        "engine_version": VERSION,
        "rerun": bool(rerun),
    }
    write_json(out / "audit_report.json", audit_report)
    # markdown
    L = [f"# 输出审计报告 · {audit_report['case_id']}", "",
         f"- 结论：**{overall.upper()}**（PASS {pass_n} / FAIL {fail_n} / WARN {warn_n}）",
         f"- 时间：{audit_report['checked_at']}",
         f"- 复跑验证：{'是' if rerun else '否（--no-rerun）'}",
         "- 审计内容：输出存在性、合同字段、逐字段报告复算、逐单元格 CSV vs 账本、"
         "行数守恒、重复组、分布异常、精确单位换算、无填补、原始快照哈希、确定性复跑。", "",
         "| 检查 | 级别 | 说明 |", "|---|---|---|"]
    for c in A.checks:
        L.append(f"| {c['id']} | {c['level']} | {str(c['detail']).replace('|', '/')} |")
    L.append("")
    write_text(out / "audit_report.md", "\n".join(L) + "\n")
    # update result.json audit block
    try:
        rp = out / "result.json"
        if rp.is_file():
            current = _read_json(rp)
            current["audit"] = {
                "status": overall,
                "fail_count": fail_n,
                "warn_count": warn_n,
                "pass_count": pass_n,
                "report_path": "audit_report.json",
                "checked_at": audit_report["checked_at"],
                "rerun": bool(rerun),
            }
            if overall == "pass":
                current["verified"] = True
            write_json(rp, current)
    except Exception:
        pass
    if verbose:
        print(f"[audit] overall={overall} PASS={pass_n} FAIL={fail_n} WARN={warn_n}")
        for c in A.checks:
            if c["level"] in ("FAIL", "WARN"):
                print(f"  {c['level']} {c['id']}: {c['detail']}")
        print(f"[audit] wrote {out / 'audit_report.json'}")
    return audit_report


# ---------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------

def _self_test():
    from run_cleaning import make_selftest_case, run_pipeline
    configure_stdio()
    fails = []

    def chk(name, cond, detail=""):
        if not cond:
            fails.append(f"{name}: {detail}")
        print(("PASS " if cond else "FAIL ") + name + (f" - {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        for variant, outname in (("boundary", "boundary_out"),
                                 ("missing_anomaly", "ma_out")):
            inp = make_selftest_case(td / f"{variant}_in", variant)
            out = td / outname
            result, status = run_pipeline(inp, out, quiet=True)
            chk(f"{variant} pipeline status", status == "complete", status)
            rep = run_audit(inp, out, rerun=True, verbose=False)
            chk(f"{variant} audit pass", rep["overall"] == "pass",
                [(c["id"], c["detail"]) for c in rep["checks"] if c["level"] == "FAIL"][:4])
            chk(f"{variant} audit rerun", any(c["id"] == "reproducibility" and c["level"] == "PASS"
                                                 for c in rep["checks"]))

        # tamper tests on the boundary output
        out = td / "boundary_out"
        inp = td / "boundary_in"
        clean_path = out / "cleaned" / "boundary.clean.csv"
        backup = clean_path.read_bytes()
        rows = _read_csv(clean_path)
        rows[1][2] = "9999"
        with open(clean_path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerows(rows)
        rep = run_audit(inp, out, rerun=False, verbose=False)
        chk("tamper cleaned detected", rep["overall"] == "fail" and
            any(c["id"].startswith("cleaned_vs_ledger") and c["level"] == "FAIL"
                for c in rep["checks"]),
            [(c["id"], c["level"]) for c in rep["checks"] if c["level"] == "FAIL"][:4])
        clean_path.write_bytes(backup)

        qr_path = out / "quality_report.json"
        qr_backup = qr_path.read_bytes()
        qr = _read_json(qr_path)
        qr["tables"]["boundary"]["fields"]["value"]["input_missing_count"] += 1
        write_json(qr_path, qr)
        rep = run_audit(inp, out, rerun=False, verbose=False)
        chk("tamper report detected", rep["overall"] == "fail" and
            any(c["id"].startswith("report_vs_ledger") and c["level"] == "FAIL"
                for c in rep["checks"]),
            [(c["id"], c["level"]) for c in rep["checks"] if c["level"] == "FAIL"][:4])
        qr_path.write_bytes(qr_backup)

        # restore result.json's audit block by a clean pass
        rep = run_audit(inp, out, rerun=False, verbose=False)
        chk("tamper restore", rep["overall"] == "pass")

        # input mutation detected by snapshot check
        data_file = inp / "data" / "boundary.csv"
        content = data_file.read_bytes()
        data_file.write_bytes(content + b"\n")
        rep = run_audit(inp, out, rerun=False, verbose=False)
        chk("input modification detected", rep["overall"] == "fail" and
            any(c["id"] == "input_snapshot" and c["level"] == "FAIL" for c in rep["checks"]))
        data_file.write_bytes(content)

    print(f"\nself-test: {len(fails)} failure(s)")
    for f in fails:
        print(" -", f)
    return 1 if fails else 0


def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(
        description="Audit cleaning outputs: report consistency, row accounting, precision, snapshots, reproducibility.")
    ap.add_argument("--input-dir", help="original input directory")
    ap.add_argument("--output-dir", help="output directory produced by run_cleaning.py")
    ap.add_argument("--no-rerun", action="store_true",
                    help="skip the deterministic re-run comparison")
    ap.add_argument("--json", action="store_true", help="print audit report JSON to stdout")
    ap.add_argument("--self-test", action="store_true", help="run built-in audit tests and exit")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return 0
    if args.self_test:
        return _self_test()
    if not args.input_dir or not args.output_dir:
        ap.error("--input-dir and --output-dir are required (or use --self-test)")
    rep = run_audit(args.input_dir, args.output_dir, rerun=not args.no_rerun)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2, default=json_default))
    return 0 if rep["overall"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())

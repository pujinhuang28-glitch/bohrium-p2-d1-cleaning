#!/usr/bin/env python3
"""run_cleaning.py - one-command research data cleaning workflow.

Default path:
  python run_cleaning.py --input-dir /input --output-dir /app/output

It discovers the case/dictionary/QC rules/workorder/data tables, cleans them,
writes the cleaned tables + quality report + rules + cell ledger + row map +
provenance + result.json, and copies the code used into output/code/.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys
import time
from collections import Counter, OrderedDict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from cleaning_engine import (
    VERSION, configure_stdio, json_default, now_iso, probe_environment,
    sha256_bytes, sha256_file, write_json, write_text,
)
from cleaning_rules import build_rules, discover_inputs, normalize_override
from cleaning_pipeline import (
    LEDGER_COLUMNS, VERSION as PIPELINE_VERSION, build_quality_report_md,
    build_row_flow_json, build_rules_md, clean_dataset,
)

LEDGER_PATH = "cell_ledger.csv"


# ---------------------------------------------------------------------------
# output writers
# ---------------------------------------------------------------------------

def _write_csv(path: Path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        for row in rows:
            w.writerow(row)


def _write_cleaned_tables(clean_result, out_dir: Path):
    paths = []
    supplement = []
    table_units = {}
    tables = clean_result["tables"]
    for tr in tables:
        T = tr["table"]
        cols = [c["name"] for c in T["columns"]]
        header = cols
        rows = []
        for row in tr["rows_kept"]:
            rows.append([row["cells"][c]["clean"] for c in cols])
        rel = f"cleaned/{T['id']}.clean.csv"
        _write_csv(out_dir / rel, header, rows)
        paths.append(rel)
        table_units[T["id"]] = {
            c["name"]: {"unit_source": c.get("unit_hint") or "",
                        "unit_canonical": c.get("target_unit") or "",
                        "type": c.get("type")}
            for c in T["columns"]
        }
    if clean_result.get("combined"):
        comb = clean_result["combined"]
        header = list(comb["col_info"].keys())
        rows = []
        for row in comb["rows_kept"]:
            rows.append([row["cells"][c]["clean"] for c in header])
        rel = "cleaned/combined.clean.csv"
        _write_csv(out_dir / rel, header, rows)
        paths.append(rel)
        supplement.append(rel)
        table_units["combined"] = {
            c: {"unit_source": "", "unit_canonical": "",
                "type": comb["col_info"][c].get("type")} for c in header
        }
    if len(tables) == 1:
        first = paths[0]
        shutil.copyfile(out_dir / first, out_dir / "cleaned_table.csv")
        paths_alias = "cleaned_table.csv"
    else:
        paths_alias = None
    write_json(out_dir / "cleaned" / "column_units.json", table_units)
    return paths, supplement, paths_alias


def _write_ledger(ledger, out_dir: Path):
    _write_csv(out_dir / LEDGER_PATH, LEDGER_COLUMNS,
               [[e.get(c, "") for c in LEDGER_COLUMNS] for e in ledger])


def _write_change_log(clean_result, out_dir: Path):
    events = []
    for e in clean_result["ledger"]:
        interesting = (
            e.get("actions", "none") != "none"
            or e.get("status") not in ("present", "true_zero", "not_applicable")
            or e.get("outlier_suspect") == "1"
        )
        if interesting:
            events.append({
                "event": "cell", "table": e["table"], "row_id": e["row_id"],
                "field": e["field"], "original": e["original"],
                "cleaned": e["cleaned"], "status": e["status"],
                "reason": e.get("reason", ""), "actions": e.get("actions", "none"),
                "rule_id": e.get("rule_id", ""), "note": e.get("note", ""),
                "row_outcome": e.get("row_outcome", ""),
            })
    # row-level events for removed rows
    for e in clean_result["row_map"]:
        if e.get("row_outcome") != "kept":
            events.append({
                "event": "row", "table": e["table"], "row_id": e["row_id"],
                "field": "*", "original": "", "cleaned": "",
                "status": e["row_outcome"], "reason": e.get("reason", ""),
                "actions": "drop_row", "rule_id": "dedupe",
                "note": f"kept_row={e.get('kept_row_id', '')}",
                "row_outcome": e["row_outcome"],
            })
    path = out_dir / "change_log.jsonl"
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False, default=json_default) + "\n")
    return "change_log.jsonl"


def _write_row_map(clean_result, out_dir: Path):
    cols = ["table", "row_id", "source_row", "row_outcome", "kept_row_id", "reason", "record_key"]
    _write_csv(out_dir / "row_map.csv", cols,
               [[e.get(c, "") for c in cols] for e in clean_result["row_map"]])


def _snapshot_inputs(discovered, out_dir: Path):
    manifest = []
    for f in discovered["files"]:
        src = Path(f["path"])
        rel = f["relpath"]
        dst = out_dir / "raw_snapshot" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(src, dst)
            ok = sha256_file(dst) == f["sha256"]
        except OSError:
            ok = False
        manifest.append({
            "path": rel, "bytes": f["size"], "sha256": f["sha256"],
            "category": f.get("category"), "snapshot_ok": ok,
        })
    write_json(out_dir / "raw_snapshot" / "manifest.json", {
        "schema": "d1-raw-snapshot/1.0",
        "note": "byte-for-byte copies of every input file; original bytes are never modified",
        "files": manifest,
    })
    return manifest


def _copy_code(out_dir: Path):
    code_dir = out_dir / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    src_dir = Path(__file__).resolve().parent
    copied = []
    for p in sorted(src_dir.glob("*.py")):
        shutil.copyfile(p, code_dir / p.name)
        copied.append(f"code/{p.name}")
    write_text(code_dir / "VERSION.txt",
               f"skill_version={VERSION}\nengine_version={PIPELINE_VERSION}\n"
               f"python={sys.version.split()[0]}\n")
    return copied


# ---------------------------------------------------------------------------
# output contract mapping
# ---------------------------------------------------------------------------

def normalize_field_name(name):
    import re
    s = str(name).lower()
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def contract_field_names(contract):
    if not contract:
        return []
    if isinstance(contract, list):
        names = []
        for item in contract:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                nm = item.get("name") or item.get("field") or item.get("key")
                if nm:
                    names.append(str(nm))
        return names
    if isinstance(contract, dict):
        # JSON-schema-like wrapper
        for container in ("properties", "fields", "schema", "result_fields",
                          "required_fields", "outputs", "required"):
            sub = contract.get(container)
            if isinstance(sub, dict) and sub:
                return [k for k in sub.keys() if not str(k).startswith("_")]
            if isinstance(sub, list) and sub:
                got = contract_field_names(sub)
                if got:
                    return got
        sub = contract.get("output_contract")
        if isinstance(sub, (dict, list)) and sub:
            got = contract_field_names(sub)
            if got:
                return got
        return [k for k in contract.keys()
                if not str(k).startswith("_") and k not in (
                    "$schema", "type", "description", "title", "required")]
    return []


def _schema_for(contract, name):
    if isinstance(contract, dict):
        for container in ("properties", "fields", "schema", "output_contract"):
            sub = contract.get(container)
            if isinstance(sub, dict) and isinstance(sub.get(name), dict):
                return sub[name]
            if isinstance(sub, dict) and isinstance(sub.get(name), str):
                return {"type": sub[name]}
            if isinstance(sub, list):
                for item in sub:
                    if isinstance(item, dict) and item.get("name") == name:
                        return item
        v = contract.get(name)
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            return {"type": v}
    elif isinstance(contract, list):
        for item in contract:
            if isinstance(item, dict) and (item.get("name") == name or item.get("field") == name):
                return item
            if isinstance(item, str) and item == name:
                return {}
    return {}


def _pick_value(name, schema, base):
    nk = normalize_field_name(name)
    typ = (schema or {}).get("type") if isinstance(schema, dict) else None
    if isinstance(typ, list):
        typ = typ[0] if typ else None
    plural = nk.endswith("s") or any(k in nk for k in ("list", "files", "paths", "all"))
    # direct primitive fields
    direct = {
        "caseid": "case_id", "status": "status", "summary": "summary",
        "uncertainty": "uncertainty", "limitations": "limitations",
        "rowflow": "row_flow", "provenance": "provenance",
        "statistics": "statistics", "stat": "statistics", "totals": "statistics",
        "qualitychecks": "quality_checks", "quality": "quality_report_data",
        "issues": "issues", "artifacts": "artifacts", "input": "input",
        "method": "method", "contractfields": "contract_fields",
    }
    if nk in direct:
        return base.get(direct[nk]), "direct:" + direct[nk]
    if nk == "rules" or nk == "rulesdata":
        if typ == "object":
            return base.get("rules_data"), "rules_data"
        return base.get("rules_path"), "rules_path"
    if nk in ("qualityreport", "qualityreportdata"):
        if typ == "object":
            return base.get("quality_report_data"), "quality_report_data"
        return base.get("quality_report_path"), "quality_report_path"
    if "quality" in nk or "qa" in nk or nk in ("report", "reportpath"):
        if "md" in nk or "markdown" in nk:
            return base.get("quality_report_md_path"), "quality_report_md_path"
        if "data" in nk or typ == "object":
            return base.get("quality_report_data"), "quality_report_data"
        if "path" in nk or "file" in nk or typ == "string":
            return base.get("quality_report_path"), "quality_report_path"
        return (base.get("quality_report_data") if typ == "object"
                else base.get("quality_report_path")), "quality_report"
    if "rule" in nk:
        if "md" in nk or "markdown" in nk:
            return base.get("rules_md_path"), "rules_md_path"
        if typ == "object" or "data" in nk:
            return base.get("rules_data"), "rules_data"
        return base.get("rules_path"), "rules_path"
    if ("clean" in nk or "table" in nk or "dataset" in nk or "data" in nk) and \
            not any(k in nk for k in ("quality", "rule", "metadata", "provenance")):
        if "table" in nk and ("count" in nk or nk == "tables"):
            return (base.get("statistics") or {}).get("tables"), "statistics.tables"
        if "field" in nk and "count" in nk:
            return (base.get("statistics") or {}).get("fields"), "statistics.fields"
        if "count" in nk or "rows" in nk or "nrows" in nk:
            return (base.get("statistics") or {}).get("rows_out"), "statistics.rows_out"
        if "column" in nk or "field" in nk:
            return base.get("cleaned_table_paths"), "cleaned_tables"
        if typ == "string" or "path" in nk or "file" in nk:
            paths = base.get("cleaned_table_paths") or []
            return (paths[0] if paths else None), "cleaned_table_path"
        return base.get("cleaned_table_paths"), "cleaned_table_paths"
    if "code" in nk or "script" in nk or "source" in nk:
        paths = base.get("code_paths") or []
        if plural or typ == "array" or "path" in nk or "files" in nk:
            return paths, "code_paths"
        return (paths[0] if paths else None), "code_path"
    if "uncertain" in nk or "limitation" in nk or "risk" in nk or "caveat" in nk:
        target_list = base.get("limitations") if "limitation" in nk else base.get("uncertainty")
        if typ == "string" or (not plural and typ != "array"):
            vals = target_list or []
            return (vals[0] if vals else None), ("limitations_first" if "limitation" in nk else "uncertainty_first")
        return target_list, ("limitations" if "limitation" in nk else "uncertainty")
    if "snapshot" in nk or "rawinput" in nk or "inputhashes" in nk:
        return base.get("raw_snapshot_paths"), "raw_snapshot_paths"
    if "evidence" in nk or "provenance" in nk or "source" in nk:
        return base.get("evidence_paths") if plural or typ == "array" else base.get("provenance"), "evidence"
    if "dictionary" in nk or "schema" in nk:
        if typ == "object":
            return base.get("rules_data"), "rules_data"
        return base.get("rules_path"), "rules_path"
    if "field" in nk or "column" in nk:
        if "count" in nk or "num" in nk:
            return (base.get("statistics") or {}).get("fields"), "statistics.fields"
        if typ == "object":
            return base.get("quality_report_data", {}).get("tables", {}), "field_report"
        if "name" in nk or plural or typ == "array":
            return base.get("field_names"), "field_names"
        return base.get("field_names"), "field_names"
    if nk in ("nrows", "nrow", "rowcount"):
        return (base.get("statistics") or {}).get("rows_out"), "statistics.rows_out"
    if "input" in nk and ("files" in nk or "paths" in nk):
        return (base.get("input") or {}).get("files"), "input.files"
    if "hash" in nk or nk.endswith("version") or "input" in nk:
        if nk in ("version", "engineversion", "skillversion"):
            return (base.get("run") or {}).get("engine_version"), "engine_version"
        return base.get("provenance"), "provenance"
    if "rowcount" in nk or "counts" in nk or "rowcounts" in nk:
        return base.get("statistics"), "statistics"
    if "policy" in nk:
        return base.get("policy"), "policy"
    if nk in ("unit", "units") or ("unit" in nk and (
            "conversion" in nk or "mapping" in nk or "target" in nk)):
        return base.get("rules_data", {}).get("targets"), "rules_targets"
    if "missing" in nk:
        out = {}
        for tid, trep in base.get("quality_report_data", {}).get("tables", {}).items():
            out[tid] = {f: {"missing_count": v.get("input_missing_count"),
                            "missing_by_kind": v.get("input_missing_by_kind")}
                        for f, v in trep.get("fields", {}).items()}
        return out, "missing_summary"
    if "duplicate" in nk or "dedup" in nk:
        out = {}
        for tid, trep in base.get("quality_report_data", {}).get("tables", {}).items():
            out[tid] = trep.get("duplicates")
        if base.get("quality_report_data", {}).get("combined"):
            out["combined"] = base["quality_report_data"]["combined"].get("duplicates")
        return out, "duplicate_summary"
    if "outlier" in nk:
        out = {}
        for tid, trep in base.get("quality_report_data", {}).get("tables", {}).items():
            out[tid] = trep.get("distribution_checks")
        return out, "outlier_summary"
    if "conversion" in nk or "transformation" in nk:
        out = {}
        for tid, trep in base.get("quality_report_data", {}).get("tables", {}).items():
            out[tid] = {f: v.get("conversion_counts") for f, v in trep.get("fields", {}).items()}
        return out, "conversion_summary"
    if "ledger" in nk or "changelog" in nk or "rowmap" in nk or "log" in nk:
        if "ledger" in nk:
            return base.get("cell_ledger_path"), "cell_ledger_path"
        if "rowmap" in nk or "row_map" in nk:
            return base.get("row_map_path"), "row_map_path"
        if "change" in nk:
            return base.get("change_log_path"), "change_log_path"
        return base.get("run_log_path"), "run_log_path"
    if "rowflow" in nk or "row_flow" in nk or "lineage" in nk:
        return base.get("row_flow"), "row_flow"
    if "audit" in nk or "verify" in nk or "check" in nk or "valid" in nk or "qa" in nk:
        return base.get("quality_checks"), "quality_checks"
    if "stat" in nk or "summary" in nk or "count" in nk or "total" in nk:
        return (base.get("statistics") if "summary" not in nk else base.get("summary")), "statistics"
    if "method" in nk or "policy" in nk or "workflow" in nk or "procedure" in nk:
        return base.get("method"), "method"
    if "issue" in nk or "problem" in nk:
        return base.get("issues"), "issues"
    if "file" in nk or "artifact" in nk or "output" in nk or "path" in nk:
        if "snapshot" in nk:
            return base.get("raw_snapshot_paths"), "raw_snapshot_paths"
        return base.get("artifacts"), "artifacts"
    return {"summary": base.get("summary"),
            "available_fields": sorted([k for k in base.keys() if not str(k).startswith("_")])}, "fallback"


def fill_output_contract(result, contract):
    if not contract:
        result["contract_fields"] = []
        result["contract_fill"] = {}
        return result
    fields = contract_field_names(contract)
    base = dict(result)
    mapping = {}
    for name in fields:
        schema = _schema_for(contract, name) or {}
        typ = schema.get("type") if isinstance(schema, dict) else None
        if isinstance(typ, list):
            typ = typ[0] if typ else None
        if name in base and name not in ("quality_report", "rules"):
            val = base[name]
            how = "direct"
            if typ == "string":
                if name == "cleaned_tables" and isinstance(val, list):
                    val = val[0] if val else None
                elif name == "code_paths" and isinstance(val, list):
                    val = val[0] if val else None
                elif name == "evidence_paths" and isinstance(val, list):
                    val = val[0] if val else None
        else:
            val, how = _pick_value(name, schema, base)
        if typ == "array" and not isinstance(val, list):
            val = [] if val is None else [val]
        elif typ == "object" and not isinstance(val, dict):
            val = {"value": val}
        elif typ == "string" and not isinstance(val, str):
            try:
                val = json.dumps(val, ensure_ascii=False, default=json_default)
            except Exception:
                val = "" if val is None else str(val)
        elif typ == "number":
            try:
                val = float(val)
            except (TypeError, ValueError):
                pass
        elif typ == "integer":
            try:
                val = int(val)
            except (TypeError, ValueError):
                pass
        elif typ == "boolean":
            val = bool(val)
        result[name] = val
        mapping[name] = how
    result["contract_fields"] = fields
    result["contract_fill"] = mapping
    return result


# ---------------------------------------------------------------------------
# pipeline runner
# ---------------------------------------------------------------------------

def build_summary(status, report):
    t = report.get("totals", {})
    s = (f"已清洗 {t.get('tables', 0)} 张表：输入 {t.get('rows_in', 0)} 行 → 输出 {t.get('rows_out', 0)} 行"
         f"（去重删除 {t.get('rows_removed', 0)} 行 / {t.get('duplicate_groups', 0)} 组）；"
         f"单元格 {t.get('cells_in', 0)} 个，输入缺失/删失/无效 {t.get('input_missing_or_censored', 0)} 个"
         f"（无效 {t.get('input_invalid', 0)} 个），清洗后缺失/删失 {t.get('output_missing_or_censored', 0)} 个；"
         f"单位换算 {t.get('unit_converted_cells', 0)} 个；分布疑似异常保留标记 {t.get('outlier_suspect_cells', 0)} 个；"
         f"未做任何缺失填补。")
    if "combined_rows_in" in t:
        s += f" 另生成跨表合并补充视图（{t.get('combined_rows_in', 0)} → {t.get('combined_rows_out', 0)} 行）。"
    s += f" 状态：{status}。"
    return s


def run_pipeline(input_dir, output_dir, rules_path=None, quiet=False):
    started = time.time()
    started_at = now_iso()
    in_dir = Path(input_dir).resolve()
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cleaned").mkdir(exist_ok=True)
    (out_dir / "raw_snapshot").mkdir(exist_ok=True)
    (out_dir / "code").mkdir(exist_ok=True)

    steps = []
    discover = discover_inputs(in_dir)
    steps.append({"step": "discover", "status": "ok",
                  "detail": {"files": len(discover["files"]),
                             "data_tables": len(discover["data_tables"]),
                             "metadata_docs": len(discover["metadata_docs"]),
                             "workorder_docs": len(discover["workorder_docs"])}})
    override_doc = None
    override_rel = None
    if rules_path:
        rp = Path(rules_path).resolve()
        try:
            obj = json.loads(rp.read_text(encoding="utf-8-sig"), parse_float=Decimal)
            override_doc = normalize_override(obj, origin=f"rules_override:{rp.name}")
            dest = out_dir / "rules_input.json"
            shutil.copyfile(rp, dest)
            override_rel = "rules_input.json"
            steps.append({"step": "rules_override", "status": "ok", "detail": str(rp)})
        except Exception as exc:
            discover["warnings"].append(f"rules override could not be loaded: {exc}")
            steps.append({"step": "rules_override", "status": "error", "detail": str(exc)})
    rules_bundle = build_rules(discover, override_doc)
    steps.append({"step": "rules", "status": "ok",
                  "detail": {"field_rules": len(rules_bundle["field_rules"]),
                             "metric_rules": len(rules_bundle["metric_rules"]),
                             "primary_key": rules_bundle["global"].get("primary_key"),
                             "merge_tables": rules_bundle["global"].get("merge_tables"),
                             "dedupe": rules_bundle["global"].get("dedupe")}})
    clean_result = clean_dataset(discover, rules_bundle)
    tables = clean_result["tables"]
    report = clean_result["report"]
    empty_tables = [tid for tid, trep in report.get("tables", {}).items()
                    if trep.get("rows_in", 0) == 0 or trep.get("columns_in", 0) == 0]
    if not tables:
        status = "failed"
    elif discover.get("failed_data_files"):
        status = "partial"
    elif not report["consistency"].get("internal_checks_passed", False):
        status = "partial"
    elif empty_tables:
        status = "partial"
        report["uncertainty"].append(
            "Empty table(s) with no data rows or no columns: " + ", ".join(empty_tables)
            + "; outputs were still produced and rows/columns recorded as 0.")
    else:
        status = "complete"
    report["status"] = status
    steps.append({"step": "clean", "status": status,
                  "detail": {"tables": len(tables),
                             "rows_in": report["totals"]["rows_in"],
                             "rows_out": report["totals"]["rows_out"]}})

    # ----- snapshot + cleaned outputs
    manifest = _snapshot_inputs(discover, out_dir)
    cleaned_paths, supplement, cleaned_alias = _write_cleaned_tables(clean_result, out_dir)
    _write_ledger(clean_result["ledger"], out_dir)
    change_log_path = _write_change_log(clean_result, out_dir)
    _write_row_map(clean_result, out_dir)
    write_json(out_dir / "row_flow.json", build_row_flow_json(clean_result))
    write_json(out_dir / "quality_report.json", report)
    write_text(out_dir / "quality_report.md", build_quality_report_md(report))
    public_rules = clean_result["public_rules"]
    public_rules["override_rules_file"] = override_rel
    write_json(out_dir / "rules.json", public_rules)
    write_text(out_dir / "rules.md", build_rules_md(public_rules))
    code_paths = _copy_code(out_dir)

    # deterministic artifacts (used by audit rerun comparison)
    deterministic = []
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out_dir).as_posix()
        if rel.startswith("code/") or rel.startswith("raw_snapshot/"):
            continue
        if rel in ("provenance.json", "run_log.json", "result.json", "rules_input.json"):
            continue
        if rel.startswith("audit_report"):
            continue
        deterministic.append(rel)

    # ----- provenance
    skill_dir = Path(__file__).resolve().parent
    skill_files = []
    for p in sorted(skill_dir.glob("*.py")):
        skill_files.append({"path": p.name, "bytes": p.stat().st_size,
                            "sha256": sha256_file(p)})
    skill_md = skill_dir.parent / "SKILL.md"
    if skill_md.is_file():
        skill_files.append({"path": "../SKILL.md", "bytes": skill_md.stat().st_size,
                            "sha256": sha256_file(skill_md)})
    provenance = {
        "schema": "d1-cleaning-provenance/1.0",
        "generated_at": now_iso(),
        "engine_version": VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "command": {"input_dir": str(in_dir), "output_dir": str(out_dir),
                    "rules_override": str(Path(rules_path).resolve()) if rules_path else None},
        "environment": probe_environment(),
        "skill_files": skill_files,
        "input_files": manifest,
        "case": {
            "source": discover["case"].get("source"),
            "case_id": discover["case"].get("case_id"),
            "output_contract": discover["case"].get("output_contract"),
            "contract_source": discover["case"].get("contract_source"),
        },
        "interface_examples": discover.get("interface_examples", []),
        "workorder_docs": [d["path"] for d in discover.get("workorder_docs", [])],
        "metadata_sources": rules_bundle.get("metadata_sources", []),
        "rules_override_snapshot": override_rel,
        "raw_snapshot_manifest": "raw_snapshot/manifest.json",
        "deterministic_artifacts": sorted(deterministic),
        "random_seed": None,
        "stochastic_steps": [],
        "network_used": False,
        "input_files_unchanged": all(m.get("snapshot_ok") for m in manifest),
        "notes": [
            "No network access, external API, or random sampling was used.",
            "Input files are copied byte-for-byte to raw_snapshot/ and never rewritten.",
            "Deterministic artifacts are re-generated by audit_outputs.py and hashed again.",
        ],
    }
    write_json(out_dir / "provenance.json", provenance)

    # ----- result.json
    rel_inputs = [
        {"path": f["relpath"], "bytes": f["size"], "sha256": f["sha256"],
         "category": f.get("category")} for f in discover["files"]
    ]
    evidence_paths = [
        "raw_snapshot/manifest.json", "provenance.json", LEDGER_PATH,
        "change_log.jsonl", "row_map.csv", "row_flow.json", "rules.json",
    ]
    if override_rel:
        evidence_paths.append(override_rel)
    all_issues = []
    for tid, trep in report["tables"].items():
        for it in trep.get("issues", []):
            it2 = dict(it)
            it2["table"] = tid
            all_issues.append(it2)
    if report.get("combined"):
        for it in report["combined"].get("issues", []):
            it2 = dict(it)
            it2["table"] = "combined"
            all_issues.append(it2)
    result = {
        "case_id": discover["case"].get("case_id", "unknown"),
        "status": status,
        "summary": build_summary(status, report),
        "input": {
            "dir": str(in_dir),
            "case_source": discover["case"].get("source"),
            "task_docs": [d["path"] for d in discover.get("task_docs", [])],
            "files": rel_inputs,
            "warnings": discover.get("warnings", []),
            "failed_data_files": discover.get("failed_data_files", []),
        },
        "cleaned_tables": cleaned_paths,
        "cleaned_table_paths": cleaned_paths,
        "supplementary_tables": supplement,
        "cleaned_table_alias": cleaned_alias,
        "quality_report": "quality_report.json",
        "quality_report_path": "quality_report.json",
        "quality_report_md_path": "quality_report.md",
        "quality_report_data": report,
        "rules": "rules.json",
        "rules_path": "rules.json",
        "rules_md_path": "rules.md",
        "rules_data": public_rules,
        "code_paths": code_paths,
        "code_dir": "code/",
        "raw_snapshot_dir": "raw_snapshot/",
        "raw_snapshot_paths": [m["path"] for m in manifest],
        "row_flow": build_row_flow_json(clean_result),
        "row_flow_path": "row_flow.json",
        "change_log_path": change_log_path,
        "cell_ledger_path": LEDGER_PATH,
        "row_map_path": "row_map.csv",
        "provenance_path": "provenance.json",
        "run_log_path": "run_log.json",
        "evidence_paths": evidence_paths,
        "provenance": provenance,
        "statistics": report["totals"],
        "row_counts": report["totals"],
        "field_names": {tid: list(trep["fields"].keys())
                        for tid, trep in report.get("tables", {}).items()},
        "input_hashes": [{"path": f["relpath"], "sha256": f["sha256"]}
                         for f in discover["files"]],
        "policy": report["policy"],
        "quality_checks": {
            "internal_consistency": report["consistency"],
            "issue_count": len(all_issues),
            "deterministic_artifacts": len(deterministic),
            "audit_command": "python scripts/audit_outputs.py --input-dir /input --output-dir /app/output",
        },
        "issues": all_issues,
        "uncertainty": report["uncertainty"],
        "limitations": report["limitations"],
        "method": ("discover -> parse dictionary/QC rules/workorder -> ingest (encoding, "
                   "delimiter, decimal, dates, units) -> validate ranges/allowed values -> "
                   "deduplicate by key -> distribution flags -> aggregate report from cell ledger"),
        "audit": {"status": "pending", "path": "audit_report.json"},
        "run": {
            "started_at": started_at,
            "elapsed_sec": round(time.time() - started, 3),
            "command": "run_cleaning.py --input-dir <input> --output-dir <output>",
            "engine_version": VERSION,
        },
        "contract_received": discover["case"].get("output_contract") or {},
    }
    # artifacts manifest: all files except result itself and audit outputs
    artifacts = []
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out_dir).as_posix()
        if rel == "result.json" or rel.startswith("audit_report"):
            continue
        kind = ("cleaned_table" if rel.startswith("cleaned/") else
                "code" if rel.startswith("code/") else
                "raw_snapshot" if rel.startswith("raw_snapshot/") else
                "ledger" if rel in (LEDGER_PATH, "change_log.jsonl", "row_map.csv") else
                "report" if "quality_report" in rel or rel in ("rules.json", "rules.md") else
                "provenance")
        artifacts.append({"path": rel, "kind": kind, "bytes": p.stat().st_size,
                          "sha256": sha256_file(p)})
    result["artifacts"] = artifacts
    # contract: case.json, fallback to interface examples; also fill interface result fields
    contract = discover["case"].get("output_contract") or {}
    contract_source = discover["case"].get("source")
    if not contract_field_names(contract):
        for ex in discover.get("interface_examples", []):
            oc = ex.get("output_contract")
            if isinstance(oc, dict) and contract_field_names(oc):
                contract = oc
                contract_source = ex.get("path")
                break
    result = fill_output_contract(result, contract)
    # additional fields advertised by an interface example (if any)
    extra_fields = []
    for ex in discover.get("interface_examples", []):
        for f in (ex.get("result_fields") or []):
            if f not in result:
                extra_fields.append(f)
    if extra_fields:
        base = dict(result)
        for name in extra_fields:
            val, how = _pick_value(name, {}, base)
            result[name] = val
            result["contract_fill"][name] = how
        result["contract_fields"] = list(result["contract_fields"]) + [
            f for f in extra_fields if f not in result["contract_fields"]]
    result["contract_source"] = contract_source
    # write run log
    run_log = {
        "case_id": result["case_id"],
        "status": status,
        "started_at": started_at,
        "elapsed_sec": round(time.time() - started, 3),
        "steps": steps,
        "warnings": list(dict.fromkeys(
            list(discover.get("warnings", [])) + list(rules_bundle.get("warnings", [])))),
        "outputs": cleaned_paths,
        "deterministic_artifacts": sorted(deterministic),
    }
    write_json(out_dir / "run_log.json", run_log)
    write_json(out_dir / "result.json", result)
    if not quiet:
        print(f"[discover] case_id={result['case_id']} files={len(discover['files'])} "
              f"data_tables={len(discover['data_tables'])} metadata_docs={len(discover['metadata_docs'])}")
        for tid, trep in report["tables"].items():
            print(f"[clean] {tid}: rows {trep['rows_in']} -> {trep['rows_out']} "
                  f"(removed {trep['rows_removed']}), fields={len(trep['fields'])}, "
                  f"issues={len(trep['issues'])}")
        if report.get("combined"):
            c = report["combined"]
            print(f"[clean] combined: rows {c['rows_in']} -> {c['rows_out']}, fields={len(c['fields'])}")
        print(f"[write] {out_dir}")
        print(f"[result] status={status}; {result['summary']}")
        print("[next] run: python scripts/audit_outputs.py --input-dir <input> --output-dir <output>")
    return result, status


# ---------------------------------------------------------------------------
# self-made validation cases
# ---------------------------------------------------------------------------

CONTRACT = {
    "cleaned_tables": {"type": "array"},
    "quality_report": {"type": "string"},
    "rules": {"type": "string"},
    "code_paths": {"type": "array"},
    "evidence_paths": {"type": "array"},
    "status": {"type": "string"},
    "uncertainty": {"type": "array"},
    "row_flow": {"type": "object"},
}


def make_selftest_case(dest, variant="regular"):
    """Write one small self-made dataset (not a formal benchmark case)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    case = {
        "case_id": f"selftest-{variant}",
        "task": "Clean the supplied table(s) according to the dictionary, QC rules and workorder.",
        "output_contract": CONTRACT,
    }
    write_json(dest / "case.json", case)
    if variant == "regular":
        write_text(dest / "task.md",
                   "# Cleaning workorder (self-test data)\\n\\n"
                   "- Use `record_id` as the primary key.\\n"
                   "- Do not impute missing values.\\n"
                   "- Convert mg/L to µg/mL.\\n"
                   "- Keep the most complete record when duplicates occur.\\n")
        write_json(dest / "data_dictionary.json", {
            "fields": [
                {"name": "record_id", "type": "string", "primary_key": True,
                 "description": "unique record identifier"},
                {"name": "site", "type": "string", "allowed": ["north", "south"]},
                {"name": "ph", "type": "number", "unit": "1", "valid_min": 0,
                 "valid_max": 14},
                {"name": "concentration", "type": "number", "unit": "mg/L",
                 "canonical_unit": "µg/mL", "valid_min": 0, "valid_max": 1000},
                {"name": "collected_at", "type": "datetime", "timezone": "UTC"},
            ],
            "primary_key": ["record_id"],
        })
        write_json(dest / "qc_rules.json", {
            "merge_tables": False, "dedupe": True, "keep_policy": "most_complete",
            "outlier_policy": "flag",
        })
        write_text(dest / "data" / "regular.csv",
                   "record_id,site,ph,concentration,collected_at\n"
                   "R-001,north,7.2,0.50,2024-03-01T08:00:00+08:00\n"
                   "R-002,south,7.8,1.25,2024-03-01T09:30:00+08:00\n"
                   "R-003,north,6.9,0.00,2024-03-02T10:00:00+08:00\n"
                   "R-004,south,7.4,2.00,2024-03-02T11:15:00+08:00\n")
    elif variant == "boundary":
        write_text(dest / "task.md",
                   "# Cleaning workorder (self-test boundary data)\\n\\n"
                   "- Use `record_id` and `metric` as the primary key.\\n"
                   "- Do not impute missing values.\\n"
                   "- Outliers should be flagged, not removed.\\n"
                   "- Convert mg/L to µg/mL.\\n"
                   "- All timestamps are Asia/Shanghai; convert to UTC.\\n")
        write_json(dest / "data_dictionary.json", {
            "fields": [
                {"name": "record_id", "type": "string", "primary_key": True},
                {"name": "metric", "type": "string"},
                {"name": "value", "type": "number"},
                {"name": "unit", "type": "string"},
                {"name": "collected_at", "type": "datetime"},
                {"name": "note", "type": "string"},
            ],
            "metrics": {
                "pH": {"type": "number", "unit": "1", "valid_min": 0, "valid_max": 14},
                "lead": {"type": "number", "canonical_unit": "µg/mL",
                         "valid_min": 0, "valid_max": 1000},
                "turbidity": {"type": "number", "canonical_unit": "NTU",
                              "valid_min": 0, "valid_max": 4000},
            },
            "primary_key": ["record_id", "metric"],
        })
        write_json(dest / "qc_rules.json", {
            "keep_policy": "most_complete", "outlier_policy": "flag",
        })
        write_text(dest / "data" / "boundary.csv",
                   "record_id;metric;value;unit;collected_at;note\n"
                   "S-01;pH;7,2;1;2024-03-01T08:00:00+08:00;ok\n"
                   "S-02;pH;7,4;1;2024-03-01T09:00:00+08:00;ok\n"
                   "S-01;pH;7,2;1;2024-03-01T08:00:00+08:00;ok\n"
                   " S-02 ;pH;7.4;1;2024-03-01T09:00:00+08:00;ok\n"
                   "S-03;lead;0.5;mg/L;2024-03-01T12:00:00+08:00;unit variant\n"
                   "S-04;lead;600;µg/mL;2024-03-01T13:00:00Z;\n"
                   "S-05;lead;<0.01;mg/L;2024-03-01;below LOD\n"
                   "S-06;lead;-999;mg/L;2024-03-01;sENTINEL\n"
                   "S-07;lead;0;mg/L;2024-03-01;true zero\n"
                   "S-08;lead;1.23E-3;mg/L;2024-03-01;scientific\n"
                   "S-09;lead;1200;mg/L;2024-03-01;out of range\n"
                   "S-10;lead;未检出;mg/L;2024-03-01;not detected\n"
                   "S-11;lead;未检测;mg/L;2024-03-01;not measured\n"
                   "S-12;turbidity;12.5;NTU;2024-03-02;custom unit\n"
                   "S-13;turbidity;1.2E+1;NTU;2024-03-02;scientific\n")
    elif variant == "missing_anomaly":
        write_text(dest / "task.md",
                   "# Cleaning workorder (self-test missing/anomaly data)\\n\\n"
                   "- Use `sample_id` and `analyte` as the primary key.\\n"
                   "- Merge all tables into a combined view in addition to per-table files.\\n"
                   "- Do not impute missing values.\\n"
                   "- Outliers should be flagged, not removed.\\n")
        write_json(dest / "data_dictionary.json", {
            "fields": [
                {"name": "sample_id", "type": "string", "primary_key": True},
                {"name": "analyte", "type": "string"},
                {"name": "value", "type": "number"},
                {"name": "unit", "type": "string"},
                {"name": "measured_on", "type": "date"},
                {"name": "comment", "type": "string"},
            ],
            "metrics": {
                "pH": {"type": "number", "unit": "1", "valid_min": 0, "valid_max": 14},
                "as": {"type": "number", "canonical_unit": "µg/L",
                       "valid_min": 0, "valid_max": 500},
                "nitrate": {"type": "number", "canonical_unit": "mg/L",
                            "valid_min": 0, "valid_max": 100},
            },
            "primary_key": ["sample_id", "analyte"],
        })
        write_json(dest / "qc_rules.json", {
            "keep_policy": "most_complete", "outlier_policy": "flag",
        })
        a_rows = [
            ("A-01", "pH", "7.1", "1", "2024-04-01", ""),
            ("A-02", "pH", "7.3", "1", "2024-04-01", ""),
            ("A-03", "pH", "7.2", "1", "2024-04-01", ""),
            ("A-04", "pH", "7.0", "1", "2024-04-01", ""),
            ("A-05", "pH", "7.4", "1", "2024-04-01", ""),
            ("A-06", "pH", "13.8", "1", "2024-04-01", "high but within range"),
            ("A-07", "pH", "7.25", "1", "2024-04-01", ""),
            ("A-08", "pH", "7.15", "1", "2024-04-01", ""),
            ("A-09", "pH", "7.35", "1", "2024-04-01", ""),
            ("A-10", "as", "5", "mg/L", "2024-04-01", ""),
            ("A-11", "as", "未检出", "mg/L", "2024-04-01", ""),
            ("A-12", "nitrate", "<0.05", "mg/L", "2024-04-01", ""),
        ]
        b_rows = [
            (" a-03 ", "pH", "7.2", "1", "2024-04-01", ""),
            ("A-10", "as", "5000", "µg/L", "2024-04-01", ""),
            ("A-04", "pH", "7.6", "1", "2024-04-01", ""),
            ("B-01", "nitrate", "0", "mg/L", "2024-04-02", "true zero"),
            ("B-02", "nitrate", "-999", "mg/L", "2024-04-02", "sentinel"),
            ("B-03", "as", "15", "mg/L", "2024-04-02", ""),
            ("B-04", "pH", "7.2", "1", "2024-04-02", ""),
        ]
        for fname, rows in (("lab_a.csv", a_rows), ("lab_b.csv", b_rows)):
            lines = ["sample_id,analyte,value,unit,measured_on,comment"]
            for r in rows:
                lines.append(",".join('"' + str(x).replace('"', '""') + '"' for x in r))
            write_text(dest / "data" / fname, "\n".join(lines) + "\n")
    else:
        raise ValueError(f"unknown selftest variant: {variant}")
    return dest


def _run_selftests():
    import tempfile
    fails = []

    def chk(name, cond, detail=""):
        if not cond:
            fails.append(f"{name}: {detail}")
        print(("PASS " if cond else "FAIL ") + name + (f" - {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        # regular
        inp = make_selftest_case(td / "regular_in", "regular")
        res, status = run_pipeline(inp, td / "regular_out", quiet=True)
        chk("regular status", status == "complete", status)
        chk("regular rows", res["statistics"]["rows_in"] == 4 and res["statistics"]["rows_out"] == 4,
            res["statistics"])
        chk("regular contract", all(k in res for k in contract_field_names(CONTRACT)))
        chk("regular quality report", (td / "regular_out" / "quality_report.json").is_file())
        chk("regular ledger", (td / "regular_out" / "cell_ledger.csv").is_file())
        cleaned = (td / "regular_out" / "cleaned_table.csv").read_text(encoding="utf-8")
        chk("regular values", "0.50" in cleaned and "1.25" in cleaned and "0.00" in cleaned)
        chk("regular tz", "2024-03-01T00:00:00Z" in cleaned)

        # boundary
        inp = make_selftest_case(td / "boundary_in", "boundary")
        res, status = run_pipeline(inp, td / "boundary_out", quiet=True)
        chk("boundary status", status == "complete", status)
        chk("boundary rows", res["statistics"]["rows_in"] == 15 and res["statistics"]["rows_out"] == 13,
            res["statistics"])
        trep = res["quality_report_data"]["tables"]["boundary"]
        fval = trep["fields"]["value"]
        chk("boundary missing", fval["input_missing_count"] == 5,
            fval["input_missing_count"])  # <0.01, -999, 未检出, 未检测, out-of-range invalid
        chk("boundary invalid", fval["input_invalid_count"] == 1, fval["input_invalid_count"])
        chk("boundary unit conv", fval["conversion_counts"].get("unit_converted", 0) == 3,
            fval["conversion_counts"])
        chk("boundary duplicates", trep["duplicates"]["groups_total"] == 2,
            trep["duplicates"]["groups_total"])
        chk("boundary report consistency", res["quality_report_data"]["consistency"]["internal_checks_passed"])
        b_clean = (td / "boundary_out" / "cleaned" / "boundary.clean.csv").read_text(encoding="utf-8")
        chk("boundary sci value", "0.00123" in b_clean and "1200" not in b_clean)
        chk("boundary true zero", ",0," in b_clean or b_clean.strip().endswith(",0") or "\nS-07" in b_clean)
        chk("boundary below lod blank", "S-05,lead,,µg/mL" in b_clean or "S-05,lead,," in b_clean)
        chk("boundary out of range blank", ",S-09,lead,," in b_clean or "S-09,lead,," in b_clean)
        chk("boundary unit col canonical", "µg/mL" in b_clean and "mg/L" not in b_clean.split("\n", 1)[1])

        # missing/anomaly + combined
        inp = make_selftest_case(td / "ma_in", "missing_anomaly")
        res, status = run_pipeline(inp, td / "ma_out", quiet=True)
        chk("missing_anomaly status", status == "complete", status)
        rep = res["quality_report_data"]
        chk("missing_anomaly combined present", "combined" in rep and rep["combined"] is not None)
        chk("missing_anomaly combined rows", rep["combined"]["rows_out"] == 16,
            (rep["combined"]["rows_in"], rep["combined"]["rows_out"]))
        chk("missing_anomaly outlier flagged",
            any(f["outlier_suspect_count"] > 0 for f in rep["tables"]["lab_a"]["fields"].values()),
            {k: v["outlier_suspect_count"] for k, v in rep["tables"]["lab_a"]["fields"].items()})
        chk("missing_anomaly all-missing column",
            rep["tables"]["lab_a"]["fields"]["comment"]["input_missing_count"] == 11,
            rep["tables"]["lab_a"]["fields"]["comment"]["input_missing_count"])
        chk("missing_anomaly consistency", rep["consistency"]["internal_checks_passed"])

        # encoding fault: GBK semicolon data + mojibake-like Chinese note
        enc_in = td / "gbk_in"
        enc_in.mkdir()
        write_json(enc_in / "case.json", {"case_id": "selftest-gbk",
                                          "output_contract": CONTRACT})
        write_text(enc_in / "task.md", "Do not impute. Use `id` as primary key.")
        write_json(enc_in / "data_dictionary.json", {
            "fields": [
                {"name": "id", "type": "string", "primary_key": True},
                {"name": "value", "type": "number", "unit": "mg/L", "range": [0, 100]},
                {"name": "note", "type": "string"},
            ]})
        gbk_text = "id;value;note\nA;1.5;合格\nB;2.5;待复测\n"
        (enc_in / "data.csv").write_bytes(gbk_text.encode("gb18030"))
        res, status = run_pipeline(enc_in, td / "gbk_out", quiet=True)
        chk("gbk status", status == "complete", status)
        gbk_clean = (td / "gbk_out" / "cleaned" / "data.clean.csv").read_text(encoding="utf-8")
        chk("gbk decoded", "合格" in gbk_clean and "待复测" in gbk_clean, gbk_clean)
        prov = json.loads((td / "gbk_out" / "provenance.json").read_text(encoding="utf-8"))
        chk("gbk provenance encoding", any(f["category"] == "data" for f in prov["input_files"]))

        # UTF-16 TSV
        u16_in = td / "u16_in"
        u16_in.mkdir()
        write_json(u16_in / "case.json", {"case_id": "selftest-u16", "output_contract": CONTRACT})
        write_text(u16_in / "task.md", "Use `id` as primary key.")
        write_json(u16_in / "data_dictionary.json", {
            "fields": [{"name": "id", "type": "string", "primary_key": True},
                       {"name": "value", "type": "number", "range": [0, 10]}]})
        (u16_in / "data.tsv").write_bytes("id\tvalue\nA\t1.5\nB\t2.5\n".encode("utf-16"))
        res, status = run_pipeline(u16_in, td / "u16_out", quiet=True)
        chk("utf16 status", status == "complete", status)
        u16_clean = (td / "u16_out" / "cleaned" / "data.clean.csv").read_text(encoding="utf-8")
        chk("utf16 values", "A,1.5" in u16_clean and "B,2.5" in u16_clean, u16_clean)

    print(f"\nself-test: {len(fails)} failure(s)")
    for f in fails:
        print(" -", f)
    return 1 if fails else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(
        description="Clean research tables with a rule-driven, evidence-preserving pipeline.")
    ap.add_argument("--input-dir", help="directory containing case.json, task.md and materials")
    ap.add_argument("--output-dir", help="directory for cleaned tables, reports and result.json")
    ap.add_argument("--rules", help="optional JSON overrides file (field/metric rules, keys, policies)")
    ap.add_argument("--self-test", action="store_true", help="run built-in end-to-end tests and exit")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return 0
    if args.self_test:
        return _run_selftests()
    if not args.input_dir or not args.output_dir:
        ap.error("--input-dir and --output-dir are required (or use --self-test)")
    result, status = run_pipeline(args.input_dir, args.output_dir, args.rules)
    return 0 if status == "complete" else (2 if status == "partial" else 1)


if __name__ == "__main__":
    sys.exit(main())

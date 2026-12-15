#!/usr/bin/env python3
"""cleaning_pipeline.py - rule-driven cleaning of scientific tables.

Implements the five required treatment classes:

  1. missing values (taxonomy preserved; never imputed)
  2. outliers (physical/QC limits -> invalid; distribution suspects -> flagged)
  3. duplicates (real/composite keys + case/whitespace/unit variants)
  4. format & units (encoding, delimiter, decimal, dates/timezones, units)
  5. a field-level quality report derived from a full cell ledger

Every input row and cell remains traceable through row_map / cell_ledger.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from cleaning_engine import (
    VERSION, SCHEMA_VERSION, MISSING_STATUSES, OBSERVED_STATUSES, OTHER_STATUSES,
    classify_missing_token, clean_header, configure_stdio, dec_str, display_text, norm_name,
    normalize_unit, parse_date_token, parse_numeric_token, parse_unit,
    convert_unit, _date_order_from_values, _looks_like_unit, _low_token,
    round_float, safe_decimal, repair_mojibake_text,
)
from cleaning_rules import find_rule, resolve_for_table

STATUS_ORDER = [
    "present", "true_zero", "above_limit", "below_lod", "not_measured",
    "missing_entry", "invalid", "unit_mismatch", "outlier_excluded",
    "not_applicable",
]
MISSING_STATUS_ORDER = [
    "missing_entry", "not_measured", "below_lod", "invalid", "unit_mismatch",
    "outlier_excluded",
]
CONVERSION_ACTIONS = [
    "unit_converted", "unit_normalized", "unit_rewritten_to_target",
    "format_normalized", "date_normalized", "timezone_converted_to_utc",
    "trim", "unicode_normalized", "metric_canonicalized", "canonical_category",
    "flag_ambiguous_text", "outlier_capped", "outlier_flagged",
    "outlier_excluded", "unit_assumed", "mojibake_repaired",
]
REASON_ACTIONS = {
    "missing_entry": "preserve_blank_no_imputation",
    "below_lod": "preserve_censored_blank_no_imputation",
    "not_measured": "preserve_blank_no_imputation",
    "invalid": "set_cell_missing_quarantine",
    "unit_mismatch": "set_cell_missing_quarantine",
    "outlier_excluded": "exclude_cell_from_cleaned_table",
    "above_limit": "keep_censored_value_with_status",
}
LEDGER_COLUMNS = [
    "table", "row_id", "source_row", "field", "original", "cleaned", "status",
    "reason", "actions", "outlier_suspect", "group", "source_unit",
    "target_unit", "numeric_original", "factor", "offset", "rule_id", "note",
    "row_outcome",
]


# ---------------------------------------------------------------------------
# header / type helpers
# ---------------------------------------------------------------------------

def split_header_unit(header: str):
    h = clean_header(header)
    m = re.match(r"^(.*?)\s*[\(\[]\s*([^()\[\]]+?)\s*[\)\]]\s*$", h)
    if m:
        cand = m.group(2).strip()
        if parse_unit(cand)["known"] or cand in ("%", "‰"):
            return m.group(1).strip(), cand
    return h, None


def _identifier_like(name: str) -> bool:
    n = norm_name(name)
    if not n:
        return False
    if n in {"id", "key", "code", "sample", "record", "sample_code", "record_key",
             "sample_id", "record_id", "subject_id", "patient_id", "participant_id",
             "study_id", "site_id", "station_id", "doi", "citation", "uid",
             "编号", "样品编号", "记录号", "受试者编号", "受试者标识", "研究编号",
             "站点编号", "采样点编号"}:
        return True
    if n.endswith("_id"):
        return True
    return False


def _identifier_rule_fields(rules_bundle) -> set:
    out = set()
    for r in rules_bundle.get("field_rules", {}).values():
        if r.get("primary_key") or (r.get("role") and "id" in str(r.get("role")).lower()):
            out.add(r["name"])
    for k in rules_bundle.get("global", {}).get("primary_key", []) or []:
        out.add(k)
    return out


def _detect_decimal_style_for_columns(rows, ncols):
    """Per-cell parsing handles most cases; this only feeds hints."""
    comma = thousands = point = 0
    for row in rows[:300]:
        for c in row:
            s = str(c).strip()
            if not s:
                continue
            if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
                thousands += 1
            elif re.fullmatch(r"[+-]?\d+,\d{1,2}", s):
                comma += 1
            elif re.fullmatch(r"[+-]?\d+\.\d+", s):
                point += 1
    if comma > thousands and comma > 0:
        return "comma"
    if thousands > comma and thousands > 0:
        return "point"
    if point:
        return "point"
    return "unknown"


def _infer_type(values, name, rule, decimal_style="unknown", force_number=False):
    if rule and rule.get("type"):
        return rule["type"]
    if not values:
        return "string"
    non_empty = [str(v) for v in values[:500] if str(v).strip() != ""]
    if not non_empty:
        return "string"
    if force_number:
        return "number"
    # missing tokens are compatible with any type; censored tokens (<LOD, ND)
    # still count as numeric-compatible evidence.
    measure_tokens = []
    censor_tokens = 0
    for v in non_empty:
        st, _ = classify_missing_token(v)
        if st in ("missing_entry", "not_measured"):
            continue
        if st == "below_lod":
            censor_tokens += 1
        measure_tokens.append(v)
    if not measure_tokens:
        return "string"
    n_num = censor_tokens
    for v in measure_tokens:
        if classify_missing_token(v)[0] == "below_lod":
            continue
        p = parse_numeric_token(v, decimal_style)
        if p["ok"] or p["status"] == "above_limit":
            n_num += 1
    n_date = 0
    date_like = 0
    for v in measure_tokens:
        d = parse_date_token(v, order="ambig")
        if d["ok"]:
            n_date += 1
            if any(ch in v for ch in "-/年."):
                date_like += 1
    name_l = norm_name(name)
    date_name = any(tok in name_l for tok in ("date", "time", "timestamp", "datetime", "日期", "时间", "时刻"))
    num_ratio = n_num / len(measure_tokens)
    date_ratio = n_date / len(measure_tokens)
    if date_name and date_ratio >= 0.5:
        if any((":" in v) or ("T" in v and re.search(r"\dT\d", v)) for v in measure_tokens):
            return "datetime"
        return "date"
    if date_ratio >= 0.8 and date_like > 0:
        if any(":" in v for v in measure_tokens):
            return "datetime"
        return "date"
    if num_ratio >= 0.6:
        return "number"
    return "string"


def _pick_table_map(mapping, tid, source_file):
    if not isinstance(mapping, dict):
        return {}
    if not mapping:
        return {}
    keys = {norm_name(k) for k in mapping.keys()}
    if norm_name(tid) in keys or norm_name(Path(source_file).stem) in keys or "*" in mapping:
        v = resolve_for_table(mapping, tid, source_file)
        return v if isinstance(v, dict) else {}
    return mapping


# ---------------------------------------------------------------------------
# preparation of columns and roles
# ---------------------------------------------------------------------------

def prepare_table(table, rules_bundle):
    field_rules = rules_bundle["field_rules"]
    metric_rules = rules_bundle["metric_rules"]
    global_cfg = rules_bundle["global"]
    tid = table["id"]
    src = table.get("source_file", "")
    column_map = _pick_table_map(global_cfg.get("column_map"), tid, src)
    decimal_style = table.get("meta", {}).get("decimal_style", "unknown")

    cols = []
    used_names = set()
    for i, raw_h in enumerate(table.get("columns", [])):
        h = clean_header(raw_h)
        h_repaired, _how = repair_mojibake_text(h)
        if h_repaired != h:
            h = h_repaired
        base, unit_hint = split_header_unit(h)
        mapped = None
        for key in (h, base, raw_h):
            if key in column_map:
                mapped = str(column_map[key])
                break
            nk = norm_name(key)
            for mk, mv in column_map.items():
                if norm_name(mk) == nk:
                    mapped = str(mv)
                    break
            if mapped:
                break
        rule = find_rule(field_rules, [mapped, base, h, raw_h])
        name = mapped or (rule["name"] if rule else base or h or f"column_{i + 1}")
        name = display_text(name) or f"column_{i + 1}"
        if name in used_names:
            j = 2
            while f"{name}__{j}" in used_names:
                j += 1
            name = f"{name}__{j}"
        used_names.add(name)
        cols.append({
            "raw": raw_h, "header": h, "base": base, "unit_hint": unit_hint,
            "mapped": mapped, "rule": rule, "name": name,
            "rule_id": (rule["sources"][-1] if rule and rule.get("sources") else "inferred"),
            "type": None, "target_unit": None, "role": "data",
            "date_order": "ambig", "is_measure": False, "apply_range": True,
            "target_origin": None,
        })

    # explicit roles
    roles = _pick_table_map(global_cfg.get("table_roles"), tid, src)
    if not isinstance(roles, dict):
        roles = {}
    metric_col = roles.get("metric_column") or global_cfg.get("metric_column")
    value_col = roles.get("value_column") or global_cfg.get("value_column")
    unit_col = roles.get("unit_column") or global_cfg.get("unit_column")
    value_cols = roles.get("value_columns") or global_cfg.get("value_columns") or []
    tz_col = roles.get("timezone_column") or global_cfg.get("timezone_column")

    def match_col(name_or_names):
        if not name_or_names:
            return None
        names = name_or_names if isinstance(name_or_names, (list, tuple)) else [name_or_names]
        for nn in names:
            nk = norm_name(nn)
            for c in cols:
                if nk in {norm_name(c["name"]), norm_name(c["base"]), norm_name(c["header"]),
                          norm_name(c["mapped"] or "")}:
                    return c
        return None

    mcol = match_col(metric_col)
    vcol = match_col(value_col)
    ucol = match_col(unit_col)
    tcol = match_col(tz_col)
    vcols = [match_col(x) for x in value_cols] if value_cols else []

    metric_keys = set(metric_rules.keys())
    # auto metric column: name hint or values matching metric rules
    if mcol is None:
        hints = ("metric", "metric_name", "analyte", "parameter", "indicator", "variable",
                 "measure", "measurement", "item", "property", "test", "指标", "参数",
                 "检测项", "项目", "测定项")
        for c in cols:
            nk = norm_name(c["name"])
            if any(tok in nk for tok in hints):
                mcol = c
                break
    if mcol is None and metric_rules:
        # inspect raw values by original column index
        for c_i, c in enumerate(cols):
            hit = 0
            total = 0
            for row in table.get("rows", [])[:200]:
                if c_i >= len(row):
                    continue
                v = clean_header(row[c_i])
                if not v:
                    continue
                total += 1
                if find_rule(metric_rules, [v]) is not None:
                    hit += 1
            if total and (hit / total >= 0.2 or (hit >= 2 and hit >= 0.1 * total)):
                mcol = c
                break

    # auto unit column
    if ucol is None:
        for c in cols:
            nk = norm_name(c["name"])
            if nk in {"unit", "units", "uom", "unit_name", "单位", "计量单位"}:
                ucol = c
                break

    # auto value column
    if vcol is None:
        value_hints = ("value", "result", "mean", "median", "measurement", "estimate",
                       "reading", "concentration", "level", "amount", "numerical_value",
                       "数值", "结果", "浓度", "含量")
        for c in cols:
            if c is mcol or c is ucol:
                continue
            nk = norm_name(c["name"])
            if any(tok == nk or tok in nk for tok in value_hints):
                vcol = c
                break

    is_long = bool(mcol is not None and (metric_rules or vcol is not None))
    # if mcol found but no value col, choose the most numeric-like remaining column
    if is_long and vcol is None:
        best = None
        for c_i, c in enumerate(cols):
            if c is mcol or c is ucol:
                continue
            ok = 0
            total = 0
            for row in table.get("rows", [])[:200]:
                if c_i >= len(row):
                    continue
                v = row[c_i]
                if not str(v).strip():
                    continue
                total += 1
                p = parse_numeric_token(v, decimal_style)
                if p["ok"] or p["status"] in ("above_limit", "missing_entry", "below_lod", "not_measured"):
                    ok += 1
            if total and ok / total >= 0.5:
                if best is None or ok / total > best[0]:
                    best = (ok / total, c)
        if best:
            vcol = best[1]
    if not is_long:
        vcol = None

    if tcol is None:
        for c in cols:
            nk = norm_name(c["name"])
            if nk in {"timezone", "tz", "time_zone", "时区"} or "timezone" in nk:
                tcol = c
                break

    # mark roles
    if mcol is not None:
        mcol["role"] = "metric"
    if ucol is not None:
        ucol["role"] = "unit"
    if tcol is not None and tcol is not mcol and tcol is not ucol:
        tcol["role"] = "timezone"
    if vcol is not None:
        vcol["role"] = "value"
        vcol["apply_range"] = True
    for vc in vcols:
        if vc is not None and vc is not mcol and vc is not ucol:
            vc["role"] = "value"
            vc["apply_range"] = True
    # additional numeric measure columns (sd, se, ci, ...) share the metric unit
    measure_names = re.compile(
        r"^(sd|std|stdev|se|sem|ci|ci_low|ci_high|ci95_low|ci95_high|lower|upper|"
        r"low|high|min|max|median|mean|value|result|measurement|estimate|reading|"
        r"concentration|level|amount|p10|p25|p75|p90|iqr|range|uncertainty)$")
    for c in cols:
        if c["role"] in ("metric", "unit", "timezone", "value"):
            continue
        if is_long and vcol is not None and measure_names.match(norm_name(c["name"])):
            c["role"] = "measure"
            c["is_measure"] = True

    # types
    for c_i, c in enumerate(cols):
        raw_values = [row[c_i] for row in table.get("rows", []) if c_i < len(row)]
        if c["role"] in ("metric", "unit", "timezone"):
            c["type"] = "string"
        elif c["rule"] and c["rule"].get("type"):
            c["type"] = c["rule"]["type"]
        elif c["role"] == "value":
            c["type"] = _infer_type(raw_values, c["name"], c["rule"], decimal_style,
                                    force_number=True)
        elif c["role"] == "measure":
            c["type"] = _infer_type(raw_values, c["name"], c["rule"], decimal_style,
                                    force_number=True)
        else:
            if _identifier_like(c["name"]) or _identifier_like(c["base"]):
                c["type"] = "string"
            else:
                c["type"] = _infer_type(raw_values, c["name"], c["rule"], decimal_style)
        if c["type"] in ("date", "datetime"):
            c["date_order"] = _date_order_from_values(raw_values)
            explicit_order = None
            if c.get("rule"):
                extra = c["rule"].get("extra", {}) or {}
                explicit_order = extra.get("date_format") or extra.get("dmy")
            if not explicit_order:
                explicit_order = rules_bundle["global"].get("date_format")
            if explicit_order:
                eo = str(explicit_order).lower()
                if ("dmy" in eo or "dd/mm" in eo or "dd-mm" in eo or "dd.mm" in eo
                        or "day/month" in eo or ("日" in eo and "月" in eo)):
                    c["date_order"] = "dmy"
                elif ("mdy" in eo or "mm/dd" in eo or "mm-dd" in eo or "mm.dd" in eo
                      or "month/day" in eo or ("月" in eo and "日" in eo)):
                    c["date_order"] = "mdy"

    return {
        "id": tid,
        "source_file": src,
        "columns": cols,
        "rows": table.get("rows", []),
        "meta": table.get("meta", {}),
        "parse_notes": table.get("parse_notes", []),
        "metric_col": mcol["name"] if mcol else None,
        "value_col": vcol["name"] if vcol else None,
        "unit_col": ucol["name"] if ucol else None,
        "timezone_col": tcol["name"] if tcol else None,
        "is_long": is_long,
        "value_cols": [c["name"] for c in cols if c["role"] == "value"],
        "measure_cols": [c["name"] for c in cols if c["role"] == "measure"],
        "decimal_style": decimal_style,
        "rows_in": len(table.get("rows", [])),
        "columns_in": len(table.get("columns", [])),
    }


def _resolve_rule_target(rule, unit_hint, unit_preference, default_unit):
    if rule:
        if rule.get("canonical_unit"):
            return normalize_unit(rule["canonical_unit"])
        src = rule.get("unit") or unit_hint
        if src:
            n = normalize_unit(src)
            return normalize_unit(unit_preference.get(n, n))
    if unit_hint:
        n = normalize_unit(unit_hint)
        return normalize_unit(unit_preference.get(n, n))
    if default_unit:
        return normalize_unit(default_unit)
    return None


def resolve_targets(tables, rules_bundle):
    """Decide one canonical target unit per field across all tables."""
    g = rules_bundle["global"]
    pref = g.get("unit_preference", {}) or {}
    default_unit = g.get("default_canonical_unit")
    field_unit_counts = defaultdict(Counter)
    field_source = {}
    for T in tables:
        for c in T["columns"]:
            rule = c["rule"]
            target = None
            origin = None
            if rule and rule.get("canonical_unit"):
                target = normalize_unit(rule["canonical_unit"])
                origin = "dictionary.canonical_unit"
            elif rule and rule.get("unit"):
                src = normalize_unit(rule["unit"])
                target = normalize_unit(pref.get(src, src))
                origin = "dictionary.unit"
            elif c.get("unit_hint"):
                src = normalize_unit(c["unit_hint"])
                target = normalize_unit(pref.get(src, src))
                origin = "header_unit"
            if target:
                field_unit_counts[norm_name(c["name"])][target] += 1
                field_source.setdefault(norm_name(c["name"]), origin)
    field_targets = {}
    for key, counter in field_unit_counts.items():
        target = counter.most_common(1)[0][0]
        field_targets[key] = target
    if default_unit:
        for T in tables:
            for c in T["columns"]:
                k = norm_name(c["name"])
                if k not in field_targets:
                    field_targets[k] = normalize_unit(default_unit)
    # explicit field -> canonical unit map from QC rules / workorder / override
    fcu = g.get("field_canonical_units", {}) or {}
    if isinstance(fcu, dict):
        for k, v in fcu.items():
            if v:
                field_targets[norm_name(k)] = normalize_unit(v)
    # metric targets
    metric_targets = {}
    for k, rule in rules_bundle.get("metric_rules", {}).items():
        target = _resolve_rule_target(rule, None, pref, None)
        if target:
            metric_targets[k] = target
    if isinstance(fcu, dict):
        for k, v in fcu.items():
            nk = norm_name(k)
            if nk in metric_targets or any(norm_name(r["name"]) == nk for r in
                                            rules_bundle.get("metric_rules", {}).values()):
                metric_targets[nk] = normalize_unit(v)
    # apply field targets to columns (wide) and fallbacks for long tables
    for T in tables:
        value_col = None
        for c in T["columns"]:
            k = norm_name(c["name"])
            if T["is_long"] and c["role"] in ("value", "measure"):
                t = None
                if c.get("rule") and c["rule"].get("canonical_unit"):
                    t = normalize_unit(c["rule"]["canonical_unit"])
                elif c.get("unit_hint"):
                    s = normalize_unit(c["unit_hint"])
                    t = normalize_unit(pref.get(s, s))
                elif k in field_targets:
                    t = field_targets[k]
                c["target_unit"] = t
                c["target_origin"] = "field/header fallback" if t else None
                if c["role"] == "value" and value_col is None:
                    value_col = c
            else:
                c["target_unit"] = field_targets.get(k)
                c["target_origin"] = field_source.get(k)
        # unit-column most frequent unit as fallback for the value column
        if T["is_long"] and T.get("unit_col"):
            unit_c = next((c for c in T["columns"] if c["name"] == T["unit_col"]), None)
            if unit_c is not None:
                ci = T["columns"].index(unit_c)
                cnt = Counter()
                for row in T["rows"][:1000]:
                    if ci < len(row):
                        raw = row[ci]
                        if not str(raw).strip():
                            continue
                        u = parse_unit(raw)
                        if u["known"]:
                            n = u["normalized"]
                            cnt[normalize_unit(pref.get(n, n))] += 1
                # only use a unit-column fallback when the whole table shares one unit;
                # a mixed-unit table (e.g. pH=1, lead=mg/L) must rely on per-metric rules.
                fallback = cnt.most_common(1)[0][0] if len(cnt) == 1 else None
                if fallback:
                    for c in T["columns"]:
                        if c["role"] in ("value", "measure") and c["target_unit"] is None:
                            c["target_unit"] = fallback
                            c["target_origin"] = "most_frequent_unit_column"
        # metric-specific targets applied later per row
    return {"field_targets": field_targets, "metric_targets": metric_targets,
            "unit_preference": pref, "default_canonical_unit": default_unit}


# ---------------------------------------------------------------------------
# cell processing
# ---------------------------------------------------------------------------

def _blank_cell(raw, status, reason="", actions=None, detail="", **kw):
    cell = {
        "raw": "" if raw is None else str(raw), "clean": "", "status": status,
        "reason": reason, "actions": list(actions or []), "outlier": False,
        "group": "", "source_unit": "", "target_unit": "",
        "numeric_original": "", "factor": "", "offset": "", "rule_id": "",
        "note": detail, "unit_assumed": False, "_outlier_policy": None,
    }
    cell.update(kw)
    return cell


def _norm_unit_token(token: str) -> tuple:
    p = parse_unit(token)
    return p["normalized"], p["known"]


def process_cell(raw, ctype, rule, col, ctx):
    """Turn one raw cell into a ledger-ready cell dict."""
    raw_s = "" if raw is None else str(raw)
    decimal_style = ctx["decimal_style"]
    missing_codes = ctx["missing_codes"]
    rule_id = (rule.get("sources", ["inferred"])[-1] if rule and rule.get("sources")
               else col.get("rule_id", "inferred"))
    unit_pref = ctx["unit_preference"]
    group = ctx.get("group", "")
    target_unit = ctx.get("target_unit")
    row_unit = ctx.get("row_unit")
    row_unit_known = ctx.get("row_unit_known", False)
    tz_token = ctx.get("tz_token")
    tz_hint = ctx.get("tz_hint")
    output_utc = ctx.get("output_utc", False)
    apply_range = ctx.get("apply_range", True)
    source_unit = None
    unit_assumed = False

    if ctype in ("number", "integer"):
        parsed = parse_numeric_token(raw_s, decimal_style, missing_codes)
        status = parsed["status"]
        base = {
            "group": group, "rule_id": rule_id, "outlier": False,
            "unit_assumed": False, "_outlier_policy": (rule or {}).get("outlier_policy"),
        }
        if status in ("missing_entry", "not_measured", "below_lod"):
            cell = _blank_cell(
                raw_s, status, reason=(parsed.get("detail") or ""),
                actions=["missing_to_blank" if status != "below_lod" else "below_lod_to_blank"],
                detail=parsed.get("detail", ""), **base)
            if parsed.get("numeric_text"):
                cell["numeric_original"] = parsed["numeric_text"]
            return cell
        if status == "invalid":
            reason = parsed.get("detail") or "not numeric"
            flags = parsed.get("flags", [])
            rcode = "not_numeric"
            if "ambiguous_range" in flags:
                rcode = "ambiguous_range"
            cell = _blank_cell(raw_s, "invalid", reason=rcode,
                               actions=["invalid_to_missing"], detail=reason, **base)
            if flags:
                cell["note"] = "; ".join([cell["note"]] + flags).strip("; ")
            return cell
        # present / above_limit
        value = parsed["value"]
        numeric_original = parsed["numeric_text"]
        flags = parsed.get("flags", [])
        token_unit = parsed.get("unit")
        if token_unit:
            source_unit = normalize_unit(token_unit)
            # an unknown unit token is acceptable only when it literally equals
            # the declared target unit (e.g. custom unit "NTU")
            if (not parse_unit(token_unit)["known"] and target_unit
                    and normalize_unit(token_unit) != normalize_unit(target_unit)):
                cell = _blank_cell(raw_s, "unit_mismatch", reason="unknown_unit",
                                   actions=["unit_mismatch_to_missing"],
                                   detail=f"unit token {token_unit!r} not recognised",
                                   **base)
                cell.update(source_unit=normalize_unit(token_unit), target_unit=target_unit or "",
                            numeric_original=numeric_original)
                return cell
        elif row_unit:
            source_unit = row_unit
        elif col.get("rule") and col["rule"].get("unit"):
            source_unit = normalize_unit(col["rule"]["unit"])
        elif col.get("unit_hint"):
            source_unit = normalize_unit(col["unit_hint"])
        if source_unit is None and target_unit:
            source_unit = target_unit
            unit_assumed = True
        if source_unit and (col.get("rule") is None) and not token_unit and not row_unit:
            # source_unit came only from a global default/target: assumption already flagged above
            pass
        actions = []
        if "scientific_notation" in flags:
            actions.append("format_normalized")
        if any(f in flags for f in ("thousands_comma", "thousands_dot", "thousands_space",
                                    "decimal_comma")):
            if "format_normalized" not in actions:
                actions.append("format_normalized")
        if any(f in flags for f in ("plus_minus_ignored", "text_suffix_ignored",
                                    "approx_prefix_ignored")):
            actions.append("flag_ambiguous_text")
        if unit_assumed:
            actions.append("unit_assumed")
        clean_value = value
        factor_s = ""
        offset_s = ""
        target_out = target_unit or source_unit
        if target_unit and source_unit:
            if normalize_unit(source_unit) != normalize_unit(target_unit):
                custom = ctx.get("custom_conversions", [])
                newv, fac, off, conv_status = convert_unit(
                    value, source_unit, target_unit, custom)
                if conv_status in ("ok", "identical"):
                    if conv_status == "ok":
                        clean_value = newv
                        factor_s = dec_str(fac) if fac is not None else ""
                        offset_s = dec_str(off) if off is not None and off != 0 else ""
                        actions.append("unit_converted")
                    else:
                        actions.append("unit_normalized")
                else:
                    cell = _blank_cell(raw_s, "unit_mismatch", reason=conv_status + "_unit",
                                       actions=["unit_mismatch_to_missing"],
                                       detail=f"cannot convert {source_unit} -> {target_unit} ({conv_status})",
                                       **base)
                    cell.update(source_unit=source_unit, target_unit=target_unit,
                                numeric_original=numeric_original)
                    return cell
            else:
                if normalize_unit(source_unit) != (token_unit and normalize_unit(token_unit) or str(source_unit)):
                    actions.append("unit_normalized")
        # range / allowed checks (in canonical units)
        reason = ""
        if apply_range and rule:
            vmin = rule.get("valid_min")
            vmax = rule.get("valid_max")
            if vmin is not None and clean_value < vmin:
                reason = "outside_valid_range"
            elif vmax is not None and clean_value > vmax:
                reason = "outside_valid_range"
            if not reason and rule.get("allowed"):
                ok = False
                for a in rule["allowed"]:
                    da = safe_decimal(a)
                    if da is not None and da == clean_value:
                        ok = True
                        break
                    if str(a).strip() == dec_str(clean_value):
                        ok = True
                        break
                if not ok:
                    reason = "allowed_value_violation"
        if reason:
            cell = _blank_cell(raw_s, "invalid", reason=reason,
                               actions=["invalid_to_missing"],
                               detail=f"value {dec_str(clean_value)} violates {reason}",
                               **base)
            cell.update(source_unit=source_unit or "", target_unit=target_out or "",
                        numeric_original=numeric_original)
            return cell
        status_out = "above_limit" if status == "above_limit" else (
            "true_zero" if value == 0 else "present")
        if status_out == "above_limit":
            actions.append("censor_above_kept")
        cell = {
            "raw": raw_s, "clean": dec_str(clean_value), "status": status_out,
            "reason": "", "actions": actions, "outlier": False, "group": group,
            "source_unit": source_unit or "", "target_unit": target_out or "",
            "numeric_original": numeric_original, "factor": factor_s,
            "offset": offset_s, "rule_id": rule_id,
            "note": "; ".join(flags), "unit_assumed": unit_assumed,
            "_outlier_policy": (rule or {}).get("outlier_policy"),
        }
        return cell

    if ctype in ("date", "datetime"):
        parsed = parse_date_token(raw_s, order=col.get("date_order", "ambig"),
                                  tz_hint=tz_hint, tz_token=tz_token,
                                  output_utc=output_utc)
        base = {"group": group, "rule_id": rule_id, "outlier": False,
                "unit_assumed": False, "_outlier_policy": (rule or {}).get("outlier_policy")}
        if parsed["status"] in ("missing_entry", "not_measured", "below_lod"):
            return _blank_cell(raw_s, parsed["status"], actions=["missing_to_blank"],
                               detail=parsed.get("detail", ""), **base)
        if not parsed["ok"]:
            return _blank_cell(raw_s, "invalid", reason="date_parse_failed",
                               actions=["invalid_to_missing"],
                               detail=parsed.get("detail", ""), **base)
        actions = []
        flags = parsed.get("flags", [])
        if parsed["cleaned"] != raw_s.strip():
            actions.append("date_normalized")
        if "timezone_converted_to_utc" in flags:
            actions.append("timezone_converted_to_utc")
        if any("ambiguous" in f for f in flags):
            actions.append("flag_ambiguous_text")
        cell = {
            "raw": raw_s, "clean": parsed["cleaned"], "status": "present",
            "reason": "", "actions": actions, "outlier": False, "group": group,
            "source_unit": "", "target_unit": "", "numeric_original": "",
            "factor": "", "offset": "", "rule_id": rule_id,
            "note": "; ".join(flags), "unit_assumed": False,
            "_outlier_policy": (rule or {}).get("outlier_policy"),
        }
        return cell

    # string / identifier / category
    base = {"group": group, "rule_id": rule_id, "outlier": False,
            "unit_assumed": False, "_outlier_policy": (rule or {}).get("outlier_policy")}
    if ctx.get("identifier_mode"):
        low = _low_token(raw_s)
        if low in ("", "na", "n/a", "n.a.", "nan", "null", "none", "--", "---", "-",
                   "—", "–", "−", "?", "未录入", "缺失"):
            miss, detail = "missing_entry", "missing token"
        else:
            matched = None
            for code in (missing_codes or []):
                if code is not None and str(code).strip().lower() == low:
                    matched = code
                    break
            if matched is not None:
                miss, detail = "missing_entry", f"declared missing code {matched!r}"
            else:
                miss, detail = None, ""
    else:
        miss, detail = classify_missing_token(raw_s, missing_codes)
    if miss == "above_limit":
        miss = None  # a string cell ">foo" stays as text
    if miss in ("missing_entry", "not_measured", "below_lod"):
        return _blank_cell(raw_s, miss,
                           actions=["below_lod_to_blank" if miss == "below_lod" else "missing_to_blank"],
                           detail=detail, **base)
    clean = display_text(raw_s)
    actions = []
    if clean != raw_s:
        actions.append("trim")
    if rule and rule.get("allowed"):
        allowed = [str(a) for a in rule["allowed"]]
        match = None
        for a in allowed:
            if a == clean or norm_name(a) == norm_name(clean):
                match = a
                break
        if match is None:
            return _blank_cell(raw_s, "invalid", reason="allowed_value_violation",
                               actions=["invalid_to_missing"],
                               detail=f"value {clean!r} not in allowed values", **base)
        if match != clean:
            clean = match
            actions.append("canonical_category")
    cell = {
        "raw": raw_s, "clean": clean, "status": "present", "reason": "",
        "actions": actions, "outlier": False, "group": group,
        "source_unit": "", "target_unit": "", "numeric_original": "",
        "factor": "", "offset": "", "rule_id": rule_id, "note": "",
        "unit_assumed": False,
        "_outlier_policy": (rule or {}).get("outlier_policy"),
    }
    return cell


# ---------------------------------------------------------------------------
# duplicate resolution
# ---------------------------------------------------------------------------

def _canonical_decimal_key(text: str) -> str:
    try:
        d = Decimal(str(text))
        s = format(d.normalize(), "f")
        return s
    except Exception:
        return str(text)


def _key_component(cell, ctype):
    if cell["status"] in MISSING_STATUSES or cell["status"] in OTHER_STATUSES:
        return None
    if cell["status"] not in OBSERVED_STATUSES:
        return None
    val = cell["clean"]
    if ctype in ("number", "integer"):
        return _canonical_decimal_key(val)
    if ctype in ("date", "datetime"):
        return val
    s = unicodedata.normalize("NFKC", str(val)).strip().casefold()
    s = re.sub(r"\s+", "", s)
    return s


def _resolve_identity_fields(T, rules_bundle):
    g = rules_bundle["global"]
    keys = list(g.get("primary_key", []) or [])
    by_table = g.get("primary_key_by_table") or {}
    if isinstance(by_table, dict) and by_table:
        specific = resolve_for_table(by_table, T["id"], T.get("source_file", ""))
        if isinstance(specific, str):
            keys = [specific]
        elif isinstance(specific, (list, tuple)):
            keys = list(specific)
    cols = T["columns"]

    def match_key(name):
        nk = norm_name(name)
        for c in cols:
            if nk in {norm_name(c["name"]), norm_name(c["base"]), norm_name(c["header"]),
                      norm_name(c["mapped"] or "")}:
                return c["name"]
            if c.get("rule") and nk in [norm_name(a) for a in c["rule"].get("aliases", [])]:
                return c["name"]
        return None

    resolved = []
    kind = "explicit"
    for k in keys:
        if isinstance(k, dict):
            continue
        m = match_key(k)
        if m and m not in resolved:
            resolved.append(m)
    if not resolved:
        kind = "heuristic"
        for c in cols:
            if _identifier_like(c["name"]) or _identifier_like(c["base"]):
                if c["name"] not in resolved:
                    resolved.append(c["name"])
    # in long format the metric is part of the identity only when another
    # identifier exists; otherwise fall back to all columns (no key at all)
    if T["is_long"] and T.get("metric_col") and resolved:
        if T["metric_col"] not in resolved:
            resolved.append(T["metric_col"])
    if not resolved:
        kind = "all_columns"
        resolved = [c["name"] for c in cols]
    return resolved, kind


def dedupe_rows(T, rows, rules_bundle, ledger_view=False):
    """Assign row_outcome in place.  Returns duplicate report."""
    g = rules_bundle["global"]
    identity, kind = _resolve_identity_fields(T, rules_bundle)
    policy = g.get("keep_policy", "most_complete")
    report = {
        "enabled": bool(g.get("dedupe", True)),
        "identity_fields": identity,
        "identity_kind": kind,
        "keep_policy": policy,
        "groups_total": 0, "rows_removed": 0,
        "exact_duplicate_groups": 0, "near_duplicate_groups": 0,
        "conflict_groups": 0, "groups": [],
        "rows_with_missing_key_skipped": 0,
        "notes": [],
    }
    for row in rows:
        row.setdefault("row_outcome", "kept")
    if not report["enabled"]:
        report["notes"].append("dedupe disabled by rule/workorder")
        return report, identity, kind
    cols_by_name = {c["name"]: c for c in T["columns"]}
    key_indices = []
    blocking = kind != "all_columns"
    for f in identity:
        key_indices.append((f, cols_by_name[f]["type"]))
    groups = OrderedDict()
    skipped_missing_key = 0
    for row in rows:
        comps = []
        missing = False
        for f, ctype in key_indices:
            cell = row["cells"][f]
            comp = _key_component(cell, ctype)
            if comp is None:
                missing = True
                comp = "__MISSING__"
            comps.append(comp)
        if missing and blocking:
            skipped_missing_key += 1
            row["_unique_key"] = ("__unique__", row["row_id"])
            groups.setdefault(row["_unique_key"], []).append(row)
            continue
        key = tuple(comps)
        row["_unique_key"] = key
        groups.setdefault(key, []).append(row)
    report["rows_with_missing_key_skipped"] = skipped_missing_key

    present_weight = 3
    info_weight = {
        "present": 3, "true_zero": 3, "above_limit": 2.5, "below_lod": 1.5,
        "not_measured": 1, "missing_entry": 0.5, "invalid": 0, "unit_mismatch": 0,
        "outlier_excluded": 0, "not_applicable": 0,
    }
    conflict_fields = [c["name"] for c in T["columns"] if c["name"] not in identity]

    def observed(cell):
        return cell["status"] in OBSERVED_STATUSES and cell["clean"] != ""

    def compare_rows(a, b):
        conflicts = []
        diffs = []
        raw_equal = True
        for c in T["columns"]:
            f = c["name"]
            ca, cb = a["cells"][f], b["cells"][f]
            if ca["raw"] != cb["raw"]:
                raw_equal = False
                diffs.append(f)
            if f in identity:
                continue
            oa, ob = observed(ca), observed(cb)
            if oa and ob:
                va, vb = ca["clean"], cb["clean"]
                if c["type"] in ("number", "integer"):
                    va = _canonical_decimal_key(va)
                    vb = _canonical_decimal_key(vb)
                if va != vb:
                    conflicts.append({"field": f, "kept_value": ca["clean"],
                                      "removed_value": cb["clean"]})
            elif oa != ob:
                # one row has a value, the other does not: not a value conflict
                pass
        return conflicts, diffs, raw_equal

    def score(row):
        present = sum(1 for c in row["cells"].values() if observed(c))
        info = sum(info_weight.get(c["status"], 0) for c in row["cells"].values())
        repairs = sum(1 for c in row["cells"].values()
                      if any(a != "none" for a in c["actions"]))
        return (present, info, -repairs, -row["index"])

    for key, members in groups.items():
        if len(members) <= 1:
            continue
        # candidates: compute pairwise conflict degree / representative
        best = None
        best_conflicts = None
        for cand in members:
            total_conf = 0
            conf_list = []
            best_against = None
            for other in members:
                if other is cand:
                    continue
                conf, diffs, raw_eq = compare_rows(cand, other)
                total_conf += len(conf)
                if conf:
                    conf_list.append((other, conf, diffs, raw_eq))
            if policy == "earliest":
                order = (cand["index"],)
            elif policy == "latest":
                order = (-cand["index"],)
            else:
                sc = score(cand)
                order = (-sc[0], -sc[1], -sc[2], cand["index"])
            # prefer candidates with fewer conflicts, then policy order
            rank = (total_conf,) + order
            if best is None or rank < best[0]:
                best = (rank, cand, total_conf, conf_list)
        _, kept, total_conf, conf_list = best
        # full comparison kept vs each removed
        removed = []
        kind_group = "exact_duplicate"
        any_conflict = False
        all_raw_equal = True
        all_conflicts = []
        differences = set()
        for other in members:
            if other is kept:
                continue
            conf, diffs, raw_eq = compare_rows(kept, other)
            if conf:
                any_conflict = True
                all_conflicts.extend(conf)
            if not raw_eq:
                all_raw_equal = False
                differences.update(diffs)
            other["row_outcome"] = "removed_conflict" if conf else "removed_duplicate"
            other["_kept_row_id"] = kept["row_id"]
            other["_removed_reason"] = ("key_conflict" if conf else
                                        ("exact_duplicate" if raw_eq else "near_duplicate"))
            removed.append(other["row_id"])
        if any_conflict:
            kind_group = "key_conflict"
        elif not all_raw_equal:
            kind_group = "near_duplicate"
        group = {
            "key": " | ".join(str(x) for x in (key if isinstance(key, tuple) else [key])),
            "rows": [m["row_id"] for m in members],
            "kept": kept["row_id"],
            "kept_source_row": kept["source_row"],
            "removed": removed,
            "kind": kind_group,
            "kept_reason": ("fewest value conflicts, then " + policy +
                            ", then fewer repairs, then earliest"),
            "differences": sorted(differences),
            "conflicts": all_conflicts[:20],
        }
        report["groups"].append(group)
        report["groups_total"] += 1
        report["rows_removed"] += len(removed)
        if kind_group == "exact_duplicate":
            report["exact_duplicate_groups"] += 1
        elif kind_group == "near_duplicate":
            report["near_duplicate_groups"] += 1
        else:
            report["conflict_groups"] += 1
    if skipped_missing_key:
        report["notes"].append(
            f"{skipped_missing_key} row(s) had a missing key component and were not merged")
    return report, identity, kind


# ---------------------------------------------------------------------------
# distribution diagnostics
# ---------------------------------------------------------------------------

def _quantile(sorted_vals, q: Decimal):
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = Decimal(n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _stat_str(d: Decimal):
    if d is None:
        return ""
    with localcontext() as ctx:
        ctx.prec = 10
        s = format(+d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def distribution_diagnostics(T, rows, rules_bundle):
    """Flag distribution outliers in kept rows; apply exclude/cap only if explicit."""
    g = rules_bundle["global"]
    default_policy = g.get("outlier_policy", "flag")
    checks = []
    flagged_cells = 0
    excluded_cells = 0
    capped_cells = 0
    cols_by_name = {c["name"]: c for c in T["columns"]}
    field_order = [c["name"] for c in T["columns"]]
    for fname in field_order:
        c = cols_by_name[fname]
        if c["type"] not in ("number", "integer"):
            continue
        if c["role"] in ("metric", "unit", "timezone") or _identifier_like(c["name"]):
            continue
        # group kept rows by metric (long tables) or a single group
        groups = defaultdict(list)
        for row in rows:
            if row.get("row_outcome") != "kept":
                continue
            cell = row["cells"][fname]
            if cell["status"] not in ("present", "true_zero"):
                continue
            try:
                val = Decimal(cell["clean"])
            except Exception:
                continue
            groups[cell.get("group", "")].append((val, row, cell))
        for grp, items in groups.items():
            vals = sorted(v for v, _, _ in items)
            n = len(vals)
            entry = {"field": fname, "group": grp, "n": n, "method": "tukey_1.5iqr+modified_z",
                     "suspect_count": 0, "note": ""}
            if n < 8:
                entry["note"] = "n<8; distribution diagnostics skipped (insufficient n)"
                checks.append(entry)
                continue
            q1 = _quantile(vals, Decimal("0.25"))
            q2 = _quantile(vals, Decimal("0.5"))
            q3 = _quantile(vals, Decimal("0.75"))
            iqr = q3 - q1
            lower = q1 - Decimal("1.5") * iqr
            upper = q3 + Decimal("1.5") * iqr
            deviations = sorted(abs(v - q2) for v in vals)
            mad = _quantile(deviations, Decimal("0.5"))
            suspects = []
            for val, row, cell in items:
                is_sus = val < lower or val > upper
                if mad > 0:
                    z = Decimal("0.6745") * (val - q2) / mad
                    if abs(z) > Decimal("3.5"):
                        is_sus = True
                if is_sus:
                    suspects.append((val, row, cell, lower, upper))
            entry.update({
                "median": _stat_str(q2), "q1": _stat_str(q1), "q3": _stat_str(q3),
                "iqr": _stat_str(iqr), "lower_fence": _stat_str(lower),
                "upper_fence": _stat_str(upper), "mad": _stat_str(mad),
                "suspect_count": len(suspects),
            })
            for val, row, cell, low, high in suspects:
                flagged_cells += 1
                cell["outlier"] = True
                policy = (cell.get("_outlier_policy") or default_policy or "flag")
                policy = str(policy).lower()
                if policy in ("exclude", "remove", "drop", "剔除", "删除"):
                    cell["status"] = "outlier_excluded"
                    cell["clean"] = ""
                    cell["reason"] = "distribution_outlier_excluded"
                    cell["actions"].append("outlier_excluded")
                    cell["outlier"] = True
                    excluded_cells += 1
                elif policy in ("cap", "clip", "winsorize", "盖帽"):
                    rule = (c.get("rule") or {})
                    if cell.get("_effective_rule"):
                        rule = cell["_effective_rule"]
                    cap_low = rule.get("cap_min") if rule else None
                    cap_high = rule.get("cap_max") if rule else None
                    if cap_low is None:
                        cap_low = low
                    if cap_high is None:
                        cap_high = high
                    capped = min(max(val, cap_low), cap_high)
                    cell["clean"] = dec_str(capped)
                    cell["actions"].append("outlier_capped")
                    if not cell.get("note"):
                        cell["note"] = f"capped from {dec_str(val)} to {dec_str(capped)}"
                    else:
                        cell["note"] += f"; capped from {dec_str(val)} to {dec_str(capped)}"
                    cell["outlier"] = True
                    capped_cells += 1
                else:
                    cell["actions"].append("outlier_flagged")
                    if not cell.get("note"):
                        cell["note"] = "distribution suspect retained and flagged"
                    else:
                        cell["note"] += "; distribution suspect retained and flagged"
            checks.append(entry)
    return {"checks": checks, "flagged_cells": flagged_cells,
            "excluded_cells": excluded_cells, "capped_cells": capped_cells}


def _process_cell_repair(raw, ctype, rule, col, ctx):
    raw_s = "" if raw is None else str(raw)
    repaired, how = repair_mojibake_text(raw_s)
    cell = process_cell(repaired if repaired != raw_s else raw_s, ctype, rule, col, ctx)
    if how:
        cell["actions"].append("mojibake_repaired")
        cell["note"] = ((cell.get("note") or "") +
                        f"; mojibake repaired ({how})").strip("; ")
    cell["raw"] = raw_s
    cell["_effective_rule"] = rule
    return cell


# ---------------------------------------------------------------------------
# cleaning a table
# ---------------------------------------------------------------------------

def clean_table(T, rules_bundle, targets):
    g = rules_bundle["global"]
    metric_rules = rules_bundle["metric_rules"]
    field_rules = rules_bundle["field_rules"]
    cols_by_name = {c["name"]: c for c in T["columns"]}
    metric_col = T.get("metric_col")
    unit_col = T.get("unit_col")
    tz_col = T.get("timezone_col")
    value_cols = set(T.get("value_cols") or [])
    measure_cols = set(T.get("measure_cols") or [])
    pref = targets.get("unit_preference", {})
    default_unit = g.get("default_canonical_unit")
    missing_codes_global = list(g.get("missing_codes", []))
    rows_out = []
    unknown_metric = 0
    unknown_metric_examples = []
    unit_assumed_count = 0
    tz_flag_count = 0
    row_cells_map = []
    # pre-resolve wide targets
    for i, raw_row in enumerate(T["rows"]):
        row_id = f"r{i + 1:04d}"
        source_row = i + 1
        cells = {}
        row_unit = None
        row_unit_known = False
        row_tz = None
        metric_clean = ""
        metric_rule = None
        # -- metric column first
        if metric_col:
            ci = T["columns"].index(cols_by_name[metric_col])
            raw = raw_row[ci] if ci < len(raw_row) else ""
            mcol = cols_by_name[metric_col]
            cell = _process_cell_repair(raw, "string", mcol.get("rule"), mcol,
                                {"decimal_style": T["decimal_style"],
                                 "missing_codes": missing_codes_global,
                                 "unit_preference": pref, "group": "",
                                 "target_unit": None, "row_unit": None,
                                 "row_unit_known": False, "tz_token": None,
                                 "tz_hint": None, "output_utc": False,
                                 "apply_range": True, "identifier_mode": True,
                                 "custom_conversions": g.get("unit_conversions", [])})
            metric_clean = display_text(cell["clean"])
            if metric_clean:
                metric_rule = find_rule(metric_rules, [metric_clean, raw])
                if metric_rule is None:
                    # some dictionaries describe metrics in the field table
                    metric_rule = find_rule(field_rules, [metric_clean, raw], fuzzy=False)
                if metric_rule and metric_rule["name"] != metric_clean:
                    cell["actions"].append("metric_canonicalized")
                    cell["clean"] = metric_rule["name"]
                    metric_clean = metric_rule["name"]
                if metric_rule is None:
                    unknown_metric += 1
                    if len(unknown_metric_examples) < 5:
                        unknown_metric_examples.append(
                            {"row_id": row_id, "metric": metric_clean})
            cell["group"] = metric_clean
            cells[metric_col] = cell
        # -- unit column second
        if unit_col:
            ci = T["columns"].index(cols_by_name[unit_col])
            raw = raw_row[ci] if ci < len(raw_row) else ""
            ucol = cols_by_name[unit_col]
            cell = _process_cell_repair(raw, "string", ucol.get("rule"), ucol,
                                {"decimal_style": T["decimal_style"],
                                 "missing_codes": missing_codes_global,
                                 "unit_preference": pref, "group": metric_clean,
                                 "target_unit": None, "row_unit": None,
                                 "row_unit_known": False, "tz_token": None,
                                 "tz_hint": None, "output_utc": False,
                                 "apply_range": True, "identifier_mode": True,
                                 "custom_conversions": g.get("unit_conversions", [])})
            if cell["status"] == "present" and cell["clean"]:
                norm, known = _norm_unit_token(cell["clean"])
                row_unit = norm
                row_unit_known = known
                if norm != cell["clean"]:
                    cell["actions"].append("unit_normalized")
                    cell["clean"] = norm
            cells[unit_col] = cell
        # -- timezone column
        if tz_col and tz_col not in cells:
            ci = T["columns"].index(cols_by_name[tz_col])
            raw = raw_row[ci] if ci < len(raw_row) else ""
            tcol = cols_by_name[tz_col]
            cell = _process_cell_repair(raw, "string", tcol.get("rule"), tcol,
                                {"decimal_style": T["decimal_style"],
                                 "missing_codes": missing_codes_global,
                                 "unit_preference": pref, "group": "",
                                 "target_unit": None, "row_unit": None,
                                 "row_unit_known": False, "tz_token": None,
                                 "tz_hint": None, "output_utc": False,
                                 "apply_range": True,
                                 "custom_conversions": g.get("unit_conversions", [])})
            if cell["status"] == "present" and cell["clean"]:
                row_tz = cell["clean"]
            cells[tz_col] = cell
        # -- remaining columns
        for ci, c in enumerate(T["columns"]):
            fname = c["name"]
            if fname in cells:
                continue
            raw = raw_row[ci] if ci < len(raw_row) else ""
            rule = c.get("rule")
            apply_range = True
            target_unit = c.get("target_unit")
            ctype = c["type"]
            group = ""
            if T["is_long"] and (fname in value_cols or fname in measure_cols):
                if metric_rule is not None:
                    rule = merge_effective_rule(rule, metric_rule)
                    ctype = rule.get("type") or ctype
                    mt = targets.get("metric_targets", {}).get(norm_name(metric_rule["name"]))
                    if not mt:
                        mt = _resolve_rule_target(metric_rule, None, pref, None)
                    if mt:
                        target_unit = mt
                    group = metric_rule["name"]
                else:
                    group = metric_clean
                if target_unit is None:
                    target_unit = c.get("target_unit")
                if fname in measure_cols and fname not in value_cols:
                    apply_range = False
            if T["is_long"] and fname == metric_col:
                group = metric_clean
            # date/datetime timezone hints
            tz_hint = None
            if rule and rule.get("timezone"):
                tz_hint = rule["timezone"]
            elif g.get("timezone"):
                tz_hint = g["timezone"]
            ctx = {
                "decimal_style": T["decimal_style"],
                "missing_codes": missing_codes_global + list((rule or {}).get("missing_codes", [])),
                "unit_preference": pref, "group": group,
                "target_unit": target_unit, "row_unit": row_unit,
                "row_unit_known": row_unit_known, "tz_token": row_tz,
                "tz_hint": tz_hint, "output_utc": bool(g.get("output_utc")),
                "apply_range": apply_range,
                "custom_conversions": g.get("unit_conversions", []),
            }
            cell = _process_cell_repair(raw, ctype, rule, c, ctx)
            if cell.get("unit_assumed"):
                unit_assumed_count += 1
            if cell.get("note") and "naive_datetime" in cell["note"]:
                tz_flag_count += 1
            cells[fname] = cell
        # keep the unit column consistent with the canonical unit actually used
        if unit_col and unit_col in cells:
            ucell = cells[unit_col]
            row_target = None
            for vc in list(value_cols) + list(measure_cols):
                if vc in cells and cells[vc].get("target_unit"):
                    row_target = cells[vc]["target_unit"]
                    break
            if row_target is None and metric_rule is not None:
                row_target = targets.get("metric_targets", {}).get(norm_name(metric_rule["name"]))
            if ucell["status"] == "present" and ucell["clean"] and row_target:
                if ucell["clean"] != row_target:
                    original = ucell["clean"]
                    ucell["clean"] = row_target
                    ucell["actions"].append("unit_rewritten_to_target")
                    ucell["note"] = ((ucell.get("note") or "") +
                                     f"; unit column rewritten from {original} to {row_target}").strip("; ")
        row = {"index": i, "row_id": row_id, "source_row": source_row,
               "cells": cells, "row_outcome": "kept"}
        row_cells_map.append(row)
        rows_out.append(row)
    # dedupe
    dup_report, identity, identity_kind = dedupe_rows(T, rows_out, rules_bundle)
    # distribution diagnostics on kept rows
    dist = distribution_diagnostics(T, rows_out, rules_bundle)
    # row map
    row_map = []
    for row in rows_out:
        outcome = row.get("row_outcome", "kept")
        kept_id = row.get("_kept_row_id", row["row_id"] if outcome == "kept" else "")
        key_display = row.get("_unique_key")
        if isinstance(key_display, tuple):
            key_display = " | ".join(str(x) for x in key_display)
        row_map.append({
            "table": T["id"], "row_id": row["row_id"], "source_row": row["source_row"],
            "row_outcome": outcome, "kept_row_id": kept_id,
            "reason": row.get("_removed_reason", ""),
            "record_key": key_display or "",
        })
    # ledger rows
    ledger = []
    for row in rows_out:
        for c in T["columns"]:
            fname = c["name"]
            cell = row["cells"][fname]
            ledger.append({
                "table": T["id"], "row_id": row["row_id"],
                "source_row": row["source_row"], "field": fname,
                "original": cell["raw"], "cleaned": cell["clean"],
                "status": cell["status"], "reason": cell["reason"],
                "actions": ";".join(cell["actions"]) if cell["actions"] else "none",
                "outlier_suspect": "1" if cell["outlier"] else "0",
                "group": cell.get("group", ""), "source_unit": cell.get("source_unit", ""),
                "target_unit": cell.get("target_unit", ""),
                "numeric_original": cell.get("numeric_original", ""),
                "factor": cell.get("factor", ""), "offset": cell.get("offset", ""),
                "rule_id": cell.get("rule_id", "inferred"), "note": cell.get("note", ""),
                "row_outcome": row["row_outcome"],
            })
    kept_rows = sorted([r for r in rows_out if r["row_outcome"] == "kept"],
                       key=lambda r: r["index"])
    # column info for report
    col_info = OrderedDict()
    for c in T["columns"]:
        col_info[c["name"]] = {
            "original_name": c["header"], "raw_name": c["raw"],
            "type": c["type"], "role": c["role"],
            "unit_source": "", "unit_target": c.get("target_unit") or "",
            "rule_id": c.get("rule_id", "inferred"),
            "rule_source": (c["rule"]["sources"][-1] if c.get("rule") and c["rule"].get("sources") else "inferred"),
        }
    result = {
        "table": T,
        "rows_all": rows_out,
        "rows_kept": kept_rows,
        "ledger": ledger,
        "row_map": row_map,
        "duplicates": dup_report,
        "identity_fields": identity,
        "identity_kind": identity_kind,
        "distribution": dist,
        "unknown_metric": unknown_metric,
        "unknown_metric_examples": unknown_metric_examples,
        "unit_assumed_count": unit_assumed_count,
        "naive_datetime_count": tz_flag_count,
        "col_info": col_info,
    }
    return result


def merge_effective_rule(base, over):
    """Merge a field-level rule with a per-metric rule (metric wins)."""
    if base is None:
        return over
    if over is None:
        return base
    out = dict(base)
    out["aliases"] = list(dict.fromkeys(list(base.get("aliases", [])) + list(over.get("aliases", []))))
    out["missing_codes"] = list(dict.fromkeys(
        list(base.get("missing_codes", [])) + list(over.get("missing_codes", []))))
    out["sources"] = list(base.get("sources", [])) + list(over.get("sources", []))
    for k in ("name", "type", "unit", "canonical_unit", "valid_min", "valid_max",
              "allowed", "description", "decimals", "timezone", "outlier_policy",
              "cap_min", "cap_max"):
        if over.get(k) is not None:
            out[k] = over[k]
    out["raw"] = dict(base.get("raw", {}))
    out["raw"].update(over.get("raw", {}))
    return out


# ---------------------------------------------------------------------------
# aggregation: ledger -> field-level report
# ---------------------------------------------------------------------------

def _status_counts(entries):
    counts = Counter(e["status"] for e in entries)
    return {s: counts.get(s, 0) for s in STATUS_ORDER if counts.get(s, 0) or s in (
        "present", "true_zero")}


def _action_list(entry):
    a = entry.get("actions", "none") or "none"
    if a == "none":
        return []
    return [x for x in a.split(";") if x]


def _affected(entry):
    if entry.get("outlier_suspect") == "1":
        return True
    if entry["status"] in MISSING_STATUSES or entry["status"] == "above_limit":
        return True
    return any(a != "none" for a in _action_list(entry))


def aggregate_table(table_id, col_info, ledger_entries, tables_meta, dup_report,
                    dist_report, extra=None):
    """Build the field-level report for one table from its ledger rows."""
    extra = extra or {}
    rows_in = len({e["row_id"] for e in ledger_entries})
    rows_out = len({e["row_id"] for e in ledger_entries if e["row_outcome"] == "kept"})
    fields = OrderedDict()
    all_issues = []
    for fname, cinfo in col_info.items():
        entries = [e for e in ledger_entries if e["field"] == fname]
        kept = [e for e in entries if e["row_outcome"] == "kept"]
        in_counts = Counter(e["status"] for e in entries)
        out_counts = Counter(e["status"] for e in kept)
        in_missing = sum(in_counts.get(s, 0) for s in MISSING_STATUSES)
        out_missing = sum(out_counts.get(s, 0) for s in MISSING_STATUSES)
        observed_out = sum(out_counts.get(s, 0) for s in OBSERVED_STATUSES)
        action_counts = Counter()
        for e in entries:
            for a in _action_list(e):
                action_counts[a] += 1
        reason_counts = Counter(e["reason"] for e in entries if e.get("reason"))
        outlier_count = sum(1 for e in kept if e.get("outlier_suspect") == "1")
        in_affected_rows = len({e["row_id"] for e in entries if _affected(e)})
        out_affected_rows = len({e["row_id"] for e in kept if _affected(e)})
        unit_conv = Counter()
        for e in entries:
            if "unit_converted" in _action_list(e):
                key = (e["source_unit"], e["target_unit"], e["factor"], e["offset"])
                unit_conv[key] += 1
        unit_conv_list = [
            {"from": k[0], "to": k[1], "factor": k[2] or "1",
             "offset": k[3] or "0", "count": v}
            for k, v in sorted(unit_conv.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        examples = []
        for e in kept:
            if len(examples) >= 3:
                break
            if _affected(e):
                examples.append({
                    "row_id": e["row_id"], "original": e["original"],
                    "cleaned": e["cleaned"], "status": e["status"],
                    "actions": e["actions"], "reason": e["reason"],
                })
        field_rec = {
            "name": fname,
            "original_name": cinfo.get("original_name", ""),
            "type": cinfo.get("type", ""),
            "role": cinfo.get("role", "data"),
            "unit_source": cinfo.get("unit_source", ""),
            "unit_canonical": cinfo.get("unit_target", ""),
            "rule_source": cinfo.get("rule_source", "inferred"),
            "rule_id": cinfo.get("rule_id", "inferred"),
            "input_cells": len(entries),
            "input_status_counts": _status_counts(entries),
            "input_missing_count": in_missing,
            "input_missing_rate": round_float(in_missing / len(entries)) if entries else 0.0,
            "input_missing_by_kind": {s: in_counts.get(s, 0) for s in MISSING_STATUS_ORDER},
            "input_invalid_count": in_counts.get("invalid", 0) + in_counts.get("unit_mismatch", 0),
            "input_observed_count": sum(in_counts.get(s, 0) for s in OBSERVED_STATUSES),
            "input_outlier_suspect_count": sum(1 for e in entries if e.get("outlier_suspect") == "1"),
            "output_cells": len(kept),
            "output_status_counts": _status_counts(kept),
            "output_missing_count": out_missing,
            "output_missing_rate": round_float(out_missing / len(kept)) if kept else 0.0,
            "output_missing_by_kind": {s: out_counts.get(s, 0) for s in MISSING_STATUS_ORDER},
            "output_invalid_count": out_counts.get("invalid", 0) + out_counts.get("unit_mismatch", 0),
            "output_observed_count": observed_out,
            "outlier_suspect_count": outlier_count,
            "outlier_suspect_rate": round_float(outlier_count / observed_out) if observed_out else 0.0,
            "conversion_counts": dict(sorted(action_counts.items())),
            "reason_counts": dict(sorted(reason_counts.items())),
            "unit_conversions": unit_conv_list,
            "affected_rows": out_affected_rows,
            "affected_rows_input": in_affected_rows,
            "examples": examples,
        }
        fields[fname] = field_rec
        # issue list (field-level problem list)
        for status in MISSING_STATUSES | {"above_limit"}:
            cnt = in_counts.get(status, 0)
            if cnt:
                affected = len({e["row_id"] for e in entries if e["status"] == status})
                all_issues.append({
                    "field": fname, "kind": status, "count": cnt,
                    "affected_rows": affected,
                    "action": REASON_ACTIONS.get(status, "review"),
                })
        for reason, cnt in sorted(reason_counts.items()):
            if reason in ("not_numeric", "outside_valid_range", "allowed_value_violation",
                          "date_parse_failed", "ambiguous_range", "unknown_unit_unit",
                          "mismatch_unit", "qualifier_mismatch_unit", "unknown_unit",
                          "distribution_outlier_excluded"):
                affected = len({e["row_id"] for e in entries if e["reason"] == reason})
                all_issues.append({
                    "field": fname, "kind": "invalid:" + reason, "count": cnt,
                    "affected_rows": affected, "action": "set_cell_missing"}
                )
        if outlier_count:
            actions_out = Counter()
            for e in kept:
                if e.get("outlier_suspect") == "1":
                    for a in _action_list(e):
                        if a.startswith("outlier_"):
                            actions_out[a] += 1
            act = actions_out.most_common(1)[0][0] if actions_out else "outlier_flagged"
            all_issues.append({
                "field": fname, "kind": "outlier_suspect", "count": outlier_count,
                "affected_rows": outlier_count, "action": act,
            })
        for act in CONVERSION_ACTIONS:
            cnt = action_counts.get(act, 0)
            if cnt and act not in ("outlier_flagged", "outlier_excluded", "outlier_capped"):
                all_issues.append({
                    "field": fname, "kind": "conversion:" + act, "count": cnt,
                    "affected_rows": len({e["row_id"] for e in entries
                                          if act in _action_list(e)}),
                    "action": act,
                })
    # sort issues: field order then kind order
    field_order = {f: i for i, f in enumerate(col_info.keys())}
    all_issues.sort(key=lambda x: (field_order.get(x["field"], 999), x["kind"]))
    report = {
        "table": table_id,
        "source_file": tables_meta.get("source_file", ""),
        "encoding": tables_meta.get("encoding", ""),
        "delimiter": tables_meta.get("delimiter", ""),
        "decimal_style": tables_meta.get("decimal_style", "unknown"),
        "rows_in": rows_in, "rows_out": rows_out,
        "rows_removed": rows_in - rows_out,
        "columns_in": tables_meta.get("columns_in", len(col_info)),
        "columns_out": len(col_info),
        "fields": fields,
        "issues": all_issues,
        "duplicates": dup_report,
        "distribution_checks": dist_report.get("checks", []),
        "row_flow": tables_meta.get("row_flow", []),
        "unit_conversion_notes": tables_meta.get("unit_conversion_notes", []),
        "notes": tables_meta.get("notes", []),
        "is_combined": bool(extra.get("is_combined", False)),
    }
    report.update({k: v for k, v in extra.items() if k not in report})
    return report


def consistency_check_table(report):
    """Internal consistency assertions for a table report."""
    failures = []
    rows_in, rows_out = report["rows_in"], report["rows_out"]
    cols_in, cols_out = report["columns_in"], report["columns_out"]
    sum_in = sum(f["input_cells"] for f in report["fields"].values())
    sum_out = sum(f["output_cells"] for f in report["fields"].values())
    if sum_in != rows_in * cols_in:
        failures.append(f"input cells {sum_in} != rows_in*columns_in {rows_in * cols_in}")
    if sum_out != rows_out * cols_out:
        failures.append(f"output cells {sum_out} != rows_out*columns_out {rows_out * cols_out}")
    dup = report.get("duplicates", {})
    if dup.get("rows_removed", 0) != rows_in - rows_out:
        failures.append(f"duplicate rows removed {dup.get('rows_removed')} != rows_in-rows_out {rows_in - rows_out}")
    if dup.get("groups_total", 0) != len(dup.get("groups", [])):
        failures.append("duplicate group count mismatch")
    out_outliers = sum(f["outlier_suspect_count"] for f in report["fields"].values())
    dist_outliers = sum(c.get("suspect_count", 0) for c in report["distribution_checks"])
    if not report.get("is_combined") and out_outliers != dist_outliers:
        failures.append(f"outlier count {out_outliers} != distribution suspects {dist_outliers}")
    for fname, f in report["fields"].items():
        if f["input_cells"] != rows_in:
            failures.append(f"field {fname} input cells {f['input_cells']} != rows_in {rows_in}")
        if f["output_cells"] != rows_out:
            failures.append(f"field {fname} output cells {f['output_cells']} != rows_out {rows_out}")
        if sum(f["input_missing_by_kind"].values()) != f["input_missing_count"]:
            failures.append(f"field {fname} input missing breakdown mismatch")
        if sum(f["output_missing_by_kind"].values()) != f["output_missing_count"]:
            failures.append(f"field {fname} output missing breakdown mismatch")
    return failures


# ---------------------------------------------------------------------------
# combined table
# ---------------------------------------------------------------------------

def build_combined(table_results, rules_bundle, targets):
    """Merge all cleaned tables into a supplementary cross-table view."""
    if len(table_results) < 2:
        return None
    g = rules_bundle["global"]
    field_order = []
    for tr in table_results:
        for f in tr["col_info"].keys():
            if f not in field_order:
                field_order.append(f)
    # decide whether to combine
    schema_sets = [set(tr["col_info"].keys()) for tr in table_results]
    same_schema = all(s == schema_sets[0] for s in schema_sets)
    key_sets = []
    for tr in table_results:
        if tr["identity_kind"] in ("explicit", "heuristic"):
            key_sets.append(set(tr["identity_fields"]))
        else:
            key_sets.append(set())
    shared_keys = set.intersection(*key_sets) if key_sets else set()
    merge_flag = bool(g.get("merge_tables"))
    if g.get("merge_tables_forbidden") and not merge_flag:
        return None
    if not (merge_flag or same_schema or shared_keys):
        return None
    # derive combined key fields
    key_fields = []
    for tr in table_results:
        for k in tr["identity_fields"]:
            if k in field_order and k not in key_fields and tr["identity_kind"] != "all_columns":
                key_fields.append(k)
    if not key_fields:
        key_fields = None
    source_col = "source_table"
    while source_col in field_order:
        source_col = "_" + source_col
    combined_cols = list(field_order) + [source_col]
    col_info = OrderedDict()
    # combine type info from first table that has the field
    for f in field_order:
        for tr in table_results:
            if f in tr["col_info"]:
                col_info[f] = dict(tr["col_info"][f])
                break
    col_info[source_col] = {
        "original_name": source_col, "raw_name": source_col, "type": "string",
        "role": "provenance", "unit_source": "", "unit_target": "",
        "rule_id": "combined:source_table", "rule_source": "internal",
    }
    rows = []
    for tr in table_results:
        T = tr["table"]
        for row in tr["rows_kept"]:
            rid = f"{T['id']}:{row['row_id']}"
            cells = {}
            for f in field_order:
                if f in row["cells"]:
                    cell = copy.deepcopy(row["cells"][f])
                    cell["actions"] = list(cell.get("actions", []))
                    cells[f] = cell
                else:
                    cells[f] = _blank_cell("", "not_applicable", detail="field absent in source table",
                                           actions=[], group="")
            scell = {
                "raw": T["id"], "clean": T["id"], "status": "present", "reason": "",
                "actions": [], "outlier": False, "group": "", "source_unit": "",
                "target_unit": "", "numeric_original": "", "factor": "", "offset": "",
                "rule_id": "combined:source_table", "note": "", "unit_assumed": False,
                "_outlier_policy": None,
            }
            cells[source_col] = scell
            rows.append({"index": len(rows), "row_id": rid,
                         "source_row": row["source_row"], "cells": cells,
                         "row_outcome": "kept"})
    # dedupe on combined rows with the same key fields
    combined_meta = {
        "id": "combined", "is_long": any(tr["table"]["is_long"] for tr in table_results),
        "columns": [{"name": f, "type": col_info[f]["type"], "header": f, "base": f,
                     "raw": f, "mapped": None, "rule": None, "rule_id": "combined",
                     "role": col_info[f]["role"], "target_unit": col_info[f].get("unit_target", ""),
                     "unit_hint": None, "date_order": "ambig", "is_measure": False,
                     "apply_range": False} for f in combined_cols],
        "rows": [], "metric_col": None, "unit_col": None, "timezone_col": None,
        "value_cols": [], "measure_cols": [],
    }
    # custom dedupe with selected key fields
    dup_report = {
        "enabled": True, "identity_fields": key_fields or combined_cols,
        "identity_kind": "explicit" if key_fields else "all_columns",
        "keep_policy": g.get("keep_policy", "most_complete"),
        "groups_total": 0, "rows_removed": 0, "exact_duplicate_groups": 0,
        "near_duplicate_groups": 0, "conflict_groups": 0, "groups": [],
        "rows_with_missing_key_skipped": 0, "notes": ["combined table is supplementary"],
    }
    if g.get("dedupe", True):
        dedupe_with_keys(combined_meta, rows, key_fields, g.get("keep_policy", "most_complete"),
                         dup_report, ignore_fields={source_col})
    else:
        dup_report["notes"].append("dedupe disabled by rule/workorder")
    row_map = []
    for row in rows:
        outcome = row.get("row_outcome", "kept")
        row_map.append({
            "table": "combined", "row_id": row["row_id"], "source_row": row["source_row"],
            "row_outcome": outcome,
            "kept_row_id": row.get("_kept_row_id", row["row_id"] if outcome == "kept" else ""),
            "reason": row.get("_removed_reason", ""),
            "record_key": " | ".join(str(x) for x in row.get("_unique_key", ())) if isinstance(row.get("_unique_key"), tuple) else "",
        })
    ledger = []
    for row in rows:
        for f in combined_cols:
            cell = row["cells"][f]
            ledger.append({
                "table": "combined", "row_id": row["row_id"], "source_row": row["source_row"],
                "field": f, "original": cell["raw"], "cleaned": cell["clean"],
                "status": cell["status"], "reason": cell["reason"],
                "actions": ";".join(cell["actions"]) if cell["actions"] else "none",
                "outlier_suspect": "1" if cell["outlier"] else "0",
                "group": cell.get("group", ""), "source_unit": cell.get("source_unit", ""),
                "target_unit": cell.get("target_unit", ""),
                "numeric_original": cell.get("numeric_original", ""),
                "factor": cell.get("factor", ""), "offset": cell.get("offset", ""),
                "rule_id": cell.get("rule_id", ""), "note": cell.get("note", ""),
                "row_outcome": row["row_outcome"],
            })
    kept_rows = sorted([r for r in rows if r["row_outcome"] == "kept"],
                       key=lambda r: r["index"])
    # row flow for combined
    pre = len(rows)
    post = len(kept_rows)
    row_flow = [
        {"step": "parsed", "rows": pre, "removed": 0,
         "note": "sum of rows kept in per-table clean files"},
        {"step": "deduplicate", "rows": post, "removed": pre - post,
         "note": f"key={dup_report['identity_fields']}; policy={dup_report['keep_policy']}"},
        {"step": "validate_cells", "rows": post, "removed": 0,
         "note": "cells were validated during per-table cleaning"},
        {"step": "written", "rows": post, "removed": 0},
    ]
    meta = {
        "source_file": "combined",
        "encoding": "utf-8",
        "delimiter": ",",
        "decimal_style": "point",
        "rows_in": pre,
        "rows_out": post,
        "columns_in": len(combined_cols),
        "columns_out": len(combined_cols),
        "row_flow": row_flow,
        "notes": ["combined (cross-table) view; per-table files remain primary"],
        "unit_conversion_notes": [],
    }
    report = aggregate_table("combined", col_info, ledger, meta, dup_report,
                             {"checks": []}, extra={"is_combined": True})
    return {
        "table": combined_meta, "rows_all": rows, "rows_kept": kept_rows,
        "ledger": ledger, "row_map": row_map, "duplicates": dup_report,
        "identity_fields": dup_report["identity_fields"],
        "identity_kind": dup_report["identity_kind"],
        "distribution": {"checks": [], "flagged_cells": 0, "excluded_cells": 0,
                         "capped_cells": 0},
        "unknown_metric": 0, "unknown_metric_examples": [],
        "unit_assumed_count": 0, "naive_datetime_count": 0,
        "col_info": col_info, "report": report,
        "source_col": source_col, "meta": meta,
    }


def dedupe_with_keys(T, rows, key_fields, policy, report, ignore_fields=None):
    """Simplified dedupe used for the combined view."""
    ignore_fields = set(ignore_fields or [])
    cols_by_name = {c["name"]: c for c in T["columns"]}
    if not key_fields:
        key_fields = [c["name"] for c in T["columns"] if c["name"] not in ignore_fields]
    blocking = True
    groups = OrderedDict()
    for row in rows:
        comps = []
        missing = False
        for f in key_fields:
            cell = row["cells"][f]
            ctype = cols_by_name[f]["type"]
            comp = _key_component(cell, ctype)
            if comp is None:
                missing = True
                comp = "__MISSING__"
            comps.append(comp)
        key = tuple(comps)
        row["_unique_key"] = key
        groups.setdefault(key, []).append(row)
    def observed(cell):
        return cell["status"] in OBSERVED_STATUSES and cell["clean"] != ""
    def score(row):
        present = sum(1 for c in row["cells"].values() if observed(c))
        info = sum({"present": 3, "true_zero": 3, "above_limit": 2.5, "below_lod": 1.5,
                    "not_measured": 1, "missing_entry": 0.5}.get(c["status"], 0)
                   for c in row["cells"].values())
        repairs = sum(1 for c in row["cells"].values()
                      if any(a != "none" for a in c.get("actions", [])))
        return (present, info, repairs)
    for key, members in groups.items():
        if len(members) <= 1:
            continue
        best = None
        for cand in members:
            # count value conflicts with others
            conflicts = 0
            for other in members:
                if other is cand:
                    continue
                for c in T["columns"]:
                    f = c["name"]
                    if f in key_fields or f in ignore_fields:
                        continue
                    a, b = cand["cells"][f], other["cells"][f]
                    if observed(a) and observed(b) and a["clean"] != b["clean"]:
                        conflicts += 1
            if policy == "earliest":
                rank = (conflicts, cand["index"])
            elif policy == "latest":
                rank = (conflicts, -cand["index"])
            else:
                sc = score(cand)
                rank = (conflicts, -sc[0], -sc[1], sc[2], cand["index"])
            if best is None or rank < best[0]:
                best = (rank, cand)
        kept = best[1]
        kind_group = "exact_duplicate"
        raw_all_equal = True
        differences = set()
        conflict_details = []
        for other in members:
            if other is kept:
                continue
            conflicts = False
            raw_eq = True
            for c in T["columns"]:
                f = c["name"]
                if f in ignore_fields:
                    continue
                a, b = kept["cells"][f], other["cells"][f]
                if a["raw"] != b["raw"]:
                    raw_eq = False
                    differences.add(f)
                if f in key_fields:
                    continue
                if observed(a) and observed(b) and a["clean"] != b["clean"]:
                    conflicts = True
                    conflict_details.append({
                        "field": f, "kept_value": a["clean"],
                        "removed_value": b["clean"]})
            other["row_outcome"] = "removed_conflict" if conflicts else "removed_duplicate"
            other["_kept_row_id"] = kept["row_id"]
            other["_removed_reason"] = ("key_conflict" if conflicts else
                                        ("exact_duplicate" if raw_eq else "near_duplicate"))
            if conflicts:
                kind_group = "key_conflict"
            elif not raw_eq and kind_group == "exact_duplicate":
                kind_group = "near_duplicate"
            if not raw_eq:
                raw_all_equal = False
        report["groups"].append({
            "key": " | ".join(str(x) for x in key),
            "rows": [m["row_id"] for m in members], "kept": kept["row_id"],
            "kept_source_row": kept["source_row"],
            "removed": [m["row_id"] for m in members if m is not kept],
            "kind": kind_group,
            "kept_reason": f"{policy}, fewer conflicts, fewer repairs, earliest",
            "differences": sorted(differences), "conflicts": conflict_details[:20],
        })
        report["groups_total"] += 1
        report["rows_removed"] += len(members) - 1
        if kind_group == "exact_duplicate":
            report["exact_duplicate_groups"] += 1
        elif kind_group == "near_duplicate":
            report["near_duplicate_groups"] += 1
        else:
            report["conflict_groups"] += 1


# ---------------------------------------------------------------------------
# full dataset cleaning
# ---------------------------------------------------------------------------

def clean_dataset(discovered, rules_bundle):
    tables = [prepare_table(t, rules_bundle) for t in discovered.get("data_tables", [])]
    targets = resolve_targets(tables, rules_bundle)
    results = []
    ledger_all = []
    row_map_all = []
    row_flows = {}
    uncertainty = []
    warnings = []
    # per-table metadata for reports
    for T in tables:
        res = clean_table(T, rules_bundle, targets)
        # row flow
        rows_in = len(T["rows"])
        rows_out = len(res["rows_kept"])
        dist = res["distribution"]
        row_flow = [
            {"step": "parsed", "rows": rows_in, "removed": 0,
             "note": "header/blank/footer rows excluded during parsing"},
            {"step": "deduplicate", "rows": rows_out, "removed": rows_in - rows_out,
             "note": f"identity={res['identity_fields']} ({res['identity_kind']}); keep={rules_bundle['global'].get('keep_policy')}"},
            {"step": "validate_cells", "rows": rows_out, "removed": 0,
             "note": "invalid / out-of-range cells set to missing; rows retained"},
            {"step": "distribution_check", "rows": rows_out, "removed": 0,
             "note": f"outlier suspects flagged={dist['flagged_cells']}, excluded={dist['excluded_cells']}, capped={dist['capped_cells']}; rows kept"},
            {"step": "written", "rows": rows_out, "removed": 0},
        ]
        meta = {
            "source_file": T["source_file"],
            "encoding": T["meta"].get("encoding", ""),
            "delimiter": T["meta"].get("delimiter", ""),
            "decimal_style": T["decimal_style"],
            "rows_in": rows_in, "rows_out": rows_out,
            "columns_in": T["columns_in"], "columns_out": len(T["columns"]),
            "row_flow": row_flow,
            "notes": T.get("parse_notes", []) + T["meta"].get("parse_notes", []),
            "unit_conversion_notes": [],
        }
        table_report = aggregate_table(T["id"], res["col_info"], res["ledger"], meta,
                                       res["duplicates"], res["distribution"])
        res["report"] = table_report
        res["row_flow"] = row_flow
        res["row_map"] = res["row_map"]
        results.append(res)
        ledger_all.extend(res["ledger"])
        row_map_all.extend(res["row_map"])
        row_flows[T["id"]] = row_flow
        # uncertainties
        if res["unknown_metric"]:
            uncertainty.append(
                f"{T['id']}: {res['unknown_metric']} row(s) have a metric value not found in the dictionary; no metric-specific unit/QC rule was applied to those rows (examples: {res['unknown_metric_examples']}).")
        if res["unit_assumed_count"]:
            uncertainty.append(
                f"{T['id']}: {res['unit_assumed_count']} numeric cell(s) had no explicit unit; the canonical/assumed unit was applied and marked in cell_ledger (unit_assumed).")
        if res["naive_datetime_count"]:
            uncertainty.append(
                f"{T['id']}: {res['naive_datetime_count']} timestamp(s) had no timezone and were kept naive (no timezone was invented).")
        # columns without dictionary rules
        unruled = [c["name"] for c in T["columns"] if c.get("rule") is None]
        if unruled:
            uncertainty.append(
                f"{T['id']}: column(s) {unruled} have no dictionary/QC rule entry; types were inferred and no physical/QC range check was applied.")
        # encoding notes
        for rep in (T["meta"].get("encoding_repairs") or []):
            uncertainty.append(f"{T['id']}: file encoding repaired ({rep.get('how')}); raw bytes are preserved in raw_snapshot/.")
        for w in discovered.get("warnings", []):
            if w not in warnings:
                warnings.append(w)
    # combined
    combined = build_combined(results, rules_bundle, targets)
    combined_report = None
    if combined:
        combined_report = combined["report"]
        ledger_all.extend(combined["ledger"])
        row_map_all.extend(combined["row_map"])
        row_flows["combined"] = combined["report"]["row_flow"]
        uncertainty.append(
            "combined: a supplementary cross-table clean table was produced; the per-table clean files remain the primary deliverables.")
    else:
        combined_report = None
    # global uncertainty
    if not discovered.get("metadata_docs"):
        uncertainty.append(
            "No data dictionary or QC rule file was found; field types, units and ranges were inferred from values and headers.")
    if rules_bundle["global"].get("imputation_requested"):
        uncertainty.append(
            "The workorder mentioned imputation, but the skill policy (and the task instruction not to impute missing/invalid source values) keeps all missing/invalid cells unfilled; no imputation was performed.")
    # outlier suspects kept
    out_sus = sum(f["outlier_suspect_count"] for r in results for f in r["report"]["fields"].values())
    if out_sus:
        uncertainty.append(
            f"{out_sus} distribution-suspect cell(s) were flagged; by default they are retained (kept with status present and outlier_suspect=1 in cell_ledger).")
    # ambiguous date orders
    amb = sum(1 for row in ledger_all if "ambiguous" in (row.get("note") or ""))
    if amb:
        uncertainty.append(
            f"{amb} date cell(s) had an ambiguous slash/dot day-month order; MDY was assumed unless column evidence indicated otherwise and the cell is flagged in cell_ledger.note.")
    # date naive
    # duplicate conflicts
    for r in results:
        if r["duplicates"].get("conflict_groups"):
            uncertainty.append(
                f"{r['report']['table']}: {r['duplicates']['conflict_groups']} duplicate-key group(s) had conflicting values; one representative was kept and the conflicting alternatives are listed in quality_report.json (duplicates.groups).")
    # empty rows
    for r in results:
        empty_rows = sum(1 for row in r["rows_kept"]
                         if all(row["cells"][c["name"]]["status"] in MISSING_STATUSES
                                for c in r["table"]["columns"]))
        if empty_rows:
            uncertainty.append(f"{r['report']['table']}: {empty_rows} row(s) have all cells missing/invalid and were kept (not dropped).")
    # totals
    totals = {
        "tables": len(results),
        "rows_in": sum(r["report"]["rows_in"] for r in results),
        "rows_out": sum(r["report"]["rows_out"] for r in results),
        "rows_removed": sum(r["report"]["rows_removed"] for r in results),
        "fields": sum(len(r["report"]["fields"]) for r in results),
        "cells_in": sum(f["input_cells"] for r in results for f in r["report"]["fields"].values()),
        "input_missing_or_censored": sum(f["input_missing_count"] for r in results for f in r["report"]["fields"].values()),
        "input_invalid": sum(f["input_invalid_count"] for r in results for f in r["report"]["fields"].values()),
        "output_missing_or_censored": sum(f["output_missing_count"] for r in results for f in r["report"]["fields"].values()),
        "output_invalid": sum(f["output_invalid_count"] for r in results for f in r["report"]["fields"].values()),
        "unit_converted_cells": sum(f["conversion_counts"].get("unit_converted", 0)
                                    for r in results for f in r["report"]["fields"].values()),
        "outlier_suspect_cells": out_sus,
        "duplicate_groups": sum(r["report"]["duplicates"].get("groups_total", 0) for r in results),
        "duplicate_rows_removed": sum(r["report"]["duplicates"].get("rows_removed", 0) for r in results),
    }
    if combined_report:
        totals["combined_rows_in"] = combined_report["rows_in"]
        totals["combined_rows_out"] = combined_report["rows_out"]
        totals["combined_rows_removed"] = combined_report["rows_removed"]
    # consistency
    consistency = {"tables": {}}
    all_ok = True
    for r in results:
        fails = consistency_check_table(r["report"])
        consistency["tables"][r["report"]["table"]] = {
            "ok": not fails, "failures": fails,
        }
        all_ok = all_ok and not fails
    if combined_report:
        fails = consistency_check_table(combined_report)
        consistency["combined"] = {"ok": not fails, "failures": fails}
        all_ok = all_ok and not fails
    # ledger row count vs report
    ledger_cells = sum(f["input_cells"] for r in results for f in r["report"]["fields"].values())
    consistency["ledger_rows"] = len(ledger_all)
    consistency["table_ledger_cells"] = ledger_cells
    consistency["ledger_rows_match"] = len(ledger_all) == ledger_cells + (
        sum(f["input_cells"] for f in combined_report["fields"].values()) if combined_report else 0)
    consistency["internal_checks_passed"] = bool(all_ok and consistency["ledger_rows_match"])
    # public rules
    public_rules = rules_bundle_to_public(rules_bundle, targets)
    report = {
        "schema": "d1-cleaning-quality-report/1.0",
        "engine_version": VERSION,
        "case_id": discovered["case"].get("case_id", "unknown"),
        "policy": {
            "imputation": "none (no mean/median/model filling of missing or invalid source values)",
            "missing_values": "taxonomy preserved: missing_entry / not_measured / below_lod are blank; true zero stays 0; above_limit keeps the censoring bound with status above_limit",
            "outliers": "values outside valid_min/valid_max or allowed values become invalid and are set to missing (quarantined in cell_ledger); distribution suspects are kept and flagged by default; cap/exclude only when an explicit rule says so",
            "duplicates": "identity from dictionary/QC/workorder primary key (composite keys supported); case/whitespace/unit-notation variants are normalised for comparison; representative = fewest value conflicts, most complete, fewer repairs, earliest (or the explicit keep policy)",
            "units": "canonical target per field/metric; exact Decimal arithmetic; source unit, target unit, factor and offset recorded per converted cell; no silent rounding",
            "dates": "ISO-8601; timezone-aware values converted to UTC; naive timestamps kept naive unless a timezone is declared",
            "reporting": "every count is aggregated from cell_ledger.csv; audit_outputs.py recomputes counts and re-runs the pipeline",
            "no_population_statistics": "published aggregate values are treated as given; no population statistics are inferred",
        },
        "tables": {r["report"]["table"]: r["report"] for r in results},
        "combined": combined_report,
        "totals": totals,
        "uncertainty": uncertainty,
        "limitations": [
            "No imputation, interpolation, or population-level inference is performed.",
            "Statistical outlier diagnostics need n>=8 observed values per field/group (Tukey 1.5*IQR fences + modified z), and are flags unless a rule explicitly asks to exclude/cap.",
            "Slash/dot dates with no day>12 evidence are parsed as MDY and flagged; a column-level DMY pattern switches the whole column to DMY.",
            "Dimensional unit conversion covers mass/volume/amount/concentration/temperature/pressure/energy/radioactivity/count/ratio units; mass<->molar conversions require a molar mass and are not guessed.",
            "Legacy .xls, PDFs, Office documents and images are not parsed as data; they are preserved in raw_snapshot and listed in provenance.",
            "Naive timestamps without a timezone are not converted; the original local time is retained.",
            "A full cell ledger is written; memory/time scale with cells rather than file size.",
        ],
        "workorder_hints": rules_bundle.get("workorder_hints", {}),
        "rules_summary": {
            "field_rules": len(rules_bundle.get("field_rules", {})),
            "metric_rules": len(rules_bundle.get("metric_rules", {})),
            "field_targets": targets.get("field_targets", {}),
            "metric_targets": targets.get("metric_targets", {}),
            "primary_key": rules_bundle["global"].get("primary_key", []),
            "dedupe": rules_bundle["global"].get("dedupe", True),
            "merge_tables": rules_bundle["global"].get("merge_tables", False),
            "keep_policy": rules_bundle["global"].get("keep_policy", "most_complete"),
            "outlier_policy": rules_bundle["global"].get("outlier_policy", "flag"),
            "no_imputation": True,
            "workorder_imputation_requested": bool(rules_bundle["global"].get("imputation_requested")),
        },
        "consistency": consistency,
        "warnings": warnings,
    }
    return {
        "tables": results,
        "combined": combined,
        "ledger": ledger_all,
        "row_map": row_map_all,
        "row_flows": row_flows,
        "report": report,
        "public_rules": public_rules,
        "targets": targets,
    }


# ---------------------------------------------------------------------------
# public rules / markdown reports
# ---------------------------------------------------------------------------

def _decimal_to_str(d):
    if isinstance(d, Decimal):
        return dec_str(d)
    return d


def rule_to_public(rule):
    out = {}
    for k, v in rule.items():
        if k in ("raw", "extra"):
            continue
        if isinstance(v, Decimal):
            out[k] = dec_str(v)
        elif isinstance(v, list):
            out[k] = [dec_str(x) if isinstance(x, Decimal) else x for x in v]
        else:
            out[k] = v
    out["extra"] = {k: (dec_str(v) if isinstance(v, Decimal) else v)
                    for k, v in rule.get("extra", {}).items()}
    return out


def rules_bundle_to_public(rules_bundle, targets):
    g = dict(rules_bundle["global"])
    g.pop("primary_key_field_flags", None)
    g.pop("primary_key_workorder", None)
    g.pop("primary_key_explicit", None)
    # primary_key_by_table is kept (it is the effective per-table override)
    return {
        "schema_version": SCHEMA_VERSION,
        "engine_version": VERSION,
        "global": json.loads(json.dumps(g, ensure_ascii=False, default=str)),
        "field_rules": OrderedDict((r["key"], rule_to_public(r))
                                   for r in rules_bundle.get("field_rules", {}).values()),
        "metric_rules": OrderedDict((r["key"], rule_to_public(r))
                                    for r in rules_bundle.get("metric_rules", {}).values()),
        "targets": {
            "field_targets": targets.get("field_targets", {}),
            "metric_targets": targets.get("metric_targets", {}),
        },
        "metadata_sources": rules_bundle.get("metadata_sources", []),
        "setting_sources": rules_bundle.get("setting_sources", []),
        "workorder_hints": rules_bundle.get("workorder_hints", {}),
        "warnings": rules_bundle.get("warnings", []),
    }


def build_quality_report_md(report):
    """Human-readable quality report generated from the JSON report."""
    L = []
    L.append(f"# 数据质量报告 · {report.get('case_id', 'unknown')}")
    L.append("")
    L.append("> 本文件由 `quality_report.json` 机械生成；所有数字均来自 `cell_ledger.csv`，"
             "可用 `audit_outputs.py` 独立复算。")
    L.append("")
    L.append("## 1. 总览")
    L.append("")
    t = report.get("totals", {})
    L.append(f"- 数据表：{t.get('tables', 0)} 张；行：{t.get('rows_in', 0)} → {t.get('rows_out', 0)}"
             f"（去重删除 {t.get('rows_removed', 0)} 行）")
    L.append(f"- 字段：{t.get('fields', 0)} 个；单元格：{t.get('cells_in', 0)} 个")
    L.append(f"- 缺失/删失/无效（输入）：{t.get('input_missing_or_censored', 0)} 个；"
             f"其中无效（超范围/无法解析/单位冲突）：{t.get('input_invalid', 0)} 个")
    L.append(f"- 清洗后缺失/删失：{t.get('output_missing_or_censored', 0)} 个；"
             f"单位换算：{t.get('unit_converted_cells', 0)} 个；"
             f"分布疑似异常（保留标记）：{t.get('outlier_suspect_cells', 0)} 个")
    L.append(f"- 重复组：{t.get('duplicate_groups', 0)} 组，删除 {t.get('duplicate_rows_removed', 0)} 行")
    if "combined_rows_in" in t:
        L.append(f"- 跨表合并视图：{t.get('combined_rows_in', 0)} → {t.get('combined_rows_out', 0)} 行"
                 f"（补充视图，原分表结果仍是主交付）")
    L.append("")
    L.append("**处理原则**：不填补缺失/无效值；物理/QC 上下限外的值置为缺失并隔离；"
             "分布疑似异常默认保留并标记；重复记录按真实主键/复合主键保留最完整一条；"
             "单位换算用 Decimal 精确计算并记录因子；日期统一 ISO-8601，带时区转 UTC。")
    L.append("")
    tables = list(report.get("tables", {}).items())
    if report.get("combined"):
        tables.append(("combined", report["combined"]))
    for t_idx, (tid, tab) in enumerate(tables, start=1):
        L.append(f"## 2.{t_idx} 表 `{tid}`")
        L.append("")
        src = tab.get("source_file", "")
        L.append(f"- 来源：`{src}`；编码 `{tab.get('encoding', '')}`；分隔符 `{tab.get('delimiter', '')}`；"
                 f"小数风格 `{tab.get('decimal_style', '')}`")
        L.append(f"- 行：{tab['rows_in']} → {tab['rows_out']}；列：{tab['columns_in']} → {tab['columns_out']}")
        if tab.get("is_combined"):
            L.append("- 说明：跨表合并补充视图；逐表结果为主交付。")
        L.append("")
        L.append("### 字段级问题清单")
        L.append("")
        L.append("| 字段 | 类型 | 源单位→规范单位 | 录入缺失 | 低于检出限 | 未检测 | 无效/超范围 | 单位冲突 | 清洗后缺失 | 异常疑似 | 单位换算 | 影响行数 | 主要动作 |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for fname, f in tab["fields"].items():
            st_in = f["input_status_counts"]
            st_out = f["output_status_counts"]
            acts = ", ".join(f"{k}={v}" for k, v in sorted(f["conversion_counts"].items(),
                                                            key=lambda kv: -kv[1])[:4]) or "—"
            unit = f"{f.get('unit_source') or '—'} → {f.get('unit_canonical') or '—'}"
            L.append(f"| `{fname}` | {f.get('type', '')} | {unit} | {st_in.get('missing_entry', 0)} | "
                     f"{st_in.get('below_lod', 0)} | {st_in.get('not_measured', 0)} | "
                     f"{f.get('input_invalid_count', 0)} | {st_in.get('unit_mismatch', 0)} | "
                     f"{st_out.get('missing_entry', 0) + st_out.get('below_lod', 0) + st_out.get('not_measured', 0) + st_out.get('invalid', 0) + st_out.get('unit_mismatch', 0) + st_out.get('outlier_excluded', 0)} | "
                     f"{f.get('outlier_suspect_count', 0)} | {f['conversion_counts'].get('unit_converted', 0)} | "
                     f"{f.get('affected_rows', 0)} | {acts} |")
        L.append("")
        issues = tab.get("issues", [])
        if issues:
            L.append("**问题明细（字段级）**")
            L.append("")
            L.append("| 字段 | 问题类型 | 条数 | 影响行数 | 处理动作 |")
            L.append("|---|---|---:|---:|---|")
            for it in issues[:80]:
                L.append(f"| `{it['field']}` | {it['kind']} | {it['count']} | {it['affected_rows']} | {it['action']} |")
            if len(issues) > 80:
                L.append(f"| … | 共 {len(issues)} 项，其余见 `quality_report.json` | | | |")
            L.append("")
        dups = tab.get("duplicates", {})
        L.append("### 重复记录")
        L.append("")
        L.append(f"- 启用：{dups.get('enabled')}；主键字段：{dups.get('identity_fields')}（{dups.get('identity_kind')}）；"
                 f"保留策略：{dups.get('keep_policy')}")
        L.append(f"- 组数：{dups.get('groups_total', 0)}；删除行：{dups.get('rows_removed', 0)}"
                 f"（完全重复 {dups.get('exact_duplicate_groups', 0)} 组，近似重复 {dups.get('near_duplicate_groups', 0)} 组，"
                 f"键冲突 {dups.get('conflict_groups', 0)} 组）")
        if dups.get("rows_with_missing_key_skipped"):
            L.append(f"- 主键缺失未合并：{dups['rows_with_missing_key_skipped']} 行")
        for g_ in dups.get("groups", [])[:30]:
            L.append(f"  - 键 `{g_['key']}`：保留 `{g_['kept']}`，删除 {g_['removed']}；类型 {g_['kind']}"
                     + (f"；冲突字段 {[c['field'] for c in g_.get('conflicts', [])]}" if g_.get("conflicts") else ""))
        if len(dups.get("groups", [])) > 30:
            L.append(f"  - … 共 {len(dups['groups'])} 组，其余见 JSON")
        L.append("")
        dist_checks = tab.get("distribution_checks", [])
        if dist_checks:
            L.append("### 分布诊断（描述性，不用于填补）")
            L.append("")
            L.append("| 字段 | 分组 | n | 中位数 | Q1 | Q3 | 下围栏 | 上围栏 | 疑似异常数 | 备注 |")
            L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
            for dch in dist_checks[:80]:
                L.append(f"| `{dch['field']}` | {dch.get('group') or '—'} | {dch['n']} | {dch.get('median', '')} | "
                         f"{dch.get('q1', '')} | {dch.get('q3', '')} | {dch.get('lower_fence', '')} | "
                         f"{dch.get('upper_fence', '')} | {dch.get('suspect_count', 0)} | {dch.get('note', '')} |")
            if len(dist_checks) > 80:
                L.append(f"| … 共 {len(dist_checks)} 项 | | | | | | | | | |")
            L.append("")
        # unit conversion summary
        convs = []
        for fname, f in tab["fields"].items():
            for uc in f.get("unit_conversions", []):
                convs.append((fname, uc))
        if convs:
            L.append("### 单位换算记录")
            L.append("")
            L.append("| 字段 | 源单位 | 目标单位 | 因子 | 偏移 | 条数 |")
            L.append("|---|---|---|---:|---:|---:|")
            for fname, uc in convs:
                L.append(f"| `{fname}` | {uc['from']} | {uc['to']} | {uc['factor']} | {uc['offset']} | {uc['count']} |")
            L.append("")
        rf = tab.get("row_flow", [])
        if rf:
            L.append("### 行数变化")
            L.append("")
            L.append("| 步骤 | 行数 | 删除行 | 说明 |")
            L.append("|---|---:|---:|---|")
            for step in rf:
                L.append(f"| {step.get('step', '')} | {step.get('rows', '')} | {step.get('removed', 0)} | {step.get('note', '')} |")
            L.append("")
        notes = tab.get("notes", [])
        if notes:
            L.append("**解析备注**：" + "；".join(str(n) for n in notes[:20]))
            L.append("")
    L.append("## 3. 不确定性与人工确认")
    L.append("")
    for u in report.get("uncertainty", []):
        L.append(f"- {u}")
    if not report.get("uncertainty"):
        L.append("- 无。")
    L.append("")
    L.append("## 4. 方法与限制")
    L.append("")
    for lim in report.get("limitations", []):
        L.append(f"- {lim}")
    L.append("")
    L.append("## 5. 一致性自检")
    L.append("")
    cons = report.get("consistency", {})
    L.append(f"- 内部一致性检查：{'通过' if cons.get('internal_checks_passed') else '未通过'}")
    for tid, c in cons.get("tables", {}).items():
        L.append(f"  - `{tid}`：{'通过' if c.get('ok') else '失败 ' + str(c.get('failures'))}")
    if cons.get("combined"):
        L.append(f"  - `combined`：{'通过' if cons['combined'].get('ok') else '失败 ' + str(cons['combined'].get('failures'))}")
    L.append(f"- 复核命令：`python scripts/audit_outputs.py --input-dir /input --output-dir /app/output`")
    L.append("")
    L.append("## 6. 证据链文件")
    L.append("")
    L.append("- `cell_ledger.csv`：逐表-逐行-逐字段的原始值/清洗值/状态/动作/规则来源")
    L.append("- `row_map.csv`：每个输入行的去重去向（保留/删除及原因）")
    L.append("- `row_flow.json`：每张表逐步行数变化")
    L.append("- `change_log.jsonl`：非平凡改动与删除行的事件流")
    L.append("- `raw_snapshot/`：输入文件逐字节快照 + SHA-256 清单")
    L.append("- `rules.json` / `rules.md`：实际应用的规则与来源")
    L.append("- `provenance.json`：输入版本、环境、脚本哈希、确定性产物清单")
    L.append("")
    return "\n".join(L) + "\n"


def build_rules_md(public_rules):
    L = []
    L.append(f"# 清洗规则表 · engine {public_rules.get('engine_version')}")
    L.append("")
    L.append("> 由 `rules.json` 机械生成；每条规则都记录来源（字典 / QC 规则 / 工单 / 覆盖文件）。")
    L.append("")
    g = public_rules.get("global", {})
    L.append("## 全局策略")
    L.append("")
    for k in ("primary_key", "dedupe", "keep_policy", "merge_tables", "outlier_policy",
              "no_imputation", "imputation_requested", "timezone", "output_utc",
              "missing_codes", "default_canonical_unit", "unit_preference"):
        L.append(f"- `{k}`: {g.get(k)}")
    if g.get("unit_conversions"):
        L.append(f"- `unit_conversions`: {json.dumps(g['unit_conversions'], ensure_ascii=False)}")
    if g.get("column_map"):
        L.append(f"- `column_map`: {json.dumps(g['column_map'], ensure_ascii=False)}")
    L.append("")
    L.append("## 字段规则")
    L.append("")
    L.append("| 字段 | 类型 | 源单位 | 规范单位 | 下限 | 上限 | 允许值 | 主键 | 来源 |")
    L.append("|---|---|---|---|---:|---:|---|---|---|")
    for k, r in public_rules.get("field_rules", {}).items():
        L.append(f"| `{r.get('name')}` | {r.get('type') or '—'} | {r.get('unit') or '—'} | "
                 f"{r.get('canonical_unit') or '—'} | {r.get('valid_min') if r.get('valid_min') is not None else '—'} | "
                 f"{r.get('valid_max') if r.get('valid_max') is not None else '—'} | "
                 f"{', '.join(str(x) for x in (r.get('allowed') or [])) or '—'} | "
                 f"{'是' if r.get('primary_key') else '否'} | {', '.join(r.get('sources', []))} |")
    L.append("")
    L.append("## 指标规则（行内 metric 列）")
    L.append("")
    L.append("| 指标 | 类型 | 源单位 | 规范单位 | 下限 | 上限 | 允许值 | 来源 |")
    L.append("|---|---|---|---|---:|---:|---|---|")
    for k, r in public_rules.get("metric_rules", {}).items():
        L.append(f"| `{r.get('name')}` | {r.get('type') or '—'} | {r.get('unit') or '—'} | "
                 f"{r.get('canonical_unit') or '—'} | {r.get('valid_min') if r.get('valid_min') is not None else '—'} | "
                 f"{r.get('valid_max') if r.get('valid_max') is not None else '—'} | "
                 f"{', '.join(str(x) for x in (r.get('allowed') or [])) or '—'} | {', '.join(r.get('sources', []))} |")
    L.append("")
    L.append("## 单位目标")
    L.append("")
    L.append(f"- 字段目标：`{json.dumps(public_rules.get('targets', {}).get('field_targets', {}), ensure_ascii=False)}`")
    L.append(f"- 指标目标：`{json.dumps(public_rules.get('targets', {}).get('metric_targets', {}), ensure_ascii=False)}`")
    L.append("")
    hints = public_rules.get("workorder_hints", {})
    if hints:
        L.append("## 工单解析（task.md / workorder）")
        L.append("")
        for k in ("primary_key", "merge_tables", "dedupe", "keep_policy", "outlier_policy",
                  "unit_preference", "default_canonical_unit", "timezone", "output_utc",
                  "no_imputation", "imputation_requested"):
            if hints.get(k) not in (None, [], {}, False):
                L.append(f"- `{k}`: {hints.get(k)}")
        for ev in hints.get("evidence", [])[:20]:
            L.append(f"  - [{ev.get('hint')}] {ev.get('path')}:{ev.get('line')} — {ev.get('snippet', '')[:160]}")
        L.append("")
    return "\n".join(L) + "\n"


def build_row_flow_json(clean_result):
    return {
        "tables": clean_result["row_flows"],
        "rules": {
            "primary_key": clean_result["report"]["rules_summary"].get("primary_key", []),
            "keep_policy": clean_result["report"]["rules_summary"].get("keep_policy", "most_complete"),
        },
    }


# ---------------------------------------------------------------------------
# self-test
# ---------------------------------------------------------------------------

def self_test() -> int:
    configure_stdio()
    fails = []

    def chk(name, cond, detail=""):
        if not cond:
            fails.append(f"{name}: {detail}")
        print(("PASS " if cond else "FAIL ") + name + (f" - {detail}" if detail else ""))

    # minimal in-memory dataset
    table = {
        "id": "t1", "source_file": "t1.csv",
        "columns": ["sample_id", "metric", "value", "unit", "collected_at"],
        "rows": [
            ["S1", "pH", "7.2", "1", "2024-03-01T08:00:00+08:00"],
            ["S2", "pH", "7,4", "1", "2024-03-01T09:00:00+08:00"],
            ["S1", "pH", "7.2", "1", "2024-03-01T08:00:00+08:00"],
            ["S3", "lead", "0.5", "mg/L", "2024-03-01"],
            ["S4", "lead", "600", "µg/mL", "2024-03-01"],
            ["S5", "lead", "<0.01", "mg/L", "2024-03-01"],
            ["S6", "lead", "-999", "mg/L", "2024-03-01"],
            ["S7", "lead", "0", "mg/L", "2024-03-01"],
        ],
        "meta": {"encoding": "utf-8", "delimiter": ",", "decimal_style": "comma"},
        "parse_notes": [],
    }
    rules_bundle = {
        "field_rules": {
            "sample_id": {"name": "sample_id", "key": "sample_id", "type": "string",
                          "primary_key": True, "sources": ["dict#sample_id"], "aliases": []},
            "metric": {"name": "metric", "key": "metric", "type": "string",
                       "sources": ["dict#metric"], "aliases": []},
            "value": {"name": "value", "key": "value", "type": "number",
                      "sources": ["dict#value"], "aliases": []},
            "unit": {"name": "unit", "key": "unit", "type": "string",
                     "sources": ["dict#unit"], "aliases": []},
            "collected_at": {"name": "collected_at", "key": "collected_at", "type": "datetime",
                             "sources": ["dict#collected_at"], "aliases": []},
        },
        "metric_rules": {
            "ph": {"name": "pH", "key": "ph", "type": "number", "canonical_unit": "1",
                   "valid_min": Decimal("0"), "valid_max": Decimal("14"),
                   "sources": ["dict#pH"], "aliases": []},
            "lead": {"name": "lead", "key": "lead", "type": "number",
                     "canonical_unit": "µg/mL", "valid_min": Decimal("0"),
                     "valid_max": Decimal("1000"), "sources": ["dict#lead"], "aliases": []},
        },
        "global": {
            "primary_key": [], "merge_tables": False, "dedupe": True,
            "keep_policy": "most_complete", "outlier_policy": "flag",
            "no_imputation": True, "imputation_requested": False,
            "unit_conversions": [], "unit_aliases": {}, "column_map": {},
            "table_roles": {}, "missing_codes": [], "timezone": None,
            "output_utc": False, "value_column": None, "metric_column": None,
            "unit_column": None, "value_columns": [], "date_format": None,
            "default_canonical_unit": None, "unit_preference": {},
            "workorder_hints": {},
        },
        "metadata_sources": [], "setting_sources": [], "warnings": [],
    }
    discovered = {"data_tables": [table], "metadata_docs": [{"path": "dict"}],
                  "workorder_docs": [], "warnings": [], "case": {"case_id": "selftest"}}
    res = clean_dataset(discovered, rules_bundle)
    rep = res["report"]
    t_rep = rep["tables"]["t1"]
    chk("rows in", t_rep["rows_in"] == 8, t_rep["rows_in"])
    chk("duplicate removed", t_rep["rows_out"] == 7 and t_rep["rows_removed"] == 1,
        (t_rep["rows_out"], t_rep["rows_removed"]))
    f_val = t_rep["fields"]["value"]
    chk("metric header type", f_val["type"] == "number")
    chk("missing count input", f_val["input_missing_count"] == 2,
        f_val["input_missing_count"])  # <0.01 + -999
    chk("missing count output", f_val["output_missing_count"] == 2,
        f_val["output_missing_count"])
    chk("unit converted", f_val["conversion_counts"].get("unit_converted", 0) >= 1,
        f_val["conversion_counts"])
    # cleaned values
    kept_rows = {r["row_id"]: r for r in res["tables"][0]["rows_kept"]}
    chk("unit conversion value", any(
        c["cells"]["value"]["clean"] == "0.5" for c in kept_rows.values()))
    chk("true zero kept", any(
        c["cells"]["value"]["clean"] == "0" and c["cells"]["value"]["status"] == "true_zero"
        for c in kept_rows.values()))
    chk("below lod blank", any(
        c["cells"]["value"]["status"] == "below_lod" and c["cells"]["value"]["clean"] == ""
        for c in kept_rows.values()))
    chk("tz converted", any(
        c["cells"]["collected_at"]["clean"] == "2024-03-01T00:00:00Z"
        for c in kept_rows.values()))
    chk("scale 600 ug/mL -> 600", any(
        c["cells"]["value"]["clean"] == "600" for c in kept_rows.values()))
    chk("internal consistency", rep["consistency"]["internal_checks_passed"],
        rep["consistency"])
    chk("ledger rows", len(res["ledger"]) == rep["consistency"]["table_ledger_cells"])

    # report markdown generation should not crash
    md = build_quality_report_md(rep)
    chk("quality report md", "# 数据质量报告" in md and "字段级问题清单" in md)
    rmd = build_rules_md(res["public_rules"])
    chk("rules md", "# 清洗规则表" in rmd)

    print(f"\nself-test: {len(fails)} failure(s)")
    for f in fails:
        print(" -", f)
    return 1 if fails else 0


def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(description="Rule-driven cleaning pipeline for scientific tables.")
    ap.add_argument("--self-test", action="store_true", help="run built-in pipeline tests and exit")
    ap.add_argument("--version", action="store_true", help="print version and exit")
    args = ap.parse_args()
    if args.version:
        print(VERSION)
        return 0
    if args.self_test:
        return self_test()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""cleaning_rules.py - input discovery, dictionary/QC-rule parsing, workorder hints.

Turns the messy /input directory into a rule bundle:

  * classifies files (case / task / dictionary / QC rules / data / reference)
  * parses JSON / YAML / CSV / Markdown-table dictionaries and QC rules
  * extracts explicit hints (primary key, canonical units, dedupe policy) from
    the cleaning workorder text
  * merges rules with provenance; an optional overrides file wins

Standard library only; PyYAML is optional.  Run ``--self-test`` for checks.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import unicodedata
from collections import Counter, OrderedDict
from decimal import Decimal, InvalidOperation
from pathlib import Path

from cleaning_engine import (
    VERSION, SCHEMA_VERSION, clean_header, configure_stdio, decode_bytes,
    detect_delimiter, display_text, load_yaml, norm_name, parse_delimited,
    read_json_file, read_json_tables, read_xlsx_tables, sha256_bytes,
    slugify, parse_numeric_token, parse_unit, normalize_unit, _low_token,
)

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".ipynb_checkpoints"}

# ---------------------------------------------------------------------------
# attribute vocabulary
# ---------------------------------------------------------------------------

NAME_KEYS = [
    "name", "field", "field_name", "column", "column_name", "variable",
    "metric", "metric_name", "parameter", "indicator", "字段", "字段名",
    "列名", "名称", "指标", "指标名", "变量", "变量名", "参数", "key",
]

RULE_ATTRS = {
    "type", "unit", "canonical_unit", "valid_min", "valid_max", "range",
    "allowed", "missing_codes", "description", "aliases", "primary_key",
    "decimals", "timezone", "outlier_policy", "role", "reference",
}

_ATTR_ALIASES = {
    "type": "type", "dtype": "type", "datatype": "type", "data_type": "type",
    "value_type": "type", "类型": "type", "数据类型": "type",
    "unit": "unit", "units": "unit", "uom": "unit", "unit_hint": "unit",
    "单位": "unit",
    "canonical_unit": "canonical_unit", "canonical_units": "canonical_unit",
    "target_unit": "canonical_unit", "target_units": "canonical_unit",
    "standard_unit": "canonical_unit", "standard_units": "canonical_unit",
    "norm_unit": "canonical_unit", "normalized_unit": "canonical_unit",
    "output_unit": "canonical_unit", "统一单位": "canonical_unit",
    "标准单位": "canonical_unit", "规范单位": "canonical_unit",
    "目标单位": "canonical_unit", "规范单位": "canonical_unit",
    "valid_min": "valid_min", "min_valid": "valid_min", "min_value": "valid_min",
    "minval": "valid_min", "minimum": "valid_min", "lower": "valid_min",
    "lower_bound": "valid_min", "lower_limit": "valid_min",
    "physical_min": "valid_min", "qc_min": "valid_min", "min": "valid_min",
    "minimum_value": "valid_min", "下限": "valid_min", "最小值": "valid_min",
    "最小": "valid_min", "物理下限": "valid_min", "有效下限": "valid_min",
    "valid_max": "valid_max", "max_valid": "valid_max", "max_value": "valid_max",
    "maxval": "valid_max", "maximum": "valid_max", "upper": "valid_max",
    "upper_bound": "valid_max", "upper_limit": "valid_max",
    "physical_max": "valid_max", "qc_max": "valid_max", "max": "valid_max",
    "maximum_value": "valid_max", "上限": "valid_max", "最大值": "valid_max",
    "最大": "valid_max", "物理上限": "valid_max", "有效上限": "valid_max",
    "range": "range", "valid_range": "range", "allowed_range": "range",
    "bounds": "range", "limits": "range", "qc_range": "range", "范围": "range",
    "有效范围": "range", "参考范围": "range",
    "allowed": "allowed", "allowed_values": "allowed", "enum": "allowed",
    "enum_values": "allowed", "categories": "allowed", "values": "allowed",
    "allowedvalues": "allowed", "允许值": "allowed", "枚举": "allowed",
    "取值": "allowed",
    "missing_codes": "missing_codes", "missing_code": "missing_codes",
    "na_values": "missing_codes", "null_values": "missing_codes",
    "missing_tokens": "missing_codes", "sentinels": "missing_codes",
    "missing_values": "missing_codes", "缺失码": "missing_codes",
    "缺失标记": "missing_codes", "缺失值": "missing_codes",
    "description": "description", "desc": "description",
    "definition": "description", "meaning": "description",
    "notes": "description", "note": "description", "comment": "description",
    "说明": "description", "描述": "description", "定义": "description",
    "含义": "description", "备注": "description",
    "aliases": "aliases", "alias": "aliases", "synonyms": "aliases",
    "alternate_names": "aliases", "别名": "aliases", "同义词": "aliases",
    "primary_key": "primary_key", "primarykey": "primary_key",
    "is_primary_key": "primary_key", "is_key": "primary_key",
    "unique_key": "primary_key", "key_field": "primary_key",
    "primary_key_field": "primary_key", "主键": "primary_key",
    "唯一键": "primary_key", "是否主键": "primary_key",
    "decimals": "decimals", "precision": "decimals",
    "significant_digits": "decimals", "sig_figs": "decimals",
    "小数位": "decimals", "有效位": "decimals",
    "timezone": "timezone", "tz": "timezone", "time_zone": "timezone",
    "时区": "timezone",
    "outlier_policy": "outlier_policy", "outlier_action": "outlier_policy",
    "outlier_rule": "outlier_policy", "outlier_handling": "outlier_policy",
    "异常处理": "outlier_policy",
    "role": "role", "kind": "role", "semantic_type": "role", "角色": "role",
    "reference": "reference", "source": "reference", "citation": "reference",
    "来源": "reference", "参考": "reference",
    "cap_min": "cap_min", "cap_max": "cap_max",
    "min_cap": "cap_min", "max_cap": "cap_max",
    "lod": "lod", "loq": "loq", "detection_limit": "lod",
    "unit_conversion": "unit_conversion", "conversion": "unit_conversion",
    "factor": "factor", "offset": "offset",
}

_SETTING_KEYS = {
    "primary_key": "primary_key", "primary_keys": "primary_key",
    "primarykey": "primary_key", "key_columns": "primary_key",
    "key_column": "primary_key", "key_fields": "primary_key",
    "keys": "primary_key", "unique": "primary_key",
    "unique_key": "primary_key", "unique_keys": "primary_key",
    "unique_columns": "primary_key", "id_columns": "primary_key",
    "id_column": "primary_key", "id_fields": "primary_key",
    "composite_key": "primary_key",
    "record_key": "primary_key", "主键": "primary_key",
    "主键字段": "primary_key", "唯一键": "primary_key", "唯一标识": "primary_key",
    "merge_tables": "merge_tables", "merge": "merge_tables",
    "merge_all": "merge_tables", "combine_tables": "merge_tables",
    "合并": "merge_tables", "合并表格": "merge_tables",
    "no_imputation": "no_imputation", "impute": "impute",
    "imputation": "impute", "fill_missing": "impute",
    "dedupe": "dedupe", "deduplicate": "dedupe", "deduplication": "dedupe",
    "remove_duplicates": "dedupe", "drop_duplicates": "dedupe",
    "dedup": "dedupe", "去重": "dedupe",
    "keep_policy": "keep_policy", "duplicate_keep": "keep_policy",
    "keep_duplicate": "keep_policy", "retain": "keep_policy",
    "retention": "keep_policy", "保留策略": "keep_policy",
    "outlier_policy": "outlier_policy", "outlier_action": "outlier_policy",
    "outlier_handling": "outlier_policy", "异常处理": "outlier_policy",
    "unit_conversions": "unit_conversions", "conversions": "unit_conversions",
    "unit_conversion": "unit_conversions", "custom_conversions": "unit_conversions",
    "单位换算": "unit_conversions",
    "field_canonical_units": "field_canonical_units",
    "canonical_units": "field_canonical_units",
    "target_units": "field_canonical_units",
    "field_units": "field_canonical_units",
    "unit_overrides": "field_canonical_units",
    "字段规范单位": "field_canonical_units",
    "unit_preference": "unit_preference", "unit_preferences": "unit_preference",
    "unit_aliases": "unit_aliases", "单位别名": "unit_aliases",
    "column_map": "column_map", "column_rename": "column_map",
    "rename_columns": "column_map", "field_map": "column_map",
    "列名映射": "column_map",
    "table_roles": "table_roles", "roles": "table_roles",
    "missing_codes": "missing_codes", "missing_tokens": "missing_codes",
    "sentinels": "missing_codes", "na_values": "missing_codes",
    "缺失码": "missing_codes",
    "timezone": "timezone", "default_timezone": "timezone", "tz": "timezone",
    "时区": "timezone",
    "value_column": "value_column", "value_field": "value_column",
    "measure_column": "value_column", "value_columns": "value_columns",
    "metric_column": "metric_column", "metric_field": "metric_column",
    "unit_column": "unit_column", "unit_field": "unit_column",
    "date_format": "date_format", "default_date_format": "date_format",
    "default_canonical_unit": "default_canonical_unit",
    "canonical_unit": "default_canonical_unit",
    "target_unit": "default_canonical_unit",
}


def _norm_attr(key) -> str:
    return norm_name(key)


def canon_attr(key) -> str | None:
    k = _norm_attr(key)
    if k in _ATTR_ALIASES:
        return _ATTR_ALIASES[k]
    # substring fallbacks (ordered: more specific first)
    if "canonical" in k and "unit" in k:
        return "canonical_unit"
    if k in {"target", "standard", "norm", "normalized", "output"} | set():
        return None
    if "missing" in k and ("code" in k or "value" in k or "token" in k or "sentinel" in k):
        return "missing_codes"
    if k.startswith("valid_") and "min" in k:
        return "valid_min"
    if k.startswith("valid_") and "max" in k:
        return "valid_max"
    if "lower" in k and ("limit" in k or "bound" in k):
        return "valid_min"
    if "upper" in k and ("limit" in k or "bound" in k):
        return "valid_max"
    if "allowed" in k and ("value" in k or "category" in k):
        return "allowed"
    if "alias" in k or "synonym" in k:
        return "aliases"
    if "primary" in k and "key" in k:
        return "primary_key"
    if ("description" in k or k in ("desc", "meaning", "definition", "notes", "note")):
        return "description"
    if k.startswith("unit") and "conversion" not in k:
        return "unit"
    return None


def _find_record_name(rec: dict):
    if "__name__" in rec and rec["__name__"] is not None:
        return str(rec["__name__"]).strip()
    lower_map = {_norm_attr(k): k for k in rec.keys()}
    for nk in NAME_KEYS:
        actual = lower_map.get(nk)
        if actual is None:
            continue
        val = rec.get(actual)
        if isinstance(val, bool):
            continue
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    return None


def _has_rule_attr(rec: dict) -> bool:
    for k, v in rec.items():
        if k == "__name__":
            continue
        if v is None or v == "":
            continue
        if canon_attr(k) in RULE_ATTRS:
            return True
    return False


def _looks_like_record(rec: dict) -> bool:
    if not isinstance(rec, dict):
        return False
    return bool(_find_record_name(rec)) and _has_rule_attr(rec)


def _kind_from_path(path: str) -> str:
    p = (path or "").lower()
    if any(tok in p for tok in ("metric", "analyte", "parameter", "indicator", "指标")):
        return "metric"
    if any(tok in p for tok in ("field", "column", "variable", "字段", "列")):
        return "field"
    return "auto"


# ---------------------------------------------------------------------------
# scalar / range parsing
# ---------------------------------------------------------------------------

_NUM_TOKEN = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?"


def coerce_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    s = _low_token(value)
    if s in ("true", "yes", "y", "1", "是", "primary", "key", "required"):
        return True
    if s in ("false", "no", "n", "0", "否", "none", "optional"):
        return False
    return None


def coerce_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out = []
        for v in value:
            if isinstance(v, dict):
                out.append(json.dumps(v, ensure_ascii=False, default=str))
            else:
                out.append(str(v).strip())
        return [x for x in out if x != ""]
    s = str(value).strip()
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        parts = re.split(r"[,;、|；，+]", inner)
    else:
        parts = re.split(r"[,;、|；，+]", s)
    return [p.strip().strip("'\"") for p in parts if p.strip().strip("'\"") != ""]


def parse_range(value):
    """Return (min, max) Decimals from a range-ish value."""
    if value is None:
        return None, None
    if isinstance(value, dict):
        mn = None
        mx = None
        for k, v in value.items():
            ck = _norm_attr(k)
            if "min" in ck or "lower" in ck:
                mn = _to_decimal(v)
            elif "max" in ck or "upper" in ck:
                mx = _to_decimal(v)
        return mn, mx
    if isinstance(value, (list, tuple)):
        nums = [_to_decimal(v) for v in value]
        nums = [n for n in nums if n is not None]
        if len(nums) >= 2:
            return nums[0], nums[1]
        if len(nums) == 1:
            return None, nums[0]
        return None, None
    s = unicodedata.normalize("NFKC", str(value)).strip()
    if not s:
        return None, None
    s = s.replace("−", "-").replace("–", "-").replace("—", "-")
    # [0, 14] / (0,14)
    s2 = s.strip("[]()（） ")
    m = re.search(rf"({_NUM_TOKEN})\s*(?:-|~|至|to|,|、|\.\.)\s*({_NUM_TOKEN})", s2, re.I)
    if m:
        return _to_decimal(m.group(1)), _to_decimal(m.group(2))
    nums = re.findall(_NUM_TOKEN, s2)
    if len(nums) >= 2 and any(sym in s2 for sym in ("<", ">", "≤", "≥", "min", "max")):
        lo, hi = _to_decimal(nums[0]), _to_decimal(nums[1])
        if lo is not None and hi is not None and lo > hi:
            lo, hi = hi, lo
        return lo, hi
    # single bound
    m = re.match(rf"^\s*(<=|≤|<|>=|≥|>|min|max)\s*[:=]?\s*({_NUM_TOKEN})", s2, re.I)
    if m:
        op = m.group(1).lower()
        val = _to_decimal(m.group(2))
        if op in ("<", "≤", "<=", "max"):
            return None, val
        return val, None
    if len(nums) == 2:
        return _to_decimal(nums[0]), _to_decimal(nums[1])
    if len(nums) == 1 and re.match(rf"^\s*({_NUM_TOKEN})\s*$", s2):
        return None, _to_decimal(nums[0])
    return None, None


def _to_decimal(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def normalize_type(value):
    if value is None:
        return None
    s = _low_token(value)
    if s in ("number", "numeric", "float", "double", "decimal", "real", "数值", "浮点"):
        return "number"
    if s in ("integer", "int", "long", "integer_number", "整数"):
        return "integer"
    if s in ("string", "str", "text", "varchar", "char", "category", "categorical",
             "字符串", "文本", "分类"):
        return "string"
    if s in ("date", "日期"):
        return "date"
    if s in ("datetime", "timestamp", "date_time", "datetime64", "时间", "日期时间"):
        return "datetime"
    if s in ("boolean", "bool", "布尔"):
        return "boolean"
    if s in ("auto", "infer", "unknown", ""):
        return None
    return s


# ---------------------------------------------------------------------------
# metadata object traversal
# ---------------------------------------------------------------------------

def _is_setting_key(key) -> str | None:
    k = _norm_attr(key)
    return _SETTING_KEYS.get(k)


def _setting_accepts(attr, value) -> bool:
    if attr == "primary_key":
        return isinstance(value, (str, list, tuple, dict)) and not isinstance(value, bool)
    if attr in ("merge_tables", "no_imputation", "impute", "dedupe"):
        return isinstance(value, (bool, str, int))
    if attr in ("unit_conversions", "unit_preference", "field_canonical_units"):
        return isinstance(value, (dict, list))
    return True


def metadata_from_obj(obj, origin: str = "metadata") -> dict:
    records = []
    settings = []
    seen = set()

    def add_record(raw, path, kind):
        name = _find_record_name(raw)
        if not name:
            return
        sig = (norm_name(name), kind, path)
        if sig in seen:
            return
        seen.add(sig)
        records.append({"raw": raw, "origin": origin, "path": path,
                        "kind": kind, "name": name})

    def looks_like_rule_map(node: dict) -> bool:
        if not isinstance(node, dict) or not node:
            return False
        keys = [k for k in node.keys() if not _is_setting_key(k)]
        if not keys:
            return False
        dict_vals = [node[k] for k in keys if isinstance(node[k], dict)]
        if len(dict_vals) != len(keys) or not dict_vals:
            return False
        return all((not v) or _has_rule_attr(v) for v in dict_vals)

    def walk(node, path, parent_key=None):
        if isinstance(node, list):
            for i, item in enumerate(node):
                if _looks_like_record(item):
                    add_record(item, f"{path}[{i}]", _kind_from_path(path))
                else:
                    walk(item, f"{path}[{i}]", parent_key)
            return
        if not isinstance(node, dict):
            return
        # settings on a dict that is not itself a field record
        if not _looks_like_record(node):
            for k, v in node.items():
                attr = _is_setting_key(k)
                if attr and _setting_accepts(attr, v):
                    settings.append({"key": attr, "value": v,
                                     "origin": origin, "path": f"{path}.{k}"})
        # the dict itself may be a record
        if _looks_like_record(node):
            add_record(node, path, _kind_from_path(path))
            return
        # map of name -> rule
        if looks_like_rule_map(node):
            base_kind = _kind_from_path(path)
            if base_kind == "auto" and parent_key:
                base_kind = _kind_from_path(str(parent_key))
            for k, v in node.items():
                if _is_setting_key(k):
                    continue
                if not isinstance(v, dict):
                    continue
                if not v:
                    continue
                rec = dict(v)
                rec["__name__"] = k
                add_record(rec, f"{path}.{k}", base_kind)
            return
        for k, v in node.items():
            if _is_setting_key(k) and k in ("fields", "columns", "variables", "metrics",
                                            "parameters", "rules"):
                pass
            walk(v, f"{path}.{k}", k)

    walk(obj, origin, None)
    # dedupe settings by (key, json value, path)
    uniq = []
    sigs = set()
    for s in settings:
        try:
            sig = (s["key"], json.dumps(s["value"], ensure_ascii=False, sort_keys=True, default=str))
        except Exception:
            sig = (s["key"], str(s["value"]))
        if sig in sigs:
            continue
        sigs.add(sig)
        uniq.append(s)
    return {"records": records, "settings": uniq}


# ---------------------------------------------------------------------------
# parsing metadata files
# ---------------------------------------------------------------------------

def parse_markdown_tables(text: str) -> list[dict]:
    tables = []
    lines = text.splitlines()
    block = []
    for ln in lines + [""]:
        if "|" in ln and ln.strip().startswith("|") is False and ln.strip().count("|") >= 1:
            block.append(ln)
            continue
        if "|" in ln and ln.strip().count("|") >= 1:
            block.append(ln)
            continue
        if block:
            rows = []
            for b in block:
                s = b.strip()
                if s.startswith("|"):
                    s = s[1:]
                if s.endswith("|"):
                    s = s[:-1]
                cells = [c.strip() for c in s.split("|")]
                if cells and all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells):
                    continue
                rows.append(cells)
            if rows:
                header = rows[0]
                tables.append({"header": header, "rows": rows[1:]})
            block = []
    return tables


_STRONG_NAME_KEYS = {"name", "field", "field_name", "column", "column_name",
                     "字段", "字段名", "列名", "名称", "key", "字段id"}
_DICT_SPECIFIC_ATTRS = {"valid_min", "valid_max", "range", "allowed",
                        "missing_codes", "primary_key", "description", "aliases",
                        "canonical_unit"}


def _header_is_dictionary(header, filename_hint=False) -> bool:
    attrs = [canon_attr(h) for h in header]
    has_strong_name = any(norm_name(h) in _STRONG_NAME_KEYS for h in header)
    rule_count = sum(1 for a in attrs if a in RULE_ATTRS and a not in ("description",))
    specific = sum(1 for a in attrs if a in _DICT_SPECIFIC_ATTRS)
    if filename_hint and has_strong_name and rule_count >= 1:
        return True
    if has_strong_name and (specific >= 1 or rule_count >= 3):
        return True
    # implicit name column + at least two specific rule columns
    if specific >= 2:
        return True
    return False


def records_from_rows(header, rows, origin, path_prefix="markdown"):
    out = []
    # locate name column
    name_idx = None
    for i, h in enumerate(header):
        if norm_name(h) in NAME_KEYS:
            name_idx = i
            break
    if name_idx is None:
        name_idx = 0
    for r_i, row in enumerate(rows):
        if not any(str(c).strip() for c in row):
            continue
        rec = {}
        for i, h in enumerate(header):
            if i >= len(row):
                break
            val = str(row[i]).strip()
            if i == name_idx:
                rec["__name__"] = val
                continue
            attr = canon_attr(h)
            key = attr if attr else h
            if val != "":
                rec[key] = val
        if rec.get("__name__"):
            out.append({"raw": rec, "origin": origin,
                        "path": f"{path_prefix}.row[{r_i + 1}]", "kind": "auto",
                        "name": rec["__name__"]})
    return out


def _parse_csv_metadata(text: str, delimiter: str, origin: str):
    parsed = parse_delimited(text, delimiter, "meta", origin)
    cols = parsed["columns"]
    recs = records_from_rows(cols, parsed["rows"], origin, "csv")
    # only keep records that have at least one rule attribute beyond name
    header_norms = {norm_name(h) for h in parsed["columns"]}
    looks_metric = bool(header_norms & {"metric", "metric_name", "指标", "指标名",
                                       "analyte", "parameter", "parameter_name"}) or \
        any(tok in origin.lower() for tok in ("metric", "指标"))
    kind = "metric" if looks_metric else "field"
    recs2 = []
    for r in recs:
        raw = r["raw"]
        if _has_rule_attr(raw):
            r["kind"] = kind
            recs2.append(r)
    return {"records": recs2, "settings": [], "parser": "delimited",
            "parse_notes": parsed["parse_notes"]}


def parse_metadata_text(text: str, suffix: str, origin: str, filename_hint=None) -> dict:
    suffix = (suffix or "").lower()
    if suffix == ".json" or (text.lstrip().startswith(("{", "[")) and suffix in (".txt", "")):
        try:
            obj = json.loads(text, parse_float=Decimal)
            md = metadata_from_obj(obj, origin)
            return {"records": md["records"], "settings": md["settings"], "parser": "json"}
        except Exception as exc:
            return {"records": [], "settings": [], "parser": "json", "error": str(exc)}
    if suffix in (".yaml", ".yml"):
        try:
            obj, used = load_yaml(text)
            md = metadata_from_obj(obj, origin)
            return {"records": md["records"], "settings": md["settings"], "parser": used}
        except Exception as exc:
            return {"records": [], "settings": [], "parser": "yaml", "error": str(exc)}
    if suffix in (".csv", ".tsv", ".tab"):
        delim = detect_delimiter(text, ".tsv" if suffix in (".tsv", ".tab") else ".csv")
        try:
            return _parse_csv_metadata(text, delim, origin)
        except Exception as exc:
            return {"records": [], "settings": [], "parser": "csv", "error": str(exc)}
    # markdown / plain text: pipe tables
    records = []
    settings = []
    tabs = parse_markdown_tables(text)
    if filename_hint is None:
        filename_hint = _is_dict_name(origin)
    for ti, t in enumerate(tabs):
        if _header_is_dictionary(t["header"], filename_hint=filename_hint):
            recs = records_from_rows(t["header"], t["rows"], origin, f"md.table[{ti}]")
            for r in recs:
                if _has_rule_attr(r["raw"]):
                    records.append(r)
    return {"records": records, "settings": settings, "parser": "markdown",
            "tables": len(tabs)}


# ---------------------------------------------------------------------------
# rule record -> rule dict
# ---------------------------------------------------------------------------

def _empty_rule(name: str, kind: str):
    return {
        "name": name, "key": norm_name(name), "kind": kind,
        "aliases": [], "type": None, "unit": None, "canonical_unit": None,
        "valid_min": None, "valid_max": None, "allowed": None,
        "missing_codes": [], "primary_key": False, "description": None,
        "decimals": None, "timezone": None, "outlier_policy": None,
        "cap_min": None, "cap_max": None, "lod": None, "loq": None,
        "sources": [], "attr_sources": {}, "extra": {}, "raw": {},
    }


def record_to_rule(rec: dict, origin: str, path: str, kind: str):
    name = _find_record_name(rec)
    if not name:
        return None
    rule = _empty_rule(name, kind)
    rule["sources"].append(f"{origin}#{path}")
    rule["raw"] = {k: v for k, v in rec.items() if k != "__name__"}
    for k, v in rec.items():
        if k == "__name__":
            continue
        if v is None:
            continue
        attr = canon_attr(k)
        if attr is None:
            nk = norm_name(k)
            if nk and nk not in NAME_KEYS:
                rule["extra"][nk] = v
            continue
        if attr == "primary_key":
            b = coerce_bool(v)
            if b is not None:
                rule["primary_key"] = b
                rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "aliases":
            rule["aliases"].extend(coerce_list(v))
        elif attr == "missing_codes":
            rule["missing_codes"].extend(coerce_list(v))
        elif attr == "range":
            if isinstance(v, dict):
                mn, mx = parse_range(v)
                if mn is not None:
                    rule["valid_min"] = mn
                    rule["attr_sources"]["valid_min"] = f"{origin}#{path}"
                if mx is not None:
                    rule["valid_max"] = mx
                    rule["attr_sources"]["valid_max"] = f"{origin}#{path}"
            elif isinstance(v, (list, tuple)) and len(v) == 2:
                mn, mx = parse_range(v)
                if mn is not None:
                    rule["valid_min"] = mn
                if mx is not None:
                    rule["valid_max"] = mx
            else:
                s = str(v)
                mn, mx = parse_range(s)
                if mn is not None:
                    rule["valid_min"] = mn
                    rule["attr_sources"]["valid_min"] = f"{origin}#{path}"
                if mx is not None:
                    rule["valid_max"] = mx
                    rule["attr_sources"]["valid_max"] = f"{origin}#{path}"
        elif attr in ("valid_min", "valid_max"):
            d = _to_decimal(v)
            if d is not None:
                rule[attr] = d
                rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "allowed":
            rule["allowed"] = coerce_list(v)
            rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "type":
            rule["type"] = normalize_type(v)
            rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "unit":
            rule["unit"] = display_text(v)
            rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "canonical_unit":
            rule["canonical_unit"] = display_text(v)
            rule["attr_sources"][attr] = f"{origin}#{path}"
        elif attr == "description":
            rule["description"] = display_text(v)
        elif attr == "decimals":
            try:
                rule["decimals"] = int(str(v).strip())
            except Exception:
                pass
        elif attr == "timezone":
            rule["timezone"] = display_text(v)
        elif attr == "outlier_policy":
            rule["outlier_policy"] = _low_token(v)
        elif attr in ("cap_min", "cap_max", "lod", "loq"):
            rule[attr] = _to_decimal(v)
        else:
            rule["extra"][attr] = v
    if rule["unit"] is None and rule["canonical_unit"]:
        # only a canonical/target unit was documented: assume values use it
        rule["unit"] = rule["canonical_unit"]
    return rule


def merge_rule(old: dict | None, new: dict) -> dict:
    if old is None:
        return new
    out = json.loads(json.dumps(old, ensure_ascii=False, default=str))
    # Decimal values were stringified above -> restore from new/old via direct copy
    out = dict(old)
    out["sources"] = list(old["sources"]) + [s for s in new["sources"] if s not in old["sources"]]
    out["aliases"] = list(dict.fromkeys(list(old.get("aliases", [])) + list(new.get("aliases", []))))
    out["missing_codes"] = list(dict.fromkeys(
        list(old.get("missing_codes", [])) + list(new.get("missing_codes", []))))
    out["extra"] = dict(old.get("extra", {}))
    out["extra"].update(new.get("extra", {}))
    out["raw"] = dict(old.get("raw", {}))
    out["raw"].update(new.get("raw", {}))
    out["attr_sources"] = dict(old.get("attr_sources", {}))
    out["attr_sources"].update(new.get("attr_sources", {}))
    for k in ("name", "kind", "type", "unit", "canonical_unit", "valid_min",
              "valid_max", "allowed", "description", "decimals", "timezone",
              "outlier_policy", "cap_min", "cap_max", "lod", "loq"):
        if new.get(k) is not None:
            out[k] = new[k]
    if new.get("primary_key"):
        out["primary_key"] = True
    out["key"] = norm_name(out["name"])
    return out


# ---------------------------------------------------------------------------
# workorder text hints
# ---------------------------------------------------------------------------

KEY_WORDS = re.compile(
    r"(primary\s*key|unique\s*key|key\s+(?:column|columns|field|fields)|"
    r"dedup\w*\s+(?:by|on|key|columns?)|drop\s+duplicates?\s+(?:by|on)|"
    r"主键|唯一键|去重键|去重字段|按[^。\n]{0,60}去重|以[^。\n]{0,60}为主键|"
    r"duplicate\s+(?:key|keys)|record\s+key|composite\s+key)", re.I)
MERGE_WORDS = re.compile(r"(merge|combine|join|consolidat|合并|合表|整合|统一为一张|拼成一张|汇入同一)", re.I)
MERGE_NEG = re.compile(
    r"(do\s+not\s+merge|don't\s+merge|not\s+merge|never\s+merge|no\s+merge|"
    r"不要合并|不合并|分别处理|分别清洗|separate\s+tables|keep\s+tables?\s+separate)", re.I)
DEDUPE_WORDS = re.compile(r"(dedup\w*|duplicate\s+(?:rows?|records?)|remove\s+duplicates?|去重|重复记录|删除重复|去除重复)", re.I)
DEDUPE_NEG = re.compile(r"(do\s+not\s+dedup|no\s+dedup|keep\s+duplicates?|不要去重|不去重|"
                        r"不做去重|不要删除重复|保留重复|不要去掉重复)", re.I)
IMPUTE_WORDS = re.compile(r"(imput\w*|fill\s+missing|mean\s+imput|均值填补|填补缺失|插补|填充缺失)", re.I)
NO_IMPUTE_WORDS = re.compile(r"(do\s+not\s+impute|no\s+imputation|never\s+impute|不得填补|不要填补|禁止填补|"
                             r"不填补|不做填补|无需填补|保留缺失|不插补|no\s+filling)", re.I)
OUTLIER_WORDS = re.compile(r"(outlier|异常值|离群|极端值)", re.I)
OUTLIER_EXCLUDE = re.compile(r"(剔除|删除|排除|remove|drop|exclude|discard)", re.I)
OUTLIER_CAP = re.compile(r"(盖帽|截尾|winsor\w*|cap\b|clip\b)", re.I)
OUTLIER_FLAG = re.compile(r"(保留|flag|标记|keep|retain)", re.I)
KEEP_POLICY_WORDS = re.compile(
    r"(keep|retain|保留|优先保留).{0,40}(most\s+complete|complete|完整|first|earliest|最早|第一条|last|latest|最新|最后一条)",
    re.I)
UTC_WORDS = re.compile(r"(convert\w*\s+(?:all\s+)?(?:timestamps?\s+|dates?\s+)?to\s+UTC|"
                       r"统一(?:转换)?为?\s*UTC|转换为\s*UTC|转成\s*UTC|all\s+times?\s+in\s+UTC|"
                       r"使用\s*UTC)", re.I)
DATE_FORMAT_DMY = re.compile(
    r"(\bDMY\b|DD[/.-]MM[/.-]YYYY|day[/\s-]*month|日[/\-.年]月|日期.*日.*月.*年)", re.I)
DATE_FORMAT_MDY = re.compile(
    r"(\bMDY\b|MM[/.-]DD[/.-]YYYY|month[/\s-]*day|月[/\-.日]日)", re.I)
TZ_WORDS = re.compile(
    r"(?:(?:时区|timezone|time\s*zone|tz)\s*(?:为|是|=|:|is|of)?|"
    r"(?:timestamps?|times?|dates?)\s+(?:are|use|in|is)\s+)\s*"
    r"([A-Za-z]+/[A-Za-z_]+|UTC[+-]?\d{1,2}(?::\d{2})?|GMT[+-]?\d{1,2}(?::\d{2})?|"
    r"CST|EST|PST|JST|KST|CET|CEST|北京时间)", re.I)
UNIT_CONVERT_WORDS = re.compile(
    r"(?:统一(?:为|成|到)?|换算(?:为|成|到)?|转换(?:为|成|到)?|规范(?:化)?(?:为|成)|"
    r"convert(?:ed)?\s+(?:all\s+)?(?:to|into)|expressed\s+in|reported?\s+in|report\s+in)\s*"
    r"([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/^*.-]*)", re.I)
UNIT_FROM_TO = re.compile(
    r"(?:convert|change|transform)(?:ed)?\s+(?:all\s+)?"
    r"([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/^*.-]*)\s+(?:to|into|as)\s+"
    r"([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/^*.-]*)", re.I)


def extract_text_hints(docs, known_fields) -> dict:
    """Extract machine-usable hints from task.md / workorder files.

    ``docs`` is a list of {"path","text"}.  ``known_fields`` is a list of
    names/aliases that may be matched (raw headers, canonical names, aliases).
    """
    field_map = {}
    for f in known_fields or []:
        if not f:
            continue
        n = norm_name(f)
        if n and n not in field_map:
            field_map[n] = str(f)
    hints = {
        "primary_key": [], "merge_tables": None, "dedupe": None,
        "keep_policy": None, "outlier_policy": None, "no_imputation": True,
        "imputation_requested": False, "unit_preference": {},
        "default_canonical_unit": None, "timezone": None, "output_utc": False,
        "date_format": None,
        "evidence": [], "notes": [],
    }
    key_candidates = []
    for doc in docs or []:
        path = doc.get("path", "")
        text = doc.get("text", "") or ""
        for line_no, raw_line in enumerate(text.splitlines(), 1):
            line = raw_line.strip()
            if not line or len(line) > 1200:
                continue
            low = line.lower()
            snippet = line[:400]
            # backticked tokens are strong field references
            matched = []
            kw_m = KEY_WORDS.search(line)
            backticks = re.findall(r"`([^`]{1,80})`", line)
            if kw_m:
                # only look near the key phrase; avoids grabbing unrelated field
                # names mentioned later in the same paragraph
                win = line[max(0, kw_m.start() - 80): min(len(line), kw_m.end() + 120)]
                win_low = win.lower()
                backticks = re.findall(r"`([^`]{1,80})`", win)
                for bt in backticks:
                    nb = norm_name(bt)
                    if nb in field_map:
                        matched.append(field_map[nb])
                if not matched:
                    for n, disp in sorted(field_map.items(), key=lambda kv: -len(kv[0])):
                        if len(n) < 2:
                            continue
                        if re.fullmatch(r"[0-9a-z_]+", n):
                            parts = [p for p in re.split(r"[_\s-]+", n) if p]
                            pat = r"(?<![0-9a-z])" + r"[\s_-]*".join(
                                re.escape(p) for p in parts) + r"(?![0-9a-z])"
                            if re.search(pat, win_low):
                                matched.append(disp)
                        else:
                            if n in win_low:
                                matched.append(disp)
                        if len(matched) >= 4:
                            break
                # explicit "按 X、Y 去重" segmentation
                if not matched:
                    m = re.search(r"(?:按|以|依据|based\s+on|using)\s*([^。.;；\n]{1,80}?)(?:去重|为主键|作为主键|identify|dedup)", line, re.I)
                    if m:
                        for seg in re.split(r"[、,，/和与及]+", m.group(1)):
                            ns = norm_name(seg.replace("字段", "").replace("列", "").strip())
                            if ns in field_map:
                                matched.append(field_map[ns])
                matched = list(dict.fromkeys(matched))
                if matched:
                    key_candidates.append({"fields": matched, "score": len(matched) + (1 if backticks else 0),
                                           "path": path, "line": line_no, "snippet": snippet})
                    hints["evidence"].append({"hint": "primary_key", "fields": matched,
                                              "path": path, "line": line_no, "snippet": snippet})
            if MERGE_WORDS.search(line):
                if MERGE_NEG.search(line):
                    hints["merge_tables"] = False
                    hints["evidence"].append({"hint": "merge_tables", "value": False,
                                              "path": path, "line": line_no, "snippet": snippet})
                else:
                    if hints["merge_tables"] is not True:
                        hints["evidence"].append({"hint": "merge_tables", "value": True,
                                                  "path": path, "line": line_no, "snippet": snippet})
                    hints["merge_tables"] = True
            elif MERGE_NEG.search(line):
                hints["merge_tables"] = False
                hints["evidence"].append({"hint": "merge_tables", "value": False,
                                          "path": path, "line": line_no, "snippet": snippet})
            if DEDUPE_WORDS.search(line):
                if DEDUPE_NEG.search(line):
                    hints["dedupe"] = False
                    hints["evidence"].append({"hint": "dedupe", "value": False,
                                              "path": path, "line": line_no, "snippet": snippet})
                elif hints["dedupe"] is None:
                    hints["dedupe"] = True
                    hints["evidence"].append({"hint": "dedupe", "value": True,
                                              "path": path, "line": line_no, "snippet": snippet})
            if IMPUTE_WORDS.search(line) and not NO_IMPUTE_WORDS.search(line):
                hints["imputation_requested"] = True
                hints["notes"].append(f"workorder mentions imputation ({path}:{line_no}) - policy keeps no-imputation")
            if NO_IMPUTE_WORDS.search(line):
                hints["no_imputation"] = True
                hints["evidence"].append({"hint": "no_imputation", "value": True,
                                          "path": path, "line": line_no, "snippet": snippet})
            m = KEEP_POLICY_WORDS.search(line)
            if m:
                tail = m.group(2).lower()
                if "complete" in tail or "完整" in tail:
                    pol = "most_complete"
                elif any(k in tail for k in ("first", "earliest", "最早", "第一条")):
                    pol = "earliest"
                elif any(k in tail for k in ("last", "latest", "最新", "最后")):
                    pol = "latest"
                else:
                    pol = "most_complete"
                hints["keep_policy"] = pol
                hints["evidence"].append({"hint": "keep_policy", "value": pol,
                                          "path": path, "line": line_no, "snippet": snippet})
            if OUTLIER_WORDS.search(line):
                actions = []
                neg_exclude = re.search(
                    r"(not\s+(?:be\s+)?(?:removed|dropped|excluded)|不要(?:剔除|删除|排除)|"
                    r"不(?:剔除|删除|排除)|never\s+(?:remove|drop))", line, re.I)
                neg_cap = re.search(r"(not\s+(?:be\s+)?capped|不要(?:盖帽|截尾)|never\s+cap)", line, re.I)
                if OUTLIER_EXCLUDE.search(line) and not neg_exclude:
                    actions.append("exclude")
                if OUTLIER_CAP.search(line) and not neg_cap:
                    actions.append("cap")
                if OUTLIER_FLAG.search(line):
                    actions.append("flag")
                if len(actions) == 1:
                    hints["outlier_policy"] = actions[0]
                    hints["evidence"].append({"hint": "outlier_policy", "value": actions[0],
                                              "path": path, "line": line_no, "snippet": snippet})
                elif len(actions) > 1:
                    hints["notes"].append(
                        f"outlier sentence mentions several actions; keeping default flag ({path}:{line_no})")
            if UTC_WORDS.search(line):
                hints["output_utc"] = True
                hints["evidence"].append({"hint": "output_utc", "value": True,
                                          "path": path, "line": line_no, "snippet": snippet})
            if DATE_FORMAT_DMY.search(line):
                hints["date_format"] = "dmy"
                hints["evidence"].append({"hint": "date_format", "value": "dmy",
                                          "path": path, "line": line_no, "snippet": snippet})
            elif DATE_FORMAT_MDY.search(line):
                hints["date_format"] = "mdy"
                hints["evidence"].append({"hint": "date_format", "value": "mdy",
                                          "path": path, "line": line_no, "snippet": snippet})
            m = TZ_WORDS.search(line)
            if m:
                tz = m.group(1).strip()
                if hints["timezone"] is None:
                    hints["timezone"] = tz
                    hints["evidence"].append({"hint": "timezone", "value": tz,
                                              "path": path, "line": line_no, "snippet": snippet})
            m_ft = UNIT_FROM_TO.search(line)
            if m_ft:
                s_raw = m_ft.group(1).strip().rstrip(".,;，。；")
                t_raw = m_ft.group(2).strip().rstrip(".,;，。；")
                if parse_unit(s_raw)["known"] and parse_unit(t_raw)["known"]:
                    src = normalize_unit(s_raw)
                    target_n = normalize_unit(t_raw)
                    if src != target_n:
                        hints["unit_preference"][src] = target_n
                        hints["evidence"].append({"hint": "unit_preference",
                                                  "value": {src: target_n},
                                                  "path": path, "line": line_no, "snippet": snippet})
            m = UNIT_CONVERT_WORDS.search(line)
            if m:
                target = m.group(1).strip().rstrip(".,;，。；")
                # find a source unit earlier in the line
                units_found = re.findall(r"[A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/^*.-]*", line[:m.start()])
                src = None
                for cand in reversed(units_found):
                    cand = cand.strip(".,;，。；")
                    if parse_unit(cand)["known"]:
                        src = normalize_unit(cand)
                        break
                target_n = normalize_unit(target)
                target_known = parse_unit(target)["known"]
                if src and target_known and src != target_n:
                    hints["unit_preference"][src] = target_n
                    hints["evidence"].append({"hint": "unit_preference",
                                              "value": {src: target_n},
                                              "path": path, "line": line_no, "snippet": snippet})
                elif target_known:
                    if hints["default_canonical_unit"] is None:
                        hints["default_canonical_unit"] = target_n
                        hints["evidence"].append({"hint": "default_canonical_unit",
                                                  "value": target_n,
                                                  "path": path, "line": line_no, "snippet": snippet})
    if key_candidates:
        key_candidates.sort(key=lambda c: -c["score"])
        hints["primary_key"] = key_candidates[0]["fields"]
        hints["key_candidates"] = key_candidates[:5]
    return hints


# ---------------------------------------------------------------------------
# file discovery
# ---------------------------------------------------------------------------

def _is_dict_name(name: str) -> bool:
    low = name.lower()
    tokens = ("data_dictionary", "dictionary", "codebook", "data_dict", "data-dictionary",
              "field_spec", "fields_spec", "variable_spec", "variables", "数据字典",
              "字段字典", "字段说明", "字段定义", "字典")
    return any(t in low for t in tokens)


def _is_rules_name(name: str) -> bool:
    low = name.lower()
    tokens = ("qc_rule", "qc-rule", "qc_rules", "qc-rules", "rules", "rule_",
              "constraint", "limits", "qc_check", "quality_rule", "质量规则",
              "质控", "规则")
    return any(t in low for t in tokens)


def _is_workorder_name(name: str) -> bool:
    low = name.lower()
    tokens = ("task", "workorder", "work_order", "instruction", "brief",
              "requirement", "任务", "工单", "要求", "说明")
    return any(t in low for t in tokens)


def _is_case_name(path: Path) -> bool:
    return path.name.lower() == "case.json"


def _is_example_path(rel: str) -> bool:
    low = str(rel).lower()
    return any(tok in low for tok in ("interface-example", "interface_example",
                                      "example", "template", "demo"))


def _header_has_dictionary_attrs(header, filename_hint=False) -> bool:
    return _header_is_dictionary(header, filename_hint=filename_hint)


_DATAISH_KEYS = {
    "id", "sampleid", "recordid", "studyid", "subjectid", "patientid", "metric",
    "analyte", "value", "result", "measurement", "mean", "median", "count", "n",
    "date", "time", "year", "score", "reading", "estimate", "concentration",
    "amount", "data", "rows", "records", "values", "items",
}


def _looks_like_dictionary_obj(obj, filename_hint=False) -> bool:
    if isinstance(obj, dict):
        for k in ("fields", "metrics", "variables", "parameters", "indicators",
                  "data_dictionary", "dictionary", "codebook"):
            if k in obj and isinstance(obj[k], (list, dict)):
                # a data JSON that merely has a "values"/"metrics" list will be
                # caught by the data-ish keys below; explicit field lists are
                # treated as a dictionary
                if k in ("fields", "variables", "parameters", "data_dictionary",
                         "dictionary", "codebook"):
                    return True
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        keys = set()
        for row in obj[:50]:
            keys.update(str(k) for k in row.keys())
        norm_keys = {norm_name(k) for k in keys}
        if norm_keys & _DATAISH_KEYS:
            return False
        if len(obj) > 200:
            return False
        numericish = 0
        for row in obj[:20]:
            for k, v in row.items():
                if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                    numericish += 1
        if numericish >= max(3, len(obj[:20])):
            return False
    if isinstance(obj, dict):
        norm_keys = {norm_name(k) for k in obj.keys()}
        if norm_keys & _DATAISH_KEYS:
            # dictionary-ish containers like "metrics" alone are not enough
            if not any(k in obj for k in ("fields", "data_dictionary",
                                          "dictionary", "codebook", "variables",
                                          "parameters", "indicators")):
                return False
        for container in ("metrics", "data", "rows", "records", "values", "items"):
            val = obj.get(container)
            if isinstance(val, list) and val and all(isinstance(x, dict) for x in val):
                nested_keys = set()
                for row in val[:50]:
                    nested_keys.update(norm_name(k) for k in row.keys())
                if nested_keys & _DATAISH_KEYS:
                    return False
    try:
        md = metadata_from_obj(obj, "probe")
    except Exception:
        return False
    recs = md["records"]
    if not recs:
        return False
    if filename_hint:
        return True
    return any(_has_rule_attr(r["raw"]) for r in recs)


def _detect_decimal_style(row_values) -> str:
    comma_dec = 0
    thousands = 0
    point_dec = 0
    for cell in row_values:
        s = str(cell).strip()
        if not s or len(s) > 40:
            continue
        if re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
            thousands += 1
        elif re.fullmatch(r"[+-]?\d+,\d{1,2}", s):
            comma_dec += 1
        elif re.fullmatch(r"[+-]?\d+,\d{3}", s):
            thousands += 1
        elif re.fullmatch(r"[+-]?\d+,\d{4,}", s):
            comma_dec += 1
        elif re.fullmatch(r"[+-]?\d+\.\d+", s):
            point_dec += 1
        elif re.fullmatch(r"[+-]?\d+\.\d+,\d+", s):
            comma_dec += 1
        elif re.fullmatch(r"[+-]?\d{1,3}(?:\.\d{3})+(?:,\d+)?", s):
            comma_dec += 1
    if comma_dec > thousands and comma_dec > 0:
        return "comma"
    if thousands > comma_dec and thousands > 0:
        return "point"
    if point_dec > 0:
        return "point"
    return "unknown"


def _make_table_id(stem, used):
    base = slugify(stem, "table")
    tid = base
    i = 2
    while tid in used:
        tid = f"{base}_{i}"
        i += 1
    used.add(tid)
    return tid


def discover_inputs(input_dir) -> dict:
    root = Path(input_dir).resolve()
    result = {
        "root": str(root),
        "files": [],
        "case": {"data": {}, "case_id": "unknown", "output_contract": {},
                 "source": None},
        "task_docs": [],
        "workorder_docs": [],
        "metadata_docs": [],
        "data_tables": [],
        "reference_docs": [],
        "interface_examples": [],
        "warnings": [],
        "failed_data_files": [],
        "case_task_text": "",
        "markdown_candidates": [],
    }
    if not root.is_dir():
        result["warnings"].append(f"input dir not found: {root}")
        return result
    used_ids = set()
    all_paths = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        all_paths.append(p)
    parsed_json = {}
    for p in all_paths:
        rel = p.relative_to(root).as_posix()
        size = p.stat().st_size
        try:
            data = p.read_bytes()
        except OSError as exc:
            result["warnings"].append(f"cannot read {rel}: {exc}")
            continue
        digest = sha256_bytes(data)
        entry = {"relpath": rel, "path": p.as_posix(), "name": p.name,
                 "suffix": p.suffix.lower(), "size": size, "sha256": digest,
                 "category": "reference", "encoding": None, "notes": []}
        result["files"].append(entry)
        if size > 30 * 1024 * 1024:
            entry["category"] = "large"
            entry["notes"].append("file larger than 30MB; not parsed")
            result["warnings"].append(f"{rel}: larger than 30MB, skipped parsing")
            continue
        suffix = p.suffix.lower()
        low_name = p.name.lower()
        is_example = _is_example_path(rel)
        force_reference = (rel.lower().startswith("environment/") or
                           low_name in ("resources.yaml", "resources.yml", "resources.json"))
        text = None
        decoded = None
        if suffix in (".json", ".yaml", ".yml", ".csv", ".tsv", ".tab", ".txt",
                      ".md", ".markdown", ".dat", ".jsonl") or suffix == "":
            decoded = decode_bytes(data)
            text = decoded["text"]
            entry["encoding"] = decoded["info"]["encoding"]
            if decoded["info"].get("repaired"):
                entry["notes"].append(f"mojibake repaired: {decoded['info']['repaired']}")
        # ---------------- classification ----------------
        category = None
        if suffix == ".json":
            try:
                obj = json.loads(text, parse_float=Decimal)
                parsed_json[rel] = obj
            except Exception as exc:
                entry["category"] = "reference"
                entry["notes"].append(f"invalid JSON: {exc}")
                result["warnings"].append(f"{rel}: invalid JSON ({exc})")
                continue
            # case file?
            if isinstance(obj, dict) and not is_example and not force_reference and (
                    _is_case_name(p) or ("case_id" in obj and ("output_contract" in obj or "task" in obj))):
                category = "case"
                if _is_case_name(p) or result["case"]["source"] is None:
                    result["case"] = {
                        "data": obj,
                        "case_id": str(obj.get("case_id", "unknown")),
                        "output_contract": obj.get("output_contract") or obj.get("contract") or {},
                        "source": rel,
                    }
                    result["case_task_text"] = str(obj.get("task", "") or "")
                    for key in ("workorder", "work_order", "cleaning_workorder",
                                "instructions", "description"):
                        val = obj.get(key)
                        if isinstance(val, str) and val.strip():
                            result["workorder_docs"].append(
                                {"path": f"{rel}:{key}", "text": val})
                        elif isinstance(val, dict):
                            result["workorder_docs"].append(
                                {"path": f"{rel}:{key}",
                                 "text": json.dumps(val, ensure_ascii=False, default=str)})
                            md = metadata_from_obj(val, f"{rel}:{key}")
                            if md["records"] or md["settings"]:
                                result["metadata_docs"].append({
                                    "path": f"{rel}:{key}", "category": "workorder",
                                    "parser": "json", "records": md["records"],
                                    "settings": md["settings"], "error": None})
                    for key in ("data_dictionary", "dictionary", "field_dictionary",
                                "variable_dictionary", "qc_rules", "quality_rules",
                                "field_rules", "metric_rules", "rules", "variables"):
                        val = obj.get(key)
                        if isinstance(val, (dict, list)):
                            md = metadata_from_obj(val, f"{rel}:{key}")
                            if md["records"] or md["settings"]:
                                result["metadata_docs"].append({
                                    "path": f"{rel}:{key}", "category": "embedded",
                                    "parser": "json", "records": md["records"],
                                    "settings": md["settings"], "error": None})
            elif is_example or force_reference:
                category = "reference"
            elif _is_workorder_name(low_name):
                category = "task"
                md = metadata_from_obj(obj, rel)
                if md["records"] or md["settings"]:
                    result["metadata_docs"].append({
                        "path": rel, "category": "workorder", "parser": "json",
                        "records": md["records"], "settings": md["settings"], "error": None})
            elif _is_dict_name(low_name):
                category = "dictionary"
            elif _is_rules_name(low_name):
                category = "rules"
            elif _looks_like_dictionary_obj(obj, filename_hint=False):
                category = "dictionary"
            else:
                tabs = read_json_tables(obj, _make_table_id(p.stem, used_ids), rel)
                if tabs:
                    category = "data"
                    for t in tabs:
                        t["meta"].update({"encoding": decoded["info"]["encoding"],
                                          "sha256": digest})
                        t["meta"]["parse_notes"] = decoded["info"].get("repairs", [])
                        result["data_tables"].append(t)
                else:
                    category = "reference"
        elif suffix in (".yaml", ".yml"):
            try:
                obj, used = load_yaml(text)
                if is_example or force_reference:
                    category = "reference"
                elif isinstance(obj, dict) and ("case_id" in obj and "output_contract" in obj):
                    category = "case"
                    result["case"] = {"data": obj, "case_id": str(obj.get("case_id", "unknown")),
                                      "output_contract": obj.get("output_contract", {}),
                                      "source": rel}
                elif _is_workorder_name(low_name):
                    category = "task"
                    md = metadata_from_obj(obj, rel)
                    if md["records"] or md["settings"]:
                        result["metadata_docs"].append({
                            "path": rel, "category": "workorder", "parser": "yaml",
                            "records": md["records"], "settings": md["settings"], "error": None})
                elif _is_dict_name(low_name):
                    category = "dictionary"
                elif _is_rules_name(low_name):
                    category = "rules"
                elif _looks_like_dictionary_obj(obj, filename_hint=False):
                    category = "dictionary"
                else:
                    category = "reference"
                    result["reference_docs"].append({
                        "path": rel, "text": text[:2000],
                        "note": f"yaml parsed with {used}"})
            except Exception as exc:
                category = "reference"
                entry["notes"].append(f"yaml parse error: {exc}")
                result["warnings"].append(f"{rel}: YAML parse error ({exc})")
        elif suffix in (".csv", ".tsv", ".tab"):
            delim = detect_delimiter(text, ".tsv" if suffix in (".tsv", ".tab") else ".csv")
            entry["delimiter"] = delim
            first_parsed = parse_delimited(text, delim, "probe", rel)
            header = first_parsed["columns"]
            if is_example or force_reference:
                category = "reference"
            elif _is_workorder_name(low_name) and not _is_dict_name(low_name):
                category = "task"
                md = parse_metadata_text(text, ".csv", rel)
                if md.get("records") or md.get("settings"):
                    result["metadata_docs"].append({
                        "path": rel, "category": "workorder", "parser": "csv",
                        "records": md.get("records", []),
                        "settings": md.get("settings", []), "error": None})
            elif _is_dict_name(low_name):
                category = "dictionary"
            elif _is_rules_name(low_name):
                category = "rules"
            elif _header_has_dictionary_attrs(header, filename_hint=_is_dict_name(low_name)) and not _is_workorder_name(low_name):
                category = "dictionary"
            else:
                category = "data"
            if category == "data":
                t = parse_delimited(text, delim, _make_table_id(p.stem, used_ids), rel)
                rows_flat = [c for r in t["rows"][:500] for c in r]
                meta = {"encoding": decoded["info"]["encoding"], "delimiter": delim,
                        "decimal_style": _detect_decimal_style(rows_flat),
                        "sha256": digest, "raw_rows": len(t["rows"]),
                        "raw_columns": len(t["columns"])}
                if decoded["info"].get("repairs"):
                    meta["encoding_repairs"] = decoded["info"]["repairs"]
                if decoded["info"].get("bom"):
                    meta["bom"] = decoded["info"]["bom"]
                t["meta"] = meta
                t["parse_notes"] = list(t.get("parse_notes", [])) + [
                    f"encoding={decoded['info']['encoding']}",
                    f"delimiter={repr(delim)}",
                ]
                result["data_tables"].append(t)
        elif suffix in (".md", ".markdown", ".txt", ".dat", "") or suffix == ".jsonl":
            if is_example or force_reference:
                category = "reference"
            elif _is_workorder_name(low_name) and not _is_dict_name(low_name):
                category = "task"
            elif _is_dict_name(low_name):
                category = "dictionary"
            elif _is_rules_name(low_name):
                category = "rules"
            else:
                category = "reference"
                if suffix in (".md", ".markdown") and not is_example:
                    try:
                        for ti, mt in enumerate(parse_markdown_tables(text)):
                            if len(mt["header"]) >= 2 and mt["rows"]:
                                result["markdown_candidates"].append({
                                    "source_file": rel, "table_index": ti,
                                    "columns": [clean_header(c) for c in mt["header"]],
                                    "rows": [[str(x) for x in r] for r in mt["rows"]],
                                })
                    except Exception:
                        pass
                # try to parse a delimited table from generic .txt/.dat
                if suffix in (".txt", ".dat"):
                    delim = detect_delimiter(text)
                    probe = parse_delimited(text, delim, "probe", rel)
                    if len(probe["columns"]) >= 2 and len(probe["rows"]) >= 1:
                        if not _header_has_dictionary_attrs(probe["columns"], filename_hint=_is_dict_name(low_name)):
                            category = "data"
                            t = parse_delimited(text, delim, _make_table_id(p.stem, used_ids), rel)
                            rows_flat = [c for r in t["rows"][:500] for c in r]
                            t["meta"] = {"encoding": decoded["info"]["encoding"],
                                         "delimiter": delim,
                                         "decimal_style": _detect_decimal_style(rows_flat),
                                         "sha256": digest}
                            if decoded["info"].get("repairs"):
                                t["meta"]["encoding_repairs"] = decoded["info"]["repairs"]
                            result["data_tables"].append(t)
            if category in ("task", "reference", "dictionary", "rules"):
                # markdown tables in any doc may be a dictionary
                if category in ("task", "reference", "dictionary") and suffix in (".md", ".markdown", ".txt"):
                    try:
                        mt = parse_metadata_text(text, ".md", rel,
                                                 filename_hint=(category == "task"))
                        if mt.get("records"):
                            # attach later
                            entry["_md_meta"] = mt
                    except Exception:
                        pass
        elif suffix == ".xlsx":
            if is_example or force_reference:
                category = "reference"
            elif _is_dict_name(low_name) or _is_rules_name(low_name):
                category = "dictionary" if _is_dict_name(low_name) else "rules"
                try:
                    tabs = read_xlsx_tables(p)
                    for t in tabs:
                        recs = records_from_rows(t["columns"], t["rows"], rel,
                                                 f"xlsx[{(t.get('meta') or {}).get('sheet') or ''}]")
                        recs = [r for r in recs if _has_rule_attr(r["raw"])]
                        for r in recs:
                            r["kind"] = "auto"
                        if recs:
                            result["metadata_docs"].append({
                                "path": rel, "category": category, "parser": "xlsx",
                                "records": recs, "settings": [], "error": None})
                except Exception as exc:
                    category = "reference"
                    result["warnings"].append(f"{rel}: xlsx metadata read failed ({exc})")
            else:
                category = "data"
            if not is_example and category == "data":
                try:
                    tabs = read_xlsx_tables(p)
                    for i, t in enumerate(tabs):
                        t["id"] = _make_table_id(f"{p.stem}_{t['meta'].get('sheet') or i + 1}", used_ids)
                        t["source_file"] = rel
                        t["meta"]["encoding"] = "xlsx"
                        t["meta"]["sha256"] = digest
                        result["data_tables"].append(t)
                except Exception as exc:
                    category = "reference"
                    result["failed_data_files"].append({"path": rel, "error": str(exc)})
                    result["warnings"].append(f"{rel}: xlsx read failed ({exc})")
        elif suffix == ".xls":
            category = "reference"
            result["warnings"].append(f"{rel}: legacy .xls is not supported; convert to .xlsx or CSV")
        elif suffix in (".pdf", ".docx", ".doc", ".pptx", ".png", ".jpg", ".jpeg",
                        ".gif", ".zip", ".gz", ".bin", ".rds", ".parquet", ".feather"):
            category = "reference"
            entry["notes"].append("binary/reference material; not used as data")
        else:
            category = "reference"
        entry["category"] = category
        # ------ handle classifications ------
        if category == "dictionary":
            if suffix == ".xlsx":
                pass
            else:
                try:
                    md = parse_metadata_text(text, suffix if suffix else ".txt", rel)
                    result["metadata_docs"].append({
                        "path": rel, "category": "dictionary", "parser": md.get("parser"),
                        "records": md.get("records", []), "settings": md.get("settings", []),
                        "error": md.get("error")})
                    for r in md.get("records", []):
                        r["kind"] = r.get("kind") or "auto"
                except Exception as exc:
                    result["warnings"].append(f"{rel}: dictionary parse failed ({exc})")
        elif category == "rules":
            if suffix == ".xlsx":
                pass
            else:
                try:
                    md = parse_metadata_text(text, suffix if suffix else ".txt", rel)
                    result["metadata_docs"].append({
                        "path": rel, "category": "rules", "parser": md.get("parser"),
                        "records": md.get("records", []), "settings": md.get("settings", []),
                        "error": md.get("error")})
                except Exception as exc:
                    result["warnings"].append(f"{rel}: rules parse failed ({exc})")
        elif category == "task":
            result["workorder_docs"].append({"path": rel, "text": text})
            result["task_docs"].append({"path": rel, "text": text})
        elif category == "reference":
            result["reference_docs"].append({"path": rel, "text": (text or "")[:3000],
                                             "note": "reference"})
        # markdown dictionary tables from task/reference docs
        if entry.get("_md_meta") and entry.get("_md_meta", {}).get("records"):
            result["metadata_docs"].append({
                "path": rel, "category": "dictionary_md", "parser": "markdown",
                "records": entry["_md_meta"].get("records", []),
                "settings": entry["_md_meta"].get("settings", []), "error": None})
        if entry.get("_md_meta"):
            entry.pop("_md_meta", None)
        # JSON reference interface examples
        if suffix == ".json" and rel in parsed_json and category in ("reference", "case"):
            obj = parsed_json[rel]
            if isinstance(obj, dict) and (
                    is_example or "interface" in low_name or "example" in low_name or "template" in low_name):
                result["interface_examples"].append({
                    "path": rel,
                    "keys": sorted(obj.keys())[:40],
                    "output_contract": obj.get("output_contract"),
                    "result_fields": sorted(obj.get("result", {}).keys()) if isinstance(obj.get("result"), dict) else None,
                })
                if isinstance(obj.get("output_contract"), dict) and not result["case"]["output_contract"]:
                    result["case"]["output_contract"] = obj["output_contract"]
                    result["case"]["contract_source"] = rel
        if suffix == ".json" and rel in parsed_json and category == "task":
            obj = parsed_json[rel]
            if isinstance(obj, dict):
                for key in ("task", "workorder", "instructions", "description"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        result["workorder_docs"].append({"path": rel + ":" + key, "text": val})
    # markdown tables in all task docs -> metadata docs
    for d in result["task_docs"]:
        try:
            mt = parse_metadata_text(d["text"], ".md", d["path"], filename_hint=True)
            if mt.get("records"):
                result["metadata_docs"].append({
                    "path": d["path"], "category": "dictionary_md", "parser": "markdown",
                    "records": mt["records"], "settings": mt["settings"], "error": None})
        except Exception:
            pass
    # fallback: if no data tables but reference JSON / markdown looks tabular, use it
    if not result["data_tables"]:
        for r in result["files"]:
            if r["suffix"] == ".json" and r["relpath"] in parsed_json and r["category"] == "reference":
                obj = parsed_json[r["relpath"]]
                tabs = read_json_tables(obj, _make_table_id(Path(r["name"]).stem, used_ids), r["relpath"])
                if tabs:
                    for t in tabs:
                        t["meta"]["fallback_reference"] = True
                        result["data_tables"].append(t)
                        result["warnings"].append(
                            f"no primary data table found; used reference JSON {r['relpath']} as data")
                    r["category"] = "data"
                    break
    if not result["data_tables"] and result.get("markdown_candidates"):
        for cand in result["markdown_candidates"]:
            tid = _make_table_id(f"{Path(cand['source_file']).stem}_{cand['table_index'] + 1}", used_ids)
            result["data_tables"].append({
                "id": tid, "source_file": cand["source_file"],
                "columns": cand["columns"], "rows": cand["rows"],
                "meta": {"encoding": "utf-8", "delimiter": "|", "decimal_style": "unknown",
                         "fallback_reference": True},
                "parse_notes": ["parsed from a markdown pipe table (no primary data table found)"],
            })
        result["warnings"].append(
            "no primary data table found; used markdown table(s) as data")
    # case task text as a doc
    if result["case_task_text"]:
        result["workorder_docs"].append({"path": "case.json:task", "text": result["case_task_text"]})
    # detect duplicate table ids and make them unique across parsed files
    seen_ids = set()
    for t in result["data_tables"]:
        base = t.get("id") or "table"
        tid = base
        i = 2
        while tid in seen_ids:
            tid = f"{base}_{i}"
            i += 1
        seen_ids.add(tid)
        t["id"] = tid
    if not result["data_tables"]:
        result["warnings"].append("no readable data table was found in the input directory")
    if not result["metadata_docs"]:
        result["warnings"].append("no data dictionary / QC rule file was found; rules will be inferred")
    return result


# ---------------------------------------------------------------------------
# rule bundle construction
# ---------------------------------------------------------------------------

def build_rules(discovered: dict, override_doc: dict | None = None) -> dict:
    field_rules = OrderedDict()
    metric_rules = OrderedDict()
    global_cfg = {
        "primary_key_explicit": [], "primary_key_field_flags": [],
        "primary_key_workorder": [], "primary_key_source": None,
        "primary_key_by_table": {},
        "merge_tables": False, "merge_tables_forbidden": False,
        "dedupe": True, "keep_policy": "most_complete",
        "outlier_policy": "flag", "no_imputation": True,
        "imputation_requested": False,
        "unit_conversions": [], "unit_aliases": {}, "column_map": {},
        "table_roles": {}, "missing_codes": [], "timezone": None,
        "output_utc": False, "value_column": None, "metric_column": None,
        "unit_column": None, "value_columns": [], "date_format": None,
        "default_canonical_unit": None, "unit_preference": {},
        "field_canonical_units": {},
    }
    setting_sources = []
    warnings = []

    def apply_doc(doc, override=False):
        for r in doc.get("records", []):
            kind = r.get("kind") or "auto"
            rule = record_to_rule(r["raw"], r.get("origin", doc.get("path", "")),
                                  r.get("path", ""), kind)
            if rule is None:
                continue
            if rule.get("primary_key"):
                global_cfg["primary_key_field_flags"].append(rule["name"])
            targets = []
            if kind in ("field", "auto", "both"):
                targets.append(field_rules)
            if kind in ("metric", "auto", "both"):
                targets.append(metric_rules)
            for target in targets:
                target[rule["key"]] = merge_rule(target.get(rule["key"]), rule)
        for s in doc.get("settings", []):
            key, val = s.get("key"), s.get("value")
            src = f"{doc.get('path', '')}#{s.get('path', '')}"
            setting_sources.append({"key": key, "value": val, "source": src})
            if key == "primary_key":
                vals = coerce_list(val) if not isinstance(val, dict) else val
                if isinstance(vals, dict):
                    global_cfg["primary_key_by_table"] = dict(vals)
                    global_cfg["primary_key_source"] = src
                elif vals:
                    global_cfg["primary_key_explicit"] = list(vals)
                    global_cfg["primary_key_source"] = src
            elif key == "merge_tables":
                b = coerce_bool(val)
                if b is not None:
                    global_cfg["merge_tables"] = b
                    if b is False:
                        global_cfg["merge_tables_forbidden"] = True
            elif key == "dedupe":
                b = coerce_bool(val)
                if b is not None:
                    global_cfg["dedupe"] = b
            elif key == "impute":
                b = coerce_bool(val)
                if b:
                    global_cfg["imputation_requested"] = True
                global_cfg["no_imputation"] = True
            elif key == "no_imputation":
                if val is False:
                    global_cfg["imputation_requested"] = True
                global_cfg["no_imputation"] = True
            elif key == "keep_policy":
                sval = _low_token(val)
                if sval in ("earliest", "first", "最早", "第一条"):
                    global_cfg["keep_policy"] = "earliest"
                elif sval in ("latest", "last", "最新", "最后"):
                    global_cfg["keep_policy"] = "latest"
                else:
                    global_cfg["keep_policy"] = "most_complete"
            elif key == "outlier_policy":
                sval = _low_token(val)
                if sval in ("exclude", "remove", "drop", "剔除", "删除"):
                    global_cfg["outlier_policy"] = "exclude"
                elif sval in ("cap", "clip", "winsorize", "盖帽"):
                    global_cfg["outlier_policy"] = "cap"
                else:
                    global_cfg["outlier_policy"] = "flag"
            elif key == "unit_conversions":
                if isinstance(val, dict):
                    for k, v in val.items():
                        if isinstance(v, dict):
                            item = {"from": k, "to": v.get("to"), "factor": v.get("factor", "1"),
                                    "offset": v.get("offset", "0")}
                        else:
                            item = {"from": k, "to": None, "factor": v, "offset": "0"}
                        global_cfg["unit_conversions"].append(item)
                elif isinstance(val, list):
                    global_cfg["unit_conversions"].extend([v for v in val if isinstance(v, dict)])
            elif key == "unit_aliases":
                if isinstance(val, dict):
                    global_cfg["unit_aliases"].update({str(k): str(v) for k, v in val.items()})
            elif key == "unit_preference":
                if isinstance(val, dict):
                    global_cfg["unit_preference"].update(
                        {normalize_unit(k): normalize_unit(v) for k, v in val.items()})
            elif key == "field_canonical_units":
                if isinstance(val, dict):
                    global_cfg["field_canonical_units"].update(
                        {str(k): str(v) for k, v in val.items()})
            elif key == "column_map":
                if isinstance(val, dict):
                    global_cfg["column_map"].update(val)
            elif key == "table_roles":
                if isinstance(val, dict):
                    global_cfg["table_roles"].update(val)
            elif key == "missing_codes":
                global_cfg["missing_codes"].extend(coerce_list(val))
            elif key == "timezone":
                global_cfg["timezone"] = display_text(val)
            elif key == "value_column":
                global_cfg["value_column"] = display_text(val)
            elif key == "value_columns":
                global_cfg["value_columns"].extend(coerce_list(val))
            elif key == "metric_column":
                global_cfg["metric_column"] = display_text(val)
            elif key == "unit_column":
                global_cfg["unit_column"] = display_text(val)
            elif key == "date_format":
                global_cfg["date_format"] = display_text(val)
            elif key == "default_canonical_unit":
                global_cfg["default_canonical_unit"] = display_text(val)

    for doc in discovered.get("metadata_docs", []):
        apply_doc(doc)
    if override_doc:
        apply_doc(override_doc, override=True)

    # workorder hints
    known_fields = []
    for t in discovered.get("data_tables", []):
        known_fields.extend(t.get("columns", []))
    for rules_map in (field_rules, metric_rules):
        for rule in rules_map.values():
            known_fields.append(rule["name"])
            known_fields.extend(rule.get("aliases", []))
    workorder_texts = discovered.get("workorder_docs", [])
    hints = extract_text_hints(workorder_texts, known_fields)
    global_cfg["workorder_hints"] = hints
    if hints.get("primary_key"):
        global_cfg["primary_key_workorder"] = list(hints["primary_key"])
    if hints.get("merge_tables") is True:
        global_cfg["merge_tables"] = True
    elif hints.get("merge_tables") is False:
        global_cfg["merge_tables"] = False
        global_cfg["merge_tables_forbidden"] = True
    if hints.get("dedupe") is not None:
        global_cfg["dedupe"] = bool(hints["dedupe"])
    if hints.get("keep_policy"):
        global_cfg["keep_policy"] = hints["keep_policy"]
    if hints.get("outlier_policy"):
        # only override the default when the workorder is unambiguous
        global_cfg["outlier_policy"] = hints["outlier_policy"]
    if hints.get("default_canonical_unit") and not global_cfg["default_canonical_unit"]:
        global_cfg["default_canonical_unit"] = hints["default_canonical_unit"]
    if hints.get("unit_preference"):
        global_cfg["unit_preference"].update(hints["unit_preference"])
    if hints.get("timezone") and not global_cfg["timezone"]:
        global_cfg["timezone"] = hints["timezone"]
    if hints.get("output_utc"):
        global_cfg["output_utc"] = True
    if hints.get("date_format") and not global_cfg.get("date_format"):
        global_cfg["date_format"] = hints["date_format"]
    if hints.get("imputation_requested"):
        global_cfg["imputation_requested"] = True
    # resolve explicit keys: override (final explicit) wins; otherwise union
    # dictionary/QC explicit + field flags + workorder hint
    explicit = global_cfg["primary_key_explicit"]
    if isinstance(explicit, list) and explicit:
        final_keys = list(explicit)
    else:
        final_keys = []
        final_keys.extend(global_cfg["primary_key_field_flags"])
        final_keys.extend(global_cfg["primary_key_workorder"])
    if global_cfg.get("primary_key_by_table"):
        # table-specific keys are resolved per table in the pipeline
        if not final_keys:
            final_keys = []
    # if override supplied a primary key, use only that (apply_doc put it in explicit)
    if override_doc is not None and override_doc.get("settings"):
        override_keys = [s for s in override_doc["settings"] if s.get("key") == "primary_key"]
        if override_keys:
            raw_val = override_keys[-1].get("value")
            if isinstance(raw_val, dict):
                global_cfg["primary_key_by_table"] = dict(raw_val)
                final_keys = []
            else:
                vals = coerce_list(raw_val)
                if vals:
                    final_keys = vals
                    global_cfg["primary_key_by_table"] = {}
    # de-duplicate preserving order, refuse obvious non-column words
    seen = []
    for k in final_keys:
        if k and k not in seen:
            seen.append(k)
    global_cfg["primary_key"] = seen

    # alias map for units
    unit_alias_map = {}
    for k, v in global_cfg["unit_aliases"].items():
        unit_alias_map[normalize_unit(k)] = normalize_unit(v)

    rules_bundle = {
        "schema_version": SCHEMA_VERSION,
        "engine_version": VERSION,
        "field_rules": field_rules,
        "metric_rules": metric_rules,
        "global": global_cfg,
        "setting_sources": setting_sources,
        "workorder_hints": hints,
        "metadata_sources": [
            {"path": d.get("path"), "category": d.get("category"),
             "parser": d.get("parser"),
             "records": len(d.get("records", [])),
             "settings": len(d.get("settings", [])),
             "error": d.get("error")}
            for d in discovered.get("metadata_docs", [])
        ] + ([{"path": override_doc.get("path", "overrides"), "category": "override",
               "records": len(override_doc.get("records", [])),
               "settings": len(override_doc.get("settings", []))}] if override_doc else []),
        "warnings": warnings,
    }
    return rules_bundle


# ---------------------------------------------------------------------------
# rule lookup helpers
# ---------------------------------------------------------------------------

def find_rule(rules_map: dict, candidates, fuzzy=True) -> dict | None:
    """Match a column header against field/metric rules (exact, alias, token prefix)."""
    if not rules_map:
        return None
    cands = [norm_name(c) for c in candidates if c]
    for c in cands:
        if c in rules_map:
            return rules_map[c]
    # aliases
    for c in cands:
        if not c:
            continue
        for rule in rules_map.values():
            if c in [norm_name(a) for a in rule.get("aliases", [])]:
                return rule
    if not fuzzy:
        return None
    # token-boundary prefix/suffix, choose the longest matching rule key
    best = None
    for c in cands:
        if not c:
            continue
        c_tokens = c.split("_")
        for key, rule in rules_map.items():
            if not key:
                continue
            k_tokens = key.split("_")
            n = min(len(c_tokens), len(k_tokens))
            same = True
            for i in range(n):
                if c_tokens[i] != k_tokens[i]:
                    same = False
                    break
            if same and n >= 1:
                if len(key) >= 3 and (len(c) <= len(key) + 12):
                    if best is None or len(key) > len(best[0]):
                        best = (key, rule)
    return best[1] if best else None


def resolve_for_table(value, table_id: str, source_file: str):
    """Pick a table-specific entry from a dict setting."""
    if not isinstance(value, dict):
        return value
    cands = [table_id, source_file, Path(source_file).stem, Path(source_file).name, "*", "default"]
    for c in cands:
        if c and c in value:
            return value[c]
    for k, v in value.items():
        if norm_name(k) in {norm_name(table_id), norm_name(Path(source_file).stem)}:
            return v
    return None


def normalize_override(obj, origin="rules_override") -> dict:
    md = metadata_from_obj(obj, origin)
    # treat override records without an explicit kind as both field and metric
    for r in md["records"]:
        if not r.get("kind"):
            r["kind"] = "auto"
    return {"path": origin, "category": "override", "parser": "json",
            "records": md["records"], "settings": md["settings"], "error": None}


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

    # attribute mapping
    chk("attr canonical unit", canon_attr("Canonical Unit") == "canonical_unit")
    chk("attr valid min", canon_attr("物理下限") == "valid_min")
    chk("attr primary key", canon_attr("primary_key") is True or canon_attr("primary_key") == "primary_key")
    chk("range dash", parse_range("0-14") == (Decimal("0"), Decimal("14")), parse_range("0-14"))
    chk("range unicode minus", parse_range("−10 to 50") == (Decimal("-10"), Decimal("50")))
    chk("range list", parse_range([0, 100]) == (Decimal("0"), Decimal("100")))
    chk("range operator", parse_range(">=0") == (Decimal("0"), None))
    chk("bool", coerce_bool("是") is True and coerce_bool("false") is False)
    chk("list", coerce_list("a, b；c") == ["a", "b", "c"], coerce_list("a, b；c"))

    obj = {
        "fields": [
            {"name": "sample_id", "type": "string", "primary_key": True},
            {"name": "value", "type": "number", "unit": "mg/L", "canonical_unit": "µg/mL",
             "valid_range": "0-1000", "missing_codes": ["-999", "NA"], "description": "x"},
        ],
        "metrics": {
            "pH": {"unit": "1", "min": 0, "max": 14, "description": "acidity"},
            "temperature": {"unit": "°C", "range": [-89.2, 56.7]},
        },
        "primary_key": ["sample_id", "metric"],
        "merge_tables": True,
        "unit_conversions": [{"from": "mg/L", "to": "g/L", "factor": "0.001"}],
    }
    md = metadata_from_obj(obj, "unit-test")
    names = sorted(r["name"] for r in md["records"])
    chk("metadata records", names == ["pH", "sample_id", "temperature", "value"], names)
    kinds = {r["name"]: r["kind"] for r in md["records"]}
    chk("metadata kinds", kinds.get("pH") == "metric" and kinds.get("sample_id") == "field", kinds)
    n_pk = sum(1 for s in md["settings"] if s["key"] == "primary_key")
    chk("metadata settings", n_pk == 1 and any(s["key"] == "merge_tables" for s in md["settings"]))

    # markdown dictionary
    table = "| field | type | unit | range |\n|---|---|---|---|\n| id | string | | |\n| value | number | mg/L | 0-10 |\n"
    mt = parse_metadata_text(table, ".md", "dict.md")
    chk("markdown dictionary", len(mt["records"]) == 2 and mt["records"][1]["name"] == "value")

    # workorder hints
    fields = ["sample_id", "timestamp", "value", "metric", "pH", "temperature"]
    hints = extract_text_hints([
        {"path": "task.md", "text": "Use `sample_id` and `timestamp` as the primary key. Remove duplicate records. Do not impute missing values. Convert mg/L to µg/mL. All timestamps are Asia/Shanghai; convert to UTC. Outliers should be flagged, not removed. Keep the most complete record."}
    ], fields)
    chk("hint key", hints["primary_key"] == ["sample_id", "timestamp"], hints["primary_key"])
    chk("hint dedupe", hints["dedupe"] is True)
    chk("hint no impute", hints["no_imputation"] is True)
    chk("hint unit pref", hints["unit_preference"].get("mg/L") == "µg/mL", hints["unit_preference"])
    chk("hint tz", hints["timezone"] == "Asia/Shanghai", hints["timezone"])
    chk("hint utc", hints["output_utc"] is True)
    chk("hint outlier flag", hints["outlier_policy"] == "flag", hints["outlier_policy"])
    chk("hint keep policy", hints["keep_policy"] == "most_complete")

    # Chinese workorder
    hints2 = extract_text_hints([
        {"path": "工单.md", "text": "按样品编号和时间戳去重。合并所有表。缺失值不得填补。异常值剔除。"}
    ], ["样品编号", "时间戳", "数值", "指标"])
    chk("hint cn key", hints2["primary_key"] == ["样品编号", "时间戳"], hints2["primary_key"])
    chk("hint cn merge", hints2["merge_tables"] is True)
    chk("hint cn outlier", hints2["outlier_policy"] == "exclude", hints2["outlier_policy"])

    # self-made discovery
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "case.json").write_text(json.dumps({
            "case_id": "selftest", "task": "clean",
            "output_contract": {"cleaned_tables": {"type": "array"},
                                "status": {"type": "string"}}}), encoding="utf-8")
        (root / "task.md").write_text("Use `sample_id` as primary key. Do not impute.", encoding="utf-8")
        (root / "data_dictionary.json").write_text(json.dumps({
            "fields": [{"name": "sample_id", "type": "string", "primary_key": True},
                       {"name": "value", "type": "number", "unit": "mg/L", "range": [0, 100]}]},
            ensure_ascii=False), encoding="utf-8")
        (root / "data.csv").write_text("sample_id,value\nS1,5\nS2,7\n", encoding="utf-8")
        d = discover_inputs(root)
        chk("discover case", d["case"]["case_id"] == "selftest")
        chk("discover dict", len(d["metadata_docs"]) >= 1 and len(d["metadata_docs"][0]["records"]) == 2)
        chk("discover data", len(d["data_tables"]) == 1 and d["data_tables"][0]["columns"] == ["sample_id", "value"])
        rules = build_rules(d)
        chk("build rules fields", "value" in rules["field_rules"] and
            rules["field_rules"]["value"]["valid_max"] == Decimal("100"))
        chk("build rules key", rules["global"]["primary_key"] == ["sample_id"],
            rules["global"]["primary_key"])

    print(f"\nself-test: {len(fails)} failure(s)")
    for f in fails:
        print(" -", f)
    return 1 if fails else 0


def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(description="Input discovery and rule parsing for research data cleaning.")
    ap.add_argument("--self-test", action="store_true", help="run built-in tests and exit")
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

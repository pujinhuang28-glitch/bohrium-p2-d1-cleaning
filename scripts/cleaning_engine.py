#!/usr/bin/env python3
"""cleaning_engine.py - core utilities for the scientific-data cleaning skill.

Standard library only (PyYAML is used when present, with a built-in fallback).
The module is intentionally dependency-free so the Skill runs in a bare Python
container.  It provides:

  * encoding detection / mojibake repair
  * delimiter + CSV/TSV parsing, minimal XLSX/JSON readers
  * exact Decimal numeric parsing (decimal comma, thousands, scientific, units)
  * ISO-8601 date/datetime parsing with timezone handling
  * a dimensional unit parser / converter (exact powers of ten where possible)
  * a small YAML subset parser

Run ``python cleaning_engine.py --self-test`` to exercise the primitives.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import platform
import re
import sys
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
import xml.etree.ElementTree as ET

try:  # optional, stdlib since 3.9; may lack tzdata on Windows
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

VERSION = "1.0.0"
SCHEMA_VERSION = "1.0"


def configure_stdio() -> None:
    """Avoid UnicodeEncodeError on GBK consoles (Windows) in CLI scripts."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

MISSING_STATUSES = {
    "missing_entry", "not_measured", "below_lod", "invalid", "unit_mismatch",
    "outlier_excluded",
}
OBSERVED_STATUSES = {"present", "true_zero", "above_limit"}
OTHER_STATUSES = {"not_applicable"}

# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json_file(path: Path | str):
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def json_default(obj):
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, set):
        return sorted(obj)
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    raise TypeError(f"not JSON serializable: {type(obj)!r}")


def write_json(path: Path | str, obj) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, indent=2, default=json_default)
    p.write_text(text + "\n", encoding="utf-8")


def write_text(path: Path | str, text: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def rel_posix(path: Path | str, root: Path | str) -> str:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except Exception:
        return Path(path).as_posix()


def display_text(value) -> str:
    """Trim + NFC; used for display strings (case is preserved)."""
    if value is None:
        return ""
    s = str(value)
    s = unicodedata.normalize("NFC", s)
    s = s.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return s.strip()


def norm_name(value) -> str:
    """Normalise a field/column/metric name for matching."""
    if value is None:
        return ""
    s = unicodedata.normalize("NFKC", str(value)).strip().lower()
    s = s.replace("µ", "u").replace("μ", "u")
    s = re.sub(r"[\s\-/\.]+", "_", s)
    s = re.sub(r"[^0-9a-z_\u4e00-\u9fff]+", "", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s


def clean_header(value) -> str:
    if value is None:
        return ""
    s = unicodedata.normalize("NFC", str(value))
    s = s.replace("\ufeff", "").replace("\u00a0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def slugify(value: str, fallback: str = "table") -> str:
    s = unicodedata.normalize("NFKC", str(value or "")).strip()
    s = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", s)
    s = s.strip("._-")
    return s[:80] or fallback


def safe_decimal(value):
    try:
        if isinstance(value, Decimal):
            return value
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return None
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def dec_str(value: Decimal) -> str:
    if value is None:
        return ""
    s = format(value, "f")
    if s in ("-0", "-0.0", "-0.00"):
        s = s[1:]
    return s


def round_float(value, nd=6):
    try:
        return round(float(value), nd)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# encoding detection and mojibake repair
# ---------------------------------------------------------------------------

_MOJIBAKE_MARKERS = [
    "Ã", "Â", "â€", "ï»¿", "ðŸ", "Ã©", "Ã¨", "Ã¼", "Ã¶", "Ã¤", "ÃŸ",
    "æ•°", "æ•", "å¤", "ç”", "ä¸", "ã€", "åœ", "Â·", "Â°", "Âµ",
    "â€“", "â€”", "â€œ", "â€\x9d", "â€˜", "â€™",
]


def _mojibake_score(text: str) -> int:
    score = 0
    for m in _MOJIBAKE_MARKERS:
        score += text.count(m) * 2
    score += len(re.findall(r"[\x80-\x9f]", text))
    return score


def _repair_mojibake_once(text: str):
    """Try the usual 'UTF-8 bytes decoded as cp1252/latin-1' round trips."""
    old = _mojibake_score(text)
    if old == 0:
        return None, None
    best = None
    for enc in ("cp1252", "latin-1"):
        try:
            raw = text.encode(enc, errors="strict")
        except Exception:
            continue
        for target in ("utf-8", "gb18030"):
            try:
                cand = raw.decode(target, errors="strict")
            except Exception:
                continue
            new = _mojibake_score(cand)
            if new < old and (best is None or new < best[1]):
                best = (cand, new, f"{enc}->{target}")
    if best:
        return best[0], best[2]
    return None, None


def repair_mojibake_text(text: str):
    """Repair a single string that looks like UTF-8 mis-decoded as cp1252/latin-1."""
    if not text:
        return text, None
    if _mojibake_score(text) == 0:
        return text, None
    repaired, how = _repair_mojibake_once(text)
    if repaired is not None:
        return repaired, how
    return text, None


def decode_bytes(data: bytes) -> dict:
    """Decode bytes, detecting BOM/encoding, then repair mojibake if needed."""
    info = {"encoding": "utf-8", "bom": None, "repaired": None,
            "repairs": [], "warnings": []}
    text = None
    if data.startswith(b"\xef\xbb\xbf"):
        info["bom"] = "utf-8"
        info["encoding"] = "utf-8+bom"
        text = data.decode("utf-8-sig", errors="replace")
    elif data.startswith(b"\xff\xfe\x00\x00") or data.startswith(b"\x00\x00\xfe\xff"):
        info["bom"] = "utf-32"
        info["encoding"] = "utf-32"
        try:
            text = data.decode("utf-32")
        except Exception:
            text = data.decode("utf-32", errors="replace")
    elif data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        info["bom"] = "utf-16"
        info["encoding"] = "utf-16"
        try:
            text = data.decode("utf-16")
        except Exception:
            text = data.decode("utf-16", errors="replace")
    else:
        # BOM-less UTF-16 is common in instrument exports.
        sample = data[:4000]
        if len(sample) >= 4:
            even_zero = sum(1 for b in sample[0::2] if b == 0)
            odd_zero = sum(1 for b in sample[1::2] if b == 0)
            half = max(1, len(sample) // 2)
            if even_zero > half * 0.3:
                try:
                    text = data.decode("utf-16-le")
                    info["encoding"] = "utf-16-le"
                except Exception:
                    text = None
            elif odd_zero > half * 0.3:
                try:
                    text = data.decode("utf-16-be")
                    info["encoding"] = "utf-16-be"
                except Exception:
                    text = None
        if text is None:
            for enc in ("utf-8", "gb18030", "cp1252", "latin-1"):
                try:
                    text = data.decode(enc)
                    info["encoding"] = enc
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                text = data.decode("utf-8", errors="replace")
                info["encoding"] = "utf-8 (replace)"
                info["warnings"].append("input was not valid UTF-8; replacement characters inserted")
    # mojibake repair (text-level)
    repaired, how = _repair_mojibake_once(text)
    if repaired is not None:
        info["repaired"] = how
        info["repairs"].append({"kind": "mojibake", "how": how,
                                "before_score": _mojibake_score(text),
                                "after_score": _mojibake_score(repaired)})
        text = repaired
    return {"text": text, "info": info}


# ---------------------------------------------------------------------------
# delimited / JSON / XLSX tables
# ---------------------------------------------------------------------------

def _count_outside_quotes(line: str, delim: str) -> int:
    n = 0
    in_q = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            if in_q and i + 1 < len(line) and line[i + 1] == '"':
                i += 1
            else:
                in_q = not in_q
        elif ch == delim and not in_q:
            n += 1
        i += 1
    return n


def detect_delimiter(text: str, suffix: str = "") -> str:
    """Pick the delimiter that yields the most consistent, multi-column table."""
    lines = [ln for ln in text.splitlines() if ln.strip()][:60]
    if not lines:
        return ","
    if suffix.lower() == ".tsv" and any("\t" in ln for ln in lines):
        return "\t"
    best = (0.0, ",", 1)
    for cand in (",", "\t", ";", "|"):
        counts = [_count_outside_quotes(ln, cand) for ln in lines]
        nz = [c for c in counts if c > 0]
        if not nz:
            continue
        coverage = len(nz) / len(counts)
        mode_count, mode_freq = Counter(counts).most_common(1)[0]
        mode_frac = mode_freq / len(counts)
        # prefer delimiter present on most lines, consistent count, more columns
        score = coverage * 0.55 + mode_frac * 0.35 + min(mode_count, 20) * 0.01
        if coverage >= 0.5 and score > best[0]:
            best = (score, cand, mode_count)
    return best[1]


def _is_footer_row(cells) -> bool:
    nonempty = [c for c in cells if str(c).strip()]
    if len(nonempty) != 1:
        return False
    s = str(nonempty[0]).strip()
    if len(s) > 400:
        return True
    if re.match(r"^(note|notes|source|sources|abbrev|abbreviation|remark|remarks|"
                r"注|注释|来源|说明|备注|数据来源|#)\b", s, re.I) or \
            re.match(r"^(注|来源|说明|备注)[:：]", s):
        return True
    # long prose-like trailing line in a multi-column table is a footnote
    if len(s) > 40 and re.search(r"[A-Za-z\u4e00-\u9fff]", s) and " " in s and \
            not re.fullmatch(r"[A-Za-z0-9_.\-]+", s):
        return True
    return False


def _effective_length(cells) -> int:
    k = len(cells)
    while k > 0 and not str(cells[k - 1]).strip():
        k -= 1
    return k


def parse_delimited(text: str, delimiter: str, table_id: str,
                    source_file: str, meta: dict | None = None) -> dict:
    """Parse a delimited text into a raw table dict.

    Rows are kept as raw strings; blank lines, preamble title lines, repeated
    header rows and obvious footer notes are skipped and recorded.  Column
    counts are made rectangular with notes.
    """
    meta = dict(meta or {})
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = []
    blank_lines = 0
    footer_rows = []
    comment_rows = 0
    try:
        for raw in reader:
            if not raw or all(not str(c).strip() for c in raw):
                blank_lines += 1
                continue
            first = str(raw[0]).strip() if raw else ""
            if first.startswith("#") or first.startswith("//"):
                comment_rows += 1
                continue
            rows.append([str(c) for c in raw])
    except csv.Error as exc:
        meta.setdefault("warnings", []).append(f"csv parse error: {exc}")
    # drop footer notes at the end of the table
    while rows and _is_footer_row(rows[-1]):
        footer_rows.append(rows.pop())
    if not rows:
        return {"id": table_id, "source_file": source_file, "columns": [],
                "rows": [], "meta": meta, "parse_notes": []}
    preamble = []
    # skip an Excel-style "sep=;" directive line
    if len(rows) > 1 and _effective_length(rows[0]) == 1 and \
            str(rows[0][0]).strip().lower().startswith("sep="):
        preamble.append(rows.pop(0))
    # preamble/title lines before the real header: the header usually has the
    # modal width of the following rows
    if len(rows) > 2:
        widths = [_effective_length(r) for r in rows[:50]]
        target_width = max(2, Counter(widths).most_common(1)[0][0])
        found = False
        for i, r in enumerate(rows[:20]):
            if _effective_length(r) >= target_width:
                if i > 0:
                    preamble.extend(rows[:i])
                    rows = rows[i:]
                found = True
                break
        if not found:
            pass
    header_raw = rows[0]
    header = [clean_header(c) for c in header_raw]
    # drop repeated header rows in the body (page concatenations)
    body = rows[1:]
    repeated_headers = 0
    header_clean = [str(c).strip() for c in header_raw]
    data_rows = []
    for r in body:
        if len(r) >= len(header_clean) and [str(c).strip() for c in r[:len(header_clean)]] == header_clean:
            repeated_headers += 1
            continue
        data_rows.append(r)
    # strip trailing empty header columns when every row has them
    while header and header[-1] == "" and data_rows and all(
            len(r) >= len(header) and not str(r[len(header) - 1]).strip() for r in data_rows):
        header.pop()
        data_rows = [r[:len(header)] for r in data_rows]
    notes = []
    if blank_lines:
        notes.append(f"skipped {blank_lines} blank line(s)")
    if comment_rows:
        notes.append(f"skipped {comment_rows} comment line(s)")
    if preamble:
        notes.append(f"skipped {len(preamble)} preamble/title line(s) before header")
    if repeated_headers:
        notes.append(f"skipped {repeated_headers} repeated header row(s)")
    if footer_rows:
        notes.append(f"skipped {len(footer_rows)} trailing footer note row(s)")
    max_cols = max([len(header)] + [len(r) for r in data_rows])
    if len(header) < max_cols:
        for i in range(len(header), max_cols):
            header.append(f"column_{i + 1}")
        notes.append(f"rows had up to {max_cols} fields; header extended with column_N")
    # duplicate / empty headers
    seen = Counter()
    final_header = []
    for i, h in enumerate(header):
        h = h or f"column_{i + 1}"
        seen[h] += 1
        if seen[h] > 1:
            h2 = f"{h}__{seen[h]}"
            notes.append(f"duplicate header {h!r} renamed to {h2!r}")
            h = h2
        final_header.append(h)
    clean_rows = []
    ragged = 0
    for r in data_rows:
        if len(r) < len(final_header):
            r = r + [""] * (len(final_header) - len(r))
            ragged += 1
        elif len(r) > len(final_header):
            r = r[:len(final_header)]
            ragged += 1
        clean_rows.append(r)
    if ragged:
        notes.append(f"{ragged} row(s) padded/truncated to header width")
    if len(rows) <= 1:
        notes.append("no data rows after header")
    meta["header"] = final_header
    return {"id": table_id, "source_file": source_file, "columns": final_header,
            "rows": clean_rows, "meta": meta, "parse_notes": notes,
            "blank_lines": blank_lines, "footer_rows": len(footer_rows)}


def _col_letters_to_index(ref: str) -> int:
    m = re.match(r"([A-Za-z]+)", ref or "")
    if not m:
        return 0
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


_EXCEL_EPOCH = datetime(1899, 12, 30)


def _excel_serial_to_iso(serial: str, date1904: bool = False) -> str:
    try:
        v = float(serial)
    except Exception:
        return serial
    base = datetime(1904, 1, 1) if date1904 else _EXCEL_EPOCH
    dt = base + timedelta(days=v)
    if abs(v - int(v)) < 1e-9:
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def read_xlsx_tables(path: Path, table_id: str = None) -> list[dict]:
    """Read sheets from an .xlsx using only zipfile + ElementTree."""
    path = Path(path)
    tables = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:
        raise ValueError(f"cannot open xlsx: {exc}") from exc
    with zf:
        names = set(zf.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in root.findall("a:si", ns):
                text = "".join(t.text or "" for t in si.iter() if t.tag.endswith("}t"))
                shared.append(text)
        # styles: detect date formats
        date_styles = set()
        if "xl/styles.xml" in names:
            try:
                sroot = ET.fromstring(zf.read("xl/styles.xml"))
                ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                custom = {}
                for nf in sroot.findall("a:numFmts/a:numFmt", ns):
                    custom[nf.get("numFmtId")] = nf.get("formatCode", "")
                cellxfs = sroot.find("a:cellXfs", ns)
                if cellxfs is not None:
                    for i, xf in enumerate(cellxfs.findall("a:xf", ns)):
                        fid = xf.get("numFmtId", "0")
                        code = custom.get(fid, "")
                        if fid in {str(x) for x in list(range(14, 23)) + [45, 46, 47]} or (
                                code and re.search(r"[ymdhs]", code, re.I)):
                            date_styles.add(str(i))
            except Exception:
                pass
        # workbook sheet list
        sheet_names = []
        if "xl/workbook.xml" in names:
            try:
                wb = ET.fromstring(zf.read("xl/workbook.xml"))
                ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
                      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
                for sh in wb.findall("a:sheets/a:sheet", ns):
                    sheet_names.append((sh.get("name"), sh.get("sheetId")))
            except Exception:
                pass
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            try:
                rr = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rr:
                    rels[rel.get("Id")] = rel.get("Target")
            except Exception:
                pass
        sheet_paths = [n for n in sorted(names) if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
        for idx, sp in enumerate(sheet_paths, 1):
            try:
                root = ET.fromstring(zf.read(sp))
            except Exception:
                continue
            ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            matrix = []
            maxcol = 0
            for row in root.findall("a:sheetData/a:row", ns):
                cells = {}
                for c in row.findall("a:c", ns):
                    ref = c.get("r", "")
                    ci = _col_letters_to_index(ref)
                    ctype = c.get("t")
                    val = ""
                    v = c.find("a:v", ns)
                    if ctype == "inlineStr":
                        is_el = c.find("a:is", ns)
                        if is_el is not None:
                            val = "".join(t.text or "" for t in is_el.iter()
                                          if t.tag.endswith("}t"))
                    elif v is not None:
                        val = v.text or ""
                        if ctype == "s":
                            try:
                                val = shared[int(val)]
                            except Exception:
                                pass
                        elif ctype == "b":
                            val = "TRUE" if val == "1" else "FALSE"
                        elif ctype == "e":
                            val = ""
                        elif ctype in (None, "n"):
                            if c.get("s") and str(c.get("s")) in date_styles:
                                val = _excel_serial_to_iso(val)
                    cells[ci] = str(val)
                    maxcol = max(maxcol, ci + 1)
                matrix.append([cells.get(i, "") for i in range(maxcol)])
            # pad rows
            for r in matrix:
                if len(r) < maxcol:
                    r.extend([""] * (maxcol - len(r)))
            if not matrix:
                continue
            header = [clean_header(x) for x in matrix[0]]
            data = matrix[1:]
            if not any(h for h in header):
                continue  # empty sheet
            # trim trailing empty columns
            while header and header[-1] == "" and all(
                    len(r) >= len(header) and not r[len(header) - 1].strip() for r in data):
                header.pop()
                data = [r[:len(header)] for r in data]
            sheet_name = None
            if idx <= len(sheet_names):
                sheet_name = sheet_names[idx - 1][0]
            tid = table_id or path.stem
            if sheet_name:
                tid = f"{tid}_{sheet_name}"
            tables.append({"id": slugify(tid),
                           "source_file": path.name, "columns": header,
                           "rows": data,
                           "meta": {"sheet": sheet_name, "encoding": "xlsx"},
                           "parse_notes": []})
    return tables


def read_json_tables(obj, table_id: str, source_file: str) -> list[dict]:
    """Turn JSON tabular data (list of objects / dict of columns) into tables."""
    tables = []

    def to_str(v):
        if v is None:
            return ""
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False, default=str)
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        return str(v)

    def from_records(records, name):
        cols = []
        for rec in records:
            if isinstance(rec, dict):
                for k in rec.keys():
                    if k not in cols:
                        cols.append(k)
        if not cols:
            return None
        rows = [[to_str(rec.get(c)) if isinstance(rec, dict) else "" for c in cols]
                for rec in records]
        return {"id": slugify(f"{table_id}_{name}" if name else table_id),
                "source_file": source_file, "columns": cols, "rows": rows,
                "meta": {"json": True}, "parse_notes": []}

    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        t = from_records(obj, "")
        if t:
            tables.append(t)
        return tables
    if isinstance(obj, dict):
        for key in ("data", "rows", "records", "values", "items"):
            val = obj.get(key)
            if isinstance(val, list) and (not val or isinstance(val[0], dict)):
                t = from_records(val, "")
                if t:
                    tables.append(t)
                    return tables
        # dict of columns
        lists = {k: v for k, v in obj.items() if isinstance(v, list)}
        if lists and len(lists) == len([k for k in obj if not str(k).startswith("_")]):
            n = max(len(v) for v in lists.values())
            cols = list(lists.keys())
            rows = [[to_str(lists[c][i]) if i < len(lists[c]) else "" for c in cols]
                    for i in range(n)]
            tables.append({"id": slugify(table_id), "source_file": source_file,
                           "columns": cols, "rows": rows,
                           "meta": {"json": True}, "parse_notes": []})
    return tables


# ---------------------------------------------------------------------------
# YAML subset parser (fallback; PyYAML is used when available)
# ---------------------------------------------------------------------------

def _strip_yaml_comment(line: str) -> str:
    out = []
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            out.append(ch)
            if ch == quote:
                if quote == "'" and i + 1 < len(line) and line[i + 1] == "'":
                    out.append(line[i + 1])
                    i += 2
                    continue
                quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
                out.append(ch)
            elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
                break
            else:
                out.append(ch)
        i += 1
    return "".join(out).rstrip()


def _yaml_scalar(s: str):
    s = s.strip()
    if s == "":
        return None
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t")
        return inner
    low = s.lower()
    if low in ("null", "~", "none"):
        return None
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_yaml_scalar(x) for x in _split_inline(inner)]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        out = {}
        if inner:
            for part in _split_inline(inner):
                if ":" in part:
                    k, v = part.split(":", 1)
                    out[_yaml_scalar(k.strip())] = _yaml_scalar(v.strip())
        return out
    if re.fullmatch(r"[+-]?\d+", s):
        try:
            return int(s)
        except Exception:
            return s
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?", s):
        try:
            return float(s)
        except Exception:
            return s
    return s


def _split_inline(s: str) -> list[str]:
    parts = []
    cur = []
    quote = None
    depth = 0
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch in "[{":
            depth += 1
            cur.append(ch)
        elif ch in "]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur or parts:
        parts.append("".join(cur).strip())
    return [p for p in parts if p != ""]


def parse_yaml_subset(text: str):
    """Parse a practical YAML subset (maps, lists, inline scalars)."""
    raw_lines = text.splitlines()
    lines = []
    for ln in raw_lines:
        ln = _strip_yaml_comment(ln)
        if not ln.strip() or ln.strip() in ("---", "..."):
            continue
        indent = len(ln) - len(ln.lstrip(" "))
        lines.append((indent, ln.strip()))

    def parse_scalar_or_inline(s):
        return _yaml_scalar(s)

    def parse_block(i, indent):
        if i >= len(lines):
            return None, i
        is_list = lines[i][1].startswith("- ") or lines[i][1] == "-"
        if is_list:
            items = []
            while i < len(lines):
                ind, content = lines[i]
                if ind < indent:
                    break
                if ind > indent:
                    # unexpected; skip
                    i += 1
                    continue
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[2:].strip() if content.startswith("- ") else ""
                i += 1
                if rest == "":
                    if i < len(lines) and lines[i][0] > indent:
                        val, i = parse_block(i, lines[i][0])
                        items.append(val)
                    else:
                        items.append(None)
                elif ":" in rest and not rest.startswith(("'", '"', "[", "{")):
                    k, v = rest.split(":", 1)
                    item = {}
                    if v.strip() == "":
                        if i < len(lines) and lines[i][0] > indent:
                            val, i = parse_block(i, lines[i][0])
                            item[k.strip()] = val
                        else:
                            item[k.strip()] = None
                    else:
                        item[k.strip()] = parse_scalar_or_inline(v.strip())
                    # continuation keys of this list item
                    while i < len(lines) and lines[i][0] > indent:
                        ind2, content2 = lines[i]
                        if content2.startswith("- "):
                            break
                        if ":" in content2:
                            k2, v2 = content2.split(":", 1)
                            i += 1
                            if v2.strip() == "":
                                if i < len(lines) and lines[i][0] > ind2:
                                    val2, i = parse_block(i, lines[i][0])
                                    item[k2.strip()] = val2
                                else:
                                    item[k2.strip()] = None
                            else:
                                item[k2.strip()] = parse_scalar_or_inline(v2.strip())
                        else:
                            i += 1
                    items.append(item)
                else:
                    items.append(parse_scalar_or_inline(rest))
            return items, i
        # mapping
        mapping = {}
        while i < len(lines):
            ind, content = lines[i]
            if ind < indent:
                break
            if ind > indent:
                i += 1
                continue
            if content.startswith("- "):
                break
            if ":" not in content:
                i += 1
                continue
            key, rest = content.split(":", 1)
            key = key.strip().strip("'\"")
            rest = rest.strip()
            i += 1
            if rest in ("|", ">", "|-", ">-"):
                # block scalar
                vals = []
                while i < len(lines) and lines[i][0] > indent:
                    vals.append(lines[i][1])
                    i += 1
                mapping[key] = "\n".join(vals) if rest.startswith("|") else " ".join(vals)
            elif rest == "":
                if i < len(lines) and lines[i][0] > indent:
                    val, i = parse_block(i, lines[i][0])
                    mapping[key] = val
                else:
                    mapping[key] = None
            else:
                mapping[key] = parse_scalar_or_inline(rest)
        return mapping, i

    if not lines:
        return {}
    obj, _ = parse_block(0, lines[0][0])
    return obj


def load_yaml(text: str):
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text), "pyyaml"
    except Exception:
        return parse_yaml_subset(text), "builtin"


# ---------------------------------------------------------------------------
# unit parser / converter
# ---------------------------------------------------------------------------

_SUP_MAP = {"⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4", "⁵": "5",
            "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9", "⁺": "+", "⁻": "-"}

# dimension vector keys: g (mass), m (length), s (time), mol, count, Bq, IU, temp
_SIMPLE = {}          # exact token -> (display, dims, scale)
_SIMPLE_LOWER = {}    # lower token -> (display, dims, scale)


def _reg(aliases, display, dims, scale):
    scale = Decimal(str(scale))
    for a in aliases:
        _SIMPLE[a] = (display, dict(dims), scale)
        _SIMPLE_LOWER[a.lower()] = (display, dict(dims), scale)


def _init_units():
    # mass (base g)
    _reg(["g", "gram", "grams", "gm"], "g", {"g": 1}, "1")
    _reg(["kg", "kilogram", "kilograms"], "kg", {"g": 1}, "1e3")
    _reg(["mg", "milligram", "milligrams"], "mg", {"g": 1}, "1e-3")
    _reg(["µg", "μg", "ug", "mcg", "microgram", "micrograms"], "µg", {"g": 1}, "1e-6")
    _reg(["ng", "nanogram", "nanograms"], "ng", {"g": 1}, "1e-9")
    _reg(["pg", "picogram", "picograms"], "pg", {"g": 1}, "1e-12")
    _reg(["fg", "femtogram", "femtograms"], "fg", {"g": 1}, "1e-15")
    _reg(["t", "tonne", "tonnes", "ton", "tons"], "t", {"g": 1}, "1e6")
    _reg(["Da", "dalton", "daltons"], "Da", {"g": 1}, "1.66053906660e-24")
    _reg(["kDa"], "kDa", {"g": 1}, "1.66053906660e-21")
    # length (base m)
    _reg(["m", "meter", "meters", "metre", "metres"], "m", {"m": 1}, "1")
    _reg(["km", "kilometer", "kilometre"], "km", {"m": 1}, "1e3")
    _reg(["dm", "decimeter", "decimetre"], "dm", {"m": 1}, "1e-1")
    _reg(["cm", "centimeter", "centimetre"], "cm", {"m": 1}, "1e-2")
    _reg(["mm", "millimeter", "millimetre"], "mm", {"m": 1}, "1e-3")
    _reg(["µm", "μm", "um", "micron", "microns"], "µm", {"m": 1}, "1e-6")
    _reg(["nm", "nanometer", "nanometre"], "nm", {"m": 1}, "1e-9")
    _reg(["pm", "picometer", "picometre"], "pm", {"m": 1}, "1e-12")
    # volume (base m^3)
    _reg(["L", "l", "liter", "liters", "litre", "litres"], "L", {"m": 3}, "1e-3")
    _reg(["mL", "ml", "milliliter", "millilitre", "milliliters"], "mL", {"m": 3}, "1e-6")
    _reg(["µL", "μL", "uL", "ul", "microliter", "microlitre"], "µL", {"m": 3}, "1e-9")
    _reg(["nL", "nl", "nanoliter"], "nL", {"m": 3}, "1e-12")
    _reg(["dL", "dl", "deciliter", "decilitre"], "dL", {"m": 3}, "1e-4")
    _reg(["cL", "cl", "centiliter"], "cL", {"m": 3}, "1e-5")
    _reg(["m3", "m^3", "m³"], "m³", {"m": 3}, "1")
    _reg(["cm3", "cm^3", "cm³", "cc"], "cm³", {"m": 3}, "1e-6")
    _reg(["mm3", "mm^3", "mm³"], "mm³", {"m": 3}, "1e-9")
    _reg(["dm3", "dm^3", "dm³"], "dm³", {"m": 3}, "1e-3")
    # time (base s)
    _reg(["s", "sec", "second", "seconds"], "s", {"s": 1}, "1")
    _reg(["ms", "millisecond", "milliseconds"], "ms", {"s": 1}, "1e-3")
    _reg(["µs", "μs", "us", "microsecond"], "µs", {"s": 1}, "1e-6")
    _reg(["ns"], "ns", {"s": 1}, "1e-9")
    _reg(["min", "mins", "minute", "minutes"], "min", {"s": 1}, "60")
    _reg(["h", "hr", "hrs", "hour", "hours"], "h", {"s": 1}, "3600")
    _reg(["d", "day", "days"], "d", {"s": 1}, "86400")
    _reg(["wk", "week", "weeks"], "wk", {"s": 1}, "604800")
    _reg(["a", "yr", "y", "year", "years"], "a", {"s": 1}, "31557600")
    # amount (base mol)
    _reg(["mol", "mole", "moles"], "mol", {"mol": 1}, "1")
    _reg(["kmol"], "kmol", {"mol": 1}, "1e3")
    _reg(["mmol"], "mmol", {"mol": 1}, "1e-3")
    _reg(["µmol", "μmol", "umol"], "µmol", {"mol": 1}, "1e-6")
    _reg(["nmol"], "nmol", {"mol": 1}, "1e-9")
    _reg(["pmol"], "pmol", {"mol": 1}, "1e-12")
    # pressure: base g/(m*s^2); 1 Pa = 1000 g/(m*s^2)
    _reg(["Pa", "pascal"], "Pa", {"g": 1, "m": -1, "s": -2}, "1e3")
    _reg(["kPa"], "kPa", {"g": 1, "m": -1, "s": -2}, "1e6")
    _reg(["MPa"], "MPa", {"g": 1, "m": -1, "s": -2}, "1e9")
    _reg(["hPa"], "hPa", {"g": 1, "m": -1, "s": -2}, "1e5")
    _reg(["bar"], "bar", {"g": 1, "m": -1, "s": -2}, "1e8")
    _reg(["mbar"], "mbar", {"g": 1, "m": -1, "s": -2}, "1e5")
    _reg(["atm"], "atm", {"g": 1, "m": -1, "s": -2}, "1.01325e8")
    _reg(["mmHg"], "mmHg", {"g": 1, "m": -1, "s": -2}, "133322.387415")
    _reg(["torr", "Torr"], "torr", {"g": 1, "m": -1, "s": -2}, "133322.368421052631578947368421")
    _reg(["psi"], "psi", {"g": 1, "m": -1, "s": -2}, "6894757.293168")
    # energy: 1 J = 1000 g*m^2/s^2
    _reg(["J", "joule", "joules"], "J", {"g": 1, "m": 2, "s": -2}, "1e3")
    _reg(["kJ"], "kJ", {"g": 1, "m": 2, "s": -2}, "1e6")
    _reg(["MJ"], "MJ", {"g": 1, "m": 2, "s": -2}, "1e9")
    _reg(["cal", "calorie", "calories"], "cal", {"g": 1, "m": 2, "s": -2}, "4184")
    _reg(["kcal"], "kcal", {"g": 1, "m": 2, "s": -2}, "4184000")
    _reg(["Wh"], "Wh", {"g": 1, "m": 2, "s": -2}, "3.6e6")
    _reg(["kWh"], "kWh", {"g": 1, "m": 2, "s": -2}, "3.6e9")
    _reg(["eV"], "eV", {"g": 1, "m": 2, "s": -2}, "1.602176634e-16")
    _reg(["keV"], "keV", {"g": 1, "m": 2, "s": -2}, "1.602176634e-13")
    _reg(["MeV"], "MeV", {"g": 1, "m": 2, "s": -2}, "1.602176634e-10")
    # radioactivity (own dimension)
    _reg(["Bq", "becquerel"], "Bq", {"Bq": 1}, "1")
    _reg(["kBq"], "kBq", {"Bq": 1}, "1e3")
    _reg(["MBq"], "MBq", {"Bq": 1}, "1e6")
    _reg(["GBq"], "GBq", {"Bq": 1}, "1e9")
    _reg(["Ci", "curie"], "Ci", {"Bq": 1}, "3.7e10")
    _reg(["mCi"], "mCi", {"Bq": 1}, "3.7e7")
    _reg(["µCi", "μCi", "uCi"], "µCi", {"Bq": 1}, "3.7e4")
    # dimensionless ratios
    _reg(["%", "percent", "pct"], "%", {}, "1e-2")
    _reg(["‰", "permille"], "‰", {}, "1e-3")
    _reg(["ppm"], "ppm", {}, "1e-6")
    _reg(["ppb"], "ppb", {}, "1e-9")
    _reg(["ppt"], "ppt", {}, "1e-12")
    _reg(["1", "unitless", "dimensionless", "ratio", "-"], "1", {}, "1")
    # molarity (amount/volume)
    _reg(["M", "molar"], "M", {"mol": 1, "m": -3}, "1e3")
    _reg(["mM"], "mM", {"mol": 1, "m": -3}, "1")
    _reg(["µM", "μM", "uM"], "µM", {"mol": 1, "m": -3}, "1e-3")
    _reg(["nM"], "nM", {"mol": 1, "m": -3}, "1e-6")
    _reg(["pM"], "pM", {"mol": 1, "m": -3}, "1e-9")
    # counts
    _reg(["count", "counts", "cells", "cell", "CFU", "cfu", "copies", "copy",
          "particles", "particle", "items", "item", "colonies", "colony"],
         "count", {"count": 1}, "1")
    _reg(["IU", "iu"], "IU", {"IU": 1}, "1")
    _reg(["mIU"], "mIU", {"IU": 1}, "1e-3")
    _reg(["kIU"], "kIU", {"IU": 1}, "1e3")
    _reg(["bp"], "bp", {"bp": 1}, "1")
    _reg(["kb", "kbp"], "kb", {"bp": 1}, "1e3")
    _reg(["Mb", "Mbp"], "Mb", {"bp": 1}, "1e6")
    # turbidity / colour (own dimension, no cross-family conversion)
    _reg(["NTU", "ntu"], "NTU", {"ntu": 1}, "1")
    _reg(["FNU", "fnu"], "FNU", {"fnu": 1}, "1")
    _reg(["JTU", "jtu"], "JTU", {"jtu": 1}, "1")
    # electrical conductivity
    _reg(["S/m"], "S/m", {"S": 1, "m": -1}, "1")
    _reg(["mS/cm"], "mS/cm", {"S": 1, "m": -1}, "1e-1")
    _reg(["µS/cm", "μS/cm", "uS/cm"], "µS/cm", {"S": 1, "m": -1}, "1e-4")
    _reg(["dS/m"], "dS/m", {"S": 1, "m": -1}, "1e-1")
    _reg(["µS/m", "μS/m", "uS/m"], "µS/m", {"S": 1, "m": -1}, "1e-6")


_init_units()

_TEMP_ALIASES = {
    "°C": "°C", "℃": "°C", "c": "°C", "C": "°C", "degc": "°C", "celsius": "°C",
    "°F": "°F", "℉": "°F", "f": "°F", "F": "°F", "degf": "°F", "fahrenheit": "°F",
    "K": "K", "kelvin": "K",
    "°K": "K",
}


def _clean_unit_text(unit: str) -> str:
    if unit is None:
        return ""
    s = unicodedata.normalize("NFKC", str(unit))
    s = s.replace("µ", "µ").replace("μ", "µ").replace("μ", "µ")
    s = "".join(_SUP_MAP.get(ch, ch) for ch in s)
    s = s.replace("−", "-").replace("–", "-").replace("—", "-")
    s = s.replace("·", "*").replace("⋅", "*").replace("×", "*")
    s = s.replace(" per ", "/").replace(" PER ", "/")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace(" / ", "/").replace(" /", "/").replace("/ ", "/")
    return s


def _unit_token_lookup(token: str):
    if token in _SIMPLE:
        return _SIMPLE[token]
    low = token.lower()
    if low in _SIMPLE_LOWER:
        return _SIMPLE_LOWER[low]
    return None


def parse_unit(unit: str) -> dict:
    """Parse a unit expression into dims/scale/display form."""
    raw = unit
    s = _clean_unit_text(unit)
    if s == "" or s.lower() in ("unitless", "dimensionless", "none", "na"):
        s = "1"
    qualifier = ""
    m = re.match(r"^(.*?)\s+as\s+([A-Za-z0-9]+)\s*$", s, re.I)
    if m and m.group(1).strip():
        s = m.group(1).strip()
        qualifier = "as " + m.group(2)
    # temperature single token
    tscan = s.strip()
    if tscan in _TEMP_ALIASES or tscan.lower() in _TEMP_ALIASES:
        disp = _TEMP_ALIASES.get(tscan) or _TEMP_ALIASES.get(tscan.lower())
        return {"raw": raw, "normalized": disp, "known": True,
                "dims": {"temp": 1}, "scale": Decimal(1), "temp": True,
                "qualifier": qualifier}
    # simple token fast path
    tok = _unit_token_lookup(s)
    if tok:
        disp, dims, scale = tok
        if qualifier:
            disp = f"{disp} {qualifier}"
        return {"raw": raw, "normalized": disp, "known": True, "dims": dims,
                "scale": scale, "temp": False, "qualifier": qualifier}
    # compound expression
    parts = s.split("/")
    if len(parts) > 2:
        # e.g. mg/mL/s ; treat subsequent parts as additional denominators
        pass
    dims = {}
    scale = Decimal(1)
    num_terms = []
    den_terms = []

    def add_term(token: str, side: int):
        nonlocal scale
        token = token.strip()
        if token == "":
            return True
        if token == "1":
            return True
        # numeric leading factor (e.g. 100mL, 10^3)
        m10 = re.match(r"^10\s*\^?\s*([+-]?\d+)$", token)
        if m10:
            factor = Decimal(10) ** int(m10.group(1))
            scale *= factor ** side
            return True
        mnum = re.match(r"^(\d+(?:\.\d+)?)(.+)$", token)
        factor = Decimal(1)
        if mnum and not token.startswith(("0", ".")):
            factor = Decimal(mnum.group(1))
            token = mnum.group(2)
        # split unit token + exponent
        m = re.fullmatch(r"([A-Za-zµ°%‰]+)(?:\^?([+-]?\d+))?", token)
        if not m:
            return False
        base, exp_s = m.group(1), m.group(2)
        exp = int(exp_s) if exp_s not in (None, "") else 1
        found = _unit_token_lookup(base)
        if not found:
            return False
        disp, u_dims, u_scale = found
        total_exp = side * exp
        for k, v in u_dims.items():
            dims[k] = dims.get(k, 0) + v * total_exp
        scale *= (factor ** side) * (u_scale ** total_exp)
        target = num_terms if total_exp > 0 else den_terms
        target.append((disp, abs(total_exp)))
        return True

    ok = True
    for idx, part in enumerate(parts):
        side = 1 if idx == 0 else -1
        # split on *, whitespace
        tokens = [t for t in re.split(r"[\s*]+", part.strip()) if t]
        for tok2 in tokens:
            if not add_term(tok2, side):
                ok = False
    if not ok:
        return {"raw": raw, "normalized": s, "known": False, "dims": None,
                "scale": None, "temp": False, "qualifier": qualifier}
    dims = {k: v for k, v in dims.items() if v != 0}
    # combine terms
    from collections import OrderedDict
    comb_num = OrderedDict()
    for disp, e in num_terms:
        comb_num[disp] = comb_num.get(disp, 0) + e
    comb_den = OrderedDict()
    for disp, e in den_terms:
        comb_den[disp] = comb_den.get(disp, 0) + e

    def render_term(disp, e):
        if e == 1:
            return disp
        if e == 2:
            return disp + "²"
        if e == 3:
            return disp + "³"
        return f"{disp}^{e}"

    num = "*".join(render_term(d, e) for d, e in comb_num.items() if e > 0)
    den = "*".join(render_term(d, e) for d, e in comb_den.items() if e > 0)
    if not dims:
        display = "1"
        if qualifier:
            display = f"1 {qualifier}"
        return {"raw": raw, "normalized": display, "known": True, "dims": {},
                "scale": scale, "temp": False, "qualifier": qualifier}
    if num and den:
        display = f"{num}/{den}"
    elif num:
        display = num
    else:
        display = f"1/{den}"
    if qualifier:
        display = f"{display} {qualifier}"
    return {"raw": raw, "normalized": display, "known": True, "dims": dims,
            "scale": scale, "temp": False, "qualifier": qualifier}


def normalize_unit(unit: str) -> str:
    return parse_unit(unit)["normalized"]


_TEMP_TRANSFORM = {
    # to kelvin: value * a + b
    "°C": (Decimal(1), Decimal("273.15")),
    "K": (Decimal(1), Decimal(0)),
    "°F": (Decimal(5) / Decimal(9), Decimal("273.15") - Decimal(32) * Decimal(5) / Decimal(9)),
}


def _unit_stub(unit: str) -> dict:
    p = parse_unit(unit)
    return {"normalized": p["normalized"], "known": p["known"], "dims": p["dims"],
            "scale": p["scale"], "temp": p["temp"], "qualifier": p["qualifier"]}


def convert_unit(value: Decimal, src: str, dst: str, custom=None):
    """Convert value between units.

    Returns (new_value, factor, offset, status).  ``new = old*factor + offset``.
    status is one of ok / identical / unknown_unit / mismatch / qualifier_mismatch.
    """
    if value is None:
        return None, None, None, "missing"
    s = _unit_stub(src)
    d = _unit_stub(dst)
    if custom:
        for item in custom:
            try:
                cf = parse_unit(item.get("from", ""))
                ct = parse_unit(item.get("to", ""))
                if cf["normalized"] == s["normalized"] and ct["normalized"] == d["normalized"]:
                    fac = Decimal(str(item.get("factor", "1")))
                    off = Decimal(str(item.get("offset", "0")))
                    with localcontext() as ctx:
                        ctx.prec = 50
                        return value * fac + off, fac, off, "ok"
            except Exception:
                continue
    if s["normalized"] == d["normalized"]:
        return value, Decimal(1), Decimal(0), "identical"
    if not s["known"] or not d["known"]:
        return None, None, None, "unknown_unit"
    if s.get("qualifier", "") != d.get("qualifier", ""):
        return None, None, None, "qualifier_mismatch"
    with localcontext() as ctx:
        ctx.prec = 50
        if s["temp"] and d["temp"]:
            a1, b1 = _TEMP_TRANSFORM[s["normalized"]]
            a2, b2 = _TEMP_TRANSFORM[d["normalized"]]
            factor = a1 / a2
            offset = (b1 - b2) / a2
            return value * factor + offset, factor, offset, "ok"
        if s["temp"] or d["temp"]:
            return None, None, None, "mismatch"
        if s["dims"] == d["dims"]:
            factor = s["scale"] / d["scale"]
            return value * factor, factor, Decimal(0), "ok"
    return None, None, None, "mismatch"


# ---------------------------------------------------------------------------
# missing tokens, numeric parsing, date parsing
# ---------------------------------------------------------------------------

MISSING_TOKENS = {
    "", "na", "n/a", "n.a.", "n.a", "nan", "null", "none", "missing",
    "-", "--", "---", "—", "–", "−", "?", "??", "...", "…", "na/",
    "not available", "not reported", "nr", "n.r.", "unavailable", "absent",
    "未录入", "未填写", "缺失", "空缺", "缺", "无数据", "未记录", "未提供",
    "not applicable", "n.a", "not given", "unknown", "未知",
}
BELOW_LOD_TOKENS = {
    "nd", "n.d.", "n.d", "not detected", "notdetected", "below detection limit",
    "below detection", "below lod", "below loq", "<lod", "<loq", "<ldl", "<dl",
    "bdl", "b.d.l.", "未检出", "低于检出限", "低于检出下限", "低于检测限",
    "低于定量限", "未测出", "not found", "none detected",
}
NOT_MEASURED_TOKENS = {
    "not measured", "not analyzed", "not analysed", "not tested",
    "not determined", "notdetermined", "nm", "nt", "未检测", "未测",
    "未测定", "未分析", "未测量", "未检验", "未测试",
}
DEFAULT_SENTINELS = {Decimal("-999"), Decimal("-9999"), Decimal("-99999")}


def _low_token(token: str) -> str:
    s = unicodedata.normalize("NFKC", str(token or "")).strip().lower()
    s = s.replace("\u00a0", " ").replace("\u202f", " ")
    s = re.sub(r"\s+", " ", s)
    return s


def classify_missing_token(token: str, extra_codes=None):
    """Return (status, detail) for a raw token or (None, None) when it is data."""
    low = _low_token(token)
    if low in MISSING_TOKENS:
        return "missing_entry", ""
    if low in BELOW_LOD_TOKENS:
        return "below_lod", ""
    if low in NOT_MEASURED_TOKENS:
        return "not_measured", ""
    if extra_codes:
        for code in extra_codes:
            if code is None:
                continue
            if str(code).strip().lower() == low:
                return "missing_entry", f"declared missing code {code!r}"
    # composite Chinese/English phrases (e.g. "未检出（低于检出限）")
    if any(tok in low for tok in ("未检出", "低于检出限", "低于检测限", "低于定量限",
                                  "below detection", "below lod", "below loq",
                                  "not detected", "non-detect", "未检测到")):
        return "below_lod", ""
    if any(tok in low for tok in ("未检测", "未测定", "未测量", "not measured",
                                  "not tested", "not analyzed", "not analysed")):
        return "not_measured", ""
    # censor prefixes: <LOD / ≤0.01 / >100 / ≥
    m = re.match(r"^\s*([<>≤≥]=?)\s*(.+?)\s*$", str(token or ""))
    if m and m.group(2):
        rel = m.group(1).replace("≤", "<").replace("≥", ">")
        detail = m.group(2).strip()
        if rel.startswith("<"):
            return "below_lod", detail
        if rel.startswith(">"):
            return "above_limit", detail
    return None, None


_NUM_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(.*)$")


def _normalize_numeric_text(token: str) -> str:
    s = unicodedata.normalize("NFKC", str(token or ""))
    s = s.replace("\u00a0", " ").replace("\u202f", " ").replace("\u2009", " ")
    s = "".join(_SUP_MAP.get(ch, ch) for ch in s)
    for ch in ("−", "–", "—"):
        s = s.replace(ch, "-")
    s = s.replace("＋", "+").replace("－", "-")
    s = s.replace("×", "x").replace("⋅", "*").replace("·", "*")
    s = s.replace("，", ",").replace("．", ".")
    return s.strip()


def _prepare_number_text(s: str, decimal_style: str = "unknown"):
    """Handle thousands separators / decimal comma.  Returns (text, flags)."""
    flags = []
    s = s.strip()
    # remove spaces inside digit groups
    if re.search(r"\d[  ]\d{3}(?:\D|$)", s):
        s2 = re.sub(r"(?<=\d)[  ](?=\d{3}(?:\D|$))", "", s)
        if s2 != s:
            flags.append("thousands_space")
            s = s2
    has_comma = "," in s
    has_dot = "." in s
    if not has_comma and not has_dot:
        return s, flags
    # A single dot with 1-2 decimals is always a decimal point in scientific
    # data, even in a comma-decimal file.  Only treat it as a thousands
    # separator when there are multiple 3-digit groups.
    if has_comma and has_dot:
        last_comma = s.rfind(",")
        last_dot = s.rfind(".")
        if last_comma > last_dot:
            s = s.replace(".", "")
            flags.append("thousands_dot")
            s = s.replace(",", ".")
            flags.append("decimal_comma")
        else:
            s = s.replace(",", "")
            flags.append("thousands_comma")
        return s, flags
    if has_comma:
        if decimal_style == "comma" and re.fullmatch(r"[+-]?\d+,\d{3}", s):
            # 1,234 in a comma-decimal file -> 1.234 (unless thousands pattern)
            s = s.replace(",", ".")
            flags.append("decimal_comma")
        elif re.fullmatch(r"[+-]?\d{1,3}(?:,\d{3})+", s):
            s = s.replace(",", "")
            flags.append("thousands_comma")
        else:
            s = s.replace(",", ".")
            flags.append("decimal_comma")
        return s, flags
    if has_dot:
        if re.fullmatch(r"[+-]?\d{1,3}(?:\.\d{3}){2,}", s):
            s = s.replace(".", "")
            flags.append("thousands_dot")
        return s, flags
    return s, flags


def _split_sci(s: str):
    """Normalise '1.2 x 10^3' / '1.2e3' forms. Returns (mantissa_exp_text, suffix)."""
    m = re.match(r"^([+-]?(?:\d+(?:[.,]\d+)?|\.\d+))\s*[xX*]\s*10\s*(?:\^|\*\*)?\s*([+-]?\d+)\s*(.*)$", s)
    if m:
        mant = m.group(1).replace(",", ".")
        exp = int(m.group(2))
        return f"{mant}E{exp}", m.group(3)
    m = re.match(r"^([+-]?(?:\d+(?:[.,]\d+)?|\.\d+))\s*[eE]\s*([+-]?\d+)\s*(.*)$", s)
    if m:
        mant = m.group(1).replace(",", ".")
        return f"{mant}E{m.group(2)}", m.group(3)
    return None, None


def _looks_like_unit(suffix: str) -> bool:
    if not suffix:
        return False
    sfx = suffix.strip()
    if sfx.startswith(("%", "‰")):
        return True
    if re.match(r"^[A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/^*.·²³\- ]*$", sfx):
        # exclude words that suggest prose/notes rather than a unit
        low = sfx.lower().strip()
        if low in {"sd", "se", "sem", "ci", "n", "mean", "median", "range", "approx"}:
            return False
        return True
    return False


def parse_numeric_token(token: str, decimal_style: str = "unknown",
                        missing_codes=None):
    """Parse one raw token into a Decimal plus flags.

    Result keys: ok, status, value, numeric_text (plain decimal), unit,
    flags, detail.  ``status`` is present / above_limit / missing-like / invalid.
    """
    result = {"ok": False, "status": "invalid", "value": None, "numeric_text": "",
              "unit": None, "flags": [], "detail": "", "raw": token}
    raw = "" if token is None else str(token)
    miss, miss_detail = classify_missing_token(raw, missing_codes)
    if miss == "below_lod":
        # extract a numeric limit if present: "<0.01" / "≤ 2.5"
        m = re.match(r"^\s*[<≤]\s*(.+?)\s*$", raw)
        lim = None
        if m:
            lim = _parse_plain_number(m.group(1), decimal_style)
        result.update({"status": "below_lod", "value": lim,
                       "numeric_text": (dec_str(lim) if lim is not None else ""),
                       "detail": f"below detection limit{(': '+m.group(1).strip()) if m else ''}"})
        return result
    if miss == "not_measured":
        result.update({"status": "not_measured", "detail": "not measured / not tested"})
        return result
    if miss == "missing_entry":
        result.update({"status": "missing_entry", "detail": miss_detail or "missing token"})
        return result
    if miss == "above_limit":
        m = re.match(r"^\s*[>≥]\s*(.+?)\s*$", raw)
        if m:
            parsed = parse_numeric_token(m.group(1), decimal_style, missing_codes=None)
            if parsed["ok"]:
                parsed["status"] = "above_limit"
                parsed["flags"].append("above_limit")
                parsed["detail"] = f"censored above {m.group(1).strip()}"
                return parsed
        result.update({"status": "invalid", "detail": "cannot parse above-limit token"})
        return result

    s = _normalize_numeric_text(raw)
    m_approx = re.match(r"^(?:≈|~|约|approximately|approx\.?|about|ca\.?)\s*(.+)$", s, re.I)
    if m_approx:
        s = m_approx.group(1).strip()
        result["flags"].append("approx_prefix_ignored")
    # ranges such as 10-20 or 10/20 must not silently pick one endpoint
    if re.match(r"^[+-]?\d+(?:[.,]\d+)?\s*[-–—/]\s*[+-]?\d+(?:[.,]\d+)?\s*$", s) and \
            not re.match(r"^[+-]?\d+(?:[.,]\d+)?[eE][+-]?\d+$", s):
        result["detail"] = "ambiguous numeric range"
        result["flags"].append("ambiguous_range")
        return result
    # plus/minus composite: keep the leading value, flag it
    ambiguous_suffix = None
    if "±" in s or "+/-" in s:
        s = re.split(r"±|\+/-", s, 1)[0].strip()
        ambiguous_suffix = "plus_minus"
        result["flags"].append("plus_minus_ignored")
    sci_text, sci_suffix = _split_sci(s)
    if sci_text is not None:
        num_part = sci_text
        suffix = sci_suffix or ""
        result["flags"].append("scientific_notation")
        decimal_flags = []
    else:
        # strip fields before parsing separators; split number/unit first
        m = re.match(r"^([+-]?\d[\d.,\s]*|\.[\d.,]+)(.*)$", s)
        if not m:
            result["detail"] = "not numeric"
            return result
        num_part = m.group(1).strip()
        suffix = m.group(2) or ""
        num_part, decimal_flags = _prepare_number_text(num_part, decimal_style)
        result["flags"].extend(decimal_flags)
        # handle '12.4 (3)' / '12.4 [3]' / '12.4 *' style notes
        if suffix and not _looks_like_unit(suffix):
            if re.match(r"^\s*[\(\[\{]", suffix) or re.match(r"^\s*[*†‡]+", suffix):
                ambiguous_suffix = "note_suffix"
                result["flags"].append("text_suffix_ignored")
                suffix = ""
    if ambiguous_suffix == "plus_minus":
        # suffix after ± branch already includes unit; nothing more to strip here
        pass
    m = _NUM_RE.match(num_part)
    if not m:
        result["detail"] = "not numeric after separator normalisation"
        return result
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            value = Decimal(m.group(1))
    except (InvalidOperation, ValueError):
        result["detail"] = "not numeric"
        return result
    # suffix -> unit
    unit = suffix.strip()
    if unit:
        if unit in ("%", "‰"):
            pass
        elif not _looks_like_unit(unit):
            # not a unit: keep value, flag ambiguous suffix
            ambiguous_suffix = ambiguous_suffix or "text_suffix"
            result["flags"].append("text_suffix_ignored")
            unit = ""
    if unit:
        unit = normalize_unit(unit)
            # normalize_unit leaves unknown strings cleaned
    # sentinel numeric codes (-999, -9999, ...)
    extra = set()
    if missing_codes:
        for code in missing_codes:
            d = safe_decimal(code)
            if d is not None:
                extra.add(d)
    if value in DEFAULT_SENTINELS or value in extra:
        result.update({"status": "missing_entry", "detail": f"sentinel numeric code {dec_str(value)}"})
        return result
    result.update({"ok": True, "status": "present", "value": value,
                   "numeric_text": dec_str(value), "unit": unit or None})
    if value == 0:
        result["flags"].append("true_zero")
    return result


def _parse_plain_number(text: str, decimal_style="unknown"):
    parsed = parse_numeric_token(text, decimal_style)
    if parsed["ok"] or parsed["status"] == "above_limit":
        return parsed["value"]
    return None


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_DATE_PATTERNS = [
    ("ymd", re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")),
    ("ymd_compact", re.compile(r"^(\d{4})(\d{2})(\d{2})$")),
    ("dmy", re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$")),
    ("mdy_compact", re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2})$")),
    ("cn", re.compile(r"^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?$")),
    ("month_name", re.compile(
        r"^(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})$")),
    ("month_name_us", re.compile(
        r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})$")),
]


def _split_tz(text: str):
    """Return (naive_text, tzinfo-or-None, tz_label) for an ISO-ish datetime."""
    s = text.strip()
    if s.endswith(("Z", "z")):
        return s[:-1], timezone.utc, "Z"
    m = re.search(r"([+-])(\d{2})(?::?(\d{2}))?$", s)
    if m and ":" in s and len(s) > 10:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        mins = int(m.group(3) or 0)
        if hours <= 14 and mins < 60:
            return s[:m.start()], timezone(sign * timedelta(hours=hours, minutes=mins)), m.group(0)
    return s, None, None


def _date_order_from_values(values):
    """Infer DMY vs MDY for ambiguous numeric dates in a column."""
    dmy = mdy = False
    for v in values[:500]:
        s = str(v).strip()
        if not s:
            continue
        m = re.match(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})$", s)
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12:
            dmy = True
        if b > 12:
            mdy = True
    if dmy and not mdy:
        return "dmy"
    if mdy and not dmy:
        return "mdy"
    return "ambig"


def _parse_time_piece(text: str):
    text = text.strip()
    if not text:
        return None, ""
    text = text.replace(" ", "T", 1) if " " in text and "T" not in text else text
    text = text.replace("T", " ")
    # remove timezone suffix
    naive, tzinfo, tzlabel = _split_tz(text)
    fmt_candidates = [
        "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%H:%M:%S", "%H:%M",
    ]
    for fmt in fmt_candidates:
        try:
            dt = datetime.strptime(naive.strip(), fmt)
            return dt, tzinfo, tzlabel
        except ValueError:
            continue
    return None, None, None


def parse_date_token(token: str, order: str = "auto", tz_hint: str = None,
                     tz_token: str = None, output_utc: bool = False):
    """Parse a date/datetime token to ISO-8601.

    Returns dict with ok/status/cleaned/kind/flags/detail.
    """
    res = {"ok": False, "status": "invalid", "cleaned": "", "kind": "date",
           "flags": [], "detail": "", "raw": token}
    raw = "" if token is None else str(token)
    s = unicodedata.normalize("NFKC", raw).strip()
    s = s.replace("\u00a0", " ")
    if not s:
        res.update(status="missing_entry", detail="blank")
        return res
    miss, detail = classify_missing_token(raw)
    if miss:
        res.update(status=miss, detail=detail or "missing token")
        return res
    s_cn = s.replace("年", "年").replace("月", "月").replace("日", "日")
    # date + optional time
    date_part = s_cn
    time_part = ""
    m_dt = re.match(r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{4}年\d{1,2}月\d{1,2}日?|\d{4}\d{2}\d{2})(?:[T\s]+(.+))?$", s_cn)
    if m_dt:
        date_part = m_dt.group(1).strip()
        time_part = (m_dt.group(2) or "").strip()
    else:
        # month-name forms may include time
        m_dt2 = re.match(r"^(.+?)(?:[T\s]+(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?))$", s_cn)
        if m_dt2 and any(mo in s_cn.lower() for mo in _MONTHS):
            date_part = m_dt2.group(1).strip()
            time_part = m_dt2.group(2).strip()
    y = mth = d = None
    date_flags = []
    matched = False
    # explicit forms first
    m = _DATE_PATTERNS[0][1].match(date_part)
    if m:
        y, mth, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        matched = True
    if not matched:
        m = _DATE_PATTERNS[1][1].match(date_part)
        if m:
            y, mth, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            matched = True
    if not matched:
        m = _DATE_PATTERNS[4][1].match(date_part)
        if m:
            y, mth, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            matched = True
    if not matched:
        m = _DATE_PATTERNS[2][1].match(date_part)
        if m:
            a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            o = order
            if o == "auto" or o == "ambig":
                if a > 12:
                    o = "dmy"
                elif b > 12:
                    o = "mdy"
                else:
                    o = "mdy"
                    date_flags.append("date_order_ambiguous_assumed_mdy")
            if o == "dmy":
                d, mth = a, b
            else:
                mth, d = a, b
            matched = True
    if not matched:
        m = _DATE_PATTERNS[5][1].match(date_part)
        if m:
            d = int(m.group(1))
            mon = _MONTHS.get(m.group(2).lower())
            y = int(m.group(3))
            if mon:
                mth = mon
                matched = True
    if not matched:
        m = _DATE_PATTERNS[6][1].match(date_part)
        if m:
            mon = _MONTHS.get(m.group(1).lower())
            d = int(m.group(2))
            y = int(m.group(3))
            if mon:
                mth = mon
                matched = True
    # year-month only
    ym_only = None
    if not matched:
        m = re.match(r"^(\d{4})[-/.](\d{1,2})$", date_part)
        if m:
            ym_only = (int(m.group(1)), int(m.group(2)))
            matched = True
    if not matched:
        # pure time
        if time_part == "" and re.match(r"^\d{1,2}:\d{2}(:\d{2})?$", date_part):
            dt, tzinfo, tzlabel = _parse_time_piece(date_part)
            if dt:
                res.update(ok=True, status="present", kind="time",
                           cleaned=dt.strftime("%H:%M:%S"),
                           detail="time-only value")
                res["flags"].append("time_only")
                return res
        res.update(detail="unrecognised date format")
        return res
    tzinfo = None
    tzlabel = None
    have_time = bool(time_part)
    hour = minute = second = micro = 0
    if have_time:
        tpart = time_part.strip()
        tz_name_suffix = None
        m_tzname = re.match(r"^(.*\d)\s*([A-Za-z]{2,5}|UTC[+-]?\d{1,2}(?::\d{2})?)$", tpart)
        if m_tzname and _resolve_timezone(m_tzname.group(2))[0] is not None:
            tpart = m_tzname.group(1)
            tz_name_suffix = m_tzname.group(2)
        naive, tzinfo, tzlabel = _split_tz(tpart)
        if tzinfo is None and tz_name_suffix:
            tzinfo, tzlabel = _resolve_timezone(tz_name_suffix)
        ok_time = False
        for fmt in ("%H:%M:%S.%f", "%H:%M:%S", "%H:%M"):
            try:
                tdt = datetime.strptime(naive.strip(), fmt)
                hour, minute, second, micro = tdt.hour, tdt.minute, tdt.second, tdt.microsecond
                ok_time = True
                break
            except ValueError:
                continue
        if not ok_time:
            res.update(detail="unrecognised time format")
            return res
    # resolve timezone
    if tzinfo is None and tz_token:
        tzinfo, tzlabel = _resolve_timezone(tz_token)
    if tzinfo is None and tz_hint:
        tzinfo, tzlabel = _resolve_timezone(tz_hint)
    try:
        if ym_only:
            y, mth = ym_only
            iso = f"{y:04d}-{mth:02d}"
            res.update(ok=True, status="present", kind="date", cleaned=iso)
            return res
        dt = datetime(y, mth, d, hour, minute, second, micro)
    except ValueError as exc:
        res.update(detail=f"invalid calendar date: {exc}")
        return res
    if have_time:
        if tzinfo is not None:
            if tzinfo is timezone.utc:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.replace(tzinfo=tzinfo)
            dt = dt.astimezone(timezone.utc)
            iso = dt.strftime("%Y-%m-%dT%H:%M:%S")
            if dt.microsecond:
                iso += f".{dt.microsecond:06d}"
            iso += "Z"
            res["flags"].append("timezone_converted_to_utc")
            res["kind"] = "datetime"
            res.update(ok=True, status="present", cleaned=iso,
                       detail=f"timezone converted from {tzlabel or 'offset'} to UTC")
        else:
            iso = dt.strftime("%Y-%m-%dT%H:%M:%S")
            if dt.microsecond:
                iso += f".{dt.microsecond:06d}"
            res["kind"] = "datetime"
            if output_utc:
                res["flags"].append("naive_datetime_kept_no_timezone")
            res.update(ok=True, status="present", cleaned=iso,
                       detail="naive datetime (no timezone supplied; not converted)")
    else:
        iso = dt.strftime("%Y-%m-%d")
        res.update(ok=True, status="present", kind="date", cleaned=iso)
    res["flags"].extend(date_flags)
    return res


def _resolve_timezone(value):
    """Resolve a timezone label/offset to (tzinfo, label)."""
    if not value:
        return None, None
    s = unicodedata.normalize("NFKC", str(value)).strip()
    s_up = s.upper().replace(" ", "")
    if s_up in ("UTC", "GMT", "Z"):
        return timezone.utc, "UTC"
    m = re.match(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$", s_up)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        h = int(m.group(2))
        mi = int(m.group(3) or 0)
        if h <= 14 and mi < 60:
            return timezone(sign * timedelta(hours=h, minutes=mi)), s
    common = {
        "CST": 8, "EST": -5, "EDT": -4, "PST": -8, "PDT": -7, "MST": -7,
        "MDT": -6, "CET": 1, "CEST": 2, "JST": 9, "KST": 9, "BST": 1,
        "IST": 5.5,
    }
    if s_up in common:
        return timezone(timedelta(hours=common[s_up])), s
    if s_up in ("北京时间", "中国标准时间"):
        return timezone(timedelta(hours=8)), "UTC+8"
    if ZoneInfo is not None:
        try:
            return ZoneInfo(s), s
        except Exception:
            pass
    # fixed-offset fallbacks when the IANA tz database is unavailable
    fallback_offsets = {
        "Asia/Shanghai": 8, "Asia/Chongqing": 8, "Asia/Hong_Kong": 8,
        "Asia/Taipei": 8, "Asia/Singapore": 8, "Asia/Macau": 8,
        "Asia/Tokyo": 9, "Asia/Seoul": 9, "Asia/Kolkata": 5.5,
        "Asia/Kathmandu": 5.75, "Asia/Dubai": 4, "Asia/Bangkok": 7,
        "Australia/Sydney": 10, "Pacific/Auckland": 12,
    }
    if s in fallback_offsets:
        h = fallback_offsets[s]
        return timezone(timedelta(hours=h)), s
    return None, None


# ---------------------------------------------------------------------------
# environment probing
# ---------------------------------------------------------------------------

def probe_environment() -> dict:
    mods = {}
    for name in ("yaml", "pandas", "numpy", "openpyxl", "dateutil", "polars"):
        try:
            mod = __import__(name)
            mods[name] = getattr(mod, "__version__", "present")
        except Exception:
            mods[name] = None
    return {
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "optional_libraries": mods,
    }


def self_test() -> int:
    configure_stdio()
    failures = []

    def check(name, cond, detail=""):
        if not cond:
            failures.append(f"{name}: {detail}")
        print(("PASS " if cond else "FAIL ") + name + (f" - {detail}" if detail else ""))

    # encoding
    raw = "样品,浓度\nS1,5.0\n"
    check("utf8 decode", decode_bytes(raw.encode("utf-8"))["text"] == raw)
    check("gb18030 decode", "样品" in decode_bytes(raw.encode("gb18030"))["text"])
    check("utf16 decode", "S1" in decode_bytes(raw.encode("utf-16"))["text"])
    moj = raw.encode("utf-8").decode("cp1252", errors="ignore")
    # cp1252 cannot represent every byte; use latin-1 for a deterministic round trip
    moj = raw.encode("utf-8").decode("latin-1")
    rep = decode_bytes(moj.encode("utf-8"))["text"]
    check("mojibake repair", "样品" in rep, rep[:40])

    # delimiters
    check("delimiter semicolon", detect_delimiter("a;b;c\n1;2;3\n") == ";")
    check("delimiter tab", detect_delimiter("a\tb\n1\t2\n", ".tsv") == "\t")

    # units
    cases = [
        ("mg/L", "µg/mL", "1", "2.5", "2.5"),
        ("g/L", "mg/L", "1000", "0.25", "250"),
        ("µg/L", "mg/L", "0.001", "1500", "1.5"),
        ("mg/kg", "%", "0.0001", "250", "0.025"),
        ("%", "mg/kg", "10000", "1.5", "15000"),
        ("mM", "µM", "1000", "2", "2000"),
        ("ng/mL", "mg/L", "0.001", "5", "0.005"),
        ("Pa", "kPa", "0.001", "1500", "1.5"),
        ("cal", "J", "4.184", "10", "41.84"),
        ("°C", "K", "1", "25", "298.15"),
        ("°F", "°C", "0.55555555555555555555555555555555555555555555555556", "212", "100"),
    ]
    for src, dst, factor, val, expected in cases:
        v, fac, off, status = convert_unit(Decimal(val), src, dst)
        ok = status in ("ok", "identical") and abs(Decimal(v) - Decimal(expected)) < Decimal("1e-9")
        check(f"unit {src}->{dst}", ok, f"got {v} factor {fac} status {status}")
    v, _, _, st = convert_unit(Decimal("1"), "mg/L", "mol/L")
    check("unit mismatch", st == "mismatch")
    v, _, _, st = convert_unit(Decimal("1"), "mg/L", "µg/mL")
    check("unit alias micro", st in ("ok",), st)
    check("unit normalize", normalize_unit("mg L-1") == "mg/L", normalize_unit("mg L-1"))
    check("unit normalize compound", normalize_unit("µg mL-1") == "µg/mL", normalize_unit("µg mL-1"))

    # numbers
    p = parse_numeric_token("1,234.50")
    check("thousands", p["ok"] and Decimal(p["numeric_text"]) == Decimal("1234.50"), p)
    p = parse_numeric_token("1.234,56", "comma")
    check("decimal comma", p["ok"] and Decimal(p["numeric_text"]) == Decimal("1234.56"), p)
    p = parse_numeric_token("1.23E-4")
    check("scientific", p["ok"] and Decimal(p["numeric_text"]) == Decimal("0.000123"), p)
    p = parse_numeric_token("12.5 mg/L")
    check("number with unit", p["ok"] and p["unit"] == "mg/L" and Decimal(p["numeric_text"]) == Decimal("12.5"), p)
    p = parse_numeric_token("<0.01")
    check("below lod", p["status"] == "below_lod" and Decimal(p["numeric_text"]) == Decimal("0.01"), p)
    p = parse_numeric_token("-999")
    check("sentinel", p["status"] == "missing_entry", p)
    p = parse_numeric_token("0")
    check("true zero", p["ok"] and p["value"] == 0 and "true_zero" in p["flags"], p)
    p = parse_numeric_token("未检测")
    check("not measured", p["status"] == "not_measured", p)
    p = parse_numeric_token("未检出")
    check("not detected", p["status"] == "below_lod", p)
    p = parse_numeric_token("12.4 ± 0.3")
    check("plus minus", p["ok"] and Decimal(p["numeric_text"]) == Decimal("12.4")
          and "plus_minus_ignored" in p["flags"], p)
    p = parse_numeric_token("10-20")
    check("range rejected", p["status"] == "invalid", p)

    # dates
    d = parse_date_token("2024-03-01")
    check("date iso", d["ok"] and d["cleaned"] == "2024-03-01", d)
    d = parse_date_token("2024-03-01T08:00:00+08:00")
    check("datetime tz", d["ok"] and d["cleaned"] == "2024-03-01T00:00:00Z", d)
    d = parse_date_token("2024/3/1 08:00")
    check("date slash time", d["ok"] and d["cleaned"] == "2024-03-01T08:00:00", d)
    d = parse_date_token("31/12/2024", order="dmy")
    check("date dmy", d["ok"] and d["cleaned"] == "2024-12-31", d)
    d = parse_date_token("03/04/2024", order="ambig")
    check("date ambiguous flagged", d["ok"] and any("ambiguous" in f for f in d["flags"]), d)
    d = parse_date_token("2024-03-01 08:00:00", tz_hint="UTC+8", output_utc=True)
    check("date tz hint", d["ok"] and d["cleaned"] == "2024-03-01T00:00:00Z", d)

    # YAML fallback
    y = parse_yaml_subset("fields:\n  - name: x\n    unit: mg/L\n    range: [0, 10]\nprimary_key: [id, time]\n")
    check("yaml subset", isinstance(y, dict) and y.get("fields", [{}])[0].get("name") == "x"
          and y.get("primary_key") == ["id", "time"], y)

    # CSV parse with footer
    t = parse_delimited("id,value\nS1,1.5\nS2,\nSource: lab\n", ",", "t", "x.csv")
    check("csv rows", len(t["rows"]) == 2 and t["rows"][0][1] == "1.5", t)

    print(f"\nself-test: {len(failures)} failure(s)")
    if failures:
        for f in failures:
            print(" -", f)
        return 1
    return 0


def main() -> int:
    configure_stdio()
    ap = argparse.ArgumentParser(description="Core utilities for the research-data cleaning skill.")
    ap.add_argument("--self-test", action="store_true", help="run built-in primitive tests and exit")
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

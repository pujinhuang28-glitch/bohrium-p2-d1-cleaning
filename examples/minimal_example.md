# 最小调用示例（示例，自造数据）

> 本目录的输入与输出均为**自造示例**，不是平台正式案例。示例输出用于说明接口，不得当作正式答案。

## 1. 最小输入

目录 `examples/selftest_regular/`（实际随包提供）等价于下面 4 个文件：

```json
// case.json
{
  "case_id": "selftest-regular",
  "task": "Clean the supplied table(s) according to the dictionary, QC rules and workorder.",
  "output_contract": {
    "cleaned_tables": {"type": "array"},
    "quality_report": {"type": "string"},
    "rules": {"type": "string"},
    "code_paths": {"type": "array"},
    "evidence_paths": {"type": "array"},
    "status": {"type": "string"},
    "uncertainty": {"type": "array"},
    "row_flow": {"type": "object"}
  }
}
```

```markdown
<!-- task.md -->
- Use `record_id` as the primary key.
- Do not impute missing values.
- Convert mg/L to µg/mL.
- Keep the most complete record when duplicates occur.
```

```json
// data_dictionary.json
{
  "fields": [
    {"name": "record_id", "type": "string", "primary_key": true},
    {"name": "site", "type": "string", "allowed": ["north", "south"]},
    {"name": "ph", "type": "number", "unit": "1", "valid_min": 0, "valid_max": 14},
    {"name": "concentration", "type": "number", "unit": "mg/L",
     "canonical_unit": "µg/mL", "valid_min": 0, "valid_max": 1000},
    {"name": "collected_at", "type": "datetime", "timezone": "UTC"}
  ],
  "primary_key": ["record_id"]
}
```

```csv
record_id,site,ph,concentration,collected_at
R-001,north,7.2,0.50,2024-03-01T08:00:00+08:00
R-002,south,7.8,1.25,2024-03-01T09:30:00+08:00
R-003,north,6.9,0.00,2024-03-02T10:00:00+08:00
R-004,south,7.4,2.00,2024-03-02T11:15:00+08:00
```

## 2. 调用

```bash
python scripts/inspect_input.py --input-dir examples/selftest_regular --out /app/work/inspect_regular.json
python scripts/run_cleaning.py --input-dir examples/selftest_regular --output-dir /app/output/regular
python scripts/audit_outputs.py --input-dir examples/selftest_regular --output-dir /app/output/regular
```

实际运行时把输入/输出换成平台路径 `/input` 与 `/app/output`（默认路径见 `SKILL.md`）。

## 3. 示意输出（来自本机自造数据实际运行）

`result.json` 摘录：

```json
{
  "case_id": "selftest-regular",
  "status": "complete",
  "summary": "已清洗 1 张表：输入 4 行 → 输出 4 行（去重删除 0 行 / 0 组）；单元格 20 个，输入缺失/删失/无效 0 个（无效 0 个），清洗后缺失/删失 0 个；单位换算 4 个；分布疑似异常保留标记 0 个；未做任何缺失填补。 状态：complete。",
  "cleaned_tables": ["cleaned/regular.clean.csv"],
  "quality_report": "quality_report.json",
  "rules": "rules.json",
  "contract_fill": {
    "cleaned_tables": "direct",
    "quality_report": "quality_report_path",
    "rules": "rules_path",
    "code_paths": "direct",
    "evidence_paths": "direct",
    "status": "direct",
    "uncertainty": "direct",
    "row_flow": "direct"
  },
  "audit": {"status": "pass", "fail_count": 0, "warn_count": 0, "report_path": "audit_report.json"}
}
```

`cleaned/regular.clean.csv`：

```csv
record_id,site,ph,concentration,collected_at
R-001,north,7.2,0.50,2024-03-01T00:00:00Z
R-002,south,7.8,1.25,2024-03-01T01:30:00Z
R-003,north,6.9,0.00,2024-03-02T02:00:00Z
R-004,south,7.4,2.00,2024-03-02T03:15:00Z
```

输出目录（节选）：

```text
result.json
cleaned/regular.clean.csv
cleaned/column_units.json
cleaned_table.csv
quality_report.json / quality_report.md
rules.json / rules.md
cell_ledger.csv
row_map.csv
row_flow.json
change_log.jsonl
raw_snapshot/manifest.json
provenance.json
run_log.json
code/cleaning_engine.py ... code/audit_outputs.py
audit_report.json / audit_report.md
```

## 4. 换成自己的数据

- 只需保持 `/input/case.json` + `/input/task.md` + 数据文件，字典/QC 规则/工单文件名随意（内容结构见 `SKILL.md`）。
- 如果 `inspect_input.py` 的 `rules_summary` 或 `workorder_hints` 显示某个工单要求没被自动解析，写一份覆盖 JSON 并加 `--rules`：

```bash
python scripts/run_cleaning.py --input-dir /input --output-dir /app/output --rules /app/work/overrides.json
```

覆盖示例见 `examples/rules_override_example.json`；可复用的字典/QC 模板见 `examples/data_dictionary_template.csv` 与 `examples/qc_rules_example.yaml`。

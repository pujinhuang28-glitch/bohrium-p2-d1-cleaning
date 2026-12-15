# Research Data Cleaning Skill

把脏科研表变成**可复核的清洗表 + 质量报告 + 规则 + 账本 + 可复跑代码**。面向“科研数据清洗与处理”场景：缺失值分型、异常与物理上下限、重复记录、格式/单位转换、字段级数据质量报告。

- 版本：`1.0.0`
- 依赖：Python 3.9+ 标准库；`PyYAML` 仅作为可选加速解析（缺失时使用内置 YAML 子集解析器）；不需要联网、不需要数据库。
- 入口：`SKILL.md`；脚本在 `scripts/`；自造示例在 `examples/`。

## 30 秒上手

```bash
python scripts/inspect_input.py --input-dir /input --out /app/work/inspect.json
python scripts/run_cleaning.py --input-dir /input --output-dir /app/output
python scripts/audit_outputs.py --input-dir /input --output-dir /app/output
```

- `run_cleaning.py` 退出码：`0` = complete，`2` = partial，`1` = failed。
- `audit_outputs.py` 退出码：`0` = 没有 FAIL，`1` = 有 FAIL。
- 三个命令都只读输入；原始文件逐字节保存到 `/app/output/raw_snapshot/`。
- 可选覆盖规则：`--rules /app/work/overrides.json`（结构见 `examples/rules_override_example.json`）。

### 只跑自检（不需要输入）

```bash
python scripts/cleaning_engine.py --self-test
python scripts/cleaning_rules.py --self-test
python scripts/cleaning_pipeline.py --self-test
python scripts/run_cleaning.py --self-test
python scripts/inspect_input.py --self-test
python scripts/audit_outputs.py --self-test
```

每个脚本还支持 `--help` 与 `--version`。运行环境是容器时，把 `scripts/` 换成 Skill 挂载点 `/skills/weekly-skill/scripts/`。

## 为什么这样设计

真实科研表的脏往往不是“缺一个函数”，而是：

- 缺失值写成空格、`NA`、`-999`、`未检出`、`<0.05`、`未检测`，语义不同却常被一律当成 `NaN` 或一并填均值；
- 同一个样品/受试者在不同表或不同行出现多次，大小写、空格、单位写法不同；
- 单位一处 `mg/L`、一处 `µg/mL`，日期一处带时区一处不带，数字里混着千分位/小数逗号/科学计数法；
- 质量报告是自然语言写的，数字和清洗表对不上，原文件被覆盖后无法回退。

本 Skill 的对策是把“规则、证据、结果”绑定在一起：

1. **规则外置**：从数据字典、QC 规则、清洗工单读取，写入 `rules.json` 并保留来源；覆盖文件可显式补充。
2. **每个单元格有账本**：`cell_ledger.csv` 记录原值、清洗值、状态、原因、动作、来源单位/目标单位/换算因子/偏移、规则来源、行去向。
3. **报告由账本机械汇总**：`quality_report.json` 的每个数字都能由账本重算；`audit_outputs.py` 不信任报告，独立复算并重启流水线做字节级比对。
4. **不填补**：缺失/删失/无效源值一律不填补；`未检测`、`低于检出限`、`录入缺失`、真值 0 分开。
5. **不覆盖输入**：原始快照 + SHA-256 清单；失败也保留已完成产物。

## 五类处理速查

| 类别 | 做法 | 证据 |
|---|---|---|
| 缺失 | 分型：`missing_entry` / `not_measured` / `below_lod` / `true_zero` / `above_limit`；不填补 | `cell_ledger.status`、报告 `*_missing_by_kind` |
| 异常 | 物理/QC 上下限与 allowed 先判 invalid；分布疑似用 Tukey 1.5×IQR + modified z，默认保留标记；`exclude`/`cap` 仅在明确规则时 | `reason`、`outlier_suspect`、`distribution_checks` |
| 重复 | 真实主键/复合键 → 归一化（大小写、空格、单位写法、日期时区、数值等价）→ 保留代表行；冲突组列两侧值 | `duplicates.groups`、`row_map.csv` |
| 格式/单位 | 编码检测与 mojibake 修复、分隔符/前言/脚注处理、Decimal 数值解析、ISO-8601 + UTC、带量纲单位换算（因子/偏移可逆） | `row_flow.json`、`unit_conversions`、`conversions` |
| 报告 | 字段级问题清单 + 动作 + 影响行数；报告从账本汇总；审计复算 + 复跑 | `quality_report.json/md`、`audit_report.json` |

## 输入文件约定

- `case.json`：至少含 `case_id` 与 `output_contract`；`output_contract` 的每个字段都会进入 `result.json`（未知字段按类型映射并在 `contract_fill` 说明来源）。
- `task.md`：清洗工单。自动解析 `primary key`、去重、保留策略、异常处理、规范单位、时区、日期格式、不填补等明确指令；解析证据写进 `rules.json.workorder_hints`。
- 数据表：`.csv` `.tsv` `.txt` `.dat` `.json` `.xlsx`；多表/多工作表支持；跨表共享主键时额外产出合并补充视图。
- 数据字典/QC 规则：JSON / YAML / CSV / Markdown 表格；支持 `fields`、`columns`、`variables`、`metrics` 等容器；字段属性支持 `name/type/unit/canonical_unit/valid_min/valid_max/range/allowed/missing_codes/primary_key/timezone/description/aliases/decimals/lod/loq` 与常用中文名。
- `interface-example` / `example` / `template` 路径只作为接口示例/参考，不当作真实数据表（除非输入里没有任何真实数据表）。

示例字典与 QC 规则见：
- `examples/data_dictionary_template.csv`
- `examples/qc_rules_example.yaml`
- `examples/rules_override_example.json`

## 输出文件

见 `SKILL.md` 的“输入与输出”。关键文件：

- `cleaned/<table>.clean.csv`（单表时另有 `cleaned_table.csv`）：清洗后的表；数值为十进制文本；缺失/删失/无效为空；单位列已改写为该行/该字段的规范单位（原单位在账本里）。
- `cleaned/column_units.json`：每字段源单位/规范单位/类型。
- `quality_report.json` / `.md`：字段级问题清单、缺失分型、无效原因、异常计数、单位换算表、重复组、分布诊断、逐表行数变化、假设与限制。
- `rules.json` / `.md`：全局策略、字段规则、metric 规则、目标单位、工单解析证据、来源。
- `cell_ledger.csv`：逐表-逐行-逐字段全量账本（含被去重删除的行，`row_outcome` 区分）。
- `row_map.csv`、`row_flow.json`、`change_log.jsonl`：行去向、逐步行数、非平凡改动事件。
- `raw_snapshot/`：输入文件逐字节快照与 `manifest.json`（SHA-256）。
- `provenance.json`：输入哈希、环境、脚本哈希、确定性产物清单、随机种子（无）、`network_used=false`。
- `result.json`：`case_id`、`status`、合同字段、产物路径、统计、不确定性、限制、审计状态。
- `code/`：本次运行实际使用的脚本副本 + `VERSION.txt`。

## 规则覆盖（`--rules`）最小示例

```json
{
  "primary_key": ["sample_id", "metric"],
  "merge_tables": true,
  "field_canonical_units": {"value": "µg/mL"},
  "fields": [
    {"name": "value", "type": "number", "valid_min": 0, "valid_max": 1000}
  ],
  "metrics": [
    {"name": "pH", "type": "number", "canonical_unit": "1", "valid_min": 0, "valid_max": 14},
    {"name": "lead", "type": "number", "canonical_unit": "µg/mL", "valid_min": 0, "valid_max": 1000}
  ],
  "timezone": "Asia/Shanghai",
  "output_utc": true
}
```

支持的全局键：`primary_key`、`merge_tables`、`dedupe`、`keep_policy`、`outlier_policy`、`field_canonical_units`、`unit_preference`、`unit_conversions`、`unit_aliases`、`column_map`、`table_roles`、`missing_codes`、`timezone`、`output_utc`、`value_column`、`value_columns`、`metric_column`、`unit_column`、`date_format`、`default_canonical_unit`。字段/指标规则支持 `type`、`unit`、`canonical_unit`、`valid_min`、`valid_max`、`range`、`allowed`、`missing_codes`、`primary_key`、`outlier_policy`、`cap_min`、`cap_max`、`timezone`、`decimals`、`lod`、`loq`、`aliases`、`description`。

## 适用边界与已知限制

- 不负责统计建模/假设检验、图表美化、数据库运维、实验设计、论文写作。
- **不做任何缺失/无效值填补**（包括均值/中位数/插补）；`未检测`、`未检出`、`录入缺失`、真值 `0` 分开；无效值置空并隔离，不“编造”一个合理值。
- 分布异常诊断每组 n≥8（Tukey 1.5×IQR + modified z，阈值 3.5）；n 小只描述并注明。
- 不猜密度/摩尔质量：质量浓度↔摩尔浓度无法换算时标 `unit_mismatch`；`ppm` 与 `mg/L` 不自动等同。
- 斜杠日期无日/月证据时按 MDY 并标记；naive 时间无时区不擅自换算；IANA 时区在无 tzdata 环境只对常见固定偏移时区兜底。
- 旧 `.xls`、PDF、Office/图片二进制不解析为数据（保存快照与清单）。
- 账本与报告按全量单元格输出，大表会变大；超 30MB 的输入只快照不解析并在不确定性中说明。
- 示例输出仅用于说明接口，均为自造数据并标明“示例”，不是平台正式案例结果。

## 自造验证（本机真实运行）

仓库随附 3 份自造数据（`examples/selftest_regular`、`selftest_boundary`、`selftest_missing_anomaly`），分别覆盖：常规干净表、边界/格式/单位/重复/缺失分型、跨表与异常/冲突/全缺失列。具体命令、数值与审计结果见 `examples/selftest_results.md`（标明示例）与 `SUBMISSION.md` 的“好效果”。`SUBMISSION.md` 只写本机实际跑过的验证，不包含平台分数或未执行的检查。

## 维护与扩展

- 新增单位：在 `scripts/cleaning_engine.py` 的 `_init_units()` 注册（别名、显示名、维度、相对基准的 scale）。
- 新增字典属性：在 `scripts/cleaning_rules.py` 的 `_ATTR_ALIASES`/`_SETTING_KEYS` 增加别名，并在 `record_to_rule`/`apply_doc` 处理。
- 新增输出字段：在 `scripts/run_cleaning.py` 的 `result` 基座与 `_pick_value` 映射中增加；合同未知字段会自动回退并记录在 `contract_fill`。
- 修改后至少跑：六个 `--self-test`、三份示例的 `run_cleaning.py` + `audit_outputs.py`，以及提交前的文本包自检（若赛题环境提供）。

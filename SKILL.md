---
name: research-data-cleaning
description: "科研数据清洗与处理 Skill：读取 /input/case.json、task.md、数据表、数据字典、per-metric QC 规则与 cleaning workorder，完成 缺失值分类/异常与物理上下限/重复记录（主键+大小写空格单位近似重复）/格式与单位换算（编码、分隔符、小数格式、科学计数法、日期时区、可逆单位映射）/字段级数据质量报告 五类处理，产出可复核的清洗表、quality_report、rules、逐单元格 ledger、原始快照、可复跑代码与 result.json（含 case_id 与 output_contract 全部字段）。触发条件：输入目录含 case.json + task.md + 脏科研表/数据字典/QC 规则/清洗工单；或用户要求清洗科研 CSV/TSV/JSON/XLSX 数据、核对报告与结果表一致性、给出缺失/异常/重复/单位转换规则与可追溯证据，且明确不许用均值填补缺失。"
---

# Research Data Cleaning — 给出结果，也保留计算依据

把“脏科研表 + 数据字典 + QC 规则 + 清洗工单”变成：**可直接用于下游统计的清洗表**、**字段级质量报告**、**外置规则表**、**逐表-逐行-逐字段账本**、**原始快照**、**可复跑代码** 和 **`result.json`**。所有报告数字都由 `cell_ledger.csv` 机械汇总，`audit_outputs.py` 会独立复算并重跑流水线。

## 适用与不适用

- **主场景**：容器里给出 `/input/case.json` + `/input/task.md` + 数据文件（CSV/TSV/TXT/JSON/XLSX，可带编码/分隔符故障）+ 数据字典（JSON/YAML/CSV/Markdown 表）+ per-metric QC 规则 + 明确清洗工单；要求按 `output_contract` 交付 `result.json` 与清洗产物。
- **也适用**：用户给出一份含有缺失、异常、重复、单位/日期混乱的科研表，要求“清洗并写清楚每一步规则”，或要求核对质量报告与结果表是否对得上。
- **不适用**：统计建模/假设检验、图表美化与出版排版、数据库运维/权限治理、实验设计、论文写作。本 Skill 只做清洗、核对与证据链；分布诊断仅用于异常判定，不做推断统计，**不推断总体统计量**。
- **硬规则**：不填补/不插补缺失与无效源值；不覆盖原始输入；每个改动都能追到原值、规则和行；不编造单位、范围、软件状态或分数。

## 默认路径（先跑这三条，按顺序）

运行时约定：`/skills/weekly-skill` 是 Skill 挂载点，`/input` 是输入，`/app/work` 放中间产物，`/app/output` 放交付（目录会自动创建）。

```bash
python /skills/weekly-skill/scripts/inspect_input.py --input-dir /input --out /app/work/inspect.json
```

```bash
python /skills/weekly-skill/scripts/run_cleaning.py --input-dir /input --output-dir /app/output
```

```bash
python /skills/weekly-skill/scripts/audit_outputs.py --input-dir /input --output-dir /app/output
```

- 第 1 条只读：列出文件分类、`case_id`/`output_contract` 字段、表结构、推断列类型与角色、字典/QC 记录、从工单解析出的主键/单位/时区/去重/异常策略。先看它，再决定是否需要覆盖规则。
- 第 2 条是主流水线：退出码 `0=complete`、`2=partial`、`1=failed`；无论成功失败都会尽量写出已完成的产物与 `result.json`。
- 第 3 条是独立审计：exit code `0` 表示没有 FAIL。它会重算报告、核对清洗表与账本、检查原始快照未变、精确复算单位换算，并默认把流水线重跑到临时目录比较确定性产物（字节级）。审计结果写入 `audit_report.json`/`audit_report.md` 并回填 `result.json.audit`。

**只有一条默认路径**：评测时直接按上面三条执行即可。不要先手改脚本；只有 `inspect` 显示工单/字典规则未被自动解析时，才写覆盖规则（见下一节）并通过 `--rules` 传入。

## 可选：覆盖规则（`--rules`）

当工单里有自动解析没抓到的字段级规则时，写一个 JSON 覆盖文件（示例见 `examples/rules_override_example.json`），重跑：

```bash
python /skills/weekly-skill/scripts/run_cleaning.py --input-dir /input --output-dir /app/output --rules /app/work/overrides.json
```

覆盖文件支持的结构（键名也接受常见中英文别名）：

```json
{
  "primary_key": ["sample_id", "metric"],
  "merge_tables": true,
  "dedupe": true,
  "keep_policy": "most_complete",
  "outlier_policy": "flag",
  "field_canonical_units": {"value": "µg/mL"},
  "timezone": "Asia/Shanghai",
  "output_utc": true,
  "missing_codes": ["-999", "NA"],
  "fields": [
    {"name": "value", "type": "number", "valid_min": 0, "valid_max": 1000}
  ],
  "metrics": [
    {"name": "pH", "type": "number", "canonical_unit": "1", "valid_min": 0, "valid_max": 14},
    {"name": "lead", "type": "number", "canonical_unit": "µg/mL", "valid_min": 0, "valid_max": 1000}
  ]
}
```

- `keep_policy`：`most_complete`（默认，完整度→信息量→更少修复→最早）、`earliest`、`latest`。
- `outlier_policy`：`flag`（默认，保留并标记）、`exclude`（统计疑似异常置空）、`cap`（盖帽到 `cap_min`/`cap_max` 或围栏）。
- 覆盖文件会被复制到输出 `rules_input.json`，审计复跑时会使用同一份。

## 标准执行流程（严格按顺序）

1. **读输入，不猜内容**：`inspect_input.py` 已解析 `case.json`、`task.md`、所有数据/字典/规则/工单文件。`output_contract` 字段名与类型会列出来；后续 `result.json` 必须全部带上。若发现 `interface-example` 一类参考材料，只当接口示例读取，不当作数据表（除非输入里没有任何真实数据表）。
2. **先确认规则**：看 `inspect.json` 中的 `rules_summary` 与 `workorder_hints`：
   - `primary_key` 是否包含真实样品/受试者/记录标识与指标列；
   - `unit_preference`、`metric_rules` 是否覆盖工单要求的规范单位；
   - `timezone`/`output_utc` 是否与工单一致；
   - `outlier_policy`/`keep_policy` 是否符合工单。
   如有遗漏，用 `--rules` 覆盖，而不是改脚本或手工改表。
3. **清洗**：`run_cleaning.py` 依次做：文件发现 → 字典/QC/工单解析 → 编码与分隔符识别 → 数值/日期/单位解析 → 物理/QC 上下限与允许值校验 → 重复解析与保留 → 分布疑似异常标记 → 从账本汇总报告。原始文件只读，产物全部写到输出目录。
4. **核对**：看 `quality_report.json` 的 `consistency` 与 `result.json.audit`；运行 `audit_outputs.py` 直到 `overall=pass`（WARN 可接受，FAIL 必须修）。
5. **结束**：`result.json` 的 `status` 必须是 `complete`/`partial`/`failed` 中所对应的真实状态；`partial`/`failed` 要在 `uncertainty` 与 `limitations` 里说明缺什么、为什么。

## 五类处理的明确规则

### 1) 缺失：先分型，绝不默认填补

| 原始写法（例） | 分类 | 清洗表 | 账本动作 |
|---|---|---|---|
| 空、`NA`、`N/A`、`NaN`、`null`、`-`、`—`、`-999`/`-9999`（或字典声明的缺失码） | `missing_entry` | 留空 | `missing_to_blank` |
| `未检出`、`not detected`、`ND`、`<LOD`、`<0.01`、`低于检出限` | `below_lod` | 留空（若有数值限值记入 `numeric_original`） | `below_lod_to_blank` |
| `未检测`、`未测`、`not measured`、`not tested` | `not_measured` | 留空 | `missing_to_blank` |
| `0`、`0.0` | `true_zero` | 保留 `0` | 不改写 |
| `>100`、`≥100` | `above_limit` | 保留 `100`，状态标 `above_limit` | `censor_above_kept` |

- **不填补、不插值、不均值/中位数/模型填值**。缺失/删失/无效都在账本保留原始 token 与分型；清洗表留空，下游统计可按状态列筛用。
- 字典的 `missing_codes` 优先；默认只把 `-999`/`-9999`/`-99999` 当数值哨兵，不把 `-1` 等普通负数误判为缺失。
- 缺失率在报告中同时给 `input_*` 与 `output_*`，并给 `missing_by_kind` 分型明细。

### 2) 异常：物理上下限 + 分布诊断，动作有理由

- **硬边界（优先）**：字典/QC 的 `valid_min`、`valid_max`、`allowed_values` 或工单给的上下限。单位换算后再比较；越界/不允许值 → `status=invalid`、清洗表置空、账本保留原值并标 `outside_valid_range`/`allowed_value_violation`（**不填补**，等价于对单元隔离）。
- **分布诊断（仅提示）**：对每个数值字段（长表按 metric 分组）在有效观测上计算 Tukey 1.5×IQR 围栏 + modified z（MAD），n<8 时跳过并写明“样本不足”。疑似异常**默认保留并标记**（`outlier_suspect=1`，动作 `outlier_flagged`），不静默删除。
- 只有工单/规则明确要求时才 `exclude`（置空，状态 `outlier_excluded`）或 `cap`（盖帽到 `cap_min`/`cap_max`/围栏，动作 `outlier_capped`）；报告里列出计数与理由。
- 长表按 metric 分组统计，绝不把 pH 与浓度混在一个分布里。

### 3) 重复：真实主键 + 近似重复，保留依据可查

- 主键来源优先级：覆盖文件 > 工单明确点名的字段/复合键 > 字典/QC 的 `primary_key` 字段标记或顶层键 > 名称启发式（`*_id`、sample/record/subject 等）；长表自动把 metric 列并入身份键；都没有时退化为全列匹配（宁可不合并，也不误合并）。
- 键缺失的行不参与合并（避免把两条缺失 ID 的记录误当重复）。
- 比较前做**表示归一**：Unicode NFKC、大小写折叠、去首尾/中间空白、全角半角；数值用 Decimal 归一（`01` 与 `1` 在数值键上等价）；日期用 ISO；单位写法的差异在清洗阶段已统一到规范单位（`mg/L` 与 `µg/mL` 数值等价时换算因子为 1）。
- 分组内：数值完全一致（或只差大小写/空格/单位写法/日期时区表示）→ `exact_duplicate` / `near_duplicate`，保留代表行；观测值互相冲突 → `key_conflict`，**仍只留代表行但把冲突字段与两侧值写进报告**，不静默丢数据。
- 代表行选择：默认 `most_complete`（有效观测更多 → 信息状态更完整 → 修复动作更少 → 原始行更早），可用 `keep_policy` 改为 `earliest`/`latest`。每个删除行都写入 `row_map.csv` 并指向被保留行。
- 跨表：当 ≥2 张表共享主键/同结构或工单要求合并时，额外产出 `cleaned/combined.clean.csv`（带 `source_table` 列）作为补充视图；逐表清洗文件仍是主交付。

### 4) 格式与单位：可逆、留映射、不静默丢精度

- **编码**：自动识别 UTF-8/BOM、UTF-16/UTF-32（含无 BOM 探测）、GB18030、CP1252/Latin-1；文件级与单元格级修复 mojibake（记录 `encoding_repairs`），原始字节完整保存在 `raw_snapshot/`。输出统一 UTF-8、LF。
- **分隔符/表头**：逗号/制表/分号/竖线自动识别；跳过空白行、注释行、标题前言、重复表头、尾部脚注并记入 `parse_notes`；表头去 BOM/空白，重名自动加后缀；宽表列数不齐时补齐/截断并记录。
- **数值**：Decimal 精确解析；支持千分位（`1,234.5`）、小数逗号（`7,2`）、科学计数法（`1.23E-4`、`1.23×10⁻⁴`）、Unicode 负号、百分号、单元格内单位（`5 mg/L`）、`±`/括号附注（保留主值并标记 `flag_ambiguous_text`，不静默丢弃）；范围值（`10-20`）判为歧义而不是任选一端。
- **日期**：统一 ISO-8601；带偏移/时区列/工单时区的 datetime 转 UTC（`Z`），无时区的 naive 时间保留本地并说明；斜杠日期按列内证据判 DMY/MDY，无法判定时按 MDY 并标记 `date_order_ambiguous_assumed_mdy`。
- **单位**：带量纲的解析器覆盖质量/体积/长度/时间/物质的量/浓度/摩尔浓度/温度/压力/能量/放射性/计数/比例/电导/浊度等；同一量纲精确换算，因子与偏移逐单元格写入账本（`source_unit`/`target_unit`/`factor`/`offset`）；不猜密度、不猜摩尔质量，质量浓度↔摩尔浓度无法换算时标 `unit_mismatch` 并置空。单位字符变体（`µg/mL`/`μg/mL`/`ug/ml`、`mg L-1`）、温度符号差异归一；`mg/L` 与 `µg/mL` 这类数值等价换算仍记录转换。
- **目标单位**：字典/QC 的 `canonical_unit`/`unit` → 工单单位偏好/`field_canonical_units` → 表头单位 → 单一单位列 → 全局默认；每字段/每 metric 只落一个规范单位（`cleaned/column_units.json` 另存映射）。
- **有效位**：不做静默四舍五入；输入有效数字在十进制表示中保留（如 `2.50`→`2.50`，`1.230E-4`→`0.0001230`）。单位因子为 10 的幂时结果精确；非 10 幂因子以 50 位 Decimal 计算并记录。

### 5) 数据质量报告与可复现

- **字段级问题清单**：`quality_report.json` 每张表每个字段给 `input_status_counts`/`output_status_counts`、`input_missing_by_kind`/`output_missing_by_kind`、`input_invalid_count`、`outlier_suspect_count`、`conversion_counts`、`reason_counts`、`unit_conversions`、`affected_rows`、`affected_rows_input`、`examples`；另有扁平 `issues` 列表（缺失分型、无效原因、异常、每类转换）与 `duplicates.groups`、`distribution_checks`、`row_flow`。
- **每个数字可复算**：报告由 `cell_ledger.csv`（表-行-字段-原值-清洗值-状态-动作-原因-规则来源）逐项汇总；`audit_outputs.py` 不信任报告，自己按账本重算全部字段数字、行数守恒、重复组去向、异常数、换算精确等式、无填补，再重跑流水线比对确定性产物。
- **行数可追**：`row_map.csv` 记录每个输入行的去向（kept / removed_duplicate / removed_conflict / kept_row_id / 原因）；`row_flow.json` 给每张表逐步行数变化；`change_log.jsonl` 给非平凡改动事件流。
- **规则外置**：`rules.json`/`rules.md` 记录实际生效的全局策略、字段/metric 规则、单位目标、工单解析证据与每条规则的来源（字典/QC/工单/覆盖）。
- **版本与复跑**：`provenance.json` 记录输入文件 SHA-256、原始快照、脚本哈希、环境、确定性产物清单、随机种子（无随机步骤）、`network_used=false`；`code/` 保存本次运行使用的脚本副本；`audit_report.json` 记录复跑结论。

## 输入与输出

**输入（自动发现，无需硬编码路径）**

- `/input/case.json`：`case_id`、`task`、`output_contract`（字段名→类型/说明）。
- `/input/task.md`（及 `workorder*.md/json/yaml/csv`、`instructions*`、`README*`）：清洗工单；解析主键、删除重复、保留策略、异常动作、规范单位、时区、日期格式、不填补等明确指令。
- 数据文件：`*.csv/*.tsv/*.txt/*.dat/*.json/*.xlsx`（多文件/多工作表均可；`interface-example`/`example`/`template` 路径只作参考，不污染数据）。
- 数据字典/QC 规则：`*dictionary*`、`*codebook*`、`*schema*`、`*qc_rule*`、`*rules*`、`*limits*` 等 JSON/YAML/CSV/Markdown 表；也支持嵌入 `case.json`；结构上识别 `fields/columns/variables/metrics/...`，字段属性识别 `name/type/unit/canonical_unit/valid_min/valid_max/range/allowed/missing_codes/primary_key/timezone/description/aliases/precision/lod/...` 及常见中文别名。`per-metric` 规则放在 `metrics` 下时按行内 metric 值应用。

**输出（`/app/output`）**

```text
result.json                     # case_id + output_contract 全部字段 + 状态/证据/不确定性/合同映射
cleaned/<table>.clean.csv       # 每张输入表一张清洗表（CSV，UTF-8，空值=缺失/删失/无效）
cleaned/combined.clean.csv      # 可选：跨表合并补充视图（带 source_table）
cleaned/column_units.json       # 每表每字段的源单位/规范单位/类型
cleaned_table.csv               # 单表时的一等别名（与 cleaned/<table>.clean.csv 相同）
quality_report.json / .md       # 字段级问题清单、动作、影响行数、重复组、分布诊断、行数变化
rules.json / .md                # 实际生效规则 + 来源 + 工单解析证据
cell_ledger.csv                 # 全量逐单元格账本（含被删除行，outcome 标明）
row_map.csv                     # 每个输入行的去向与保留行
row_flow.json                   # 每张表逐步行数变化
change_log.jsonl                # 非平凡改动与删行事件
raw_snapshot/                   # 输入文件逐字节快照 + manifest.json(SHA-256)
provenance.json                 # 输入版本、环境、脚本哈希、确定性产物、随机种子
run_log.json                    # 步骤、警告、耗时
code/                           # 本次实际运行脚本副本 + VERSION.txt
audit_report.json / .md         # 运行 audit 后出现
```

**`result.json` 关键字段**：`case_id`、`status`、`summary`、`cleaned_tables`、`cleaned_table_paths`、`quality_report`（按合同类型为路径或对象）、`quality_report_path`、`quality_report_md_path`、`quality_report_data`、`rules`/`rules_path`/`rules_data`、`code_paths`、`evidence_paths`、`provenance`、`statistics`、`row_counts`、`row_flow`、`change_log_path`、`cell_ledger_path`、`row_map_path`、`issues`、`uncertainty`、`limitations`、`policy`、`method`、`input`、`field_names`、`input_hashes`、`artifacts`、`contract_fields`、`contract_fill`、`audit`。任意未知的 `output_contract` 字段会按类型从这些字段映射并在 `contract_fill` 里注明来源；不会写空字段冒充。

## 异常处理与降级

- **找不到字典/规则**：不失败；从表头与取值推断类型/单位，报告 `uncertainty` 明确“无物理/QC 上下限”；工单/覆盖仍可给出单位与键。
- **找不到工单**：按默认策略（不填补、真实键去重、most_complete、flag、工单缺省）；不确定性里说明。
- **空表/全列缺失/全行缺失**：不崩；空表 `status=partial` 并写明；全缺失列按字段报告缺失率 100%；全空行保留并说明。
- **单位无法识别/量纲不一致**：不猜；该单元 `unit_mismatch` 置空并进账本与不确定性；同字符串自定义单位（如 `NTU`）可原样保留。
- **主键缺失/主键冲突**：缺失键不合并；冲突组保留代表行并列出冲突值。
- **无法解析的文件**（旧 `.xls`、损坏 JSON/XLSX、二进制 PDF 等）：记录警告/`failed_data_files`，快照仍保存；其余表继续清洗，整体 `status=partial`。
- **无第三方库**：核心只用标准库；PyYAML 存在时优先使用，否则走内置 YAML 子集解析器；XLSX 用 `zipfile`+XML 读取。
- **大文件/大表**：账本与报告随单元格数增长；默认写全量，不截断报告数字（避免“报告与结果不一致”）；对超 30MB 的输入只快照、不解析并在不确定性说明。

## 自检与验证

每个脚本都带 `--self-test`（不使用网络、不依赖本机路径）：

```bash
python /skills/weekly-skill/scripts/cleaning_engine.py --self-test
python /skills/weekly-skill/scripts/cleaning_rules.py --self-test
python /skills/weekly-skill/scripts/cleaning_pipeline.py --self-test
python /skills/weekly-skill/scripts/run_cleaning.py --self-test
python /skills/weekly-skill/scripts/inspect_input.py --self-test
python /skills/weekly-skill/scripts/audit_outputs.py --self-test
```

其他可用选项（与 `--help` 一致）：
- `inspect_input.py --input-dir /input --out /app/work/inspect.json --json`：同时把完整检查结果打印到 stdout。
- `audit_outputs.py --input-dir /input --output-dir /app/output --json`：打印审计 JSON；`--no-rerun` 跳过确定性复跑（仅在无法创建临时目录的受限环境使用，结果会带 WARN）。

**判定完成的硬标准**：`audit_outputs.py` 退出码 0；`result.json.status=complete`（或如实的 `partial`）；`quality_report.json` 与清洗表一致；`raw_snapshot/` 与输入哈希一致；`--self-test` 全部退出码 0。

## 边界与限制

- 不做统计建模、假设检验、因果推断、总体推断；不做图表美化、论文写作、数据库运维、实验设计。
- 不做缺失填补（包括均值/中位数/回归/多重插补），不把“未检测/未检出”当作 0。
- 分布异常诊断需要每组 n≥8；n 小时只给描述统计并注明，不下结论。
- 温度换算采用标准定义；质量浓度↔摩尔浓度需要摩尔质量，未提供时不换算、不猜；`ppm` 与 `mg/L` 不自动等同（量纲不同，除非字典明确给出换算）。
- 斜杠日期在无日/月证据时按 MDY 并标记；无时区 naive 时间不擅自换算；IANA 时区在缺少 tzdata 的系统上只对常见固定偏移时区做兜底。
- `.xls`、PDF、Office/图片二进制不解析为数据；仅保留快照与清单。
- 示例数据与示例输出仅用于说明接口，均为自造数据并标明“示例”，不是平台的正式案例结果。

## 版本与文件

- 版本：`1.0.0`（`cleaning_engine.py --version` 可查；`code/VERSION.txt` 随输出落盘）。
- `scripts/cleaning_engine.py`：编码/分隔符/数值/日期/单位/YAML/表格读取等底层函数。
- `scripts/cleaning_rules.py`：输入发现、字典/QC/工单解析与规则合并。
- `scripts/cleaning_pipeline.py`：五类清洗、去重、分布诊断、报告汇总、规则/报告渲染。
- `scripts/run_cleaning.py`：端到端流水线、快照、账本/报告/结果写出、合同字段填充。
- `scripts/inspect_input.py`：只读体检。
- `scripts/audit_outputs.py`：独立审计与复跑。
- `README.md`：安装、用法、依赖、字段说明与限制；`examples/`：自造示例数据、最小调用示例、覆盖规则示例；`SUBMISSION.md`：好任务/好作品/好效果。

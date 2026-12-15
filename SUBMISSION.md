# 科研数据清洗与处理 · Submission

## 好任务

科研数据在进入统计之前，往往先要经过一段很脏的路：缺失值有的写成空格、有的写成 `-999`，`未检测`、`未检出`、真值 `0` 被混为一谈；同一个样品在几张表里出现多次，大小写、空格、单位写法不同；单位一处 `mg/L`、一处 `µg/mL`；日期有的带时区、有的不带；质量报告最后一页的数字和清洗后的表对不上。现有 Agent 的典型做法是直接给通用脚本：不读数据字典和字段语义、缺失值按列均值一填了事、去重只删完全相同的行、格式转换丢精度、失败时覆盖原文件，导致结果不可复核、不可回退。

这道题要求把这些高频、可检查的清洗动作做成一个可被 Agent 调用的 Skill，并在组织方固定的 3 个案例（原始输入为实际已发表汇总表的转录，包含明确注入的存储/编码故障、数据字典、per-metric 单位/QC 规则和明确清洗工单）上产出清洗表、质量报告、规则、证据和可复跑代码。它值得做，因为：

- **正确性可核验**：每个值都能追到原始 token、规则、换算因子与行去向；不是“看起来洗过了”，而是能被独立复算。
- **报告一致性**：字段级问题清单、动作、影响行数与结果表来自同一份账本，杜绝“报告说 12 个缺失、表里只有 9 个空”。
- **保守、可解释**：明确区分缺失/删失/未检测/真值 0，明确不做均值填补；异常值同时看物理/QC 上下限与分布诊断，默认保留标记并给出理由，而不是静默删改。
- **可复用**：规则外置为字典/QC/覆盖文件，流程与字段语义分离，换一批同结构的科研汇总表仍能复跑。

本 Skill 只负责清洗、核对与证据链，不涉及统计建模/假设检验、图表美化、数据库运维、实验设计或论文写作。

## 好作品

### 怎么用

默认路径只有三条命令（评测容器中把路径换成挂载点；目录会自动创建）：

```bash
python /skills/weekly-skill/scripts/inspect_input.py --input-dir /input --out /app/work/inspect.json
python /skills/weekly-skill/scripts/run_cleaning.py --input-dir /input --output-dir /app/output
python /skills/weekly-skill/scripts/audit_outputs.py --input-dir /input --output-dir /app/output
```

- `inspect_input.py`：只读体检，列出 `case_id`/`output_contract` 字段、数据表结构、字典/QC 记录、从 `task.md`/工单解析出的主键、单位、时区、去重/异常策略。先看它，再决定是否写覆盖规则。
- `run_cleaning.py`：端到端清洗，写出清洗表、`quality_report.json/md`、`rules.json/md`、`cell_ledger.csv`、`row_map.csv`、`row_flow.json`、`change_log.jsonl`、`raw_snapshot/`、`provenance.json`、`code/` 和 `result.json`（含 `case_id` 与 `output_contract` 全部字段）。退出码 `0=complete`、`2=partial`、`1=failed`。
- `audit_outputs.py`：不信任报告，独立按账本重算全部字段数字、行数守恒、重复组去向、单位换算精确等式、无填补、原始快照哈希；默认把流水线重跑到临时目录，对确定性产物做字节级比对（`--no-rerun` 可跳过）。退出码 `0` 即无 FAIL。
- 可选：`--rules overrides.json` 补充字段/指标规则、复合主键、目标单位、单位偏好、合并/去重/异常策略。覆盖文件会随产物保存，审计复跑使用同一份。

### 五类处理的关键设计

| 类别 | 做法 | 证据 |
|---|---|---|
| 缺失 | 分型：`missing_entry`（空/NA/-999/…）、`not_measured`（未检测/未测）、`below_lod`（未检出/<LOD/<0.01/ND）、`true_zero`（真值 0）、`above_limit`（>x 保留删失界）；**不填补** | `cell_ledger.status/actions`、报告 `*_missing_by_kind` |
| 异常 | 字典/QC 的 `valid_min/valid_max/allowed` 硬边界 + Tukey 1.5×IQR 与 modified z 分布诊断；越界置空并隔离；分布疑似默认保留标记；只有明确规则才 `exclude`/`cap`；长表按 metric 分组 | `reason`、`outlier_suspect`、`distribution_checks`、`outlier_policy` |
| 重复 | 主键来自覆盖/工单/字典/启发式；长表把 metric 并入身份键；归一化大小写、空白、全半角、数值等价、日期/单位写法；完全/近似/键冲突分类，冲突组列出两侧值；保留最完整/更少修复/更早，或按工单 `earliest`/`latest` | `duplicates.groups`、`row_map.csv` |
| 格式/单位 | 编码探测与 mojibake 修复、分隔符/前言/重复表头/脚注处理、Decimal 数值（千分位、小数逗号、科学计数法、百分号、单元格内单位、±/括号附注）、ISO-8601 + UTC、带量纲单位换算（因子/偏移逐单元格记录，不静默丢精度） | `conversion_counts`、`unit_conversions`、`rules.json`、`raw_snapshot/` |
| 报告/复现 | 字段级问题清单 + 动作 + 影响行数；报告从账本汇总；审计独立复算 + 复跑；规则/版本/输入哈希/代码全部留档 | `quality_report.json/md`、`audit_report.json`、`provenance.json` |

### 通用性与输入输出

- **自动发现**，不写死文件名/路径：`case.json`、`task.md`、`workorder*`、字典/QC 规则（JSON/YAML/CSV/Markdown 表，可嵌入 `case.json`）、数据表（CSV/TSV/TXT/DAT/JSON/XLSX，多表/多工作表）。`interface-example`/`example`/`template` 只当接口参考，不污染真实数据。
- **字段字典解析**兼容 `fields/columns/variables/metrics/...` 容器与常见中英文属性别名；`per-metric` 规则放在 `metrics` 下时按行内 metric 值应用（包括把 metric 规则写在字段表里的情况）。
- **原始文件只读**：逐字节复制到 `raw_snapshot/` 并记 SHA-256；输入被改动会被审计抓住。
- **失败诚实**：无字典则推断类型并声明“无物理/QC 上下限”；空表/损坏文件/未知单位/主键缺失/键冲突都在 `status`（`partial`/`failed`）、`uncertainty`、`limitations` 与账本中说明；旧 `.xls`/PDF/Office 二进制不解析。
- **零强依赖**：核心只用 Python 标准库；`PyYAML` 可选，缺失时走内置 YAML 子集解析器；XLSX 用 `zipfile`+XML；不联网、不依赖外部 API、不写本机绝对路径。

### 适用边界

适用于“已经转录成表/长表/宽表的科研与汇总数据”的清洗与核对；不适用于原始仪器二进制、图像/PDF 里的表格提取、统计建模与假设检验、图表排版、数据库运维。规则不明确时采用保守解释（不填补、不猜测单位/时区/日期顺序、不合并缺失主键）并在报告里说明。

## 好效果

> 以下只写本机真实执行过的验证，全部使用**自造数据**；不包含平台分数、白板分数或未跑过的检查。平台的白板对照与正式案例评分由评测方运行。

### 1) 三份自造数据全流程跑通

按 `SKILL.md` 默认路径（输入换为 `examples/selftest_*`）执行 `run_cleaning.py` + `audit_outputs.py`：

| 示例 | 输入行→输出行 | 重复组/删行 | 输入缺失/删失/无效 | 无效（越界/冲突） | 单位换算 | 分布疑似异常 | 审计 |
|---|---:|---:|---:|---:|---:|---:|---|
| `selftest_regular` | 4 → 4 | 0 / 0 | 0 | 0 | 4 | 0 | PASS 17 / FAIL 0 / WARN 0 |
| `selftest_boundary` | 15 → 13 | 2 / 2 | 9 | 1 | 3 | 0 | PASS 17 / FAIL 0 / WARN 0 |
| `selftest_missing_anomaly`（分表） | 12+7=19 → 19 | 0 / 0 | 22 | 3 | 0 | 1 | PASS 22 / FAIL 0 / WARN 0 |
| 同上 `combined` 补充视图 | 19 → 16 | 3 / 3（跨表） | 22 | 3 | 0 | 1 | 同上 |

逐项检查（`audit_outputs.py`）：输出存在性、合同字段与类型、报告逐字段从 `cell_ledger.csv` 重算、清洗 CSV 与账本逐单元格一致、行数守恒、重复组与 `row_map.csv` 一致、分布疑似数与账本一致、`clean = original*factor+offset` 的 Decimal 精确等式、无填补、原始快照/输入未变、确定性复跑字节级一致。三份示例均为 `status=complete`、审计全 PASS、无 FAIL/WARN。

具体可核对的事实（来自实际产物）：

- `selftest_boundary`：`7,2`/`7,4` 解析为 7.2/7.4；`1.23E-3 mg/L → 0.00123 µg/mL`；`<0.01`、`-999`、`未检出`、`未检测` 分别按 `below_lod`/`missing_entry`/`below_lod`/`not_measured` 留空；`0` 保留为 `true_zero`；`1200 mg/L` 越界置空并记 `outside_valid_range`；1 组完全重复 + 1 组大小写/空格/格式近似重复均只留一行；带偏移时间转 UTC，naive 时间保留；单位列统一为 `µg/mL`/`1`/`NTU`。
- `selftest_missing_anomaly`：`comment` 列 12 行中 11 行空（1 行有文字）→ 报告 `input_missing_count=11`；pH=13.8 在 0–14 内但被分布诊断标记 `outlier_suspect=1` 并保留；跨表按 `sample_id+analyte` 识别 3 组重复（2 组近似 + 1 组值冲突 7.0 vs 7.6）→ 合并视图 19→16，逐表文件仍为主交付。
- `selftest_regular`：4 条 `mg/L→µg/mL` 换算、时区转 UTC、无缺失/重复/异常标记。

### 2) 自测与一致性防线（真实跑过）

- 6 个脚本 `--self-test` 全部退出码 0（`self-test: 0 failure(s)`）：底层编码/分隔符/单位/数值/日期/YAML/CSV 解析；字典/QC/工单解析与规则合并；清洗/去重/分布/报告；端到端（含 GBK、UTF-16、mojibake、XLSX、空表）；只读体检；审计（含篡改检测）。
- `audit_outputs.py --self-test` 实际验证了审计能抓住：改动清洗表单元格、改动质量报告数字、改动输入文件（均判 FAIL），以及恢复后重新 PASS；同时验证确定性复跑 PASS。
- **三份示例**的 `run_cleaning.py` 与 `audit_outputs.py` 均实际执行，审计分别 PASS 17/17/22 项、FAIL 0、WARN 0；三份示例的确定性复跑（字节级）均通过。
- 额外开发期稳健性检查（自造、在开发环境跑过、未随包发布）：CSV 字典、YAML 字典、JSON 数据、XLSX（含日期）、表头单位、跨表头单位合并、工单 outlier exclude / keep earliest、mojibake、空表、时区列、DMY 日期、未知 metric、千分位/百分号、`interface-example` 隔离、嵌入 case.json 的字典/工单；均审计 PASS（空表按设计 `status=partial`，审计仍 PASS）。

### 3) 与 naive 做法的示意对照（本地自造数据，非平台白板）

`examples/naive_baseline.py`（仅用于复现对照，不属于 Skill 运行时）在 `selftest_boundary` 上实际运行：只删字节完全相同行 → 删除 0 行、残留 2 组近似重复；对 `float()` 解析失败的值按均值填补 → 填补 6 个单元（其中把 `-999`、`<0.01`、`未检出`、`未检测` 与 1200 混在一起求均值）；不读字典/不做单位与日期转换 → `lead` 列 `mg/L`/`µg/mL` 混用、越界 1200 无标记、日期保持混合文本。同一数据经本 Skill：输出 13 行、删除 2 行、残留近似重复 0、填补 0、单位统一、越界值置空入账、日期 ISO-UTC、审计 PASS 17。该对照只说明“常见直接脚本”在这份自造数据上的差距，**不是平台白板分数**。

### 4) 提交包检查

- 文本包自检（赛题 `kit/selfcheck.py`）结果：**0 ERROR / 0 WARN**（文件数、单文件/总体积、扩展名白名单、UTF-8、Python 编译、SKILL frontmatter、SUBMISSION 三段、占位符/凭据扫描均通过）。详细记录见提交目录外的 `DONE.md`。
- 提交包只含文本文件（`.md/.json/.yaml/.csv/.py` + 无扩展名 `LICENSE`），无二进制、无 `__pycache__`、无 `.git`、无软链接、无令牌。
- `GITHUB_URL.txt` 按任务分工由主会话另行创建，本包未包含占位链接。

### 5) 已知限制（如实记录）

- 分布异常诊断需要每组 n≥8；n<8 只给描述并注明，不下结论。
- 不做质量浓度↔摩尔浓度换算（缺摩尔质量时不猜）；`ppm` 与 `mg/L` 不自动等同；`ppm`↔`mg/kg` 等无量纲才能换算。
- 斜杠日期缺日/月证据时按 MDY 并标记；无时区 naive 时间不擅自换算；缺少 tzdata 的系统仅对常见固定偏移时区兜底。
- 旧 `.xls`、PDF、Office/图片二进制不解析为数据；超 30MB 文件只快照不解析；账本按全量单元格输出，大表会变大。
- 质量报告/Markdown 为程序生成，未做出版级排版；本 Skill 不承担统计建模、图表美化、实验设计和论文写作。

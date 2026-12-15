# 自造数据自测结果（示例，非正式案例）

> 以下全部是**自造数据**上的本机真实运行记录，用于说明接口与验证流程；不是平台的正式案例结果，也不是白板/基线分数。评测方的白板对照由平台运行。

环境：Windows 11，Python 3.11.16（`hermes-agent` venv）。脚本来自本提交包的 `scripts/`。

## 三组自造数据

| 目录 | 特点 |
|---|---|
| `examples/selftest_regular` | 干净宽表：4 行，含 pH、浓度、时间戳、分类字段；没有缺失/重复 |
| `examples/selftest_boundary` | 长表（record_id+metric+value+unit+collected_at+note）：分号分隔、小数逗号、科学计数法、mg/L 与 µg/mL、`<0.01`、`-999`、`未检出`、`未检测`、真值 0、越界值、完全重复与大小写/空格近似重复、自定义单位 NTU、带时区与无时区时间 |
| `examples/selftest_missing_anomaly` | 两张同结构表（lab_a 12 行、lab_b 7 行）：跨表近似重复、值冲突、全缺失备注列、分布疑似异常（pH 13.8，n=9）、中文缺失写法、单位变体 |

## 命令（与 `SKILL.md` 默认路径一致，把输入换成示例目录）

```bash
python scripts/run_cleaning.py --input-dir examples/selftest_regular --output-dir runs/regular
python scripts/audit_outputs.py --input-dir examples/selftest_regular --output-dir runs/regular
python scripts/run_cleaning.py --input-dir examples/selftest_boundary --output-dir runs/boundary
python scripts/audit_outputs.py --input-dir examples/selftest_boundary --output-dir runs/boundary
python scripts/run_cleaning.py --input-dir examples/selftest_missing_anomaly --output-dir runs/missing_anomaly
python scripts/audit_outputs.py --input-dir examples/selftest_missing_anomaly --output-dir runs/missing_anomaly
```

（`runs/` 不在提交包里；这些目录是运行产物，只保留本说明中的实测数字。）

## 实测结果

| 示例 | status | 行（输入→输出） | 重复组/删行 | 输入缺失/删失/无效 | 无效（超范围/冲突） | 单位换算 | 分布疑似异常 | audit |
|---|---|---|---:|---:|---:|---:|---:|---|
| regular | complete | 4 → 4 | 0 / 0 | 0 | 0 | 4 | 0 | PASS 17 / FAIL 0 / WARN 0 |
| boundary | complete | 15 → 13 | 2 / 2 | 9 | 1 | 3 | 0 | PASS 17 / FAIL 0 / WARN 0 |
| missing_anomaly（分表） | complete | 12+7=19 → 19 | 0 / 0 | 22 | 3 | 0 | 1 | PASS 22 / FAIL 0 / WARN 0 |
| missing_anomaly（combined 补充视图） | complete | 19 → 16 | 3 / 3（跨表） | 22 | 3 | 0 | 1 | 同上 |

要点（均来自实际输出文件）：

- **boundary**：`7,2`/`7,4`（小数逗号）解析为 7.2/7.4；`1.23E-3 mg/L` → `0.00123 µg/mL`；`0.5 mg/L` → `0.5 µg/mL`；`600 µg/mL` 保持 600（`mg/L` 与 `µg/mL` 数值等价）；`<0.01` 与 `-999` 留空并分别标记 `below_lod` / `missing_entry`；`未检出` → `below_lod`，`未检测` → `not_measured`；`0` 保留为 `true_zero`；`1200 mg/L` 超出 QC 上限 1000 → 置空并记 `outside_valid_range`；完全重复与大小写/空格近似重复各 1 组，均只保留代表行；时间戳带偏移的转 UTC，无时区的保持 naive 并在 `uncertainty` 说明；单位列改写为规范单位（pH=1、lead=µg/mL、turbidity=NTU）。
- **missing_anomaly**：lab_a 的备注列 12 行中 11 行为空（1 行有文字）→ 字段报告 `input_missing_count=11`；pH 13.8 在合法范围 0–14 内但被 Tukey+modified z 判为分布疑似异常 → `outlier_suspect=1`、保留并标记（未剔除）；跨表合并视图按 `sample_id+analyte` 识别出 3 组重复（2 组近似 + 1 组值冲突 7.0 vs 7.6），19 → 16 行，保留行与冲突字段全部写入 `duplicates.groups`；逐表清洗文件仍是主交付。
- **regular**：4 行浓度的 `mg/L→µg/mL` 换算记录 4 条；带偏移时间戳统一为 UTC `Z`；无缺失、无重复、无异常标记。

## 与 naive 基线的示意对照（本地自造数据）

`examples/naive_baseline.py` 是一个**示意性**的 naive 基线（只用于复现本对照，不是 Skill 运行时的一部分）：它只删**字节完全相同**的重复行、把 `float()` 无法解析的单元格按均值填补、不读字典、不做单位/日期/范围处理。

在 `selftest_boundary` 上实际运行：

```bash
python examples/naive_baseline.py --self-test
```

| 指标 | naive 基线 | 本 Skill |
|---|---:|---:|
| 输出行数（输入 15） | 15 | 13 |
| 删除重复行 | 0（只删字节完全相同） | 2（1 组完全重复 + 1 组大小写/空格/格式近似重复） |
| 残留近似重复组 | 2 | 0 |
| 被均值填补的缺失单元 | 6 | 0（缺失/删失全部保留分别记账） |
| lead 列单位种类 | mg/L、µg/mL 混用 | 统一 µg/mL |
| 越界值 1200 mg/L | 原样保留，无标记 | 置空 + `outside_valid_range` 账本记录 |
| 日期/时区 | 原样文本 | ISO-8601；带偏移转 UTC |
| 报告与结果一致性审计 | 无 | `audit_outputs.py` 复算 + 确定性复跑 PASS |

> 上表的 naive 数字来自本机实际运行 `examples/naive_baseline.py` 的输出；它仅说明“常见直接脚本做法”在这份自造数据上的差距，**不是平台白板分数，也不代表评测方的基础 Agent 行为**。

## 自检

```bash
python scripts/cleaning_engine.py --self-test
python scripts/cleaning_rules.py --self-test
python scripts/cleaning_pipeline.py --self-test
python scripts/run_cleaning.py --self-test
python scripts/inspect_input.py --self-test
python scripts/audit_outputs.py --self-test
```

本机实际结果：6 个脚本 `--self-test` 均退出码 0（`self-test: 0 failure(s)`）。提交包另经赛题提供的文本包自检脚本检查，结果记录在 `DONE.md`（提交目录之外）。

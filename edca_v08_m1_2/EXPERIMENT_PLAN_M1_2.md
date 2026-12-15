# EDCA v0.8 M1.2 实验执行方案（共同修正 + 证据化 2×2 消融对照）

本方案严格对应《EDCA-v0.8-M1.1-Review (1).md》第 3–5 节。本轮以 **D（词面＋冻结 BGE）** 为唯一主参照，暂缓默认启用 UIE、分级调用与模型训练，集中解决“把已经找对的原文转成可信证据”这一核心瓶颈。

---

## 阶段 0：解压与快速完整性检查（无需加载 BGE）

```bash
unzip edca_v08_m1_2.zip
cd edca_v08_m1_2

# 1. 复跑原 v0.8 13 项硬性边界测试（确认旧工程零改动）
python3 ../edca_v08/tests/test_edca.py

# 2. 跑 M1.2 架构单测（验证时间边界防泄漏、分级独立评分NA守卫、严格追问评分、角色绑定防借值、预算前日志、真实2轮澄清串联、向量化等价与100题唯一性）
python3 tests/test_m1_2.py

# 3. 校验全部文件 SHA-256、无空文件且语法全过
python3 manifest/seal_manifest.py
```

---

## 阶段 1：共同修正 + 冻结 Fixed-D 候选 + 四组 2×2 配对实验（执行单第 5.1–5.5 节）

使用你本地的冻结 `BAAI/bge-small-zh-v1.5` 运行主实验：

```bash
python3 eval_m12/run_m1_2.py \
  --arms M12_A M12_B M12_C M12_D M12_D_top2 \
  --bge-path BAAI/bge-small-zh-v1.5
```

本命令按顺序自动完成：
1. **共同修正并冻结 Fixed-D 候选**：应用 Fix 1（`knowledge_cutoff` 置于检索、缓存、原文与澄清之前），生成 `predictions/frozen_d_candidates_60.json` 与 `predictions/frozen_d_candidates_v08_28.json`。
2. **在完全相同的冻结候选上运行 2×2 四组 + Top-2 成本对照**：
   - `M12_A`：共同修正基线（旧解析 + 单候选核验）
   - `M12_B`：仅改通用问题解析 + 单候选核验
   - `M12_C`：旧解析 + 前三条逐项核验
   - `M12_D`：通用问题解析 + 前三条逐项核验
   - `M12_D_top2`：通用问题解析 + 前两条逐项核验（对比前二 vs 前三成本差与质量差）
3. **真实两轮追问串联**：在 `M12_A` 与 `M12_D` 上跑 H09 → H10（第二轮严格使用第一轮实际产生的追问状态与候选，不预置金标候选）。
4. **旧 28 题回归 + 40 组聚类重采样（5,000 次，seed=42）**：输出完整逐题 JSONL、`reports/m1_2_summary.json`（含 `P01/P15/D09/D10` 报预算前的原始包长度与压缩结果、聚合题实际使用候选清单）与 `reports/m1_2_report.md`。

---

## 阶段 2：补齐复核缺失的独立诊断（执行单第 5 节“复现时补齐的材料”）

```bash
python3 diagnostics/run_diagnostics_m12.py --bge-path BAAI/bge-small-zh-v1.5
```

输出 `diagnostics/m1_2_diagnostics_report.json`，一次性补齐：
1. **独立关历史（`no_history`）与关细节核验（`no_detail_verification`）消融**（在 C 与 D 上分别对比完整版）；
2. **修复版例外三臂测试**：将第一轮系统**实际生成的概括/回答文本**传入第二轮历史，检验“综合印象是否影响例外找回”；
3. **真实核验后证据包的格式压缩对照**：在 `predictions/reg_60_M12_D.jsonl` 实际产生的证据包上对比 `5_field`、`compact`、`minimal_3_field` 在 128/256/512 字符下的覆盖率，以及低成本对照（已核实证据 vs 前二/前三原始候选的字符中位数与最大值）。

---

## 阶段 3：向量化验证与 100 / 1,000 / 10,000 压测补齐（执行单第 4 节）

```bash
# 生成并校验 100 条严格去重查询
python3 benchmark/gen_stress_db_v2.py

# 跑 100 / 1,000 / 10,000 压测（含向量化 D vs 循环 D 等价校验、逐次原始耗时 JSONL、3次冷启动与真实峰值 RSS）
python3 benchmark/run_benchmark_m12.py \
  --scales 100 1000 10000 \
  --modes C_lexical D_vectorized D_loop_baseline \
  --rounds 3 \
  --cold-starts 3 \
  --bge-path BAAI/bge-small-zh-v1.5
```

---

## 阶段 4：独立复算与盲测收尾

```bash
# 从原始逐题 JSONL 独立复算，核查同题冻结前3候选完全一致、零时间越界、零重复 ID
python3 eval_m12/recompute_m12.py
```

**后续盲测守则**：这 60 题现已定性为 **回归集（`regression_60`）**。确认边界零违规且 `M12_D` 在回归集上显著提升正确读取且无新增无依据读取后，冻结 M1.2 代码，再用 `data/unseen_validation_template.json` 另写一批全新陌生故事做一次盲测复验。

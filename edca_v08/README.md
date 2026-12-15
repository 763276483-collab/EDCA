# EDCA v0.8 本地长期记忆系统（离线可复现实现）

基于《EDCA-v0.8-Guide.pdf》与《EDCA-v0.8-Gemini.md》（版本 `0.8-draft.1`）构建的纯本地优先、可离线回放的中文长期记忆系统。零外部依赖（仅用 Python 标准库 + SQLite），外部回答模型默认 `preview` 模式（0 次外发），并完整预留 M1/M2+ 全部可插拔小模型接口。

## 1. 目录结构

```text
edca_v08/
├── README.md                  # 本文档与复跑命令
├── config.json                # 集中管理的全部系数、阈值与预算配置
├── cli.py                     # 统一命令行入口（ingest/correct/delete/query/export/replay）
├── data/
│   ├── input.json             # 剥离 gold 后的 20 条合成原文与 28 道回放题
│   └── gold.json              # 独立评分标准（仅由评测器读取，严禁进入运行时引擎）
├── edca/
│   ├── config.py              # EDCAConfig 与版本清单
│   ├── models.py              # Turn/Event/Fact/Edge/Impression/EvidenceItem/DecisionOutput
│   ├── tokenizer.py           # NFKC 规范化、中文双字词（含跨“了/过/着”补偿）、原句码点定位
│   ├── plugins.py             # 四大预留模型槽位：BGE / UIE-nano / 整理头(重要性) / 调用头
│   ├── storage.py             # SQLite 持久化层、幂等导入、权限/时点过滤、全链路级联删除
│   ├── ingest.py              # 分句、kind/modality、W 精加工优先级、双时间事实抽取、综合印象
│   ├── retrieval.py           # 双路 L/D 召回、逐候选 H_e、显式冲突过滤、F(n)/A_g 联想排序
│   ├── verifier.py            # 意图/槽位解析、双时间解析、E(q,e) 必要条件核验与原文兜底
│   ├── evidence.py            # 预算 B 内最小成本集合覆盖打包器与 preview/send 外发适配器
│   ├── engine.py              # 统一 EDCAEngine（含 search/read/trace/related_memory）
│   └── metrics.py             # 第 6 节成本/净价值公式、第 7.3 节分项指标与隔离评测器
├── eval/
│   └── run_eval.py            # 跑通条件 A/C、多预算(128/256/512)、5 组诊断消融与第 9 节专题核查
├── tests/
│   └── test_edca.py           # 手算公式一致性与第 7.1 节硬性边界单元测试
└── reports/                   # 已生成的离线评测汇总、逐题 JSONL 日志与 Markdown 报告
    ├── eval_summary.json
    ├── per_query_C_B256.jsonl
    └── eval_report.md
```

## 2. 一键复跑命令

无需安装第三方包，Python 3.10+ 直接运行：

```bash
# 1. 运行全部数学一致性与硬性边界单元测试
python3 tests/test_edca.py

# 2. 运行 28 题离线回放、多预算(128/256/512)对照、消融实验与专题核查（更新 reports/）
python3 eval/run_eval.py

# 3. 通过 CLI 体验本地写入、查询与导出
python3 cli.py --db demo.db ingest --owner u1 --space lab --time 2026-02-07T12:00:00+08:00 --text "我把自己开发的小说阅读器取名为页声。"
python3 cli.py --db demo.db query  --owner u1 --space lab --text "我的小说阅读器叫什么？"
```

## 3. 模型槽位与当前实现方式（M0 → M1/M2+）

- **关键词 / 实体 / 语义提炼**：M0 默认使用 `tokenizer.py`（中文双字词 + 字母数字版本号 + 否定词保留）与 `ingest.py` 确定性规则抽取；已在 `edca/plugins.py` 完整预留 `PaddleNLPUIEPlugin`（UIE-nano）和 `SentenceTransformerBGEPlugin`（冻结 BGE-small-zh-v1.5，带 SQLite 向量缓存）接口，未安装时自动降级并明确标记 `lexical_only`。
- **记忆重要性 / 整理优先级**：M0 默认使用 `RuleBasedImportancePlugin` 计算 $W_i = 0.50 d_i + 0.30 b_i + 0.20 u_i$；已在 `edca/plugins.py` 预留 `ImportanceModelPlugin` 与第 6.3 节 L2 逻辑回归整理头 `LogisticHeadPlugin`（支持离线拟合，禁止自动在线更新）。
- **调用价值决策头**：M0 默认走透明规则与 $E(q,e)$ 事实核验；已预留 `CallValueModelPlugin`（召回前/召回后钩子）。

## 4. 测量、估算、跳过口径清单

- **实测项**：28 题离线动作与来源集合准确度、原文 `trace_memory` 区间还原、本地 P50/P95 延迟、峰值内存、证据序列化字符数（单位：`chars`）、9 组配对检查、陈旧摘要原文补查、Q23/Q24 两阶段测试、全部单元测试。
- **跳过项（本机未接入）**：外部回答模型真实回答质量（`skipped_offline`，外部调用数 = 0，不计为节省 100%）、冻结 BGE-small-zh-v1.5 与 UIE-nano 实机耗时/内存（`skipped_not_installed`）、手机端能耗。
